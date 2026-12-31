"""Read-only IQ Gateway scheduler diagnostics shared by existing sensors."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
import re
from typing import TYPE_CHECKING

from homeassistant.util import dt as dt_util

from .local_health import local_feed, notify_listeners
from .local_export_activity import parse_pel_active

if TYPE_CHECKING:
    from .coordinator import EnphaseCoordinator

PATH = "/ivp/sc/status"
_FRESH_SECONDS = 40
_VERSION = re.compile(r" +\([0-9]+\.[0-9]+\.[0-9]+\)$")


@dataclass(frozen=True, slots=True)
class SchedulerStatus:
    """Independent observations with no authority over control decisions."""

    serial: str
    received: datetime = field(compare=False)
    profile_name: str | None
    pel_active: bool | None
    disconnect_state: str | None


def _name(value: object) -> str | None:
    """Accept bounded display labels only, never IDs or unstructured messages."""
    if (
        not isinstance(value, str)
        or not value.isprintable()
        or not re.fullmatch(r"[\w .,():/&+%\-]{1,160}", value)
        or not any(c.isalpha() for c in value)
        or re.search(
            r"\d{10}|[\w-]{40}|[a-fA-F0-9]{8}(?:-?[a-fA-F0-9]{4}){3}-?[a-fA-F0-9]{12}",
            value,
        )
    ):
        return None
    return " ".join(value.split())


def parse_scheduler(serial: str, payload: object) -> SchedulerStatus | None:
    """Read only independently validated fields from the paired scheduler."""
    if not isinstance(payload, dict) or payload.get("err") or payload.get("error"):
        return None
    profile = payload.get("profile")
    name = _name(profile.get("profile_name")) if isinstance(profile, dict) else None
    disco = payload.get("disco")
    status = disco.get("status") if isinstance(disco, dict) else None
    state = status.lower() if status in ("Open", "Closed") else None
    active = parse_pel_active(payload.get("events"))
    if name is None and state is None and active is None:
        return None
    return SchedulerStatus(serial, dt_util.utcnow(), name, active, state)


class SchedulerFeed:
    """Share one bounded read per health cycle, expiring stalled observations."""

    def __init__(self) -> None:
        self.listeners: set[Callable[[], None]] = set()
        self.sample: SchedulerStatus | None = None
        self._expiry: asyncio.TimerHandle | None = None
        self._generation = 0

    def subscribe(self, listener: Callable[[], None]) -> Callable[[], None]:
        self.listeners.add(listener)
        return lambda: self.listeners.discard(listener)

    def clear(self) -> None:
        """Retire pending reads and discard the previous sample."""
        self._generation += 1
        self._publish(None)

    async def poll(self, serial: str, fetch: Callable[[], Awaitable[object]]) -> bool:
        """Return whether a completed attempt needs the gateway's retry delay."""
        if not self.listeners:
            return False
        generation = self._generation
        payload = await fetch()
        if generation != self._generation or not self.listeners:
            return False
        sample = parse_scheduler(serial, payload)
        self._publish(sample)
        return sample is None

    def _publish(self, sample: SchedulerStatus | None) -> None:
        if self._expiry is not None:
            self._expiry.cancel()
            self._expiry = None
        previous = self.sample
        self.sample = sample
        if sample is not None:
            self._expiry = asyncio.get_running_loop().call_later(
                _FRESH_SECONDS, self._publish, None
            )
        if sample != previous:
            notify_listeners(self.listeners, "scheduler")


def scheduler_for(coord: EnphaseCoordinator) -> SchedulerFeed | None:
    return local_feed(coord, "scheduler_status", SchedulerFeed)


def current_scheduler(coord: EnphaseCoordinator) -> SchedulerStatus | None:
    feed = scheduler_for(coord)
    if (
        feed
        and (sample := feed.sample)
        and 0 <= (dt_util.utcnow() - sample.received).total_seconds() < _FRESH_SECONDS
        and coord.inventory_view.matches_monitor(sample.serial)
    ):
        return sample
    return None


def grid_profile_attributes(
    coord: EnphaseCoordinator, cloud_display: str | None, profile_id: object
) -> dict[str, object]:
    """Compare only display names. Activation owns revision and confirmation."""
    attrs: dict[str, object] = {}
    if not coord.grid_profile_controls_enabled or not (
        sample := current_scheduler(coord)
    ):
        return attrs
    if sample.profile_name:
        attrs["local_profile_name"] = sample.profile_name
        if cloud_display != profile_id and (cloud := _name(cloud_display)):
            attrs["local_profile_name_matches"] = (
                _VERSION.sub("", cloud).casefold() == sample.profile_name.casefold()
            )
    if sample.disconnect_state:
        attrs["local_disconnect_state"] = sample.disconnect_state
    return attrs
