"""Read a coherent, display-only IQ Gateway power sample."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
import hashlib
import math
import time
from typing import Any

from ..api_models import GatewayEnergy, LiveStatusFrame
from ..local_battery_telemetry import (
    BATTERY_CACHE_SECONDS,
    BatteryInventory,
    BatteryPower,
    available_kwh,
)
from ..power_validation import valid_meter_number

METERS = "/ivp/meters"
READINGS = "/ivp/meters/readings"
BATTERIES = "/ivp/ensemble/power"
AGGREGATE = "/ivp/ensemble/secctrl"


@contextmanager
def _gateway_payload() -> Iterator[None]:
    """Normalize malformed documents without catching transport or guard errors."""
    try:
        yield
    except (TypeError, KeyError, ArithmeticError) as err:
        raise ValueError("Invalid gateway power payload") from err


def _number(value: Any) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError
    return float(value)


def _counter(row: dict[str, Any], key: str) -> float | None:
    """An unsupported direction must not invalidate other readings."""
    value = row.get(key)
    return float(value) if valid_meter_number(value) else None


def _meter_ids(payload: Any, grid: bool) -> dict[str, int]:
    required = {"production"}
    if grid:
        required.add("net-consumption")
    ids: dict[str, int] = {}
    for row in payload:
        kind = row["measurementType"]
        if kind not in required or row["state"] != "enabled":
            continue
        eid = row["eid"]
        if (
            type(eid) is not int
            or kind in ids
            or eid in ids.values()
            or row["meteringStatus"] != "normal"
            or row["statusFlags"] != []
        ):
            raise ValueError
        ids[kind] = eid
    if ids.keys() != required:
        raise ValueError
    return ids


def _battery_power(payload: Any, expected: frozenset[str]) -> dict[str, BatteryPower]:
    devices = payload["devices:"]
    readings = {
        device["serial_num"]: BatteryPower(
            _number(device["real_power_mw"]), device.get("soc")
        )
        for device in devices
    }
    if not expected or len(devices) != len(expected) or readings.keys() != expected:
        raise ValueError
    return readings


@dataclass(frozen=True, slots=True, kw_only=True)
class PowerInventory:
    """Measurements and battery membership for one acquisition."""

    fields: frozenset[str]
    batteries: frozenset[str] = field(repr=False)


@dataclass(frozen=True, slots=True)
class _CachedCharge:
    percent: int
    energy_kwh: float | None
    received_at: datetime
    expires_at: float
    roster: frozenset[str] = field(repr=False)


@dataclass(slots=True)
class PowerReader:
    """One cache per authenticated gateway. Never combine different meter epochs."""

    meter_ids: dict[str, int] = field(default_factory=dict)
    rediscover_at: float = 0
    battery_inventory: BatteryInventory = field(default_factory=BatteryInventory)
    charge: _CachedCharge | None = None
    last_timestamp: float = 0
    # Shared by consecutive samples from the same meter and battery roster.
    epoch: object = field(default_factory=object)
    gateway: str = field(default="", repr=False)

    def invalidate(self) -> None:
        """Rediscover after errors without allowing a repeated meter timestamp."""
        self.rediscover_at = 0
        self.charge = None
        self.epoch = object()

    async def sample(
        self,
        read: Callable[[str], Awaitable[Any]],
        inventory: PowerInventory,
        *,
        started: float | None = None,
        refresh_inventory: Callable[[], Awaitable[None]] | None = None,
    ) -> LiveStatusFrame | None:
        fields, batteries = inventory.fields, inventory.batteries
        if batteries and "home_w" in fields and "battery_w" not in fields:
            raise ValueError
        now = time.monotonic() if started is None else started
        needs_grid = bool(fields & {"grid_w", "home_w"})
        if now >= self.rediscover_at or needs_grid != (
            "net-consumption" in self.meter_ids
        ):
            meters = await read(METERS)
            with _gateway_payload():
                ids = _meter_ids(meters, needs_grid)
                if ids != self.meter_ids:
                    self.epoch = object()
                self.meter_ids = ids
            self.rediscover_at = now + 300
        roster_changed = self.charge is not None and batteries != self.charge.roster
        if roster_changed:
            self.epoch = object()
        telemetry = None
        battery = charge = None
        if "battery_w" in fields:
            if self.charge is None or now >= self.charge.expires_at or roster_changed:
                aggregate = await read(AGGREGATE)
                with _gateway_payload():
                    soc = _number(aggregate["agg_soc"])
                if not 0 <= soc <= 100:
                    raise ValueError
                self.charge = _CachedCharge(
                    round(soc),
                    available_kwh(aggregate),
                    datetime.now(UTC),
                    now + BATTERY_CACHE_SECONDS,
                    batteries,
                )
            charge = self.charge.percent
            devices = await read(BATTERIES)
            with _gateway_payload():
                power_by_serial = _battery_power(devices, batteries)
                battery = (
                    math.fsum(row.milliwatts for row in power_by_serial.values()) / 1000
                )
        payload = await read(READINGS)
        with _gateway_payload():
            readings = [
                r
                for r in payload
                if type(r["eid"]) is int and r["eid"] in self.meter_ids.values()
            ]
            stamps = {_number(r["timestamp"]) for r in readings}
            rows = {r["eid"]: r for r in readings}
            if (
                len(stamps) != 1
                or len(readings) != len(self.meter_ids)
                or len(rows) != len(self.meter_ids)
            ):
                raise ValueError
            production = rows[self.meter_ids["production"]]
            net = rows[self.meter_ids["net-consumption"]] if needs_grid else {}
            solar = _number(production["activePower"])
            grid = _number(net["activePower"]) if needs_grid else None
            stamp = stamps.pop()
            # Gateway clocks may lag HA. Require recent AND advancing measurements.
            if stamp < self.last_timestamp or not -5 <= time.time() - stamp <= 60:
                raise ValueError
            if stamp == self.last_timestamp:
                if roster_changed:
                    raise ValueError
                return None
            home = None
            if "home_w" in fields:
                assert grid is not None
                home = math.fsum((solar, grid, battery or 0.0))
                if home < -50:
                    raise ValueError
                home = max(0.0, home)
            # Match a restored meter without storing the gateway serial or EIDs.
            identity = (self.gateway, production["eid"], net.get("eid"))
        received_at = datetime.now(UTC)
        if battery is not None:
            assert self.charge is not None
            if refresh_inventory is not None and self.battery_inventory.begin_refresh(
                batteries, now
            ):
                await refresh_inventory()
            telemetry = self.battery_inventory.sample(
                power_by_serial, self.charge.energy_kwh, self.charge.received_at
            )
        self.last_timestamp = stamp
        return LiveStatusFrame(
            solar,
            home,
            grid,
            battery,
            charge,
            received_at,
            gateway_batteries=telemetry,
            gateway_energy=GatewayEnergy(
                stamp,
                self.epoch,
                _counter(production, "actEnergyDlvd"),
                _counter(net, "actEnergyDlvd"),
                _counter(net, "actEnergyRcvd"),
                hashlib.sha256(repr(identity).encode()).hexdigest(),
            ),
        )
