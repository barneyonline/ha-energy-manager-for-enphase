"""Microinverter telemetry, lifetime energy, and connectivity entities."""

from __future__ import annotations

from abc import abstractmethod
from collections.abc import Callable
from datetime import datetime, timedelta
import math
from typing import Any, cast

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorStateClass,
)
from homeassistant.const import UnitOfEnergy, UnitOfPower
from homeassistant.core import Event
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.entity import DeviceInfo, EntityCategory

from homeassistant.util import dt as dt_util

from .local_panel_energy import ELECTRICAL_FIELDS
from .availability import (
    expired,
    inverter_connectivity,
    deadline,
    inverter_deadline,
    inverter_meets_floor,
)
from .cloud_incident import inverter_report_deadline

from .const import DOMAIN, CLOUD_TELEMETRY_STALE_AFTER_S
from .entity import callback
from .coordinator import EnphaseCoordinator
from .local_inverters import LocalInverters, PanelDisplay, display_sample
from .inverter_power import InverterPower, production_entity_id
from .inverter_telemetry_cooldown import inverter_telemetry_status_attributes
from .runtime_helpers import (
    coerce_optional_text as _gateway_clean_text,
)
from .runtime_helpers import (
    inventory_type_device_info as _type_device_info,
)
from .sensor_base import EnphaseSiteSensorEntity as _SiteBaseEntity, ReportDiagnostic
from .sensor_common import _title_case_status
from .sensor_snapshot_helpers import parse_gateway_timestamp as _gateway_parse_timestamp


def _microinverter_device_info(coord: EnphaseCoordinator) -> DeviceInfo:
    info = _type_device_info(coord, "microinverter")
    if info is not None:
        return info
    return DeviceInfo(
        identifiers={(DOMAIN, f"type:{coord.site_id}:microinverter")},
        manufacturer="Enphase",
        name="IQ Microinverters",
    )


class _LocalInverterSensor(_SiteBaseEntity):
    _previous_sunset: datetime | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        runtime = getattr(self._coord, "live_status_runtime", None)
        if self.device_class == SensorDeviceClass.ENERGY:
            return
        if runtime is not None:
            self.async_on_remove(
                runtime.subscribe_local_inverters(self._handle_freshness_expiry)
            )
        self.async_on_remove(
            async_track_state_change_event(self.hass, ["sun.sun"], self._sun_changed)
        )

    @callback
    def _sun_changed(self, event: Event[Any]) -> None:
        previous = event.data.get("old_state")
        current = event.data.get("new_state")
        if previous and current and previous.state == current.state:
            return
        self._previous_sunset = (
            previous.last_changed
            if previous and previous.state == "below_horizon"
            else None
        )
        self._handle_freshness_expiry()


class InverterSensor(_LocalInverterSensor):
    """Use the same power expiry rules for individuals and arrays."""

    _night_sources: tuple[str, ...] = ()
    _remove_night_sources: Callable[[], None] | None = None

    @callback
    def _night_source_changed(self, _event: Event[Any]) -> None:
        self._handle_freshness_expiry()

    def _schedule_freshness_expiry(self) -> None:
        super()._schedule_freshness_expiry()
        sources: tuple[str, ...] = ()
        if (
            self._attr_device_class == SensorDeviceClass.POWER
            and self._coord.inventory_view.has_overnight_power_candidates
            and (production := production_entity_id(self._coord))
        ):
            sources = (production,)
        if sources != self._night_sources:
            self._unbind_night_sources()
            if sources:
                self._night_sources = sources
                self._remove_night_sources = async_track_state_change_event(
                    self.hass, sources, self._night_source_changed
                )

    def _unbind_night_sources(self) -> None:
        if self._remove_night_sources:
            self._remove_night_sources()
            self._remove_night_sources = None
            self._night_sources = ()

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Keep the source subscriptions and expiry timer on an in-place rename."""
        super().async_entity_id_changed(old_entity_id)

    async def async_will_remove_from_hass(self) -> None:
        self._unbind_night_sources()
        await super().async_will_remove_from_hass()

    def _member_power(self, members: tuple[str, ...]) -> InverterPower | None:
        sample = display_sample(self._coord)
        if sample and (reading := sample.reading(self._coord, members)):
            return reading
        return self._coord.inverter_power(members)

    @staticmethod
    def _local_power_attributes(reading: InverterPower | None) -> dict[str, str]:
        if reading and reading.local_sampled_at:
            return {
                "source": "local_gateway",
                "sampled_at_utc": reading.local_sampled_at.isoformat(),
            }
        return {}

    @abstractmethod
    def _power_reading(self) -> InverterPower | None:
        """Return the measurement that bounds freshness, if any."""

    @abstractmethod
    def _members(self) -> tuple[str, ...]:
        """Return the members contributing to this sensor's yield comparison."""

    def _panel_display(self) -> PanelDisplay:
        sample = display_sample(self._coord)
        return (
            sample.panel_display(self._members()) if sample else PanelDisplay(None, {})
        )

    def _power_available(self, *, has_telemetry: bool = False) -> bool:
        return bool(
            (
                self._coord.last_update_success
                or self._coord.last_success_utc is not None
                or display_sample(self._coord) is not None
            )
            and (
                has_telemetry
                or self._power_reading() is not None
                or self._panel_display().attributes
            )
        )

    def _freshness_deadline(self) -> datetime | None:
        return self._freshness_schedule()[0]

    def _freshness_schedule(self) -> tuple[datetime | None, object]:
        reading = self._power_reading()
        panel_deadline = self._panel_display().deadline
        if panel_deadline and (
            not reading or reading.watts is None or panel_deadline < reading.deadline
        ):
            return panel_deadline, panel_deadline
        if reading:
            return reading.deadline, reading.expiry_key
        return None, None


def _apply_panel_readings(attrs: dict[str, Any], panel: dict[str, Any]) -> None:
    """Select each field independently while preserving cloud-only metadata."""
    sampled = attrs.get("sampled_at", {})
    ids = attrs.get("parameter_ids", {})
    selected = []
    for key, field in ELECTRICAL_FIELDS.items():
        name = field.attribute
        if name not in panel:
            continue
        stamp = panel["sampled_at_utc"]
        cloud = _gateway_parse_timestamp(sampled.get(key))
        if (
            name in attrs
            and cloud
            and datetime.fromisoformat(stamp) < cloud <= dt_util.utcnow()
        ):
            continue
        attrs[name] = panel[name]
        sampled[key] = stamp
        ids.pop(key, None)
        selected.append(key)
    if selected:
        attrs["local_electrical_fields"] = selected
        attrs["sampled_at"] = sampled
        if not ids:
            attrs.pop("parameter_ids", None)


class EnphaseInverterTelemetrySensor(InverterSensor):
    """Optional live parameter telemetry for one microinverter."""

    _attr_has_entity_name = True
    _unrecorded_attributes = frozenset(
        {"sampled_at", "parameter_ids", "sampled_at_utc", "panel_energy"}
    )
    _attr_translation_key = "inverter_telemetry"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_registry_enabled_default = False
    _attr_suggested_display_precision = 1

    def __init__(
        self,
        coord: EnphaseCoordinator,
        serial: str,
        *,
        enabled_default: bool = False,
    ) -> None:
        super().__init__(coord, "inverter_telemetry", "", type_key="microinverter")
        self._sn = str(serial)
        self._attr_unique_id = f"{DOMAIN}_inverter_{self._sn}_telemetry"
        self._attr_entity_registry_enabled_default = enabled_default
        self._attr_translation_placeholders = {"serial_number": self._sn}

    def _snapshot(self) -> dict[str, object]:
        payload = self._coord.inverter_data(self._sn)
        return payload if isinstance(payload, dict) else {}

    def _members(self) -> tuple[str, ...]:
        name = self._snapshot().get("array_name")
        if isinstance(name, str):
            return self._coord.inverter_array_members().get(name.strip(), (self._sn,))
        return (self._sn,)

    def _telemetry(self) -> dict[str, object]:
        telemetry = self._snapshot().get("telemetry")
        return dict(telemetry) if isinstance(telemetry, dict) else {}

    def _power_reading(self) -> InverterPower | None:
        return self._member_power((self._sn,))

    @property
    def available(self) -> bool:
        return self._power_available(has_telemetry=bool(self._telemetry()))

    @property
    def native_value(self) -> float | None:
        reading = self._power_reading()
        return reading.watts if reading else None

    @property
    def extra_state_attributes(self) -> Any:
        snapshot = self._snapshot()
        telemetry = self._telemetry()
        attrs: dict[str, object] = {}
        attribute_names = {
            **{key: field.attribute for key, field in ELECTRICAL_FIELDS.items()},
            "ac_current": "ac_current_a",
            "signal_strength": "signal_strength",
            "firmware": "firmware",
        }
        reading = self._power_reading()
        if reading and reading.watts is not None:
            attrs["power_w"] = reading.watts
        for key, attribute_name in attribute_names.items():
            value = telemetry.get(key)
            if value is not None:
                attrs[attribute_name] = value
        for key in ("sampled_at", "parameter_ids"):
            value = telemetry.get(key)
            if isinstance(value, dict) and value:
                attrs[key] = dict(value)
        if local := self._local_power_attributes(reading):
            attrs.update(local)
            attrs["sampled_at"] = {
                **dict(cast(dict[str, object], attrs.get("sampled_at", {}))),
                "power": local["sampled_at_utc"],
            }
        if details := self._panel_display().attributes:
            panel = details["panels"][self._sn]
            _apply_panel_readings(attrs, panel)
            attrs["panel_energy"] = {
                "source": details["source"],
                **panel,
            }
        if snapshot.get("fw1") is not None:
            attrs["firmware_primary"] = snapshot["fw1"]
        if snapshot.get("fw2") is not None:
            attrs["firmware_secondary"] = snapshot["fw2"]
        if snapshot.get("rssi") is not None and "signal_strength" not in attrs:
            attrs["signal_strength"] = snapshot["rssi"]
        return attrs

    @property
    def device_info(self) -> Any:
        return _microinverter_device_info(self._coord)


class EnphaseInverterLifetimeEnergySensor(_SiteBaseEntity, RestoreSensor):  # type: ignore[misc]
    """Lifetime production for one inverter under the shared microinverter device."""

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_suggested_display_precision = 2
    _attr_translation_key = "inverter_lifetime_energy"
    _unrecorded_attributes = frozenset(
        {"last_verified_utc", "status", "status_text", "rssi"}
    )

    def __init__(
        self,
        coord: EnphaseCoordinator,
        serial: str,
        *,
        enabled_default: bool = True,
    ) -> None:
        super().__init__(coord, "inverter_lifetime_energy", "", type_key=None)
        self._sn = str(serial)
        self._attr_translation_placeholders = {"serial": self._sn}
        self._attr_unique_id = f"{DOMAIN}_inverter_{self._sn}_lifetime_energy"
        self._attr_entity_registry_enabled_default = enabled_default
        self._last_good_native_value: float | None = None
        self._snapshot_cache_sources: tuple[object, object] | None = None
        self._snapshot_cache: dict[str, object] | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # Legacy builds briefly published MWh. Force canonical unit for this sensor.
        self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
        last = await self.async_get_last_sensor_data()
        if last is None:
            return
        try:
            restored = (
                float(last.native_value) if last.native_value is not None else None
            )
        except Exception:  # noqa: BLE001
            restored = None
        if restored is not None and restored >= 0:
            restored_unit = getattr(last, "native_unit_of_measurement", None)
            unit_text = ""
            if restored_unit is not None:
                try:
                    unit_text = str(restored_unit).strip().lower()
                except Exception:  # noqa: BLE001
                    unit_text = ""
            if unit_text == "mwh":
                restored *= 1000.0
            elif unit_text == "wh":
                restored /= 1000.0
            if not math.isfinite(restored) or restored < 0:
                return
            restored = round(restored, 2)
            self._last_good_native_value = restored
            self._attr_native_value = restored
            self._coord.restore_inverter_floor(self._sn, restored)
            self._snapshot_cache_sources = None

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Keep the restored floor and expiry timer across a rename."""
        super().async_entity_id_changed(old_entity_id)

    def _snapshot(self) -> dict[str, object] | None:
        coordinator_data = getattr(self._coord, "data", None)
        inverter_data = getattr(self._coord, "_inverter_data", None)
        cacheable = coordinator_data is not None or inverter_data is not None
        sources = self._snapshot_cache_sources
        if (
            cacheable
            and sources is not None
            and coordinator_data is sources[0]
            and inverter_data is sources[1]
        ):
            return self._snapshot_cache
        getter = getattr(self._coord, "inverter_data", None)
        if not callable(getter):
            return None
        data = getter(self._sn)
        if isinstance(data, dict):
            if cacheable:
                self._snapshot_cache_sources = (coordinator_data, inverter_data)
                self._snapshot_cache = data
            return data
        if cacheable:
            self._snapshot_cache_sources = (coordinator_data, inverter_data)
            self._snapshot_cache = None
        return None

    def _verified_snapshot(self) -> dict[str, object]:
        """A lower live counter cannot verify a legacy restored kWh floor."""
        data = self._snapshot() or {}
        raw = data.get("lifetime_production_wh")
        if self._last_good_native_value is not None and not inverter_meets_floor(
            raw, self._last_good_native_value
        ):
            return {}
        return data

    def _freshness_deadline(self) -> datetime | None:
        return inverter_deadline(self._verified_snapshot())

    @property
    def available(self) -> bool:
        return bool(
            super().available
            and self._snapshot() is not None
            and self.native_value is not None
        )

    @property
    def native_value(self) -> Any:
        data = self._snapshot()
        if not isinstance(data, dict):
            return self._last_good_native_value
        raw_wh = data.get("lifetime_production_wh")
        try:
            value_wh = float(raw_wh) if raw_wh is not None else None  # type: ignore[arg-type]
        except (TypeError, ValueError):
            value_wh = None
        if self._last_good_native_value is not None and not math.isfinite(
            self._last_good_native_value
        ):
            self._last_good_native_value = None
        if value_wh is None or not math.isfinite(value_wh) or value_wh < 0:
            return self._last_good_native_value
        value_kwh = round(value_wh / 1000.0, 2)
        if (
            self._last_good_native_value is not None
            and value_kwh < self._last_good_native_value
        ):
            return self._last_good_native_value
        self._last_good_native_value = value_kwh
        return value_kwh

    @property
    def extra_state_attributes(self) -> Any:
        data = self._snapshot() or {}
        verified = self._verified_snapshot().get("production_verified_at")
        return {
            "last_verified_utc": (
                verified.isoformat() if isinstance(verified, datetime) else None
            ),
            "status": data.get("status"),
            "status_text": data.get("status_text"),
            "rssi": data.get("rssi"),
        }

    @property
    def device_info(self) -> Any:
        return _microinverter_device_info(self._coord)


def _microinverter_connectivity_state(snapshot: dict[str, object]) -> str | None:
    total = int(snapshot.get("total_inverters", 0) or 0)  # type: ignore[call-overload]
    reporting = int(snapshot.get("reporting_inverters", 0) or 0)  # type: ignore[call-overload]
    not_reporting = int(snapshot.get("not_reporting_inverters", 0) or 0)  # type: ignore[call-overload]
    unknown = int(snapshot.get("unknown_inverters", 0) or 0)  # type: ignore[call-overload]
    return inverter_connectivity(total, reporting, not_reporting, unknown)


def _microinverter_inventory_snapshot(
    coord: EnphaseCoordinator, *, diagnostic: bool = False
) -> dict[str, object]:
    summary_getter = getattr(coord, "microinverter_inventory_summary", None)
    if callable(summary_getter):
        try:
            snapshot = summary_getter()
        except Exception:  # noqa: BLE001
            snapshot = None
        if isinstance(snapshot, dict):
            local = display_sample(coord)
            return (
                local.summary(coord, snapshot, diagnostic=diagnostic)
                if local
                else snapshot
            )
    bucket = coord.inventory_view.type_bucket("microinverter") or {}
    members = bucket.get("devices")
    if isinstance(members, list):
        safe_members = [dict(item) for item in members if isinstance(item, dict)]
    else:
        safe_members = []

    status_counts_raw = bucket.get("status_counts")
    status_counts: dict[str, int] = {}
    has_status_counts = isinstance(status_counts_raw, dict)
    if isinstance(status_counts_raw, dict):
        for key in ("total", "normal", "warning", "error", "not_reporting", "unknown"):
            try:
                status_counts[key] = int(status_counts_raw.get(key, 0) or 0)
            except Exception:
                status_counts[key] = 0

    try:
        total_inverters = int(cast(Any, bucket.get("count", len(safe_members)) or 0))
    except Exception:
        total_inverters = len(safe_members)
    if status_counts.get("total", 0) > 0:
        total_inverters = max(total_inverters, int(status_counts.get("total", 0)))

    not_reporting = max(0, int(status_counts.get("not_reporting", 0)))
    unknown = max(0, int(status_counts.get("unknown", 0)))
    if not has_status_counts:
        unknown = total_inverters
    elif (
        total_inverters > 0
        and int(status_counts.get("total", 0) or 0) <= 0
        and max(
            0,
            int(status_counts.get("normal", 0) or 0)
            + int(status_counts.get("warning", 0) or 0)
            + int(status_counts.get("error", 0) or 0)
            + not_reporting
            + unknown,
        )
        == 0
    ):
        unknown = total_inverters
    known_status_total = not_reporting + unknown
    if known_status_total > total_inverters:
        overflow = known_status_total - total_inverters
        unknown = max(0, unknown - overflow)
    reporting = max(0, total_inverters - not_reporting - unknown)

    latest_reported = _gateway_parse_timestamp(
        bucket.get("latest_reported_utc")
        if bucket.get("latest_reported_utc") is not None
        else bucket.get("latest_reported")
    )
    latest_reported_device = (
        dict(cast(dict[str, Any], bucket.get("latest_reported_device")))
        if isinstance(bucket.get("latest_reported_device"), dict)
        else None
    )
    for member in safe_members:
        parsed_last = None
        for key in (
            "last_report",
            "last_reported",
            "last_reported_at",
            "last-report",
        ):
            parsed_last = _gateway_parse_timestamp(member.get(key))
            if parsed_last is not None:
                break
        if parsed_last is None:
            continue
        if latest_reported is None or parsed_last > latest_reported:
            latest_reported = parsed_last
            latest_reported_device = {
                "serial_number": _gateway_clean_text(member.get("serial_number")),
                "name": _gateway_clean_text(member.get("name")),
                "status": _gateway_clean_text(
                    member.get("statusText")
                    if member.get("statusText") is not None
                    else member.get("status")
                ),
            }

    snapshot: dict[str, object] = {  # type: ignore[no-redef]
        "total_inverters": total_inverters,
        "reporting_inverters": reporting,
        "not_reporting_inverters": not_reporting,
        "unknown_inverters": unknown,
        "status_counts": status_counts,
        "status_summary": bucket.get("status_summary"),
        "model_summary": bucket.get("model_summary"),
        "firmware_summary": bucket.get("firmware_summary"),
        "array_summary": bucket.get("array_summary"),
        "panel_info": (
            dict(cast(dict[str, Any], bucket.get("panel_info")))
            if isinstance(bucket.get("panel_info"), dict)
            else None
        ),
        "status_type_counts": (
            dict(cast(dict[str, Any], bucket.get("status_type_counts")))
            if isinstance(bucket.get("status_type_counts"), dict)
            else None
        ),
        "latest_reported": latest_reported,
        "latest_reported_utc": (
            latest_reported.isoformat() if latest_reported is not None else None
        ),
        "latest_reported_device": latest_reported_device,
        "production_start_date": bucket.get("production_start_date"),
        "production_end_date": bucket.get("production_end_date"),
    }
    connectivity_state = bucket.get("connectivity_state")
    if not isinstance(connectivity_state, str) or not connectivity_state.strip():
        connectivity_state = _microinverter_connectivity_state(snapshot)
    snapshot["connectivity_state"] = connectivity_state
    return snapshot  # type: ignore[no-any-return]


def _status_observed_at(
    coord: EnphaseCoordinator, snapshot: dict[str, object]
) -> datetime | None:
    """Partial status responses cannot renew the missing members' inventory flags."""
    if isinstance(observed := snapshot.get("local_status_at"), datetime):
        return observed
    status = coord.endpoint_family_last_success_utc("inverter_status")
    if snapshot.get("uses_inventory_status"):
        inventory = coord.endpoint_family_last_success_utc("inverter_inventory")
        if snapshot.get("inventory_status_only") or (
            inventory is not None and (status is None or inventory < status)
        ):
            return inventory
    return status


def _source_attributes(snapshot: dict[str, object]) -> dict[str, str]:
    return {"source": "local_gateway"} if "local_sample" in snapshot else {}


class _ReportingSensor(_LocalInverterSensor):
    """Extend current reporting evidence through the night and sunrise grace."""

    @property
    def available(self) -> bool:
        if super().available:
            return True
        snapshot = _microinverter_inventory_snapshot(self._coord)
        return "local_sample" in snapshot and not expired(
            self._reporting_deadline(snapshot)
        )

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Keep the sun subscription and expiry timer across a rename."""
        super().async_entity_id_changed(old_entity_id)

    def _freshness_deadline(self) -> datetime | None:
        snapshot = _microinverter_inventory_snapshot(self._coord)
        return self._reporting_deadline(snapshot)

    def _reporting_deadline(self, snapshot: dict[str, object]) -> datetime | None:
        stamp = snapshot.get("oldest_reporting", snapshot.get("latest_reported"))
        status = _status_observed_at(self._coord, snapshot)
        if "local_sample" in snapshot:
            return deadline(stamp, status)
        if snapshot.get("reporting_inverters") == 0:
            # An explicit zero is verified by status, not a historical report.
            return deadline(status)
        if isinstance(stamp, datetime):
            until = inverter_report_deadline(self._coord, stamp)
        else:
            stamp = status
            if not isinstance(stamp, datetime):
                stamp = self._source_first_observed
            until = stamp + timedelta(seconds=CLOUD_TELEMETRY_STALE_AFTER_S)
        # A power report does not verify the cached status of the fleet.
        status_until = deadline(status)
        if status_until is not None and status_until < until:
            until = status_until
        sun = self._coord.hass.states.get("sun.sun")
        if sun is None or sun.state not in ("above_horizon", "below_horizon"):
            return until
        transition = cast(datetime, sun.last_changed)
        if sun.state == "below_horizon":
            return None if until > transition else until
        # A report valid at sunset can span the night. A read of this
        # property must never change which observations qualify.
        if until <= (self._previous_sunset or transition):
            return until
        return max(until, transition + timedelta(seconds=CLOUD_TELEMETRY_STALE_AFTER_S))

    def _reporting_count(self, snapshot: dict[str, object]) -> object:
        if not snapshot.get("total_inverters") or snapshot.get("unknown_inverters"):
            return None
        count = snapshot.get("reporting_inverters")
        if count == 0 and (
            not snapshot.get("all_offline_confirmed")
            or _status_observed_at(self._coord, snapshot) is None
        ):
            return None
        return count


class EnphaseMicroinverterConnectivityStatusSensor(_ReportingSensor):
    def _freshness_deadline(self) -> datetime | None:
        snapshot = _microinverter_inventory_snapshot(self._coord)
        if snapshot.get("connectivity_state") != "online":
            return None
        return self._reporting_deadline(snapshot)

    def _freshness_schedule(self) -> tuple[datetime | None, object]:
        # Degraded and offline remain diagnostic while the count expires.
        until = self._reporting_deadline(_microinverter_inventory_snapshot(self._coord))
        return until, until

    _attr_translation_key = "microinverter_connectivity_status"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = True

    def __init__(self, coord: EnphaseCoordinator) -> None:
        super().__init__(
            coord,
            "microinverter_connectivity_status",
            "Microinverter Connectivity Status",
            type_key="microinverter",
        )

    @property
    def available(self) -> bool:
        if not bool(getattr(self._coord, "include_inverters", True)):
            return False
        if not super().available:
            return False
        snapshot = _microinverter_inventory_snapshot(self._coord)
        if int(snapshot.get("total_inverters", 0) or 0) > 0:  # type: ignore[call-overload]
            return True
        return not bool(getattr(self._coord, "_devices_inventory_ready", False))

    @property
    def native_value(self) -> Any:
        return _title_case_status(
            _microinverter_inventory_snapshot(self._coord).get("connectivity_state"),
            getattr(self, "hass", None) or self._coord.hass,
        )

    @property
    def extra_state_attributes(self) -> Any:
        snapshot = _microinverter_inventory_snapshot(self._coord)
        return {
            **_source_attributes(snapshot),
            **inverter_telemetry_status_attributes(self._coord),
            "total_inverters": snapshot.get("total_inverters"),
            "reporting_inverters": (
                None
                if expired(self._reporting_deadline(snapshot))
                else self._reporting_count(snapshot)
            ),
            "not_reporting_inverters": snapshot.get("not_reporting_inverters"),
            "unknown_inverters": snapshot.get("unknown_inverters"),
            "status_counts": snapshot.get("status_counts"),
            "status_summary": snapshot.get("status_summary"),
        }


class EnphaseMicroinverterReportingCountSensor(_ReportingSensor):
    _attr_translation_key = "microinverter_reporting_count"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_registry_enabled_default = True
    _unrecorded_attributes = _SiteBaseEntity._unrecorded_attributes.union(
        {
            "devices",
            "model_counts",
            "firmware_counts",
            "array_counts",
            "panel_info",
            "status_type_counts",
        }
    )

    def __init__(self, coord: EnphaseCoordinator) -> None:
        super().__init__(
            coord,
            "microinverter_reporting_count",
            "Active Microinverters",
            type_key="microinverter",
        )

    @property
    def available(self) -> bool:
        if not bool(getattr(self._coord, "include_inverters", True)):
            return False
        if not super().available:
            return False
        return self.native_value is not None

    @property
    def native_value(self) -> Any:
        snapshot = _microinverter_inventory_snapshot(self._coord)
        return self._reporting_count(snapshot)

    @property
    def extra_state_attributes(self) -> Any:
        snapshot = _microinverter_inventory_snapshot(self._coord)
        bucket = self._coord.inventory_view.type_bucket("microinverter") or {}
        members = bucket.get("devices")
        safe_members = (
            [dict(item) for item in members if isinstance(item, dict)]
            if isinstance(members, list)
            else []
        )
        if isinstance(sample := snapshot.get("local_sample"), LocalInverters):
            for member in safe_members:
                member.update(sample.member_attributes(member))
        try:
            device_count = int(
                cast(
                    Any,
                    bucket.get("count", snapshot.get("total_inverters", 0)) or 0,
                )
            )
        except Exception:
            device_count = int(snapshot.get("total_inverters", 0) or 0)  # type: ignore[call-overload]
        type_label = bucket.get("type_label")
        if not isinstance(type_label, str) or not type_label.strip():
            candidate = self._coord.inventory_view.type_label("microinverter")
            if isinstance(candidate, str) and candidate.strip():
                type_label = candidate
            else:
                type_label = "Microinverters"
        return {
            **_source_attributes(snapshot),
            "type_key": bucket.get("type_key") or "microinverter",
            "type_label": type_label,
            "device_count": device_count,
            "devices": safe_members,
            "model_counts": (
                dict(cast(dict[str, Any], bucket.get("model_counts")))
                if isinstance(bucket.get("model_counts"), dict)
                else None
            ),
            "model_summary": snapshot.get("model_summary"),
            "firmware_counts": (
                dict(cast(dict[str, Any], bucket.get("firmware_counts")))
                if isinstance(bucket.get("firmware_counts"), dict)
                else None
            ),
            "firmware_summary": snapshot.get("firmware_summary"),
            "array_counts": (
                dict(cast(dict[str, Any], bucket.get("array_counts")))
                if isinstance(bucket.get("array_counts"), dict)
                else None
            ),
            "array_summary": snapshot.get("array_summary"),
            "panel_info": snapshot.get("panel_info"),
            "status_type_counts": snapshot.get("status_type_counts"),
            "production_start_date": snapshot.get("production_start_date"),
            "production_end_date": snapshot.get("production_end_date"),
        }


class EnphaseMicroinverterLastReportedSensor(_LocalInverterSensor, ReportDiagnostic):
    def _diagnostic_snapshot(self) -> dict[str, object]:
        return _microinverter_inventory_snapshot(self._coord, diagnostic=True)

    def _report_deadline(self) -> datetime | None:
        snapshot = self._diagnostic_snapshot()
        return deadline(
            snapshot.get("oldest_reporting"),
            snapshot.get("latest_reported"),
            _status_observed_at(self._coord, snapshot),
        )

    _attr_translation_key = "microinverter_last_reported"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _unrecorded_attributes = _SiteBaseEntity._unrecorded_attributes.union(
        {"latest_reported_device"}
    )

    def __init__(self, coord: EnphaseCoordinator) -> None:
        super().__init__(
            coord,
            "microinverter_last_reported",
            "Microinverter Last Reported",
            type_key="microinverter",
        )

    @property
    def available(self) -> bool:
        if not bool(getattr(self._coord, "include_inverters", True)):
            return False
        snapshot = self._diagnostic_snapshot()
        return ("local_sample" in snapshot or super().available) and snapshot.get(
            "latest_reported"
        ) is not None

    @property
    def native_value(self) -> Any:
        return self._diagnostic_snapshot().get("latest_reported")

    @property
    def extra_state_attributes(self) -> Any:
        snapshot = self._diagnostic_snapshot()
        return {
            **self.report_attributes(),
            **_source_attributes(snapshot),
            "latest_reported_device": snapshot.get("latest_reported_device"),
        }
