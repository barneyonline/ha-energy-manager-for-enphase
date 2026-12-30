"""Array aggregation, independent discovery, completeness and freshness."""

from datetime import timedelta
import math
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from homeassistant.components.sensor import SensorStateClass
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.enphase_ev.const import DOMAIN, OPT_MICROINVERTER_POWER_ENABLED
from custom_components.enphase_ev.sensor_inverter import EnphaseInverterTelemetrySensor
from custom_components.enphase_ev.sensor_inverter_array import (
    EnphaseInverterArraySensor,
    array_members,
    setup_array_sensors,
)


@pytest.fixture
def array_coord(coordinator_factory):
    coord = coordinator_factory(serials=[])
    coord._selected_type_keys = {"microinverter"}
    coord._devices_inventory_ready = True
    coord._inverters_inventory_payload = {}
    coord.last_update_success = True
    coord.inventory_runtime._set_type_device_buckets(
        {"microinverter": {"count": 3, "devices": []}}, ["microinverter"]
    )
    coord._inverter_order = ["A", "B", "C"]
    coord._inverter_data = {
        "A": {
            "array_name": "North",
            "lifetime_production_wh": 1001,
            "telemetry": {"power": 100},
        },
        "B": {
            "array_name": "North",
            "lifetime_production_wh": 2002,
            "telemetry": {"power": 150},
        },
        "C": {
            "array_name": "West",
            "lifetime_production_wh": 4000,
            "telemetry": {"power": 300},
        },
    }
    for row in coord._inverter_data.values():
        row["production_verified_at"] = dt_util.utcnow()
    coord._inverter_parameter_success_mono = {
        serial: {"power": time.monotonic()} for serial in coord._inverter_order
    }
    return coord


def test_complete_array_totals_and_stable_identity(array_coord):
    energy = EnphaseInverterArraySensor(array_coord, "North")
    power = EnphaseInverterArraySensor(array_coord, "North", power=True)
    assert energy.available and power.available
    assert energy._power_reading() is None
    assert energy.native_value == 3.003
    assert power.native_value == 250
    assert energy.state_class == SensorStateClass.TOTAL
    assert power.state_class == SensorStateClass.MEASUREMENT
    assert energy.extra_state_attributes == {
        "array_name": "North",
        "inverter_count": 2,
        "last_verified_utc": array_coord._inverter_data["A"][
            "production_verified_at"
        ].isoformat(),
    }
    assert "last_verified_utc" not in power.extra_state_attributes
    assert energy.device_info == power.device_info
    assert (
        energy.unique_id == EnphaseInverterArraySensor(array_coord, "North").unique_id
    )
    assert (
        energy.unique_id != EnphaseInverterArraySensor(array_coord, "N-orth").unique_id
    )
    array_coord._inverter_order.reverse()
    assert energy.native_value == 3.003
    assert EnphaseInverterArraySensor(array_coord, "West").native_value == 4
    assert energy._freshness_deadline() == min(
        array_coord._inverter_data[sn]["production_verified_at"] for sn in ("A", "B")
    ) + timedelta(minutes=30)


@pytest.mark.parametrize("power", [False, True])
@pytest.mark.parametrize("invalid", [None, True, "invalid", math.nan, math.inf, -1])
def test_incomplete_array_never_reports_partial_total(array_coord, power, invalid):
    sensor = EnphaseInverterArraySensor(array_coord, "North", power=power)
    if power:
        array_coord._inverter_data["B"]["telemetry"]["power"] = invalid
    else:
        array_coord._inverter_data["B"]["lifetime_production_wh"] = invalid
    assert sensor.native_value is None
    assert not sensor.available


def test_zero_is_valid_and_membership_changes_are_not_meter_resets(array_coord):
    energy = EnphaseInverterArraySensor(array_coord, "North")
    array_coord._inverter_data["B"]["array_name"] = "West"
    assert energy.native_value == 1.001
    assert energy.state_class == SensorStateClass.TOTAL
    array_coord._inverter_data["A"]["lifetime_production_wh"] = 0
    assert energy.native_value == 0
    array_coord._inverter_data["A"]["telemetry"]["power"] = 0
    assert (
        EnphaseInverterArraySensor(array_coord, "North", power=True).native_value == 0
    )


@pytest.mark.parametrize("stamp", [None, float("nan"), -10000, float("inf")])
def test_power_requires_fresh_samples_for_every_member(array_coord, stamp):
    array_coord._inverter_parameter_success_mono["B"]["power"] = stamp
    sensor = EnphaseInverterArraySensor(array_coord, "North", power=True)
    assert not sensor.available
    assert sensor.native_value is None


def test_future_sample_and_missing_array_are_unavailable(array_coord):
    array_coord._inverter_parameter_success_mono["B"]["power"] = time.monotonic() + 100
    assert not EnphaseInverterArraySensor(array_coord, "North", power=True).available
    absent = EnphaseInverterArraySensor(array_coord, "Absent", power=True)
    assert absent.native_value is None
    assert absent._freshness_deadline() is None


def test_names_and_authoritative_inventory(array_coord):
    array_coord._inverter_data["A"]["array_name"] = " North "
    array_coord._inverter_data["C"]["array_name"] = None
    assert array_members(array_coord) == {"North": ("A", "B")}
    array_coord._devices_inventory_ready = False
    assert array_members(array_coord) == {}
    assert not EnphaseInverterArraySensor(array_coord, "North").available


@pytest.mark.parametrize("power_enabled", [False, True])
async def test_discovery_independent_of_microinverter_power_option(
    hass, config_entry, array_coord, power_enabled
):
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_MICROINVERTER_POWER_ENABLED: power_enabled}
    )
    callbacks = []
    array_coord.async_add_listener = lambda cb: callbacks.append(cb) or (lambda: None)
    added = []
    setup_array_sensors(
        config_entry,
        array_coord,
        added.extend,
    )
    assert len(added) == 4
    assert {entity._power for entity in added} == {False, True}
    assert all(entity.entity_registry_enabled_default for entity in added)
    callbacks[0]()
    assert len(added) == 4
    array_coord._inverter_data = {
        **array_coord._inverter_data,
        "C": {**array_coord._inverter_data["C"], "array_name": "East"},
    }
    callbacks[0]()
    assert len(added) == 6
    assert {entity._array_name for entity in added} == {"North", "West", "East"}


async def test_power_opt_out_preserves_registered_array_power(
    hass, config_entry, array_coord
):
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_MICROINVERTER_POWER_ENABLED: False}
    )
    registry = er.async_get(hass)
    power = EnphaseInverterArraySensor(array_coord, "North", power=True)
    energy = EnphaseInverterArraySensor(array_coord, "North")
    entries = [
        registry.async_get_or_create("sensor", DOMAIN, uid, config_entry=config_entry)
        for uid in (power.unique_id, energy.unique_id, "unrelated_power")
    ]
    setup_array_sensors(
        config_entry,
        array_coord,
        Mock(),
    )
    assert all(registry.async_get(entry.entity_id) for entry in entries)


@pytest.mark.parametrize("single", [False, True])
@pytest.mark.parametrize("provider_timestamp", [False, True])
async def test_power_expires_without_coordinator_updates(
    hass, array_coord, monkeypatch, provider_timestamp, single
):
    from pytest_homeassistant.common import async_fire_time_changed

    from custom_components.enphase_ev import inverter_power as array_module

    clock = [max(time.monotonic(), 2000)]
    array_coord._inverter_parameter_success_mono["B"]["power"] = clock[0]
    array_coord._inverter_parameter_success_mono["A"]["power"] = clock[0]
    monkeypatch.setattr(
        array_module, "time", SimpleNamespace(monotonic=lambda: clock[0])
    )
    sensor = (
        EnphaseInverterTelemetrySensor(array_coord, "B")
        if single
        else EnphaseInverterArraySensor(array_coord, "North", power=True)
    )
    sensor.hass = hass
    sensor.entity_id = "sensor.north_array_power"
    sensor.async_write_ha_state = Mock()
    if provider_timestamp:
        array_coord._inverter_data["B"]["telemetry"]["sampled_at"] = {
            "power": (dt_util.utcnow() - timedelta(seconds=1799)).isoformat()
        }
    else:
        array_coord._inverter_parameter_success_mono["B"]["power"] = clock[0] - 1799
    await sensor.async_added_to_hass()
    assert sensor.available
    array_coord.last_success_utc = dt_util.utcnow()
    array_coord.last_update_success = False
    clock[0] += 2
    future = dt_util.utcnow() + timedelta(seconds=2)
    monkeypatch.setattr(dt_util, "utcnow", lambda: future)
    async_fire_time_changed(hass, future)
    await hass.async_block_till_done()
    sensor.async_write_ha_state.assert_called()
    assert sensor.available
    assert sensor.native_value is None
    assert "power_w" not in sensor.extra_state_attributes
    array_coord.last_update_success = True
    array_coord._inverter_data["B"]["telemetry"] = {"power": 120}
    array_coord._inverter_parameter_success_mono["B"]["power"] = clock[0]
    sensor._handle_coordinator_update()
    assert sensor.native_value == (120 if single else 220)
    assert sensor._scheduled_freshness_deadline > future
    del array_coord._inverter_data["B"]["telemetry"]
    assert not sensor.available
    await sensor.async_will_remove_from_hass()


@pytest.mark.parametrize("sample", ["old", "invalid", "future"])
def test_power_rejects_stale_or_invalid_provider_timestamp(array_coord, sample):

    timestamps = {
        "old": (dt_util.utcnow() - timedelta(hours=4)).isoformat(),
        "invalid": "not-a-timestamp",
        "future": (dt_util.utcnow() + timedelta(hours=1)).isoformat(),
    }
    array_coord._inverter_data["B"]["telemetry"]["sampled_at"] = {
        "power": timestamps[sample]
    }
    sensor = EnphaseInverterArraySensor(array_coord, "North", power=True)
    assert sensor.native_value is None
    assert sensor.available is (sample == "old")


def test_power_deadline_uses_oldest_provider_measurement(array_coord):

    sampled = dt_util.utcnow() - timedelta(minutes=20)
    array_coord._inverter_data["B"]["telemetry"]["sampled_at"] = {
        "power": sampled.isoformat()
    }
    sensor = EnphaseInverterArraySensor(array_coord, "North", power=True)
    assert sensor.native_value == 250
    assert sensor._freshness_deadline() == sampled + timedelta(minutes=30)


def test_expired_array_does_not_mask_invalid_member_or_absent_inventory(array_coord):

    array_coord._inverter_data["A"]["telemetry"]["sampled_at"] = {
        "power": (dt_util.utcnow() - timedelta(hours=1)).isoformat()
    }
    sensor = EnphaseInverterArraySensor(array_coord, "North", power=True)
    assert sensor.available
    array_coord._inverter_data["B"]["telemetry"]["power"] = "invalid"
    assert not sensor.available
    array_coord._inverter_data["B"]["telemetry"]["power"] = 100
    array_coord.inventory_view.has_type_for_entities = lambda _: False
    assert not sensor.available


async def test_expiry_survives_eviction_before_sensor_creation(array_coord):
    runtime = array_coord.inventory_runtime
    runtime._update_shared_state(
        _inverter_parameter_telemetry={"A": {"power": 100}, "B": {"power": 150}},
        _inverter_parameter_success_mono={
            "A": {"power": time.monotonic()},
            "B": {"power": time.monotonic() - 1801},
        },
    )
    assert await runtime._async_refresh_inverter_parameter_telemetry([]) == {
        "A": {"power": 100}
    }
    del array_coord._inverter_data["B"]["telemetry"]
    array_coord.last_success_utc = dt_util.utcnow()
    array_coord.last_update_success = False
    for sensor in (
        EnphaseInverterArraySensor(array_coord, "North", power=True),
        EnphaseInverterTelemetrySensor(array_coord, "B"),
    ):
        assert sensor.available
        assert sensor.native_value is None


def test_array_membership_cache_follows_authoritative_inventory(array_coord):
    class CountedRows(dict):
        scans = 0

        def items(self):
            self.scans += 1
            return super().items()

    rows = CountedRows(array_coord._inverter_data)
    array_coord._inverter_data = rows
    membership = array_members(array_coord)
    assert membership == {"North": ("A", "B"), "West": ("C",)}

    energy = EnphaseInverterArraySensor(array_coord, "North")
    power = EnphaseInverterArraySensor(array_coord, "North", power=True)
    for _ in range(5):
        assert array_members(array_coord) is membership
        assert energy.available and power.available
        assert energy.native_value == 3.003
        assert power.native_value == 250
        assert energy.extra_state_attributes["inverter_count"] == 2
        assert power._freshness_deadline() is not None
    assert rows.scans == 1

    array_coord._inverter_data = {
        **rows,
        "A": {**rows["A"], "lifetime_production_wh": 2000},
    }
    assert array_members(array_coord) is membership
    assert energy.native_value == 4.002

    array_coord._inverter_data = {
        "A": {**rows["A"], "array_name": " East "},
        "B": rows["B"],
    }
    assert array_members(array_coord) == {"East": ("A",), "North": ("B",)}
    assert energy.native_value == 2.002
    array_coord._devices_inventory_ready = False
    assert array_members(array_coord) == {}
    assert energy.native_value is None
    array_coord._devices_inventory_ready = True
    assert energy.native_value == 2.002
    array_coord._inverter_data = {}
    assert array_members(array_coord) == {}


@pytest.mark.parametrize("single", [False, True])
async def test_receipt_only_power_timer_reuses_unchanged_acquisition(
    hass, array_coord, monkeypatch, single
):
    from datetime import UTC, datetime

    from custom_components.enphase_ev import inverter_power, sensor_base

    start = datetime(2026, 12, 19, tzinfo=UTC)
    clock = SimpleNamespace(utc=start, mono=2000.0)
    monkeypatch.setattr(dt_util, "utcnow", lambda: clock.utc)
    monkeypatch.setattr(
        inverter_power, "time", SimpleNamespace(monotonic=lambda: clock.mono)
    )
    for serial in ("A", "B"):
        array_coord._inverter_parameter_success_mono[serial]["power"] = clock.mono
    sensor = (
        EnphaseInverterTelemetrySensor(array_coord, "B")
        if single
        else EnphaseInverterArraySensor(array_coord, "North", power=True)
    )
    sensor.hass = hass
    sensor.async_write_ha_state = Mock()
    schedule = Mock(side_effect=lambda *_: Mock())
    monkeypatch.setattr(sensor_base, "async_track_point_in_utc_time", schedule)
    await sensor.async_added_to_hass()
    first_timer = sensor._cancel_freshness_expiry
    assert first_timer is not None

    for tick in range(1, 10):
        clock.utc = start + timedelta(seconds=30 * tick)
        clock.mono = 2000 + 30 * tick + (2 if tick % 2 else 0) / 1_000_000
        sensor._handle_coordinator_update()
    schedule.assert_called_once()
    first_timer.assert_not_called()

    for serial in ("A", "B"):
        array_coord._inverter_parameter_success_mono[serial]["power"] = clock.mono
    sensor._handle_coordinator_update()
    first_timer.assert_called_once()
    assert schedule.call_count == 2
    second_timer = sensor._cancel_freshness_expiry
    assert second_timer is not None

    sampled = clock.utc - timedelta(minutes=20)
    array_coord._inverter_data["B"]["telemetry"]["sampled_at"] = {
        "power": sampled.isoformat()
    }
    sensor._handle_coordinator_update()
    second_timer.assert_called_once()
    assert schedule.call_count == 3
    assert sensor._freshness_deadline() == sampled + timedelta(minutes=30)
    assert sensor._scheduled_freshness_deadline == sensor._freshness_deadline()
    last_timer = sensor._cancel_freshness_expiry
    assert last_timer is not None
    await sensor.async_will_remove_from_hass()
    last_timer.assert_called_once()


@pytest.mark.parametrize("single", [False, True])
async def test_overnight_power_requires_confirmed_zero(
    hass, array_coord, monkeypatch, single
):
    from unittest.mock import AsyncMock
    from dataclasses import replace
    from custom_components.enphase_ev.energy import SiteEnergyFlow

    coord = array_coord
    runtime = coord.inventory_runtime
    runtime._set_shared_state_attr("_inverter_parameter_ids", ["power"])
    monkeypatch.setattr(
        coord,
        "_endpoint_family_should_run",
        lambda family, **kw: family
        in ("inverter_parameter_telemetry", "inverter_inventory", "inverter_status"),
    )
    fetch = coord.client.system_dashboard_parameter_view = AsyncMock(
        return_value={"intervals": []}
    )
    members = ["A", "B"]

    inventory = [
        {"serial_number": sn, "array_name": "North", "status": "normal"}
        for sn in members
    ]
    status = {sn: {"serialNum": sn, "statusCode": "normal"} for sn in members}
    coord.client.inverters_inventory = AsyncMock(
        return_value={"total": 2, "inverters": inventory}
    )
    coord.client.inverter_status = AsyncMock(return_value=status)

    async def poll():
        runtime._inverter_parameter_last_request_mono = None
        coord._inverters_inventory_cache_until = None
        coord._inverter_status_cache_until = None
        await runtime._async_refresh_inverters()

    sensor = (
        EnphaseInverterTelemetrySensor(coord, "B")
        if single
        else EnphaseInverterArraySensor(coord, "North", power=True)
    )
    hass.states.async_set("sun.sun", "above_horizon")
    await poll()
    diagnostic = coord.inverter_diagnostics_payloads()["last_successful_power_response"]
    assert diagnostic["received_utc"]
    assert diagnostic == {
        "received_utc": diagnostic["received_utc"],
        "sun_state": "above_horizon",
        "requested_inverters": 2,
        "inverters_with_power": 0,
        "empty_intervals": True,
    }
    assert coord.inverter_power(()) is None
    assert not sensor.available
    hass.states.async_set("sun.sun", "below_horizon")
    assert not sensor.available
    production = (
        er.async_get(hass)
        .async_get_or_create(
            "sensor",
            DOMAIN,
            f"{DOMAIN}_site_{coord.site_id}_current_production_power",
            suggested_object_id="renamed_solar",
        )
        .entity_id
    )
    sensor.hass = hass
    sensor.entity_id = "sensor.test_night_power"
    sensor.async_write_ha_state = Mock()
    await sensor.async_added_to_hass()
    now = dt_util.utcnow()

    coord.energy.site_energy["solar_production"] = SiteEnergyFlow(
        100.0, 1, ["production"], None, now, False
    )
    coord.energy._record_site_energy_fetch("success")
    attrs = {"method": "no_change", "sampled_at_utc": now.isoformat()}
    hass.states.async_set(production, "0.0", attrs)
    await hass.async_block_till_done()
    sensor.async_write_ha_state.assert_called()
    assert sensor.available and sensor.native_value == 0
    assert sensor._scheduled_freshness_deadline <= now + timedelta(minutes=30)
    coord.energy._record_site_energy_fetch("request_error")
    assert sensor.native_value is None
    coord.energy._record_site_energy_fetch("success")
    for value, extra in [
        ("unknown", {}),
        ("unavailable", {}),
        ("0.1", {}),
        ("0", {"using_cached": True}),
        ("0", {"using_stale": True}),
        ("0", {"method": "seeded"}),
        ("0", {"source": "mqtt_sample"}),
        ("0", {"source": "local_gateway"}),
        (
            "0",
            {
                "source": "local_gateway",
                "live_status_received_at_utc": (
                    now - timedelta(minutes=31)
                ).isoformat(),
            },
        ),
        (
            "0",
            {
                "source": "live_status",
                "live_status_received_at_utc": (now + timedelta(minutes=1)).isoformat(),
            },
        ),
        (
            "0",
            {
                "source": "mqtt_sample",
                "live_status_received_at_utc": (
                    now - timedelta(minutes=31)
                ).isoformat(),
            },
        ),
        ("0", {"sampled_at_utc": None}),
        ("0", {"sampled_at_utc": (now + timedelta(minutes=1)).isoformat()}),
        ("0", {"sampled_at_utc": (now - timedelta(minutes=31)).isoformat()}),
    ]:
        hass.states.async_set(production, value, attrs | extra)
        assert sensor.native_value is None
    for source in ("local_gateway", "mqtt_sample"):
        hass.states.async_set(
            production,
            0,
            {"source": source, "live_status_received_at_utc": now.isoformat()},
        )
        assert sensor.native_value == 0
    coord.last_update_success = False
    assert sensor.native_value is None
    coord.last_update_success = True
    status["B"] = {"serialNum": "B", "status": "not_reporting"}
    await poll()
    assert sensor.native_value is None
    status["B"] = {"serialNum": "B", "statusCode": "normal"}
    inventory[1]["status"] = "offline"
    await poll()
    assert sensor.native_value is None
    inventory[1]["status"] = "normal"
    coord.client.inverter_status.side_effect = TimeoutError()
    await poll()
    assert sensor.native_value is None
    coord.client.inverter_status.side_effect = None
    await poll()
    assert sensor.native_value == 0
    await hass.async_block_till_done()
    sensor.async_write_ha_state.reset_mock()
    hass.states.async_set("sun.sun", "above_horizon")
    await hass.async_block_till_done()
    sensor.async_write_ha_state.assert_called()
    assert not sensor.available
    hass.states.async_set("sun.sun", "below_horizon")
    assert sensor.available
    fetch.side_effect = TimeoutError()
    await poll()
    sensor._handle_coordinator_update()
    assert not sensor.available
    fetch.side_effect = None
    for invalid in (
        {"intervals": [], "total_intervals": 1},
        {"intervals": [], "pagination": {"total": 1, "total_pages": 1}},
        {"intervals": "invalid", "data": []},
        {"intervals": [], "error": "missing"},
        {"data": [], "success": False},
        {"data": [], "status": "error"},
        {"intervals": [{"value": "bad"}], "pagination": {"page": 1, "total_pages": 1}},
    ):
        fetch.return_value = invalid
        await poll()
        assert not sensor.available
    fetch.return_value = {
        "intervals": [{"serial_number": "A", "value": 40}],
        "pagination": {"page": 1, "total_pages": 1},
    }
    await poll()
    assert not sensor.available
    assert coord.inverter_power(("A",)).watts == 40
    diagnostic = coord.inverter_diagnostics_payloads()["last_successful_power_response"]
    assert diagnostic["inverters_with_power"] == 1
    assert diagnostic["sun_state"] == "below_horizon"
    assert diagnostic["empty_intervals"] is False
    # Count any valid interval once per serial without reviving older watts.
    fetch.return_value = {
        "intervals": [
            {"serial_number": "A", "value": value} for value in (-1, 120, 110)
        ],
        "has_next": False,
    }
    await poll()
    diagnostic = coord.inverter_diagnostics_payloads()["last_successful_power_response"]
    assert diagnostic["inverters_with_power"] == 1
    assert coord.inverter_power(("A",)) is None
    for invalid in ({"success": False, "error": "unavailable"}, {"total_intervals": 1}):
        fetch.return_value = {"intervals": [], **invalid}
        await poll()
        assert (
            coord.inverter_diagnostics_payloads()["last_successful_power_response"]
            == diagnostic
        )
    fetch.return_value = {"intervals": []}
    await poll()
    sensor._handle_coordinator_update()
    assert sensor.available
    report = runtime.empty_power_report
    runtime.empty_power_report = replace(report, received=report.received - 1801)
    assert sensor.native_value is None
    await sensor.async_will_remove_from_hass()


def test_array_and_member_expire_together(array_coord, monkeypatch):
    from custom_components.enphase_ev.sensor_inverter import (
        EnphaseInverterLifetimeEnergySensor,
    )

    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    array_coord._inverter_data["A"]["production_verified_at"] = None
    assert not EnphaseInverterArraySensor(array_coord, "North").available
    array_coord._inverter_data["A"]["production_verified_at"] = now - timedelta(
        minutes=29
    )
    array_coord._inverter_data["B"]["production_verified_at"] = now
    array = EnphaseInverterArraySensor(array_coord, "North")
    member = EnphaseInverterLifetimeEnergySensor(array_coord, "A")
    assert member.available and array.available
    now += timedelta(minutes=1)
    assert not member.available and not array.available
    assert array.native_value == 3.003
    array_coord._inverter_data = {
        **array_coord._inverter_data,
        "A": {**array_coord._inverter_data["A"], "production_verified_at": now},
    }
    assert member.available and array.available


async def test_lifetime_publication_expires_and_recovers(
    hass, array_coord, config_entry, monkeypatch
):
    import logging
    from homeassistant.helpers.entity_component import EntityComponent
    from pytest_homeassistant.common import async_fire_time_changed
    from custom_components.enphase_ev.sensor_inverter import (
        EnphaseInverterLifetimeEnergySensor,
    )

    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    array_coord.update_interval = None
    component = EntityComponent(logging.getLogger(__name__), "sensor", hass)
    component._platforms["sensor"].config_entry = config_entry
    member = EnphaseInverterLifetimeEnergySensor(array_coord, "A")
    array = EnphaseInverterArraySensor(array_coord, "North")
    member.entity_id = "sensor.member_energy"
    array.entity_id = "sensor.array_energy"
    await component.async_add_entities([member, array])
    await hass.async_block_till_done()
    for entity, expected in [(member, 1), (array, 3.003)]:
        assert float(hass.states.get(entity.entity_id).state) == expected
    now += timedelta(minutes=30)
    async_fire_time_changed(hass, now)
    await hass.async_block_till_done()
    for entity in (member, array):
        assert hass.states.get(entity.entity_id).state == "unavailable"
    array_coord._inverter_data = {
        sn: {**row, "production_verified_at": now}
        for sn, row in array_coord._inverter_data.items()
    }
    array_coord.async_update_listeners()
    await hass.async_block_till_done()
    for entity, expected in [(member, 1), (array, 3.003)]:
        state = hass.states.get(entity.entity_id)
        assert float(state.state) == expected
        assert state.attributes["last_verified_utc"] == now.isoformat()
        await component.async_remove_entity(entity.entity_id)


async def test_sunset_does_not_revive_stale_reporting(hass, array_coord, monkeypatch):
    from custom_components.enphase_ev.sensor_inverter import (
        EnphaseMicroinverterReportingCountSensor,
    )

    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    summary = {
        "total_inverters": 1,
        "reporting_inverters": 1,
        "connectivity_state": "online",
        "latest_reported": now - timedelta(hours=3),
    }
    array_coord.microinverter_inventory_summary = lambda: summary
    entity = EnphaseMicroinverterReportingCountSensor(array_coord)
    assert not entity.available
    hass.states.async_set("sun.sun", "below_horizon")
    assert not entity.available
    hass.states.async_set("sun.sun", "above_horizon")
    assert not entity.available
    hass.states.async_set("sun.sun", "unknown")
    assert not entity.available
    summary["latest_reported"] = None
    array_coord.note_endpoint_family_success("inverter_status")
    assert entity.available
    now += timedelta(minutes=31)
    assert not entity.available


async def test_legacy_member_restore_guards_array_until_recovery(
    hass, array_coord, config_entry
):
    import logging
    from unittest.mock import AsyncMock

    from homeassistant.helpers.entity_component import EntityComponent
    from custom_components.enphase_ev.sensor_inverter import (
        EnphaseInverterLifetimeEnergySensor,
    )

    array_coord.update_interval = None
    component = EntityComponent(logging.getLogger(__name__), "sensor", hass)
    component._platforms["sensor"].config_entry = config_entry
    member = EnphaseInverterLifetimeEnergySensor(array_coord, "A")
    array = EnphaseInverterArraySensor(array_coord, "North")
    member.entity_id = "sensor.member_energy"
    array.entity_id = "sensor.array_energy"
    array_coord._inverter_data["A"]["lifetime_production_wh"] = 99000
    await component.async_add_entities([array])
    assert float(hass.states.get(array.entity_id).state) == 101.002
    member.async_get_last_sensor_data = AsyncMock(
        return_value=SimpleNamespace(native_value=100)
    )
    await component.async_add_entities([member])
    await hass.async_block_till_done()
    assert hass.states.get(array.entity_id).state == "unavailable"
    assert not member.available
    assert not array.available
    assert array.native_value is None
    assert array.extra_state_attributes["last_verified_utc"] is None
    assert EnphaseInverterArraySensor(array_coord, "West").available
    array_coord._inverter_data = {
        **array_coord._inverter_data,
        "A": {
            **array_coord._inverter_data["A"],
            "lifetime_production_wh": 100000,
            "production_verified_at": dt_util.utcnow(),
        },
    }
    array_coord.async_update_listeners()
    await hass.async_block_till_done()
    assert member.available and array.available
    assert float(hass.states.get(array.entity_id).state) == 102.002
    for entity in (member, array):
        await component.async_remove_entity(entity.entity_id)
