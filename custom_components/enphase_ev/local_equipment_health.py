"""Display-only equipment observations from existing local gateway reads."""

from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from homeassistant.util import dt as dt_util

from .local_controller import (
    MAX_REPORT_AGE,
    REPORT_CLOCK_TOLERANCE,
    controller_inventory,
    controller_report_matches,
)
from .local_meters import normalize_gateway_status, status_token
from .local_panel_energy import MAX_AGE

if TYPE_CHECKING:
    from .coordinator import EnphaseCoordinator
    from .local_meters import GatewayMeter
    from .local_controller import Controller


# Keep two polls at most and independently bound the device's report age.
@dataclass(frozen=True, slots=True)
class _Freshness:
    receipt_seconds: int
    report_age: timedelta
    tolerance: int = REPORT_CLOCK_TOLERANCE

    def accepts(self, stamp: int, now: datetime) -> bool:
        return (
            -self.tolerance <= now.timestamp() - stamp < self.report_age.total_seconds()
        )


_FRESHNESS = {
    "inverter": _Freshness(120, MAX_AGE, tolerance=0),
    "battery": _Freshness(60, timedelta(minutes=10)),
    "controller": _Freshness(60, timedelta(seconds=MAX_REPORT_AGE)),
}
_MAX_DETAILS = 12
_METER_STATES = {
    "error",
    "critical",
    "fault",
    "warning",
    "not_reporting",
    "offline",
    "disconnected",
}


@dataclass(frozen=True, slots=True)
class _Observation:
    status: str
    received: datetime
    reported: int
    since: datetime
    recovered: datetime | None
    expires: datetime


@dataclass(frozen=True, slots=True)
class _Group:
    roster: frozenset[str]
    rows: dict[str, _Observation]


def _device_status(connected: bool, flags: list[str] | tuple[str, ...]) -> str | None:
    """Never turn unrecognised flags or a zero-power reading into a fault."""
    if not connected:
        return "not_reporting"
    if tuple(flags) in (("envoy.global.ok",), ("envoy.global.ok", "prop.done")):
        return "normal"
    return None


def _meter_status(meter: GatewayMeter) -> str | None:
    """Only accept explicit evidence. Opaque flags cannot establish recovery."""
    if meter.healthy:
        return "normal"
    states = {
        normalize_gateway_status(value)
        for value in (meter.status, *meter.flags)
        if status_token(value) in _METER_STATES
    }
    for state in ("error", "not_reporting", "warning"):
        if state in states:
            return state
    if "phase_loss" in meter.flags:
        return "warning"
    return None


def _inventory(
    payload: object, group: str, roster: frozenset[str]
) -> dict[str, tuple[str, int] | None]:
    """Reject duplicate, unmatched and incomplete rosters as a unit."""
    if not isinstance(payload, list):
        return {}
    try:
        (devices,) = (row["devices"] for row in payload if row["type"] == group)
    except (KeyError, TypeError, ValueError):
        return {}
    if not isinstance(devices, list):
        return {}
    observations: dict[str, tuple[str, int] | None] = {}
    for row in devices:
        if not isinstance(row, dict):
            return {}
        if group == "PCU" and row.get("provisioned") is False:
            continue
        serial = row.get("serial_num")
        connected = row.get("communicating")
        flags = row.get("device_status")
        stamp = row.get("last_rpt_date")
        if isinstance(stamp, str) and stamp.isdecimal() and len(stamp) <= 10:
            stamp = int(stamp)
        if (
            row.get("provisioned", group != "PCU") is not True
            or not isinstance(serial, str)
            or serial not in roster
            or serial in observations
        ):
            return {}
        observations[serial] = None
        if (
            not isinstance(connected, bool)
            or not isinstance(flags, list)
            or not all(isinstance(flag, str) for flag in flags)
            or type(stamp) is not int
            or not 0 < stamp < 10**10
        ):
            continue
        # Match the strict online PCU evidence required by parse_reports.
        if group == "PCU" and connected and flags != ["envoy.global.ok"]:
            continue
        if (state := _device_status(connected, flags)) is not None:
            observations[serial] = state, stamp
    return observations if observations.keys() == roster else {}


class EquipmentHealth:
    """Keep bounded evidence by device, scoped to one verified gateway."""

    def __init__(self, publish: Callable[[], None]) -> None:
        self._publish = publish
        self.gateway: str | None = None
        self._groups: dict[str, _Group] = {}

    def clear(self) -> None:
        self.gateway = None
        if self._groups:
            self._groups.clear()
            self._publish()

    def next_expiry(self) -> datetime | None:
        now = dt_util.utcnow()
        deadlines = (
            row.expires
            for group in self._groups.values()
            for row in group.rows.values()
        )
        return min((until for until in deadlines if until > now), default=None)

    def _update(
        self,
        serial: str,
        kind: str,
        readings: Mapping[str, tuple[str, int] | None],
        received: datetime | None = None,
        *,
        batch: bool = False,
    ) -> bool:
        if self.gateway != serial:
            self.clear()
            self.gateway = serial
        now = dt_util.utcnow()
        previous = self._groups.get(kind)
        roster = frozenset(readings)
        current = dict(previous.rows) if previous and previous.roster == roster else {}
        policy = _FRESHNESS.get(kind)
        received = received or now
        for key, reading in readings.items():
            if reading is None:
                continue
            state, stamp = reading
            if policy and not policy.accepts(stamp, now):
                continue
            old = current.get(key)
            since, recovered = now, None
            # Expiry hides the observation, but cannot make an older report
            # or an uncorroborated recovery authoritative.
            if (
                old
                and policy is not None
                and (
                    stamp < old.reported
                    or (
                        stamp == old.reported
                        and state == "normal"
                        and old.status != state
                    )
                )
            ):
                continue
            # A repeated device report is still the same observation even
            # if a missed gateway poll temporarily hid it.
            if old and (_fresh(old, now) or (policy and stamp == old.reported)):
                if state == old.status:
                    since, recovered = old.since, old.recovered
                elif state == "normal":
                    recovered = now
            expires = received + timedelta(
                seconds=(
                    policy.receipt_seconds
                    if policy
                    else (330 if state == "normal" else 60)
                )
            )
            if policy is not None:
                expires = min(
                    expires, datetime.fromtimestamp(stamp, UTC) + policy.report_age
                )
            current[key] = _Observation(
                state, received, stamp, since, recovered, expires
            )
        group = _Group(roster, current)
        if group != previous:
            self._groups[kind] = group
            if not batch:
                self._publish()
            return True
        return False

    def inverters(
        self, serial: str, payload: object, roster: frozenset[str], *, daylight: bool
    ) -> None:
        """Sleeping panels commonly stop reporting overnight."""
        if not daylight:
            if self._groups.pop("inverter", None):
                self._publish()
        elif rows := _inventory(payload, "PCU", roster):
            self._update(serial, "inverter", rows)

    def batteries(self, serial: str, report: object, roster: frozenset[str]) -> None:
        if rows := _inventory(report, "ENCHARGE", roster):
            self._update(serial, "battery", rows)

    def retire_meters(self, serial: str, disabled: tuple[tuple[str, int], ...]) -> None:
        """Remove only explicit disablements for the same gateway and meter."""
        for kind, eid in disabled:
            key = f"{kind}_meter"
            if (
                self.gateway == serial
                and (group := self._groups.get(key))
                and str(eid) in group.roster
            ):
                del self._groups[key]
                self._publish()

    def meters(
        self,
        serial: str,
        meters: tuple[GatewayMeter, ...],
        *,
        visibility_changed: bool = False,
    ) -> None:
        """Use only the enabled channels already validated by discover_meters."""
        for meter in meters:
            status = _meter_status(meter)
            visibility_changed |= self._update(
                serial,
                f"{meter.kind}_meter",
                {str(meter.eid): (status, 0) if status else None},
                meter.status_received,
                batch=True,
            )
        if visibility_changed:
            self._publish()

    def controller(
        self, coord: EnphaseCoordinator, serial: str, reading: Controller
    ) -> None:
        if not _matched_controller(coord, reading.serial, reading.reported):
            return
        state = _device_status(reading.connected, reading.flags)
        self._update(
            serial,
            "controller",
            {reading.serial: (state, reading.reported) if state else None},
        )

    def attributes(self, coord: EnphaseCoordinator) -> dict[str, object]:
        now = dt_util.utcnow()
        result = {}
        for kind, group in self._groups.items():
            fresh = {key: row for key, row in group.rows.items() if _fresh(row, now)}
            if fresh and _matched(coord, kind, group):
                result[kind] = _summary(group.roster, fresh)
        return {"local_equipment": result} if result else {}


def _fresh(row: _Observation, now: datetime) -> bool:
    return row.received <= now < row.expires


def _matched_controller(coord: EnphaseCoordinator, serial: str, reported: int) -> bool:
    member, unique = controller_inventory(coord)
    return bool(
        unique and member and controller_report_matches(member, serial, reported)
    )


def _matched(coord: EnphaseCoordinator, kind: str, group: _Group) -> bool:
    """Drop evidence immediately when devices are replaced or removed."""
    rows = group.rows
    runtime = coord.live_status_runtime
    assert runtime is not None
    if kind == "inverter":
        return (
            bool(coord.include_inverters)
            and group.roster == coord.inventory_view.inverter_roster()
        )
    if kind == "battery":
        return group.roster == set(coord.iter_battery_serials())
    if kind == "controller":
        serial, row = next(iter(rows.items()))
        return _matched_controller(coord, serial, row.reported)
    # A partial poll can omit one meter while reporting the other.
    for meter in runtime.meter_observations:
        if kind != f"{meter.kind}_meter":
            continue
        if (observation := rows.get(str(meter.eid))) is None:
            return False
        status = _meter_status(meter)
        return status == observation.status or (
            status is None and observation.status != "normal"
        )
    return next(iter(rows.values())).status != "normal"


def _summary(
    roster: frozenset[str], rows: dict[str, _Observation]
) -> dict[str, object]:
    """Use stable roster positions and fixed labels without publishing serials."""
    warnings = []
    count = 0
    recoveries = []
    for index, key in enumerate(sorted(roster), start=1):
        if key not in rows:
            continue
        row = rows[key]
        if row.status != "normal":
            count += 1
            if count <= _MAX_DETAILS:
                warnings.append(
                    {
                        "device_index": index,
                        "status": row.status,
                        "first_observed_utc": row.since.isoformat(),
                    }
                )
        if row.recovered:
            recoveries.append((row.recovered, index))
    summary: dict[str, object] = {
        "observed": len(rows),
        "warning_count": count,
        "warnings": warnings,
    }
    if recoveries:
        recoveries.sort(key=lambda item: item[0], reverse=True)
        summary["last_recovered_utc"] = recoveries[0][0].isoformat()
        summary["recoveries"] = [
            {"device_index": index, "recovered_utc": when.isoformat()}
            for when, index in recoveries[:_MAX_DETAILS]
        ]
    return summary


def equipment_attributes(coord: EnphaseCoordinator | None) -> dict[str, object]:
    """Inventory and local access guard each observation independently of MQTT."""
    from .local_health import feed_for

    if (
        coord
        and (feed := feed_for(coord))
        and (serial := feed.equipment.gateway)
        and coord.inventory_view.matches_monitor(serial)
    ):
        return feed.equipment.attributes(coord)
    return {}
