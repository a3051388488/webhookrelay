"""租约回收：worker 崩溃后，卡在 delivering 的任务必须能自动救回来。

这是「至少一次」语义的关键补丁——没有它，一次 kill -9 就会让任务永远失踪。
"""

from datetime import timedelta

import httpx
import respx
from sqlalchemy import select

from app import db, models
from app.models import utcnow
from tests.helpers import add_destination, create_source, post_webhook

TARGET = "https://target.test/hook"


def _prepare(client) -> str:
    source = create_source(client, "stripe")
    add_destination(client, "stripe", TARGET)
    response = post_webhook(client, slug="stripe", secret=source["secret"])
    return response.json()["delivery_ids"][0]


def _mark_as_claimed_by_dead_worker(delivery_id: str, seconds_ago: int) -> None:
    """模拟：某个 worker 认领了这条任务，然后被 kill -9。"""
    with db.session_scope() as session:
        delivery = session.get(models.Delivery, delivery_id)
        delivery.status = "delivering"
        delivery.claimed_at = utcnow() - timedelta(seconds=seconds_ago)


def test_stale_delivery_is_reclaimed_and_delivered(client, worker_factory):
    delivery_id = _prepare(client)
    _mark_as_claimed_by_dead_worker(delivery_id, seconds_ago=600)

    with respx.mock:
        route = respx.post(TARGET).mock(return_value=httpx.Response(200))
        # 租约 60 秒，600 秒前的认领显然已经过期
        processed = worker_factory(lease_seconds=60).run_once()

    assert processed == 1
    assert route.called
    detail = client.get(f"/api/deliveries/{delivery_id}").json()
    assert detail["status"] == "succeeded"


def test_fresh_delivery_is_not_reclaimed(client, worker_factory):
    """还在租约期内、可能正在投递的任务，不能被别的 worker 抢走。"""
    delivery_id = _prepare(client)
    _mark_as_claimed_by_dead_worker(delivery_id, seconds_ago=5)

    with respx.mock:
        route = respx.post(TARGET).mock(return_value=httpx.Response(200))
        processed = worker_factory(lease_seconds=300).run_once()

    # 没被回收，所以这一轮什么都没干
    assert processed == 0
    assert not route.called
    assert client.get(f"/api/deliveries/{delivery_id}").json()["status"] == "delivering"


def test_reclaim_clears_claimed_at(client, worker_factory):
    delivery_id = _prepare(client)
    _mark_as_claimed_by_dead_worker(delivery_id, seconds_ago=600)

    with respx.mock:
        respx.post(TARGET).mock(return_value=httpx.Response(500))
        worker_factory(lease_seconds=60).run_once()

    with db.session_scope() as session:
        delivery = session.get(models.Delivery, delivery_id)
        # 失败重试时也要把 claimed_at 清掉，否则下一轮会被误判成僵死
        assert delivery.claimed_at is None
        assert delivery.status == "pending"


def test_worker_sets_claimed_at_while_delivering(client, worker_factory):
    """认领时必须写 claimed_at，否则租约机制无从判断。"""
    _prepare(client)

    with respx.mock:
        respx.post(TARGET).mock(return_value=httpx.Response(200))
        worker = worker_factory()
        claimed = worker._claim(limit=10)

    assert len(claimed) == 1
    with db.session_scope() as session:
        row = session.scalars(select(models.Delivery)).first()
        assert row.claimed_at is not None
