"""Read-only warning observations on the existing Connectivity sensor."""

from dataclasses import replace
from datetime import timedelta
import logging
from types import SimpleNamespace

from homeassistant.helpers.entity_component import EntityComponent
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.enphase_ev.const import OPT_LOCAL_GATEWAY_ENABLED
from custom_components.enphase_ev.live_status import LocalRelay
from custom_components.enphase_ev.local_controller import Controller
from custom_components.enphase_ev.local_equipment_health import equipment_attributes
from custom_components.enphase_ev.local_health import HealthFeed, parse_health
from custom_components.enphase_ev.local_meters import (
    GatewayMeter,
    MeterFault,
    discover_meters,
)
from custom_components.enphase_ev.sensor_gateway import (
    EnphaseGatewayConnectivityStatusSensor,
)

from .api_test_helpers import inverter_inventory, inverter_report_row

GATEWAY = "test-gateway"
LIVE = {"connection": {"mqtt_state": "connected"}}


@pytest.fixture
def enphase_equipment_site(freezer):
    freezer.move_to("2027-01-01 01:00:00")
    feed = HealthFeed()
    feed.sample = parse_health(GATEWAY, None, LIVE)
    return SimpleNamespace(
        config_entry=SimpleNamespace(options={OPT_LOCAL_GATEWAY_ENABLED: True}),
        live_status_runtime=SimpleNamespace(gateway_health=feed),
        inventory_view=SimpleNamespace(
            matches_monitor=lambda sn: sn == GATEWAY,
            inverter_roster=lambda: frozenset(["panel-A"]),
        ),
        include_inverters=True,
        iter_battery_serials=lambda: ["battery-A"],
    )


def _stamp():
    return int(dt_util.utcnow().timestamp())


def _battery(*rows):
    return [dict(type="ENCHARGE", devices=list(rows))]


def test_battery_transition_rejects_incomplete_payloads(
    enphase_equipment_site, freezer
):
    equipment = enphase_equipment_site.live_status_runtime.gateway_health.equipment
    roster = frozenset(enphase_equipment_site.iter_battery_serials())
    first = dt_util.utcnow().isoformat()
    device = dict(
        serial_num="battery-A",
        communicating=False,
        last_rpt_date=_stamp(),
        device_status=["envoy.global.ok", "prop.done"],
    )
    equipment.batteries(GATEWAY, _battery(device), roster)
    expected = dict(
        observed=1,
        warning_count=1,
        warnings=[
            dict(device_index=1, status="not_reporting", first_observed_utc=first)
        ],
    )
    assert equipment_attributes(enphase_equipment_site) == {
        "local_equipment": {"battery": expected}
    }
    freezer.tick(timedelta(seconds=30))
    online = dict(device, communicating=True)
    for bad in [
        None,
        _battery(),
        _battery(None),
        [dict(type="ENCHARGE", devices=None)],
        _battery(dict(online, serial_num=[])),
        _battery(online, online),
        _battery(online) * 2,
        _battery(dict(online, serial_num="wrong")),
        _battery(dict(online, communicating=1)),
        _battery(dict(online, device_status=None)),
        _battery(dict(online, device_status=[{}])),
        _battery(dict(online, last_rpt_date=True)),
        _battery(dict(online, last_rpt_date=10**500)),
        _battery(dict(online, last_rpt_date=_stamp() + 100)),
        _battery(dict(online, last_rpt_date=_stamp() - 50)),
        _battery(online),
        _battery(dict(online, last_rpt_date=_stamp(), device_status=["secret"])),
    ]:
        equipment.batteries(GATEWAY, bad, roster)
        assert (
            equipment_attributes(enphase_equipment_site)["local_equipment"]["battery"]
            == expected
        )
    freezer.tick(timedelta(seconds=30))
    assert not equipment_attributes(enphase_equipment_site)
    equipment.batteries(GATEWAY, _battery(device), roster)
    assert (
        equipment_attributes(enphase_equipment_site)["local_equipment"]["battery"]
        == expected
    )
    equipment.batteries(GATEWAY, _battery(dict(device, last_rpt_date=_stamp())), roster)
    assert (
        equipment_attributes(enphase_equipment_site)["local_equipment"]["battery"]
        == expected
    )
    freezer.tick(timedelta(seconds=10))
    recovered = dt_util.utcnow().isoformat()
    for _ in range(2):
        equipment.batteries(
            GATEWAY, _battery(dict(online, last_rpt_date=_stamp())), roster
        )
        assert equipment_attributes(enphase_equipment_site)["local_equipment"][
            "battery"
        ] == dict(
            observed=1,
            warning_count=0,
            warnings=[],
            last_recovered_utc=recovered,
            recoveries=[dict(device_index=1, recovered_utc=recovered)],
        )
        freezer.tick(timedelta(seconds=10))
    enphase_equipment_site.iter_battery_serials = lambda: []
    assert equipment_attributes(enphase_equipment_site) == {}


def test_panel_night_staleness_and_replacement(enphase_equipment_site, freezer):
    equipment = enphase_equipment_site.live_status_runtime.gateway_health.equipment
    roster = enphase_equipment_site.inventory_view.inverter_roster()
    item = inverter_report_row("panel-A", _stamp(), online=False)
    payload = inverter_inventory(item, dict(provisioned=False))
    for bad in [
        None,
        inverter_inventory(dict(item, provisioned=1)),
        inverter_inventory(dict(item, last_rpt_date=_stamp() - 1000)),
    ]:
        equipment.inverters(GATEWAY, bad, roster, daylight=True)
        assert equipment_attributes(enphase_equipment_site) == {}
    equipment.inverters(GATEWAY, payload, roster, daylight=False)
    equipment.inverters(GATEWAY, payload, roster, daylight=True)
    assert (
        equipment_attributes(enphase_equipment_site)["local_equipment"]["inverter"][
            "warning_count"
        ]
        == 1
    )
    freezer.tick(timedelta(seconds=1))
    for extra in ("prop.done", "envoy.global.ok"):
        ambiguous = dict(
            item,
            communicating=True,
            last_rpt_date=_stamp(),
            device_status=["envoy.global.ok", extra],
        )
        equipment.inverters(
            GATEWAY, inverter_inventory(ambiguous), roster, daylight=True
        )
        summary = equipment_attributes(enphase_equipment_site)["local_equipment"][
            "inverter"
        ]
        assert summary["warning_count"] == 1
        assert "last_recovered_utc" not in summary
    equipment.inverters(GATEWAY, payload, roster, daylight=False)
    assert equipment_attributes(enphase_equipment_site) == {}
    # A zero-power panel reporting normally provides no warning evidence.
    item.update(communicating=True, operating=False)
    equipment.inverters(GATEWAY, payload, roster, daylight=True)
    assert (
        equipment_attributes(enphase_equipment_site)["local_equipment"]["inverter"][
            "warning_count"
        ]
        == 0
    )
    enphase_equipment_site.include_inverters = False
    assert equipment_attributes(enphase_equipment_site) == {}
    enphase_equipment_site.include_inverters = True
    freezer.tick(timedelta(seconds=120))
    assert equipment_attributes(enphase_equipment_site) == {}
    item.update(communicating=False, last_rpt_date=_stamp())
    equipment.inverters(GATEWAY, payload, roster, daylight=True)
    enphase_equipment_site.inventory_view.inverter_roster = lambda: frozenset(["new"])
    assert equipment_attributes(enphase_equipment_site) == {}
    equipment.meters(
        "new-gateway", (GatewayMeter("production", 1, "warning", (), None, None),)
    )
    assert equipment_attributes(enphase_equipment_site) == {}


def test_summary_is_bounded_and_anonymous(enphase_equipment_site, freezer):
    equipment = enphase_equipment_site.live_status_runtime.gateway_health.equipment
    roster = frozenset(f"serial-{i}" for i in range(16))
    enphase_equipment_site.inventory_view.inverter_roster = lambda: roster
    data = inverter_inventory(
        *(inverter_report_row(key, _stamp(), False) for key in roster)
    )
    equipment.inverters(GATEWAY, data, roster, daylight=True)
    result = equipment_attributes(enphase_equipment_site)["local_equipment"]["inverter"]
    assert "serial" not in str(result)
    assert result["observed"] == result["warning_count"] == 16
    assert len(result["warnings"]) == 12
    for count in (15, 16):
        freezer.tick(timedelta(seconds=1))
        data = inverter_inventory(
            *(
                inverter_report_row(key, _stamp(), i < count)
                for i, key in enumerate(sorted(roster))
            )
        )
        equipment.inverters(GATEWAY, data, roster, daylight=True)
    result = equipment_attributes(enphase_equipment_site)["local_equipment"]["inverter"]
    assert "serial" not in str(result)
    assert len(result["recoveries"]) == 12
    latest, previous = result["recoveries"][:2]
    assert latest == dict(device_index=16, recovered_utc=dt_util.utcnow().isoformat())
    assert previous == dict(
        device_index=1,
        recovered_utc=(dt_util.utcnow() - timedelta(seconds=1)).isoformat(),
    )
    enphase_equipment_site.config_entry.options.clear()
    assert equipment_attributes(enphase_equipment_site) == {}


def test_controller_requires_unique_matching_evidence(enphase_equipment_site, freezer):
    runtime = enphase_equipment_site.live_status_runtime
    equipment = runtime.gateway_health.equipment
    runtime.local_relay = LocalRelay(GATEWAY, "on_grid", "closed", dt_util.utcnow())
    row = dict(channel_type="enpower", serial_number="control")
    members = [None, row, dict(channel_type="production")]
    enphase_equipment_site.inventory_view.type_bucket = lambda key: {"devices": members}
    reading = Controller(
        "control", _stamp(), True, ("envoy.global.ok", "prop.done"), {}
    )
    runtime.local_controller = reading
    equipment.controller(enphase_equipment_site, GATEWAY, reading)
    assert (
        equipment_attributes(enphase_equipment_site)["local_equipment"]["controller"][
            "warning_count"
        ]
        == 0
    )
    offline = replace(reading, connected=False)
    runtime.local_controller = offline
    equipment.controller(enphase_equipment_site, GATEWAY, offline)
    equipment.controller(
        enphase_equipment_site, GATEWAY, replace(reading, serial="other")
    )
    runtime.local_controller = None
    assert (
        equipment_attributes(enphase_equipment_site)["local_equipment"]["controller"][
            "warning_count"
        ]
        == 1
    )
    runtime.local_controller = reading
    members.append(row)
    assert equipment_attributes(enphase_equipment_site) == {}
    members.pop()
    row.update(last_report=_stamp() + 1)
    assert equipment_attributes(enphase_equipment_site) == {}
    row.clear()
    assert equipment_attributes(enphase_equipment_site) == {}
    members = None
    assert equipment_attributes(enphase_equipment_site) == {}
    members = [row]
    row.update(channel_type="enpower", serial_number="control")
    runtime.local_controller = replace(reading, flags=("secret",))
    equipment.controller(enphase_equipment_site, GATEWAY, runtime.local_controller)
    assert (
        equipment_attributes(enphase_equipment_site)["local_equipment"]["controller"][
            "warning_count"
        ]
        == 1
    )
    freezer.tick(timedelta(seconds=1))
    equipment.controller(
        enphase_equipment_site, GATEWAY, replace(reading, reported=_stamp())
    )
    assert (
        equipment_attributes(enphase_equipment_site)["local_equipment"]["controller"][
            "last_recovered_utc"
        ]
        == dt_util.utcnow().isoformat()
    )


@pytest.fixture
async def enphase_gateway_connectivity_sensor(
    hass,
    config_entry,
    bind_loaded_enphase_entry,
    coordinator_factory,
    monkeypatch,
    freezer,
):
    coord = coordinator_factory(serials=[])
    coord.update_interval = None
    coord.last_update_success = True
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_LOCAL_GATEWAY_ENABLED: True}
    )
    bind_loaded_enphase_entry(coord)
    coord.config_entry = config_entry
    monkeypatch.setattr(
        coord.inventory_view, "matches_monitor", lambda serial: serial == GATEWAY
    )
    component = EntityComponent(logging.getLogger(__name__), "sensor", hass)
    component._platforms["sensor"].config_entry = config_entry
    sensor = EnphaseGatewayConnectivityStatusSensor(coord)
    sensor.entity_id = "sensor.test_gateway_connectivity"
    await component.async_add_entities([sensor])
    try:
        yield coord, sensor
    finally:
        await sensor.async_remove()


async def test_connectivity_sensor_displays_fault_and_recovery(
    hass, enphase_gateway_connectivity_sensor, freezer, monkeypatch
):
    coord, sensor = enphase_gateway_connectivity_sensor
    runtime = coord.live_status_runtime
    feed = runtime.gateway_health
    meter = GatewayMeter("production", 10, "normal", (), None, None)

    def read(sample):
        runtime.set_local_power(GATEWAY, None, (sample,))
        return (
            hass.states.get(sensor.entity_id)
            .attributes.get("local_equipment", {})
            .get("production_meter")
        )

    try:
        assert read(replace(meter, flags=("no_fault",))) is None
        for flag, status in [
            ("phase_loss", "warning"),
            ("error", "error"),
            ("offline", "not_reporting"),
        ]:
            result = read(replace(meter, flags=(flag,)))
            assert result["warnings"][0]["status"] == status
            assert "last_recovered_utc" not in result
        feed.publish(parse_health(GATEWAY, None, LIVE))
        monkeypatch.setattr(
            "custom_components.enphase_ev.sensor_gateway.monitoring_only",
            lambda coord: True,
        )
        feed.publish(None)
        assert hass.states.get(sensor.entity_id).attributes["local_monitoring_only"]
        runtime.clear_local_power()
        runtime.sync_gateway(lambda: GATEWAY)

        def visible():
            return hass.states.get(sensor.entity_id).attributes.get(
                "local_equipment", {}
            )

        assert visible()["production_meter"]["warning_count"] == 1
        assert equipment_attributes(coord)["local_equipment"] == visible()
        assert read(replace(meter, flags=("secret",)))["warning_count"] == 1
        runtime.clear_local_power()
        assert equipment_attributes(coord)["local_equipment"] == visible()
        freezer.tick(timedelta(seconds=1))
        meter = replace(meter, status_received=dt_util.utcnow())
        assert read(meter)["last_recovered_utc"] == dt_util.utcnow().isoformat()
        freezer.tick(timedelta(seconds=299))
        read(meter)
        freezer.tick(timedelta(seconds=31))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()
        assert "production_meter" not in visible()
        meter = replace(meter, status_received=dt_util.utcnow())
        assert "last_recovered_utc" not in read(replace(meter, eid=11))
        runtime.clear_local_power()
        assert not visible() and not equipment_attributes(coord)
        read(meter)
        assert visible() == equipment_attributes(coord)["local_equipment"]
        assert read(replace(meter, flags=("unknown",))) is None
        assert read(meter)["warning_count"] == 0
        changes = []
        unsubscribe = feed.subscribe_equipment(
            lambda: changes.append(equipment_attributes(coord))
        )
        try:
            read(replace(meter, flags=("phase_loss",)))
            assert changes == [equipment_attributes(coord)]
            assert visible()["production_meter"]["warning_count"] == 1
            runtime.meter_observations = (replace(meter, eid=12),)
            assert not equipment_attributes(coord)
        finally:
            unsubscribe()
        runtime.sync_gateway(lambda: "replacement")
        assert not visible()
        assert equipment_attributes(coord) == {}
    finally:
        feed.publish(None)
        runtime.clear_local_power()


def test_battery_report_cadence_and_expiry(enphase_equipment_site, freezer):
    """A fresh gateway reply can repeat a healthy five-minute device report."""
    equipment = enphase_equipment_site.live_status_runtime.gateway_health.equipment
    roster = frozenset(enphase_equipment_site.iter_battery_serials())
    device = {
        "serial_num": "battery-A",
        "communicating": True,
        "last_rpt_date": _stamp() - 299,
        "device_status": ["envoy.global.ok", "prop.done"],
    }
    equipment.batteries(GATEWAY, _battery(device), roster)
    assert (
        equipment_attributes(enphase_equipment_site)["local_equipment"]["battery"][
            "observed"
        ]
        == 1
    )
    freezer.tick(timedelta(seconds=60))
    assert equipment_attributes(enphase_equipment_site) == {}
    device["last_rpt_date"] = _stamp() - 600
    equipment.batteries(GATEWAY, _battery(device), roster)
    assert equipment_attributes(enphase_equipment_site) == {}


async def test_controller_without_gateway_relay_has_no_equipment_observation(
    enphase_equipment_site,
):
    from custom_components.enphase_ev.live_status import LiveStatusRuntime

    runtime = enphase_equipment_site.live_status_runtime = LiveStatusRuntime()
    runtime.gateway_health.sample = parse_health(GATEWAY, None, LIVE)
    reading = Controller("control", _stamp(), True, ("envoy.global.ok",), {})
    try:
        runtime.set_controller(reading, {})
        assert runtime.local_controller is reading
        assert equipment_attributes(enphase_equipment_site) == {}
    finally:
        runtime.set_controller(None, {})


async def test_battery_expiry_updates_entity_without_health_poll(
    hass, enphase_gateway_connectivity_sensor, monkeypatch, freezer
):
    coord, sensor = enphase_gateway_connectivity_sensor
    monkeypatch.setattr(coord, "iter_battery_serials", lambda: ["battery-A"])
    equipment = coord.live_status_runtime.gateway_health.equipment
    row = dict(
        serial_num="battery-A",
        communicating=False,
        last_rpt_date=_stamp() - 599,
        device_status=[],
    )
    equipment.batteries(GATEWAY, _battery(row), frozenset(["battery-A"]))
    assert (
        hass.states.get(sensor.entity_id).attributes["local_equipment"]["battery"][
            "warning_count"
        ]
        == 1
    )
    freezer.tick(timedelta(seconds=1))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert "local_equipment" not in hass.states.get(sensor.entity_id).attributes


def test_battery_warning_is_independent_of_ambiguous_and_expired_peers(
    enphase_equipment_site, freezer
):
    equipment = enphase_equipment_site.live_status_runtime.gateway_health.equipment
    roster = frozenset(["battery-A", "battery-B"])
    enphase_equipment_site.iter_battery_serials = lambda: roster
    a = dict(
        serial_num="battery-A",
        communicating=False,
        last_rpt_date=_stamp(),
        device_status=[],
    )
    b = dict(
        a, serial_num="battery-B", communicating=True, device_status=["envoy.global.ok"]
    )

    def observe(first, second):
        equipment.batteries(GATEWAY, _battery(first, second), roster)
        return equipment_attributes(enphase_equipment_site)["local_equipment"][
            "battery"
        ]

    assert observe(a, b)["warning_count"] == 1
    freezer.tick(timedelta(seconds=30))
    b["communicating"] = False
    # A's status flipped without an advancing device timestamp.
    ambiguous = dict(a, communicating=True, device_status=["envoy.global.ok"])
    assert observe(ambiguous, b)["warning_count"] == 2
    freezer.tick(timedelta(seconds=30))
    for invalid in (
        ambiguous,
        dict(ambiguous, last_rpt_date=a["last_rpt_date"] - 1),
        dict(ambiguous, device_status=["unrecognized"]),
        dict(ambiguous, last_rpt_date=_stamp() - 600),
        dict(ambiguous, last_rpt_date=None),
    ):
        summary = observe(invalid, b)
        assert summary["observed"] == summary["warning_count"] == 1
        assert summary["warnings"][0]["device_index"] == 2
    b.update(communicating=True, last_rpt_date=_stamp())
    result = observe(ambiguous, b)
    assert result["last_recovered_utc"] == dt_util.utcnow().isoformat()
    assert result["observed"] == 1
    assert observe(dict(ambiguous, last_rpt_date=_stamp()), b)["observed"] == 2


async def test_mixed_meter_recovery_survives_missed_poll(
    enphase_gateway_connectivity_sensor, freezer
):
    coord, _ = enphase_gateway_connectivity_sensor
    runtime = coord.live_status_runtime
    config = [
        dict(
            measurementType=kind,
            state="enabled",
            eid=eid,
            meteringStatus="normal",
            statusFlags=["phase_loss"],
        )
        for eid, kind in enumerate(("production", "net-consumption"), 1)
    ]

    def observe():
        with pytest.raises(MeterFault) as fault:
            discover_meters(config, True)
        runtime.gateway_health.equipment.retire_meters(GATEWAY, fault.value.disabled)
        runtime.set_local_power(GATEWAY, None, fault.value.meters)
        return equipment_attributes(coord)["local_equipment"]

    try:
        assert observe()["production_meter"]["warning_count"] == 1
        freezer.tick(timedelta(seconds=1))
        config[0]["statusFlags"] = []
        current = observe()
        assert (
            current["production_meter"]["last_recovered_utc"]
            == dt_util.utcnow().isoformat()
        )
        assert [m.kind for m in runtime.local_meters] == ["consumption"]
        assert not runtime.has_local_power
        runtime.clear_local_power()
        remaining = equipment_attributes(coord)["local_equipment"]
        assert "production_meter" not in remaining
        assert remaining["consumption_meter"]["warning_count"] == 1
        missing = config.pop()
        assert observe()["consumption_meter"]["warning_count"] == 1
        config.append(missing)
        config[1]["state"] = "disabled"
        config[0]["statusFlags"] = ["phase_loss"]
        assert list(observe()) == ["production_meter"]
        assert observe()["production_meter"]["warning_count"] == 1
        freezer.tick(timedelta(seconds=1))
        config[0]["statusFlags"] = []
        assert (
            observe()["production_meter"]["last_recovered_utc"]
            == dt_util.utcnow().isoformat()
        )
        assert not runtime.has_local_power and not runtime.local_meters
        runtime.clear_local_power()
        assert not equipment_attributes(coord)
    finally:
        runtime.clear_local_power()
