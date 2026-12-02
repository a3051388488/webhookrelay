"""测试里复用的小工具函数。"""

import time

from app import security


def create_source(client, slug: str = "stripe", description: str = "demo") -> dict:
    response = client.post(
        "/api/sources", json={"slug": slug, "description": description}
    )
    assert response.status_code == 201, response.text
    return response.json()


def add_destination(client, slug: str, url: str = "https://target.test/hook") -> dict:
    response = client.post(f"/api/sources/{slug}/destinations", json={"url": url})
    assert response.status_code == 201, response.text
    return response.json()


def post_webhook(
    client,
    *,
    slug: str,
    secret: str,
    payload: bytes = b'{"hello":"world"}',
    idempotency_key: str | None = None,
    timestamp: int | None = None,
    signature: str | None = None,
):
    ts = str(int(time.time())) if timestamp is None else str(timestamp)
    headers = {
        "Content-Type": "application/json",
        security.TIMESTAMP_HEADER: ts,
        security.SIGNATURE_HEADER: (
            signature if signature is not None else security.sign(secret, ts, payload)
        ),
    }
    if idempotency_key is not None:
        headers[security.IDEMPOTENCY_HEADER] = idempotency_key
    return client.post(f"/in/{slug}", content=payload, headers=headers)
