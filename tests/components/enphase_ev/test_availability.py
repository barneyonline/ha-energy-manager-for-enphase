"""Source expiry, retained observations and independent recovery."""

from datetime import timedelta
from unittest.mock import Mock

from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.enphase_ev.const import EVSE_STATUS_VALID_UNTIL
from custom_components.enphase_ev.binary_sensor import HeatPumpSgReadyActiveBinarySensor
from custom_components.enphase_ev.sensor import (
    EnphaseBatteryLastReportedSensor,
    EnphaseBatteryOverallChargeSensor,
    EnphaseBatteryStorageChargeSensor,
    EnphaseBatteryStorageStatusSensor,
)
from custom_components.enphase_ev.sensor_inverter import (
    EnphaseMicroinverterConnectivityStatusSensor,
    EnphaseMicroinverterLastReportedSensor,
)
from custom_components.enphase_ev.sensor_site_energy import EnphaseSiteEnergySensor


async def test_battery_refresh_does_not_renew_old_samples(
    coordinator_factory, monkeypatch
):
    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    coord = coordinator_factory()
    coord.last_update_success = True
    old = now - timedelta(hours=14)
    first = {"last_report": old.isoformat(), "current_charge_pct": 20, "led_status": 14}
    second = {"last_report": now.isoformat(), "current_charge_pct": 21}
    coord._battery_storage_data = {"A": first, "B": second}
    coord._battery_status_payload = {"storages": [first, second]}
    coord._battery_aggregate_charge_pct = 20.5
    coord.note_endpoint_family_success("battery_status")
    charge = EnphaseBatteryOverallChargeSensor(coord)
    last = EnphaseBatteryLastReportedSensor(coord)
    assert not EnphaseBatteryStorageChargeSensor(coord, "A").available
    assert not EnphaseBatteryStorageStatusSensor(coord, "A").available
    assert EnphaseBatteryStorageChargeSensor(coord, "B").available
    assert not charge.available
    assert last.available and last.native_value == now
    assert last.extra_state_attributes["data_status"] == "stale"
    first["last_report"] = now.isoformat()
    assert charge.available
    assert last.extra_state_attributes["data_status"] == "current"
    assert last._freshness_schedule()[0] == now + timedelta(minutes=30)
    now += timedelta(minutes=30)
    assert not charge.available
    assert last.available
    first.clear()
    first["serial_number"] = "A"
    coord.note_endpoint_family_success("battery_status")
    assert not EnphaseBatteryStorageChargeSensor(coord, "A").available
    assert not EnphaseBatteryStorageStatusSensor(coord, "A").available


async def test_solar_reporting_grace_and_recovery(coordinator_factory, hass, freezer):
    coord = coordinator_factory()
    coord.last_update_success = True
    coord.include_inverters = True
    coord.async_add_listener = Mock(return_value=Mock())
    coord.inventory_view.has_type_for_entities = lambda _: True
    hass.states.async_set("sun.sun", "below_horizon")
    now = dt_util.utcnow()
    old = now - timedelta(minutes=10)
    summary = {
        "total_inverters": 1,
        "connectivity_state": "online",
        "latest_reported": old,
    }
    coord.microinverter_inventory_summary = lambda: summary
    entity = EnphaseMicroinverterConnectivityStatusSensor(coord)
    entity.hass = hass
    entity.entity_id = "sensor.solar_reporting"
    entity.async_write_ha_state = Mock()
    cleanup = []
    entity.async_on_remove = cleanup.append
    await entity.async_added_to_hass()
    assert entity.available
    freezer.tick(timedelta(hours=10))
    hass.states.async_set("sun.sun", "above_horizon")
    await hass.async_block_till_done()
    assert entity.available
    hass.states.async_set("sun.sun", "above_horizon", {"elevation": 1})
    await hass.async_block_till_done()
    assert entity.available
    freezer.tick(timedelta(minutes=31))
    now = dt_util.utcnow()
    async_fire_time_changed(hass, now)
    await hass.async_block_till_done()
    assert not entity.available
    summary["latest_reported"] = now
    entity._handle_coordinator_update()
    assert entity.available
    for remove in cleanup:
        remove()
    await entity.async_will_remove_from_hass()


async def test_source_expiry_without_polling(coordinator_factory, hass, monkeypatch):
    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    coord = coordinator_factory(
        data={"A": {EVSE_STATUS_VALID_UNTIL: now + timedelta(seconds=60)}}
    )
    coord.last_update_success = True
    coord.note_endpoint_family_success("battery_settings")
    coord.note_endpoint_family_success("battery_schedules")
    assert not coord.battery_schedule_read_failed
    assert coord.evse_core_read_status_available_for("A")
    coord.publish_runtime_state_update = Mock()
    schedule = Mock(return_value=Mock())
    monkeypatch.setattr(
        "custom_components.enphase_ev.coordinator.async_call_later", schedule
    )
    coord._schedule_source_expiry()
    coord._schedule_source_expiry()
    assert schedule.call_args.args[1] == 1800
    now += timedelta(minutes=30)
    schedule.call_args.args[2](now)
    coord.publish_runtime_state_update.assert_called_once_with("source_expiry")
    assert coord.battery_settings_read_failed
    assert not coord.evse_control_status_available_for("A")
    assert not coord.evse_core_read_status_available_for("A")
    coord.note_endpoint_family_success("battery_settings")
    assert coord.battery_schedule_read_failed
    coord.note_endpoint_family_success("battery_schedules")
    assert not coord.battery_schedule_read_failed
    coord._schedule_source_expiry()
    coord._stop_runtime_publication()
    assert coord._cancel_source_expiry is None


def test_unchanged_site_total_recovers_only_on_new_report(coordinator_factory):
    coord = coordinator_factory()
    coord.last_update_success = True
    now = dt_util.utcnow()
    flow = {"last_report_date": now - timedelta(hours=2), "value_kwh": 123}
    coord.energy.site_energy = {"grid_import": flow}
    sensor = EnphaseSiteEnergySensor(coord, "grid_import", "grid_import", "Grid import")
    sensor._process_energy_report()
    assert not sensor.available
    assert sensor.native_value == 123
    flow["last_report_date"] = now
    assert not sensor.available  # Reading availability cannot accept a report.
    sensor._process_energy_report()
    assert sensor.available and sensor.native_value == 123


def _active_heatpump(coord, monkeypatch):
    coord.inventory_view.has_type_for_entities = lambda _: True
    coord._heatpump_runtime_device_uid = lambda: "pump"
    now = dt_util.utcnow()
    monkeypatch.setattr(type(coord), "heatpump_runtime_state_last_success_utc", now)
    active = HeatPumpSgReadyActiveBinarySensor(coord)
    active._snapshot = lambda: {"sg_ready_active": True}
    return active


def test_heatpump_binary_state_expires_with_runtime(coordinator_factory, monkeypatch):
    coord = coordinator_factory()
    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    active = _active_heatpump(coord, monkeypatch)
    assert active.available and active.is_on
    active._snapshot = lambda: {"sg_ready_mode_raw": "unrecognized"}
    assert active.available and active.is_on is None
    now += timedelta(seconds=90)
    assert not active.available


async def test_same_heatpump_state_recovers_after_timer(
    hass, config_entry, coordinator_factory, monkeypatch
):
    import logging
    from homeassistant.helpers.entity_component import EntityComponent

    from homeassistant.helpers.event import async_call_later

    monkeypatch.setattr(
        "custom_components.enphase_ev.coordinator.async_call_later", async_call_later
    )
    coord = coordinator_factory(serials=[])
    coord.update_interval = None
    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    active = _active_heatpump(coord, monkeypatch)
    active.entity_id = "binary_sensor.heatpump_deadline"
    component = EntityComponent(logging.getLogger(__name__), "binary_sensor", hass)
    component._platforms["binary_sensor"].config_entry = config_entry
    await component.async_add_entities([active])
    try:
        coord.publish_enrichment({})
        assert hass.states.get(active.entity_id).state == "on"
        now += timedelta(seconds=91)
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()
        assert hass.states.get(active.entity_id).state == "unavailable"
        monkeypatch.setattr(type(coord), "heatpump_runtime_state_last_success_utc", now)
        coord.publish_enrichment({}, only_when_changed=True)
        assert hass.states.get(active.entity_id).state == "on"
    finally:
        coord._stop_runtime_publication()
        await component.async_remove_entity(active.entity_id)


def test_daily_expiry_across_dst_and_independent_split(coordinator_factory, freezer):
    from custom_components.enphase_ev.sensor_heatpump import (
        EnphaseHeatPumpDailyEnergySensor,
        EnphaseHeatPumpDailyGridEnergySensor,
    )

    coord = coordinator_factory()
    freezer.move_to("2026-10-04T12:55:00Z")
    coord._heatpump_daily_consumption = {
        "day_key": "2026-10-04",
        "timezone": "Australia/Melbourne",
        "daily_energy_wh": 150,
        "daily_grid_wh": 10,
    }
    coord._heatpump_daily_consumption_last_success_utc = dt_util.utcnow()
    coord._heatpump_daily_split_last_success_utc = dt_util.utcnow() - timedelta(
        minutes=15
    )
    total = EnphaseHeatPumpDailyEnergySensor(coord)
    grid = EnphaseHeatPumpDailyGridEnergySensor(coord)
    assert total.available and not grid.available
    freezer.tick(timedelta(minutes=5))
    assert not total.available


def test_gateway_profile_does_not_refresh_battery_permissions(
    coordinator_factory, freezer
):
    from types import SimpleNamespace
    from custom_components.enphase_ev.sensor import EnphaseBatteryModeSensor

    coord = coordinator_factory()
    coord.battery_runtime.parse_battery_settings_payload(
        {"batteryGridMode": "ImportExport"}
    )
    mode = EnphaseBatteryModeSensor(coord)
    assert mode.available and mode.native_value == "Import and Export"
    freezer.tick(timedelta(minutes=31))
    coord.note_endpoint_family_success("battery_status")
    mode._live_status = SimpleNamespace(
        mode_snapshot=SimpleNamespace(gateway_battery_mode="cost_savings")
    )
    assert not mode.available
    coord.battery_runtime.parse_battery_settings_payload(
        {"batteryGridMode": "ImportExport"}
    )
    assert mode.available


def test_undated_gateway_online_expires(coordinator_factory, monkeypatch):
    from custom_components.enphase_ev import sensor_gateway

    coord = coordinator_factory()
    coord.inventory_view.has_type_for_entities = lambda _: True
    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    snapshot = {"total_devices": 1, "connected_devices": 1}
    monkeypatch.setattr(
        sensor_gateway, "_gateway_inventory_snapshot", lambda _: snapshot
    )
    entity = sensor_gateway.EnphaseGatewayConnectivityStatusSensor(coord)
    assert entity.available
    now += timedelta(minutes=30)
    assert not entity.available
    coord.note_endpoint_family_success("inventory_topology")
    assert entity.available


def test_partial_inverter_reporting_expires_independently(
    coordinator_factory, monkeypatch
):
    from custom_components.enphase_ev.sensor_inverter import (
        EnphaseMicroinverterReportingCountSensor,
    )

    coord = coordinator_factory(serials=[])
    coord.include_inverters = True
    coord.inventory_view.has_type_for_entities = lambda _: True
    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    coord.note_endpoint_family_success("inverter_status")
    summary = {
        "total_inverters": 3,
        "reporting_inverters": 2,
        "connectivity_state": "degraded",
        "latest_reported": now,
        "oldest_reporting": now - timedelta(hours=2),
    }
    coord.microinverter_inventory_summary = lambda: summary
    count = EnphaseMicroinverterReportingCountSensor(coord)
    status = EnphaseMicroinverterConnectivityStatusSensor(coord)
    assert status.available and not count.available
    assert status.extra_state_attributes["reporting_inverters"] is None
    summary["oldest_reporting"] = now
    assert status._freshness_schedule()[0] == now + timedelta(minutes=30)
    assert status.extra_state_attributes["reporting_inverters"] == 2
    summary["oldest_reporting"] = now - timedelta(hours=2)
    last = EnphaseMicroinverterLastReportedSensor(coord)
    assert (
        last.native_value == now
        and last.extra_state_attributes["data_status"] == "stale"
    )
    summary.update(oldest_reporting=now, connectivity_state="online")
    assert count.available and status.available
    now += timedelta(minutes=31)
    summary.update(oldest_reporting=now, latest_reported=now)
    assert not count.available and not status.available
    coord.note_endpoint_family_success("inverter_status")
    assert status.available and count.available


def test_connectivity_uses_only_contributing_devices(coordinator_factory, monkeypatch):
    from custom_components.enphase_ev.sensor_gateway import (
        EnphaseGatewayConnectivityStatusSensor,
    )
    from custom_components.enphase_ev.sensor_heatpump import (
        EnphaseHeatPumpConnectivityStatusSensor,
        EnphaseHeatPumpSgReadyGatewaySensor,
    )

    coord = coordinator_factory(serials=[])
    coord.inventory_view.has_type_for_entities = lambda _: True
    now = dt_util.utcnow()
    old = now - timedelta(hours=2)
    coord._type_device_buckets = {
        "envoy": {
            "devices": [
                {"connected": True, "last_report": stamp.isoformat()}
                for stamp in (now, old)
            ]
        },
        "heatpump": {
            "overall_status_text": "Online",
            "devices": [
                {
                    "device_type": "HEAT_PUMP",
                    "status": "Online",
                    "last_report": old.isoformat(),
                },
                {
                    "device_type": "SG_READY_GATEWAY",
                    "status": "Online",
                    "last_report": now.isoformat(),
                },
            ],
        },
    }
    assert coord.gateway_inventory_summary()["latest_reported"] == now
    from custom_components.enphase_ev.sensor_gateway import (
        EnphaseGatewayLastReportedSensor,
    )

    assert (
        EnphaseGatewayLastReportedSensor(coord).extra_state_attributes["data_status"]
        == "stale"
    )
    assert not EnphaseGatewayConnectivityStatusSensor(coord).available
    assert coord.heatpump_inventory_summary()["latest_reported"] == now
    assert not EnphaseHeatPumpConnectivityStatusSensor(coord).available
    gateway = EnphaseHeatPumpSgReadyGatewaySensor(coord)
    assert gateway.available
    monkeypatch.setattr(dt_util, "utcnow", lambda: now + timedelta(minutes=15))
    assert not gateway.available


def test_inverter_zero_needs_explicit_current_status(coordinator_factory, monkeypatch):
    from custom_components.enphase_ev.sensor_inverter import (
        EnphaseMicroinverterReportingCountSensor,
    )

    coord = coordinator_factory(serials=[])
    coord.include_inverters = True
    coord.inventory_view.has_type_for_entities = lambda _: True
    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    summary = {"total_inverters": 2, "reporting_inverters": 0, "unknown_inverters": 2}
    coord.microinverter_inventory_summary = lambda: summary
    count = EnphaseMicroinverterReportingCountSensor(coord)
    assert not count.available and count.native_value is None
    summary.update(
        all_offline_confirmed=True,
        unknown_inverters=0,
        not_reporting_inverters=2,
        latest_reported=now - timedelta(hours=19),
    )
    assert not count.available
    coord.note_endpoint_family_success("inverter_status")
    assert count.available and count.native_value == 0
    now += timedelta(minutes=30)
    assert not count.available


async def test_gateway_dashboard_report_cannot_renew_inventory_flag(
    coordinator_factory, freezer
):
    from unittest.mock import AsyncMock

    from custom_components.enphase_ev.sensor_gateway import (
        EnphaseGatewayConnectivityStatusSensor,
        EnphaseGatewayLastReportedSensor,
    )

    coord = coordinator_factory(serials=[])
    coord.last_update_success = True
    coord.inventory_view.has_type_for_entities = lambda _: True
    runtime = coord.inventory_runtime
    coord.client.devices_inventory = AsyncMock(
        return_value={
            "result": [
                {"type": "envoy", "devices": [{"status": "normal", "name": "GW"}]}
            ]
        }
    )
    await runtime._async_refresh_devices_inventory(force=True)
    online = EnphaseGatewayConnectivityStatusSensor(coord)
    assert online.available and online.native_value == "Online"
    freezer.tick(timedelta(minutes=31))
    now = dt_util.utcnow()
    coord.client.devices_tree = None
    coord.client.devices_details = AsyncMock(
        side_effect=lambda kind: (
            {"envoys": [{"status": "normal", "last_report": now.isoformat()}]}
            if kind == "envoys"
            else None
        )
    )
    await runtime._async_refresh_system_dashboard(force=True)
    last = EnphaseGatewayLastReportedSensor(coord)
    assert (
        last.native_value == now
        and last.extra_state_attributes["data_status"] == "stale"
    )
    assert not online.available
    await runtime._async_refresh_devices_inventory(force=True)
    assert online.available


def test_invalid_heatpump_report_utc_overflow():
    from custom_components.enphase_ev.availability import heatpump_runtime_last_reported

    assert (
        heatpump_runtime_last_reported({"last_report_at": "9999-12-31T23:59:59-01:00"})
        is None
    )


def test_mixed_inverter_flags_expire_with_older_status(
    coordinator_factory, monkeypatch
):
    from custom_components.enphase_ev.sensor_inverter import (
        EnphaseMicroinverterReportingCountSensor,
    )

    coord = coordinator_factory(serials=[])
    coord.include_inverters = True
    coord.inventory_view.has_type_for_entities = lambda _: True
    coord.microinverter_inventory_summary = lambda: {
        "total_inverters": 2,
        "reporting_inverters": 2,
        "uses_inventory_status": True,
        "inventory_status_only": False,
    }
    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    coord.note_endpoint_family_success("inverter_status")
    now += timedelta(minutes=10)
    coord.note_endpoint_family_success("inverter_inventory")
    count = EnphaseMicroinverterReportingCountSensor(coord)
    assert count.available
    now += timedelta(minutes=20)
    assert not count.available


def test_heatpump_daily_sample_outside_local_day(coordinator_factory):
    from custom_components.enphase_ev.availability import heatpump_daily_window

    snapshot = {
        "day_key": "2026-01-01",
        "timezone": "Australia/Melbourne",
        "sampled_at_utc": "9999-12-31T23:59:59Z",
    }
    assert (
        heatpump_daily_window(
            coordinator_factory(serials=[]), snapshot, "daily_energy_wh"
        ).until
        is None
    )


def test_heatpump_power_uses_provider_sample(coordinator_factory):
    from custom_components.enphase_ev.sensor_heatpump import EnphaseHeatPumpPowerSensor

    coord = coordinator_factory(serials=[])
    coord.inventory_view.has_type_for_entities = lambda _: True
    now = dt_util.utcnow()
    coord.heatpump_state._heatpump_power_w = 300
    coord.heatpump_state._heatpump_power_last_success_utc = now
    coord.heatpump_state._heatpump_power_sample_utc = now - timedelta(hours=1)
    entity = EnphaseHeatPumpPowerSensor(coord)
    assert not entity.available
    coord.heatpump_state._heatpump_power_sample_utc = now
    assert entity.available
