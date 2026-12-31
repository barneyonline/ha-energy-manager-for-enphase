"""Read-only, serial-matched IQ Gateway microinverter samples."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from dataclasses import InitVar, dataclass, field
from datetime import UTC, datetime, timedelta
import math
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from .availability import deadline, expired, inverter_connectivity
from .system_dashboard_helpers import format_inverter_status_summary
from .inverter_power import InverterPower, cloud_power_timestamp
from .power_validation import valid_meter_number
from .sensor_snapshot_helpers import parse_gateway_timestamp

if TYPE_CHECKING:
    from .coordinator import EnphaseCoordinator

POWER_PATH = "/api/v1/production/inverters"
INVENTORY_PATH = "/inventory.json?deleted=1"
POLL_SECONDS = 60


@dataclass(frozen=True, slots=True)
class PanelPower:
    watts: float
    sampled: datetime


@dataclass(frozen=True, slots=True)
class PanelReport:
    communicating: bool
    reported: datetime

    @property
    def status(self) -> str:
        return "normal" if self.communicating else "not_reporting"

    @property
    def label(self) -> str:
        return self.status.replace("_", " ").title()

    def attributes(self, cloud_report: object, latest: datetime) -> dict[str, str]:
        """Keep newer cloud evidence without renewing the local status clock."""
        previous = parse_gateway_timestamp(cloud_report)
        return dict(
            last_report=max(previous or latest, latest).isoformat(),
            status=self.status,
            reporting_status=self.status,
            statusText=self.label,
        )


def _stamp(value: Any) -> datetime:
    if isinstance(value, str) and value.isdecimal():
        value = int(value)
    if type(value) is not int or not 0 < value <= dt_util.utcnow().timestamp():
        raise ValueError
    return datetime.fromtimestamp(value, UTC)


def parse_power(payload: Any, roster: frozenset[str]) -> dict[str, PanelPower]:
    """Reject ambiguous rosters and invalid measurements, including booleans."""
    rows = {}
    try:
        for row in payload:
            serial = row["serialNumber"]
            watts = row["lastReportWatts"]
            if serial in rows or not valid_meter_number(watts):
                raise ValueError
            rows[serial] = PanelPower(float(watts), _stamp(row["lastReportDate"]))
    except (KeyError, TypeError) as err:
        raise ValueError("Invalid inverter power response") from err
    if rows.keys() != roster:
        raise ValueError
    return rows


def parse_reports(payload: Any, roster: frozenset[str]) -> dict[str, PanelReport]:
    """Use explicit provisioned PCU communication, never infer it from power."""
    rows = {}
    try:
        (devices,) = (group["devices"] for group in payload if group["type"] == "PCU")
        for row in devices:
            if row["provisioned"] is False:
                continue
            serial = row["serial_num"]
            online = row["communicating"]
            if (
                row["provisioned"] is not True
                or serial in rows
                or type(online) is not bool
                or (online and row["device_status"] != ["envoy.global.ok"])
            ):
                raise ValueError
            stamp = _stamp(row["last_rpt_date"])
            rows[serial] = PanelReport(online, stamp)
    except (KeyError, TypeError) as err:
        raise ValueError("Invalid inverter inventory") from err
    if rows.keys() != roster:
        raise ValueError
    return rows


@dataclass(frozen=True, slots=True)
class LocalInverters:
    power: Mapping[str, PanelPower] = field(repr=False)
    reports: Mapping[str, PanelReport] = field(repr=False)
    received: datetime
    gateway: str = field(repr=False)
    roster: frozenset[str] = field(repr=False)
    previous: InitVar[LocalInverters | None] = None
    latest_by_serial: Mapping[str, datetime] = field(init=False, repr=False)

    def __post_init__(self, previous: LocalInverters | None) -> None:
        object.__setattr__(self, "power", MappingProxyType(dict(self.power)))
        object.__setattr__(self, "reports", MappingProxyType(dict(self.reports)))

        # Carry only diagnostic timestamps between reads of the same equipment.
        latest: dict[str, datetime] = {}
        if (
            previous
            and previous.gateway == self.gateway
            and previous.roster == self.roster
        ):
            latest.update(previous.latest_by_serial)
        for serial, power in self.power.items():
            latest[serial] = max(latest.get(serial, power.sampled), power.sampled)
        for serial, report in self.reports.items():
            latest[serial] = max(latest.get(serial, report.reported), report.reported)
        object.__setattr__(self, "latest_by_serial", MappingProxyType(latest))

    def reading(
        self, coord: EnphaseCoordinator, members: tuple[str, ...]
    ) -> InverterPower | None:
        """Never mix gateway and cloud members within an array."""
        if not members:
            return None
        panels = []
        for serial in members:
            panel = self.power.get(serial)
            if panel is None or (
                self.reports and not self.reports[serial].communicating
            ):
                return None
            telemetry = (coord.inverter_data(serial) or {}).get("telemetry")
            _, cloud = cloud_power_timestamp(telemetry)
            if cloud and panel.sampled < cloud <= dt_util.utcnow():
                return None
            panels.append(panel)
        oldest = min(p.sampled for p in panels)
        until = oldest + timedelta(seconds=coord.inverter_power_expiry_seconds)
        if expired(until):
            return None
        return InverterPower(
            math.fsum(p.watts for p in panels), until, (None, until), oldest
        )

    def member_attributes(self, member: dict[str, Any]) -> dict[str, str]:
        """Project the matching communication flag onto a copy of a cloud member."""
        serial = str(member.get("serial_number"))
        report = self.reports.get(serial)
        return (
            report.attributes(member.get("last_report"), self.latest_by_serial[serial])
            if report
            else {}
        )

    def _diagnostic(
        self,
        coord: EnphaseCoordinator,
        cloud: dict[str, object],
        oldest: datetime | None,
        fault: bool,
    ) -> dict[str, object]:
        """Keep observations separate from the authority to infer connectivity."""
        if not self.latest_by_serial:
            return cloud
        # Power can advance the timestamp, but only status identifies which
        # members must contribute to the reporting freshness deadline.
        local_status = bool(self.reports) and not fault
        cloud_oldest = cloud.get("oldest_reporting")
        latest_serial = max(
            self.latest_by_serial, key=self.latest_by_serial.__getitem__
        )
        stamp = self.latest_by_serial[latest_serial]
        cloud_stamp = cloud.get("latest_reported")
        if isinstance(cloud_stamp, datetime) and cloud_stamp > stamp:
            if not local_status:
                return cloud
            return dict(
                cloud,
                oldest_reporting=min(
                    x
                    for x in (cloud_stamp, cloud_oldest, oldest)
                    if isinstance(x, datetime)
                ),
            )
        report = self.reports.get(latest_serial)
        device = coord.inverter_data(latest_serial) or {}
        status = report.label if report else None
        if fault:
            raw = device.get("status_text") or device.get("status")
            status = raw if isinstance(raw, str) else None
        return dict(
            cloud,
            local_sample=self,
            local_status_at=self.received if local_status else None,
            oldest_reporting=oldest if local_status else cloud_oldest,
            latest_reported=stamp,
            latest_reported_utc=stamp.isoformat(),
            latest_reported_device=dict(
                serial_number=latest_serial, name=device.get("name"), status=status
            ),
        )

    def summary(
        self,
        coord: EnphaseCoordinator,
        cloud: dict[str, object],
        *,
        diagnostic: bool = False,
    ) -> dict[str, object]:
        """Overlay communication evidence without modifying cloud fault records."""
        counts = cloud.get("status_counts")
        fault = (
            bool(cloud.get("has_device_fault"))
            or isinstance(counts, dict)
            and bool(counts.get("warning") or counts.get("error"))
        )
        online = [row.reported for row in self.reports.values() if row.communicating]
        oldest = min(online, default=None)
        if diagnostic:
            return self._diagnostic(coord, cloud, oldest, fault)
        # Last Reported includes power samples, which cannot contest PCU status.
        if fault or not self.reports or expired(deadline(oldest)):
            return cloud
        total = len(self.reports)
        reporting = len(online)
        offline = total - reporting
        sun = coord.hass.states.get("sun.sun")
        if (
            offline
            and sun
            and sun.state == "above_horizon"
            and not expired(deadline(sun.last_changed))
        ):
            return cloud
        counts = dict(
            total=total,
            normal=reporting,
            not_reporting=offline,
            warning=0,
            error=0,
            unknown=0,
        )
        return dict(
            cloud,
            local_sample=self,
            local_status_at=self.received,
            total_inverters=total,
            reporting_inverters=reporting,
            not_reporting_inverters=offline,
            unknown_inverters=0,
            all_offline_confirmed=not reporting,
            connectivity_state=inverter_connectivity(total, reporting, offline, 0),
            status_counts=counts,
            status_summary=format_inverter_status_summary(counts),
            oldest_reporting=oldest,
        )


def display_sample(coord: EnphaseCoordinator) -> LocalInverters | None:
    """Accept only current equipment and defer overnight behaviour to the cloud."""
    runtime = getattr(coord, "live_status_runtime", None)
    sample = getattr(runtime, "local_inverters", None)
    if (
        not isinstance(sample, LocalInverters)
        or sample.roster != coord.inventory_view.inverter_roster()
    ):
        return None
    # Leave overnight silence and confirmed overnight zeroes to the existing policy.
    sun = coord.hass.states.get("sun.sun")
    if sun and sun.state == "below_horizon":
        return None
    return sample
