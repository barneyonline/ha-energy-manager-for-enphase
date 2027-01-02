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
from custom_components.enphase_ev.api_models import (
    LiveStatusFrame,
    LiveStatusPowerMatch,
)
from custom_components.enphase_ev.api_client.local_power import local_power_match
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
    coord._battery_aggregate_status = "normal"
    overall = sensor.EnphaseBatteryOverallStatusSensor(coord)
    entities = [charge, status, energy, last, power, health, cycles, overall]
    component = EntityComponent(logging.getLogger(__name__), "sensor", hass)
    component._platforms["sensor"].config_entry = config_entry
    for idx, entity in enumerate(entities):
        entity._attr_entity_registry_enabled_default = True
        entity.entity_id = f"sensor.gateway_battery_{idx}"
    await component.async_add_entities(entities)
    cache = BatteryInventory()
    assert cache.begin_refresh(frozenset(records), 1)
    stamp = int(now.timestamp())
    cache.accept(
        inventory(
            dict(
                report("a", stamp - 15),
                temperature=24,
                maxCellTemp=25,
                dc_switch_off=False,
                reported_enc_grid_state="grid-tied",
                admin_state_str="ENCHG_STATE_READY",
            ),
            report("b", stamp),
        )
    )
    cache.accept_status(
        {
            "inventory": {
                "serial_nums": {
                    "b": {"device_type": 13, "encharge_rated_power": 3840},
                    "a": {
                        "device_type": 13,
                        "encharge_rated_power": 3200,
                        "reported_grid_mode": "multimode-ongrid",
                    },
                    "c": {"device_type": 17},
                }
            }
        }
    )
    cache.accept_scheduler(
        {
            "Num_of_enc": 2,
            "Charge From Grid Allowed": True,
            "Force Discharge": False,
            "acb_current_mode": 0,
            "acb_debug_mode": -1,
        }
    )
    sample = cache.sample(
        measurements(28, 23), StoredEnergy(2.55, 2, datetime.now(UTC), 100)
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
    attrs = hass.states.get(status.entity_id).attributes
    assert attrs["temperature_c"] == 24 and attrs["max_cell_temperature_c"] == 25
    assert attrs["dc_switch_off"] is False and attrs["rated_power_w"] == 3200
    assert (
        attrs["grid_state"] == "grid-tied"
        and attrs["operating_mode"] == "multimode-ongrid"
    )
    assert attrs["admin_state"] == "ENCHG_STATE_READY"
    assert hass.states.get(overall.entity_id).attributes["local_gateway"] == {
        "rated_power_w": 7040,
        "state_of_health_pct": 100,
        "force_discharge": False,
        "charge_from_grid_allowed": True,
        "acb_current_mode": 0,
        "acb_debug_mode": -1,
    }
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
    assert "local_gateway" not in hass.states.get(overall.entity_id).attributes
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

    # A throttled cloud status read can leave the aggregate unset after startup.
    coord._battery_aggregate_status = None
    update(led=14)
    state = hass.states.get(overall.entity_id)
    assert state.state == "normal"
    assert state.attributes["source"] == "local_gateway"
    assert state.attributes["local_gateway"]["rated_power_w"] == 7040
    update(led=7)
    assert hass.states.get(overall.entity_id).state == "error"
    update(led=None)
    assert not overall.available
    update(reported_at=now - timedelta(minutes=31))
    assert not overall.available
    records["a"]["status_normalized"] = "warning"
    update(led=12)
    assert not overall.available
    records["a"].pop("status_normalized")
    coord._battery_aggregate_status = "warning"
    update(led=13)
    assert hass.states.get(overall.entity_id).state == "warning"
    assert "source" not in hass.states.get(overall.entity_id).attributes
    coord._battery_aggregate_status = "normal"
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
        "gateway",
        replace(
            frame,
            gateway_batteries=replace(
                sample, energy=replace(sample.energy, available_kwh=None)
            ),
        ),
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
    assert "temperature_c" not in status.extra_state_attributes


def test_enphase_optional_diagnostics_invalid():
    cache = BatteryInventory()
    cache.begin_refresh(frozenset({"a"}), 1)
    cache.accept(
        inventory(
            dict(
                report("a", int(time.time())),
                temperature=True,
                maxCellTemp=255,
                dc_switch_off=0,
                reported_enc_grid_state="ENCHG_STATE_READY",
                admin_state_str="grid-tied",
            )
        )
    )
    for items in [
        None,
        {"a": None},
        {"b": {"device_type": 13}},
        {
            "a": {
                "device_type": 13,
                "encharge_rated_power": True,
                "reported_grid_mode": "ENCHG_STATE_READY",
            }
        },
    ]:
        cache.accept_status({"inventory": {"serial_nums": items}})
    cache.accept_scheduler({"Num_of_enc": True, "Force Discharge": True})
    cache.accept_scheduler(
        {"Num_of_enc": 1, "acb_current_mode": True, "acb_debug_mode": 256}
    )
    sample = cache.sample(
        {"a": BatteryPower(1, 1)}, StoredEnergy(None, None, datetime.now(UTC))
    )
    assert not sample.diagnostics()
    assert not sample.members["a"].diagnostics.attributes()


async def test_enphase_local_power_match_fallback(coordinator_factory, freezer):
    from custom_components.enphase_ev.live_status import LiveStatusRuntime

    display = LiveStatusRuntime()
    display.configure_fields(frozenset({"battery_charge_pct"}))
    charge = sensor.EnphaseBatteryOverallChargeSensor(coordinator_factory())
    charge._live_status = display
    live = {
        "issupported": True,
        "status": False,
        "running_PCU_count": 0,
        "total_PCU_count": 12,
    }

    def parse(age=0, **changes):
        return local_power_match(
            {
                "meters": {
                    "last_update": time.time() - age,
                    "IQPM status": dict(live, **changes),
                }
            },
            5,
        )

    assert parse(10) is None and parse(-6) is None
    for bad in [
        {"issupported": False},
        {"status": 1},
        {"running_PCU_count": True},
        {"running_PCU_count": 13},
        {"total_PCU_count": 0},
        {"total_PCU_count": 2**32},
    ]:
        assert parse(**bad) is None
    match = parse()
    assert match == LiveStatusPowerMatch(False, 0, 12)
    frame = LiveStatusFrame(None, None, None, 0, 97, datetime.now(UTC))
    updates = []
    display.subscribe(
        "battery_overall_charge",
        lambda: updates.append(charge.extra_state_attributes),
        lambda: None,
    )
    display.set_local_power("A", frame)
    assert "power_match" not in updates[-1]
    display._sample = frame
    display._publish_mqtt_change()
    assert "power_match_source" not in updates[-1]
    display._sample = replace(frame, power_match=LiveStatusPowerMatch(True, 2, 12))
    display._publish_mqtt_change()
    assert updates[-1]["power_match_source"] == "mqtt_sample"
    assert {"power_match", "power_match_source"} <= charge._unrecorded_attributes
    assert updates[-1]["power_match"]["active_microinverters"] == 2
    display.set_local_power("A", replace(frame, power_match=match))
    assert updates[-1]["power_match"] == match.as_dict()
    assert "power_match_source" not in updates[-1]
    import asyncio

    loop = asyncio.get_running_loop()
    display.set_local_power("A", replace(frame, power_match=parse(9)))
    display._set_live_power_active(True)
    assert display._match_expiry.when() - loop.time() == pytest.approx(1, abs=0.1)
    assert display._local_expiry.when() - loop.time() == pytest.approx(10, abs=0.1)
    display._match_expiry.cancel()
    display._expire_local_match()
    assert updates[-1]["power_match_source"] == "mqtt_sample"
    assert display.snapshot.battery_w == 0
    display.set_local_power("A", replace(frame, power_match=match))
    with display.defer_removal_fallback():
        display._match_expiry.cancel()
        display._expire_local_match()
        assert display._deferred_fallback
    display.set_local_power("A", frame)
    display._clear_site_sample()
    assert "power_match" not in updates[-1]
    display.clear_local_power()


async def test_battery_diagnostic_history(
    hass, coordinator_factory, monkeypatch, freezer, config_entry
):
    from homeassistant.core import State
    from custom_components.enphase_ev import sensor_battery as sb

    now = dt_util.utcnow()
    coord = coordinator_factory()
    coord.last_success_utc = now
    coord._battery_storage_data = {"a": {"serial_number": "a"}}
    monkeypatch.setattr(sb, "_type_available", lambda *_: True)
    monkeypatch.setattr(
        "custom_components.enphase_ev.sensor_base.inventory_type_available",
        lambda *_: True,
    )
    health = sensor.EnphaseBatteryStorageHealthSensor(coord, "a")
    cycles = sensor.EnphaseBatteryStorageCycleCountSensor(coord, "a")
    component = EntityComponent(logging.getLogger(__name__), "sensor", hass)
    component._platforms["sensor"].config_entry = config_entry
    health.entity_id = "sensor.test_health"
    cycles.entity_id = "sensor.test_cycles"
    await component.async_add_entities([health, cycles])
    for entity, value in ((health, "98.5"), (cycles, "291")):
        assert hass.states.get(entity.entity_id).state == "unavailable"

        def row(state, age=1, **attrs):
            when = now - timedelta(days=age)
            return State(
                entity.entity_id, state, attrs, last_updated=when, last_changed=when
            )

        rows = [
            row("85", 8),
            row("90", 4),
            row(value),
            row("unavailable", 0),
            row("99", 0, source="recorder"),
            row("-1", 0),
            row("nan", 0),
            row("101" if entity is health else "1.2", 0),
        ]
        entity._restore_diagnostic(rows, now - timedelta(days=3))
        assert entity.available
        entity.async_write_ha_state()
        restored = hass.states.get(entity.entity_id)
        assert restored.state == "unknown"
        assert restored.attributes["state_class"] == "measurement"
        assert restored.attributes["recorded_value"] == float(value)
        assert entity.extra_state_attributes["source"] == "recorder"
        assert (
            entity.extra_state_attributes["recorded_at_utc"]
            == (now - timedelta(days=1)).isoformat()
        )
    coord._battery_storage_data = {"a": {"soh": 97, "cycle_count": 292}}
    for entity, expected in ((health, 97), (cycles, 292)):
        entity.async_write_ha_state()
        live = hass.states.get(entity.entity_id)
        assert float(live.state) == expected
        assert live.attributes["state_class"] == "measurement"
        assert "recorded_value" not in live.attributes
        assert "recorded_at_utc" not in live.attributes
    assert "source" not in cycles.extra_state_attributes
    coord._battery_storage_data = {"a": {"serial_number": "a"}}
    freezer.move_to(now + timedelta(days=7))
    assert not cycles.available and not health.available
    for entity in (health, cycles):
        entity.async_write_ha_state()
        expired = hass.states.get(entity.entity_id)
        assert expired.state == "unavailable"
        assert expired.attributes["state_class"] == "measurement"
        await component.async_remove_entity(entity.entity_id)


async def test_diagnostic_recorder_startup(hass, coordinator_factory, monkeypatch):
    from unittest.mock import AsyncMock, Mock
    from homeassistant.components import recorder
    from custom_components.enphase_ev import sensor_battery as sb

    coord = coordinator_factory()
    coord._battery_storage_data = {"a": {"serial_number": "a"}}
    entity = sensor.EnphaseBatteryStorageHealthSensor(coord, "a")
    entity.hass = hass
    entity.entity_id = "sensor.test_history"
    monkeypatch.setattr(sb.LocalBatterySensor, "async_added_to_hass", AsyncMock())
    monkeypatch.setattr(
        type(entity), "registry_entry", Mock(created_at=dt_util.utcnow())
    )
    monkeypatch.setattr(hass.config, "components", {"recorder"})
    executor = AsyncMock(side_effect=[RuntimeError, {}])
    monkeypatch.setattr(
        recorder, "get_instance", lambda _: Mock(async_add_executor_job=executor)
    )
    for _ in range(2):
        await entity.async_added_to_hass()
        assert entity.native_value is None
    assert executor.await_count == 2
