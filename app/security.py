"""HMAC 签名与校验。

签名串 = HMAC-SHA256(secret, f"{timestamp}." + raw_body)

几个刻意的选择：
  * 签的是 **原始字节**，不是解析后的 JSON —— 否则字段顺序/空格一变签名就废了
  * 校验必须用 hmac.compare_digest，普通 == 会被时序攻击
  * 时间戳参与签名，并检查偏差，做到「重放窗口」
"""

import hashlib
import hmac
import time

SIGNATURE_HEADER = "X-Webhook-Signature"
TIMESTAMP_HEADER = "X-Webhook-Timestamp"
IDEMPOTENCY_HEADER = "X-Idempotency-Key"
EVENT_HEADER = "X-Event-Id"
DELIVERY_HEADER = "X-Delivery-Id"
ATTEMPT_HEADER = "X-Attempt"


def sign(secret: str, timestamp: str, body: bytes) -> str:
    message = timestamp.encode() + b"." + body
    mac = hmac.new(secret.encode(), message, hashlib.sha256)
    return "sha256=" + mac.hexdigest()


def verify(
    secret: str,
    signature: str | None,
    timestamp: str | None,
    body: bytes,
    tolerance_seconds: int = 300,
    now: int | None = None,
) -> bool:
    if not signature or not timestamp:
        return False
    try:
        ts = int(timestamp)
    except (TypeError, ValueError):
        return False

    current = int(time.time()) if now is None else int(now)
    if abs(current - ts) > tolerance_seconds:
        return False

    return hmac.compare_digest(sign(secret, str(ts), body), signature)
