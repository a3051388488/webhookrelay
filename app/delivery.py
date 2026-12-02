"""向外投递一次 HTTP 请求。

和 ORM 解耦：只接收普通参数，方便单测（用 respx/mock 拦截）。
"""

import time
from dataclasses import dataclass

import httpx

from app import security
from app.retry import is_retryable

SNIPPET_LIMIT = 2048  # 下游返回的 body 只留一小截，别把数据库撑爆


@dataclass
class DeliveryResult:
    ok: bool
    retryable: bool
    status_code: int | None
    error: str | None
    response_snippet: str | None
    duration_ms: int


def build_headers(
    *,
    secret: str,
    body: bytes,
    event_id: str,
    delivery_id: str,
    attempt_no: int,
    user_agent: str,
) -> dict[str, str]:
    timestamp = str(int(time.time()))
    return {
        security.SIGNATURE_HEADER: security.sign(secret, timestamp, body),
        security.TIMESTAMP_HEADER: timestamp,
        security.EVENT_HEADER: event_id,
        security.DELIVERY_HEADER: delivery_id,
        # 下游可以据此做幂等：同一个 delivery_id + attempt 只处理一次业务
        security.ATTEMPT_HEADER: str(attempt_no),
        "Content-Type": "application/json",
        "User-Agent": user_agent,
    }


def deliver_once(
    client: httpx.Client,
    *,
    url: str,
    secret: str,
    body: bytes,
    event_id: str,
    delivery_id: str,
    attempt_no: int,
    timeout: float = 10.0,
    user_agent: str = "webhook-relay/0.1",
) -> DeliveryResult:
    headers = build_headers(
        secret=secret,
        body=body,
        event_id=event_id,
        delivery_id=delivery_id,
        attempt_no=attempt_no,
        user_agent=user_agent,
    )
    started = time.monotonic()
    try:
        response = client.post(url, content=body, headers=headers, timeout=timeout)
    except httpx.HTTPError as exc:
        # 连接失败 / 超时 / TLS 错误：都值得再试
        return DeliveryResult(
            ok=False,
            retryable=True,
            status_code=None,
            error=f"{type(exc).__name__}: {exc}",
            response_snippet=None,
            duration_ms=_elapsed_ms(started),
        )

    duration_ms = _elapsed_ms(started)
    ok = 200 <= response.status_code < 300
    return DeliveryResult(
        ok=ok,
        retryable=is_retryable(status_code=response.status_code),
        status_code=response.status_code,
        error=None if ok else f"HTTP {response.status_code}",
        response_snippet=response.text[:SNIPPET_LIMIT],
        duration_ms=duration_ms,
    )


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)
