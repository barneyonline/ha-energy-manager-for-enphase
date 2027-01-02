"""Pinned IQ Gateway export reads and single-attempt writes."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from enum import StrEnum
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
import re
import time
from typing import TYPE_CHECKING, Literal, NamedTuple

import aiohttp
from homeassistant.util import dt as dt_util

from .availability import deadline, expired
from .cloud_retry import is_transport_failure
from .api_client.export_limit_surface import OwnerAccessDenied, SiteLimit
from .api_client.errors import EnlightenReadSuperseded, OptionalEndpointUnavailable
from xml.etree.ElementTree import ParseError
from .api_client import local_gateway_surface as surface
from .api_client.local_power import (
    AGGREGATE,
    MeterClock,
    PowerInventory,
    PowerReader,
    local_power_match,
)
from .local_battery_telemetry import INVENTORY, STATUS, SCHEDULER
from . import (
    local_controller,
    local_health,
    local_inverters,
    local_panel_energy,
    local_scheduler_status,
)
from .local_recovery import MonitorCache
from .local_meters import MeterFault
from .local_reserve import ReserveReading
from .live_status import LiveStatusRuntime, LocalRelay
from homeassistant.helpers.storage import Store
from .const import BatteryOverride, OPT_LOCAL_GATEWAY_ENABLED, OPT_LOCAL_GATEWAY_PIN

_LOGGER = logging.getLogger(__name__)
_GATEWAY_SERIAL = re.compile(r"[0-9]{12}")
_OWNER_RENEWAL_COOLDOWN_SECONDS = 300
_OBSERVATION_INTERVAL_SECONDS = 60
_OPTIONAL_READ_TIMEOUT = 4.0
# home.json can take more than 20 seconds when the cloud link is down.
_READ_TIMEOUTS = {"inverter_inventory": 30.0, "health": 24.0, "scheduler_status": 2.0}
_PUBLICATION_ALLOWANCE = 0.25
_INVENTORY_TIMEOUT = 1.0
_SUNRISE_GRACE_SECONDS = 30 * 60

type _InverterResource = Literal[
    "inverter_power", "inverter_inventory", "inverter_energy"
]
type _OptionalResource = Literal[
    "power",
    "grid",
    "reserve",
    "inventory",
    "contacts",
    "health",
    "mqtt",
    "scheduler_status",
    "battery_status",
    "battery_flags",
] | _InverterResource

if TYPE_CHECKING:
    from .api import EnphaseEVClient
    from .coordinator import EnphaseCoordinator


class LocalWriteResult(StrEnum):
    CONFIRMED = "confirmed"
    MISMATCH = "mismatch"
    DEFERRED = "deferred"


class GatewayStatus(StrEnum):
    WAITING = "waiting"
    CHECKING = "checking"
    MONITORING = "monitoring"
    UNAVAILABLE = "unavailable"
    CERTIFICATE_MISMATCH = "certificate_mismatch"
    METADATA_ONLY = "metadata_only"
    MATCHED = "matched"
    DIFFERENT = "different"


class GatewayScope(NamedTuple):
    serial: str
    revision: int


class GatewayWriteRejected(ValueError):
    """The device explicitly rejected a dispatched change."""


class GatewayConflict(ValueError):
    """The verified settings cannot safely be overwritten."""


class SchedulerConflict(GatewayConflict):
    """Keep a verified reading available even if a command could not be confirmed."""

    def __init__(self, reading: BatteryScheduler) -> None:
        super().__init__()
        self.reading = reading


@dataclass(frozen=True, slots=True, repr=False)
class _InventorySnapshot:
    owner: surface.OwnerCredential
    batteries: frozenset[str]
    source: Literal["power", "controller"]
    received: float
    report: object
    controller: local_controller.Controller | None
    failed: bool = False


class LocalGateway:
    """One pinned client per entry, scoped to a verified cloud identity."""

    def __init__(self, fingerprint: str | None) -> None:
        self.cache: MonitorCache | None = None
        self.monitor_only = False
        self._fingerprint = fingerprint
        self._health_task: asyncio.Task[None] | None = None
        self._firmware: str | None = None
        self._firmware_until = 0.0
        self._inverter_task: asyncio.Task[None] | None = None
        self._inventory_lock = asyncio.Lock()
        self._inventory_snapshot: _InventorySnapshot | None = None
        self._controller_cache: local_controller.Controller | None = None
        self._grid_task: asyncio.Task[None] | None = None
        self._access_retry: dict[_OptionalResource, float] = {
            "power": 0.0,
            "inventory": 0.0,
            "battery_status": 0.0,
            "battery_flags": 0.0,
            "grid": 0.0,
            "contacts": 0.0,
            "health": 0.0,
            "mqtt": 0.0,
            "scheduler_status": 0.0,
            "inverter_power": 0.0,
            "inverter_inventory": 0.0,
            "inverter_energy": 0.0,
            "reserve": 0.0,
        }
        self._power_task: asyncio.Task[None] | None = None
        self._display: LiveStatusRuntime | None = None
        self._power_status: Literal["waiting", "unavailable", "active"] = "waiting"
        self._power_success: int | None = None
        self._power_failure_stage: str | None = None
        self._meter_gateway: str | None = None
        self._meter_clock = MeterClock()
        self._owner = surface.OwnerCredential()
        self._scope: GatewayScope | None = None
        self._next = 0.0
        self._mint_after = 0.0
        self._task: asyncio.Task[None] | None = None
        self._retiring: set[asyncio.Task[None]] = set()
        self._result: dict[str, object] = {}
        self._cloud: SiteLimit | None = None
        self.settings_missing = False
        self._writable = False
        self.last_reading: SiteLimit | None = None
        self.last_success = 0.0
        self._export_observation_gap = 0.0
        self._stage = "discovery"
        self._failures = 0
        self._last_failure: dict[str, object] | None = None
        self._renewal = "idle"
        self._write_outcome: str | None = None
        self._write_status: int | None = None
        self._owner_status: int | None = None
        self._device_after = 0.0
        self.deadline_restore_failed = False
        self._store: Store[dict[str, float]] | None = None

    async def restore_deadlines(self, store: Store[dict[str, float]]) -> None:
        """Restore retry times independently of the monitoring cache."""
        try:
            saved = await store.async_load()
        except Exception:
            # Storage may be unreadable or use an incompatible version.
            # Keep cloud monitoring active without bypassing local cooldowns.
            if not self.deadline_restore_failed:
                _LOGGER.warning("Could not load local gateway retry deadlines")
            self.deadline_restore_failed = True
            return
        self.deadline_restore_failed = False
        self._store = store

        def valid_deadline(value: float | None) -> bool:
            # UTC timestamps through year 9999, excluding infinities and NaN.
            return (
                type(value) is int or type(value) is float
            ) and 0 <= value < 253402300800

        if isinstance(saved, dict):
            offset = time.monotonic() - time.time()

            def restored_deadline(key: str, current: float) -> float:
                if valid_deadline(saved.get(key)):
                    return max(current, float(saved[key]) + offset)
                return current

            self._mint_after = restored_deadline("owner", self._mint_after)
            for resource, current in self._access_retry.items():
                self._access_retry[resource] = restored_deadline(resource, current)
            self._device_after = restored_deadline("device", self._device_after)
            if type(saved.get("failures")) is int and valid_deadline(saved.get("next")):
                self._failures = max(0, int(saved["failures"]))
                self._next = max(0.0, saved["next"] + offset)

    async def _save_deadlines(self) -> None:
        if self._store:
            offset = time.time() - time.monotonic()
            saved: dict[str, float] = {
                "failures": self._failures,
                "next": self._next + offset if self._next else 0.0,
                "owner": self._mint_after + offset,
                "device": self._device_after + offset,
            }
            for resource, deadline in self._access_retry.items():
                saved[resource] = deadline + offset
            try:
                await self._store.async_save(saved)
            except OSError:
                _LOGGER.warning("Could not save local gateway retry deadlines")

    async def _device_response(
        self, response: surface.GatewayResponse, *, current_owner: bool = True
    ) -> None:
        if response.denied and current_owner:
            self._owner = surface.OwnerCredential()
            self._renewal = "rejected"
            await self.forget_monitor()
        if delay := response.retry_after:
            self._device_after = max(self._device_after, time.monotonic() + delay)
            await self._save_deadlines()

    def record_recovery(self) -> None:
        """A later observation matched a previously unresolved local request."""
        self._write_outcome = "confirmed_late"

    async def foreground_failure(self, error: Exception) -> None:
        """Keep the original error and any HTTP headers out of shared state."""
        self._result = self._failure(error)
        await self._save_deadlines()

    @property
    def _next_observation(self) -> float:
        return max(
            self._next,
            self._device_after,
            0.0 if self._owner.usable else self._mint_after,
        )

    def diagnostics(self) -> dict[str, object]:
        """Allow-list health data without identifiers, credentials or raw errors."""
        now = time.monotonic()
        return {
            "paired": bool(self._fingerprint),
            "deadline_restore_failed": self.deadline_restore_failed,
            "status": self.status,
            "last_success": int(self.last_success) or None,
            "power_status": (
                "stale"
                if self._power_status == "active"
                and self._display is not None
                and not self._display.has_local_power
                else self._power_status
            ),
            "power_last_success": self._power_success,
            "power_failure_stage": self._power_failure_stage,
            "live_power": self._display.session_health if self._display else None,
            "last_failure": self._last_failure,
            "consecutive_failures": self._failures,
            "next_check_in_seconds": max(0, int(self._next_observation - now)),
            "owner_access_remaining_seconds": max(
                0, int(self._owner.expires - time.time())
            ),
            "renewal_status": self._renewal,
            "renewal_cooldown_seconds": max(0, int(self._mint_after - now)),
            "last_write": self._write_outcome,
            "last_write_http_status": self._write_status,
            "last_renewal_http_status": self._owner_status,
        }

    def _failure(self, error: Exception) -> dict[str, object]:
        status = (
            GatewayStatus.CERTIFICATE_MISMATCH
            if self._fingerprint
            and isinstance(error, aiohttp.ServerFingerprintMismatch)
            else GatewayStatus.UNAVAILABLE
        )
        if not isinstance(
            error,
            (
                aiohttp.ClientError,
                OSError,
                ValueError,
                KeyError,
                TypeError,
                ParseError,
                RuntimeError,
                OptionalEndpointUnavailable,
                EnlightenReadSuperseded,
            ),
        ):
            # Never log response bodies or credential-bearing exception text.
            _LOGGER.error(
                "Unexpected local gateway error during %s (%s)",
                self._stage,
                type(error).__name__,
            )
        reason = "timeout" if isinstance(error, TimeoutError) else status
        if self._stage == "pairing":
            reason = "entry_update_failed"
        self._failures += 1
        self._last_failure = {
            "stage": self._stage,
            "reason": reason,
            "at": int(time.time()),
        }
        self._next = time.monotonic() + min(
            300, _OBSERVATION_INTERVAL_SECONDS * 2 ** min(3, self._failures - 1)
        )
        self.last_reading = None
        return {"status": status}

    def _record_metadata_only(self) -> None:
        """Authenticated metadata proves access but supplies no write baseline."""
        self.settings_missing = True
        self._writable = False
        self._failures = 0
        self.last_reading = None
        self._result = {"status": GatewayStatus.METADATA_ONLY}

    def _success(self, actual: SiteLimit, cloud: SiteLimit) -> None:
        self.settings_missing = False
        self._failures = 0
        observed_at = time.time()
        previous = self.last_reading
        # Keep interruptions between inverter polls, including a limit that
        # was enabled and then disabled before the next panel observation.
        if previous is None or previous.enabled or previous.serial != actual.serial:
            self._export_observation_gap = float("inf")
        else:
            self._export_observation_gap = max(
                self._export_observation_gap, observed_at - self.last_success
            )
        self.last_success = observed_at
        self.last_reading = actual
        self._result = self._comparison(actual, cloud, int(self.last_success))

    async def drain(self) -> None:
        """Wait until cancelled observations have released their connection."""
        await asyncio.gather(*self._retiring, return_exceptions=True)
        # Flush normal polling cadence once on unload, without writing every minute.
        if self._next > time.monotonic():
            await self._save_deadlines()

    def retire_observation(self, task: asyncio.Task[None]) -> None:
        self._retiring.add(task)
        task.add_done_callback(self._retiring.discard)
        task.cancel()

    def clear(self, *, preserve_schedule: bool = False) -> None:
        self._firmware = None
        if self._display is not None:
            self._display.gateway_health.equipment.clear()
            self._display.scheduler_status.clear()
            self._display.gateway_health.publish_firmware(None)
        if self._health_task is not None:
            self.retire_observation(self._health_task)
            self._health_task = None
            assert self._display is not None
            self._display.gateway_health.publish(None)
        if self._inverter_task is not None:
            self.retire_observation(self._inverter_task)
            self._inverter_task = None
            assert self._display is not None
            self._display.set_local_inverters(None)
        self._inventory_snapshot = None
        self._controller_cache = None
        if self._grid_task is not None:
            self.retire_observation(self._grid_task)
            self._grid_task = None
            assert self._display is not None
            self._display.clear_local_relay()
        if self._power_task is not None:
            self.retire_observation(self._power_task)
            self._power_task = None
            assert self._display is not None
            self._display.clear_local_power()
            self._power_status = "waiting"
            self._power_success = None
            self._power_failure_stage = None
        self._display = None
        if self._task is not None:
            self.retire_observation(self._task)
            self._task = None
        self._owner = surface.OwnerCredential()
        self._renewal = "idle"
        if not preserve_schedule:
            self._failures = 0
            self._next = 0
            self.last_success = 0
            self._last_failure = None
            self._write_outcome = None
            self._owner_status = None
            self._write_status = None
        self.monitor_only = False
        self._scope = None
        self.settings_missing = False
        self._result = {}
        self._cloud = None
        self.last_reading = None

    @property
    def synchronized(self) -> bool:
        return bool(
            self.last_reading
            and self._cloud
            and self.last_reading.agrees_with_cloud(self._cloud)
        )

    @property
    def status(self) -> GatewayStatus:
        return GatewayStatus(str(self._result.get("status", GatewayStatus.WAITING)))

    def attributes(self) -> dict[str, object]:
        """Keep the local observation distinct from the cloud confirmation."""
        return {"local_gateway": dict(self._result)} if self._result else {}

    def start_owner_monitor(
        self, coordinator: EnphaseCoordinator, publish: Callable[[], None]
    ) -> bool:
        """Pair for telemetry using authoritative site inventory without Activation."""
        serial = self._verified_monitor_serial(coordinator)
        if self.deadline_restore_failed or serial is None:
            return False
        scope = GatewayScope(serial, coordinator.client.credential_revision)
        if self._scope == scope and not self.monitor_only:
            self.detach_cloud()
        if self._scope != scope:
            self.clear(preserve_schedule=True)
            self._scope = scope
            self.monitor_only = True
            self._writable = False
        self._schedule_observation(coordinator, scope, publish)
        return True

    def observe(
        self,
        coordinator: EnphaseCoordinator,
        cloud: SiteLimit,
        publish: Callable[[], None],
    ) -> None:
        if self.deadline_restore_failed:
            self._result = {"status": GatewayStatus.UNAVAILABLE}
            return
        client = coordinator.client
        scope = GatewayScope(cloud.serial, client.credential_revision)
        if self._scope != scope:
            if self._scope is not None:
                self.clear()
            self._scope = scope
        if self.monitor_only:
            if self._task and not self._task.done():
                self.retire_observation(self._task)
                self._task = None
            self.last_reading = None
            self.monitor_only = False
            if not self._failures:
                self._next = 0
        if self._cloud != cloud:
            if self.last_reading is not None:
                self._result = self._comparison(
                    self.last_reading, cloud, int(self.last_success)
                )
            self._cloud = cloud
        self._schedule_observation(coordinator, scope, publish)

    def _schedule_observation(
        self,
        coordinator: EnphaseCoordinator,
        scope: GatewayScope,
        publish: Callable[[], None],
    ) -> None:
        if (
            self._task is not None and not self._task.done()
        ) or time.monotonic() < self._next_observation:
            return
        if self.last_reading is None:
            self._result = {"status": GatewayStatus.CHECKING}
        self._next = time.monotonic() + _OBSERVATION_INTERVAL_SECONDS
        self._task = coordinator.hass.async_create_background_task(
            self._observe_gateway(coordinator, scope, publish),
            "enphase_local_gateway_observation",
        )

    async def _pair(self, coordinator: EnphaseCoordinator, scope: GatewayScope) -> None:
        client = coordinator.client
        candidate = await surface.discover_gateway(self._device_response, client)
        entry = coordinator.config_entry
        if (
            candidate.serial != scope.serial
            or (
                self.monitor_only
                and self._verified_monitor_serial(coordinator) != scope.serial
            )
            or self._scope != scope
            or client.credential_revision != scope.revision
            or entry is None
            or not entry.options.get(OPT_LOCAL_GATEWAY_ENABLED)
            or OPT_LOCAL_GATEWAY_PIN in entry.options
        ):
            raise ValueError
        self._stage = "pairing"
        coordinator.hass.config_entries.async_update_entry(
            entry,
            options={
                **entry.options,
                OPT_LOCAL_GATEWAY_PIN: candidate.fingerprint,
            },
        )
        self._fingerprint = candidate.fingerprint

    @staticmethod
    def _verified_monitor_serial(coordinator: EnphaseCoordinator) -> str | None:
        """Require one unambiguous, current gateway for owner-only pairing."""
        serial, unsafe = coordinator.inventory_view.verified_primary_gateway_identity(
            require_single=True
        )
        if unsafe or not serial or not _GATEWAY_SERIAL.fullmatch(serial):
            return None
        return serial

    async def _authenticate_monitor(
        self, coordinator: EnphaseCoordinator, scope: GatewayScope
    ) -> None:
        """Verify the pin and serial before requesting a gateway owner token."""

        def check() -> None:
            if (
                not self.monitor_only
                or not self._monitor_current(coordinator, scope)
                or self._verified_monitor_serial(coordinator) != scope.serial
            ):
                raise ValueError

        self._stage = "identity"
        check()
        async with self._verified_gateway(coordinator.client, scope.serial):
            check()
            await self._ensure_token(scope.serial, coordinator.client, check)
            check()
        self._failures = 0
        self._result = {"status": GatewayStatus.MONITORING}
        self._start_monitors(coordinator, scope)

    async def _observe_gateway(
        self,
        coordinator: EnphaseCoordinator,
        scope: GatewayScope,
        publish: Callable[[], None],
    ) -> None:
        client = coordinator.client
        self._stage = "discovery"
        previous_failures = self._failures
        try:
            if self._fingerprint is None:
                await self._pair(coordinator, scope)
            owner_only = self.monitor_only
            if owner_only:
                await self._authenticate_monitor(coordinator, scope)
                local = None
            else:
                local = await self.read(scope.serial, client)
        except Exception as err:
            self._result = self._failure(err)
        else:
            if not owner_only:
                cloud = self._cloud
                if self._scope != scope or cloud is None:
                    return
                if local is None:
                    self._record_metadata_only()
                else:
                    self._success(local, cloud)
                self._start_monitors(coordinator, scope)
                if (
                    self.cache
                    and self._display
                    and self._monitor_current(coordinator, scope)
                ):
                    await self.cache.remember(coordinator, self._owner)
        if client.credential_revision == scope.revision:
            publish()
            if previous_failures != self._failures:
                await self._save_deadlines()
        else:
            self.clear()

    async def forget_monitor(self) -> None:
        if self.cache:
            await self.cache.forget()

    def conflicts_with(self, coord: EnphaseCoordinator, serial: str) -> bool:
        """Check the candidate even before a restored session has started."""
        expected = (
            self._scope.serial
            if self._scope
            else coord.inventory_view.primary_gateway_serial()
        )
        return expected is not None and expected != serial

    def detach_cloud(self, *, preserve_receipt: bool = False) -> None:
        """Withdraw command and export evidence without cancelling verified readers."""
        if not self._owner.usable or (self._display is None and not preserve_receipt):
            # Owner acquisition can precede a failed first settings read.
            # Retire that scope, including any comparison still in flight.
            self.clear(preserve_schedule=True)
            return
        self.monitor_only = True
        if not preserve_receipt:
            self.last_reading = None
        self._cloud = None
        self._writable = False
        self._result = {}

    async def restore_monitor(self, coord: EnphaseCoordinator) -> bool:
        """Authenticate with the pinned device before accepting an offline boot."""
        if (
            not self.cache
            or self.deadline_restore_failed
            or not self._fingerprint
            or self._scope
            or time.monotonic() < self._device_after
            or (self._failures and time.monotonic() < self._next)
        ):
            return False
        revision = coord.client.credential_revision
        owner = await self.cache.load(coord)
        if not owner:
            return False
        scope = GatewayScope(owner.serial, revision)
        self._scope = scope
        self._owner = owner
        self.monitor_only = True

        def check() -> None:
            if not self._monitor_matches_inventory(
                coord, scope
            ) or not self._monitor_authorized(scope, owner):
                raise ValueError

        try:
            check()
            async with self._verified_gateway(coord.client, scope.serial) as gateway:
                settings = await self._settings(gateway, scope.serial, check)
                check()
        except asyncio.CancelledError:
            self.clear(preserve_schedule=True)
            raise
        except (
            OptionalEndpointUnavailable,
            aiohttp.ClientError,
            OSError,
            ValueError,
            LookupError,  # Includes unsupported XML encodings in info.xml.
            TypeError,
            ParseError,
        ):
            self.clear(preserve_schedule=True)
            return False
        if settings is None:
            self._record_metadata_only()
        self._writable = False
        self._start_monitors(coord, scope)
        return True

    def resume_monitor(self, coord: EnphaseCoordinator) -> None:
        """Attach diagnostics and restart readers retired by inventory changes."""
        if (
            self.monitor_only
            and self._display is not None
            and self._scope
            and self._owner.usable
            and self._monitor_matches_inventory(coord, self._scope)
        ):
            self._start_monitors(coord, self._scope)

    def _start_monitors(
        self, coordinator: EnphaseCoordinator, scope: GatewayScope
    ) -> None:
        display = coordinator.live_status_runtime
        if display is not None:
            self._display = display
            if self._power_task is None or self._power_task.done():
                self._power_task = coordinator.hass.async_create_background_task(
                    self._monitor_power(coordinator, scope, display),
                    "enphase_local_power",
                    eager_start=False,
                )
                self._power_task.add_done_callback(self._power_done)
            if display.gateway_health.firmware_listeners:
                display.gateway_health.publish_firmware(
                    (
                        local_health.GatewayFirmware(scope.serial, self._firmware)
                        if self._firmware
                        else None
                    ),
                    self._firmware_until - time.monotonic(),
                )
            if (
                display.gateway_health.listeners or display.scheduler_status.listeners
            ) and (self._health_task is None or self._health_task.done()):
                self._health_task = coordinator.hass.async_create_background_task(
                    self._monitor_health(coordinator, scope, display),
                    "enphase_local_gateway_health",
                    eager_start=False,
                )
                self._health_task.add_done_callback(self._health_done)
            if self._inverter_roster(coordinator, scope) and (
                self._inverter_task is None or self._inverter_task.done()
            ):
                self._inverter_task = coordinator.hass.async_create_background_task(
                    self._monitor_inverters(coordinator, scope, display),
                    "enphase_local_inverters",
                    eager_start=False,
                )
                self._inverter_task.add_done_callback(self._inverters_done)
            if coordinator.battery_has_enpower is True and (
                self._grid_task is None or self._grid_task.done()
            ):
                self._grid_task = coordinator.hass.async_create_background_task(
                    self._monitor_grid(coordinator, scope, display),
                    "enphase_local_grid",
                    eager_start=False,
                )
                self._grid_task.add_done_callback(self._grid_done)

    def _power_done(self, task: asyncio.Task[None]) -> None:
        """Only the currently registered reader can withdraw its sample."""
        if self._power_task is task:
            assert self._display is not None
            self._display.clear_local_power()
            self._power_status = "unavailable"

    @asynccontextmanager
    async def _optional_reader(
        self,
        client: EnphaseEVClient,
        owner: surface.OwnerCredential,
        authorize: Callable[[], None],
        *,
        resource: _OptionalResource,
        on_failure: Callable[[Exception], None] | None = None,
    ) -> AsyncIterator[Callable[[str], Awaitable[object]]]:
        """Share the pinned transport and validate identity around every sample."""
        rejection: surface.GatewayResponse | None = None

        async def check(response: surface.GatewayResponse) -> None:
            nonlocal rejection
            if response.denied or response.retry_after:
                rejection = response
                raise ValueError

        try:
            authorize()
            assert self._fingerprint
            pin = aiohttp.Fingerprint(bytes.fromhex(self._fingerprint))
            async with (
                asyncio.timeout(_READ_TIMEOUTS.get(resource, _OPTIONAL_READ_TIMEOUT)),
                client.gateway_session(guarded=True) as session,
            ):
                gateway = surface.PinnedGateway(session, pin, check)
                yield lambda path: gateway.read_json(path, owner.token, authorize)
            authorize()
        except (OSError, aiohttp.ClientError, ValueError) as err:
            if on_failure is not None:
                on_failure(err)
            raise
        finally:
            # Release the response and withdraw failed readings before storage I/O.
            if rejection is not None:
                await self._optional_response(
                    rejection,
                    owner,
                    resource=resource,
                )

    async def _optional_response(
        self,
        response: surface.GatewayResponse,
        owner: surface.OwnerCredential,
        *,
        resource: _OptionalResource,
    ) -> None:
        """Keep access denials scoped to the optional reader that received them."""
        # This optional scheduler endpoint has its own permission and retry
        # budget. Never pause relay or power reads for a scheduler failure.
        if response.status == 403 or resource == "scheduler_status":
            retry = time.monotonic() + max(300, response.retry_after or 0)
            self._access_retry[resource] = retry
            await self._save_deadlines()
            return
        await self._device_response(response, current_owner=owner is self._owner)

    def _access_delay(self, resource: _OptionalResource) -> float:
        return max(self._access_retry[resource], self._device_after) - time.monotonic()

    def _monitor_current(
        self, coordinator: EnphaseCoordinator, scope: GatewayScope
    ) -> bool:
        entry = coordinator.config_entry
        return bool(
            self._scope == scope
            and coordinator.runtime_active
            and entry
            and entry.options.get(OPT_LOCAL_GATEWAY_ENABLED)
            and entry.options.get(OPT_LOCAL_GATEWAY_PIN) == self._fingerprint
            and coordinator.client.credential_revision == scope.revision
        )

    def _monitor_matches_inventory(
        self, coord: EnphaseCoordinator, scope: GatewayScope
    ) -> bool:
        return self._monitor_current(
            coord, scope
        ) and coord.inventory_view.matches_monitor(scope.serial)

    def _monitor_authorized(
        self, scope: GatewayScope, owner: surface.OwnerCredential
    ) -> bool:
        return (
            owner is self._owner
            and owner.usable
            and owner.serial == scope.serial
            and time.monotonic() >= self._device_after
        )

    async def _wait_for_device(self, withdraw: Callable[[], None]) -> bool:
        """A shared device cooldown can begin halfway through a multi-read poll."""
        delay = self._device_after - time.monotonic()
        if delay <= 0:
            return False
        withdraw()
        await asyncio.sleep(delay)
        return True

    def _health_done(self, task: asyncio.Task[None]) -> None:
        if self._health_task is task:
            assert self._display is not None
            self._display.gateway_health.publish(None)
            self._display.scheduler_status.clear()

    async def _monitor_health(
        self,
        coord: EnphaseCoordinator,
        scope: GatewayScope,
        display: LiveStatusRuntime,
    ) -> None:
        """Run slow home.json reads outside the meter, relay and command deadlines."""

        feed = display.gateway_health
        scheduler = display.scheduler_status

        def withdraw() -> None:
            feed.publish(None)
            scheduler.clear()

        def current() -> bool:
            return bool(
                feed.listeners or scheduler.listeners
            ) and self._monitor_matches_inventory(coord, scope)

        while current():
            started = time.monotonic()
            owner = self._owner

            def authorize() -> None:
                if not current() or not self._monitor_authorized(scope, owner):
                    raise ValueError

            async def fetch(resource: _OptionalResource, path: str) -> object:
                if self._access_delay(resource) > 0:
                    return None
                try:
                    async with self._optional_reader(
                        coord.client, owner, authorize, resource=resource
                    ) as read:
                        return await read(path)
                except (OSError, aiohttp.ClientError, ValueError):
                    return None

            if scheduler.listeners and self._access_delay("scheduler_status") <= 0:
                retry = await scheduler.poll(
                    scope.serial,
                    lambda: fetch("scheduler_status", local_scheduler_status.PATH),
                )
                if retry and self._access_delay("scheduler_status") <= 0:
                    self._access_retry["scheduler_status"] = time.monotonic() + 300
                    await self._save_deadlines()
            if feed.listeners:
                home = await fetch("health", local_health.HOME)
                live = await fetch("mqtt", local_health.LIVE)
            if await self._wait_for_device(withdraw):
                continue
            if not current() or not self._monitor_authorized(scope, owner):
                return
            if feed.listeners:
                feed.publish(local_health.parse_health(scope.serial, home, live))
            await asyncio.sleep(
                max(0, started + local_health.POLL_SECONDS - time.monotonic())
            )

    def _inverters_done(self, task: asyncio.Task[None]) -> None:
        if self._inverter_task is task:
            assert self._display is not None
            self._display.set_local_inverters(None)

    def _inverter_roster(
        self, coord: EnphaseCoordinator, scope: GatewayScope
    ) -> frozenset[str]:
        if not getattr(
            coord, "include_inverters", False
        ) or not self._monitor_matches_inventory(coord, scope):
            return frozenset()
        return coord.inventory_view.inverter_roster()

    def _consume_export_evidence(self, serial: str, poll_seconds: int) -> bool:
        """Allow one scheduled settings poll plus a minute for the local read."""
        limit = self.last_reading
        gap = self._export_observation_gap
        self._export_observation_gap = 0.0
        max_age = poll_seconds + _OBSERVATION_INTERVAL_SECONDS
        return (
            gap <= max_age
            and limit is not None
            and not limit.enabled
            and limit.serial == serial
            and 0 <= time.time() - self.last_success <= max_age
        )

    async def _monitor_inverters(
        self, coord: EnphaseCoordinator, scope: GatewayScope, display: LiveStatusRuntime
    ) -> None:
        """Read each document independently, outside the site meter deadline."""
        history = local_panel_energy.PanelHistory()
        inventory_retry_at = 0.0
        while roster := self._inverter_roster(coord, scope):
            started = asyncio.get_running_loop().time()
            owner = self._owner

            def current() -> bool:
                return roster == self._inverter_roster(
                    coord, scope
                ) and self._monitor_authorized(scope, owner)

            def authorize() -> None:
                if not current():
                    raise ValueError

            async def fetch[T](
                resource: _InverterResource,
                path: str,
                parse: Callable[[object, frozenset[str]], dict[str, T]],
            ) -> dict[str, T] | None:
                def withdraw(error: Exception) -> None:
                    nonlocal inventory_retry_at
                    if resource == "inverter_inventory" and isinstance(
                        error, TimeoutError
                    ):
                        inventory_retry_at = time.monotonic() + 300
                    previous = display.local_inverters
                    if (
                        previous is None
                        or self._inverter_task is not asyncio.current_task()
                    ):
                        return
                    if resource == "inverter_power":
                        if not previous.power:
                            return
                        remaining = replace(previous, power={})
                    elif resource == "inverter_inventory":
                        timed_out = bool(inventory_retry_at)
                        if (
                            not previous.reports
                            and previous.inventory_timed_out == timed_out
                        ):
                            return
                        remaining = replace(
                            previous, reports={}, inventory_timed_out=timed_out
                        )
                    else:
                        if previous.energy is None:
                            return
                        remaining = replace(previous, energy=None)
                    display.set_local_inverters(remaining)

                if self._access_delay(resource) > 0:
                    return None
                try:
                    async with self._optional_reader(
                        coord.client,
                        owner,
                        authorize,
                        resource=resource,
                        on_failure=withdraw,
                    ) as read:
                        payload = await read(path)
                except (OSError, aiohttp.ClientError, ValueError):
                    return None
                if resource == "inverter_inventory":
                    sun = coord.hass.states.get("sun.sun")
                    # Unknown daylight and sunrise grace cannot establish recovery.
                    if sun and (
                        sun.state == "below_horizon"
                        or (
                            sun.state == "above_horizon"
                            and expired(
                                deadline(
                                    sun.last_changed, seconds=_SUNRISE_GRACE_SECONDS
                                )
                            )
                        )
                    ):
                        try:
                            display.gateway_health.equipment.inverters(
                                scope.serial,
                                payload,
                                roster,
                                daylight=sun.state == "above_horizon",
                            )
                        except ValueError:
                            _LOGGER.warning(
                                "Could not update inverter health observations"
                            )
                try:
                    return parse(payload, roster)
                except ValueError as err:
                    withdraw(err)
                    return None

            power = (
                await fetch(
                    "inverter_power",
                    local_inverters.POWER_PATH,
                    local_inverters.parse_power,
                )
                or {}
            )
            reports = {}
            if time.monotonic() >= inventory_retry_at:
                inventory_retry_at = 0.0
                reports = (
                    await fetch(
                        "inverter_inventory",
                        local_inverters.INVENTORY_PATH,
                        local_inverters.parse_reports,
                    )
                    or {}
                )
            counters = await fetch(
                "inverter_energy",
                local_panel_energy.PATH,
                local_panel_energy.parse_energy,
            )
            name = coord.reported_site_timezone
            zone = await dt_util.async_get_time_zone(name) if name else None
            if await self._wait_for_device(lambda: display.set_local_inverters(None)):
                continue
            if not current():
                return
            received = dt_util.utcnow()
            sun = coord.hass.states.get("sun.sun")
            observation = history.update(
                roster,
                zone,
                counters or {},
                now=received,
                reports=reports,
                export_confirmed_off=self._consume_export_evidence(
                    scope.serial, coord.configured_slow_poll_interval
                ),
                daylight=sun is None or sun.state != "below_horizon",
            )
            display.set_local_inverters(
                (
                    local_inverters.LocalInverters(
                        power,
                        reports,
                        received,
                        scope.serial,
                        roster,
                        energy=observation if counters is not None else None,
                        inventory_timed_out=bool(inventory_retry_at),
                        zone=zone,
                    )
                    if power or reports or counters is not None
                    else None
                ),
            )
            await asyncio.sleep(
                max(
                    0,
                    started
                    + local_inverters.POLL_SECONDS
                    - asyncio.get_running_loop().time(),
                )
            )

    def _grid_done(self, task: asyncio.Task[None]) -> None:
        if self._grid_task is task:
            assert self._display is not None
            self._display.clear_local_relay()

    async def _monitor_grid(
        self,
        coordinator: EnphaseCoordinator,
        scope: GatewayScope,
        display: LiveStatusRuntime,
    ) -> None:
        """Observe the System Controller independently of meter availability."""
        client = coordinator.client

        def current() -> bool:
            return (
                coordinator.battery_has_enpower is True
                and self._monitor_matches_inventory(coordinator, scope)
            )

        next_diagnostics = 0.0
        while current():
            delay = self._access_delay("grid")
            if delay > 0:
                display.clear_local_relay()
                await asyncio.sleep(delay)
                continue
            started = asyncio.get_running_loop().time()
            owner = self._owner

            def authorize() -> None:
                if not current() or not self._monitor_authorized(scope, owner):
                    raise ValueError

            try:
                async with self._optional_reader(
                    client,
                    owner,
                    authorize,
                    resource="grid",
                    on_failure=lambda _: display.clear_local_relay(),
                ) as read:
                    payload = await read("/ivp/ensemble/relay")
                    reading = LocalRelay.from_payload(scope.serial, payload)
            except (OSError, aiohttp.ClientError, ValueError):
                if not self._owner.usable:
                    return
            else:
                display.set_local_relay(reading)
                if display.controller_requested and started >= next_diagnostics:
                    next_diagnostics = started + local_controller.POLL_SECONDS
                    await self._controller_diagnostics(
                        coordinator,
                        owner,
                        authorize,
                        display,
                        frozenset(coordinator.iter_battery_serials()),
                    )
            # Ending Live Power must not postpone the next controller read.
            await display.wait_for_local_poll(
                started,
                deadline=(
                    next_diagnostics if next_diagnostics > started else float("inf")
                ),
            )

    async def _read_inventory(
        self,
        coordinator: EnphaseCoordinator,
        owner: surface.OwnerCredential,
        authorize: Callable[[], None],
        timeout: float,
        display: LiveStatusRuntime,
        batteries: frozenset[str],
        *,
        source: Literal["power", "controller"],
    ) -> tuple[object, local_controller.Controller | None]:
        """Share a concurrent poll without extending either reader's budget."""
        async with asyncio.timeout(timeout) as budget, self._inventory_lock:
            authorize()
            cached = self._inventory_snapshot
            if (
                cached is not None
                and cached.owner is owner
                and cached.batteries == batteries
                and cached.source != source
                and time.monotonic() - cached.received < 5
            ):
                if cached.failed:
                    raise ValueError
                return cached.report, cached.controller
            if self._access_delay("inventory") > 0:
                raise ValueError
            # Keep the same deadline after lock acquisition. Convert a read
            # timeout inside the lock so the other reader sees that failure.
            until = budget.when()
            budget.reschedule(None)
            try:
                async with (
                    asyncio.timeout_at(until),
                    self._optional_reader(
                        coordinator.client, owner, authorize, resource="inventory"
                    ) as read,
                ):
                    report = await read(INVENTORY)
            except (OSError, aiohttp.ClientError, ValueError):
                if owner is self._owner:
                    self._inventory_snapshot = _InventorySnapshot(
                        owner,
                        batteries,
                        source,
                        time.monotonic(),
                        None,
                        None,
                        failed=True,
                    )
                raise
            equipment = display.gateway_health.equipment
            equipment.batteries(owner.serial, report, batteries)
            controller = local_controller.controller(report)
            if controller is not None:
                equipment.controller(coordinator, owner.serial, controller)
            self._inventory_snapshot = _InventorySnapshot(
                owner, batteries, source, time.monotonic(), report, controller
            )
            return report, controller

    async def _controller_diagnostics(
        self,
        coordinator: EnphaseCoordinator,
        owner: surface.OwnerCredential,
        authorize: Callable[[], None],
        display: LiveStatusRuntime,
        batteries: frozenset[str],
    ) -> None:
        """Reuse recent battery inventory, with a bounded independent fallback."""
        cached = self._controller_cache
        reading = None
        contacts: dict[str, dict[str, object]] = {}
        if cached is not None and cached.reusable():
            reading = cached
        elif self._access_delay("inventory") <= 0:
            try:
                _, reading = await self._read_inventory(
                    coordinator,
                    owner,
                    authorize,
                    _INVENTORY_TIMEOUT,
                    display,
                    batteries,
                    source="controller",
                )
            except (OSError, aiohttp.ClientError, ValueError):
                pass
        if (
            reading is not None
            and reading.connected
            and display.contacts_requested
            and self._access_delay("contacts") <= 0
        ):
            try:
                async with (
                    asyncio.timeout(2),
                    self._optional_reader(
                        coordinator.client, owner, authorize, resource="contacts"
                    ) as read,
                ):
                    states = await read(local_controller.CONTACTS)
                    settings = await read(local_controller.SETTINGS)
            except (OSError, aiohttp.ClientError, ValueError):
                pass
            else:
                contacts = local_controller.contacts(states, settings)
        try:
            authorize()
        except ValueError:
            display.clear_local_relay()
            return
        display.set_controller(reading, contacts)

    async def _monitor_power(
        self,
        coordinator: EnphaseCoordinator,
        scope: GatewayScope,
        display: LiveStatusRuntime,
    ) -> None:
        """Sample independently of control, without minting or replaying requests."""
        client = coordinator.client
        # A renewed owner token must not make a frozen meter reading fresh.
        if self._meter_gateway != scope.serial:
            self._meter_gateway = scope.serial
            self._meter_clock = MeterClock()
        reader = PowerReader(gateway=scope.serial, clock=self._meter_clock)

        def current() -> bool:
            return self._monitor_current(
                coordinator, scope
            ) and coordinator.inventory_view.supports_local_power(
                scope.serial, display.local_power_fields
            )

        def withdraw_power() -> None:
            self._power_failure_stage = reader.stage
            display.clear_local_power()
            self._power_status = "unavailable"

        def power_inventory() -> PowerInventory:
            return PowerInventory(
                fields=display.local_power_fields,
                batteries=frozenset(coordinator.iter_battery_serials()),
            )

        while current():
            delay = self._access_delay("power")
            if delay > 0:
                await asyncio.sleep(delay)
                continue
            started = asyncio.get_running_loop().time()
            inventory = power_inventory()
            owner = self._owner

            def authorize() -> None:
                if (
                    not current()
                    or not self._monitor_authorized(scope, owner)
                    or inventory != power_inventory()
                ):
                    raise ValueError

            cutoff = started + _OPTIONAL_READ_TIMEOUT - _PUBLICATION_ALLOWANCE

            def read_budget(resource: _OptionalResource, maximum: float) -> float:
                """Respect the resource cooldown and leave time to publish meter data."""
                if self._access_delay(resource) > 0:
                    return 0.0
                return min(maximum, cutoff - asyncio.get_running_loop().time())

            async def diagnostic(resource: _OptionalResource, path: str) -> object:
                remaining = read_budget(resource, 0.75)
                if remaining <= 0:
                    return None
                try:
                    async with (
                        asyncio.timeout(remaining),
                        self._optional_reader(
                            client, owner, authorize, resource=resource
                        ) as fetch,
                    ):
                        return await fetch(path)
                except (OSError, aiohttp.ClientError, ValueError):
                    return None

            # Both aggregate charge and optional battery flags can need the
            # scheduler. Share a single guarded request for this sample only.
            scheduler_sample: object = None

            async def read_power(path: str) -> object:
                nonlocal scheduler_sample
                if path != SCHEDULER:
                    return await read(path)
                if scheduler_sample is None:
                    scheduler_sample = await diagnostic("battery_flags", SCHEDULER)
                return scheduler_sample

            async def refresh_inventory() -> None:
                remaining = read_budget("inventory", _INVENTORY_TIMEOUT)
                if remaining <= 0:
                    return
                try:
                    report, self._controller_cache = await self._read_inventory(
                        coordinator,
                        owner,
                        authorize,
                        remaining,
                        display,
                        inventory.batteries,
                        source="power",
                    )
                    reader.battery_inventory.accept(report)
                except (OSError, aiohttp.ClientError, ValueError):
                    return
                reader.battery_inventory.accept_status(
                    await diagnostic("battery_status", STATUS)
                )
                reader.battery_inventory.accept_scheduler(await read_power(SCHEDULER))

            reader.stage = "session_open"
            try:
                async with self._optional_reader(
                    client,
                    owner,
                    authorize,
                    resource="power",
                    on_failure=lambda _: withdraw_power(),
                ) as read:
                    previous_meters = reader.meters
                    meter_fault: MeterFault | None = None
                    try:
                        frame = await reader.sample(
                            read_power,
                            inventory,
                            started=started,
                            refresh_inventory=refresh_inventory,
                        )
                        if frame is not None and frame.battery_w is not None:
                            live = await diagnostic("mqtt", local_health.LIVE)
                            frame = replace(
                                frame,
                                power_match=local_power_match(
                                    live, display.local_power_interval
                                ),
                            )
                    except MeterFault as fault:
                        # Complete the final session guard before publishing faults.
                        meter_fault = fault
                        frame = None
                    reader.stage = "session_validation"
            except (OSError, aiohttp.ClientError, ValueError) as err:
                # Invalidated credentials are renewed by the existing gateway cycle.
                if not self._owner.usable:
                    return
                # A dropped connection says nothing about meter configuration.
                # Identity failures and invalid parsed readings require rediscovery.
                reader.invalidate(
                    keep_metadata=type(err) is OSError or is_transport_failure(err)
                )
                if time.monotonic() < self._access_retry["power"]:
                    continue
            else:
                if meter_fault:
                    self._power_failure_stage = "meter_health"
                    reader.invalidate()
                    self._power_status = "unavailable"
                    display.gateway_health.equipment.retire_meters(
                        scope.serial, meter_fault.disabled
                    )
                    display.set_local_power(scope.serial, None, meter_fault.meters)
                elif frame is not None:
                    self._power_failure_stage = None
                    self._power_status = "active"
                    self._power_success = int(frame.received_at.timestamp())
                    display.set_local_power(scope.serial, frame, reader.meter_samples)
                elif (
                    reader.meters is not previous_meters and not display.has_local_power
                ):
                    # Discovery can confirm recovery while the power sample is
                    # still frozen. Never renew a frame with a repeated timestamp.
                    display.set_local_power(
                        scope.serial, None, tuple(reader.meters.values())
                    )
            await display.wait_for_local_poll(started)

        # The loop can retire before a sample starts. Keep a retired reader
        # from changing the health of a replacement gateway.
        if self._power_task is asyncio.current_task():
            self._power_failure_stage = (
                "inventory"
                if self._monitor_current(coordinator, scope)
                else "session_retired"
            )

    @asynccontextmanager
    async def _verified_gateway(
        self, client: EnphaseEVClient, serial: str
    ) -> AsyncIterator[surface.PinnedGateway]:
        """Check the pinned identity before sending an owner credential."""
        assert self._fingerprint is not None
        pin = aiohttp.Fingerprint(bytes.fromhex(self._fingerprint))
        async with client.gateway_session(guarded=True) as session:
            gateway = surface.PinnedGateway(session, pin, self._device_response)
            firmware = await gateway.verify_device(serial)
            if time.monotonic() < self._device_after:
                raise ValueError
            firmware_until = time.monotonic() + 300
            yield gateway
            # Publish firmware only after the caller completes verification.
            self._firmware = firmware
            self._firmware_until = firmware_until

    async def read(self, serial: str, client: EnphaseEVClient) -> SiteLimit | None:
        """Verify the pinned gateway identity before acquiring access and reading settings."""
        if (
            self._fingerprint is None
            or not _GATEWAY_SERIAL.fullmatch(serial)
            or not re.fullmatch(r"[a-f0-9]{64}", self._fingerprint)
        ):
            raise ValueError
        self._stage = "identity"
        if time.monotonic() < self._device_after:
            raise ValueError
        revision = client.credential_revision
        scope = self._scope
        if scope is not None and scope != GatewayScope(serial, revision):
            self._owner = surface.OwnerCredential()
            raise ValueError

        def require_current() -> None:
            if client.credential_revision != revision or self._scope != scope:
                self._owner = surface.OwnerCredential()
                raise ValueError

        async with self._verified_gateway(client, serial) as gateway:
            retry = True
            while True:
                require_current()
                await self._ensure_token(serial, client, require_current)
                require_current()
                try:
                    actual = await self._settings(gateway, serial, require_current)
                except PermissionError:
                    # Only a cached credential can be refreshed here.
                    if not retry or time.monotonic() < max(
                        self._mint_after, self._device_after
                    ):
                        raise ValueError from None
                    retry = False
                else:
                    require_current()
                    return actual

    async def _ensure_token(
        self, serial: str, client: EnphaseEVClient, require_current: Callable[[], None]
    ) -> None:
        self._stage = "owner_auth"
        if self._owner.serial != serial or not self._owner.usable:
            self._owner = surface.OwnerCredential()
        if self._owner.expires > time.time() + 3600:
            return
        if time.monotonic() < self._mint_after:
            if self._owner.token:
                return
            raise ValueError
        self._mint_after = time.monotonic() + _OWNER_RENEWAL_COOLDOWN_SECONDS
        await self._save_deadlines()
        self._renewal = "failed"
        self._owner_status = None

        def on_headers(status: int, delay: float) -> None:
            self._owner_status = status
            self._mint_after = time.monotonic() + max(
                _OWNER_RENEWAL_COOLDOWN_SECONDS, delay
            )
            require_current()

        try:
            require_current()
            body = await client.async_gateway_owner_body(
                serial, require_current, on_headers
            )
            require_current()
            self._owner = surface.OwnerCredential()
            self._owner = surface.parse_owner_token(body, serial)
            self._renewal = "valid"
        except (aiohttp.ClientError, OSError):
            self._renewal = "deferred"
            if not self._owner.usable:
                raise ValueError from None
        except OwnerAccessDenied:
            self._owner = surface.OwnerCredential()
            await self.forget_monitor()
            self._renewal = "denied"
            raise
        except ValueError:
            # Body validation can fail before the transport returns a token.
            self._owner = surface.OwnerCredential()
            await self.forget_monitor()
            raise
        finally:
            # Include admission and transport time, even when renewal is cancelled.
            self._mint_after = max(
                self._mint_after, time.monotonic() + _OWNER_RENEWAL_COOLDOWN_SECONDS
            )
            await self._save_deadlines()

    async def _settings(
        self,
        gateway: surface.PinnedGateway,
        serial: str,
        require_current: Callable[[], None],
    ) -> SiteLimit | None:
        self._stage = "settings"
        owner = self._owner

        def before_headers() -> None:
            require_current()
            if owner is not self._owner or not owner.usable:
                raise ValueError

        before_headers()
        value, self._writable = await gateway.read_settings(
            owner.token, serial, before_headers
        )
        return value

    @staticmethod
    def _comparison(
        local: SiteLimit, cloud: SiteLimit, sampled_at: int
    ) -> dict[str, object]:
        return {
            "status": (
                GatewayStatus.MATCHED
                if local.same_limit(cloud)
                else GatewayStatus.DIFFERENT
            ),
            "enabled": local.enabled,
            "watts": int(local.watts) if local.enabled else None,
            "slew_rate": local.slew if local.enabled else None,
            "slew_rate_matches": (
                local.slew == cloud.slew if local.enabled and cloud.enabled else None
            ),
            "sampled_at": sampled_at,
        }

    def _matches_scope(self, settings: SiteLimit, client: EnphaseEVClient) -> bool:
        return self._scope == GatewayScope(settings.serial, client.credential_revision)

    async def _record_foreground(
        self, actual: SiteLimit, cloud: SiteLimit, client: EnphaseEVClient
    ) -> None:
        previous_failures = self._failures
        self._success(actual, cloud)
        if previous_failures:
            await self._save_deadlines()
            if not self._matches_scope(actual, client):
                raise ValueError

    async def _read_limit(self, serial: str, client: EnphaseEVClient) -> SiteLimit:
        """Require real settings for both write preflight and confirmation."""
        actual = await self.read(serial, client)
        if actual is None:
            self._record_metadata_only()
            raise GatewayConflict
        return actual

    async def prepare(
        self, client: EnphaseEVClient, *, confirmed: SiteLimit | None = None
    ) -> SiteLimit:
        """Require fresh, consistent settings before modifying the known DPEL schema."""
        if self._task is not None:
            await asyncio.shield(self._task)
        cloud = self._cloud
        if cloud is None or not self._matches_scope(cloud, client):
            raise ValueError
        actual = await self._read_limit(cloud.serial, client)
        await self._record_foreground(actual, cloud, client)
        if not self._writable or (
            actual != confirmed
            if confirmed is not None
            else not actual.agrees_with_cloud(cloud)
        ):
            raise GatewayConflict
        return actual

    async def write(
        self,
        client: EnphaseEVClient,
        baseline: SiteLimit,
        watts: int | None,
        slew: float,
        authorize: Callable[[], None],
        acknowledge: Callable[[], Awaitable[None]],
        *,
        confirmed: SiteLimit | None = None,
    ) -> LocalWriteResult:
        """Distinguish a deferred readback from a verified match or mismatch."""
        if self._fingerprint is None:
            raise ValueError
        # Before sending, require the entire approved document to be unchanged.
        # Only post-write readback may disregard inactive target fields.
        if await self.prepare(client, confirmed=confirmed) != baseline:
            raise GatewayConflict
        prior_result = self._result
        pin = aiohttp.Fingerprint(bytes.fromhex(self._fingerprint))
        sent = False

        def before_headers() -> None:
            nonlocal sent
            if (
                self.monitor_only
                or sent
                or time.monotonic() < self._device_after
                or not self._owner.usable
                or not self._matches_scope(baseline, client)
            ):
                raise ValueError
            authorize()
            sent = True
            self._write_outcome = "unconfirmed"
            self.last_reading = None
            self._result = {"status": GatewayStatus.CHECKING}

        self._stage = "submission"
        accepted = False
        self._write_outcome = "not_sent"
        self._write_status = None
        async with client.gateway_session(guarded=True) as session:
            try:
                gateway = surface.PinnedGateway(session, pin, self._device_response)
                async with gateway.submit(
                    self._owner.token, watts, slew, before_headers
                ) as response:
                    accepted = response.accepted
                    self._write_status = response.status
                    if response.rejected:
                        self._write_outcome = (
                            "denied" if response.denied else "rejected"
                        )
                        self._result = {"status": GatewayStatus.UNAVAILABLE}
                        # A definitive rejection leaves the preflight reading
                        # intact. Never extend its timestamp or restore lost access.
                        if (
                            confirmed is not None
                            and not response.denied
                            and self._matches_scope(baseline, client)
                        ):
                            self.last_reading = baseline
                            self._result = prior_result
                        rejection = GatewayWriteRejected()
                        try:
                            await self._device_response(response)
                        except asyncio.CancelledError as err:
                            raise err from rejection
                        raise rejection
                    try:
                        await self._device_response(response)
                    finally:
                        if accepted:
                            await acknowledge()
            except (aiohttp.ClientError, OSError):
                # A connection error before dispatch leaves no change to reconcile.
                if not sent:
                    raise
        if not self._matches_scope(baseline, client):
            raise ValueError
        if accepted and time.monotonic() < self._device_after:
            return LocalWriteResult.DEFERRED
        actual = await self._read_limit(baseline.serial, client)
        if actual.same_active_settings(baseline) and self._matches_scope(
            baseline, client
        ):
            # Some gateways briefly serve the old document after accepting a POST.
            await asyncio.sleep(1)
            if not self._matches_scope(baseline, client):
                raise ValueError
            actual = await self._read_limit(baseline.serial, client)
        cloud = self._cloud
        if cloud is None or not self._matches_scope(actual, client):
            raise ValueError
        self._next = time.monotonic() + _OBSERVATION_INTERVAL_SECONDS
        await self._record_foreground(actual, cloud, client)
        if not actual.matches_target(watts, slew):
            return LocalWriteResult.MISMATCH
        self._write_outcome = "confirmed"
        return LocalWriteResult.CONFIRMED

    def reserve_scope(self, coord: EnphaseCoordinator) -> GatewayScope | None:
        """Bind local reserve to the paired, unambiguous IQ Gateway."""
        scope = self._scope
        entry = coord.config_entry
        if (
            scope
            and coord.runtime_active
            and entry
            and entry.options.get(OPT_LOCAL_GATEWAY_ENABLED)
            and entry.options.get(OPT_LOCAL_GATEWAY_PIN) == self._fingerprint
            and self._fingerprint
            and coord.client.credential_revision == scope.revision
            and self._owner.serial == scope.serial
            and self._owner.usable
            and coord.inventory_view.verified_primary_gateway_identity(
                require_single=True
            )
            == (scope.serial, False)
        ):
            return scope
        return None

    async def read_reserve(
        self, coord: EnphaseCoordinator, scope: GatewayScope
    ) -> ReserveReading:
        """Read only SecCtrl, reusing the pinned session and owner renewal cycle."""
        owner = self._owner

        def guard() -> None:
            if (
                self.reserve_scope(coord) != scope
                or self._owner is not owner
                or self._access_delay("reserve") > 0
            ):
                raise ValueError

        async with self._optional_reader(
            coord.client, owner, guard, resource="reserve"
        ) as read:
            controller = await read(AGGREGATE)
        return ReserveReading.parse(controller)

    async def battery_scheduler(
        self,
        client: EnphaseEVClient,
        authorize: Callable[[int, bool], None],
        mode: int | None = None,
        *,
        release_only: int | None = None,
        expected: int | None = None,
        prepare: SchedulerPreparation | None = None,
    ) -> tuple[BatteryScheduler, bool]:
        """Return verified state and whether a write was confirmed. Never replay a POST."""
        scope, owner = self._scope, self._owner
        if not scope or not self._fingerprint or owner.serial != scope.serial:
            raise ValueError

        def guard() -> None:
            if (
                (self.monitor_only and mode is not None)
                or self._scope != scope
                or client.credential_revision != scope.revision
                or self._owner is not owner
                or not owner.usable
                or time.monotonic() < self._device_after
            ):
                raise ValueError

        guard()
        pin = aiohttp.Fingerprint(bytes.fromhex(self._fingerprint))
        async with client.gateway_session(guarded=True) as session:
            gateway = surface.PinnedGateway(session, pin, self._device_response)

            async def read_scheduler() -> BatteryScheduler:
                reading = BatteryScheduler.parse(
                    await gateway.scheduler_request(owner.token, guard)
                )
                guard()
                return reading

            state = await read_scheduler()
            if mode is None or (
                release_only is not None and state.override != release_only
            ):
                return state, False
            if (
                expected is not None
                and expected != state.override
                and release_only is None
            ) or (release_only is not None and release_only not in state.supported):
                raise SchedulerConflict(state)
            if mode != BatteryOverride.RELEASE and (
                mode not in state.supported
                or (
                    mode == BatteryOverride.CHARGE_FROM_GRID
                    and state.charge_from_grid_allowed is not True
                )
                or state.override not in (BatteryOverride.RELEASE, *state.supported)
            ):
                raise SchedulerConflict(state)
            sent = False

            def before_write() -> None:
                nonlocal sent
                guard()
                if sent:
                    raise GatewayConflict
                authorize(mode, True)
                sent = True

            if prepare is not None:
                validate = await prepare(state)
                # A durable save can take time. Never act on a stale preflight.
                fresh = await read_scheduler()
                if fresh.override != state.override or mode not in fresh.supported:
                    raise SchedulerConflict(fresh)
                validate(fresh)
            authorize(mode, False)
            try:
                ack = await gateway.scheduler_request(owner.token, before_write, mode)
            except (aiohttp.ClientError, OSError, ValueError, RecursionError):
                if not sent:
                    raise
                # A lost acknowledgement must never cause another write.
                ack = {}
            guard()
            actual = await read_scheduler()
            acknowledged = (
                type(ack.get("acb_debug_mode")) is int and ack["acb_debug_mode"] == mode
            )
            if (
                prepare is not None
                and sent
                and actual.override == BatteryOverride.RELEASE
            ):
                # The scheduler can lag a dispatched start, even if the response was lost.
                # Recheck once without ever resending or adopting a different mode.
                await asyncio.sleep(TIMED_START_RECHECK_SECONDS)
                guard()
                actual = await read_scheduler()
            if (
                not acknowledged
                or actual.override != mode
                or (mode != BatteryOverride.RELEASE and mode not in actual.supported)
            ):
                raise SchedulerConflict(actual)
            return actual, True


TIMED_START_RECHECK_SECONDS = 1


type SchedulerPreparation = Callable[
    [BatteryScheduler], Awaitable[Callable[[BatteryScheduler], None]]
]


class BatteryScheduler(NamedTuple):
    """Separate a persistent override from the currently executing mode."""

    override: int
    current: int
    supported: tuple[BatteryOverride, ...]
    charge_from_grid_allowed: bool | None
    soc: int | None = None
    reserve: float | None = None

    @classmethod
    def parse(cls, data: dict[str, object]) -> BatteryScheduler:
        override, current = data.get("acb_debug_mode"), data.get("acb_current_mode")
        labels = data.get("sched_mode_key")
        if (
            type(override) is not int
            or not -1 <= override <= 255
            or type(current) is not int
            or not 0 <= current <= 255
            or not isinstance(labels, list)
            or not labels
        ):
            raise ValueError
        expected = {
            BatteryOverride.ZERO_NET: "ZN - Zero Net",
            BatteryOverride.CHARGE_FROM_GRID: "CG - Charge From Grid",
            BatteryOverride.DISCHARGE_TO_GRID: "DG - Discharge to Grid",
            BatteryOverride.NO_DISCHARGE: "ND - No Discharge",
            BatteryOverride.DISCHARGE_TO_LOAD: "DL - Discharge to Load",
        }
        supported = tuple(
            mode
            for mode, name in expected.items()
            if mode < len(labels)
            and isinstance(label := labels[mode], str)
            and label.strip().casefold() in (name.casefold(), name[5:].casefold())
        )
        allowed = data.get("Charge From Grid Allowed")
        soc = data.get("agg_soc")
        capacity, backup = data.get("max_energy"), data.get("Agg Backup Energy")
        return cls(
            override,
            current,
            supported,
            allowed if isinstance(allowed, bool) else None,
            soc if type(soc) is int and 0 <= soc <= 100 else None,
            (
                100 * backup / capacity
                if type(capacity) is int
                and type(backup) is int
                and 0 <= backup <= capacity
                and capacity > 0
                else None
            ),
        )
