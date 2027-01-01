"""Read-only IQ Battery measurements, isolated from battery controls."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
import time
from typing import Any

from .power_validation import valid_meter_number

INVENTORY = "/ivp/ensemble/inventory"
BATTERY_CACHE_SECONDS = 30
STATUS = "/ivp/ensemble/status"
SCHEDULER = "/ivp/sc/sched"


def _temperature(value: Any) -> float | None:
    if type(value) in (float, int) and -50 <= value <= 100:
        return float(value)
    return None


def _flag(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _recognized(value: object, *allowed: str) -> str | None:
    return value if isinstance(value, str) and value in allowed else None


@dataclass(frozen=True, slots=True)
class BatteryDiagnostics:
    temperature_c: float | None = None
    max_cell_temperature_c: float | None = None
    dc_switch_off: bool | None = None
    grid_state: str | None = None
    admin_state: str | None = None
    rated_power_w: int | None = None
    operating_mode: str | None = None

    def attributes(self) -> dict[str, object]:
        return {k: v for k, v in asdict(self).items() if v is not None}


@dataclass(frozen=True, slots=True)
class SchedulerFlags:
    charge_from_grid_allowed: bool | None = None
    force_discharge: bool | None = None
    acb_current_mode: int | None = None
    acb_debug_mode: int | None = None


@dataclass(frozen=True, slots=True)
class BatteryPower:
    milliwatts: float
    soc: object


@dataclass(frozen=True, slots=True)
class BatteryReading:
    reported_at: datetime
    charge_pct: float | None
    led: int | None
    watts: float
    diagnostics: BatteryDiagnostics = BatteryDiagnostics()


@dataclass(frozen=True, slots=True)
class StoredEnergy:
    available_kwh: float | None
    reserved_kwh: float | None
    received_at: datetime
    health_pct: float | None = None


@dataclass(frozen=True, slots=True)
class GatewayBatteries:
    members: dict[str, BatteryReading] = field(repr=False)
    energy: StoredEnergy
    scheduler: SchedulerFlags = SchedulerFlags()

    def diagnostics(self) -> dict[str, object]:
        attrs: dict[str, object] = {}
        ratings = [m.diagnostics.rated_power_w for m in self.members.values()]
        if ratings and None not in ratings:
            attrs["rated_power_w"] = sum(w for w in ratings if w is not None)
        if self.energy.health_pct is not None:
            attrs["state_of_health_pct"] = self.energy.health_pct
        attrs.update({k: v for k, v in asdict(self.scheduler).items() if v is not None})
        return attrs

    @property
    def latest_serial(self) -> str:
        return max(self.members, key=lambda serial: self.members[serial].reported_at)


def stored_energy_kwh(
    aggregate: dict[str, Any], key: str = "ENC_agg_avail_energy"
) -> float | None:
    """Only accept stored energy within the reported site capacity."""
    wh = aggregate.get(key)
    capacity = aggregate.get("Max_energy")
    if (
        valid_meter_number(wh)
        and valid_meter_number(capacity)
        and capacity > 0
        and wh <= capacity
    ):
        return round(wh / 1000, 2)
    return None


@dataclass(frozen=True, slots=True)
class BatteryReport:
    reported_at: datetime
    led: int | None
    diagnostics: BatteryDiagnostics


@dataclass(slots=True)
class BatteryInventory:
    """Cache only report metadata, never reuse power across samples."""

    _roster: frozenset[str] = field(default_factory=frozenset, repr=False)
    _reports: dict[str, BatteryReport] = field(default_factory=dict, repr=False)
    _next: float = 0
    _scheduler: SchedulerFlags = SchedulerFlags()

    def begin_refresh(self, roster: frozenset[str], now: float) -> bool:
        if self._roster == roster and now < self._next:
            return False
        self._reports.clear()
        self._scheduler = SchedulerFlags()
        self._roster = roster
        self._next = now + BATTERY_CACHE_SECONDS
        return bool(roster)

    def accept(self, payload: Any) -> None:
        """Require one communicating report per known IQ Battery."""
        reports: dict[str, BatteryReport] = {}
        try:
            (devices,) = (
                group["devices"] for group in payload if group["type"] == "ENCHARGE"
            )
            for device in devices:
                serial = device["serial_num"]
                stamp = device["last_rpt_date"]
                if (
                    serial in reports
                    or device["communicating"] is not True
                    or not valid_meter_number(stamp)
                    or not 0 < stamp <= time.time() + 5
                ):
                    raise ValueError
                led = device.get("led_status")
                reports[serial] = BatteryReport(
                    datetime.fromtimestamp(stamp, UTC),
                    led if type(led) is int else None,
                    BatteryDiagnostics(
                        _temperature(device.get("temperature")),
                        _temperature(device.get("maxCellTemp")),
                        _flag(device.get("dc_switch_off")),
                        _recognized(
                            device.get("reported_enc_grid_state"),
                            "grid-tied",
                            "off-grid",
                        ),
                        _recognized(device.get("admin_state_str"), "ENCHG_STATE_READY"),
                    ),
                )
        except (TypeError, KeyError) as err:
            raise ValueError("Invalid IQ Battery inventory") from err
        if reports.keys() != self._roster:
            raise ValueError
        self._reports = reports

    def accept_status(self, payload: Any) -> None:
        """Join the optional Ensemble ratings only for the same battery set."""
        try:
            rows = payload["inventory"]["serial_nums"]
        except (TypeError, KeyError):
            return
        if not isinstance(rows, dict) or any(
            not isinstance(r, dict) for r in rows.values()
        ):
            return
        batteries = {k: r for k, r in rows.items() if r.get("device_type") == 13}
        if batteries.keys() != self._reports.keys():
            return
        for serial, row in batteries.items():
            report = self._reports[serial]
            watts = row.get("encharge_rated_power")
            self._reports[serial] = replace(
                report,
                diagnostics=replace(
                    report.diagnostics,
                    rated_power_w=(
                        watts if type(watts) is int and 0 < watts < 100000 else None
                    ),
                    operating_mode=_recognized(
                        row.get("reported_grid_mode"),
                        "multimode-ongrid",
                        "multimode-offgrid",
                    ),
                ),
            )

    def accept_scheduler(self, payload: Any) -> None:
        """Report flags only, never use them to authorize a command."""
        if (
            isinstance(payload, dict)
            and type(payload.get("Num_of_enc")) is int
            and payload["Num_of_enc"] == len(self._reports)
        ):
            current = payload.get("acb_current_mode")
            override = payload.get("acb_debug_mode")
            self._scheduler = SchedulerFlags(
                _flag(payload.get("Charge From Grid Allowed")),
                _flag(payload.get("Force Discharge")),
                current if type(current) is int and 0 <= current <= 255 else None,
                override if type(override) is int and -1 <= override <= 255 else None,
            )

    def sample(
        self,
        devices: dict[str, BatteryPower],
        energy: StoredEnergy,
    ) -> GatewayBatteries | None:
        """Join a validated power roster to reports by serial, never position."""
        if not self._reports or devices.keys() != self._roster:
            return None
        members = {}
        for serial, device in devices.items():
            report = self._reports[serial]
            soc = device.soc
            members[serial] = BatteryReading(
                report.reported_at,
                float(soc) if valid_meter_number(soc) and soc <= 100 else None,
                report.led,
                device.milliwatts / 1000,
                report.diagnostics,
            )
        return GatewayBatteries(members, energy, self._scheduler)
