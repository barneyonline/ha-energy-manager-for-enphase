"""Local IQ Battery reserve observations, independent of cloud write ownership."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Callable, NamedTuple

import aiohttp

if TYPE_CHECKING:
    from .control_updates import ControlUpdate
    from .coordinator import EnphaseCoordinator
    from .local_gateway import GatewayScope, LocalGateway


_IDLE_INTERVAL_SECONDS = 30
_PENDING_INTERVAL_SECONDS = 5
_READING_TTL_SECONDS = 40


def reserve_update(coord: EnphaseCoordinator) -> ControlUpdate | None:
    """Include profile changes that hold the reserve as a related control."""
    controls = getattr(coord, "control_updates", None)
    return controls.owner_for(("battery_reserve", None)) if controls else None


class ReserveReading(NamedTuple):
    configured: float
    adjusted: float

    @classmethod
    def parse(cls, payload: object) -> ReserveReading:
        """Only the controller's percentages describe the effective reserve."""
        if not isinstance(payload, dict):
            raise ValueError

        def percent(value: object) -> float:
            if (
                isinstance(value, bool)
                or not isinstance(value, (float, int))
                or not 0 <= value <= 100
            ):
                raise ValueError
            return float(value)

        return cls(
            percent(payload.get("configured_backup_soc")),
            percent(payload.get("adjusted_backup_soc")),
        )


class LocalReserve:
    """Keep a short-lived controller reading for the existing reserve number."""

    def __init__(self, coord: EnphaseCoordinator, gateway: LocalGateway) -> None:
        self.coord = coord
        self.gateway = gateway
        self._task: asyncio.Task[None] | None = None
        self._scope: GatewayScope | None = None
        self._reading: ReserveReading | None = None
        self._last_read_started_at = float("-inf")
        self._observed_update: ControlUpdate | None = None

    def subscribe(self, publish: Callable[[], None]) -> Callable[[], None]:
        """Only the site's Battery Reserve number needs this stream."""
        self.stop()
        task = self.coord.hass.async_create_background_task(
            self.monitor(publish), "enphase_local_reserve", eager_start=False
        )
        self._task = task

        def remove() -> None:
            if self._task is task:
                self.stop()

        return remove

    def stop(self) -> None:
        if self._task:
            self.gateway.retire_observation(self._task)
            self._task = None
        self._reading = None
        self._scope = None
        self._observed_update = None

    @property
    def reading(self) -> ReserveReading | None:
        if (
            self._reading
            and time.monotonic() - self._last_read_started_at < _READING_TTL_SECONDS
            and self.gateway.reserve_scope(self.coord) == self._scope
        ):
            return self._reading
        return None

    def snapshot(
        self, update: ControlUpdate | None
    ) -> tuple[ReserveReading | None, bool]:
        """Validate freshness once for the reading and its confirmation flag."""
        reading = self.reading
        return reading, bool(
            reading
            and update
            and update is self._observed_update
            and update.status in ("pending", "confirmed", "unconfirmed")
            and reading.configured
            == reading.adjusted
            == update.requested.get("reserve")
        )

    async def monitor(self, publish: Callable[[], None]) -> None:
        while self.coord.runtime_active:
            started = time.monotonic()
            await self.poll(started, publish)
            if self.coord.runtime_active:
                await asyncio.sleep(
                    max(0, started + _PENDING_INTERVAL_SECONDS - time.monotonic())
                )

    async def poll(self, started: float, publish: Callable[[], None]) -> None:
        update = reserve_update(self.coord)
        scope = self.gateway.reserve_scope(self.coord)
        previous = self._reading
        if scope is None:
            self._reading = None
            self._scope = None
        else:
            if (
                scope == self._scope
                and started - self._last_read_started_at < _IDLE_INTERVAL_SECONDS
                and (
                    update is self._observed_update
                    and (not update or update.status != "pending")
                )
            ):
                return
            eligible_update = update
            if (
                update
                and update.submitting
                and not self.coord.battery_runtime.awaiting_reserve_readback(update)
            ):
                eligible_update = None
            try:
                self._reading = await self.gateway.read_reserve(self.coord, scope)
            except (ValueError, OSError, aiohttp.ClientError):
                self._reading = None
            self._scope = scope
            self._last_read_started_at = started
            self._observed_update = eligible_update
        if self.coord.runtime_active and (previous or self._reading):
            publish()
