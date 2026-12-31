"""Local IQ Gateway microinverter display and fallback."""

from dataclasses import replace
from datetime import UTC, timedelta
import logging

from homeassistant.helpers.entity_component import EntityComponent
from homeassistant.util import dt as dt_util
import pytest

from custom_components.enphase_ev import sensor_inverter as sensors
from custom_components.enphase_ev.const import OPT_LOCAL_GATEWAY_ENABLED
from custom_components.enphase_ev.local_inverters import (
    LocalInverters,
    parse_power,
    parse_reports,
)
from custom_components.enphase_ev.sensor_inverter_array import (
    EnphaseInverterArraySensor,
)


from .api_test_helpers import (
    inverter_power_row as power,
    inverter_report_row as report,
    inverter_inventory as inventory,
    panel_device,
)


def test_inverter_validation():
    stamp = int(dt_util.utcnow().timestamp())
    roster = frozenset(["A"])
    row = power("A", stamp, 0)
    assert parse_power([row], roster)["A"].watts == 0
    for bad in [
        [],
        None,
        [row, row],
        [power("A", stamp, True)],
        [power("A", stamp + 90)],
        [power("A", 0)],
    ]:
        with pytest.raises(ValueError):
            parse_power(bad, roster)
    item = report("A", stamp)
    assert parse_reports(inventory(item, dict(provisioned=False)), roster)[
        "A"
    ].communicating
    for bad in [
        inventory(),
        inventory(item, item),
        inventory({}),
        inventory(dict(item, communicating=1)),
        inventory(dict(item, device_status=[])),
    ]:
        with pytest.raises(ValueError):
            parse_reports(bad, roster)


async def test_local_inverter_entities(
    hass,
    coordinator_factory,
    config_entry,
    bind_loaded_enphase_entry,
    monkeypatch,
    freezer,
):
    freezer.move_to("2026-06-01 12:00:00")
    coord = coordinator_factory(serials=[])
    coord.update_interval = None
    coord.last_update_success = True
    coord.last_success_utc = dt_util.utcnow()
    coord._selected_type_keys = {"microinverter"}
    coord._devices_inventory_ready = True
    coord._inverters_inventory_payload = {}
    coord.inventory_runtime._set_type_device_buckets(
        {"microinverter": {"count": 2, "devices": []}}, ["microinverter"]
    )
    coord._inverter_data = {
        key: dict(name="IQ7A", array_name="North") for key in ("A", "B")
    }
    coord._inverter_order = ["A", "B"]
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_LOCAL_GATEWAY_ENABLED: True}
    )
    bind_loaded_enphase_entry(coord)
    coord.config_entry = config_entry
    assert coord.inventory_view.should_discover_inverter_telemetry("A")
    cloud = dict(
        reporting_inverters=1, total_inverters=2, connectivity_state="degraded"
    )
    monkeypatch.setattr(coord, "microinverter_inventory_summary", lambda: cloud)
    display = coord.live_status_runtime
    individual = sensors.EnphaseInverterTelemetrySensor(coord, "A")
    array = EnphaseInverterArraySensor(coord, "North", power=True)
    count = sensors.EnphaseMicroinverterReportingCountSensor(coord)
    connection = sensors.EnphaseMicroinverterConnectivityStatusSensor(coord)
    last = sensors.EnphaseMicroinverterLastReportedSensor(coord)
    energy = EnphaseInverterArraySensor(coord, "North")
    entities = [individual, array, count, connection, last, energy]
    component = EntityComponent(logging.getLogger(__name__), "sensor", hass)
    component._platforms["sensor"].config_entry = config_entry
    for idx, entity in enumerate(entities):
        entity._attr_entity_registry_enabled_default = True
        entity.entity_id = f"sensor.local_panel_{idx}"
    await component.async_add_entities(entities)
    now = dt_util.utcnow().replace(microsecond=0)
    stamp = int(now.timestamp())
    roster = coord.inventory_runtime.inverter_roster()
    original_data = coord._inverter_data
    coord._inverter_data = dict(original_data)
    assert coord.inventory_runtime.inverter_roster() is roster
    raw = parse_power([power("B", stamp, 75), power("A", stamp - 125)], roster)
    sample = LocalInverters(
        raw,
        parse_reports(inventory(report("A", stamp - 90), report("B", stamp)), roster),
        now,
        "gateway",
        roster,
    )
    raw.clear()
    with pytest.raises(TypeError):
        sample.reports["A"] = None
    with pytest.raises(TypeError):
        sample.power["A"] = None
    with pytest.raises(TypeError):
        sample.latest_by_serial["A"] = now
    coord._inverter_data = {"A": original_data["A"]}
    display.set_local_inverters(sample)
    assert individual.native_value is None
    assert count.native_value == 1
    coord._inverter_data = original_data
    display.set_local_inverters(sample)
    display.sync_gateway(lambda: "gateway")
    for entity in entities[:-1]:
        assert hass.states.get(entity.entity_id).attributes["source"] == "local_gateway"
    assert individual.native_value == 82
    assert array.native_value == 157
    assert count.native_value == 2
    with monkeypatch.context() as offline:
        offline.setattr(coord, "last_update_success", False)
        offline.setattr(coord, "last_success_utc", None)
        assert all(entity.available for entity in entities[:-1])
    assert last.native_value == now
    assert connection.native_value == "Online"
    assert "source" not in energy.extra_state_attributes
    from custom_components.enphase_ev.local_panel_energy import (
        PanelObservation,
        parse_energy,
    )

    devices = {sn: panel_device(sn, stamp - 30) for sn in roster}
    devices["A"]["channels"][0]["lastReading"].update(
        acVoltageINmV=237816,
        dcVoltageINmV=21650,
        dcCurrentINmA=61,
        acFrequencyINmHz=49983,
        channelTemp=19,
    )
    telemetry = dict(
        ac_voltage=228,
        temperature=22,
        ac_current=1,
        signal_strength=4,
        sampled_at=dict(ac_voltage=stamp - 60, temperature=stamp),
        parameter_ids=dict(ac_voltage=1, temperature=2),
    )
    original_data["A"]["telemetry"] = telemetry
    counters = parse_energy(devices, roster)
    display.set_local_inverters(
        replace(sample, energy=PanelObservation(counters, {}), zone=UTC)
    )
    details = hass.states.get(array.entity_id).attributes["panel_energy"]
    assert details["panels"]["A"]["temperature_c"] == 19
    attrs = hass.states.get(individual.entity_id).attributes
    assert attrs["temperature_c"] == 22
    assert attrs["ac_voltage_v"] == 237.816
    assert attrs["dc_voltage_v"] == 21.65
    assert attrs["dc_current_a"] == 0.061
    assert attrs["ac_frequency_hz"] == 49.983
    assert attrs["signal_strength"] == 4 and attrs["ac_current_a"] == 1
    assert attrs["parameter_ids"] == {"temperature": 2}
    assert attrs["sampled_at"]["ac_voltage"] == counters["A"].sampled.isoformat()
    assert attrs["sampled_at"]["temperature"] == stamp
    assert "temperature" not in attrs["local_electrical_fields"]
    assert telemetry["sampled_at"]["ac_voltage"] == stamp - 60
    assert telemetry["parameter_ids"]["ac_voltage"] == 1
    telemetry["sampled_at"]["temperature"] = stamp + 60
    assert individual.extra_state_attributes["temperature_c"] == 19
    assert "parameter_ids" not in individual.extra_state_attributes
    assert details["today_wh"] == 1000
    assert details["yesterday_wh"] == 2400
    assert details["previous_7_days_wh"] == 16800
    assert details["panels"]["A"]["gateway_max_w"] == 300
    assert (
        hass.states.get(individual.entity_id).attributes["panel_energy"]["today_wh"]
        == 500
    )
    assert "panel_energy" not in energy.extra_state_attributes
    display.set_local_inverters(
        replace(sample, power={}, energy=PanelObservation(counters, {}), zone=UTC)
    )
    for entity in (array, individual):
        state = hass.states.get(entity.entity_id)
        assert state.state == "unknown"
        assert state.attributes["panel_energy"]["today_wh"] > 0
    display.set_local_inverters(sample)
    assert individual.extra_state_attributes["ac_voltage_v"] == 228
    assert "local_electrical_fields" not in individual.extra_state_attributes
    del original_data["A"]["telemetry"]
    assert "panel_energy" not in hass.states.get(array.entity_id).attributes
    original = {
        "serial_number": "A",
        "status": "unknown",
        "last_report": now.isoformat(),
    }
    with monkeypatch.context() as patch:
        patch.setattr(
            type(coord.inventory_view),
            "type_bucket",
            lambda *_: {"devices": [original, {"serial_number": "other"}]},
        )
        assert count.extra_state_attributes["devices"][0]["status"] == "normal"
        assert (
            count.extra_state_attributes["devices"][0]["last_report"] == now.isoformat()
        )
        assert original["status"] == "unknown"
    older = replace(
        sample,
        power={},
        reports=parse_reports(
            inventory(report("A", stamp - 90), report("B", stamp - 60)), roster
        ),
    )
    display.set_local_inverters(
        replace(
            sample,
            reports={},
            power={
                k: replace(v, sampled=now - timedelta(minutes=2))
                for k, v in sample.power.items()
            },
        )
    )
    assert last.native_value == now
    assert last.extra_state_attributes["latest_reported_device"]["status"] is None
    display.set_local_inverters(replace(sample, power={}, reports={}))
    assert last.native_value == now
    assert array.native_value is None
    assert count.native_value == 1
    display.set_local_inverters(older)
    assert last.native_value == now
    assert display.local_inverters.reports["B"].reported == now - timedelta(seconds=60)
    display.set_local_inverters(replace(older, gateway="replacement"))
    assert last.native_value == now - timedelta(seconds=60)
    display.set_local_inverters(sample)
    assert not sample.reading(coord, ("C",))
    assert not sample.reading(coord, ())
    assert sample.summary(coord, dict(status_counts=dict(warning=1))) == dict(
        status_counts=dict(warning=1)
    )
    newer = now + timedelta(seconds=1)
    newer_cloud = dict(latest_reported=newer)
    diagnostic = sample.summary(coord, newer_cloud, diagnostic=True)
    assert diagnostic["latest_reported"] == newer
    assert diagnostic["oldest_reporting"] == now - timedelta(seconds=90)
    power_only = replace(sample, reports={})
    assert power_only.summary(coord, newer_cloud, diagnostic=True) is newer_cloud
    stale_member = now - timedelta(hours=1)
    stale_cloud = dict(
        latest_reported=now - timedelta(minutes=5), oldest_reporting=stale_member
    )
    diagnostic = power_only.summary(coord, stale_cloud, diagnostic=True)
    assert diagnostic["latest_reported"] == now
    assert diagnostic["oldest_reporting"] == stale_member
    coord._inverter_data["B"]["status_text"] = "Error"
    fault = dict(
        status_counts=dict(error=1), latest_reported=now - timedelta(minutes=8)
    )
    diagnostic = sample.summary(coord, fault, diagnostic=True)
    assert diagnostic["latest_reported"] == now
    assert diagnostic["latest_reported_device"]["status"] == "Error"
    assert sample.summary(coord, fault) is fault
    assert (
        replace(sample, power={}, reports={}).summary(coord, cloud, diagnostic=True)
        is cloud
    )
    del coord._inverter_data["B"]["status_text"]
    coord._inverter_data["A"]["telemetry"] = dict(
        power=10, sampled_at=dict(power=now.isoformat())
    )
    assert not sample.reading(coord, ("A",))
    del coord._inverter_data["A"]["telemetry"]
    old = now - timedelta(hours=1)
    assert (
        replace(
            sample,
            power={
                "A": replace(sample.power["A"], sampled=old),
                "B": sample.power["B"],
            },
        ).reading(coord, ("A",))
        is None
    )
    cloud["latest_reported"] = now - timedelta(minutes=15)
    mixed = replace(
        sample,
        reports={**sample.reports, "A": replace(sample.reports["A"], reported=old)},
    )
    display.set_local_inverters(mixed)
    assert last.native_value == now
    assert hass.states.get(last.entity_id).attributes["data_status"] == "stale"
    assert count.native_value == 1
    assert connection.native_value == "Degraded"
    # A cloud power sample can be newer than the last PCU transmission.
    cloud["latest_reported"] = now
    for online, expected in [(True, 1), (False, 0)]:
        offline = replace(
            sample,
            reports=parse_reports(
                inventory(
                    report("A", stamp - 1, online), report("B", stamp - 2, False)
                ),
                roster,
            ),
        )
        display.set_local_inverters(offline)
        assert count.native_value == expected
        assert array.native_value is None
        assert connection.native_value == ("Degraded" if online else "Offline")
    del cloud["latest_reported"]
    display.set_local_inverters(sample)
    hass.states.async_set("sun.sun", "below_horizon")
    await hass.async_block_till_done()
    for entity in (array, individual, last):
        assert "source" not in hass.states.get(entity.entity_id).attributes
    assert array.native_value is None
    assert count.native_value == 1
    hass.states.async_set("sun.sun", "above_horizon")
    display.set_local_inverters(offline)
    assert count.native_value == 1
    display.set_local_inverters(None)
    display.set_local_inverters(replace(sample, reports={}))
    assert last.native_value == now
    assert last.extra_state_attributes["source"] == "local_gateway"
    with monkeypatch.context() as patch:
        patch.setattr(coord, "endpoint_family_last_success_utc", lambda _: old)
        assert last.extra_state_attributes["data_status"] == "stale"
    assert connection.native_value == "Degraded"
    assert count.native_value == 1
    assert array.native_value == 157
    from pytest_homeassistant.common import async_fire_time_changed
    from custom_components.enphase_ev.inverter_power import InverterPower

    with monkeypatch.context() as patch:
        patch.setattr(individual, "_snapshot", lambda: {"array_name": 1})
        patch.setattr(coord, "inverter_array_members", lambda: {"1": ("B",)})
        assert individual._members() == ("A",)
    with monkeypatch.context() as patch:
        expired = now - timedelta(seconds=1)
        patch.setattr(
            coord,
            "inverter_power",
            lambda _: InverterPower(None, expired, (None, expired)),
        )
        display.set_local_inverters(
            replace(sample, power={}, energy=PanelObservation(counters, {}), zone=UTC)
        )
        assert (
            now
            < individual._scheduled_freshness_deadline
            <= now + timedelta(minutes=16)
        )
        assert (
            array._scheduled_freshness_deadline
            == individual._scheduled_freshness_deadline
        )

    for start in (now, now.replace(hour=23, minute=55)):
        freezer.move_to(start)
        current = int(start.timestamp())
        display.set_local_inverters(
            replace(
                sample,
                zone=UTC,
                received=start,
                power=parse_power([power(sn, current) for sn in roster], roster),
                reports=parse_reports(
                    inventory(*(report(sn, current) for sn in roster)), roster
                ),
                energy=PanelObservation(
                    parse_energy(
                        {sn: panel_device(sn, current) for sn in roster}, roster
                    ),
                    {},
                ),
            )
        )
        assert (
            hass.states.get(array.entity_id).attributes["panel_energy"]["today_wh"]
            == 1000
        )
        future = start + timedelta(minutes=17 if start == now else 6)
        freezer.move_to(future)
        async_fire_time_changed(hass, future)
        await hass.async_block_till_done()
        assert (
            "today_wh"
            not in hass.states.get(array.entity_id).attributes["panel_energy"]
        )
        assert (
            hass.states.get(individual.entity_id).attributes["panel_energy"]["status"]
            == "stale"
        )
    display.sync_gateway(lambda: "different")
    assert display.local_inverters is None
    assert array.native_value is None
    assert count.native_value == 1
    for entity in entities:
        await component.async_remove_entity(entity.entity_id)
    assert not display._inverter_listeners


async def test_inventory_warning_survives_normal_reporting(
    hass, coordinator_factory, config_entry, bind_loaded_enphase_entry
):
    coord = coordinator_factory(serials=[])
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_LOCAL_GATEWAY_ENABLED: True}
    )
    bind_loaded_enphase_entry(coord)
    coord.config_entry = config_entry
    now = dt_util.utcnow().replace(microsecond=0)
    member = dict(
        serial_number="A",
        status="warning",
        statusText="Warning",
        reporting_status="normal",
        last_report=now.isoformat(),
    )
    coord.inventory_runtime._set_type_device_buckets(
        {
            "microinverter": {
                "count": 1,
                "devices": [member],
                "status_counts": {"total": 1, "normal": 1},
            }
        },
        ["microinverter"],
    )
    coord._inverter_data = {"A": dict(status="warning", status_text="Warning")}
    coord._inverter_order = ["A"]
    roster = frozenset({"A"})
    reports = parse_reports(inventory(report("A", int(now.timestamp()))), roster)
    coord.live_status_runtime.set_local_inverters(
        LocalInverters({}, reports, now, "gateway", roster)
    )
    count = sensors.EnphaseMicroinverterReportingCountSensor(coord)
    assert count.extra_state_attributes["devices"] == [member]
    assert "source" not in count.extra_state_attributes
