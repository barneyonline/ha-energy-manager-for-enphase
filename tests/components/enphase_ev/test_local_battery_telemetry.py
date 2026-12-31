"""Read-only IQ Battery gateway overlays on existing sensor entities."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
import logging
import time

import pytest
from pytest_homeassistant.common import async_fire_time_changed
from homeassistant.helpers.entity_component import EntityComponent
from homeassistant.util import dt as dt_util

from custom_components.enphase_ev import sensor
from custom_components.enphase_ev.api_models import LiveStatusFrame
from custom_components.enphase_ev.local_battery_telemetry import (
    BatteryInventory,
    BatteryPower,
    StoredEnergy,
    stored_energy_kwh,
)


def report(serial, stamp, led=12):
    return dict(
        serial_num=serial, communicating=True, last_rpt_date=stamp, led_status=led
    )


def inventory(*members):
    return [
        dict(type="ENPOWER", devices=[]),
        dict(type="ENCHARGE", devices=list(members)),
    ]


def measurements(a, b):
    return {"b": BatteryPower(-364000, b), "a": BatteryPower(-358000, a)}


def test_inventory_validation():
    cache = BatteryInventory()
    assert not cache.begin_refresh(frozenset(), 1)
    roster = frozenset({"a", "b"})
    assert cache.begin_refresh(roster, 1)
    now = int(time.time())
    a, b = report("a", now), report("b", now)
    for bad in (
        None,
        [],
        inventory(a),
        inventory(a, a),
        inventory(a, dict(b, communicating=False)),
        inventory(a, dict(b, last_rpt_date=True)),
        inventory(a, report("b", now + 50)),
        inventory(a, report("b", 0)),
        inventory(a, b) * 2,
    ):
        with pytest.raises(ValueError):
            cache.accept(bad)
    assert (
        cache.sample(measurements(28, 23), StoredEnergy(2.55, None, datetime.now(UTC)))
        is None
    )
    cache.accept(inventory(a, report("b", now, None)))
    assert not cache.begin_refresh(roster, 1)
    assert cache.sample({}, StoredEnergy(None, None, datetime.now(UTC))) is None
    sample = cache.sample(
        measurements(True, 101), StoredEnergy(None, None, datetime.now(UTC))
    )
    assert sample.members["a"].charge_pct is None
    assert sample.members["b"].charge_pct is None
    assert sample.members["b"].led is None
    assert cache.begin_refresh(roster, 31)
    assert (
        cache.sample(measurements(28, 23), StoredEnergy(2.55, None, datetime.now(UTC)))
        is None
    )
    assert (
        stored_energy_kwh({"Max_energy": 10000, "ENC_agg_avail_energy": 2550}) == 2.55
    )
    assert stored_energy_kwh({"Max_energy": 10000, "ENC_agg_avail_energy": 0}) == 0
    for bad in (-1, True, None, 10001):
        assert (
            stored_energy_kwh({"Max_energy": 10000, "ENC_agg_avail_energy": bad})
            is None
        )
    assert stored_energy_kwh({"Max_energy": 0, "ENC_agg_avail_energy": 0}) is None


async def test_local_battery_display(
    hass,
    config_entry,
    coordinator_factory,
    bind_loaded_enphase_entry,
    monkeypatch,
    freezer,
):
    now = dt_util.utcnow().replace(microsecond=0)
    coord = coordinator_factory()
    coord.update_interval = None
    coord.last_success_utc = now
    bind_loaded_enphase_entry(coord)
    coord.config_entry = config_entry
    coord.note_endpoint_family_success("battery_status")
    display = coord.live_status_runtime
    records = {
        k: dict(
            serial_number=k,
            current_charge_pct=29,
            led_status=13,
            last_report=int(now.timestamp()) - 400,
            soh=99,
            cycle_count=290,
        )
        for k in ("a", "b")
    }
    coord._battery_storage_data = records
    coord._battery_storage_order = list(records)
    coord._battery_aggregate_status_details = {
        "site_available_energy_kwh": 2.6,
        "site_available_power_kw": 7.68,
    }
    monkeypatch.setattr(coord, "battery_storage", records.get)
    monkeypatch.setattr(
        "custom_components.enphase_ev.sensor_battery._type_available", lambda *_: True
    )
    monkeypatch.setattr(
        "custom_components.enphase_ev.sensor_base.inventory_type_available",
        lambda *_: True,
    )
    charge = sensor.EnphaseBatteryStorageChargeSensor(coord, "a")
    status = sensor.EnphaseBatteryStorageStatusSensor(coord, "a")
    energy = sensor.EnphaseBatteryAvailableEnergySensor(coord)
    last = sensor.EnphaseBatteryLastReportedSensor(coord)
    power = sensor.EnphaseBatteryAvailablePowerSensor(coord)
    health = sensor.EnphaseBatteryStorageHealthSensor(coord, "a")
    cycles = sensor.EnphaseBatteryStorageCycleCountSensor(coord, "a")
    entities = [charge, status, energy, last, power, health, cycles]
    component = EntityComponent(logging.getLogger(__name__), "sensor", hass)
    component._platforms["sensor"].config_entry = config_entry
    for idx, entity in enumerate(entities):
        entity._attr_entity_registry_enabled_default = True
        entity.entity_id = f"sensor.gateway_battery_{idx}"
    await component.async_add_entities(entities)
    cache = BatteryInventory()
    assert cache.begin_refresh(frozenset(records), 1)
    stamp = int(now.timestamp())
    cache.accept(inventory(report("a", stamp - 15), report("b", stamp)))
    sample = cache.sample(
        measurements(28, 23), StoredEnergy(2.55, 2, datetime.now(UTC))
    )
    frame = LiveStatusFrame(
        1000, 278, 0, -722, 25, datetime.now(UTC), gateway_batteries=sample
    )
    assert "gateway_batteries" not in frame.as_dict()
    display.set_local_power("gateway", frame)
    display.set_local_power("gateway", replace(frame))
    for entity in entities[:4]:
        assert entity.available
        assert hass.states.get(entity.entity_id).attributes["source"] == "local_gateway"
    assert charge.native_value == 28
    assert status.native_value == "charging"
    assert energy.native_value == 2.55
    assert (
        hass.states.get(energy.entity_id).attributes["backup_reserved_energy_kwh"] == 2
    )
    older_b = replace(sample.members["b"], reported_at=now - timedelta(minutes=31))
    display.set_local_power(
        "gateway",
        replace(
            frame,
            gateway_batteries=replace(sample, members={**sample.members, "b": older_b}),
        ),
    )
    assert charge.native_value == 28
    assert energy.native_value == 2.6
    display.set_local_power("gateway", frame)
    assert last.native_value == now
    assert last.extra_state_attributes["latest_reported_device"]["serial_number"] == "b"
    assert power.native_value == 7.68
    assert health.native_value == 99
    assert cycles.native_value == 290

    def update(**changes):
        modified = replace(
            sample,
            members={**sample.members, "a": replace(sample.members["a"], **changes)},
        )
        display.set_local_power("gateway", replace(frame, gateway_batteries=modified))

    update(watts=100, reported_at=now + timedelta(seconds=1))
    assert (
        last.extra_state_attributes["latest_reported_device"]["status"] == "discharging"
    )
    assert status.native_value == "discharging"
    update(watts=0, led=14)
    assert status.native_value == "idle"
    update(led=7)
    assert hass.states.get(status.entity_id).state == "error"
    update(led=None, charge_pct=None)
    assert status.native_value == "discharging"
    assert charge.native_value == 29
    # A fresh cloud fault remains visible even with an old device timestamp.
    coord._endpoint_family_health["battery_status"].last_success_utc = now - timedelta(
        minutes=29, seconds=58
    )
    records["a"].update(led_status=7, last_report=stamp - 31 * 60)
    update(watts=-100, reported_at=now + timedelta(seconds=1))
    assert last.extra_state_attributes["latest_reported_device"]["status"] == "error"
    assert hass.states.get(status.entity_id).state == "error"
    valid_until = last.extra_state_attributes["valid_until_utc"]
    freezer.move_to(now + timedelta(seconds=2))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    attrs = hass.states.get(last.entity_id).attributes
    assert attrs["latest_reported_device"]["status"] == "charging"
    assert attrs["valid_until_utc"] == valid_until
    assert hass.states.get(status.entity_id).state == "charging"
    coord.note_endpoint_family_success("battery_status")
    records["a"].update(led_status=None, status_normalized="error", statusText="Error")
    update(watts=-150, reported_at=now + timedelta(seconds=1))
    assert last.extra_state_attributes["latest_reported_device"]["status"] == "error"
    assert hass.states.get(status.entity_id).state == "error"
    display.clear_local_power()
    assert hass.states.get(status.entity_id).state == "error"
    records["a"].update(led_status=13, status_normalized=None, statusText=None)
    update(watts=-100)
    records["a"]["last_report"] = stamp
    assert charge.native_value == 29
    records["a"]["last_report"] = stamp - 400
    coord._battery_storage_order = ["a"]
    assert charge.native_value == 29
    coord._battery_storage_order = list(records)
    update(reported_at=now - timedelta(minutes=31))
    assert energy.native_value == 2.6
    display.set_local_power(
        "gateway", replace(frame, gateway_batteries=replace(sample, energy_kwh=None))
    )
    assert energy.native_value == 2.6
    display.clear_local_power()
    assert charge.native_value == 29
    assert status.native_value == "discharging"
    assert last.native_value == now - timedelta(seconds=400)
    assert "source" not in hass.states.get(charge.entity_id).attributes
    for entity in entities:
        await component.async_remove_entity(entity.entity_id)
    assert not display._energy_listeners
