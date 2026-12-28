"""Validity of observations, independent of polling and restore storage."""

from __future__ import annotations

from datetime import datetime, time as dt_time, timedelta, timezone
from typing import TYPE_CHECKING, NamedTuple

from homeassistant.util import dt as dt_util

from .const import (
    BATTERY_BACKUP_HISTORY_CACHE_TTL,
    CLOUD_TELEMETRY_STALE_AFTER_S,
    HEATPUMP_RUNTIME_STATE_STALE_AFTER_S,
    HEATPUMP_DAILY_CONSUMPTION_STALE_AFTER_S,
)
from .sensor_snapshot_helpers import parse_gateway_timestamp
from .sensor_battery_helpers import (
    battery_last_reported_members,
    battery_snapshot_last_reported,
)

if TYPE_CHECKING:
    from .coordinator import EnphaseCoordinator


def deadline(
    *observations: object, seconds: float = CLOUD_TELEMETRY_STALE_AFTER_S
) -> datetime | None:
    """Bound a reading by the oldest known contributing observation."""
    oldest = min(
        (
            value
            for value in observations
            if isinstance(value, datetime) and value.tzinfo is not None
        ),
        default=None,
    )
    return oldest + timedelta(seconds=seconds) if oldest is not None else None


def expired(until: datetime | None) -> bool:
    """A reading expires at its deadline, including the exact instant."""
    return until is not None and dt_util.utcnow() >= until


_WINDOW_SECONDS = {
    "heatpump_runtime": HEATPUMP_RUNTIME_STATE_STALE_AFTER_S,
    "heatpump_daily": HEATPUMP_DAILY_CONSUMPTION_STALE_AFTER_S,
    "heatpump_split": HEATPUMP_DAILY_CONSUMPTION_STALE_AFTER_S,
}


def refresh_allowance(coord: EnphaseCoordinator) -> float:
    """Allow one poll after cache eligibility plus time to finish the refresh."""
    return coord.configured_slow_poll_interval + 30.0


def family_window(coord: EnphaseCoordinator, family: str) -> float:
    """Use the same window for expiry and unchanged-value recovery."""
    if family == "battery_backup_history":
        return BATTERY_BACKUP_HISTORY_CACHE_TTL + coord.backup_history_allowance
    if family == "hems_inventory":
        return coord.hems_inventory_expiry_seconds
    return _WINDOW_SECONDS.get(family, CLOUD_TELEMETRY_STALE_AFTER_S)


def family_deadline(coord: EnphaseCoordinator, family: str) -> datetime | None:
    """Use the same verified read for entity availability and its timer."""
    return deadline(
        coord.endpoint_family_last_success_utc(family),
        seconds=family_window(coord, family),
    )


class DailyWindow(NamedTuple):
    reset: datetime | None
    until: datetime | None


def heatpump_daily_window(
    coord: EnphaseCoordinator, snapshot: dict[str, object], key: str
) -> DailyWindow:
    """Bound a daily reading by its source day, receipt and provider sample."""
    day = snapshot.get("day_key")
    zone = snapshot.get("timezone")
    if not isinstance(day, str) or not isinstance(zone, str):
        return DailyWindow(None, None)
    try:
        source_day = dt_util.parse_date(day)
        source_timezone = dt_util.get_time_zone(zone)
    except (TypeError, ValueError):
        return DailyWindow(None, None)
    if source_day is None or source_timezone is None:
        return DailyWindow(None, None)
    reset = datetime.combine(source_day, dt_time.min, tzinfo=source_timezone)
    # Add a local calendar day before converting to UTC across DST.
    midnight: datetime = dt_util.as_utc(reset + timedelta(days=1))
    if key == "daily_energy_wh":
        family = "heatpump_daily"
        success = coord.heatpump_daily_consumption_last_success_utc
        sample = parse_gateway_timestamp(snapshot.get("sampled_at_utc"))
        if sample is not None and not reset <= sample < midnight:
            return DailyWindow(None, None)
    else:
        # Split totals have an independent request without a device timestamp.
        family = "heatpump_split"
        success = coord.heatpump_daily_split_last_success_utc
        sample = None
    until = deadline(success, sample, seconds=family_window(coord, family))
    return DailyWindow(reset, min(midnight, until or midnight))


def heatpump_power_deadline(
    coord: EnphaseCoordinator, first_observed: datetime | None = None
) -> datetime | None:
    """Bound power by its sample and receipt, with a fallback for legacy sensors."""
    return deadline(
        coord.heatpump_power_sample_utc,
        coord.heatpump_power_last_success_utc or first_observed,
    )


def heatpump_attribute_deadlines(
    coord: EnphaseCoordinator,
) -> dict[str, datetime | None]:
    """Give secondary measurements the same expiry on every heat pump sensor."""
    snapshot = coord.heatpump_daily_consumption or {}
    total = heatpump_daily_window(coord, snapshot, "daily_energy_wh")
    split = heatpump_daily_window(coord, snapshot, "daily_grid_wh")
    return {
        "heat_pump_power_w": heatpump_power_deadline(coord),
        "daily_energy_wh": total.until,
        "split_daily_energy_wh": split.until,
        "daily_grid_wh": split.until,
        "daily_battery_wh": split.until,
        "daily_solar_wh": split.until,
        "details": split.until,
    }


def heatpump_attribute_schedule(
    coord: EnphaseCoordinator, primary: datetime | None
) -> tuple[datetime | None, object]:
    """Republish attributes independently without shortening the primary reading."""
    now = dt_util.utcnow()
    until = min(
        (
            stamp
            for stamp in (primary, *heatpump_attribute_deadlines(coord).values())
            if stamp is not None and stamp > now
        ),
        default=None,
    )
    return until, until


def filter_heatpump_attributes(
    coord: EnphaseCoordinator, attrs: dict[str, object]
) -> None:
    for key, until in heatpump_attribute_deadlines(coord).items():
        if key in attrs and (until is None or expired(until)):
            attrs[key] = None


def heatpump_runtime_last_reported(snapshot: dict[str, object]) -> datetime | None:
    return parse_gateway_timestamp(
        snapshot.get("last_report_at")
        if snapshot.get("last_report_at") is not None
        else snapshot.get("last_reported_at")
    )


def heatpump_deadline(
    coord: EnphaseCoordinator, displayed_report: datetime | None = None
) -> datetime | None:
    """Keep runtime state and SG-ready switches on the same clock."""
    snapshot = getattr(coord, "heatpump_runtime_state", None)
    return deadline(
        (
            heatpump_runtime_last_reported(snapshot)
            if isinstance(snapshot, dict)
            else None
        ),
        displayed_report,
        getattr(coord, "heatpump_runtime_state_last_success_utc", None),
        seconds=family_window(coord, "heatpump_runtime"),
    )


def battery_deadline(
    coord: EnphaseCoordinator, *reports: datetime | None
) -> datetime | None:
    """An HTTP success cannot renew an old device measurement."""
    getter = getattr(coord, "endpoint_family_last_success_utc", None)
    receipt = getter("battery_status") if callable(getter) else None
    if not reports:
        reports = tuple(
            battery_snapshot_last_reported(row)
            for row in battery_last_reported_members(coord)
        )
    return deadline(receipt, *reports)


def inverter_meets_floor(wh: object, floor_kwh: float) -> bool:
    """Compare legacy restored values at the precision originally displayed."""
    return isinstance(wh, (int, float)) and round(wh / 1000, 2) >= floor_kwh


def inverter_verified_at(*members: dict[str, object]) -> datetime | None:
    """Return the oldest production observation only if every member is verified."""
    stamps: list[datetime] = []
    for row in members:
        stamp = row.get("production_verified_at")
        if not isinstance(stamp, datetime) or stamp.tzinfo is None:
            return None
        stamps.append(stamp)
    return min(stamps, default=None)


def inverter_deadline(*members: dict[str, object]) -> datetime | None:
    """Never treat a carried counter as a new production observation."""
    verified = inverter_verified_at(*members)
    if members and verified is None:
        # An unverified member immediately invalidates the entire sum.
        return datetime.min.replace(tzinfo=timezone.utc)
    return deadline(verified)


def inverter_connectivity(
    total: int, reporting: int, offline: int, unknown: int
) -> str | None:
    """Only a complete fleet of non-reporting members establishes offline."""
    if total <= 0:
        return None
    if reporting >= total:
        return "online"
    if offline >= total:
        return "offline"
    if not reporting and unknown and offline + unknown >= total:
        return "unknown"
    return "degraded"
