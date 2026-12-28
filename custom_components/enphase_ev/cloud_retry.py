"""Shared Retry-After parsing for independent cloud endpoint caches."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
import random
import time
from typing import TypeGuard

import aiohttp
from homeassistant.util import dt as dt_util

HEMS_BEARER_ENDPOINTS = (
    "hems_devices",
    "hems_heatpump_state",
    "hems_energy_consumption",
)


def active_retry_deadline(value: object, now: float) -> TypeGuard[float]:
    """Accept only future UTC timestamps before the start of year 10000."""
    return isinstance(value, (int, float)) and now < value < 253402300800


def active_hems_deadlines(raw: object, now: float) -> dict[str, float]:
    """Read only known, future provider waits representable as UTC timestamps."""
    if not isinstance(raw, dict):
        return {}
    return {
        key: deadline
        for key in HEMS_BEARER_ENDPOINTS
        if active_retry_deadline(deadline := raw.get(key), now)
    }


@dataclass(frozen=True, slots=True)
class ReadCooldown:
    """Carry a provider deadline and its failure count within one process."""

    until: float
    failures: int

    @classmethod
    def active(cls, deadline: object, failures: int) -> ReadCooldown | None:
        if isinstance(deadline, (int, float)) and deadline > time.monotonic():
            return cls(float(deadline), failures)
        return None

    @property
    def utc_deadline(self) -> datetime | None:
        now: datetime = dt_util.utcnow()
        try:
            return now + timedelta(seconds=self.until - time.monotonic())
        except OverflowError:
            return None


def site_read_delay(error: object, failures: int, delay: float) -> float:
    """Allow one early poll after a connection loss, before provider limits."""
    if isinstance(error, aiohttp.ClientPayloadError):
        error = error.__cause__
    if (
        failures == 1
        and isinstance(
            error, (aiohttp.ClientConnectionError, ConnectionError, TimeoutError)
        )
        and not isinstance(
            error, (aiohttp.ClientSSLError, aiohttp.ServerFingerprintMismatch)
        )
    ):
        return min(delay, 30.0)
    return delay


def transient_read_error(error: BaseException) -> bool:
    """Permit cached display on transport or server outages, never TLS failures."""
    if isinstance(error, (aiohttp.ClientSSLError, aiohttp.ServerFingerprintMismatch)):
        return False
    if isinstance(error, aiohttp.ClientResponseError):
        return error.status in (408, 429) or 500 <= error.status < 600
    return isinstance(
        error,
        (
            aiohttp.ClientConnectionError,
            aiohttp.ClientPayloadError,
            ConnectionError,
            TimeoutError,
        ),
    )


def is_transport_failure(error: BaseException | None) -> bool:
    """Recognize retryable transport errors without treating HTTP status as transport."""
    # Some clients expose only a generic ClientError. For subclasses use the
    # same transport criteria as cached reads, excluding TLS and invalid URLs.
    return type(error) is aiohttp.ClientError or (
        error is not None
        and not isinstance(error, aiohttp.ClientResponseError)
        and transient_read_error(error)
    )


def transient_backoff_delay(
    failures: int,
    *,
    max_multiplier: float = 1.1,
    capped_range: tuple[float, float] = (810.0, 900.0),
) -> float:
    """Jitter the first four exponential delays, then resample within the cap."""
    if failures >= 5:
        return random.uniform(*capped_range)
    return float(60.0 * 2 ** max(failures - 1, 0) * random.uniform(1.0, max_multiplier))


def retry_after_seconds(
    value: str | None, *, now: datetime | None = None
) -> float | None:
    """Return a nonnegative HTTP retry delay, or None for an invalid header."""

    if not value:
        return None
    try:
        return max(0.0, float(int(value)))
    except (ValueError, OverflowError):
        pass
    try:
        deadline = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=dt_util.UTC)
    current = now if now is not None else dt_util.utcnow()
    if current.tzinfo is None:
        current = current.replace(tzinfo=dt_util.UTC)
    return max(0.0, (deadline - current).total_seconds())


def token_retry_seconds(value: str | None, *, now: datetime) -> float | None:
    """Preserve fractional waits on the session token endpoint only."""
    delay = retry_after_seconds(value, now=now)
    if delay is None:
        try:
            delay = float(value or "0")
        except ValueError:
            return None
    timestamp = now.timestamp()
    return delay if active_retry_deadline(timestamp + delay, timestamp) else None


def retry_after_delay(
    error: BaseException, *, now: datetime | None = None
) -> float | None:
    """Read an HTTP retry deadline, including explicitly wrapped cloud errors."""

    current: BaseException | None = error
    seen: set[int] = set()
    for _ in range(8):
        if current is None or id(current) in seen:
            return None
        seen.add(id(current))
        if isinstance(current, aiohttp.ClientResponseError) and current.headers:
            return retry_after_seconds(
                current.headers.get("Retry-After")
                or current.headers.get("retry-after"),
                now=now,
            )
        if isinstance(retry_after := getattr(current, "retry_after", None), str):
            return retry_after_seconds(retry_after, now=now)
        current = current.__cause__
    return None


def live_status_retry_delay(error: BaseException) -> float | None:
    """Honor provider deadlines and cool down Live Status on a headerless 429."""
    delay = retry_after_delay(error)
    if (
        delay is None
        and isinstance(error, aiohttp.ClientResponseError)
        and error.status == 429
    ):
        return 120.0
    return delay


def hems_retry_delay(error: BaseException) -> float | None:
    """Limit HEMS waits to deadlines the entry can persist in UTC."""
    now = dt_util.utcnow()
    delay = retry_after_delay(error, now=now)
    timestamp = now.timestamp()
    return (
        delay if delay and active_retry_deadline(timestamp + delay, timestamp) else None
    )
