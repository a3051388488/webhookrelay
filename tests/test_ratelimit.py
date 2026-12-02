"""接收端限流。"""

import json

from app.ratelimit import SlidingWindowLimiter
from tests.helpers import add_destination, create_source, post_webhook


def test_limiter_allows_up_to_limit():
    limiter = SlidingWindowLimiter(3)

    assert [limiter.allow("key") for _ in range(3)] == [True, True, True]


def test_limiter_blocks_beyond_limit():
    limiter = SlidingWindowLimiter(2)
    limiter.allow("key")
    limiter.allow("key")

    assert not limiter.allow("key")


def test_limiter_is_per_key():
    limiter = SlidingWindowLimiter(1)
    assert limiter.allow("a")
    assert limiter.allow("b")
    assert not limiter.allow("a")


def test_limit_zero_means_disabled():
    limiter = SlidingWindowLimiter(0)

    assert all(limiter.allow("key") for _ in range(500))


def test_ingest_returns_429_when_limit_exceeded(application, client):
    source = create_source(client, "stripe")
    add_destination(client, "stripe")
    application.state.limiter = SlidingWindowLimiter(2)

    first = post_webhook(client, slug="stripe", secret=source["secret"], payload=b'{"n":1}')
    second = post_webhook(client, slug="stripe", secret=source["secret"], payload=b'{"n":2}')
    third = post_webhook(client, slug="stripe", secret=source["secret"], payload=b'{"n":3}')

    assert first.status_code == 202
    assert second.status_code == 202
    assert third.status_code == 429
    assert third.headers["Retry-After"] == "60"
    # 被限流的请求不落库
    assert len(client.get("/api/events").json()) == 2
