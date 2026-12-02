import dataclasses

from tests.helpers import add_destination, create_source, post_webhook


def test_accepts_signed_webhook_and_fans_out(client):
    source = create_source(client, "stripe")
    add_destination(client, "stripe", "https://a.test/hook")
    add_destination(client, "stripe", "https://b.test/hook")

    response = post_webhook(client, slug="stripe", secret=source["secret"])

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["status"] == "accepted"
    assert body["fanout"] == 2
    assert len(body["delivery_ids"]) == 2

    deliveries = client.get("/api/deliveries").json()
    assert len(deliveries) == 2
    assert {d["status"] for d in deliveries} == {"pending"}


def test_duplicate_idempotency_key_does_not_fan_out_twice(client):
    source = create_source(client, "stripe")
    add_destination(client, "stripe")

    first = post_webhook(
        client, slug="stripe", secret=source["secret"], idempotency_key="evt_123"
    )
    second = post_webhook(
        client, slug="stripe", secret=source["secret"], idempotency_key="evt_123"
    )

    assert first.status_code == 202
    assert second.status_code == 200
    assert second.json()["status"] == "duplicate"
    assert second.json()["event_id"] == first.json()["event_id"]

    assert len(client.get("/api/deliveries").json()) == 1
    assert len(client.get("/api/events").json()) == 1


def test_same_body_without_key_is_deduplicated_by_digest(client):
    source = create_source(client, "stripe")
    add_destination(client, "stripe")

    first = post_webhook(client, slug="stripe", secret=source["secret"])
    second = post_webhook(client, slug="stripe", secret=source["secret"])

    assert first.status_code == 202
    assert second.status_code == 200
    assert second.json()["status"] == "duplicate"


def test_different_idempotency_keys_are_separate_events(client):
    source = create_source(client, "stripe")
    add_destination(client, "stripe")

    first = post_webhook(
        client, slug="stripe", secret=source["secret"], idempotency_key="evt_1"
    )
    second = post_webhook(
        client, slug="stripe", secret=source["secret"], idempotency_key="evt_2"
    )

    assert first.json()["event_id"] != second.json()["event_id"]
    assert len(client.get("/api/events").json()) == 2


def test_bad_signature_is_rejected_and_not_persisted(client):
    source = create_source(client, "stripe")
    add_destination(client, "stripe")

    response = post_webhook(
        client, slug="stripe", secret=source["secret"], signature="sha256=deadbeef"
    )

    assert response.status_code == 401
    assert client.get("/api/events").json() == []
    assert client.get("/api/deliveries").json() == []


def test_replay_with_old_timestamp_is_rejected(client):
    source = create_source(client, "stripe")
    add_destination(client, "stripe")

    response = post_webhook(
        client, slug="stripe", secret=source["secret"], timestamp=1_600_000_000
    )

    assert response.status_code == 401


def test_unknown_source_returns_404(client):
    response = post_webhook(client, slug="nobody", secret="whatever")
    assert response.status_code == 404


def test_no_destinations_still_accepts(client):
    source = create_source(client, "stripe")

    response = post_webhook(client, slug="stripe", secret=source["secret"])

    assert response.status_code == 202
    assert response.json()["fanout"] == 0
    # 事件记下来了，只是没有投递任务
    assert len(client.get("/api/events").json()) == 1


def test_payload_too_large_is_rejected(application, client):
    source = create_source(client, "stripe")
    application.state.settings = dataclasses.replace(
        application.state.settings, max_body_bytes=16
    )

    response = post_webhook(
        client, slug="stripe", secret=source["secret"], payload=b'{"a":"' + b"x" * 100 + b'"}'
    )

    assert response.status_code == 413


def test_replay_endpoint_requeues_dead_delivery(client):
    source = create_source(client, "stripe")
    add_destination(client, "stripe")
    delivery_id = post_webhook(client, slug="stripe", secret=source["secret"]).json()[
        "delivery_ids"
    ][0]

    response = client.post(f"/api/deliveries/{delivery_id}/replay")

    assert response.status_code == 200
    assert response.json()["status"] == "pending"
