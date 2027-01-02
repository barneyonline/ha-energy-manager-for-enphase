"""Define runtime objects stored on Home Assistant config entries."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.util import dt as dt_util

from .api_client.standalone_evse import (
    EVSE_LIVE_FRESHNESS_S,
    stream_standalone_evse,
)
from .const import DOMAIN
from .api_models import ALL_LIVE_FIELDS
from .live_status import LiveStatusRuntime
from .runtime_helpers import coerce_optional_text

if TYPE_CHECKING:  # pragma: no cover
    from homeassistant.core import HomeAssistant

    from .activity import ActivityPublisher
    from .api_models import LivePowerReading, LivePowerSample, LiveStatusFrame
    from .battery_schedule_editor import BatteryScheduleEditorManager
    from .coordinator import EnphaseCoordinator
    from .evse_runtime import ChargingStartIntent, InFlightChargingCommand
    from .evse_schedule_editor import EvseScheduleEditorManager
    from .evse_firmware import EvseFirmwareDetailsManager
    from .firmware_catalog import FirmwareCatalogManager
    from .gateway_software_update import GatewaySoftwareUpdateManager
    from .weather import EnphaseWeatherCoordinator


# A command and its confirmed report belong to one bounded Live Power session.
_COMMAND_LIVE_POWER_WINDOW = timedelta(minutes=15)


@dataclass(slots=True)
class _PendingChargingCommand:
    """An accepted intent can outlive a failed attempt to open Live Power."""

    charging: bool
    dispatched_at: datetime
    accepted_at: datetime
    last_dispatched_at: datetime
    prior_covered_from: datetime | None = None
    covered: bool = False
    allow_retry: bool = False
    start_intent: ChargingStartIntent | None = None
    adjusting_current: bool = False

    def retry_coverage(self, command: InFlightChargingCommand) -> bool | None:
        """Return prior session coverage, or None for a distinct command."""
        if (
            self.charging != command.charging
            or self.allow_retry
            or self.start_intent != command.start_intent
        ):
            return None
        return self.covered


@dataclass(slots=True)
class EnphaseRuntimeData:
    """Runtime objects attached to a loaded config entry."""

    coordinator: EnphaseCoordinator
    live_status: LiveStatusRuntime = field(
        default_factory=LiveStatusRuntime, init=False
    )
    _session_standalone_serial: str | None = field(default=None, init=False)
    _charging_reports: dict[str, tuple[bool, datetime]] = field(
        default_factory=dict, init=False
    )
    _commanded_charging: dict[str, list[_PendingChargingCommand]] = field(
        default_factory=dict, init=False
    )
    activity_publisher: ActivityPublisher | None = None
    firmware_catalog: FirmwareCatalogManager | None = None
    evse_firmware_details: EvseFirmwareDetailsManager | None = None
    gateway_software_update: GatewaySoftwareUpdateManager | None = None
    battery_schedule_editor: BatteryScheduleEditorManager | None = None
    evse_schedule_editor: EvseScheduleEditorManager | None = None
    weather_coordinator: EnphaseWeatherCoordinator | None = None
    weather_discovery_task: asyncio.Task[None] | None = None
    reload_suppression_count: int = 0
    internal_data_updates: list[dict[str, tuple[bool, Any]]] = field(
        default_factory=list, repr=False
    )
    applied_data: dict[str, Any] | None = None
    applied_options: dict[str, Any] | None = None
    preserve_for_reload: bool = False
    unload_task: asyncio.Task[bool] | None = field(default=None, repr=False)
    update_listener_lock: asyncio.Lock = field(
        default_factory=asyncio.Lock,
        repr=False,
    )

    def mark_internal_data_update(
        self, before: dict[str, Any], after: dict[str, Any]
    ) -> None:
        """Remember only fields changed by integration-owned persistence."""
        self.internal_data_updates.append(
            {
                key: (key in after, after.get(key))
                for key in before.keys() | after.keys()
                if (key in before, before.get(key)) != (key in after, after.get(key))
            }
        )
        self.reload_suppression_count += 1

    def unmark_internal_data_update(self) -> None:
        """Undo the last synchronous persistence attempt when it failed."""
        if self.internal_data_updates:
            self.internal_data_updates.pop()
        self.reload_suppression_count = max(0, self.reload_suppression_count - 1)

    def consume_internal_data_updates(self) -> None:
        """Advance applied data without swallowing concurrent user changes."""
        if self.applied_data is not None:
            for changes in self.internal_data_updates:
                for key, (present, value) in changes.items():
                    if present:
                        self.applied_data[key] = value
                    else:
                        self.applied_data.pop(key, None)
        self.internal_data_updates.clear()
        self.reload_suppression_count = 0

    def _discover_live_power_route(
        self, *, display: bool = False
    ) -> tuple[str | None, str | None] | None:
        """Distinguish an unsupported site from incomplete discovery.

        Display state can outlast the inventory proof by one scheduled renewal.
        Starting a stream always requires the unexpired proof.
        """
        coordinator = self.coordinator
        inventory = getattr(coordinator, "inventory_view", None)
        if inventory is None:
            return None
        try:
            gateway = inventory.primary_gateway_serial()
        except Exception:  # noqa: BLE001
            # An inventory read failure is not evidence that a gateway is absent.
            return None
        if gateway is not None:
            return "gateway", gateway
        if getattr(coordinator, "site_only", False):
            return None, None

        inventory_runtime = getattr(coordinator, "inventory_runtime", None)
        if (
            inventory_runtime is None
            or inventory_runtime.gateway_inventory_ready is not True
            or inventory_runtime.gateway_inventory_empty is not True
            or (
                inventory_runtime.gateway_inventory_display_expired
                if display
                else inventory_runtime.gateway_inventory_expired
            )
            or inventory_runtime.unverified_gateway_serials
            or getattr(coordinator, "_reload_core_pending", False)
        ):
            return None
        try:
            if inventory.has_type("envoy"):
                return None
        except Exception:  # noqa: BLE001
            return None

        # Dashboard device inventory can explicitly report no gateway while
        # containing no active members at all. The independent EVSE status
        # response is authoritative for the charger, even in this case.
        if not coordinator.has_authoritative_evse_status():
            return None
        serials = getattr(coordinator, "_status_charger_data_serials", None)
        if not isinstance(serials, list) or not all(serials):
            return None
        if len(serials) == 1:
            return "standalone_evse", serials[0]
        return None, None

    def live_power_route(self) -> tuple[str | None, str | None]:
        """Select a gateway first, or one EVSE with confirmed gateway absence."""
        return self._discover_live_power_route() or (None, None)

    def displayed_live_power_route(self) -> tuple[str | None, str | None]:
        """Keep the confirmed source while its scheduled renewal is running."""
        return self._discover_live_power_route(display=True) or (None, None)

    async def async_renew_live_power_route(self) -> None:
        """Renew an expired proof before a command uses the displayed source."""
        if self.live_power_serial() is None and self.displayed_live_power_route()[1]:
            await self.coordinator.inventory_runtime._async_refresh_devices_inventory()
            self.sync_live_status_gateway()
            await self.live_status.async_wait_for_route_cleanup()

    def standalone_live_capability(self) -> bool | None:
        """Return confirmed support, confirmed absence, or unknown topology.

        Registration may retain previously discovered entities while the
        transport is not ready. Never use retained entities to start a stream.
        """
        route = self._discover_live_power_route()
        if route is None:
            return None
        if route[0] == "gateway":
            # A cached gateway identity can select the existing gateway route
            # but is not sufficient evidence to delete a standalone entity.
            coordinator = self.coordinator
            inventory = getattr(coordinator, "inventory_runtime", None)
            if (
                getattr(coordinator, "_reload_core_pending", False)
                or inventory is None
                or inventory.gateway_inventory_ready is not True
                or inventory.gateway_inventory_empty is not False
                or inventory.unverified_gateway_serials
                or inventory.gateway_inventory_expired
            ):
                return None
        return route[0] == "standalone_evse"

    def standalone_live_serial(self) -> str | None:
        """Return the displayed standalone charger, not a gateway identity."""
        source, serial = self.displayed_live_power_route()
        return serial if source == "standalone_evse" else None

    def live_power_serial(self) -> str | None:
        """Return the identity of the selected Live Power source."""
        return self.live_power_route()[1]

    def configure_live_meters(
        self, *, battery: bool, consumption: bool, grid: bool
    ) -> None:
        """Align frame validation and listener readiness with the site meters."""
        fields = set(ALL_LIVE_FIELDS)
        if not battery:
            fields = {"solar_w"}
            if consumption:
                fields.add("home_w")
            if grid:
                fields.add("grid_w")
        required = frozenset(fields)
        if (client := getattr(self.coordinator, "client", None)) is not None:
            client.live_power_fields = required
        self.live_status.configure_fields(
            frozenset({"grid_w"}) if self.standalone_live_serial() else required
        )

    def reset_auto_live_power(self) -> None:
        """Forget pending confirmations and the baseline when the option changes."""
        self._charging_reports.clear()
        self._commanded_charging.clear()

    def _pending_charging_commands(
        self, serial: str, now: datetime
    ) -> list[_PendingChargingCommand]:
        """Return unexpired commands in acceptance order."""
        return [
            command
            for command in self._commanded_charging.get(serial, [])
            if now - command.accepted_at < _COMMAND_LIVE_POWER_WINDOW
        ]

    def _store_pending_commands(
        self, serial: str, pending: list[_PendingChargingCommand]
    ) -> None:
        if pending:
            self._commanded_charging[serial] = pending
        else:
            self._commanded_charging.pop(serial, None)

    def observe_evse_charging(
        self,
        reports: dict[str, tuple[bool, datetime]] | None,
        *,
        charger_data: Mapping[str, Mapping[str, object]] | None = None,
    ) -> None:
        """Consume confirmed changes once, including while a session is active."""
        previous = self._charging_reports
        self._charging_reports = {}
        if not reports:
            return
        coord = self.coordinator
        now = dt_util.utcnow()
        cutoff = now - timedelta(seconds=coord.evse_runtime.status_stale_window_s())
        changed = False
        for serial, (charging, observed) in reports.items():
            if not cutoff < observed <= now:
                continue
            prior = previous.get(serial)
            if prior is not None and observed <= prior[1]:
                self._charging_reports[serial] = prior
                continue
            self._charging_reports[serial] = (charging, observed)
            pending = self._pending_charging_commands(serial, now)
            # Poll processing can finish after a newer request has started.
            # Reconcile only the commands that existed at observation time.
            disconnected = (
                not charging
                and charger_data is not None
                and charger_data.get(serial, {}).get("mqtt_plugged") is False
            )
            # A report can confirm the first attempt. A disconnect must
            # postdate the latest attempt to retire the whole request.
            later = [
                cmd
                for cmd in pending
                if (
                    cmd.last_dispatched_at
                    if disconnected or cmd.charging != charging
                    else cmd.dispatched_at
                )
                > observed
            ]
            if later:
                del pending[-len(later) :]
            # Idle ends a known current adjustment even after a poll gap.
            # A Start from idle still needs its own matching report.
            transitioned = (
                prior is not None and prior[1] > cutoff and prior[0] != charging
            )
            skipped = None
            if (
                pending
                and pending[0].charging != charging
                and (
                    pending[0].adjusting_current or (transitioned and len(pending) > 1)
                )
            ):
                skipped = pending.pop(0)
            match = None
            if pending and pending[0].charging == charging:
                match = pending.pop(0)
            # Match a final Stop before retiring the rest of this connection.
            if disconnected:
                pending.clear()
                coord.evse_runtime.retire_live_power_commands(serial, observed)
            self._store_pending_commands(serial, pending + later)
            # A later session already covered this reading. A request still
            # awaiting acceptance cannot suppress an external transition.
            if later and not pending:
                revised = later[0]
                if revised.start_intent is not None:
                    revised.adjusting_current = revised.start_intent.adjusts_current(
                        charging
                    )
                if (
                    match is None
                    and revised.charging == charging
                    and revised.prior_covered_from is not None
                    and revised.prior_covered_from <= observed
                ):
                    continue
            if any(cmd.covered for cmd in later):
                continue
            # A queued report belongs to the earlier command. Only the
            # latest one can also confirm a same-direction retry in flight.
            already_covered = match is not None and match.covered
            if transitioned and not already_covered:
                changed = True
            if not pending or (match is None and transitioned):
                previous_command = match or skipped
                coord.evse_runtime.record_live_power_report(
                    serial,
                    charging,
                    observed,
                    session_active=self._session_covers(serial),
                    confirms_stop=not charging and match is not None,
                    retry_coverage=(
                        previous_command.retry_coverage
                        if previous_command is not None and not disconnected
                        else None
                    ),
                )
        if changed:
            self._start_automatic_live_power(charger_data=charger_data)

    def _session_covers(self, serial: str) -> bool:
        """Use the route that opened the stream, even if inventory changes."""
        return self.live_status.live_power_active and (
            self._session_standalone_serial is None
            or serial == self._session_standalone_serial
        )

    def _cover_pending_commands(self) -> None:
        """A gateway session serves every charger on the site."""
        self.coordinator.evse_runtime.cover_reported_commands(self._session_covers)
        for serial, pending in self._commanded_charging.items():
            if self._session_covers(serial):
                for command in pending:
                    command.covered = True

    def observe_charging_command(
        self, serial: str, command: InFlightChargingCommand
    ) -> None:
        """Show power early, without treating acceptance as confirmed charging."""
        now = dt_util.utcnow()
        pending = self._pending_charging_commands(serial, now)
        if command.noop_charging is not None:
            # A no-op permits a new attempt but cannot cancel a command
            # that Enphase already accepted.
            if pending and pending[-1].charging != command.noop_charging:
                pending[-1].allow_retry = True
            return
        if command.reported:
            # The response completes a transition already seen by the poll.
            self._commanded_charging.pop(serial, None)
            if not command.covered:
                self._start_automatic_live_power()
            return
        # A revised current cannot turn a pending restart into an adjustment
        # just because the preceding Stop was confirmed during this request.
        adjusting_current = command.adjusting_current and (
            not pending or pending[-1].adjusting_current
        )
        first_dispatch = command.dispatched_at
        prior_covered_from = None
        if pending and pending[-1].charging == command.charging:
            previous = pending[-1]
            coverage = previous.retry_coverage(command)
            if coverage:
                # Keep the original session window, but a snapshot before
                # this retry cannot retire the newly dispatched request.
                pending[-1].last_dispatched_at = command.dispatched_at
                return
            pending.pop()
            prior_covered_from = previous.prior_covered_from
            if coverage is False:
                # An exact retry after backoff still shares the original report.
                first_dispatch = previous.dispatched_at
            elif previous.covered and prior_covered_from is None:
                prior_covered_from = previous.dispatched_at
        pending.append(
            _PendingChargingCommand(
                command.charging,
                first_dispatch,
                now,
                last_dispatched_at=command.dispatched_at,
                prior_covered_from=prior_covered_from,
                start_intent=command.start_intent,
                adjusting_current=adjusting_current,
            )
        )
        self._commanded_charging[serial] = pending
        self._start_automatic_live_power()

    def _start_automatic_live_power(
        self,
        *,
        charger_data: Mapping[str, Mapping[str, object]] | None = None,
    ) -> None:
        """Start once, without extending a session or ignoring provider delays."""
        coord = self.coordinator
        if self.live_status.live_power_active:
            self._cover_pending_commands()
            return
        if (
            self.live_status.auto_live_power_backoff
            or not coord.can_start_automatic_live_power()
        ):
            return
        self.start_live_power(coord.hass, charger_data=charger_data)

    def start_live_power(
        self,
        hass: HomeAssistant,
        *,
        charger_data: Mapping[str, Mapping[str, object]] | None = None,
    ) -> bool:
        """Start the entry's stream for the selected gateway or charger."""
        coordinator = self.coordinator
        if self.live_status.live_power_active:
            return True
        source, serial = self.live_power_route()
        if serial is None:
            return False
        if source == "standalone_evse":
            started = self.live_status.start_live_power(
                hass,
                partial(
                    stream_standalone_evse,
                    coordinator.client,
                    receive_charger=self.live_status.receive_live_charger,
                    control_stream_active=coordinator._streaming_active,
                ),
                serial,
                freshness_s=EVSE_LIVE_FRESHNESS_S,
            )
            if started:
                self._session_standalone_serial = serial
                self._cover_pending_commands()
                self._displayed_session_serial()
            return started
        stream = coordinator.client.stream_live_power
        if chargers := self.live_status.charger_serials:
            stream = partial(
                stream,
                charger_serials=chargers,
                meter_requests=self._live_charger_meter_requests(
                    chargers, charger_data
                ),
                receive_charger=self.live_status.receive_live_charger,
            )
        started = self.live_status.start_live_power(hass, stream, serial)
        if started:
            self._session_standalone_serial = None
            self._cover_pending_commands()
        return started

    def _live_charger_meter_requests(
        self,
        serials: tuple[str, ...],
        charger_data: Mapping[str, Mapping[str, object]] | None = None,
    ) -> frozenset[str]:
        """Request MeterValues on the regional path used by the homeowner app."""
        coordinator = self.coordinator
        country = (
            coerce_optional_text(coordinator.battery_country_code)
            or coerce_optional_text(
                coordinator.inventory_state.cloud_metadata.get("country")
            )
            or ""
        ).upper()
        if coordinator.battery_is_emea is not True and country not in {
            "AU",
            "AUS",
            "AUSTRALIA",
            "NZ",
            "NZL",
            "NEW ZEALAND",
        }:
            return frozenset()
        # Automatic starts run before HA publishes the accepted coordinator rows.
        data = charger_data if charger_data is not None else coordinator.data or {}
        return frozenset(
            serial
            for serial in serials
            if (charger := data.get(serial))
            and charger.get("mqtt_plugged", charger.get("plugged")) is True
        )

    async def read_live_power_sample(
        self, gateway: str, publish: Callable[[LivePowerReading], None]
    ) -> LiveStatusFrame | LivePowerSample | None:
        """Read charger topics at the same cadence while an EV is charging."""
        coordinator = self.coordinator
        data = coordinator.data or {}
        active = tuple(
            serial
            for serial in self.live_status.charger_serials
            if (charger := data.get(serial))
            and charger.get("mqtt_charging", charger.get("actual_charging")) is True
        )
        if active:
            return await coordinator.client.read_live_power_with_chargers(
                gateway,
                active,
                meter_requests=self._live_charger_meter_requests(active),
                publish=publish,
            )
        interval = coordinator.update_interval
        return await coordinator.client.read_live_power_sample(
            gateway, interval_s=interval.total_seconds() if interval else 0.0
        )

    def _displayed_session_serial(self) -> str | None:
        """Track the current inventory proof even before renewal begins."""
        source, serial = self.displayed_live_power_route()
        if self.live_status.live_power_active:
            self.live_status.schedule_route_check(
                (
                    self.coordinator.inventory_runtime.gateway_inventory_display_deadline
                    if source == "standalone_evse"
                    else None
                ),
                self._displayed_session_serial,
            )
        return serial

    def sync_live_status_gateway(self) -> None:
        """Refresh the source identity for live and scheduled readings."""
        self.live_status.sync_gateway(self._displayed_session_serial)

    async def async_stop_weather(self) -> None:
        """Stop and release the optional weather child coordinator."""

        task = self.weather_discovery_task
        self.weather_discovery_task = None
        try:
            if isinstance(task, asyncio.Task) and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        finally:
            coordinator = self.weather_coordinator
            self.weather_coordinator = None
            if coordinator is not None:
                coordinator.mark_stopped()


type EnphaseConfigEntry = ConfigEntry[EnphaseRuntimeData]


def get_runtime_data(entry: EnphaseConfigEntry) -> EnphaseRuntimeData:
    """Return runtime data for a loaded config entry."""

    runtime_data = getattr(entry, "runtime_data", None)
    if isinstance(runtime_data, EnphaseRuntimeData):
        return runtime_data

    # Home Assistant only populates runtime_data while the config entry is loaded.
    raise RuntimeError(f"Missing runtime data for entry {entry.entry_id}")


def iter_coordinators(
    hass: HomeAssistant, *, site_ids: set[str] | None = None
) -> list[EnphaseCoordinator]:
    """Return coordinators from loaded config entries."""

    coordinators: list[EnphaseCoordinator] = []
    seen: set[str] = set()
    for entry in hass.config_entries.async_entries(DOMAIN):
        runtime_data = loaded_runtime_data(entry)
        if runtime_data is None:
            continue
        coord = runtime_data.coordinator
        site_id = str(getattr(coord, "site_id", ""))
        if site_ids and site_id not in site_ids:
            continue
        # Multiple entries can reference the same Enphase site during reload workflows.
        if site_id in seen:
            continue
        seen.add(site_id)
        coordinators.append(coord)
    return coordinators


def loaded_runtime_data(entry: EnphaseConfigEntry) -> EnphaseRuntimeData | None:
    """Return action-routing state only while the entry is actually loaded."""

    if entry.state is not ConfigEntryState.LOADED or entry.disabled_by is not None:
        return None
    runtime_data = getattr(entry, "runtime_data", None)
    return runtime_data if isinstance(runtime_data, EnphaseRuntimeData) else None
