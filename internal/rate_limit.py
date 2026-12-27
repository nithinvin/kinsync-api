"""In-memory rate limits for registration and pairing-code attempts.

The counters live in the process, which is enough because the service runs as a single worker.
They start empty after a restart.
"""

import ipaddress
import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status

SECONDS_PER_MINUTE = 60
SECONDS_PER_HOUR = 3600

REGISTRATIONS_PER_ADDRESS = 10
REGISTRATION_WINDOW_SECONDS = SECONDS_PER_HOUR
FAILED_REDEEMS_PER_PROFILE = 5
FAILED_REDEEMS_PER_ADDRESS = 20
REDEEM_WINDOW_SECONDS = 15 * SECONDS_PER_MINUTE

IPV6_SUBSCRIBER_PREFIX = 64


class RateLimitExceeded(HTTPException):
    """Answers a request with 429 and tells the client when to try again."""

    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail='Too many attempts, try again later',
            headers={'Retry-After': str(retry_after_seconds)},
        )


class RateLimiter:
    """Allows a fixed number of attempts per key within a sliding time window."""

    def __init__(
        self, limit: int, window_seconds: int, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._limit = limit
        self._window_seconds = window_seconds
        self._clock = clock
        self._attempts: dict[str, deque[float]] = {}
        self._next_cleanup_at = clock() + window_seconds

    def acquire(self, key: str) -> None:
        """Count an attempt for the key. A refused attempt is not counted.

        Raises:
            RateLimitExceeded: if the key has no attempts left in the current window.
        """
        now = self._clock()
        self._remove_idle_keys(now)
        attempts = self._attempts.setdefault(key, deque())
        while attempts and attempts[0] <= now - self._window_seconds:
            attempts.popleft()
        if len(attempts) >= self._limit:
            raise RateLimitExceeded(math.ceil(attempts[0] + self._window_seconds - now))
        attempts.append(now)

    def release(self, key: str) -> None:
        """Take back the latest attempt of the key, for example because it succeeded."""
        attempts = self._attempts.get(key)
        if attempts:
            attempts.pop()

    def _remove_idle_keys(self, now: float) -> None:
        """Forget keys without recent attempts, once per window, so memory use stays bounded."""
        if now < self._next_cleanup_at:
            return
        oldest_relevant = now - self._window_seconds
        self._attempts = {
            key: attempts
            for key, attempts in self._attempts.items()
            if attempts and attempts[-1] > oldest_relevant
        }
        self._next_cleanup_at = now + self._window_seconds


class RedeemAttempts:
    """Limits failed pairing-code attempts per caregiver profile and per address."""

    def __init__(self) -> None:
        self._by_profile = RateLimiter(FAILED_REDEEMS_PER_PROFILE, REDEEM_WINDOW_SECONDS)
        self._by_address = RateLimiter(FAILED_REDEEMS_PER_ADDRESS, REDEEM_WINDOW_SECONDS)

    def start(self, profile_key: str, address_key: str) -> None:
        """Count an attempt as failed until it succeeds.

        Counting before the database is asked keeps parallel guesses within the limit.

        Raises:
            RateLimitExceeded: if the profile or the address has no attempts left.
        """
        self._by_profile.acquire(profile_key)
        try:
            self._by_address.acquire(address_key)
        except RateLimitExceeded:
            self._by_profile.release(profile_key)
            raise

    def succeed(self, profile_key: str, address_key: str) -> None:
        """Take back an attempt that turned out to be successful."""
        self._by_profile.release(profile_key)
        self._by_address.release(address_key)


def _create_registration_limiter() -> RateLimiter:
    """Build the limit for new profiles per address."""
    return RateLimiter(REGISTRATIONS_PER_ADDRESS, REGISTRATION_WINDOW_SECONDS)


@dataclass
class RateLimits:
    """All rate limits of one running application."""

    registrations: RateLimiter = field(default_factory=_create_registration_limiter)
    redeem_attempts: RedeemAttempts = field(default_factory=RedeemAttempts)


def get_rate_limits(request: Request) -> RateLimits:
    """Return the rate limits of the running application."""
    rate_limits: RateLimits = request.app.state.rate_limits
    return rate_limits


def get_client_address(request: Request) -> str:
    """Return the key under which attempts from the caller's network are counted.

    Uvicorn takes the address from the header set by Caddy. An IPv6 subscriber usually owns a
    whole /64 network, so all of its addresses share one key.
    """
    host = request.client.host if request.client else 'unknown'
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host
    if address.version == 4:
        return str(address)
    return str(ipaddress.ip_network((address, IPV6_SUBSCRIBER_PREFIX), strict=False))


RateLimitsDependency = Annotated[RateLimits, Depends(get_rate_limits)]
ClientAddress = Annotated[str, Depends(get_client_address)]
