"""Per-array production totals from the existing microinverter snapshots."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
import hashlib
import math
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import UnitOfEnergy, UnitOfPower
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .availability import inverter_deadline, inverter_verified_at
from .entity import callback
from .coordinator import EnphaseCoordinator
from .runtime_data import EnphaseConfigEntry
from .inverter_power import InverterPower
from .sensor_inverter import InverterSensor
from .serial_discovery import inverter_inventory_authority, monitored_inverters
from .runtime_helpers import inventory_type_available


def array_members(
    coord: EnphaseCoordinator, *, power: bool = False
) -> Mapping[str, tuple[str, ...]]:
    """Require authoritative inventory unless displaying local power."""
    authority = inverter_inventory_authority(coord)
    if authority or (authority is None and power and monitored_inverters(coord)):
        return coord.inverter_array_members()
    return {}


def _key(name: str, power: bool) -> str:
    """Avoid collisions between labels that produce the same entity-id slug."""
    identity = hashlib.sha256(name.encode()).hexdigest()
    return f"inverter_array_{'power' if power else 'energy'}_{identity}"


class EnphaseInverterArraySensor(InverterSensor):
    """A complete sum of inverter production for one named array."""

    _unrecorded_attributes = InverterSensor._unrecorded_attributes.union(
        {"last_verified_utc", "sampled_at_utc", "panel_energy"}
    )

    def __init__(
        self, coord: EnphaseCoordinator, name: str, *, power: bool = False
    ) -> None:
        super().__init__(coord, _key(name, power), "", type_key="microinverter")
        self._array_name = name
        self._power = power
        self._attr_translation_key = (
            "inverter_array_power" if power else "inverter_array_energy"
        )
        self._attr_translation_placeholders = {"array": name}
        self._attr_device_class = (
            SensorDeviceClass.POWER if power else SensorDeviceClass.ENERGY
        )
        self._attr_native_unit_of_measurement = (
            UnitOfPower.WATT if power else UnitOfEnergy.KILO_WATT_HOUR
        )
        # Membership changes can lower a lifetime sum; that is not a meter reset.
        self._attr_state_class = (
            SensorStateClass.MEASUREMENT if power else SensorStateClass.TOTAL
        )
        self._attr_suggested_display_precision = 1 if power else 3

    def _members(self) -> tuple[str, ...]:
        return array_members(self._coord, power=self._power).get(self._array_name, ())

    def _observations(self, members: tuple[str, ...]) -> tuple[dict[str, object], ...]:
        return tuple(self._coord.inverter_data(sn) or {} for sn in members)

    def _power_reading(self) -> InverterPower | None:
        if not self._power:
            return None
        return self._member_power(self._members())

    def _freshness_schedule(self) -> tuple[datetime | None, object]:
        if self._power:
            return super()._freshness_schedule()
        until = inverter_deadline(*self._observations(self._members()))
        return until, until

    @property
    def available(self) -> bool:
        if self._power:
            return bool(
                inventory_type_available(self._coord, "microinverter")
                and self._power_available()
            )
        return bool(super().available and self.native_value is not None)

    @property
    def native_value(self) -> float | None:
        if self._power:
            reading = self._power_reading()
            return (
                round(reading.watts, 3)
                if reading and reading.watts is not None
                else None
            )
        members = self._members()
        if not members:
            return None
        values: list[float] = []
        for snapshot in self._observations(members):
            raw = snapshot.get("lifetime_production_wh")
            if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
                return None
            try:
                value = float(raw)
            except ValueError:
                return None
            if not math.isfinite(value) or value < 0:
                return None
            values.append(value)
        return round(math.fsum(values) / 1000, 3)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        members = self._members()
        attrs: dict[str, Any] = {
            "array_name": self._array_name,
            "inverter_count": len(members),
        }
        if self._power:
            attrs.update(self._local_power_attributes(self._power_reading()))
            if details := self._panel_display().attributes:
                attrs["panel_energy"] = {
                    **details,
                    "panels": {sn: dict(row) for sn, row in details["panels"].items()},
                }
        else:
            verified = inverter_verified_at(*self._observations(members))
            attrs["last_verified_utc"] = (
                verified.isoformat() if verified is not None else None
            )
        return attrs


@callback
def setup_array_sensors(
    entry: EnphaseConfigEntry,
    coord: EnphaseCoordinator,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Discover arrays independently of individual inverter entities."""
    known: set[tuple[str, bool]] = set()

    @callback
    def discover() -> None:
        additions = {
            (name, power)
            for power in (False, True)
            for name in array_members(coord, power=power)
        } - known
        if additions:
            async_add_entities(
                [
                    EnphaseInverterArraySensor(coord, name, power=power)
                    for name, power in sorted(additions)
                ]
            )
            known.update(additions)

    # Names and membership can change without changing the inverter serial list.
    entry.async_on_unload(coord.async_add_listener(discover))
    discover()
