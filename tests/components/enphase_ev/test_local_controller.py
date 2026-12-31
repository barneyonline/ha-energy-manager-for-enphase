"""Controller and dry-contact presentation on the existing gateway entities."""

import asyncio
from dataclasses import replace
import logging
import time
from types import SimpleNamespace

from homeassistant.helpers.entity_component import EntityComponent
import pytest

from custom_components.enphase_ev.local_controller import (
    contacts,
    controller,
    match_terminals,
)
from custom_components.enphase_ev.live_status import LocalRelay
from custom_components.enphase_ev.sensor_gateway import (
    EnphaseSystemControllerInventorySensor,
    EnphaseDryContactsInventorySensor,
)


def report(**changes):
    device = dict(
        serial_num="SC-1",
        last_rpt_date=int(time.time()),
        communicating=True,
        device_status=["envoy.global.ok", "prop.done"],
        admin_state_str="ENPWR_STATE_OPER_CLOSED",
        Enpwr_grid_mode="multimode-ongrid",
        mains_admin_state="closed",
    )
    return [dict(type="ENCHARGE"), dict(type="ENPOWER", devices=[device | changes])]


def test_invalid_controller_and_contact_reports():
    for payload in (
        None,
        [],
        report() * 2,
        report(serial_num=""),
        report(last_rpt_date=True),
        report(last_rpt_date=0),
        report(last_rpt_date=1),
        report(communicating=1),
        report(device_status=[None]),
        report(device_status=None),
    ):
        assert controller(payload) is None
    row = {"id": "NC1", "status": "open", "type": "LOAD"}
    for data in (
        None,
        {"dry_contacts": {}},
        {"dry_contacts": [row, row]},
        {"dry_contacts": [None]},
        {"dry_contacts": [{"id": "other"}]},
        {"err": 1, "dry_contacts": [row]},
    ):
        assert contacts(data, {"dry_contacts": [row]}) == {}
    assert match_terminals(
        [{"id": "NC1", "uid": "one"}, {"uid": "two"}],
        [{"uid": "one", "contact_id": "NO1"}, {"uid": "two", "contact_id": "no2"}],
    ) == [None, "NO2"]


def test_settings_for_missing_load_still_claim_terminal():
    rows = [dict(uid=uid, contact_id="NC1") for uid in ("A", "B")]
    for order in (rows, rows[::-1]):
        assert match_terminals([{"uid": "A"}], order) == [None]
    assert match_terminals([{"uid": "A"}], [rows[0], rows[0], {"name": "NC1"}]) == [
        "NC1"
    ]


def test_conflicting_terminal_claims():
    members = [
        {"name": "NC1", "meter_type": "NO2"},
        {"contact_id": "NC1"},
        {"type": "NO2"},
        {"meter_type": "NC2"},
        {"type": "NO1"},
    ]
    assert match_terminals(
        [{"uid": "A", "contact_id": "NC1"}, {"uid": "B", "contact_id": "NO1"}],
        [{"uid": "B", "contact_id": "NC1"}],
    ) == [None, None]
    assert match_terminals([{"name": "Pool"}], [{"uid": "unknown"}]) == [None]
    assert match_terminals(members, []) == [None, None, None, "NC2", "NO1"]
    assert match_terminals(
        [{"name": "Pool", "id": "NC1"}, {"name": "Pump", "id": "NO1"}],
        [{"configured_name": "Pump", "contact_id": "NC1"}],
    ) == [None, None]


@pytest.mark.parametrize("serial", [{}, {"serial_number": "shared"}])
def test_settings_with_distinct_channels(serial):
    members = [dict(serial, channel_type=f"dry_contact_{i}") for i in (1, 2)]
    settings = [
        dict(row, contact_id=key)
        for row, key in zip(members, ("NC1", "NO1"), strict=True)
    ]
    assert match_terminals(members, settings[::-1]) == ["NC1", "NO1"]


async def test_diagnostics_keep_deadline_when_live_power_stops():
    from custom_components.enphase_ev.live_status import LiveStatusRuntime

    runtime = LiveStatusRuntime()
    runtime._set_live_power_active(True)
    loop = asyncio.get_running_loop()
    started = loop.time()
    task = asyncio.create_task(
        runtime.wait_for_local_poll(started, deadline=started + 0.02)
    )
    await asyncio.sleep(0)
    runtime._set_live_power_active(False)
    await asyncio.wait_for(task, 1)


def assigned():
    states = {
        "dry_contacts": [
            {"id": "NC1", "status": "closed"},
            {"id": "NO1", "status": "open"},
        ]
    }
    config = {
        "dry_contacts": [
            {"id": "NO1", "type": "NONE"},
            {
                "id": "NC1",
                "type": "LOAD",
                "mode": "manual",
                "grid_action": "apply",
                "micro_grid_action": "shed",
                "manual_override": True,
                "override": "false",
                "priority": 1,
                "soc_low": 30,
                "soc_high": 102,
                "essential_start_time": 21600,
                "essential_end_time": 82800,
            },
        ]
    }
    values = contacts(states, config)
    assert list(values) == ["NC1"]
    assert "soc_high" not in values["NC1"]
    return values


@pytest.fixture
async def controller_site(
    hass, config_entry, bind_loaded_enphase_entry, coordinator_factory, request
):
    enabled = getattr(request, "param", True)
    from custom_components.enphase_ev.const import OPT_LOCAL_GATEWAY_ENABLED

    coord = coordinator_factory(serials=[])
    coord.update_interval = None
    coord.last_update_success = True
    if enabled:
        hass.config_entries.async_update_entry(
            config_entry, options={OPT_LOCAL_GATEWAY_ENABLED: True}
        )
        bind_loaded_enphase_entry(coord)
        coord.config_entry = config_entry
    member = dict(
        name="System Controller",
        channel_type="enpower",
        serial_number="SC-1",
        statusText="Warning",
        last_report=int(time.time()) - 500,
    )
    load = dict(
        name="Dry Contact 1", channel_type="NC1", contact_id="NC1", statusText="Open"
    )

    def inventory(*loads, controllers=None):
        coord.inventory_runtime._set_type_device_buckets(
            {
                "envoy": {"count": 1, "devices": controllers or [member]},
                "dry_contact": {"count": len(loads), "devices": list(loads)},
            },
            ["envoy", "dry_contact"],
        )

    inventory(load)
    component = EntityComponent(logging.getLogger(__name__), "sensor", hass)
    component._platforms["sensor"].config_entry = config_entry if enabled else None
    system = EnphaseSystemControllerInventorySensor(coord)
    dry = EnphaseDryContactsInventorySensor(coord)
    for entity, name in ((system, "system"), (dry, "dry")):
        entity._attr_entity_registry_enabled_default = True
        entity.entity_id = f"sensor.test_{name}"
    await component.async_add_entities([system, dry])
    assert system.native_value == "Warning"
    assert dry.native_value == "Open"
    runtime = coord.live_status_runtime
    reading = controller(report())
    if enabled:
        runtime.set_local_relay(
            LocalRelay.from_payload(
                "gw",
                {
                    "mains_oper_state": "closed",
                    "der1_state": 1,
                    "der2_state": 0,
                    "der3_state": False,
                },
            )
        )
        runtime.set_controller(reading, assigned())
    yield SimpleNamespace(
        coord=coord,
        inventory=inventory,
        load=load,
        member=member,
        runtime=runtime,
        reading=reading,
        system=system,
        dry=dry,
    )
    if enabled:
        runtime.clear_local_relay()
    await system.async_remove()
    await dry.async_remove()
    if enabled:
        assert not runtime.controller_requested


@pytest.mark.parametrize("controller_site", [False], indirect=True)
async def test_cloud_controller_without_local_access(hass, controller_site):
    inventory = controller_site.inventory
    coord = controller_site.coord
    dry = controller_site.dry
    inventory(dict(name="NC1", displayName="Pool"))
    coord.battery_runtime.parse_dry_contact_settings_payload(
        {"contacts": [dict(name="NC1", mode="manual")]}
    )
    assert dry.extra_state_attributes["control_mode"] == "manual"
    coord.battery_runtime.parse_dry_contact_settings_payload({"contacts": []})


async def test_controller_and_load_state(hass, controller_site):
    system = controller_site.system
    dry = controller_site.dry
    reading = controller_site.reading
    load = controller_site.load
    assert hass.states.get(system.entity_id).state == "Normal"
    attrs = system.extra_state_attributes
    assert attrs["source"] == "local_gateway"
    assert attrs["connected"] and attrs["mains_oper_state"] == "closed"
    assert attrs["der1_state"] == 1 and "der3_state" not in attrs
    assert attrs["device_status"] == list(reading.flags)
    assert hass.states.get(dry.entity_id).state == "Closed"
    assert dry.extra_state_attributes["relay_state"] == "closed"
    detail = dry.extra_state_attributes["contacts"][0]
    assert detail["status_raw"] == "Open"
    assert detail["properties"] == load
    assert detail["status_text"] == "Closed"
    assert detail["micro_grid_action"] == "shed"
    assert dry.extra_state_attributes["control_mode"] == "manual"
    assert detail["override"] is False and detail["manual_override"] is True
    assert load["statusText"] == "Open"
    runtime = controller_site.runtime
    source = assigned()
    runtime.set_controller(reading, source)
    source["NC1"]["relay_state"] = "open"
    assert dry.native_value == "Closed"
    controller_site.coord.last_success_utc = None
    controller_site.coord.last_update_success = False
    assert system.available and dry.available
    runtime.clear_local_relay()
    assert not system.available and not dry.available


async def test_controller_identity(hass, controller_site):
    inventory = controller_site.inventory
    load = controller_site.load
    member = controller_site.member
    system = controller_site.system
    dry = controller_site.dry
    inventory(
        load,
        controllers=[dict(name="Load Controller", serial_number="OTHER"), member],
    )
    assert system.extra_state_attributes["serial_number"] == "SC-1"
    assert dry.native_value == "Closed"
    for channel in ({"channelType": "enpower"}, {"meter_type": "IQ System Controller"}):
        inventory(load, controllers=[dict(channel, serial_number="SC-1")])
        assert system.extra_state_attributes["serial_number"] == "SC-1"
        assert dry.native_value == "Closed"
    for controllers in (
        [member, dict(member, serial_number="SC-2")],
        [member, dict(channelType="enpower", serial_number="SC-2")],
        [dict(member, sn="SC-2")],
    ):
        inventory(load, controllers=controllers)
        assert system.native_value == "Warning"
        assert dry.native_value == "Open"


async def test_conflicting_cloud_settings(hass, controller_site):
    coord = controller_site.coord
    inventory = controller_site.inventory
    dry = controller_site.dry

    def assert_conflict(rows):
        for order in (rows, rows[::-1]):
            coord.battery_runtime.parse_dry_contact_settings_payload(
                {"contacts": order}
            )
            assert dry.native_value == "Open"
            assert all(
                "relay_state" not in row
                for row in dry.extra_state_attributes["contacts"]
            )
        coord.battery_runtime.parse_dry_contact_settings_payload({"contacts": []})

    inventory(dict(name="NC1", load_name="Pool", statusText="Open"))
    coord.battery_runtime.parse_dry_contact_settings_payload(
        {"contacts": [dict(contact_id="NC1", mode="manual")]}
    )
    assert dry.native_value == "Closed"
    inventory(dict(name="Pool", statusText="Open"))
    rows = [dict(name="Pool", contact_id=key, mode="manual") for key in ("NC1", "NO1")]
    coord.battery_runtime.parse_dry_contact_settings_payload({"contacts": rows[:1]})
    assert dry.native_value == "Closed"
    assert_conflict(rows)
    assert_conflict(
        [dict(name="Pool", contact_id="NC1", contactId="NO1", mode="manual")]
    )
    assert_conflict([dict(name="Pool", contact_id="NC1", terminal="NO1")])
    inventory(
        dict(name="Pool", statusText="Open"), dict(name="Pump", statusText="Open")
    )
    contradictory = [dict(configured_name="Pool", name="Pump", contact_id="NC1")]
    assert_conflict(contradictory)
    for label in ("Pool", "Pump"):
        inventory(dict(name=label, statusText="Open"))
        assert_conflict(contradictory)
    inventory(
        dict(contact_id="A", statusText="Open"),
        dict(contact_id="B", statusText="Open"),
    )
    for left, right in (("A", "B"), ("B", "A")):
        assert_conflict([dict(contact_id=left, contactId=right, terminal="NC1")])
        assert_conflict([dict(channel_type=left, channelType=right, terminal="NC1")])
    inventory(dict(contact_id="A", contactId="B", terminal="NC1", statusText="Open"))
    assert dry.native_value == "Open"
    inventory(
        dict(name="NC1", load_name="Pool", statusText="Open"),
        dict(name="NO1", load_name="Pump", statusText="Open"),
    )
    assert_conflict([dict(name="Pump", contact_id="NC1")])
    assert_conflict([dict(name="NC1", load_name="Pump")])
    inventory(
        dict(device_uid="A", statusText="Open"),
        dict(device_uid="B", statusText="Open"),
    )
    assert_conflict([dict(device_uid="A", deviceUid="B", contact_id="NC1")])
    inventory(dict(name="NC1", serial_number="A", serial="B", statusText="Open"))
    assert dry.native_value == "Open"
    inventory(dict(name="NC1", uid="A", statusText="Open"))
    assert_conflict(
        [dict(uid="A", contact_id="NO1"), dict(uid="other", contact_id="NC2")]
    )
    assert_conflict(
        [dict(uid="other", contact_id="NC1"), dict(uid="other", contact_id="NC2")]
    )


async def test_mirrored_loads(hass, controller_site):
    inventory = controller_site.inventory
    member = controller_site.member
    dry = controller_site.dry
    inventory(
        dict(name="Pool", channelType="NC1", load_name="Pool"),
        controllers=[member, dict(name="Pool", channel_type="NC1")],
    )
    assert dry.extra_state_attributes["member_count"] == 1
    assert dry.native_value == "Closed"
    for blank in (None, "   "):
        mirrors = [
            dict(channel_type="NC1", terminal=value, statusText="Open")
            for value in (blank, "NO1")
        ]
        for order in (mirrors, mirrors[::-1]):
            inventory(*order)
            assert dry.native_value == "Open"
            assert "relay_state" not in dry.extra_state_attributes


async def test_sibling_loads(hass, controller_site):
    inventory = controller_site.inventory
    coord = controller_site.coord
    runtime = controller_site.runtime
    reading = controller_site.reading
    dry = controller_site.dry
    siblings = [
        dict(name=label, serial_number="shared", contact_id=key)
        for label, key in (("Pool", "NC1"), ("Pump", "NO1"))
    ]
    inventory(*siblings)
    runtime.set_controller(
        reading, {**assigned(), "NO1": {"relay_state": "open", "terminal": "NO1"}}
    )
    for order in (siblings, siblings[::-1]):
        coord.battery_runtime.parse_dry_contact_settings_payload({"contacts": order})
        assert {
            row["name"]: row["relay_state"]
            for row in dry.extra_state_attributes["contacts"]
        } == {"Pool": "closed", "Pump": "open"}

    inventory(siblings[0])
    assert dry.extra_state_attributes["contacts"][0]["relay_state"] == "closed"


async def test_duplicate_assignments(hass, controller_site):
    inventory = controller_site.inventory
    load = controller_site.load
    coord = controller_site.coord
    dry = controller_site.dry
    inventory(dict(load, statusText="   ", status="Error"))
    assert dry.native_value == "Error"
    for alias in ("name", "iqer_uid", "display_name"):
        duplicates = [
            {"contact_id": "NC1", "statusText": "Open", alias: label}
            for label in ("Pool", "Pump")
        ]
        for order in (duplicates, duplicates[::-1]):
            valid, grouped, _ = (
                coord.inventory_runtime._parse_devices_inventory_payload(
                    {
                        "result": [
                            {
                                "type": "drycontactloads",
                                "devices": [*order, order[0]],
                            }
                        ]
                    }
                )
            )
            assert valid
            inventory(*grouped["dry_contact"]["devices"])
            assert dry.extra_state_attributes["member_count"] == 2
            assert dry.native_value == "Open"
            assert all(
                "relay_state" not in row
                for row in dry.extra_state_attributes["contacts"]
            )


async def test_contact_health_and_partial_settings(hass, controller_site):
    inventory = controller_site.inventory
    load = controller_site.load
    dry = controller_site.dry
    runtime = controller_site.runtime
    reading = controller_site.reading
    partial = assigned()
    del partial["NC1"]["mode"]
    runtime.set_controller(reading, partial)
    assert "control_mode" not in dry.extra_state_attributes
    inventory(dict(name="NC1", load_name="Aux Load", statusText="Normal"))
    assert dry.native_value == "Normal"
    assert dry.extra_state_attributes["relay_state"] == "closed"
    inventory(
        dict(load, statusText="Error"),
        dict(load, channel_type="NO1", contact_id="NO1"),
    )
    assert dry.native_value == "Error | Open"
    assert dry.extra_state_attributes["contacts"][0]["relay_state"] == "closed"
    inventory(load, dict(load, serial_number="other", device_uid="other"))
    assert dry.native_value == "Open"


async def test_controller_fallback(hass, controller_site):
    inventory = controller_site.inventory
    load = controller_site.load
    member = controller_site.member
    runtime = controller_site.runtime
    dry = controller_site.dry
    system = controller_site.system
    reading = controller_site.reading
    for invalid in (replace(reading, serial="other"), replace(reading, reported=1)):
        runtime.set_controller(invalid, assigned())
        assert "source" not in dry.extra_state_attributes
        assert system.native_value == "Warning"
    runtime.set_controller(replace(reading, flags=("unknown",)), {})
    assert system.native_value == "Warning"
    runtime.set_controller(replace(reading, connected=False), {})
    assert system.native_value == "Offline"
    runtime.set_controller(reading, assigned())
    member["last_reported_at"] = reading.reported + 1
    inventory(load)
    assert system.native_value == "Warning"
    assert dry.native_value == "Open"
    del member["last_reported_at"]
    member["last_report"] = reading.reported + 1
    inventory(load)
    assert system.native_value == "Warning"
    runtime.clear_local_relay()
    assert hass.states.get(dry.entity_id).state == "Open"


@pytest.mark.parametrize("label", [{"configured_name": "Pump"}, {}])
def test_missing_sibling_cannot_claim_load_by_serial(label):
    assert match_terminals(
        [{"name": "Pool", "serial_number": "shared"}],
        [dict(label, serial_number="shared", contact_id="NC1")],
    ) == [None]


def test_category_and_blank_alias_cannot_authorize_contact_match():
    assert match_terminals(
        [{"name": "Pool", "type": "dryContactLoads"}],
        [{"configured_name": "Pump", "type": "dryContactLoads", "contact_id": "NC1"}],
    ) == [None]
    assert match_terminals(
        [{"name": "NC1", "serial_number": " ", "serial": "A"}],
        [{"contact_id": "NC1", "serial_number": "B"}],
    ) == [None]


def test_load_uid_with_inconsistent_names():
    assert match_terminals(
        [{"name": "Pool", "uid": "A"}],
        [{"configured_name": "Pump", "uid": "A", "contact_id": "NC1"}],
    ) == [None]


@pytest.mark.parametrize("second", ["NC1", "NO1"])
async def test_envoy_contact_inventory(controller_site, second):
    site = controller_site
    rows = [
        dict(channel_type=channel, serial_number="shared", name=name, statusText="Open")
        for channel, name in (("NC1", "Pool"), (second, "Pump"))
    ]
    for order in (rows, rows[::-1]):
        valid, grouped, _ = (
            site.coord.inventory_runtime._parse_devices_inventory_payload(
                {"result": [{"type": "envoy", "devices": order}]}
            )
        )
        assert valid
        site.inventory(controllers=[site.member, *grouped["envoy"]["devices"]])
        contacts = site.dry.extra_state_attributes["contacts"]
        assert len(contacts) == 2
        if second == "NC1":
            assert all("relay_state" not in row for row in contacts)
        else:
            assert any(row.get("relay_state") == "closed" for row in contacts)


async def test_duplicate_controller_freshness(controller_site):
    site = controller_site
    latest = dict(site.member, last_report=site.reading.reported + 1)
    for other in (site.member, dict(site.member, last_report=None)):
        for order in ([other, latest], [latest, other]):
            valid, grouped, _ = (
                site.coord.inventory_runtime._parse_devices_inventory_payload(
                    {"result": [{"type": "envoy", "devices": order}]}
                )
            )
            assert valid
            controllers = grouped["envoy"]["devices"]
            assert len(controllers) == 1
            assert controllers[0]["last_report"] == latest["last_report"]
            site.inventory(site.load, controllers=controllers)
            assert site.dry.native_value == "Open"


async def test_conflicting_controller_mirrors(controller_site):
    site = controller_site
    older = dict(site.member, sn="SC-2", last_report=site.reading.reported - 2)
    newer = dict(site.member, last_report=site.reading.reported - 1)
    for order in ([older, newer], [newer, older]):
        valid, grouped, _ = (
            site.coord.inventory_runtime._parse_devices_inventory_payload(
                {"result": [{"type": "envoy", "devices": order}]}
            )
        )
        assert valid
        site.inventory(site.load, controllers=grouped["envoy"]["devices"])
        assert site.dry.native_value == "Open"
        assert site.system.native_value == "Warning"
