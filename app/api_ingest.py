"""接收端：POST /in/{slug}

这个接口的职责很简单，但每一步都有讲究：
  验签 -> 限大小 -> 幂等去重 -> 落库 -> 扇出投递任务 -> 立刻 202

两个关键设计：

1. **绝不在这个请求里同步调用下游。**
   下游慢了、挂了，不能让 webhook 发送方跟着超时（他们会重推，雪崩）。
   所以这里只写库，真正的投递交给 worker。

2. **数据库操作要丢到线程池。**
   这个接口是 async def（因为要 await 读 body），但 SQLAlchemy 是同步的。
   如果在事件循环里直接做 DB 调用，一次慢查询会把整个进程冻住——
   压测时表现为所有请求（连 /healthz）一起超时。
   所以真正的处理体写成同步函数，用 run_in_threadpool 执行。
"""

import hashlib
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app import db, metrics, models, security

router = APIRouter(tags=["ingest"])


@router.post("/in/{slug}", status_code=202)
async def ingest_webhook(slug: str, request: Request, session: Session = Depends(db.get_db)):
    # 读 body 是唯一必须 await 的地方，很快
    raw = await request.body()
    # 其余全是同步 DB 操作，扔到线程池，别阻塞事件循环
    return await run_in_threadpool(_ingest, slug, raw, request, session)


def _ingest(slug: str, raw: bytes, request: Request, session: Session):
    settings = request.app.state.settings
    limiter = request.app.state.limiter

    client_ip = request.client.host if request.client else "unknown"
    if not limiter.allow(f"{slug}:{client_ip}"):
        metrics.INGEST_TOTAL.labels(result="rate_limited").inc()
        raise HTTPException(
            status_code=429,
            detail="rate limit exceeded",
            headers={"Retry-After": "60"},
        )

    if len(raw) > settings.max_body_bytes:
        raise HTTPException(status_code=413, detail="payload too large")

    source = session.scalar(
        select(models.Source).where(
            models.Source.slug == slug,
            models.Source.active.is_(True),
        )
    )
    if source is None:
        # 不区分「不存在」和「已停用」，少泄露一点信息
        metrics.INGEST_TOTAL.labels(result="rejected").inc()
        raise HTTPException(status_code=404, detail="unknown source")

    timestamp = request.headers.get(security.TIMESTAMP_HEADER)
    signature = request.headers.get(security.SIGNATURE_HEADER)
    if not security.verify(
        source.secret,
        signature,
        timestamp,
        raw,
        tolerance_seconds=settings.replay_tolerance_seconds,
    ):
        # 验签失败直接拒，且**不落库**：避免被刷爆数据库
        metrics.INGEST_TOTAL.labels(result="rejected").inc()
        raise HTTPException(status_code=401, detail="invalid signature")

    idempotency_key = _idempotency_key(request, raw)

    existing = session.scalar(
        select(models.Event).where(
            models.Event.source_id == source.id,
            models.Event.idempotency_key == idempotency_key,
        )
    )
    if existing is not None:
        # 200 而不是 409：对发送方来说「已经收过了」就是成功
        metrics.INGEST_TOTAL.labels(result="duplicate").inc()
        return JSONResponse(
            status_code=200,
            content={"status": "duplicate", "event_id": existing.id},
        )

    event = models.Event(
        id=uuid.uuid4().hex,
        source_id=source.id,
        idempotency_key=idempotency_key,
        body=raw,
        headers={key.lower(): value for key, value in request.headers.items()},
        remote_addr=request.client.host if request.client else "",
        signature_valid=True,
    )
    session.add(event)

    destinations = session.scalars(
        select(models.Destination).where(
            models.Destination.source_id == source.id,
            models.Destination.active.is_(True),
        )
    ).all()

    deliveries = [
        models.Delivery(
            id=uuid.uuid4().hex,
            event_id=event.id,
            destination_id=destination.id,
            status="pending",
            attempts=0,
            next_attempt_at=models.utcnow(),
        )
        for destination in destinations
    ]
    session.add_all(deliveries)

    try:
        session.flush()
    except IntegrityError:
        # 并发场景：两个相同请求同时进来，唯一索引只放行一个
        session.rollback()
        duplicate = session.scalar(
            select(models.Event).where(
                models.Event.source_id == source.id,
                models.Event.idempotency_key == idempotency_key,
            )
        )
        return JSONResponse(
            status_code=200,
            content={
                "status": "duplicate",
                "event_id": duplicate.id if duplicate else None,
            },
        )

    metrics.INGEST_TOTAL.labels(result="accepted").inc()
    return JSONResponse(
        status_code=202,
        content={
            "status": "accepted",
            "event_id": event.id,
            "fanout": len(deliveries),
            "delivery_ids": [delivery.id for delivery in deliveries],
        },
    )


def _idempotency_key(request: Request, raw: bytes) -> str:
    """优先用发送方给的幂等键；没给就用 body 摘要兜底。

    发送方给了 idempotency key 时，同一条内容的不同事件才不会被误判为重复。
    """
    provided = request.headers.get(security.IDEMPOTENCY_HEADER)
    if provided and provided.strip():
        return provided.strip()[:120]
    return hashlib.sha256(raw).hexdigest()
