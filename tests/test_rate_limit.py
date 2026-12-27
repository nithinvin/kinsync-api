"""Tests for internal.rate_limit."""

import pytest
from fastapi import Request

from internal.rate_limit import (
    RateLimiter,
    RateLimitExceeded,
    RedeemAttempts,
    get_client_address,
)


class FakeClock:
    """A clock that moves only when a test says so."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(name='clock')
def fixture_clock() -> FakeClock:
    """A clock under the control of the test."""
    return FakeClock()


def _request_from(host: str | None) -> Request:
    """Build a request that comes from the given address."""
    client = (host, 1234) if host is not None else None
    return Request({'type': 'http', 'client': client, 'headers': []})


def test_limiter_refuses_until_oldest_attempt_leaves_window(clock: FakeClock) -> None:
    """Happy and error path: the window slides, and Retry-After is rounded up."""
    limiter = RateLimiter(2, 60, clock)
    limiter.acquire('a')
    clock.now += 10.5
    limiter.acquire('a')

    with pytest.raises(RateLimitExceeded) as refusal:
        limiter.acquire('a')

    assert refusal.value.headers == {'Retry-After': '50'}
    clock.now += 49.5
    limiter.acquire('a')


def test_limiter_counts_keys_separately(clock: FakeClock) -> None:
    """Edge case: one key at its limit does not affect another."""
    limiter = RateLimiter(1, 60, clock)
    limiter.acquire('a')

    limiter.acquire('b')

    with pytest.raises(RateLimitExceeded):
        limiter.acquire('a')


def test_released_attempt_does_not_count(clock: FakeClock) -> None:
    """Edge case: releasing gives the attempt back; releasing an unknown key does nothing."""
    limiter = RateLimiter(1, 60, clock)
    limiter.acquire('a')
    limiter.release('a')
    limiter.release('a')
    limiter.release('unknown')

    limiter.acquire('a')


def test_idle_keys_are_forgotten(clock: FakeClock) -> None:
    """Edge case: old keys do not stay in memory, recent ones do."""
    limiter = RateLimiter(1, 60, clock)
    limiter.acquire('old')
    clock.now += 30
    limiter.acquire('recent')
    clock.now += 30

    limiter.acquire('new')

    assert set(limiter._attempts) == {'recent', 'new'}  # pylint: disable=protected-access


def test_redeem_attempts_are_limited_per_address() -> None:
    """Error path: many profiles behind one address share a limit of twenty failures."""
    attempts = RedeemAttempts()
    for number in range(20):
        attempts.start(f'profile-{number}', '192.0.2.1')

    for _ in range(6):
        with pytest.raises(RateLimitExceeded):
            attempts.start('another-profile', '192.0.2.1')

    # The refused attempts were not counted against the profile.
    attempts.start('another-profile', '192.0.2.2')


@pytest.mark.parametrize(
    ('host', 'expected'),
    [
        ('192.0.2.7', '192.0.2.7'),
        ('2001:db8:1:2:3:4:5:6', '2001:db8:1:2::/64'),
        ('testclient', 'testclient'),
        (None, 'unknown'),
    ],
)
def test_client_address(host: str | None, expected: str) -> None:
    """IPv6 addresses are grouped by /64; anything that is not an address is used as it is."""
    assert get_client_address(_request_from(host)) == expected
