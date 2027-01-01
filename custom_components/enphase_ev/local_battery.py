"""Shared local scheduler readback for the existing battery controls."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
import time
from datetime import datetime, timedelta
import logging
from typing import TYPE_CHECKING

import aiohttp
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, callback
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    UnsupportedStorageVersionError,
)
from homeassistant.helpers.event import async_track_time_interval

from .availability import deadline, expired
from .const import (
    BatteryOverride,
    DOMAIN,
    OPT_LOCAL_BATTERY_CONTROL,
    OPT_LOCAL_GATEWAY_ENABLED,
)
from .battery_window import BatteryWindow, accepts_target, window_store
from .labels import local_mode_label
from .local_gateway import (
    BatteryScheduler,
    LocalGateway,
    SchedulerConflict,
    SchedulerPreparation,
    TIMED_START_RECHECK_SECONDS,
)

_LOGGER = logging.getLogger(__name__)
_POLL_SECONDS = 30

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
        self._window: BatteryWindow | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._watch: asyncio.Task[None] | None = None
        self._window_warnings: set[str] = set()
        self._loaded = False
        self._due_save_pending = False
        self._awaiting_pairing = False
        self._clear_pending = False
        assert coord.config_entry is not None
        self._store = window_store(coord.hass, coord.config_entry.entry_id)

    async def drain(self) -> None:
        """Wait for a service dispatch and its durable cleanup before replacement."""
        async with self._lock:
            pass

    def _ensure_stop_listener(self) -> None:
        if self._cancel_stop is None:
            self._cancel_stop = self.coord.hass.bus.async_listen(
                EVENT_HOMEASSISTANT_STOP, self.stop
            )

    def subscribe(self, listener: Callable[[], None]) -> Callable[[], None]:
        if not self._listeners and self._active:
            hass = self.coord.hass
            self._cancel_interval = async_track_time_interval(
                hass, self._poll, timedelta(seconds=_POLL_SECONDS)
            )
            self._ensure_stop_listener()
            self._poll()
        self._listeners.add(listener)
        unsubscribe = self.coord.export_limit_runtime.async_add_listener(listener)

        def remove() -> None:
            unsubscribe()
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
        self._cancel_timer()
        if self._watch:
            self._watch.cancel()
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
            and not self._window
            and not self._lock.locked()
            and (self._poll_task is None or self._poll_task.done())
        ):
            self._poll_task = self.coord.hass.async_create_background_task(
                self.refresh(), "enphase_battery_scheduler"
            )

    @property
    def commands_available(self) -> bool:
        return not self.gateway.monitor_only

    def _require_commands(self) -> None:
        if not self.commands_available:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="battery_override_unconfirmed",
            )

    def allowed(self, mode: int, *, check_gateway: bool = True) -> bool:
        """Apply site permissions to temporary commands independently of cloud edits."""
        if mode == BatteryOverride.RELEASE:
            return True
        return self._block_reason(mode, check_gateway=check_gateway) is None

    def _block_reason(self, mode: int, *, check_gateway: bool = True) -> str | None:
        """Explain the same permission decision used immediately before dispatch."""
        coord = self.coord
        if (
            not coord.battery_write_access_confirmed
            or coord.battery_has_encharge is False
        ):
            return "battery_access"
        if coord.storm_alert_active or coord.battery_system_task:
            return "storm_or_system_task"
        if mode not in (
            BatteryOverride.CHARGE_FROM_GRID,
            BatteryOverride.DISCHARGE_TO_GRID,
        ):
            return None
        if coord.battery_settings_read_failed:
            return "settings_unavailable"
        verified = deadline(coord.battery_grid_mode_verified_at)
        if mode == BatteryOverride.DISCHARGE_TO_GRID:
            if (
                verified is None
                or expired(verified)
                or coord.battery_discharge_to_grid_allowed is not True
            ):
                return "export_unverified"
            return None

        # Some sites omit batteryGridMode entirely. Never substitute a local
        # permission for a known restriction, stale mode or failed settings read.
        if coord.battery_grid_mode is None and verified is None:
            if coord.endpoint_family_last_success_utc("battery_settings") is None:
                return "settings_unavailable"
            if not coord.battery_runtime.settings_confirm_import_without_grid_mode:
                return "cloud_charging_unconfirmed"
        elif (
            verified is None
            or expired(verified)
            or coord.battery_charge_from_grid_allowed is not True
        ):
            return "import_unverified"
        if coord.battery_charge_from_grid_enabled is not True:
            return "cloud_charging_disabled"
        ai_managed = (
            coord.battery_profile == "ai_optimisation"
            and coord.battery_cfg_control_show is True
        )
        if not (ai_managed or coord.charge_from_grid_control_available):
            return "cloud_control_restricted"
        if check_gateway and (
            self.state is None or self.state.charge_from_grid_allowed is not True
        ):
            return "gateway_permission_unverified"
        return None

    @property
    def charge_block_reason(self) -> str | None:
        if not self.commands_available:
            return "monitor_only"
        if self._window or self._clear_pending:
            return "timed_override_pending"
        if (
            self.state is None
            or BatteryOverride.CHARGE_FROM_GRID not in self.state.supported
        ):
            return "scheduler_mode_unavailable"
        return self._block_reason(BatteryOverride.CHARGE_FROM_GRID)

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
                if mode == state.override or (not self._window and self.allowed(mode)):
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
            **(self._window.attributes if self._window else {}),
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

    def _paired_serial(self) -> str | None:
        scope = self.gateway.reserve_scope(self.coord)
        return scope.serial if scope else None

    def _on_grid(self, serial: str) -> bool:
        display = self.coord.live_status_runtime
        relay = display.local_relay if display else None
        return bool(relay and relay.serial == serial and relay.mode == "on_grid")

    def _warn_once(self, message: str) -> None:
        """Log each distinct retry failure once per timer."""
        if message not in self._window_warnings:
            self._window_warnings.add(message)
            _LOGGER.warning("%s", message)

    async def _load_window(self) -> BatteryWindow | None:
        """Treat an invalid storage envelope like an invalid timer record."""
        try:
            saved = await self._store.async_load()
        except (
            KeyError,
            TypeError,
            NotImplementedError,
            UnsupportedStorageVersionError,
        ) as err:
            raise ValueError from err
        return None if saved is None or saved == {} else BatteryWindow.restore(saved)

    async def restore(self) -> None:
        """Resume monitoring even when neither control is loaded. Never replay a start."""
        async with self._lock:
            if self._clear_pending:
                await self._forget()
            if self._loaded:
                return
            try:
                self._window = await self._load_window()
            except (OSError, HomeAssistantError):
                self._warn_once("Cannot read local battery timer. Will retry")
                self._arm(_POLL_SECONDS)
                return
            except ValueError:
                self._warn_once(
                    "Cannot restore local battery timer. Check the gateway override"
                )
                return
            self._window_warnings.clear()
            self._loaded = True
            if self._window:
                self._awaiting_pairing = True
                self._may_be_active = True
            self._arm(0)

    def _cancel_timer(self) -> None:
        if self._timer:
            self._timer.cancel()
            self._timer = None

    def _arm(self, delay: float) -> None:
        self._cancel_timer()
        if self._active and self._window_work_pending:
            self._ensure_stop_listener()
            self._timer = asyncio.get_running_loop().call_later(delay, self._wake)

    def _wake(self) -> None:
        self._timer = None
        self._watch = self.coord.hass.async_create_background_task(
            (
                self.restore()
                if not self._loaded or self._clear_pending
                else self._monitor()
            ),
            "enphase_battery_override",
        )

    async def _forget(self) -> None:
        self._window = None
        self._awaiting_pairing = False
        self._due_save_pending = False
        self._clear_pending = True
        try:
            await self._store.async_save({})
            self._clear_pending = False
            self._window_warnings.clear()
        except OSError:
            self._warn_once(
                "Could not clear saved battery timer. Check the gateway before restarting"
            )
        finally:
            self._arm(_POLL_SECONDS)

    async def _mark_due(self, window: BatteryWindow) -> BatteryWindow:
        """Keep an early stop due even if the battery level later reverses."""
        if window.expires > time.time():
            window = replace(window, expires=time.time())
            self._window = window
            await self._save_due(window)
        return window

    async def _save_due(self, window: BatteryWindow) -> None:
        self._due_save_pending = True
        try:
            await self._store.async_save(window.saved())
            self._due_save_pending = False
        except OSError:
            self._warn_once(
                "Could not save early battery release. Will retry while pending"
            )

    @property
    def _window_work_pending(self) -> bool:
        return self._window is not None or self._clear_pending or not self._loaded

    @property
    def _window_superseded(self) -> bool:
        """Only a confirmed different override ends ownership."""
        return bool(
            self._active
            and self._window
            and self.state
            and self.state.override != self._window.mode
        )

    async def _forget_if_superseded(self) -> bool:
        if not self._window_superseded:
            return False
        await self._forget()
        return True

    async def _release_window(
        self, window: BatteryWindow, *, explicit: bool = False
    ) -> None:
        """Latch a stop request before checking the scheduler and sending a release."""
        await self._mark_due(window)

        def release_guard(code: int, dispatch: bool) -> None:
            if self._paired_serial() != window.serial:
                raise ValueError
            self._authorize(code, dispatch)

        try:
            await self._exchange_locked(
                BatteryOverride.RELEASE,
                # System Profile can explicitly release an unrecognised label.
                # Automatic and switch releases require confirmed semantics.
                release_only=None if explicit else window.mode,
                expected=window.mode if explicit else None,
                authorize=release_guard,
            )
        finally:
            await self._forget_if_superseded()

    def _grid_or_permission_lost(
        self, window: BatteryWindow, *, check_gateway: bool
    ) -> bool:
        return not self._on_grid(window.serial) or not self.allowed(
            window.mode, check_gateway=check_gateway
        )

    def _unsafe_without_reading(self, window: BatteryWindow) -> bool:
        """Only no-discharge can continue without charge and reserve samples."""
        return window.requires_soc or self._grid_or_permission_lost(
            window, check_gateway=False
        )

    def _should_release(self, window: BatteryWindow, reading: BatteryScheduler) -> bool:
        return window.finished(reading) or self._grid_or_permission_lost(
            window, check_gateway=True
        )

    async def _monitor(self) -> None:
        async with self._lock:
            window = self._window
            if not window or not self._active:
                return
            next_poll = _POLL_SECONDS
            first_pairing = self._awaiting_pairing
            try:
                if self._due_save_pending:
                    await self._save_due(window)
                serial = self._paired_serial()
                # A restored window waits for its first pairing. Once observed,
                # keep a safety stop due even through a temporary loss of access.
                if serial == window.serial:
                    self._awaiting_pairing = False
                if not self._awaiting_pairing and self._grid_or_permission_lost(
                    window, check_gateway=False
                ):
                    window = await self._mark_due(window)
                if serial != window.serial:
                    self._record(None)
                    if (
                        serial is None
                        and not self._awaiting_pairing
                        and window.requires_soc
                    ):
                        await self._mark_due(window)
                    if serial is not None:
                        self._warn_once(
                            "Paired gateway changed. Check the previous gateway for an active battery override"
                        )
                        await self._forget()
                    return
                await self._exchange_locked(None)
                reading = self.state
                if reading is None or (first_pairing and self.released):
                    # A reload may have interrupted the first start readback.
                    # Keep ownership until one more read, without sending a start.
                    if first_pairing:
                        next_poll = TIMED_START_RECHECK_SECONDS
                    if reading is None and self._unsafe_without_reading(window):
                        await self._mark_due(window)
                    return
                if await self._forget_if_superseded():
                    return
                if self._should_release(window, reading):
                    try:
                        await self._release_window(window)
                    except HomeAssistantError:
                        self._warn_once(
                            "Battery release unconfirmed. Will recheck the scheduler"
                        )
            finally:
                if self._window:
                    remaining = self._window.remaining
                    self._arm(
                        min(next_poll, remaining)
                        if remaining > 0 and not self.released
                        else next_poll
                    )
                self._publish()

    async def start_timed_override(
        self, mode: BatteryOverride, minutes: int, target: int | None
    ) -> None:
        """Persist release intent after a fresh preflight and before dispatch."""
        self._require_commands()
        await self.restore()
        async with self._lock:
            self._require_commands()
            if self._window_work_pending or not self._active:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="battery_override_unconfirmed",
                )
            dispatched = False

            async def prepare(
                reading: BatteryScheduler,
            ) -> Callable[[BatteryScheduler], None]:
                serial = self._paired_serial()
                if not serial or not self._on_grid(serial):
                    raise ValueError
                window = BatteryWindow(serial, mode, time.time() + minutes * 60, target)

                def validate(sample: BatteryScheduler) -> None:
                    self._record(sample)
                    self._authorize(mode, False)
                    if (
                        window.finished(sample)
                        or target is not None
                        and not accepts_target(mode)
                    ):
                        raise ServiceValidationError(
                            translation_domain=DOMAIN,
                            translation_key="battery_override_target_unavailable",
                        )

                validate(reading)
                self._window = window
                await self._store.async_save(window.saved())
                return validate

            def authorize(code: int, dispatch: bool) -> None:
                nonlocal dispatched
                window = self._window
                if (
                    not window
                    or self._paired_serial() != window.serial
                    or not self._on_grid(window.serial)
                    or window.remaining <= 0
                ):
                    raise ValueError
                self._authorize(code, dispatch)
                dispatched = dispatch

            try:
                await self._exchange_locked(mode, prepare=prepare, authorize=authorize)
            finally:
                if self._window:
                    if dispatched and not self._active:
                        # A reload can suppress readback. Leave recovery to the next instance.
                        pass
                    elif not dispatched or self._window_superseded:
                        await self._forget()
                    elif self.state and not self._should_release(
                        self._window, self.state
                    ):
                        self._arm(min(_POLL_SECONDS, self._window.remaining))
                    else:
                        try:
                            if self.state or self._unsafe_without_reading(self._window):
                                await self._mark_due(self._window)
                        finally:
                            # Allow the same propagation delay for a failed first
                            # read as for a successful read showing released.
                            self._arm(
                                TIMED_START_RECHECK_SECONDS if self.state is None else 0
                            )
                self._publish()

    def _publish(self) -> None:
        if self._active:
            for listener in tuple(self._listeners):
                listener()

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
        observed_window = self._window
        expected = self.state.override if self.state else None
        if mode is not None:
            self._require_commands()
            await self.restore()
        async with self._lock:
            if mode is not None:
                # A rejected manual release must not shorten a persisted timer.
                self._require_commands()
            elif not self._active:
                return
            try:
                # A queued stop must never adopt a window that started while
                # it waited, including a start still showing preflight state.
                stale_release = mode == BatteryOverride.RELEASE and (
                    observed_window is not self._window
                    or self._window is not None
                    and expected not in (None, self._window.mode)
                )
                if stale_release or (
                    self._window_work_pending
                    and mode
                    not in (
                        None,
                        BatteryOverride.RELEASE,
                    )
                ):
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="battery_override_unconfirmed",
                    )
                if self._window and mode == BatteryOverride.RELEASE:
                    if release_only in (None, self._window.mode):
                        await self._release_window(
                            self._window, explicit=release_only is None
                        )
                    return
                await self._exchange_locked(
                    mode, release_only=release_only, expected=expected
                )
                await self._forget_if_superseded()
            finally:
                self._publish()

    async def _exchange_locked(
        self,
        mode: BatteryOverride | None,
        *,
        release_only: BatteryOverride | None = None,
        expected: int | None = None,
        prepare: SchedulerPreparation | None = None,
        authorize: Callable[[int, bool], None] | None = None,
    ) -> None:
        try:
            reading, commanded = await self.gateway.battery_scheduler(
                self.coord.client,
                authorize or self._authorize,
                mode,
                release_only=release_only,
                expected=BatteryOverride.RELEASE if prepare else expected,
                prepare=prepare,
            )
        except asyncio.CancelledError:
            self._record(None)
            raise
        except (ValueError, OSError, aiohttp.ClientError, RecursionError) as err:
            self._record(err.reading if isinstance(err, SchedulerConflict) else None)
            if mode is not None:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="battery_override_unconfirmed",
                ) from None
        else:
            self._record(reading, commanded=commanded)
