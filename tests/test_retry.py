from datetime import datetime, timedelta

import pytest

from app.retry import backoff_seconds, is_retryable, next_attempt_at


def test_success_is_not_retryable():
    assert not is_retryable(status_code=200)
    assert not is_retryable(status_code=204)


@pytest.mark.parametrize("status_code", [400, 401, 403, 404, 422])
def test_client_errors_are_not_retryable(status_code):
    # 对方明确拒绝，重试没有意义
    assert not is_retryable(status_code=status_code)


@pytest.mark.parametrize("status_code", [408, 429, 500, 502, 503, 504])
def test_transient_errors_are_retryable(status_code):
    assert is_retryable(status_code=status_code)


def test_network_errors_are_retryable():
    assert is_retryable(error=TimeoutError("boom"))


def test_backoff_grows_and_is_capped():
    values = [
        backoff_seconds(attempt, base=2.0, cap=60.0, rng=lambda: 1.0)
        for attempt in range(1, 9)
    ]
    # 单调不减
    assert values == sorted(values)
    # 上限收敛到 cap
    assert max(values) == pytest.approx(60.0)


def test_backoff_has_jitter_but_never_zero():
    low = backoff_seconds(3, base=2.0, cap=3600.0, rng=lambda: 0.0)
    high = backoff_seconds(3, base=2.0, cap=3600.0, rng=lambda: 1.0)

    assert low > 0
    assert low < high
    assert high == pytest.approx(8.0)  # 2 ** 3


def test_next_attempt_at_is_in_the_future():
    now = datetime(2026, 1, 1, 12, 0, 0)
    scheduled = next_attempt_at(2, now, base=2.0, cap=3600.0, rng=lambda: 0.5)

    assert scheduled > now
    assert scheduled - now <= timedelta(seconds=4)
