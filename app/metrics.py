"""Prometheus 指标。

只暴露「能用来判断健康度」的几个，不要什么都打点：

  relay_ingest_total{result}      收到的事件数：accepted / duplicate / rejected
  relay_delivery_attempts_total   投递尝试次数（含重试）
  relay_delivery_result_total{result}  每次投递的结果：succeeded / retry / dead
  relay_delivery_duration_seconds 单次投递耗时直方图
  relay_queue_depth{status}       队列深度，抓取时实时算（最灵敏的积压指标）

为什么队列深度要用 gauge 且实时查询：它必须是"此刻"的值，
如果用计数器推导，一旦 worker 挂了就完全看不出来。
"""

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest

from app import db, models
from sqlalchemy import func, select

REGISTRY = CollectorRegistry()

INGEST_TOTAL = Counter(
    "relay_ingest_total",
    "收到的事件数",
    labelnames=("result",),
    registry=REGISTRY,
)

DELIVERY_ATTEMPTS = Counter(
    "relay_delivery_attempts_total",
    "投递尝试次数（含重试）",
    registry=REGISTRY,
)

DELIVERY_RESULT = Counter(
    "relay_delivery_result_total",
    "每次投递的最终结果",
    labelnames=("result",),
    registry=REGISTRY,
)

DELIVERY_DURATION = Histogram(
    "relay_delivery_duration_seconds",
    "单次投递耗时",
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
    registry=REGISTRY,
)

QUEUE_DEPTH = Gauge(
    "relay_queue_depth",
    "队列中待处理的任务数",
    labelnames=("status",),
    registry=REGISTRY,
)

DEAD_TOTAL = Gauge(
    "relay_dead_letters",
    "死信总数（需要人工介入）",
    registry=REGISTRY,
)


def refresh_queue_gauges() -> None:
    """抓取 /metrics 时实时更新队列相关指标。"""
    try:
        with db.session_scope() as session:
            rows = session.execute(
                select(models.Delivery.status, func.count()).group_by(models.Delivery.status)
            ).all()
            counts = {status: count for status, count in rows}
    except Exception:  # noqa: BLE001 指标接口不能因为数据库抖动就 500
        return

    for status in ("pending", "delivering", "succeeded", "dead"):
        QUEUE_DEPTH.labels(status=status).set(counts.get(status, 0))
    DEAD_TOTAL.set(counts.get("dead", 0))


def render_metrics() -> tuple[bytes, str]:
    refresh_queue_gauges()
    return generate_latest(REGISTRY), "text/plain; version=0.0.4; charset=utf-8"
