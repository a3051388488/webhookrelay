"""聚合统计接口。

压测脚本靠它判断「队列排空了没」和「有没有重试」，
所以要保证这些数字是准的。
"""

import httpx
import respx

from tests.helpers import add_destination, create_source, post_webhook

TARGET = "https://target.test/hook"


def test_stats_on_empty_database(client):
    stats = client.get("/api/stats").json()

    assert stats["events"] == 0
    assert stats["deliveries"]["total"] == 0
    assert stats["deliveries"]["in_flight"] == 0
    assert stats["attempts"] == 0


def test_stats_counts_pending_after_ingest(client):
    source = create_source(client, "stripe")
    add_destination(client, "stripe", TARGET)
    post_webhook(client, slug="stripe", secret=source["secret"])

    stats = client.get("/api/stats").json()

    assert stats["events"] == 1
    assert stats["deliveries"]["total"] == 1
    assert stats["deliveries"]["by_status"] == {"pending": 1}
    # 还没投完，所以 in_flight 必须是 1
    assert stats["deliveries"]["in_flight"] == 1
    assert stats["retried_deliveries"] == 0


def test_stats_reflects_successful_delivery(client, worker_factory):
    source = create_source(client, "stripe")
    add_destination(client, "stripe", TARGET)
    post_webhook(client, slug="stripe", secret=source["secret"])

    with respx.mock:
        respx.post(TARGET).mock(return_value=httpx.Response(200))
        worker_factory().run_once()

    stats = client.get("/api/stats").json()

    assert stats["deliveries"]["by_status"] == {"succeeded": 1}
    assert stats["deliveries"]["in_flight"] == 0
    assert stats["attempts"] == 1
    assert stats["retried_deliveries"] == 0


def test_stats_counts_retried_deliveries(client, worker_factory):
    source = create_source(client, "stripe")
    add_destination(client, "stripe", TARGET)
    post_webhook(client, slug="stripe", secret=source["secret"])

    # backoff 设成 0，让第一次失败后立刻就能再投一次
    worker = worker_factory(backoff_base_seconds=0.0, max_attempts=5)
    with respx.mock:
        respx.post(TARGET).mock(return_value=httpx.Response(500))
        worker.run_once()
        worker.run_once()

    stats = client.get("/api/stats").json()

    assert stats["attempts"] == 2
    # attempts > 1 的任务算"被重试过"
    assert stats["retried_deliveries"] == 1
    assert stats["deliveries"]["in_flight"] == 1
