from datetime import datetime

import httpx
import respx

from app.models import utcnow
from tests.helpers import add_destination, create_source, post_webhook

TARGET = "https://target.test/hook"


def _prepare(client) -> tuple[dict, str]:
    """建好 source + destination，推一条 webhook，返回 (source, delivery_id)。"""
    source = create_source(client, "stripe")
    add_destination(client, "stripe", TARGET)
    response = post_webhook(client, slug="stripe", secret=source["secret"])
    assert response.status_code == 202, response.text
    return source, response.json()["delivery_ids"][0]


def test_successful_delivery_marks_succeeded(client, worker_factory):
    _, delivery_id = _prepare(client)

    with respx.mock:
        route = respx.post(TARGET).mock(return_value=httpx.Response(200, text="ok"))
        worker = worker_factory()

        assert worker.run_once() == 1
        assert route.called

    detail = client.get(f"/api/deliveries/{delivery_id}").json()
    assert detail["status"] == "succeeded"
    assert detail["attempts"] == 1
    assert detail["last_status_code"] == 200
    assert len(detail["attempt_log"]) == 1
    assert detail["attempt_log"][0]["attempt_no"] == 1
    assert detail["next_attempt_at"] is None


def test_outbound_request_carries_valid_signature(client, worker_factory):
    source, _ = _prepare(client)

    with respx.mock:
        route = respx.post(TARGET).mock(return_value=httpx.Response(204))
        worker_factory().run_once()

    request = route.calls[0].request
    from app import security

    assert request.headers["X-Attempt"] == "1"
    assert "X-Event-Id" in request.headers
    assert "X-Delivery-Id" in request.headers
    # 下游拿到同样的签名格式，可以独立验签
    assert security.verify(
        _destination_secret(client),
        request.headers[security.SIGNATURE_HEADER],
        request.headers[security.TIMESTAMP_HEADER],
        request.content,
        tolerance_seconds=300,
    )


def test_server_error_schedules_retry(client, worker_factory):
    _, delivery_id = _prepare(client)

    with respx.mock:
        respx.post(TARGET).mock(return_value=httpx.Response(503))
        worker = worker_factory()

        assert worker.run_once() == 1
        # 退避没过期之前不会被再次认领
        assert worker.run_once() == 0

    detail = client.get(f"/api/deliveries/{delivery_id}").json()
    assert detail["status"] == "pending"
    assert detail["attempts"] == 1
    assert detail["last_status_code"] == 503
    assert detail["next_attempt_at"] is not None
    assert datetime.fromisoformat(detail["next_attempt_at"]) > utcnow()


def test_client_error_goes_straight_to_dead_letter(client, worker_factory):
    _, delivery_id = _prepare(client)

    with respx.mock:
        respx.post(TARGET).mock(return_value=httpx.Response(400, text="bad payload"))
        worker_factory().run_once()

    detail = client.get(f"/api/deliveries/{delivery_id}").json()
    # 4xx 重试也没用，直接进死信
    assert detail["status"] == "dead"
    assert detail["attempts"] == 1
    assert detail["next_attempt_at"] is None
    assert detail["attempt_log"][0]["response_snippet"] == "bad payload"


def test_network_error_is_retryable(client, worker_factory):
    _, delivery_id = _prepare(client)

    with respx.mock:
        respx.post(TARGET).mock(side_effect=httpx.ConnectError("connection refused"))
        worker_factory().run_once()

    detail = client.get(f"/api/deliveries/{delivery_id}").json()
    assert detail["status"] == "pending"
    assert "ConnectError" in detail["last_error"]


def test_exhausted_attempts_become_dead(client, worker_factory):
    _, delivery_id = _prepare(client)

    with respx.mock:
        respx.post(TARGET).mock(return_value=httpx.Response(500))
        # 只允许 1 次尝试，所以第一次失败就该进死信
        worker_factory(max_attempts=1).run_once()

    detail = client.get(f"/api/deliveries/{delivery_id}").json()
    assert detail["status"] == "dead"
    assert detail["attempts"] == 1


def test_dead_delivery_can_be_replayed_and_succeed(client, worker_factory):
    _, delivery_id = _prepare(client)

    with respx.mock:
        respx.post(TARGET).mock(return_value=httpx.Response(500))
        worker_factory(max_attempts=1).run_once()

    assert client.get(f"/api/deliveries/{delivery_id}").json()["status"] == "dead"
    client.post(f"/api/deliveries/{delivery_id}/replay")

    with respx.mock:
        route = respx.post(TARGET).mock(return_value=httpx.Response(200))
        assert worker_factory().run_once() == 1
        assert route.called

    assert client.get(f"/api/deliveries/{delivery_id}").json()["status"] == "succeeded"


def test_inactive_destination_fails_without_http_call(client, worker_factory):
    source = create_source(client, "stripe")
    destination = add_destination(client, "stripe", TARGET)
    delivery_id = post_webhook(client, slug="stripe", secret=source["secret"]).json()[
        "delivery_ids"
    ][0]

    client.delete(f"/api/sources/stripe/destinations/{destination['id']}")

    with respx.mock:
        route = respx.post(TARGET).mock(return_value=httpx.Response(200))
        worker_factory().run_once()
        assert not route.called

    detail = client.get(f"/api/deliveries/{delivery_id}").json()
    assert detail["status"] == "dead"


def _destination_secret(client) -> str:
    """从管理接口里翻出转发目标的签名密钥（真实项目不会这么暴露）。"""
    from app import db, models
    from sqlalchemy import select

    with db.session_scope() as session:
        destination = session.scalars(select(models.Destination)).first()
        return destination.secret
