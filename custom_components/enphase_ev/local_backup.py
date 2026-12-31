"""Observed backup intervals. Never use these estimates to authorize controls."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from homeassistant.util import dt as dt_util

from .availability import deadline, expired
from .local_backup_store import MAX_INTERVALS, BackupInterval, BackupStore

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .api_models import LiveStatusFrame
    from .live_status import LocalRelay


class BackupMonitor:
    """Keep only continuous, corroborated observations from one gateway."""

    def __init__(self, publish: Callable[[], None]) -> None:
        self._publish = publish
        self._expiry: asyncio.TimerHandle | None = None
        self.serial: str | None = None
        self.history: tuple[BackupInterval, ...] = ()
        self._store: BackupStore | None = None
        self._monitor_identity: Callable[[], str | None] | None = None
        self.reset()

    async def async_setup_store(
        self,
        hass: HomeAssistant,
        entry_id: str,
        site_id: str,
        monitor_identity: Callable[[], str | None],
    ) -> None:
        """Merge persisted observations with any completed during startup."""
        store = BackupStore(hass, entry_id, site_id)
        if not await store.load():
            return
        self._store = store
        self._monitor_identity = monitor_identity
        serial = monitor_identity()
        if self.serial is None or self.serial != serial:
            self.select(serial)
            return
        restored = store.select(self.serial)
        if self.history:
            cutoff = self.history[0].start
            self.history = (
                *(row for row in restored if row.end <= cutoff),
                *self.history,
            )[-MAX_INTERVALS:]
            store.update(self.history)
        else:
            self.history = restored

    async def async_close_store(self) -> None:
        self._monitor_identity = None
        store, self._store = self._store, None
        if store:
            await store.close()

    def sync_identity(self, fallback: Callable[[], str | None]) -> None:
        """Never let an EVSE or a preferred but ambiguous gateway erase history."""
        if self._monitor_identity:
            self.select(self._monitor_identity())
        elif self.history:
            self.select(fallback())

    def reset(self) -> None:
        self.start: datetime | None = None
        self.closed: datetime | None = None
        self.active = False
        self._outage: bool | None = None
        self._commanded_open = False
        self.requested_at: datetime | None = None
        self.clear_power()

    def clear_power(self) -> None:
        if self._expiry is not None:
            self._expiry.cancel()
            self._expiry = None
        self.power: dict[str, object] = {}
        self._samples: deque[tuple[float, float]] = deque(maxlen=25)
        self._epoch: object | None = None

    def select(self, serial: str | None) -> None:
        if self.serial != serial:
            self.reset()
            self.history = ()
            self.serial = serial
            if self._store and serial:
                self.history = self._store.select(serial)

    def command(self, serial: str, mode: str, at: datetime) -> None:
        # The accepted command is evidence of intent only, never of relay position.
        if self.serial is None and self._store is None:
            self.select(serial)
        if self.serial == serial and (
            self.start is None or (mode == "off_grid" and at <= self.start)
        ):
            self.requested_at = at if mode == "off_grid" else None

    def record_context(self, checked: datetime, outage: bool | None) -> None:
        """Only use checks started and completed during the same open interval."""
        if (
            self.start is not None
            and self.closed is None
            and checked >= self.start
            and outage is not None
            and self._outage is not True
        ):
            self._outage = outage

    @property
    def cause(self) -> str:
        if self._outage is True:
            return "utility_outage"
        if (
            self._outage is False
            and self._commanded_open
            and self.requested_at
            and self.start
            and timedelta(0) <= self.start - self.requested_at <= timedelta(minutes=2)
        ):
            return "user_commanded"
        return "unknown"

    def observe(self, relay: LocalRelay) -> None:
        self.select(relay.serial)
        now = relay.received_at
        if relay.mode == "on_grid":
            if self.start is None:
                return
            self.clear_power()
            if self.active and self.closed is None:
                self.closed = now
                return
            if self.closed and self.closed > self.start and now > self.closed:
                # Publish a new bounded snapshot only on confirmed reconnection.
                interval = BackupInterval(self.start, self.closed, self.cause)
                self.history = (*self.history, interval)[-MAX_INTERVALS:]
                if self._store:
                    self._store.update(self.history)
            self.reset()
            return

        self.closed = None
        islanded = relay.details.islanded
        if islanded is False or (self.start is not None and now <= self.start):
            self.reset()
            return
        self._commanded_open |= relay.details.commanded == "open"
        if self.start is None:
            self.start = now
        elif islanded:
            self.active = True

    def _expire_power(self) -> None:
        self.clear_power()
        self._publish()

    def sample(
        self, serial: str | None, frame: LiveStatusFrame | None, interval: int
    ) -> None:
        """Only smooth post-transition readings from one uninterrupted meter epoch."""
        if (
            not self.active
            or self.closed
            or serial != self.serial
            or frame is None
            or frame.gateway_energy is None
            or self.start is None
            or frame.received_at < self.start
            or frame.gateway_energy.timestamp < self.start.timestamp()
            or frame.battery_w is None
            or frame.home_w is None
            or frame.solar_w is None
            or frame.grid_w is None
            or abs(frame.grid_w) > 50
        ):
            self.clear_power()
            return
        batteries = frame.gateway_batteries
        if not batteries or not batteries.members:
            self.clear_power()
            return
        until = deadline(*(member.reported_at for member in batteries.members.values()))
        assert until is not None
        if expired(until) or frame.received_at >= until:
            self.clear_power()
            return
        stamp = frame.gateway_energy.timestamp
        if self._epoch is not frame.gateway_energy.epoch or (
            self._samples and not 0 < stamp - self._samples[-1][0] <= 2 * interval
        ):
            self.clear_power()
            self._epoch = frame.gateway_energy.epoch
        if self._expiry is not None:
            self._expiry.cancel()
        self._expiry = asyncio.get_running_loop().call_later(
            (until - dt_util.utcnow()).total_seconds(), self._expire_power
        )
        self._samples.append((stamp, frame.battery_w))
        while self._samples[0][0] < stamp - 120:
            self._samples.popleft()
        self.power = {
            "backup_solar_w": round(frame.solar_w, 1),
            "backup_load_w": round(frame.home_w, 1),
            "backup_battery_discharge_w": round(max(0.0, frame.battery_w), 1),
        }
        energy = batteries.energy
        if (
            energy.available_kwh is None
            or energy.received_at < self.start
            or (frame.received_at - energy.received_at).total_seconds() > 60
        ):
            return
        self.power["backup_available_energy_kwh"] = energy.available_kwh
        if energy.reserved_kwh is not None:
            self.power["backup_reserved_energy_kwh"] = energy.reserved_kwh
        mean = sum(w for _, w in self._samples) / len(self._samples)
        if (
            stamp - self._samples[0][0] >= 30
            and mean >= 50
            and frame.battery_w >= 50
            and energy.available_kwh > 0
        ):
            self.power["estimated_backup_minutes"] = int(
                energy.available_kwh * 60000 / mean
            )

    def attributes(self, reading: LocalRelay) -> dict[str, object]:
        result: dict[str, object] = {
            "mains_admin_state": reading.details.commanded,
            "mains_oper_state": "open" if reading.mode == "off_grid" else "closed",
            "battery_grid_mode": reading.details.battery,
            "solar_grid_mode": reading.details.solar,
        }
        if self.history:
            last = self.history[-1]
            result.update(
                last_grid_reconnected_utc=last.end.isoformat(),
                last_backup_duration_seconds=int(
                    (last.end - last.start).total_seconds()
                ),
                last_backup_cause=last.cause,
            )
        if reading.mode == "off_grid":
            result["backup_status"] = "active" if self.active else "unconfirmed"
            result["off_grid_cause"] = self.cause if self.active else "unknown"
            if self.active and self.start:
                result.update(
                    backup_observed_since_utc=self.start.isoformat(),
                    backup_duration_seconds=int(
                        (reading.received_at - self.start).total_seconds()
                    ),
                    **self.power,
                )
        else:
            result["backup_status"] = (
                "confirming_reconnection" if self.closed else "on_grid"
            )
        return result
