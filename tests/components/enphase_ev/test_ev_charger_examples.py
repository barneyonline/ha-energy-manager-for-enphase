"""Run the published IQ EV Charger automations in Home Assistant."""

import re
from datetime import timedelta
from pathlib import Path
from unittest.mock import ANY, AsyncMock

import pytest
import yaml
from homeassistant.components.switch import DATA_COMPONENT
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed, async_mock_service

from custom_components.enphase_ev.switch import ChargingSwitch
from tests.components.enphase_ev.random_ids import RANDOM_SERIAL

GUIDE = Path(__file__).parents[3] / "docs/ev-charger-automations.md"
SWITCH = "switch.garage_charging"
PLUG = "binary_sensor.garage_vehicle_connection"
CHARGING = "binary_sensor.garage_charging"
SESSION = "sensor.garage_last_session"
STATUS = "sensor.enphase_cloud_service_status"


@pytest.fixture
async def load_enphase_example(hass, freezer, tmp_path):
    """Load one published example and record its actions."""
    # Home Assistant copies its default blueprints into the config directory.
    hass.config.config_dir = str(tmp_path)

    async def setup(alias, at, *, real_switch=False):
        snippets = re.findall(r"```yaml\n(.*?)```", GUIDE.read_text("utf-8"), re.S)
        config = {item["alias"]: item for item in map(yaml.safe_load, snippets)}
        assert len(config) == 4
        freezer.move_to(at)
        calls = [
            async_mock_service(hass, *service)
            for service in (
                ("persistent_notification", "create"),
                ("switch", "turn_on"),
                ("switch", "turn_off"),
            )
            if not real_switch or service[0] != "switch"
        ]
        assert await async_setup_component(
            hass, "automation", {"automation": [config[alias]]}
        )
        await hass.async_block_till_done()
        assert len(hass.states.async_entity_ids("automation")) == 1
        return calls

    yield setup
    await hass.services.async_call(
        "automation", "turn_off", {"entity_id": "all"}, blocking=True
    )


@pytest.fixture
def advance_enphase_time(hass, freezer):
    async def advance(delta):
        freezer.tick(delta)
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()

    return advance


@pytest.fixture(autouse=True)
async def enphase_utc(hass):
    await hass.config.async_set_time_zone("UTC")


@pytest.mark.parametrize(
    ("plugged", "count"), [("off", 1), ("on", 0), ("unknown", 0), ("unavailable", 0)]
)
async def test_plug_in_reminder(
    hass, load_enphase_example, advance_enphase_time, plugged, count
):
    hass.states.async_set(PLUG, plugged)
    notify, *_ = await load_enphase_example(
        "Garage charger plug-in reminder", "2027-01-01 20:59:30"
    )
    await advance_enphase_time(timedelta(minutes=1))
    assert len(notify) == count


@pytest.mark.parametrize(
    ("plugged", "switch", "count"),
    [("on", "off", 1), ("on", "on", 0), ("off", "off", 0), ("unavailable", "off", 0)],
)
async def test_overnight_start(
    hass, load_enphase_example, advance_enphase_time, plugged, switch, count
):
    hass.states.async_set(PLUG, plugged)
    hass.states.async_set(SWITCH, switch)
    _, start, stop = await load_enphase_example(
        "Garage overnight charging", "2027-01-01 21:59:30"
    )
    await advance_enphase_time(timedelta(minutes=1))
    assert len(start) == count
    assert not stop


@pytest.mark.parametrize(
    ("at", "before", "count"),
    [
        ("2027-01-01 23:30:00", "off", 1),
        ("2027-01-02 05:30:00", "off", 1),
        ("2027-01-01 12:00:00", "off", 0),
        ("2027-01-01 23:30:00", "unavailable", 0),
    ],
)
async def test_overnight_late_plug_in(hass, load_enphase_example, at, before, count):
    hass.states.async_set(PLUG, before)
    hass.states.async_set(SWITCH, "off")
    _, start, _ = await load_enphase_example("Garage overnight charging", at)
    hass.states.async_set(PLUG, "on")
    await hass.async_block_till_done()
    assert len(start) == count


@pytest.mark.parametrize(
    ("plugged", "switch", "count"),
    [
        ("on", "on", 1),
        ("on", "off", 1),  # A suspended EVSE can resume unless explicitly stopped.
        ("off", "off", 1),
        ("unknown", "off", 1),
        ("on", "unknown", 0),
        ("on", "unavailable", 0),
    ],
)
async def test_overnight_stop(
    hass, load_enphase_example, advance_enphase_time, plugged, switch, count
):
    hass.states.async_set(PLUG, plugged)
    hass.states.async_set(SWITCH, switch)
    _, start, stop = await load_enphase_example(
        "Garage overnight charging", "2027-01-02 05:59:30"
    )
    await advance_enphase_time(timedelta(minutes=1))
    assert len(stop) == count
    for call in stop:
        assert call.data["entity_id"] == [SWITCH]
    assert not start


async def test_suspended_charger_stop(
    hass, coordinator_factory, load_enphase_example, advance_enphase_time
):
    """Stop a suspended session through the actual Home Assistant switch."""
    await load_enphase_example(
        "Garage overnight charging", "2027-01-02 05:59:30", real_switch=True
    )
    assert await async_setup_component(hass, "switch", {})
    coord = coordinator_factory()
    coord.data[RANDOM_SERIAL].update(
        charging=False, plugged=True, connector_status="SUSPENDED_EVSE"
    )
    coord.client.stop_charging = AsyncMock(return_value=None)
    coord.async_start_streaming = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    switch = ChargingSwitch(coord, RANDOM_SERIAL)
    switch.entity_id = SWITCH
    await hass.data[DATA_COMPONENT].async_add_entities([switch])
    coord.set_desired_charging(RANDOM_SERIAL, True)
    hass.states.async_set(PLUG, "on")
    assert hass.states.is_state(SWITCH, "off")
    await advance_enphase_time(timedelta(minutes=1))
    coord.client.stop_charging.assert_awaited_once_with(RANDOM_SERIAL, on_dispatch=ANY)
    assert coord.get_desired_charging(RANDOM_SERIAL) is False


async def test_charging_finished(hass, load_enphase_example, advance_enphase_time):
    hass.states.async_set(CHARGING, "on")
    hass.states.async_set(SESSION, "7.5", {"unit_of_measurement": "kWh"})
    notify, *_ = await load_enphase_example(
        "Garage charging finished", "2027-01-01 12:00:00"
    )
    hass.states.async_set(CHARGING, "off")
    await advance_enphase_time(timedelta(minutes=5))
    hass.states.async_set(CHARGING, "on")
    await advance_enphase_time(timedelta(minutes=10))
    assert not notify
    hass.states.async_set(CHARGING, "off")
    await advance_enphase_time(timedelta(minutes=10, seconds=1))
    assert len(notify) == 1
    assert "Last session: 7.5 kWh" in notify[0].data["message"]


@pytest.mark.parametrize(
    ("initial", "status"),
    [("degraded", "degraded"), ("outage", "outage"), ("outage", "recovering")],
)
async def test_service_problem(
    hass, load_enphase_example, advance_enphase_time, initial, status
):
    hass.states.async_set(STATUS, "ok")
    notify, *_ = await load_enphase_example(
        "Enphase service problem", "2027-01-01 12:00:00"
    )
    hass.states.async_set(
        STATUS,
        initial,
        {"degraded_services": ["tariff", "charger_status", "scheduler"]},
    )
    await advance_enphase_time(timedelta(minutes=29))
    assert not notify
    hass.states.async_set(
        STATUS, status, {"degraded_services": ["charger_status", "scheduler"]}
    )
    await advance_enphase_time(timedelta(minutes=2))
    assert len(notify) == 1
    message = notify[0].data["message"].replace("\n", " ")
    assert f"{status}. charger_status, scheduler" in message
    assert "tariff" not in message


@pytest.mark.parametrize("status", ["ok", "recovering", "unknown", "unavailable"])
async def test_service_problem_clears(
    hass, load_enphase_example, advance_enphase_time, status
):
    hass.states.async_set(STATUS, "ok")
    notify, *_ = await load_enphase_example(
        "Enphase service problem", "2027-01-01 12:00:00"
    )
    hass.states.async_set(STATUS, "outage")
    await advance_enphase_time(timedelta(minutes=29))
    hass.states.async_set(STATUS, status, {"degraded_services": []})
    await advance_enphase_time(timedelta(minutes=32))
    assert not notify
