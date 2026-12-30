"""Shared local scheduler readback for the existing battery controls."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
import logging
from typing import TYPE_CHECKING

import aiohttp
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval

from .availability import deadline, expired
from .const import (
    BatteryOverride,
    DOMAIN,
    OPT_LOCAL_BATTERY_CONTROL,
    OPT_LOCAL_GATEWAY_ENABLED,
)
from .labels import local_mode_label
from .local_gateway import BatteryScheduler, LocalGateway, SchedulerConflict

_LOGGER = logging.getLogger(__name__)

if TYPE_CHECKING:
    from .coordinator import EnphaseCoordinator


def local_battery(coord: EnphaseCoordinator) -> LocalBattery | None:
    runtime = getattr(coord, "export_limit_runtime", None)
    control = getattr(runtime, "local_battery", None)
    return control if isinstance(control, LocalBattery) else None


class LocalBattery:
    """One poll and one ordered command stream per paired gateway."""

    def __init__(self, coord: EnphaseCoordinator, gateway: LocalGateway) -> None:
        self.coord = coord
        self.gateway = gateway
        self.state: BatteryScheduler | None = None
        self._lock = asyncio.Lock()
        self._poll_task: asyncio.Task[None] | None = None
        self._listeners: set[Callable[[], None]] = set()
        self._cancel_interval: Callable[[], None] | None = None
        self._cancel_stop: Callable[[], None] | None = None
        self._may_be_active = False
        self._stopped = False
        self._unavailable = False
        self._last_override: int | None = None

    def subscribe(self, listener: Callable[[], None]) -> Callable[[], None]:
        if not self._listeners and self._active:
            hass = self.coord.hass
            self._cancel_interval = async_track_time_interval(
                hass, self._poll, timedelta(seconds=30)
            )
            if self._cancel_stop is None:
                self._cancel_stop = hass.bus.async_listen(
                    EVENT_HOMEASSISTANT_STOP, self.stop
                )
            self._poll()
        self._listeners.add(listener)

        def remove() -> None:
            self._listeners.discard(listener)
            if not self._listeners:
                self._unsubscribe()

        return remove

    def _unsubscribe(self) -> None:
        if self._poll_task:
            self._poll_task.cancel()
            self._poll_task = None
        if self._cancel_interval:
            self._cancel_interval()
            self._cancel_interval = None

    @callback  # type: ignore[untyped-decorator]
    def stop(self, event: Event | None = None) -> None:
        self._stopped = True
        self._unsubscribe()
        if self._cancel_stop:
            self._cancel_stop()
            self._cancel_stop = None
        if self._may_be_active:
            _LOGGER.warning(
                "An IQ Gateway battery override may remain active. Check the gateway and release the override if needed"
            )
            self._may_be_active = False

    @property
    def _active(self) -> bool:
        return not self._stopped and self.coord.runtime_active

    @callback  # type: ignore[untyped-decorator]
    def _poll(self, now: datetime | None = None) -> None:
        if (
            self._active
            and not self._lock.locked()
            and (self._poll_task is None or self._poll_task.done())
        ):
            self._poll_task = self.coord.hass.async_create_background_task(
                self.refresh(), "enphase_battery_scheduler"
            )

    def allowed(self, mode: int) -> bool:
        """Apply site permissions to temporary commands independently of cloud edits."""
        if mode == BatteryOverride.RELEASE:
            return True
        coord = self.coord
        if (
            not coord.battery_write_access_confirmed
            or coord.battery_has_encharge is False
            or coord.storm_alert_active
            or coord.battery_system_task
        ):
            return False
        if mode not in (
            BatteryOverride.CHARGE_FROM_GRID,
            BatteryOverride.DISCHARGE_TO_GRID,
        ):
            return True
        valid_until = deadline(coord.battery_grid_mode_verified_at)
        if (
            coord.battery_settings_read_failed
            or valid_until is None
            or expired(valid_until)
        ):
            return False
        if mode == BatteryOverride.DISCHARGE_TO_GRID:
            return coord.battery_discharge_to_grid_allowed is True

        # AI can lock edits to the saved permission while still allowing charging.
        ai_managed = (
            coord.battery_profile == "ai_optimisation"
            and coord.battery_cfg_control_show is True
        )
        return (
            self.state is not None
            and self.state.charge_from_grid_allowed is True
            and coord.battery_charge_from_grid_allowed is True
            and coord.battery_charge_from_grid_enabled is True
            and (ai_managed or coord.charge_from_grid_control_available)
        )

    def _authorize(self, mode: int, dispatch: bool) -> None:
        entry = self.coord.config_entry
        if (
            not self._active
            or not entry
            or not entry.options.get(OPT_LOCAL_GATEWAY_ENABLED)
            or not entry.options.get(OPT_LOCAL_BATTERY_CONTROL)
            or not self.allowed(mode)
        ):
            raise ValueError
        if dispatch and mode != BatteryOverride.RELEASE:
            self._may_be_active = True

    @property
    def released(self) -> bool:
        """Only a verified release lets the saved profile take effect."""
        return self.state is not None and self.state.override == BatteryOverride.RELEASE

    @property
    def grid_charge_override(self) -> bool | None:
        """Only interpret mode 2 when the gateway confirms its meaning."""
        if (
            not self.state
            or BatteryOverride.CHARGE_FROM_GRID not in self.state.supported
        ):
            return None
        return self.state.override == BatteryOverride.CHARGE_FROM_GRID

    @property
    def modes(self) -> dict[str, BatteryOverride]:
        state = self.state
        if not state:
            return {}
        modes = {
            BatteryOverride.RELEASE: local_mode_label(
                BatteryOverride.RELEASE, self.coord.hass
            )
        }
        if self.released or state.override in state.supported:
            for mode in state.supported:
                if self.allowed(mode) or mode == state.override:
                    modes[mode] = local_mode_label(mode, self.coord.hass)
        return {label: mode for mode, label in modes.items()}

    @property
    def current_label(self) -> str | None:
        if not self.state:
            return None
        override = self.state.override
        return next(
            (label for label, code in self.modes.items() if code == override), None
        )

    @property
    def attributes(self) -> dict[str, object]:
        return {
            "local_battery_control": True,
            "acb_current_mode": self.state.current if self.state else None,
            "acb_debug_mode": self.state.override if self.state else None,
            "gateway_charge_from_grid_allowed": (
                self.state.charge_from_grid_allowed if self.state else None
            ),
            "cloud_system_profile": self.coord.battery_profile,
            "cloud_charge_from_grid_enabled": self.coord.battery_charge_from_grid_enabled,
        }

    def _record(
        self, reading: BatteryScheduler | None, *, commanded: bool = False
    ) -> None:
        if not self._active:
            return
        self.state = reading
        if reading is None:
            if not self._unavailable:
                _LOGGER.warning("Local IQ Gateway battery scheduler unavailable")
            self._unavailable = True
            return
        if self._unavailable:
            _LOGGER.info("Local IQ Gateway battery scheduler available again")
            self._unavailable = False
        if (
            not commanded
            and self._last_override not in (None, BatteryOverride.RELEASE)
            and reading.override != self._last_override
        ):
            _LOGGER.warning(
                "IQ Gateway battery override changed unexpectedly. The gateway may have restarted or another controller changed it"
            )
        self._last_override = reading.override
        self._may_be_active = reading.override != BatteryOverride.RELEASE

    async def refresh(self) -> None:
        """Poll without ever submitting an override."""
        await self._exchange(None)

    async def set_override(
        self, mode: BatteryOverride, *, release_only: BatteryOverride | None = None
    ) -> None:
        """Submit a single request based on the mode observed by the caller."""
        await self._exchange(mode, release_only=release_only)

    async def _exchange(
        self,
        mode: BatteryOverride | None,
        *,
        release_only: BatteryOverride | None = None,
    ) -> None:
        expected = self.state.override if self.state else None
        async with self._lock:
            if mode is None and not self._active:
                return
            try:
                reading, commanded = await self.gateway.battery_scheduler(
                    self.coord.client,
                    self._authorize,
                    mode,
                    release_only=release_only,
                    expected=expected,
                )
            except asyncio.CancelledError:
                self._record(None)
                raise
            except (ValueError, OSError, aiohttp.ClientError, RecursionError) as err:
                self._record(
                    err.reading if isinstance(err, SchedulerConflict) else None
                )
                if mode is not None:
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="battery_override_unconfirmed",
                    ) from None
            else:
                self._record(reading, commanded=commanded)
            finally:
                if self._active:
                    for listener in tuple(self._listeners):
                        listener()
