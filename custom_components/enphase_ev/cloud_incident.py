"""Read-only outage observations and measurement clocks for one entry."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Literal

from .const import (
    CLOUD_TELEMETRY_STALE_AFTER_S,
    EVSE_LAST_REPORT_FALLBACK,
    EVSE_OBSERVED_IDLE,
    EVSE_STATUS_VALID_UNTIL,
    EVSE_RESTORED_POWER_UNTIL,
)
from .sensor_battery_helpers import battery_last_reported_snapshot
from .summary import charger_sample_datetime

if TYPE_CHECKING:
    from .coordinator import EnphaseCoordinator
    from .state_models import EndpointFamilyHealth


_IDLE_CHARGER_STALE_AFTER = timedelta(minutes=75)


def transient_failure(health: EndpointFamilyHealth) -> bool:
    """Provider and transport errors do not establish missing capability."""
    return (
        health.transport_failure
        or health.last_status == 429
        or 500 <= (health.last_status or 0) < 600
    )


@dataclass(frozen=True, slots=True)
class CloudIncident:
    """Count affected services once and retain evidence through partial recovery."""

    phase: Literal["ok", "outage", "recovering"] = "ok"
    started: datetime | None = None
    affected: frozenset[str] = frozenset()
    stale: tuple[tuple[str, str], ...] = ()

    def observe(
        self, failed: frozenset[str], stale: dict[str, str], now: datetime
    ) -> CloudIncident:
        readings = tuple(sorted(stale.items()))
        if len(failed) >= 3:
            return CloudIncident(
                "outage", self.started or now, self.affected | failed, readings
            )
        if self.phase == "outage" or self.affected.intersection(failed):
            return CloudIncident("recovering", self.started, self.affected, readings)
        return CloudIncident(stale=readings)


def _report_time(summary: Callable[[], Mapping[str, object]]) -> object:
    """An incomplete device inventory must not erase other source clocks."""
    try:
        return summary().get("latest_reported")
    except (AttributeError, TypeError, ValueError, RuntimeError, OverflowError):
        return None


def measurement_stale(now: datetime, stamp: datetime) -> bool:
    """Use one expiry boundary for telemetry and its status marker."""
    return (now - stamp).total_seconds() >= CLOUD_TELEMETRY_STALE_AFTER_S


def inverter_report_deadline(coord: EnphaseCoordinator, stamp: datetime) -> datetime:
    """Allow one inventory interval only for reports fresh when acquired."""
    acquired = coord.inventory_runtime.inventory_only_report_received_utc
    if acquired is None or stamp > acquired or measurement_stale(acquired, stamp):
        return stamp + timedelta(seconds=CLOUD_TELEMETRY_STALE_AFTER_S)
    # Dashboard reads can delay the start of the inventory cache interval.
    completed = coord.endpoint_family_last_success_utc("inverter_inventory") or acquired
    interval = coord.inverter_inventory_cache_seconds
    return max(
        completed, stamp + timedelta(seconds=CLOUD_TELEMETRY_STALE_AFTER_S)
    ) + timedelta(seconds=interval)


def _idle_charger_site_energy(
    coord: EnphaseCoordinator,
    now: datetime,
    stamp: datetime,
    data: Mapping[str, Mapping[str, object]],
) -> bool:
    """Apply the idle charger interval where chargers are the only meters."""
    serials = set(coord._status_charger_data_serials or ())
    if (
        now - stamp >= _IDLE_CHARGER_STALE_AFTER
        or not data
        or coord.site_only
        or coord.reload_core_refresh_pending
        or not coord.evse_status_available
        or not coord.energy.service_available
        or not coord.has_authoritative_evse_status()
        or serials != data.keys()
        or not all(sn.strip() for sn in serials)
        or not coord.inventory_runtime.confirms_charger_only_site(serials)
        or not coord.battery_runtime.site_settings_exclude_storage()
        or coord.grid_outage_has_battery is True
        or coord.battery_storage_discovery.discoverable_serials
        or coord.iter_battery_serials()
    ):
        return False

    # A missing charging flag can normalize to False. Only a live observation
    # can establish idle, and it must belong to this publication.
    live = coord.live_status_runtime
    for serial, row in data.items():
        until = row.get(EVSE_STATUS_VALID_UNTIL)
        report = charger_sample_datetime(row.get("last_reported_at"))
        if (
            row.get("actual_charging") is not False
            or row.get(EVSE_OBSERVED_IDLE) is not True
            or row.get(EVSE_LAST_REPORT_FALLBACK) is True
            or EVSE_RESTORED_POWER_UNTIL in row
            or row.get("charging") is True
            or row.get("mqtt_charging") is True
            or not isinstance(until, datetime)
            or until.tzinfo is None
            or until <= now
            or report is None
            or not timedelta(0) <= now - report < _IDLE_CHARGER_STALE_AFTER
        ):
            return False
        # Use the same expiry and idle ordering as the charging power sensor.
        if live is not None and (
            mqtt := live.charger_reading(
                serial, idle_reported_at_ts=row.get("idle_reported_at_ts")
            )
        ):
            _, reading = mqtt
            if (reading.watts is not None and reading.watts > 0) or any(
                phase.get("charger_w", 0) > 0
                for phase in (reading.phase_measurements or {}).values()
            ):
                return False
    return True


def stale_sources(
    coord: EnphaseCoordinator, now: datetime, data: Mapping[str, Mapping[str, object]]
) -> dict[str, str]:
    """Use measurement timestamps, not changing values or HTTP receipt times."""
    sources: dict[str, object] = {
        "site_energy": getattr(coord.energy, "source_timestamp", None),
        "battery": _report_time(lambda: battery_last_reported_snapshot(coord)),
        "gateway": _report_time(coord.gateway_inventory_summary),
        # Idle chargers can report hourly. Apply their grace period before
        # selecting the oldest report so active chargers keep the normal limit.
        "charger": min(
            (
                stamp
                for row in data.values()
                if (stamp := charger_sample_datetime(row.get("last_reported_at")))
                is not None
                and (
                    row.get("actual_charging") is not False
                    or now - stamp >= _IDLE_CHARGER_STALE_AFTER
                )
            ),
            default=None,
        ),
    }
    sun = coord.hass.states.get("sun.sun")
    if (
        sun is not None
        and sun.state == "above_horizon"
        and (now - sun.last_changed).total_seconds() >= CLOUD_TELEMETRY_STALE_AFTER_S
    ):
        if coord.include_inverters:
            sources["microinverters"] = _report_time(
                coord.microinverter_inventory_summary
            )
        if not coord.mqtt_power_readings_available:
            sources["current_power"] = coord.current_power_snapshot.sample_utc
    return {
        key: stamp.isoformat()
        for key, stamp in sources.items()
        if isinstance(stamp, datetime)
        and stamp.tzinfo is not None
        and measurement_stale(now, stamp)
        and not (
            key == "microinverters" and now < inverter_report_deadline(coord, stamp)
        )
        and not (
            key == "site_energy" and _idle_charger_site_energy(coord, now, stamp, data)
        )
    }
