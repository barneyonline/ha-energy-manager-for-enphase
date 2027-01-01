"""Read a coherent, display-only IQ Gateway power sample."""

from __future__ import annotations

from collections import deque
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
import hashlib
import math
import time
from typing import Any

from ..api_models import GatewayEnergy, LiveStatusFrame, LiveStatusPowerMatch
from ..local_battery_telemetry import (
    BATTERY_CACHE_SECONDS,
    SCHEDULER,
    BatteryInventory,
    BatteryPower,
    StoredEnergy,
    stored_energy_kwh,
)
from ..local_meters import GatewayMeter, discover_meters
from ..power_validation import valid_meter_number
from .local_gateway_surface import GatewayResourceMissing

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


def local_power_match(payload: Any, interval: int) -> LiveStatusPowerMatch | None:
    """Use only a current supported PowerMatch report, including a real zero."""
    try:
        meters = payload["meters"]
        stamp = meters["last_update"]
        match = meters["IQPM status"]
        enabled = match["status"]
        running = match["running_PCU_count"]
        total = match["total_PCU_count"]
        supported = match["issupported"]
    except (KeyError, TypeError):
        return None
    now = time.time()
    if (
        supported is True
        and isinstance(enabled, bool)
        and type(running) is int
        and type(total) is int
        and 0 <= running <= total
        and 0 < total < 2**32
        and valid_meter_number(stamp)
        and stamp - 5 <= now < LiveStatusPowerMatch.gateway_deadline(stamp, interval)
    ):
        return LiveStatusPowerMatch(enabled, running, total, gateway_timestamp=stamp)
    return None


def _counter(row: dict[str, Any], key: str) -> float | None:
    """An unsupported direction must not invalidate other readings."""
    value = row.get(key)
    return float(value) if valid_meter_number(value) else None


def _meter_ids(meters: dict[str, GatewayMeter]) -> dict[str, int]:
    """Compare meter identities without resetting energy for metadata changes."""
    return {kind: meter.eid for kind, meter in meters.items()}


def _validate_battery_report(payload: Any, expected_count: int) -> None:
    """Never combine a reported error or another battery count with this sample."""
    if not isinstance(payload, dict) or payload.get("err") or payload.get("error"):
        raise ValueError
    count = payload.get("Num_of_enc", expected_count)
    if type(count) is not int or count != expected_count:
        raise ValueError


def _battery_power(payload: Any, expected: frozenset[str]) -> dict[str, BatteryPower]:
    _validate_battery_report(payload, len(expected))
    if "devices:" in payload and "devices" in payload:
        raise ValueError
    devices = payload["devices:"] if "devices:" in payload else payload["devices"]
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
    energy: StoredEnergy
    expires_at: float
    roster: frozenset[str] = field(repr=False)


@dataclass(frozen=True, slots=True)
class _LeadingSample:
    epoch: object
    timestamp: float
    poll_started: float


@dataclass(slots=True)
class MeterClock:
    """Remember frozen readings across reader restarts on one gateway."""

    last_timestamp: float = 0
    _leading: _LeadingSample | None = None
    # Keep several minutes of distinct outliers even at the 5s live cadence.
    _rejected_future: deque[float] = field(default_factory=lambda: deque(maxlen=64))

    def observe_timestamp(
        self, stamp: float, poll_started: float, epoch: object, *, roster_changed: bool
    ) -> bool:
        """Require corroboration when the gateway clock leads by more than 5s."""
        age = time.time() - stamp
        if age < -30:
            # Remember the exact outlier without advancing the accepted timestamp.
            if stamp not in self._rejected_future:
                self._rejected_future.append(stamp)
            raise ValueError
        if stamp < self.last_timestamp or age > 60:
            raise ValueError
        if stamp == self.last_timestamp:
            if roster_changed:
                raise ValueError
            return False
        previous = self._leading
        if stamp in self._rejected_future or (
            previous is not None and stamp <= previous.timestamp
        ):
            # A frozen candidate must not become fresh as the host catches up.
            return False
        if age >= -5:
            self._leading = None
            return True
        self._leading = _LeadingSample(epoch, stamp, poll_started)
        if previous is None:
            return False
        elapsed = poll_started - previous.poll_started
        advance = stamp - previous.timestamp
        return (
            previous.epoch is epoch
            and 0 < elapsed <= 60
            and abs(advance - elapsed) <= 5
        )


@dataclass(slots=True)
class PowerReader:
    """One cache per authenticated gateway. Never combine different meter epochs."""

    meters: dict[str, GatewayMeter] = field(default_factory=dict)
    meter_samples: tuple[GatewayMeter, ...] = ()
    rediscover_at: float = 0
    battery_inventory: BatteryInventory = field(default_factory=BatteryInventory)
    charge: _CachedCharge | None = None
    clock: MeterClock = field(default_factory=MeterClock)
    stage: str = "inventory"
    # Shared by consecutive samples from the same meter and battery roster.
    epoch: object = field(default_factory=object)
    gateway: str = field(default="", repr=False)

    def invalidate(self, *, keep_metadata: bool = False) -> None:
        """Break sample continuity without extending any cached deadline."""
        if not keep_metadata:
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
        self.stage = "inventory"
        fields, batteries = inventory.fields, inventory.batteries
        if batteries and "home_w" in fields and "battery_w" not in fields:
            raise ValueError
        now = time.monotonic() if started is None else started
        needs_grid = bool(fields & {"grid_w", "home_w"})
        if now >= self.rediscover_at or needs_grid != ("consumption" in self.meters):
            self.stage = "meter_discovery"
            meters = await read(METERS)
            with _gateway_payload():
                discovered = discover_meters(meters, needs_grid)
                if _meter_ids(discovered) != _meter_ids(self.meters):
                    self.epoch = object()
                self.meters = discovered
            self.rediscover_at = now + 300
        roster_changed = self.charge is not None and batteries != self.charge.roster
        if roster_changed:
            self.epoch = object()
        telemetry = None
        battery = charge = None
        if "battery_w" in fields:
            if self.charge is None or now >= self.charge.expires_at or roster_changed:
                self.stage = "battery_aggregate"
                try:
                    aggregate = await read(AGGREGATE)
                except GatewayResourceMissing:
                    aggregate = {}
                # A controller-free gateway may expose aggregate SOC only on
                # the scheduler. Do not infer charge or energy from power.
                _validate_battery_report(aggregate, len(batteries))
                if "agg_soc" not in aggregate:
                    self.stage = "scheduler_charge"
                    scheduler = await read(SCHEDULER)
                    _validate_battery_report(scheduler, len(batteries))
                    aggregate = {"agg_soc": scheduler.get("agg_soc")}
                with _gateway_payload():
                    soc = _number(aggregate["agg_soc"])
                if not 0 <= soc <= 100:
                    raise ValueError
                health = aggregate.get("ENC_agg_soh")
                self.charge = _CachedCharge(
                    round(soc),
                    StoredEnergy(
                        stored_energy_kwh(aggregate),
                        stored_energy_kwh(aggregate, "ENC_agg_backup_energy"),
                        datetime.now(UTC),
                        (
                            float(health)
                            if valid_meter_number(health) and health <= 100
                            else None
                        ),
                    ),
                    now + BATTERY_CACHE_SECONDS,
                    batteries,
                )
            charge = self.charge.percent
            self.stage = "battery_power"
            devices = await read(BATTERIES)
            with _gateway_payload():
                power_by_serial = _battery_power(devices, batteries)
                battery = (
                    math.fsum(row.milliwatts for row in power_by_serial.values()) / 1000
                )
        self.stage = "meter_readings"
        payload = await read(READINGS)
        with _gateway_payload():
            meter_ids = {m.eid for m in self.meters.values()}
            readings = [
                r for r in payload if type(r["eid"]) is int and r["eid"] in meter_ids
            ]
            stamps = {_number(r["timestamp"]) for r in readings}
            rows = {r["eid"]: r for r in readings}
            if (
                len(stamps) != 1
                or len(readings) != len(meter_ids)
                or len(rows) != len(meter_ids)
            ):
                raise ValueError
            production = rows[self.meters["production"].eid]
            net = rows[self.meters["consumption"].eid] if needs_grid else {}
            stamp = stamps.pop()
            self.stage = "meter_power"
            samples = tuple(
                m.with_reading(rows[m.eid], stamp) for m in self.meters.values()
            )

            def watts(kind: str) -> float:
                row = rows[self.meters[kind].eid]
                if "activePower" in row:
                    return _number(row["activePower"])
                # with_reading rejects missing, duplicate and mixed-time phases.
                meter = next(m for m in samples if m.kind == kind)
                if len(meter.channels) != 3:
                    raise ValueError
                return math.fsum(channel.active_power_w for channel in meter.channels)

            solar = watts("production")
            grid = watts("consumption") if needs_grid else None
            self.stage = "meter_timestamp"
            if not self.clock.observe_timestamp(
                stamp, now, self.epoch, roster_changed=roster_changed
            ):
                return None
            self.stage = "power_balance"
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
                power_by_serial,
                self.charge.energy,
            )
        self.meter_samples = samples
        self.clock.last_timestamp = stamp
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
