"""Read-only IQ Gateway panel counters and same-array yield comparisons."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta, tzinfo
from math import isclose
from statistics import median
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from .power_validation import valid_meter_number

if TYPE_CHECKING:
    from .local_inverters import PanelReport

PATH = "/ivp/pdm/device_data"
# A panel normally reports every five minutes. Allow two missed reports.
MAX_AGE = timedelta(minutes=16)
LOW_YIELD_RATIO = 0.9


@dataclass(frozen=True, slots=True)
class ElectricalField:
    """PDM scaling and sanity bounds for one panel measurement."""

    raw_name: str
    attribute: str
    deviation: str
    divisor: int
    minimum: int
    maximum: int


ELECTRICAL_FIELDS = {
    "ac_voltage": ElectricalField(
        "acVoltageINmV", "ac_voltage_v", "ac_voltage_deviation_v", 1000, 80000, 400000
    ),
    "dc_voltage": ElectricalField(
        "dcVoltageINmV", "dc_voltage_v", "dc_voltage_deviation_v", 1000, 0, 150000
    ),
    "dc_current": ElectricalField(
        "dcCurrentINmA", "dc_current_a", "dc_current_deviation_pct", 1000, 0, 50000
    ),
    "ac_frequency": ElectricalField(
        "acFrequencyINmHz",
        "ac_frequency_hz",
        "ac_frequency_deviation_hz",
        1000,
        40000,
        70000,
    ),
    "temperature": ElectricalField(
        "channelTemp", "temperature_c", "temperature_deviation_c", 1, -60, 150
    ),
}


def _electrical(reading: dict[str, Any]) -> Mapping[str, float]:
    values = {}
    for field in ELECTRICAL_FIELDS.values():
        value = reading.get(field.raw_name)
        if (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and field.minimum <= value <= field.maximum
        ):
            values[field.attribute] = value / field.divisor
    return MappingProxyType(values)


def _current(stamp: datetime, now: datetime, zone: tzinfo) -> bool:
    return (
        stamp.astimezone(zone).date() == now.astimezone(zone).date()
        and now - stamp <= MAX_AGE
    )


@dataclass(frozen=True, slots=True)
class PanelEnergy:
    """The gateway maximum has no time or documented reset period."""

    today: float
    yesterday: float
    week: float
    maximum: float
    sampled: datetime
    watts: float
    peak: float
    peak_at: datetime
    electrical: Mapping[str, float]

    def current(self, now: datetime, zone: tzinfo) -> bool:
        """Check the panel counter independently of PCU communication."""
        return _current(self.sampled, now, zone)

    def verified_at(
        self, report: PanelReport, now: datetime, zone: tzinfo
    ) -> datetime | None:
        """Require communication and energy evidence to be fresh together."""
        if (
            not report.communicating
            or not self.current(now, zone)
            or not _current(report.reported, now, zone)
        ):
            return None
        return min(self.sampled, report.reported)

    def attributes(self) -> dict[str, Any]:
        return {
            **self.electrical,
            "today_wh": self.today,
            "yesterday_wh": self.yesterday,
            "previous_7_days_wh": self.week,
            "gateway_max_w": self.maximum,
            "observed_peak_w": self.peak,
            "observed_peak_at_utc": self.peak_at.isoformat(),
            "sampled_at_utc": self.sampled.isoformat(),
        }


def report_time(value: object) -> datetime:
    """Only permit positive integral Unix seconds through the current time."""
    if type(value) is not int or not 0 < value <= dt_util.utcnow().timestamp():
        raise ValueError
    return datetime.fromtimestamp(value, UTC)


def _parse_panel(device: dict[str, Any]) -> PanelEnergy:
    try:
        active = (
            device["devName"] == "pcu"
            and device["active"] is True
            and device["modGone"] is False
        )
        (channel,) = device["channels"]
        hours = channel["wattHours"]
        watts = channel["watts"]
        today, yesterday, week = hours["today"], hours["yesterday"], hours["week"]
        current, maximum = watts["now"], watts["max"]
        stamp = channel["lastReading"]["endDate"]
    except (KeyError, TypeError) as err:
        raise ValueError("Invalid panel energy response") from err
    if (
        not active
        or not all(
            valid_meter_number(v) for v in (today, yesterday, week, current, maximum)
        )
        or week < yesterday
        or maximum < current
    ):
        raise ValueError
    sampled = report_time(stamp)
    return PanelEnergy(
        today,
        yesterday,
        week,
        maximum,
        sampled,
        watts=current,
        peak=current,
        peak_at=sampled,
        electrical=_electrical(channel["lastReading"]),
    )


def parse_energy(payload: Any, roster: frozenset[str]) -> dict[str, PanelEnergy]:
    """Ignore unrelated device types. Never interpret lifetime joules as energy."""
    if not isinstance(payload, dict):
        raise ValueError
    result = {}
    seen: set[str] = set()
    for device in payload.values():
        # Some gateways interleave integer metadata with device records.
        if type(device) is int:
            continue
        if not isinstance(device, dict):
            raise ValueError
        serial = device.get("sn")
        if not isinstance(serial, str) or serial not in roster:
            continue
        if serial in seen:
            raise ValueError
        seen.add(serial)
        try:
            result[serial] = _parse_panel(device)
        except ValueError:
            # One invalid PCU cannot invalidate unrelated arrays.
            continue
    return result


@dataclass(frozen=True, slots=True)
class PanelObservation:
    rows: Mapping[str, PanelEnergy]
    weekly_peaks: Mapping[str, float]

    def __post_init__(self) -> None:
        object.__setattr__(self, "rows", MappingProxyType(dict(self.rows)))
        object.__setattr__(
            self, "weekly_peaks", MappingProxyType(dict(self.weekly_peaks))
        )


class PanelHistory:
    """Keep today's observed peak and evidence for the seven completed days."""

    def __init__(self) -> None:
        self._last: dict[str, PanelEnergy] = {}
        self._scope: tuple[frozenset[str], tzinfo] | None = None
        self._daily_wh: dict[date, dict[str, float]] = {}
        self._daily_peak_w: dict[date, dict[str, float]] = {}
        self._verified: dict[str, datetime] = {}
        self._excluded_day: dict[str, date] = {}

    def update(
        self,
        roster: frozenset[str],
        zone: tzinfo | None,
        readings: Mapping[str, PanelEnergy],
        *,
        now: datetime,
        reports: Mapping[str, PanelReport],
        export_confirmed_off: bool,
        daylight: bool,
    ) -> PanelObservation:
        if zone is None or self._scope != (roster, zone):
            self._last.clear()
            self._daily_wh.clear()
            self._daily_peak_w.clear()
            self._verified.clear()
            self._excluded_day.clear()
            self._scope = None
        if zone is None:
            return PanelObservation({}, {})
        self._scope = (roster, zone)
        today = now.astimezone(zone).date()
        for day in self._daily_peak_w.keys() | self._daily_wh.keys():
            if day < today - timedelta(days=7):
                self._daily_peak_w.pop(day, None)
                self._daily_wh.pop(day, None)
        display_rows = {}
        for serial in roster:
            row = readings.get(serial)
            report = reports.get(serial)
            verified_at = None
            if row is not None:
                if not row.current(now, zone):
                    # Keep stale evidence for display without seeding a new peak.
                    display_rows[serial] = row
                elif updated := self._track_counters(serial, row, today, zone):
                    display_rows[serial] = updated
                    if report:
                        verified_at = row.verified_at(report, now, zone)
            self._observe_coverage(
                serial,
                now,
                today,
                verified_at if daylight else now,
                export_confirmed_off,
            )
            if (
                verified_at is not None
                and self._excluded_day.get(serial) != today
                and row is not None
                and row.watts > 0
            ):
                peaks = self._daily_peak_w.setdefault(today, {})
                peaks[serial] = max(peaks.get(serial, 0), row.watts)
        return PanelObservation(display_rows, self.weekly_peaks(today))

    def _track_counters(
        self, serial: str, row: PanelEnergy, today: date, zone: tzinfo
    ) -> PanelEnergy | None:
        previous = self._last.get(serial)
        if previous and previous.sampled.astimezone(zone).date() == today:
            if (
                row.sampled < previous.sampled
                or row.today < previous.today
                or row.yesterday < previous.yesterday
                or row.week < previous.week
            ):
                return None
            if previous.peak >= row.peak:
                row = replace(row, peak=previous.peak, peak_at=previous.peak_at)
        elif (
            previous
            and previous.sampled.astimezone(zone).date() == today - timedelta(days=1)
            and previous.today > 0
            and row.today == previous.today
            and row.yesterday == previous.yesterday
            and row.week == previous.week
        ):
            # A new timestamp alone does not prove that the counters rolled over.
            return None
        yesterday = today - timedelta(days=1)
        # Completed counters sometimes roll over after the report timestamp.
        # Never accept less than we already saw produced on the previous day.
        if row.yesterday < self._daily_wh.get(yesterday, {}).get(serial, 0):
            return None
        earlier = [
            values[serial]
            for day, values in self._daily_wh.items()
            if day < yesterday and serial in values
        ]
        # Each daily Wh value and the weekly total can round independently.
        if row.week + len(earlier) + 1 < row.yesterday + sum(earlier):
            return None
        self._daily_wh.setdefault(yesterday, {})[serial] = row.yesterday
        self._daily_wh.setdefault(today, {})[serial] = row.today
        self._last[serial] = row
        return row

    def _observe_coverage(
        self,
        serial: str,
        now: datetime,
        today: date,
        verified_at: datetime | None,
        export_confirmed_off: bool,
    ) -> None:
        """An incomplete day cannot qualify even if a panel recovers later."""
        last = self._verified.get(serial)
        if not export_confirmed_off or last is None or now - last > MAX_AGE:
            self._excluded_day[serial] = today
            for day in self._daily_peak_w.values():
                day.pop(serial, None)
        if verified_at is not None:
            self._verified[serial] = verified_at

    def weekly_peaks(self, today: date) -> dict[str, float]:
        """Only compare panels seen producing on each uncurtailed day."""
        days = [
            self._daily_peak_w.get(today - timedelta(days=n), {}) for n in range(1, 8)
        ]
        return {
            sn: max(day[sn] for day in days)
            for sn in set.intersection(*(set(day) for day in days))
        }


def add_yield_comparisons(
    rows: Mapping[str, PanelEnergy],
    panels: dict[str, Any],
    weekly_peaks: Mapping[str, float],
) -> None:
    """Describe sustained differences across two disjoint completed periods."""
    if len(rows) < 3:
        return
    week = median(row.week for row in rows.values())
    yesterday = median(row.yesterday for row in rows.values())
    earlier = median(row.week - row.yesterday for row in rows.values())
    if not week:
        return
    peak = (
        median(weekly_peaks[sn] for sn in rows)
        if rows.keys() <= weekly_peaks.keys()
        else None
    )
    for serial, row in rows.items():
        panel = panels[serial]
        panel["previous_7_days_deviation_pct"] = round(100 * (row.week / week - 1), 2)
        # A repeated gap can indicate shade. Never classify it as a device fault.
        if peak is not None and yesterday >= 100 and earlier >= 600:
            panel["persistent_low_yield"] = (
                weekly_peaks[serial] <= LOW_YIELD_RATIO * peak
                and row.yesterday <= LOW_YIELD_RATIO * yesterday
                and row.week - row.yesterday <= LOW_YIELD_RATIO * earlier
            )


def add_electrical_comparisons(
    rows: Mapping[str, PanelEnergy], panels: dict[str, Any]
) -> None:
    """Describe coherent daylight readings without inferring equipment faults."""
    stamps = [row.sampled for row in rows.values()]
    watts = [row.watts for row in rows.values()]
    if (
        len(rows) < 3
        or max(stamps) - min(stamps) > timedelta(minutes=6)
        or min(watts) < 10
        or median(watts) < 50
    ):
        return
    for key, field in ELECTRICAL_FIELDS.items():
        name = field.attribute
        if any(name not in row.electrical for row in rows.values()):
            continue
        reference = median(row.electrical[name] for row in rows.values())
        if key == "dc_current" and reference < 0.5:
            continue
        for serial, row in rows.items():
            value = row.electrical[name]
            panel = panels[serial]
            if key == "dc_current":
                panel[field.deviation] = round(100 * (value / reference - 1), 2)
                if panel.get("persistent_low_yield"):
                    threshold = 0.8 * reference
                    panel["low_dc_current"] = value < threshold or isclose(
                        value, threshold
                    )
            else:
                panel[field.deviation] = round(value - reference, 3)
