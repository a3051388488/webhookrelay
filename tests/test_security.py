import pytest

from app import security


def test_sign_and_verify_roundtrip():
    body = b'{"amount": 100}'
    timestamp = "1700000000"
    signature = security.sign("topsecret", timestamp, body)

    assert security.verify(
        "topsecret", signature, timestamp, body, tolerance_seconds=300, now=1700000000
    )

    # 篡改 body 必然失败
    assert not security.verify(
        "topsecret",
        signature,
        timestamp,
        b'{"amount": 999}',
        tolerance_seconds=300,
        now=1700000000,
    )


def test_wrong_secret_rejected():
    body = b"{}"
    timestamp = "1700000000"
    signature = security.sign("secret-a", timestamp, body)

    assert not security.verify(
        "secret-b", signature, timestamp, body, tolerance_seconds=300, now=1700000000
    )


def test_stale_timestamp_rejected():
    body = b"{}"
    timestamp = "1700000000"
    signature = security.sign("s", timestamp, body)

    # 一小时后才到达：超过 300 秒窗口，视为重放
    assert not security.verify(
        "s", signature, timestamp, body, tolerance_seconds=300, now=1700003600
    )


def test_future_timestamp_rejected():
    body = b"{}"
    timestamp = "1700000000"
    signature = security.sign("s", timestamp, body)

    assert not security.verify(
        "s", signature, timestamp, body, tolerance_seconds=300, now=1699996000
    )


@pytest.mark.parametrize(
    "signature,timestamp",
    [
        (None, "1700000000"),
        ("sha256=deadbeef", None),
        ("sha256=deadbeef", "not-a-number"),
        ("", ""),
    ],
)
def test_malformed_headers_rejected(signature, timestamp):
    assert not security.verify(
        "s", signature, timestamp, b"{}", tolerance_seconds=300, now=1700000000
    )
