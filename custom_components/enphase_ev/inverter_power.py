"""Bound inverter power by provider sample age and local receipt time."""

from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime, timedelta
import math
import time
from typing import TYPE_CHECKING, cast
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from .const import DOMAIN, PRODUCTION_POWER_STALE_AFTER_S
from .parsing_helpers import coerce_optional_float
from .sensor_snapshot_helpers import parse_gateway_timestamp as _gateway_parse_timestamp

if TYPE_CHECKING:
    from .coordinator import EnphaseCoordinator


@dataclass(frozen=True, slots=True)
class InverterPower:
    """One complete power measurement, bounded by acquisition and provider age."""

    watts: float | None
    deadline: datetime
    expiry_key: tuple[float | None, datetime | None]
    local_sampled_at: datetime | None = None


def production_entity_id(coord: EnphaseCoordinator) -> str | None:
    return cast(
        str | None,
        er.async_get(coord.hass).async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_site_{coord.site_id}_current_production_power"
        ),
    )


def _zero_production_deadline(
    coord: EnphaseCoordinator, now: datetime
) -> datetime | None:
    """Accept only fresh, measured zero production for this site at night."""
    sun = coord.hass.states.get("sun.sun")
    if not coord.last_update_success or sun is None or sun.state != "below_horizon":
        return None
    entity_id = production_entity_id(coord)
    state = coord.hass.states.get(entity_id) if entity_id else None
    if state is None or coerce_optional_float(state.state) != 0:
        return None
    attrs = state.attributes
    if attrs.get("using_cached") or attrs.get("using_stale"):
        return None
    if attrs.get("source") in ("live_status", "mqtt_sample", "local_gateway"):
        stamp = _gateway_parse_timestamp(attrs.get("live_status_received_at_utc"))
    elif attrs.get("method") == "no_change":
        stamp = _gateway_parse_timestamp(attrs.get("sampled_at_utc"))
        if not coord.energy.confirms_production_sample(stamp):
            return None
    else:
        return None
    if stamp is None or stamp > now:
        return None
    return stamp + timedelta(seconds=PRODUCTION_POWER_STALE_AFTER_S)


@dataclass(frozen=True, slots=True)
class EmptyPowerReport:
    """Only an explicitly empty first page can represent overnight silence."""

    serials: frozenset[str]
    received: float

    def reading(self, coord: EnphaseCoordinator) -> InverterPower | None:
        now = dt_util.utcnow()
        source = _zero_production_deadline(coord, now)
        if source is None:
            return None
        receipt = self.received + coord.inverter_power_expiry_seconds
        deadline = min(source, now + timedelta(seconds=receipt - time.monotonic()))
        if deadline <= now:
            return None
        return InverterPower(0.0, deadline, (receipt, source))


def parse_inverter_watts(raw: object) -> float | None:
    """Accept finite, nonnegative inverter power, including zero."""
    value = coerce_optional_float(raw)
    if isinstance(raw, bool) or value is None or not math.isfinite(value) or value < 0:
        return None
    return value


def cloud_power_timestamp(telemetry: object) -> tuple[bool, datetime | None]:
    """Distinguish absent timestamps from present but malformed timestamps."""
    samples = telemetry.get("sampled_at") if isinstance(telemetry, dict) else None
    if isinstance(samples, dict) and "power" in samples:
        return True, _gateway_parse_timestamp(samples["power"])
    return False, None


def inverter_power(
    coord: EnphaseCoordinator,
    members: tuple[str, ...],
    expired: dict[str, datetime],
) -> InverterPower | None:
    """Read one complete sample without changing acquisition state."""
    if not members:
        return None
    now = cast(datetime, dt_util.utcnow())
    mono = time.monotonic()
    age = coord.inverter_power_expiry_seconds
    receipt_deadlines: list[float] = []
    source_deadlines: list[datetime] = []
    values: list[float] = []
    for serial in members:
        snapshot = coord.inverter_data(serial)
        if not snapshot:
            return None
        telemetry = snapshot.get("telemetry")
        if not isinstance(telemetry, dict) or "power" not in telemetry:
            prior = expired.get(serial)
            if prior is None:
                return None
            source_deadlines.append(min(prior, now))
            continue
        value = parse_inverter_watts(telemetry["power"])
        if value is None:
            return None
        stamp = coord.inverter_power_received_mono(serial)
        if (
            not isinstance(stamp, (float, int))
            or isinstance(stamp, bool)
            or not 0 <= stamp <= mono
        ):
            return None
        receipt_deadlines.append(stamp + age)
        supplied, sample = cloud_power_timestamp(telemetry)
        if supplied:
            if sample is None or sample > now:
                return None
            source_deadlines.append(sample + timedelta(seconds=age))
        values.append(value)
    receipt_deadline = min(receipt_deadlines, default=None)
    source_deadline = min(source_deadlines, default=None)
    if receipt_deadline is not None:
        source_deadlines.append(now + timedelta(seconds=receipt_deadline - mono))
    earliest = min(source_deadlines)
    return InverterPower(
        math.fsum(values) if earliest > now else None,
        earliest,
        (receipt_deadline, source_deadline),
    )
