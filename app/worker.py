"""投递 worker。

循环做四件事：
  1. 回收僵死任务（认领后超时没结果的）
  2. 认领到点的 pending 任务
  3. 发 HTTP（故意放在数据库事务外面，慢下游不能一直占着连接）
  4. 按结果更新状态：成功 / 排下次重试 / 进死信

认领有两条路径：
  * Postgres：SELECT ... FOR UPDATE SKIP LOCKED，悲观锁，吞吐高
  * SQLite  ：条件 UPDATE，乐观锁，先读后写，靠 WHERE status='pending' 保证唯一
"""

import logging
import os
import threading
import time
import uuid
from datetime import timedelta

import httpx
from sqlalchemy import func, select, update

from app import db, metrics, models
from app.config import Settings, load_settings
from app.delivery import deliver_once
from app.logging_setup import setup_logging
from app.models import utcnow
from app.retry import next_attempt_at as compute_next_attempt_at

logger = logging.getLogger(__name__)

CLAIM_BATCH = 20


class DeliveryWorker:
    def __init__(
        self,
        settings: Settings | None = None,
        client: httpx.Client | None = None,
        worker_id: str | None = None,
    ):
        self.settings = settings or load_settings()
        self._client = client
        self.worker_id = worker_id or f"w-{os.getpid()}-{uuid.uuid4().hex[:4]}"
        self._last_alert_count: int | None = None

    # ---- 对外入口 ----

    def run_once(self, limit: int = CLAIM_BATCH) -> int:
        reclaimed = self._reclaim_stale()
        if reclaimed:
            logger.warning("回收僵死任务 %s 条（worker 崩溃或被 kill）", reclaimed,
                           extra={"worker_id": self.worker_id})

        claimed = self._claim(limit)
        for delivery_id in claimed:
            try:
                self._process(delivery_id)
            except Exception:
                logger.exception("投递 %s 处理失败", delivery_id,
                                 extra={"delivery_id": delivery_id, "worker_id": self.worker_id})
                self._release(delivery_id)

        if claimed:
            self._check_dead_letter_alert()
        return len(claimed)

    def run_forever(self, stop: threading.Event | None = None) -> None:
        stop = stop or threading.Event()
        with self._open_client() as client:
            self._client = client
            logger.info("worker 启动 id=%s 数据库=%s",
                        self.worker_id, self.settings.database_url,
                        extra={"worker_id": self.worker_id})
            while not stop.is_set():
                try:
                    processed = self.run_once()
                except Exception:
                    logger.exception("worker 主循环异常", extra={"worker_id": self.worker_id})
                    processed = 0
                if processed == 0:
                    stop.wait(self.settings.poll_interval_seconds)

    # ---- 认领 ----

    @property
    def _uses_skip_locked(self) -> bool:
        return db.get_engine().dialect.name == "postgresql"

    def _claim(self, limit: int) -> list[str]:
        if self._uses_skip_locked:
            return self._claim_skip_locked(limit)
        return self._claim_optimistic(limit)

    def _claim_skip_locked(self, limit: int) -> list[str]:
        """Postgres：用行锁直接跳过别人正在处理的行，没有"白跑"。"""
        now = utcnow()
        with db.session_scope() as session:
            ids = session.scalars(
                select(models.Delivery.id)
                .where(
                    models.Delivery.status == "pending",
                    models.Delivery.next_attempt_at.is_not(None),
                    models.Delivery.next_attempt_at <= now,
                )
                .order_by(models.Delivery.next_attempt_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            ).all()

            if not ids:
                return []
            session.execute(
                update(models.Delivery)
                .where(models.Delivery.id.in_(ids))
                .values(status="delivering", claimed_at=now)
                .execution_options(synchronize_session=False)
            )
            return list(ids)

    def _claim_optimistic(self, limit: int) -> list[str]:
        """SQLite：先查后写，用条件 UPDATE 的 rowcount 决定谁抢到。"""
        now = utcnow()
        with db.session_scope() as session:
            candidates = session.scalars(
                select(models.Delivery.id)
                .where(
                    models.Delivery.status == "pending",
                    models.Delivery.next_attempt_at.is_not(None),
                    models.Delivery.next_attempt_at <= now,
                )
                .order_by(models.Delivery.next_attempt_at)
                .limit(limit)
            ).all()

            claimed: list[str] = []
            for delivery_id in candidates:
                result = session.execute(
                    update(models.Delivery)
                    .where(
                        models.Delivery.id == delivery_id,
                        models.Delivery.status == "pending",
                    )
                    .values(status="delivering", claimed_at=now)
                    .execution_options(synchronize_session=False)
                )
                if result.rowcount:
                    claimed.append(delivery_id)
            return claimed

    def _reclaim_stale(self) -> int:
        """把认领后超过租约还没结果的任务打回 pending。

        没有这一步，worker 在投递途中被 kill -9，那条任务会永远卡在
        delivering，谁也看不见、谁也不处理。
        """
        cutoff = utcnow() - timedelta(seconds=self.settings.lease_seconds)
        with db.session_scope() as session:
            result = session.execute(
                update(models.Delivery)
                .where(
                    models.Delivery.status == "delivering",
                    models.Delivery.claimed_at.is_not(None),
                    models.Delivery.claimed_at < cutoff,
                )
                .values(status="pending", claimed_at=None)
                .execution_options(synchronize_session=False)
            )
            return result.rowcount or 0

    def _release(self, delivery_id: str) -> None:
        with db.session_scope() as session:
            session.execute(
                update(models.Delivery)
                .where(
                    models.Delivery.id == delivery_id,
                    models.Delivery.status == "delivering",
                )
                .values(status="pending", claimed_at=None)
                .execution_options(synchronize_session=False)
            )

    # ---- 投递 ----

    def _process(self, delivery_id: str) -> None:
        # 第一段事务：只读取，尽早释放
        with db.session_scope() as session:
            delivery = session.get(models.Delivery, delivery_id)
            if delivery is None:
                return
            event = session.get(models.Event, delivery.event_id)
            destination = session.get(models.Destination, delivery.destination_id)

            if event is None or destination is None or not destination.active:
                delivery.status = "dead"
                delivery.last_error = "destination missing or inactive"
                delivery.next_attempt_at = None
                delivery.claimed_at = None
                delivery.updated_at = utcnow()
                metrics.DELIVERY_RESULT.labels(result="dead").inc()
                return

            attempt_no = delivery.attempts + 1
            job = {
                "url": destination.url,
                "secret": destination.secret,
                "body": bytes(event.body),
                "event_id": event.id,
                "delivery_id": delivery.id,
                "attempt_no": attempt_no,
            }

        # HTTP 请求在事务之外
        result = deliver_once(
            self.client,
            timeout=self.settings.http_timeout_seconds,
            user_agent=self.settings.user_agent,
            **job,
        )

        metrics.DELIVERY_ATTEMPTS.inc()
        metrics.DELIVERY_DURATION.observe(result.duration_ms / 1000)

        # 第二段事务：落结果
        with db.session_scope() as session:
            delivery = session.get(models.Delivery, delivery_id)
            if delivery is None:
                return

            delivery.attempts = attempt_no
            delivery.last_status_code = result.status_code
            delivery.updated_at = utcnow()
            delivery.claimed_at = None
            session.add(
                models.Attempt(
                    delivery_id=delivery_id,
                    attempt_no=attempt_no,
                    status_code=result.status_code,
                    duration_ms=result.duration_ms,
                    error=result.error,
                    response_snippet=result.response_snippet,
                )
            )

            if result.ok:
                delivery.status = "succeeded"
                delivery.last_error = None
                delivery.next_attempt_at = None
                metrics.DELIVERY_RESULT.labels(result="succeeded").inc()
            elif result.retryable and attempt_no < self.settings.max_attempts:
                delivery.status = "pending"
                delivery.last_error = result.error
                delivery.next_attempt_at = compute_next_attempt_at(
                    attempt_no,
                    utcnow(),
                    base=self.settings.backoff_base_seconds,
                    cap=self.settings.backoff_cap_seconds,
                )
                metrics.DELIVERY_RESULT.labels(result="retry").inc()
            else:
                delivery.status = "dead"
                delivery.last_error = result.error or f"HTTP {result.status_code}"
                delivery.next_attempt_at = None
                metrics.DELIVERY_RESULT.labels(result="dead").inc()

        logger.info(
            "投递 %s 第 %s 次 -> %s",
            delivery_id[:8], attempt_no,
            "成功" if result.ok else (result.error or "失败"),
            extra={
                "delivery_id": delivery_id,
                "event_id": job["event_id"],
                "attempt": attempt_no,
                "status_code": result.status_code,
                "duration_ms": result.duration_ms,
                "worker_id": self.worker_id,
            },
        )

    # ---- 告警 ----

    def _check_dead_letter_alert(self) -> None:
        """死信是唯一必须人工介入的状态，数量超阈值就喊人。

        真实项目这里应该发到 Slack / 钉钉 / PagerDuty，
        这里先落成一条 ERROR 日志（配上日志平台就是告警）。
        """
        with db.session_scope() as session:
            dead = (
                session.scalar(
                    select(func.count())
                    .select_from(models.Delivery)
                    .where(models.Delivery.status == "dead")
                )
                or 0
            )

        threshold = self.settings.dead_letter_alert_threshold
        if dead > threshold and dead != self._last_alert_count:
            logger.error(
                "死信数量 %s 超过阈值 %s，需要人工介入",
                dead, threshold,
                extra={"worker_id": self.worker_id},
            )
            self._last_alert_count = dead

    # ---- 客户端 ----

    def _open_client(self):
        if self._client is not None:
            return _NullContext(self._client)
        return httpx.Client()

    @property
    def client(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client()
        return self._client


class _NullContext:
    """传入了 client 时不想在 run_forever 里把它 close 掉。"""

    def __init__(self, client: httpx.Client):
        self._client = client

    def __enter__(self) -> httpx.Client:
        return self._client

    def __exit__(self, *exc_info) -> None:
        return None


def main() -> None:
    settings = load_settings()
    setup_logging(json_format=settings.log_json)
    db.configure(settings.database_url)
    if settings.auto_create_schema:
        db.create_all()
    DeliveryWorker(settings=settings).run_forever()


if __name__ == "__main__":
    main()
