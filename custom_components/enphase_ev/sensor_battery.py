"""Per-device Enphase battery sensor entities."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from datetime import datetime, timedelta, timezone
import logging
from dataclasses import dataclass, field
import math
from typing import Any, TypedDict, cast

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorStateClass,
)
from homeassistant.helpers.entity import EntityCategory
from homeassistant.util import dt as dt_util

from .api_models import LiveStatusFrame
from .availability import battery_deadline, deadline, expired, family_deadline
from .local_battery_telemetry import (
    BatteryDiagnostics,
    BatteryReading,
    GatewayBatteries,
)
from .const import DOMAIN
from .coordinator import EnphaseCoordinator
from .sensor_base import EnphaseSiteSensorEntity
from .runtime_helpers import (
    inventory_type_available as _type_available,
    inventory_type_device_info as _type_device_info,
)
from .sensor_battery_helpers import (
    battery_parse_timestamp as _battery_parse_timestamp,
    battery_snapshot_last_reported as _battery_snapshot_last_reported,
)

BATTERY_LED_STATUS_STATE_MAP: dict[int, str] = {
    7: "error",
    12: "charging",
    13: "discharging",
    14: "idle",
    15: "idle",
    16: "idle",
    17: "idle",
}


def battery_fault_deadline(coord: EnphaseCoordinator) -> datetime:
    """An explicit fault needs a verified status read, not fresh charge data."""
    return family_deadline(coord, "battery_status") or datetime.min.replace(
        tzinfo=timezone.utc
    )


class BatteryStorageSnapshot(TypedDict, total=False):
    """Normalized battery fields consumed by per-device sensors."""

    serial_number: str
    name: object
    identity: object
    charge_level: float
    current_charge_pct: object
    led_status: object
    status: object
    status_text: object
    status_normalized: object
    health: object
    battery_soh: object
    soh: object
    state_of_health: object
    stateOfHealth: object
    battery_health: object
    cycle_count: object
    last_reported: object


@dataclass(slots=True)
class BatterySensorModel:
    """Public snapshot boundary between battery entities and coordinator state."""

    coordinator: EnphaseCoordinator
    serial: str
    _cache_sources: tuple[object, object] | None = field(default=None, init=False)
    _cache: BatteryStorageSnapshot | None = field(default=None, init=False)

    def snapshot(self) -> BatteryStorageSnapshot | None:
        """Return the current normalized per-device battery snapshot."""

        coordinator_data = getattr(self.coordinator, "data", None)
        family_data = getattr(
            self.coordinator,
            "_battery_storage_data",
            None,
        )
        cacheable = coordinator_data is not None or family_data is not None
        if (
            cacheable
            and self._cache_sources is not None
            and coordinator_data is self._cache_sources[0]
            and family_data is self._cache_sources[1]
        ):
            return self._cache

        getter = getattr(self.coordinator, "battery_storage", None)
        payload = getter(self.serial) if callable(getter) else None
        snapshot = (
            cast(BatteryStorageSnapshot, payload) if isinstance(payload, dict) else None
        )
        if cacheable:
            # Retain the source objects themselves. Caching only their integer IDs
            # lets CPython reuse both IDs when empty startup maps are replaced,
            # which can preserve a cached missing snapshot after warmup completes.
            self._cache_sources = (coordinator_data, family_data)
            self._cache = snapshot
        return snapshot

    @property
    def reported_at(self) -> datetime | None:
        return _battery_snapshot_last_reported(dict(self.snapshot() or {}))

    @property
    def available(self) -> bool:
        """Return whether this battery family is present in inventory."""

        family = "encharge"
        return bool(_type_available(self.coordinator, family))

    @property
    def device_info(self) -> Any:
        """Return inventory-backed device information for this battery."""

        return _type_device_info(self.coordinator, "encharge")


class LocalBatterySensor(EnphaseSiteSensorEntity):
    """Display fresh gateway measurements without changing control inputs."""

    _live_measurement = True
    _gateway_sample: GatewayBatteries | None = None
    _local_battery_serial: str | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        runtime = getattr(self._coord, "live_status_runtime", None)
        if self._live_measurement and runtime is not None:
            self.async_on_remove(
                runtime.subscribe_local_energy(self._on_gateway_sample)
            )

    def _on_gateway_sample(self, frame: LiveStatusFrame | None, interval: int) -> None:
        sample = frame.gateway_batteries if frame else None
        if self._gateway_sample == sample:
            return
        self._gateway_sample = sample
        self._schedule_freshness_expiry()
        self.async_write_ha_state()

    def _selected_members(
        self, sample: GatewayBatteries
    ) -> Iterator[tuple[str, BatteryReading]]:
        for serial, member in sample.members.items():
            if (
                self._local_battery_serial is None
                or serial == self._local_battery_serial
            ):
                yield serial, member

    def _gateway_deadline(self) -> datetime | None:
        if self._gateway_sample is None:
            return None
        return deadline(
            *(
                member.reported_at
                for _, member in self._selected_members(self._gateway_sample)
            )
        )

    def _freshness_schedule(self) -> tuple[datetime | None, object]:
        until = self._gateway_deadline()
        cloud, key = super()._freshness_schedule()
        if (
            until
            and not expired(until)
            and (cloud is None or expired(cloud) or until < cloud)
        ):
            return until, until
        return cloud, key

    def _local_site(self) -> GatewayBatteries | None:
        sample = self._gateway_sample
        if (
            sample is None
            or expired(self._gateway_deadline())
            or not _type_available(self._coord, "encharge")
            or sample.members.keys() != set(self._coord.iter_battery_serials())
        ):
            return None
        for serial, member in self._selected_members(sample):
            snapshot = self._coord.battery_storage(serial) or {}
            reported = _battery_snapshot_last_reported(snapshot)
            if snapshot.get("excluded") is True or (
                reported and reported > member.reported_at
            ):
                return None
        return sample


class _EnphaseBatteryStorageBaseSensor(LocalBatterySensor):
    _attr_has_entity_name = True
    _live_measurement = False
    _unrecorded_attributes = frozenset(
        {"serial_number", "status", "sampled_at_utc", "state"}
    )

    def __init__(
        self, coord: EnphaseCoordinator, serial: str, unique_suffix: str
    ) -> None:
        super().__init__(
            coord, f"battery_{serial}{unique_suffix}", "", type_key="encharge"
        )
        self._coord = coord
        self._sn = str(serial)
        self._local_battery_serial = self._sn
        self._model = BatterySensorModel(coord, self._sn)
        self._attr_unique_id = (
            f"{DOMAIN}_site_{coord.site_id}_battery_{self._sn}{unique_suffix}"
        )

    def _local_member(self) -> BatteryReading | None:
        sample = self._local_site()
        return sample.members.get(self._sn) if sample else None

    def _snapshot(self) -> BatteryStorageSnapshot | None:
        return self._model.snapshot()

    @staticmethod
    def _as_int(value: object) -> int | None:
        if value is None:
            return None
        try:
            return int(str(value).strip())
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _parse_timestamp(value: object) -> datetime | None:
        return _battery_parse_timestamp(value)

    @property
    def available(self) -> bool:
        if not self._model.available:
            return False
        return bool(
            super().available
            and self._snapshot() is not None
            and (
                not self._live_measurement or self.native_value not in (None, "unknown")
            )
        )

    def _freshness_deadline(self) -> datetime | None:
        if not self._live_measurement:
            return None
        report = self._model.reported_at
        return battery_deadline(self._coord, report) or super()._freshness_deadline()

    @property
    def extra_state_attributes(self) -> Any:
        report = self._model.reported_at
        return {"sampled_at_utc": report.isoformat()} if report else {}

    @property
    def _battery_label(self) -> str:
        snapshot = self._snapshot() or {}
        for key in ("name", "serial_number", "identity"):
            value = snapshot.get(key)
            if value is None:
                continue
            try:
                text = str(value).strip()
            except Exception:  # noqa: BLE001
                continue
            if text:
                return text
        return self._sn

    @property
    def device_info(self) -> Any:
        from homeassistant.helpers.entity import DeviceInfo

        info = self._model.device_info
        if info is not None:
            return info
        return DeviceInfo(
            identifiers={(DOMAIN, f"type:{self._coord.site_id}:encharge")},
            manufacturer="Enphase",
            name="IQ Battery",
        )


class EnphaseBatteryStorageChargeSensor(_EnphaseBatteryStorageBaseSensor):
    """Per-battery state-of-charge sensor under the shared battery type device."""

    _attr_translation_key = "battery_storage_charge"
    _live_measurement = True
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_native_unit_of_measurement = "%"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coord: EnphaseCoordinator, serial: str) -> None:
        super().__init__(coord, serial, "_charge_level")

    @property
    def name(self) -> str:
        return self._battery_label

    def _local_charge(self) -> BatteryReading | None:
        member = self._local_member()
        return member if member and member.charge_pct is not None else None

    @property
    def available(self) -> bool:
        return self._local_charge() is not None or super().available

    @property
    def native_value(self) -> Any:
        if member := self._local_charge():
            return member.charge_pct
        snapshot = self._snapshot() or {}
        value = snapshot.get("current_charge_pct")
        if value is None or isinstance(value, bool):
            return None
        try:
            charge = float(value)  # type: ignore[arg-type]
            return round(charge, 1) if 0 <= charge <= 100 else None
        except Exception:  # noqa: BLE001
            return None

    @property
    def extra_state_attributes(self) -> Any:
        snapshot = self._snapshot() or {}
        member = self._local_charge()
        sampled_at = member.reported_at if member else self._model.reported_at
        return {
            **({"source": "local_gateway"} if member else {}),
            "serial_number": snapshot.get("serial_number") or self._sn,
            "status": snapshot.get("status"),
            "sampled_at_utc": (
                sampled_at.isoformat() if sampled_at is not None else None
            ),
        }


def _led_status_value(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    try:
        text = str(value).strip()
    except Exception:  # noqa: BLE001
        return None
    if not text:
        return None
    try:
        parsed = float(text)
    except Exception:  # noqa: BLE001
        return None
    if not math.isfinite(parsed) or not parsed.is_integer():
        return None
    return int(parsed)


@dataclass(frozen=True, slots=True)
class BatteryDisplayStatus:
    value: str
    led: int | None
    local_report: datetime | None = None
    diagnostics: BatteryDiagnostics = BatteryDiagnostics()


def battery_display_status(
    coord: EnphaseCoordinator,
    member: BatteryReading | None,
    snapshot: Mapping[str, object],
) -> BatteryDisplayStatus:
    """Keep device status and last-report diagnostics on the same evidence."""
    led = _led_status_value(snapshot.get("led_status"))
    cloud_fault = led == 7 or snapshot.get("status_normalized") == "error"
    if cloud_fault and (member is None or not expired(battery_fault_deadline(coord))):
        return BatteryDisplayStatus("error", led)
    if member and member.led is not None and member.led in BATTERY_LED_STATUS_STATE_MAP:
        value = BATTERY_LED_STATUS_STATE_MAP[member.led]
        if member.led != 7 and member.watts:
            value = "charging" if member.watts < 0 else "discharging"
        return BatteryDisplayStatus(
            value, member.led, member.reported_at, member.diagnostics
        )
    value = (
        BATTERY_LED_STATUS_STATE_MAP.get(led, "unknown")
        if led is not None
        else "unknown"
    )
    return BatteryDisplayStatus(value, led)


class EnphaseBatteryStorageStatusSensor(_EnphaseBatteryStorageBaseSensor):
    _live_measurement = True
    _attr_translation_key = "battery_storage_status"

    def _freshness_deadline(self) -> datetime | None:
        if self.native_value == "error":
            return battery_fault_deadline(self._coord)
        return super()._freshness_deadline()

    def __init__(self, coord: EnphaseCoordinator, serial: str) -> None:
        super().__init__(coord, serial, "_status")
        self._attr_translation_placeholders = {"serial": self._sn}

    def _display_status(self) -> BatteryDisplayStatus:
        return battery_display_status(
            self._coord,
            self._local_member(),
            self._snapshot() or {},
        )

    @property
    def available(self) -> bool:
        return self._display_status().local_report is not None or super().available

    @property
    def native_value(self) -> Any:
        return self._display_status().value

    @property
    def extra_state_attributes(self) -> Any:
        status = self._display_status()
        attrs: dict[str, object] = (
            {"state": status.led} if status.led is not None else {}
        )
        if status.local_report is not None:
            attrs.update(
                source="local_gateway", sampled_at_utc=status.local_report.isoformat()
            )
            attrs.update(status.diagnostics.attributes())
        return attrs


class _BatteryDiagnostic(_EnphaseBatteryStorageBaseSensor):
    """Recover slow-changing diagnostics only, never charge or control inputs."""

    _recorded: tuple[datetime, float | int] | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        entry = self.registry_entry
        if (
            entry is None
            or self._cloud_value() is not None
            or "recorder" not in self.hass.config.components
        ):
            return
        from homeassistant.components.recorder import get_instance, history

        try:
            records = await get_instance(self.hass).async_add_executor_job(
                history.get_last_state_changes, self.hass, 32, self.entity_id
            )
        except Exception:  # Recorder is optional and may be starting or offline.
            logging.getLogger(__name__).debug("Battery diagnostic history unavailable")
            return
        self._restore_diagnostic(records.get(self.entity_id, []), entry.created_at)
        self._schedule_freshness_expiry()

    def _restore_diagnostic(self, rows: list[Any], created: datetime) -> None:
        now = dt_util.utcnow()
        for row in sorted(rows, key=lambda item: item.last_updated, reverse=True):
            if (
                not max(created, now - timedelta(days=7)) < row.last_updated <= now
                or row.attributes.get("source") == "recorder"
            ):
                continue
            try:
                value = float(row.state)
            except ValueError:
                continue
            if not math.isfinite(value) or value < 0:
                continue
            if self.device_class == SensorDeviceClass.BATTERY:
                if value > 100:
                    continue
            elif not value.is_integer():
                continue
            self._recorded = (
                row.last_updated,
                value if self.device_class else int(value),
            )
            return

    def _freshness_deadline(self) -> datetime | None:
        if self._recorded and self._cloud_value() is None:
            return self._recorded[0] + timedelta(days=7)
        return None

    @property
    def state_class(self) -> SensorStateClass | None:
        # Don't feed historical readings back into current statistics.
        return None if self._freshness_deadline() else SensorStateClass.MEASUREMENT

    @property
    def extra_state_attributes(self) -> Any:
        if self._recorded and self._cloud_value() is None:
            return {
                "source": "recorder",
                "recorded_at_utc": self._recorded[0].isoformat(),
            }
        return super().extra_state_attributes

    @property
    def available(self) -> bool:
        return super().available and self.native_value is not None

    @property
    def native_value(self) -> Any:
        value = self._cloud_value()
        return self._recorded[1] if value is None and self._recorded else value

    def _cloud_value(self) -> float | int | None:
        return self._as_int((self._snapshot() or {}).get("cycle_count"))


class EnphaseBatteryStorageHealthSensor(_BatteryDiagnostic):
    _attr_translation_key = "battery_storage_health"
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_native_unit_of_measurement = "%"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coord: EnphaseCoordinator, serial: str) -> None:
        super().__init__(coord, serial, "_health")
        self._attr_translation_placeholders = {"serial": self._sn}

    @staticmethod
    def _parse_health_value(value: object) -> float | None:
        if value is None:
            return None
        try:
            text = str(value).strip()
        except Exception:  # noqa: BLE001
            return None
        if not text:
            return None
        if text.endswith("%"):
            text = text[:-1].strip()
        if not text:
            return None
        try:
            parsed = float(text)
        except Exception:  # noqa: BLE001
            return None
        if not math.isfinite(parsed):
            return None
        return parsed

    def _health_value(self) -> float | None:
        snapshot = self._snapshot() or {}
        for key in (
            "battery_soh",
            "soh",
            "state_of_health",
            "stateOfHealth",
            "battery_health",
            "health",
        ):
            parsed = self._parse_health_value(snapshot.get(key))
            if parsed is not None:
                return parsed
        return None

    def _cloud_value(self) -> float | None:
        value = self._health_value()
        if value is None:
            return None
        return round(value, 1)


class EnphaseBatteryStorageCycleCountSensor(_BatteryDiagnostic):
    _attr_translation_key = "battery_storage_cycle_count"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coord: EnphaseCoordinator, serial: str) -> None:
        super().__init__(coord, serial, "_cycle_count")
        self._attr_translation_placeholders = {"serial": self._sn}


class EnphaseBatteryStorageLastReportedSensor(_EnphaseBatteryStorageBaseSensor):
    _attr_translation_key = "battery_storage_last_reported"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, coord: EnphaseCoordinator, serial: str) -> None:
        super().__init__(coord, serial, "_last_reported")
        self._attr_translation_placeholders = {"serial": self._sn}

    @property
    def available(self) -> bool:
        return bool(super().available and self.native_value is not None)

    @property
    def native_value(self) -> Any:
        return self._model.reported_at
