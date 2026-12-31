"""Display-only IQ Gateway meter health and validated AC channel readings."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from math import ulp
from typing import Any, TypeGuard

from .power_validation import valid_meter_number
from .runtime_helpers import coerce_optional_text

GATEWAY_STATUS_KEYS: tuple[str, ...] = ("statusText", "status")


@dataclass(frozen=True, slots=True)
class MeterChannel:
    channel: int
    voltage_v: float
    current_a: float
    frequency_hz: float
    active_power_w: float
    apparent_power_va: float
    reactive_power_var: float
    power_factor: float | None


def _valid_signed_meter_number(value: Any) -> TypeGuard[int | float]:
    return type(value) in (int, float) and valid_meter_number(abs(value))


def _channel(index: int, row: Any, stamp: float) -> MeterChannel | None:
    if not isinstance(row, dict) or row.get("timestamp") != stamp:
        return None
    voltage = row.get("voltage")
    frequency = row.get("freq")
    current = row.get("current")
    watts = row.get("activePower")
    apparent = row.get("apparentPower")
    reactive = row.get("reactivePower")
    # Unwired inputs can still carry a few volts, current noise and a frequency.
    if not (
        valid_meter_number(voltage)
        and 80 <= voltage <= 400
        and valid_meter_number(frequency)
        and 40 <= frequency <= 70
        and valid_meter_number(current)
        and valid_meter_number(apparent)
        and _valid_signed_meter_number(watts)
        and _valid_signed_meter_number(reactive)
    ):
        return None
    factor = row.get("pwrFactor")
    # Near zero apparent power the ratio is undefined. Never infer a sign.
    if not (
        apparent
        and _valid_signed_meter_number(factor)
        and abs(factor) <= 1
        and factor * watts >= 0
        # Allow one rounding unit at the maximum power factor magnitude.
        and abs(factor - watts / apparent) <= 0.05 + ulp(1.0)
    ):
        factor = None
    return MeterChannel(
        index, voltage, current, frequency, watts, apparent, reactive, factor
    )


@dataclass(frozen=True, slots=True)
class GatewayMeter:
    kind: str
    eid: int = field(repr=False)
    status: str
    flags: tuple[str, ...]
    phase_mode: str | None
    phase_count: int | None
    reported: datetime | None = None
    channels: tuple[MeterChannel, ...] = ()

    @property
    def healthy(self) -> bool:
        return self.status == "normal" and not self.flags

    def with_reading(self, row: dict[str, Any], stamp: float) -> GatewayMeter:
        """Keep meter health even if firmware omits usable channel details."""
        raw = row.get("channels")
        channels: tuple[MeterChannel, ...] = ()
        if (
            isinstance(raw, list)
            and self.phase_count
            and self.phase_count <= len(raw) <= 3
        ):
            candidates = tuple(
                channel
                for index, item in enumerate(raw, 1)
                if (channel := _channel(index, item, stamp)) is not None
            )
            channel_eids = [
                raw[reading.channel - 1].get("eid") for reading in candidates
            ]
            if (
                len(candidates) == self.phase_count
                and all(type(eid) is int for eid in channel_eids)
                and len(set(channel_eids)) == len(channel_eids)
            ):
                channels = candidates
        return replace(
            self, reported=datetime.fromtimestamp(stamp, UTC), channels=channels
        )


class MeterFault(ValueError):
    """Explicit local faults prevent a power frame but remain useful diagnostics."""

    def __init__(self, meters: tuple[GatewayMeter, ...]) -> None:
        super().__init__("Gateway meter fault")
        self.meters = meters


def discover_meters(payload: Any, grid: bool) -> dict[str, GatewayMeter]:
    """Match only the enabled meters used by the power reader."""
    # Translate wire names once so the cache and entity use the same kind.
    required = {"production": "production"}
    if grid:
        required["net-consumption"] = "consumption"
    meters: dict[str, GatewayMeter] = {}
    for row in payload:
        kind = required.get(row["measurementType"])
        if kind is None or row["state"] != "enabled":
            continue
        eid = row["eid"]
        status = row["meteringStatus"]
        flags = row["statusFlags"]
        if (
            type(eid) is not int
            or kind in meters
            or any(m.eid == eid for m in meters.values())
            or not isinstance(status, str)
            or not status.strip()
            or not isinstance(flags, list)
            or not all(isinstance(f, str) and f.strip() for f in flags)
        ):
            raise ValueError
        count = row.get("phaseCount")
        mode = row.get("phaseMode")
        meters[kind] = GatewayMeter(
            kind,
            eid,
            status,
            tuple(flags),
            mode if isinstance(mode, str) else None,
            count if type(count) is int and 1 <= count <= 3 else None,
        )
    if meters.keys() != set(required.values()):
        raise ValueError
    if faults := tuple(m for m in meters.values() if not m.healthy):
        raise MeterFault(faults)
    return meters


def normalize_gateway_status(value: object) -> str:
    text = coerce_optional_text(value)
    if not text:
        return "unknown"
    normalized = text.lower().replace("-", "_").replace(" ", "_")
    if any(token in normalized for token in ("fault", "error", "critical")):
        return "error"
    if "warn" in normalized:
        return "warning"
    if any(
        token in normalized
        for token in ("not_reporting", "offline", "disconnected", "retired")
    ):
        return "not_reporting"
    if any(token in normalized for token in ("normal", "online", "connected", "ok")):
        return "normal"
    return "unknown"


def merge_meter(member: dict[str, object], meter: GatewayMeter) -> dict[str, object]:
    """Select the most severe status independently of the channel measurements."""
    local_status = normalize_gateway_status(meter.status)
    status = local_status
    if any(normalize_gateway_status(flag) == "error" for flag in meter.flags):
        status = "error"
    elif not meter.healthy and status in ("normal", "unknown"):
        status = "warning"
    cloud = {normalize_gateway_status(member.get(key)) for key in GATEWAY_STATUS_KEYS}
    status_source = "local_gateway"
    if "error" in cloud or ("warning" in cloud and status != "error"):
        status = "error" if "error" in cloud else "warning"
        status_source = "cloud"
    merged = dict(
        member,
        status=status,
        statusText=None,
        status_source=status_source,
        meter_state="enabled",
    )
    if meter.reported:
        merged.update(connected=True, last_report=meter.reported.isoformat())
    else:
        # A configuration fault alone cannot confirm a current connection.
        merged["connected"] = False if local_status == "not_reporting" else None
    return merged
