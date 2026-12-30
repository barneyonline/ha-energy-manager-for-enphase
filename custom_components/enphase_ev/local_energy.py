"""Reconcile local energy intervals against independently guarded cloud totals."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
import math
from typing import Any

from .api_models import GatewayEnergy, LiveStatusFrame
from .power_validation import (
    EXTREME_SITE_POWER_W,
    energy_advance_is_plausible,
    valid_meter_number,
)

# Cover the cloud freshness window even during 5-second Live Power sessions.
_MAX_INTERVALS = 360
_MAX_METER_GAP = 1800


@dataclass(frozen=True, slots=True)
class Channel:
    read: Callable[[GatewayEnergy, LiveStatusFrame], float | None]
    estimated: bool = False


CHANNELS = {
    "solar_production": Channel(lambda m, f: m.solar_wh),
    "grid_import": Channel(lambda m, f: m.imported_wh),
    "grid_export": Channel(lambda m, f: m.exported_wh),
    "consumption": Channel(lambda m, f: f.home_w, True),
    "battery_charge": Channel(
        lambda m, f: -f.battery_w if f.battery_w is not None else None, True
    ),
    "battery_discharge": Channel(lambda m, f: f.battery_w, True),
}


@dataclass(frozen=True, slots=True)
class _Meter:
    key: str
    timestamp: float
    wh: float


@dataclass(frozen=True, slots=True)
class _Power:
    epoch: object
    timestamp: float
    interval: int
    watts: float


def _positive_mean(start: float, end: float) -> float:
    """Integrate the positive portion of a line, splitting at a reversal."""
    low, high = sorted((start, end))
    if low < 0 < high:
        return high * 0.5 * high / (high - low)
    return max(0.0, (start + end) * 0.5)


@dataclass(slots=True)
class LocalEnergy:
    """Preserve the published floor while correcting the underlying estimate."""

    projected_kwh: float | None = None
    active_timestamp: float | None = None
    _meter: _Meter | None = None
    _power: _Power | None = None
    _cloud_report_timestamp: float = 0
    _latest_local_timestamp: float = 0
    _last_receipt_timestamp: float = 0
    # Only credit complete intervals starting at or after the cloud report.
    _pending: deque[tuple[float, float]] = field(default_factory=deque)

    def checkpoint(self) -> dict[str, Any] | None:
        if self.projected_kwh is None and self._meter is None:
            return None
        return {
            "floor": self.projected_kwh,
            "latest": self._latest_local_timestamp,
            "received": self._last_receipt_timestamp,
            "meter": asdict(self._meter) if self._meter else None,
            "pending": list(self._pending),
        }

    def restore(self, data: Any, cloud: float | None) -> None:
        if not isinstance(data, dict) or cloud is None:
            return
        floor = data.get("floor")
        if valid_meter_number(floor) and floor > cloud:
            self.projected_kwh = floor
        latest = data.get("latest")
        if not valid_meter_number(latest):
            return
        self._latest_local_timestamp = latest
        receipt = data.get("received")
        self._last_receipt_timestamp = receipt if valid_meter_number(receipt) else 0
        try:
            meter = _Meter(**data["meter"])
        except (KeyError, TypeError):
            meter = None
        if (
            meter
            and isinstance(meter.key, str)
            and meter.timestamp == latest
            and valid_meter_number(meter.wh)
        ):
            self._meter = meter
        pending = data.get("pending")
        if not isinstance(pending, list) or len(pending) > _MAX_INTERVALS:
            return
        try:
            entries = [(t, kwh) for t, kwh in pending]
        except (ValueError, TypeError):
            return
        if (
            all(
                valid_meter_number(t) and t < latest and valid_meter_number(kwh)
                for t, kwh in entries
            )
            and all(a[0] < b[0] for a, b in zip(entries, entries[1:]))
            and math.fsum(kwh for _, kwh in entries)
            <= (self.projected_kwh or cloud) - cloud + 1e-8
        ):
            self._pending.extend(entries)

    def reconcile(self, cloud: float, timestamp: float) -> None:
        self._cloud_report_timestamp = timestamp
        if self.active_timestamp is not None and timestamp >= self.active_timestamp:
            self.active_timestamp = None
        while self._pending and self._pending[0][0] < timestamp:
            self._pending.popleft()
        if self.projected_kwh is not None and cloud >= self.projected_kwh:
            self.projected_kwh = None
        self._publish(cloud)

    def _publish(self, cloud: float) -> None:
        candidate = cloud + math.fsum(kwh for _, kwh in self._pending)
        if candidate > (self.projected_kwh or cloud):
            self.projected_kwh = candidate

    def observe(
        self,
        flow: str,
        frame: LiveStatusFrame | None,
        interval: int,
        cloud: float | None,
    ) -> None:
        previous_power, self._power = self._power, None
        self.active_timestamp = None
        if cloud is None or frame is None or (meters := frame.gateway_energy) is None:
            return
        channel = CHANNELS[flow]
        value = channel.read(meters, frame)
        if value is None:
            return
        end = meters.timestamp
        # A fresh reader can return a cached pre-restart report. Never move
        # the meter anchor back or integrate the same power interval twice.
        if end <= self._latest_local_timestamp:
            return
        self._latest_local_timestamp = end
        previous_receipt = self._last_receipt_timestamp
        self._last_receipt_timestamp = frame.received_at.timestamp()
        if channel.estimated:
            if abs(value) >= EXTREME_SITE_POWER_W:
                return
            self._power = _Power(meters.epoch, end, interval, value)
            if previous_power is None or previous_power.epoch is not meters.epoch:
                return
            start = previous_power.timestamp
            if not 0 < end - start <= 2 * max(interval, previous_power.interval):
                return
            advance = _positive_mean(previous_power.watts, value) * (end - start) / 3600
        else:
            previous, self._meter = self._meter, _Meter(meters.meter_key, end, value)
            if previous is None or previous.key != meters.meter_key:
                return
            start = previous.timestamp
            if not 0 < end - start <= _MAX_METER_GAP:
                return
            advance = value - previous.wh
            if advance < 0 or not energy_advance_is_plausible(
                advance, end - start, value
            ):
                self._meter = None
                return
        # A gateway clock may lead HA by five seconds. Use the raw meter
        # duration for integration, but never start credit after receipt.
        start = min(start, previous_receipt)
        if start < self._cloud_report_timestamp:
            return
        self.active_timestamp = min(end, self._last_receipt_timestamp)
        if advance > 0:
            if len(self._pending) == _MAX_INTERVALS:
                # Compact old intervals conservatively during long cloud outages.
                oldest_start, older_kwh = self._pending.popleft()
                _, newer_kwh = self._pending.popleft()
                self._pending.appendleft((oldest_start, older_kwh + newer_kwh))
            self._pending.append((start, advance / 1000))
            self._publish(cloud)
