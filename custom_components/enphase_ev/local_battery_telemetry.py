"""Read-only IQ Battery measurements, isolated from battery controls."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
import time
from typing import Any

from .power_validation import valid_meter_number

INVENTORY = "/ivp/ensemble/inventory"
BATTERY_CACHE_SECONDS = 30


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


@dataclass(frozen=True, slots=True)
class StoredEnergy:
    available_kwh: float | None
    reserved_kwh: float | None
    received_at: datetime


@dataclass(frozen=True, slots=True)
class GatewayBatteries:
    members: dict[str, BatteryReading] = field(repr=False)
    energy_kwh: float | None
    energy_received_at: datetime
    reserved_kwh: float | None = None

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


@dataclass(slots=True)
class BatteryInventory:
    """Cache only report metadata, never reuse power across samples."""

    _roster: frozenset[str] = field(default_factory=frozenset, repr=False)
    _reports: dict[str, tuple[datetime, int | None]] = field(
        default_factory=dict, repr=False
    )
    _next: float = 0

    def begin_refresh(self, roster: frozenset[str], now: float) -> bool:
        if self._roster == roster and now < self._next:
            return False
        self._reports.clear()
        self._roster = roster
        self._next = now + BATTERY_CACHE_SECONDS
        return bool(roster)

    def accept(self, payload: Any) -> None:
        """Require one communicating report per known IQ Battery."""
        reports: dict[str, tuple[datetime, int | None]] = {}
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
                reports[serial] = (
                    datetime.fromtimestamp(stamp, UTC),
                    led if type(led) is int else None,
                )
        except (TypeError, KeyError) as err:
            raise ValueError("Invalid IQ Battery inventory") from err
        if reports.keys() != self._roster:
            raise ValueError
        self._reports = reports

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
            reported_at, led = self._reports[serial]
            soc = device.soc
            members[serial] = BatteryReading(
                reported_at,
                float(soc) if valid_meter_number(soc) and soc <= 100 else None,
                led,
                device.milliwatts / 1000,
            )
        return GatewayBatteries(
            members, energy.available_kwh, energy.received_at, energy.reserved_kwh
        )
