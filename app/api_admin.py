"""管理接口：建接收端、配转发目标、看投递记录、手动重投。

注意：这里**没有做鉴权**，仅用于本地开发/演示。上线前必须加上 API Key
或登录态，否则任何人都能改你的转发配置（等于 SSRF 入口）。
"""

import ipaddress
import secrets
import uuid
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import db, models
from app.auth import require_api_key

router = APIRouter(
    prefix="/api",
    tags=["admin"],
    # 整个管理面统一鉴权。API_KEYS 为空时不做校验（仅开发环境）。
    dependencies=[Depends(require_api_key)],
)


class SourceCreate(BaseModel):
    slug: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{1,63}$")
    description: str = ""


class DestinationCreate(BaseModel):
    url: str
    description: str = ""


# ---------------- sources ----------------


@router.post("/sources", status_code=201)
def create_source(payload: SourceCreate, session: Session = Depends(db.get_db)):
    exists = session.scalar(select(models.Source).where(models.Source.slug == payload.slug))
    if exists is not None:
        raise HTTPException(status_code=409, detail="slug already exists")

    secret = secrets.token_urlsafe(32)
    source = models.Source(
        slug=payload.slug, secret=secret, description=payload.description
    )
    session.add(source)
    session.flush()
    return {
        "id": source.id,
        "slug": source.slug,
        # secret 只在这里返回一次，发送方用它签名
        "secret": secret,
        "endpoint": f"/in/{source.slug}",
    }


@router.get("/sources")
def list_sources(session: Session = Depends(db.get_db)):
    sources = session.scalars(select(models.Source).order_by(models.Source.id)).all()
    destinations = session.scalars(select(models.Destination)).all()
    by_source: dict[int, list[models.Destination]] = {}
    for destination in destinations:
        by_source.setdefault(destination.source_id, []).append(destination)

    return [
        {
            "id": source.id,
            "slug": source.slug,
            "description": source.description,
            "active": source.active,
            "destinations": [
                {"id": d.id, "url": d.url, "active": d.active}
                for d in by_source.get(source.id, [])
            ],
        }
        for source in sources
    ]


@router.post("/sources/{slug}/rotate-secret")
def rotate_secret(slug: str, session: Session = Depends(db.get_db)):
    source = _get_source(session, slug)
    source.secret = secrets.token_urlsafe(32)
    return {"slug": source.slug, "secret": source.secret}


# ---------------- destinations ----------------

PRIVATE_HOSTNAMES = {"localhost", "localhost.localdomain", "127.0.0.1", "::1", "0.0.0.0"}


@router.post("/sources/{slug}/destinations", status_code=201)
def add_destination(
    slug: str,
    payload: DestinationCreate,
    request: Request,
    session: Session = Depends(db.get_db),
):
    source = _get_source(session, slug)
    _reject_unsafe_url(
        payload.url,
        allow_private=request.app.state.settings.allow_private_destinations,
    )

    destination = models.Destination(
        source_id=source.id,
        url=payload.url,
        secret=secrets.token_urlsafe(32),
        description=payload.description,
    )
    session.add(destination)
    session.flush()
    return {
        "id": destination.id,
        "url": destination.url,
        "secret": destination.secret,
    }


@router.delete("/sources/{slug}/destinations/{destination_id}")
def delete_destination(
    slug: str, destination_id: int, session: Session = Depends(db.get_db)
):
    source = _get_source(session, slug)
    destination = session.get(models.Destination, destination_id)
    if destination is None or destination.source_id != source.id:
        raise HTTPException(status_code=404, detail="destination not found")
    destination.active = False
    return {"id": destination.id, "active": False}


# ---------------- events & deliveries ----------------


@router.get("/events")
def list_events(
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    session: Session = Depends(db.get_db),
):
    events = session.scalars(
        select(models.Event)
        .order_by(models.Event.received_at.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    return [
        {
            "id": event.id,
            "source_id": event.source_id,
            "idempotency_key": event.idempotency_key,
            "received_at": event.received_at.isoformat(),
            "size_bytes": len(event.body),
        }
        for event in events
    ]


@router.get("/deliveries")
def list_deliveries(
    status: str | None = Query(None),
    limit: int = Query(50, ge=1, le=500),
    session: Session = Depends(db.get_db),
):
    statement = select(models.Delivery).order_by(models.Delivery.created_at.desc()).limit(limit)
    if status:
        statement = statement.where(models.Delivery.status == status)
    deliveries = session.scalars(statement).all()
    return [_delivery_summary(delivery) for delivery in deliveries]


@router.get("/deliveries/{delivery_id}")
def get_delivery(delivery_id: str, session: Session = Depends(db.get_db)):
    delivery = session.get(models.Delivery, delivery_id)
    if delivery is None:
        raise HTTPException(status_code=404, detail="delivery not found")

    attempts = session.scalars(
        select(models.Attempt)
        .where(models.Attempt.delivery_id == delivery_id)
        .order_by(models.Attempt.attempt_no)
    ).all()
    return {
        **_delivery_summary(delivery),
        "attempt_log": [
            {
                "attempt_no": attempt.attempt_no,
                "status_code": attempt.status_code,
                "duration_ms": attempt.duration_ms,
                "error": attempt.error,
                "response_snippet": attempt.response_snippet,
                "created_at": attempt.created_at.isoformat(),
            }
            for attempt in attempts
        ],
    }


@router.post("/deliveries/{delivery_id}/replay")
def replay_delivery(delivery_id: str, session: Session = Depends(db.get_db)):
    """死信手动重投：把任务打回 pending，attempts 归零重新计。"""
    delivery = session.get(models.Delivery, delivery_id)
    if delivery is None:
        raise HTTPException(status_code=404, detail="delivery not found")
    if delivery.status == "delivering":
        raise HTTPException(status_code=409, detail="delivery is in flight")

    delivery.status = "pending"
    delivery.attempts = 0
    delivery.next_attempt_at = models.utcnow()
    delivery.last_error = None
    return {"id": delivery.id, "status": delivery.status}


# ---------------- 统计 ----------------


@router.get("/stats")
def get_stats(session: Session = Depends(db.get_db)):
    """给压测和监控用的聚合数字。

    注意 in_flight（pending + delivering）——它是判断「队列有没有积压」
    最灵敏的指标，比错误率更早暴露问题。
    """
    events_total = session.scalar(select(func.count()).select_from(models.Event)) or 0

    status_rows = session.execute(
        select(models.Delivery.status, func.count()).group_by(models.Delivery.status)
    ).all()
    by_status = {status: count for status, count in status_rows}
    deliveries_total = sum(by_status.values())

    attempts_total = session.scalar(select(func.count()).select_from(models.Attempt)) or 0
    retried = (
        session.scalar(
            select(func.count())
            .select_from(models.Delivery)
            .where(models.Delivery.attempts > 1)
        )
        or 0
    )

    return {
        "events": events_total,
        "deliveries": {
            "total": deliveries_total,
            "by_status": by_status,
            # 还没投完的（排队中 + 正在投），压测时盯这个数降到 0
            "in_flight": by_status.get("pending", 0) + by_status.get("delivering", 0),
        },
        "attempts": attempts_total,
        # 被重试过的任务数：正常情况下应该为 0
        "retried_deliveries": retried,
    }


# ---------------- helpers ----------------


def _get_source(session: Session, slug: str) -> models.Source:
    source = session.scalar(select(models.Source).where(models.Source.slug == slug))
    if source is None:
        raise HTTPException(status_code=404, detail="source not found")
    return source


def _delivery_summary(delivery: models.Delivery) -> dict:
    return {
        "id": delivery.id,
        "event_id": delivery.event_id,
        "destination_id": delivery.destination_id,
        "status": delivery.status,
        "attempts": delivery.attempts,
        "last_status_code": delivery.last_status_code,
        "last_error": delivery.last_error,
        "next_attempt_at": (
            delivery.next_attempt_at.isoformat() if delivery.next_attempt_at else None
        ),
        "updated_at": delivery.updated_at.isoformat(),
    }


def _reject_unsafe_url(url: str, *, allow_private: bool = False) -> None:
    """基础的 SSRF 防护：不让自己去访问内网地址。

    这是「能聊」的点：webhook 转发天生是个 SSRF 洞口，因为目标 URL
    是用户填的。真正的实现还要解析 DNS（防 DNS rebinding）并在
    每次请求时校验实际连的 IP，这里先挡住字面量。

    ``allow_private`` 只在本地开发时打开（ALLOW_PRIVATE_DESTINATIONS=1），
    好让自己起一个 127.0.0.1 的接收器做联调。生产环境必须保持关闭。
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(status_code=400, detail="url must be absolute http(s)")

    if allow_private:
        return

    host = parsed.hostname.lower()
    if host in PRIVATE_HOSTNAMES:
        raise HTTPException(status_code=400, detail="url must not target localhost")

    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return  # 域名，先放行（真实实现要解析后判断）
    if address.is_private or address.is_loopback or address.is_link_local or address.is_reserved:
        raise HTTPException(status_code=400, detail="url must not target a private address")
