"""Automatic Live Power from accepted commands and fresh EVSE transitions."""

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import ANY, AsyncMock, Mock

import aiohttp
import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from custom_components.enphase_ev import _async_update_listener
from custom_components.enphase_ev.api_client import evse_surface
from custom_components.enphase_ev.cloud_incident import CloudIncident
from custom_components.enphase_ev.control_updates import ControlUpdate
from custom_components.enphase_ev.options_flow import OptionsFlowHandler
from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData
from custom_components.enphase_ev.switch import LivePowerSwitch

from .random_ids import RANDOM_SERIAL, RANDOM_SERIAL_ALT

OPTION = "evse_auto_live_power"


async def test_auto_live_power_option(hass, config_entry):
    handler = OptionsFlowHandler(config_entry)
    handler.hass = hass
    form = await handler.async_step_features()
    values = form["data_schema"]({"device_features": {}, "advanced_features": {}})
    assert values["device_features"][OPTION] is False
    values["device_features"][OPTION] = True
    assert (await handler.async_step_features(values))["data"][OPTION] is True


@pytest.fixture
def live_site(hass, coordinator_factory, config_entry, monkeypatch):
    coord = coordinator_factory()
    hass.config_entries.async_update_entry(config_entry, options={OPTION: True})
    coord.config_entry = config_entry
    runtime = config_entry.runtime_data = EnphaseRuntimeData(coord)
    monkeypatch.setattr(coord.inventory_view, "primary_gateway_serial", lambda: "GW")
    runtime.live_status.configure_fields(frozenset({"grid_w"}))
    runtime.live_status.subscribe("grid_power", Mock(), Mock(return_value=None))
    coord.client.status = AsyncMock()
    coord.client.charger_auth_settings = AsyncMock(return_value=[])
    coord.client.green_charging_settings = AsyncMock(return_value=[])
    coord.client.charger_config = AsyncMock(return_value=[])
    coord.summary.async_fetch = AsyncMock(return_value=[])
    coord.energy._async_refresh_site_energy = AsyncMock()

    async def stream(serial, receive, ended, set_deadline, **kwargs):
        set_deadline(asyncio.get_running_loop().time() + 60)
        await asyncio.Event().wait()

    coord.client.stream_live_power = AsyncMock(side_effect=stream)
    return runtime


async def refresh(runtime, charging, *, response_ts=None, **fields):
    coord = runtime.coordinator
    coord.client.status.return_value = {
        "ts": response_ts,
        "evChargerData": [{"sn": RANDOM_SERIAL, "charging": charging, **fields}],
    }
    await coord.async_refresh()
    assert coord.last_update_success
    await asyncio.sleep(0)


@pytest.mark.parametrize("initial", [True, False])
async def test_auto_live_power_transition(live_site, initial):
    runtime = live_site
    switch = LivePowerSwitch(runtime)
    try:
        await refresh(runtime, initial)
        assert not switch.is_on
        await refresh(runtime, not initial)
        assert switch.is_on
        deadline = runtime.live_status.live_power_ends_at
        assert deadline is not None
        await refresh(runtime, initial)
        assert runtime.live_status.live_power_ends_at == deadline
        await switch.async_turn_off()
        await refresh(runtime, initial)
        assert not switch.is_on
        runtime.coordinator.client.stream_live_power.assert_awaited_once()
    finally:
        await runtime.live_status.async_stop()


async def test_unplug_alone_confirms_stop(live_site):
    try:
        await refresh(live_site, True)
        await refresh(live_site, None, pluggedIn=False)
        live_site.coordinator.client.stream_live_power.assert_awaited_once()
    finally:
        await live_site.live_status.async_stop()


async def test_stream_throttle_defers_scheduled_samples(live_site):
    coord = live_site.coordinator
    live = live_site.live_status
    coord.client.stream_live_power.side_effect = aiohttp.ClientResponseError(
        Mock(), (), status=503, headers={"Retry-After": "240"}
    )
    sample = AsyncMock(return_value=None)
    try:
        await refresh(live_site, False)
        await refresh(live_site, True)
        await live._task
        live.start_sampling(
            coord.hass, lambda: "GW", sample, interval=timedelta(seconds=30)
        )
        await asyncio.sleep(0)
        sample.assert_not_awaited()
        assert live._sample_timer.when() >= live._auto_retry_at
    finally:
        await live.async_stop_sampling()
        await live.async_stop()


@pytest.mark.parametrize("source", ["sample", "stream"])
async def test_auto_live_power_respects_provider_retry(live_site, source):
    runtime = live_site
    coord = runtime.coordinator
    live = runtime.live_status
    error = aiohttp.ClientResponseError(Mock(), (), status=429)
    await refresh(runtime, False)
    try:
        if source == "sample":
            live.start_sampling(
                coord.hass,
                lambda: "GW",
                AsyncMock(side_effect=error),
                interval=timedelta(seconds=30),
            )
            await live._sample_task
        else:
            coord.client.stream_live_power.side_effect = error
            assert runtime.start_live_power(coord.hass)
            await live._task
            coord.client.stream_live_power.reset_mock()
        await refresh(runtime, True)
        coord.client.stream_live_power.assert_not_awaited()
    finally:
        await live.async_stop_sampling()
        await live.async_stop()


async def test_auto_live_power_disabled(live_site, hass, config_entry):
    hass.config_entries.async_update_entry(config_entry, options={})
    await refresh(live_site, False)
    await refresh(live_site, True)
    live_site.coordinator.client.stream_live_power.assert_not_awaited()


async def test_auto_live_power_manual_session(live_site):
    runtime = live_site
    switch = LivePowerSwitch(runtime)
    switch.hass = runtime.coordinator.hass
    await refresh(runtime, False)
    try:
        await switch.async_turn_on()
        await asyncio.sleep(0)
        deadline = runtime.live_status.live_power_ends_at
        await refresh(runtime, True)
        assert (
            deadline is not None and runtime.live_status.live_power_ends_at == deadline
        )
        await switch.async_turn_off()
        await refresh(runtime, True)
        assert not switch.is_on
        runtime.coordinator.client.stream_live_power.assert_awaited_once()
    finally:
        await runtime.live_status.async_stop()


async def test_auto_live_power_invalid_reports_and_reload(live_site):
    runtime = live_site
    coord = runtime.coordinator
    now = datetime.now(timezone.utc)
    await refresh(runtime, True, response_ts=now.timestamp())
    await refresh(runtime, False, response_ts=now.timestamp())
    await refresh(runtime, False, response_ts=(now - timedelta(seconds=1)).timestamp())
    await refresh(runtime, False, response_ts=(now - timedelta(days=1)).timestamp())
    await refresh(runtime, True)
    await refresh(runtime, None, connectorStatusType="UNAVAILABLE")
    await refresh(runtime, None, response_ts="invalid", connectorStatusType="AVAILABLE")
    await refresh(runtime, False)
    coord.config_entry.runtime_data = EnphaseRuntimeData(coord)
    coord.config_entry.runtime_data.live_status.configure_fields(frozenset())
    await refresh(coord.config_entry.runtime_data, True)
    coord.client.stream_live_power.assert_not_awaited()


@pytest.mark.parametrize(
    "reason", ["outage", "backoff", "route", "stopped", "auth", "sensors"]
)
async def test_auto_live_power_blocked_transition(live_site, monkeypatch, reason):
    runtime = live_site
    coord = runtime.coordinator
    now = datetime.now(timezone.utc)
    runtime.observe_evse_charging({RANDOM_SERIAL: (False, now - timedelta(seconds=1))})
    with monkeypatch.context() as patch:
        if reason == "outage":
            patch.setattr(coord, "cloud_incident", Mock(phase="outage"))
        elif reason == "backoff":
            patch.setattr(coord, "_backoff_until", float("inf"))
        elif reason == "route":
            patch.setattr(coord.inventory_view, "primary_gateway_serial", lambda: None)
        elif reason == "stopped":
            patch.setattr(coord, "_runtime_stopped", True, raising=False)
        elif reason == "auth":
            patch.setattr(coord, "_auth_block_active", lambda: True)
        else:
            runtime.live_status.configure_fields(frozenset({"solar_w"}))
        runtime.observe_evse_charging({RANDOM_SERIAL: (True, now)})
    runtime.observe_evse_charging({RANDOM_SERIAL: (True, datetime.now(timezone.utc))})
    assert not runtime.live_status.live_power_active
    coord.client.stream_live_power.assert_not_called()


async def test_auto_live_power_shared_gateway(live_site):
    runtime = live_site
    now = datetime.now(timezone.utc)
    try:
        runtime.observe_evse_charging(
            {sn: (False, now - timedelta(seconds=1)) for sn in ("A", "B")}
        )
        runtime.observe_evse_charging({sn: (True, now) for sn in ("A", "B")})
        await asyncio.sleep(0)
        runtime.coordinator.client.stream_live_power.assert_awaited_once()
        assert runtime.coordinator.client.stream_live_power.await_args.args[0] == "GW"
    finally:
        await runtime.live_status.async_stop()


@pytest.mark.parametrize("phases", [1, 3])
async def test_auto_live_power_standalone_profile(live_site, monkeypatch, phases):
    runtime = live_site
    coord = runtime.coordinator
    monkeypatch.setattr(coord.inventory_view, "primary_gateway_serial", lambda: None)
    coord._type_device_buckets = {}
    coord.inventory_runtime._gateway_inventory_observed = True
    coord.inventory_runtime._gateway_inventory_empty = True
    coord._status_charger_data_authoritative = True
    coord._status_charger_data_serials = [RANDOM_SERIAL]
    coord.data[RANDOM_SERIAL]["phase_count"] = phases
    stream = AsyncMock()
    monkeypatch.setattr(
        "custom_components.enphase_ev.runtime_data.stream_standalone_evse", stream
    )
    now = datetime.now(timezone.utc)
    try:
        runtime.observe_evse_charging(
            {RANDOM_SERIAL: (False, now - timedelta(seconds=1))}
        )
        runtime.observe_evse_charging({RANDOM_SERIAL: (True, now)})
        await asyncio.sleep(0)
        stream.assert_awaited_once()
        assert stream.await_args.args[:2] == (coord.client, RANDOM_SERIAL)
        coord.client.stream_live_power.assert_not_called()
    finally:
        await runtime.live_status.async_stop()


@pytest.mark.parametrize(
    ("idle_age", "charging_age", "server_age", "expected"),
    [
        (300, 0, 0, True),
        (900, 900, 0, True),
        (10, 10, 0, True),
        (10, 10, None, True),
        (10, 0, 300, False),
        (10, 0, 5, False),
        (10, 0, 6, False),
    ],
)
async def test_auto_live_power_status_clocks(
    live_site, idle_age, charging_age, server_age, expected
):
    """Distinguish the status response from the last charger report."""
    coord = live_site.coordinator
    now = int(datetime.now(timezone.utc).timestamp())
    cloud = Mock(_json=AsyncMock())
    try:
        for charging, age, response_age in [
            (False, idle_age, 5 if server_age is not None else None),
            (True, charging_age, server_age),
        ]:
            cloud._json.return_value = {
                "meta": (
                    {"serverTimeStamp": (now - response_age) * 1000}
                    if response_age is not None
                    else {}
                ),
                "data": {
                    "chargers": [
                        {
                            "sn": RANDOM_SERIAL,
                            "charging": charging,
                            "lastReportedAt": now - age,
                        }
                    ]
                },
            }
            coord.client.status.return_value = await evse_surface.status(cloud)
            await coord.async_refresh()
            assert coord.last_update_success
        await asyncio.sleep(0)
        assert live_site.live_status.live_power_active is expected
        assert coord.client.stream_live_power.await_count == int(expected)
    finally:
        await live_site.live_status.async_stop()


@pytest.mark.parametrize("cached", [False, True])
async def test_auto_live_power_refresh_gap(live_site, cached):
    """A network failure breaks continuity even when cached rows remain visible."""
    coord = live_site.coordinator
    try:
        await refresh(live_site, False)
        if not cached:
            coord._status_payload_cache = None
        coord.client.status.side_effect = aiohttp.ClientConnectionError("offline")
        await coord.async_refresh()
        assert coord.last_update_success is cached
        assert coord.payload_using_stale is cached
        coord.client.status.side_effect = None
        coord._backoff_until = None
        await refresh(live_site, True)
        coord.client.stream_live_power.assert_not_awaited()
        await refresh(live_site, False)
        coord.client.stream_live_power.assert_awaited_once()
    finally:
        await live_site.live_status.async_stop()


@pytest.mark.parametrize("stage", ["authorizer", "lease"])
@pytest.mark.parametrize(
    ("status", "header", "seconds"), [(429, None, 120), (503, "240", 240)]
)
async def test_standalone_transport_backoff(
    live_site, monkeypatch, stage, status, header, seconds
):
    """Carry throttling through the standalone transport and release ownership."""
    from .test_live_status import _mqtt_response_error
    from .test_standalone_evse_live_power import AUTH, _confirm_standalone

    runtime = live_site
    coord = runtime.coordinator
    _confirm_standalone(coord)
    monkeypatch.setattr(coord.inventory_view, "primary_gateway_serial", lambda: None)
    client = coord.client
    error = _mqtt_response_error(status, header)
    client._json = AsyncMock(
        side_effect=[error] if stage == "authorizer" else [{"data": AUTH}, error]
    )
    client.stop_live_stream = AsyncMock()
    now = datetime.now(timezone.utc)
    loop = asyncio.get_running_loop()
    started = loop.time()
    runtime.observe_evse_charging({RANDOM_SERIAL: (False, now - timedelta(seconds=2))})
    runtime.observe_evse_charging({RANDOM_SERIAL: (True, now - timedelta(seconds=1))})
    live = runtime.live_status
    try:
        await live._task
        assert client._json.await_count == (1 if stage == "authorizer" else 2)
        assert all(
            call.kwargs["retry_after_from_headers"]
            for call in client._json.await_args_list
        )
        assert client._live_status_sessions.trial is None
        assert not client.charger_monitoring_active
        assert not live.live_power_active
        client.stop_live_stream.assert_not_awaited()
        assert started + seconds <= live._auto_retry_at <= loop.time() + seconds
        runtime.observe_evse_charging({RANDOM_SERIAL: (False, now)})
        assert not live.live_power_active
        client._json.side_effect = [error]
        assert runtime.start_live_power(coord.hass)
        await live._task
        assert client._json.await_count == (2 if stage == "authorizer" else 3)
    finally:
        await live.async_stop()


@pytest.mark.parametrize(
    ("country", "plugged"),
    [("DE", True), ("AU", True), ("NZ", True), ("AU", False), ("US", True)],
)
async def test_gateway_meter_values(live_site, monkeypatch, country, plugged):
    """Build the regional MeterValues request from the poll that starts the stream."""
    from .test_live_status import _authorizer
    from .test_live_charger_subscriptions import _lease

    coord = live_site.coordinator
    client = coord.client
    monkeypatch.setattr(
        type(coord), "battery_is_emea", property(lambda _: country == "DE")
    )
    monkeypatch.setattr(
        type(coord), "battery_country_code", property(lambda _: country)
    )
    live_site.live_status.subscribe_charger(RANDOM_SERIAL, Mock())
    del client.stream_live_power
    client.site_livestream_authorizer = AsyncMock(
        return_value=_authorizer(live_stream_duration=900)
    )
    client.start_live_stream = AsyncMock(
        return_value=_lease([f"v1/evse/prod/live-stream/{RANDOM_SERIAL}"])
    )
    requested = asyncio.Event()
    client.trigger_message = AsyncMock(side_effect=lambda *a, **kw: requested.set())

    async def read_frames(*args, chargers=None, **kwargs):
        if chargers and chargers.request_readings:
            task = asyncio.create_task(
                chargers.request_readings(set(chargers.topics.values()))
            )
            try:
                await asyncio.wait_for(requested.wait(), 1)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    client._read_live_status_frames = AsyncMock(side_effect=read_frames)
    try:
        await refresh(live_site, not plugged, pluggedIn=not plugged)
        assert coord.data[RANDOM_SERIAL]["mqtt_plugged"] is not plugged
        await refresh(live_site, plugged, pluggedIn=plugged)
        assert coord.data[RANDOM_SERIAL]["mqtt_plugged"] is plugged
        await live_site.live_status._task
        client.start_live_stream.assert_awaited_once_with(allow_reauth=False)
        assert (
            client._read_live_status_frames.await_args_list[0].kwargs["chargers"].topics
        )
        if plugged and country != "US":
            client.trigger_message.assert_awaited_once_with(
                RANDOM_SERIAL, "MeterValues", allow_reauth=False
            )
        else:
            client.trigger_message.assert_not_awaited()
    finally:
        await live_site.live_status.async_stop()


@pytest.fixture
async def enphase_ev_command_site(live_site):
    """Accept commands without publishing the delayed charger confirmation."""
    coord = live_site.coordinator
    coord.client.start_charging = AsyncMock(return_value={"status": "ok"})
    coord.client.stop_charging = AsyncMock(return_value={"status": "ok"})
    coord.client.start_live_stream = AsyncMock(return_value={})
    coord.async_request_refresh = AsyncMock()
    await refresh(live_site, False, pluggedIn=True)
    yield live_site
    await live_site.live_status.async_stop()
    coord.kick_fast(0)


async def _prepare_command_baseline(runtime, charging):
    """Isolate command-driven sessions from the initial charging transition."""
    await refresh(runtime, charging, pluggedIn=True)
    await runtime.live_status.async_stop()
    runtime.coordinator.client.stream_live_power.reset_mock()


def _age_commands(runtime, elapsed):
    """Advance command age without expiring the independent status baseline."""
    for command in runtime._commanded_charging[RANDOM_SERIAL]:
        command.dispatched_at -= elapsed
        command.last_dispatched_at -= elapsed
        command.accepted_at -= elapsed


def _block_live_power(patch, live):
    """Simulate provider backoff until the patch context exits."""
    patch.setattr(live, "_auto_retry_at", asyncio.get_running_loop().time() + 60)


def _command_api(coord, charging):
    return coord.client.start_charging if charging else coord.client.stop_charging


async def _command(coord, charging, **kwargs):
    if charging:
        result = await coord.async_start_charging(RANDOM_SERIAL, **kwargs)
    else:
        result = await coord.async_stop_charging(RANDOM_SERIAL)
    await asyncio.sleep(0)
    return result


@pytest.mark.parametrize("charging", [True, False])
async def test_accepted_command_starts_live_power_once(
    enphase_ev_command_site, charging
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    live = runtime.live_status
    await _prepare_command_baseline(runtime, not charging)

    await _command(coord, charging)
    assert live.live_power_active
    # Acceptance is not a charger report.
    assert runtime._charging_reports[RANDOM_SERIAL][0] is not charging
    deadline = live.live_power_ends_at
    pending = runtime._commanded_charging[RANDOM_SERIAL][-1]
    _age_commands(runtime, timedelta(minutes=5))
    original = pending.accepted_at
    await _command(coord, charging)
    assert live.live_power_ends_at == deadline
    assert runtime._commanded_charging[RANDOM_SERIAL][-1].accepted_at == original

    # Turning it off is final for this command, the next change is new.
    await live.async_stop()
    await refresh(runtime, charging, pluggedIn=True)
    coord.client.stream_live_power.assert_awaited_once()
    await refresh(runtime, not charging, pluggedIn=True)
    assert coord.client.stream_live_power.await_count == 2


@pytest.mark.parametrize("source", ["external", "command"])
async def test_command_confirmation_restores_baseline(enphase_ev_command_site, source):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    live = runtime.live_status
    await _command(coord, True)
    await live.async_stop()

    pending = replace(runtime._commanded_charging[RANDOM_SERIAL][-1])
    runtime.observe_evse_charging(None)
    assert runtime._commanded_charging[RANDOM_SERIAL][-1] == pending
    stale = datetime.now(timezone.utc) - timedelta(days=1)
    runtime.observe_evse_charging({RANDOM_SERIAL: (True, stale)})
    assert runtime._commanded_charging[RANDOM_SERIAL][-1] == pending

    await refresh(runtime, True, pluggedIn=True)
    assert not live.live_power_active
    await refresh(runtime, False, pluggedIn=True)
    assert live.live_power_active
    await live.async_stop()

    if source == "external":
        await refresh(runtime, True, pluggedIn=True)
    else:
        assert await _command(coord, True) == {"status": "ok"}
    assert live.live_power_active


@pytest.mark.parametrize(
    ("charging", "marker_age"),
    [
        pytest.param(False, timedelta(minutes=5), id="opposite-command"),
        pytest.param(True, timedelta(minutes=15), id="expired-command"),
    ],
)
async def test_command_restarts_ended_live_power(
    enphase_ev_command_site, charging, marker_age
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    live = runtime.live_status
    await _command(coord, True)
    assert live.live_power_active
    await live.async_stop()
    assert not live.live_power_active
    previous = runtime._commanded_charging[RANDOM_SERIAL][-1]
    sent = previous.accepted_at
    _age_commands(runtime, marker_age)

    assert await _command(coord, charging) == {"status": "ok"}
    assert live.live_power_active
    assert coord.client.stream_live_power.await_count == 2
    updated = runtime._commanded_charging[RANDOM_SERIAL][-1]
    assert updated.charging is charging
    assert updated.accepted_at >= sent


async def test_confirmed_change_after_command_window(enphase_ev_command_site):
    runtime = enphase_ev_command_site
    await _command(runtime.coordinator, True)
    await runtime.live_status.async_stop()
    _age_commands(runtime, timedelta(minutes=15))
    await refresh(runtime, True, pluggedIn=True)
    assert runtime.live_status.live_power_active


@pytest.mark.parametrize("charging", [True, False])
async def test_command_during_running_session_keeps_confirmed_start(
    enphase_ev_command_site, charging
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    live = runtime.live_status
    await _prepare_command_baseline(runtime, not charging)
    assert runtime.start_live_power(coord.hass)
    await asyncio.sleep(0)
    assert live.live_power_active
    deadline = live.live_power_ends_at
    assert deadline is not None

    assert await _command(coord, charging) == {"status": "ok"}
    assert live.live_power_ends_at == deadline
    await LivePowerSwitch(runtime).async_turn_off()
    assert not live.live_power_active
    await refresh(runtime, charging, pluggedIn=True)
    assert not live.live_power_active
    await refresh(runtime, not charging, pluggedIn=True)
    assert live.live_power_active


@pytest.mark.parametrize(
    "case",
    ["option", "entry", "runtime", "rejected", "not_ready", "not_active", "active"],
)
async def test_command_without_accepted_change(hass, enphase_ev_command_site, case):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    charging = case != "not_active"
    if case == "option":
        hass.config_entries.async_update_entry(coord.config_entry, options={})
    elif case == "entry":
        coord.config_entry = None
    elif case == "runtime":
        coord.config_entry.runtime_data = None
    elif case == "rejected":
        coord.client.start_charging.return_value = {"status": "rejected"}
    elif case == "not_ready":
        coord.client.start_charging.return_value = {"status": "not_ready"}
    elif case == "not_active":
        coord.client.stop_charging.return_value = {"status": "not_active"}
    else:
        coord.client.start_charging.return_value = {"status": "already_charging"}
    if case == "rejected":
        with pytest.raises(HomeAssistantError):
            await _command(coord, charging)
    else:
        await _command(coord, charging)
    assert not runtime.live_status.live_power_active
    assert not runtime._commanded_charging
    coord.client.stream_live_power.assert_not_awaited()


@pytest.mark.parametrize("case", ["backoff", "outage", "route"])
async def test_blocked_command_leaves_confirmed_start(
    enphase_ev_command_site, monkeypatch, case
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    live = runtime.live_status
    with monkeypatch.context() as patch:
        if case == "backoff":
            _block_live_power(patch, live)
        elif case == "outage":
            patch.setattr(coord, "cloud_incident", CloudIncident("outage"))
        else:
            patch.setattr(coord.inventory_view, "primary_gateway_serial", lambda: None)
        await _command(coord, True)
        assert not live.live_power_active
    await refresh(runtime, True, pluggedIn=True)
    assert live.live_power_active


@pytest.mark.parametrize("off_before_reports", [True, False])
async def test_opposite_commands_share_live_power(
    enphase_ev_command_site, off_before_reports
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    await _command(coord, True)
    await _command(coord, False)
    if off_before_reports:
        await runtime.live_status.async_stop()
    await refresh(runtime, True, pluggedIn=True)
    assert runtime.live_status.live_power_active == (not off_before_reports)
    if not off_before_reports:
        await runtime.live_status.async_stop()
    await refresh(runtime, False, pluggedIn=True)
    assert not runtime.live_status.live_power_active
    await refresh(runtime, True, pluggedIn=True)
    assert runtime.live_status.live_power_active


@pytest.mark.parametrize("charging", [True, False])
async def test_live_power_precedes_control_stream(enphase_ev_command_site, charging):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    live = runtime.live_status
    await _prepare_command_baseline(runtime, not charging)

    async def start_control_stream():
        await asyncio.sleep(0)
        if live.live_power_active:
            await LivePowerSwitch(runtime).async_turn_off()
        return {}

    coord.client.start_live_stream.side_effect = start_control_stream
    await _command(coord, charging)
    coord.client.stream_live_power.assert_awaited_once()
    assert not live.live_power_active
    await refresh(runtime, charging, pluggedIn=True)
    assert not live.live_power_active


async def test_disabling_auto_live_power_resets_pending_commands(
    hass, enphase_ev_command_site
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    entry = coord.config_entry
    runtime.applied_data = dict(entry.data)
    runtime.applied_options = dict(entry.options)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)
    coord.async_apply_config_entry_options = AsyncMock()
    await _command(coord, True)
    await runtime.live_status.async_stop()

    hass.config_entries.async_update_entry(entry, options={})
    await _async_update_listener(hass, entry)
    await _command(coord, False)
    assert not runtime.live_status.live_power_active

    hass.config_entries.async_update_entry(entry, options={OPTION: True})
    await _async_update_listener(hass, entry)
    await _command(coord, True)
    assert runtime.live_status.live_power_active


@pytest.mark.parametrize("gap", [True, False])
async def test_later_confirmation_after_missing_start(enphase_ev_command_site, gap):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    await _command(coord, True)
    _age_commands(runtime, timedelta(minutes=14))
    await _command(coord, False)
    await runtime.live_status.async_stop()
    if gap:
        runtime.observe_evse_charging(None)
    # With no Start report, only expiry distinguishes an omitted Start
    # from an unchanged idle sample that precedes both confirmations.
    _age_commands(runtime, timedelta(minutes=2))
    await refresh(runtime, False, pluggedIn=True)
    assert not runtime.live_status.live_power_active
    await refresh(runtime, True, pluggedIn=True)
    assert runtime.live_status.live_power_active


def _report_charging_before_response(runtime):
    async def start(*args, on_dispatch, **kwargs):
        on_dispatch(True)
        await refresh(runtime, True, pluggedIn=True)
        return {"status": "ok"}

    runtime.coordinator.client.start_charging.side_effect = start


@pytest.mark.parametrize(
    ("charging", "status"), [(False, "not_active"), (True, "not_ready")]
)
@pytest.mark.parametrize("early_report", [True, False])
async def test_noop_allows_new_start(
    enphase_ev_command_site, charging, status, early_report
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    await _command(coord, True)
    await runtime.live_status.async_stop()
    api = _command_api(coord, charging)
    api.return_value = {"status": status}
    await _command(coord, charging)
    assert not runtime.live_status.live_power_active
    api.return_value = {"status": "ok"}
    if early_report:
        _report_charging_before_response(runtime)
    await _command(coord, True)
    assert runtime.live_status.live_power_active


async def _overlap_commands(coord, first, status, older_command, newer_command):
    """Submit a second request while the first is awaiting its response."""
    entered = asyncio.Event()
    release = asyncio.Event()

    async def delayed_response(*args, **kwargs):
        entered.set()
        await release.wait()
        return {"status": status}

    first.side_effect = delayed_response
    async with asyncio.TaskGroup() as tasks:
        older = tasks.create_task(older_command())
        await asyncio.wait_for(entered.wait(), 5)
        first.side_effect = None
        token = coord.charging_command_token(RANDOM_SERIAL)
        newer = tasks.create_task(newer_command())
        await asyncio.sleep(0)
        release.set()
    assert coord.charging_command_token(RANDOM_SERIAL) is not token
    assert older.result() == {"status": "superseded"}
    assert newer.result() == {"status": "ok"}


@pytest.mark.parametrize("charging", [True, False])
@pytest.mark.parametrize("status", ["ok", "rejected"])
async def test_superseded_command_confirmation(
    enphase_ev_command_site, charging, status
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    await _prepare_command_baseline(runtime, not charging)
    await _overlap_commands(
        coord,
        _command_api(coord, charging),
        status,
        lambda: _command(coord, charging),
        lambda: _command(coord, not charging),
    )
    assert runtime.live_status.live_power_active
    await runtime.live_status.async_stop()
    await refresh(runtime, charging, pluggedIn=True)
    # Only accepted commands can suppress a subsequent transition.
    assert runtime.live_status.live_power_active == (status == "rejected")
    await runtime.live_status.async_stop()
    await refresh(runtime, not charging, pluggedIn=True)
    assert not runtime.live_status.live_power_active


@pytest.mark.parametrize("charging", [True, False])
@pytest.mark.parametrize("session", ["new", "running", "gap", "blocked"])
async def test_report_before_command_acknowledgement(
    enphase_ev_command_site, monkeypatch, charging, session
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    live = runtime.live_status
    await _prepare_command_baseline(runtime, not charging)
    if session in ("running", "gap"):
        assert runtime.start_live_power(coord.hass)

    async def delayed_response(*args, **kwargs):
        if session == "gap":
            runtime.observe_evse_charging(None)
        with monkeypatch.context() as patch:
            if session == "blocked":
                _block_live_power(patch, live)
            await refresh(runtime, charging, pluggedIn=True)
        assert live.live_power_active == (session != "blocked")
        await LivePowerSwitch(runtime).async_turn_off()
        return {"status": "ok"}

    command = _command_api(coord, charging)
    command.side_effect = delayed_response
    assert await _command(coord, charging) == {"status": "ok"}
    assert live.live_power_active == (session == "blocked")
    coord.client.stream_live_power.assert_awaited_once()
    await live.async_stop()
    # A late acknowledgement must not suppress a subsequent real transition.
    await refresh(runtime, not charging, pluggedIn=True)
    await live.async_stop()
    await refresh(runtime, charging, pluggedIn=True)
    assert live.live_power_active


@pytest.mark.parametrize("charging", [True, False])
@pytest.mark.parametrize("both_reports_early", [True, False])
async def test_queued_report_belongs_to_earlier_command(
    enphase_ev_command_site, charging, both_reports_early
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    live = runtime.live_status
    await _prepare_command_baseline(runtime, not charging)
    await _command(coord, charging)
    await _command(coord, not charging)

    async def delayed_response(*args, **kwargs):
        await refresh(runtime, charging, pluggedIn=True)
        if both_reports_early:
            await refresh(runtime, not charging, pluggedIn=True)
        return {"status": "ok"}

    command = _command_api(coord, charging)
    command.side_effect = delayed_response
    assert await _command(coord, charging) == {"status": "ok"}
    await LivePowerSwitch(runtime).async_turn_off()
    if not both_reports_early:
        await refresh(runtime, not charging, pluggedIn=True)
    await refresh(runtime, charging, pluggedIn=True)
    assert not live.live_power_active
    coord.client.stream_live_power.assert_awaited_once()

    # A subsequent external change must still start a new session.
    await refresh(runtime, not charging, pluggedIn=True)
    assert live.live_power_active


@pytest.mark.parametrize("charging", [True, False])
async def test_confirmation_during_same_direction_retry(
    enphase_ev_command_site, charging
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    await _prepare_command_baseline(runtime, not charging)
    await _command(coord, charging)
    await LivePowerSwitch(runtime).async_turn_off()

    async def delayed_retry(*args, **kwargs):
        await refresh(runtime, charging, pluggedIn=True)
        return {"status": "ok"}

    command = _command_api(coord, charging)
    command.side_effect = delayed_retry
    assert await _command(coord, charging) == {"status": "ok"}
    assert not runtime.live_status.live_power_active
    await refresh(runtime, not charging, pluggedIn=True)
    assert runtime.live_status.live_power_active


@pytest.mark.parametrize("source", ["command", "external"])
async def test_disconnect_retires_unconfirmed_start(enphase_ev_command_site, source):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    # Allow a real second Start without waiting for the optimistic UI hold.
    await _command(coord, True, hold_seconds=0)
    await refresh(runtime, False, pluggedIn=False)
    await LivePowerSwitch(runtime).async_turn_off()
    await refresh(runtime, False, pluggedIn=True)
    assert not runtime.live_status.live_power_active
    if source == "command":
        assert await _command(coord, True) == {"status": "ok"}
        assert coord.client.start_charging.await_count == 2
    else:
        await refresh(runtime, True, pluggedIn=True)
    assert runtime.live_status.live_power_active
    assert coord.client.stream_live_power.await_count == 2


async def test_disconnect_confirms_stop_and_discards_later_start(
    enphase_ev_command_site,
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    await refresh(runtime, True, pluggedIn=True)
    await _command(coord, False)
    await _command(coord, True)
    await LivePowerSwitch(runtime).async_turn_off()
    await refresh(runtime, False, pluggedIn=False)
    assert not runtime.live_status.live_power_active
    await refresh(runtime, True, pluggedIn=True)
    assert runtime.live_status.live_power_active


async def test_only_fresh_disconnect_retires_start(enphase_ev_command_site):
    runtime = enphase_ev_command_site
    await _command(runtime.coordinator, True, hold_seconds=0)
    await runtime.live_status.async_stop()
    _, observed = runtime._charging_reports[RANDOM_SERIAL]
    runtime.observe_evse_charging(
        {RANDOM_SERIAL: (False, observed)},
        charger_data={RANDOM_SERIAL: {"mqtt_plugged": False}},
    )
    await refresh(runtime, False, pluggedIn=True)
    await refresh(runtime, False)
    runtime.observe_evse_charging(
        {"other": (False, datetime.now(timezone.utc))},
        charger_data={"other": {"mqtt_plugged": False}},
    )
    await refresh(runtime, False, pluggedIn=True)
    assert await _command(runtime.coordinator, True) == {"status": "ok"}
    assert not runtime.live_status.live_power_active


async def test_disconnect_before_start_acknowledgement(enphase_ev_command_site):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator

    async def delayed_response(*args, **kwargs):
        await refresh(runtime, False, pluggedIn=False)
        return {"status": "ok"}

    coord.client.start_charging.side_effect = delayed_response
    await _command(coord, True, hold_seconds=0)
    assert not runtime.live_status.live_power_active
    coord.client.start_charging.side_effect = None
    await refresh(runtime, False, pluggedIn=True)
    assert await _command(coord, True) == {"status": "ok"}
    assert runtime.live_status.live_power_active


@pytest.mark.parametrize("plugged", [False, True])
async def test_stop_after_unreported_current_change(enphase_ev_command_site, plugged):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    await refresh(runtime, True, pluggedIn=True)
    assert await _command(coord, True, requested_amps=16) == {"status": "ok"}
    assert await _command(coord, False) == {"status": "ok"}
    await LivePowerSwitch(runtime).async_turn_off()

    coord.client.start_charging.assert_awaited_once_with(
        RANDOM_SERIAL,
        16,
        1,
        include_level=True,
        strict_preference=True,
        on_dispatch=ANY,
    )
    coord.client.stop_charging.assert_awaited_once_with(RANDOM_SERIAL, on_dispatch=ANY)
    # The first poll after both commands already shows the Stop.
    await refresh(runtime, False, pluggedIn=plugged)
    assert not runtime.live_status.live_power_active
    await refresh(runtime, True, pluggedIn=True)
    assert runtime.live_status.live_power_active


@pytest.mark.parametrize("amps", [16, 24])
@pytest.mark.parametrize("early_report", [True, False])
async def test_current_adjustment_retry(enphase_ev_command_site, amps, early_report):
    runtime = enphase_ev_command_site
    await _prepare_command_baseline(runtime, True)
    await _command(runtime.coordinator, True, requested_amps=16)
    await LivePowerSwitch(runtime).async_turn_off()
    if early_report:
        _report_charging_before_response(runtime)
    await _command(runtime.coordinator, True, requested_amps=amps)
    assert runtime.live_status.live_power_active == (amps != 16)


@pytest.mark.parametrize("overlap", [True, False])
@pytest.mark.parametrize("gap", [True, False])
async def test_external_stop_retires_unreported_current_change(
    enphase_ev_command_site, overlap, gap
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    await _prepare_command_baseline(runtime, True)
    if overlap:
        await _overlap_commands(
            coord,
            coord.client.start_charging,
            "rejected",
            lambda: _command(coord, True, requested_amps=24),
            lambda: _command(coord, True, requested_amps=16),
        )
    else:
        await _command(coord, True, requested_amps=16)
    assert runtime.live_status.live_power_active
    await LivePowerSwitch(runtime).async_turn_off()
    if gap:
        runtime.observe_evse_charging(None)
    await refresh(runtime, False, pluggedIn=True)
    assert runtime.live_status.live_power_active == (not gap)
    await LivePowerSwitch(runtime).async_turn_off()
    await refresh(runtime, True, pluggedIn=True)
    assert runtime.live_status.live_power_active


@pytest.mark.parametrize("gap", [False, True])
@pytest.mark.parametrize("prior_amps", [None, 16, 24])
async def test_idle_before_adjustment_response(
    enphase_ev_command_site, gap, prior_amps
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    await _prepare_command_baseline(runtime, True)

    if prior_amps is not None:
        await _command(coord, True, requested_amps=prior_amps)
        await LivePowerSwitch(runtime).async_turn_off()

    async def adjust(*args, on_dispatch, **kwargs):
        on_dispatch(True)
        if gap:
            runtime.observe_evse_charging(None)
        await refresh(runtime, False, pluggedIn=True)
        assert runtime.live_status.live_power_active == (not gap)
        await LivePowerSwitch(runtime).async_turn_off()
        return {"status": "ok"}

    coord.client.start_charging.side_effect = adjust
    await _command(coord, True, requested_amps=16)
    assert runtime.live_status.live_power_active == (gap and prior_amps != 16)
    await LivePowerSwitch(runtime).async_turn_off()
    await refresh(runtime, True, pluggedIn=True)
    assert runtime.live_status.live_power_active


@pytest.mark.parametrize("idle_before_ack", ["captured_earlier", "once", "twice"])
@pytest.mark.parametrize("queued_start", [False, True])
async def test_explicit_start_after_stop_confirmation(
    enphase_ev_command_site, idle_before_ack, queued_start
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    await _prepare_command_baseline(runtime, True)
    await _command(coord, False)
    if queued_start:
        await _command(coord, True, requested_amps=24)
    await LivePowerSwitch(runtime).async_turn_off()

    captured = dt_util.utcnow()

    async def restart(*args, on_dispatch, **kwargs):
        on_dispatch(True)
        if idle_before_ack == "captured_earlier":
            runtime.observe_evse_charging({RANDOM_SERIAL: (False, captured)})
        else:
            await refresh(runtime, False, pluggedIn=True)
            if idle_before_ack == "twice":
                await refresh(runtime, False, pluggedIn=True)
        assert not runtime.live_status.live_power_active
        return {"status": "ok"}

    coord.client.start_charging.side_effect = restart
    await _command(coord, True, requested_amps=16)
    assert runtime.live_status.live_power_active
    await LivePowerSwitch(runtime).async_turn_off()
    await refresh(runtime, False, pluggedIn=True)
    await refresh(runtime, True, pluggedIn=True)
    assert not runtime.live_status.live_power_active


async def test_explicit_start_from_idle_survives_poll_gap(enphase_ev_command_site):
    runtime = enphase_ev_command_site
    await _command(runtime.coordinator, True, requested_amps=16)
    await LivePowerSwitch(runtime).async_turn_off()
    runtime.observe_evse_charging(None)
    await refresh(runtime, False, pluggedIn=True)
    await refresh(runtime, True, pluggedIn=True)
    assert not runtime.live_status.live_power_active


@pytest.mark.parametrize("gap", ["missing", "expired", "none"])
async def test_repeated_idle_report_cannot_confirm_queued_stop(
    enphase_ev_command_site, gap
):
    runtime = enphase_ev_command_site
    await _command(runtime.coordinator, True)
    await _command(runtime.coordinator, False)
    await LivePowerSwitch(runtime).async_turn_off()

    if gap == "missing":
        runtime.observe_evse_charging(None)
    elif gap == "expired":
        runtime._charging_reports[RANDOM_SERIAL] = (
            True,
            dt_util.utcnow() - timedelta(hours=1),
        )
    # Idle could still be the pre-command reading.
    for charging in (False, True, False):
        await refresh(runtime, charging, pluggedIn=True)
        assert not runtime.live_status.live_power_active
    await refresh(runtime, True, pluggedIn=True)
    assert runtime.live_status.live_power_active


@pytest.mark.parametrize("retry", [False, True])
async def test_backoff_preserves_command_order(
    enphase_ev_command_site, monkeypatch, retry
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    live = runtime.live_status
    if not retry:
        await _command(coord, True)
        await live.async_stop()
    with monkeypatch.context() as patch:
        _block_live_power(patch, live)
        assert await _command(coord, retry) == {"status": "ok"}
        assert not live.live_power_active
    if retry:
        # The first attempt expires five seconds after this accepted retry.
        _age_commands(runtime, timedelta(minutes=14, seconds=55))
    assert await _command(coord, True) == {"status": "ok"}
    assert live.live_power_active
    await LivePowerSwitch(runtime).async_turn_off()
    _age_commands(runtime, timedelta(seconds=6))
    for charging in ([True] if retry else [True, False, True]):
        await refresh(runtime, charging, pluggedIn=True)
        assert not live.live_power_active


async def test_blocked_stop_can_start_on_confirmation(
    enphase_ev_command_site, monkeypatch
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    await _command(coord, True)
    await runtime.live_status.async_stop()
    with monkeypatch.context() as patch:
        _block_live_power(patch, runtime.live_status)
        await _command(coord, False)
    await refresh(runtime, True, pluggedIn=True)
    assert not runtime.live_status.live_power_active
    await refresh(runtime, False, pluggedIn=True)
    assert runtime.live_status.live_power_active


async def test_early_stop_report_retires_unreported_current_change(
    enphase_ev_command_site,
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    await refresh(runtime, True, pluggedIn=True)
    await _command(coord, True, requested_amps=16)

    async def delayed_stop(*args, **kwargs):
        await refresh(runtime, False, pluggedIn=True)
        return {"status": "ok"}

    coord.client.stop_charging.side_effect = delayed_stop
    await _command(coord, False)
    await LivePowerSwitch(runtime).async_turn_off()
    await refresh(runtime, True, pluggedIn=True)
    assert runtime.live_status.live_power_active


async def test_report_after_backoff_covers_queued_stop(
    enphase_ev_command_site, monkeypatch
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    live = runtime.live_status
    with monkeypatch.context() as patch:
        _block_live_power(patch, live)
        await _command(coord, True)
        await _command(coord, False)
    await refresh(runtime, True, pluggedIn=True)
    assert live.live_power_active
    await LivePowerSwitch(runtime).async_turn_off()
    await refresh(runtime, False, pluggedIn=True)
    assert not live.live_power_active


async def test_already_charging_retry_keeps_confirmation(enphase_ev_command_site):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    await _command(coord, True)
    await runtime.live_status.async_stop()
    coord.client.start_charging.return_value = {"status": "already_charging"}
    await _command(coord, True)
    await refresh(runtime, True, pluggedIn=True)
    assert not runtime.live_status.live_power_active


@pytest.mark.parametrize("charging", [True, False])
async def test_noop_preserves_earlier_confirmation(enphase_ev_command_site, charging):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    await _prepare_command_baseline(runtime, not charging)
    await _command(coord, charging)
    await _command(coord, not charging)
    await LivePowerSwitch(runtime).async_turn_off()

    status = "already_charging" if charging else "not_active"
    _command_api(coord, charging).return_value = {"status": status}
    assert await _command(coord, charging) == {"status": status}
    await refresh(runtime, charging, pluggedIn=True)
    assert not runtime.live_status.live_power_active
    assert await _command(coord, not charging) == {"status": "ok"}
    assert runtime.live_status.live_power_active


@pytest.mark.parametrize("charging", [True, False])
async def test_opposite_noop_keeps_delayed_confirmation(
    enphase_ev_command_site, charging
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    await _prepare_command_baseline(runtime, not charging)
    assert await _command(coord, charging) == {"status": "ok"}
    status = "not_active" if charging else "already_charging"
    _command_api(coord, not charging).return_value = {"status": status}
    assert await _command(coord, not charging) == {"status": status}
    await LivePowerSwitch(runtime).async_turn_off()
    await refresh(runtime, charging, pluggedIn=True)
    assert not runtime.live_status.live_power_active
    await refresh(runtime, not charging, pluggedIn=True)
    assert runtime.live_status.live_power_active


@pytest.mark.parametrize(
    "timing", ["before_dispatch", "in_flight", "accepted", "retry"]
)
async def test_old_disconnect_cannot_retire_new_start(
    enphase_ev_command_site, monkeypatch, timing
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    now = dt_util.utcnow() + timedelta(seconds=1)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    if timing == "retry":
        assert await _command(coord, True, hold_seconds=0) == {"status": "ok"}
    now += timedelta(seconds=1)
    captured = now
    now += timedelta(seconds=1)

    def finish_poll(observed):
        runtime.observe_evse_charging(
            {RANDOM_SERIAL: (False, observed)},
            charger_data={RANDOM_SERIAL: {"mqtt_plugged": False}},
        )

    async def start(*args, on_dispatch, **kwargs):
        nonlocal now
        now += timedelta(seconds=1)
        snapshot = now if timing == "before_dispatch" else captured
        now += timedelta(seconds=1)
        on_dispatch(False)
        if timing in ("before_dispatch", "in_flight"):
            finish_poll(snapshot)
        return {"status": "ok"}

    coord.client.start_charging.side_effect = start
    assert await _command(coord, True) == {"status": "ok"}
    assert runtime.live_status.live_power_active
    if timing in ("accepted", "retry"):
        finish_poll(captured)
    await LivePowerSwitch(runtime).async_turn_off()
    now += timedelta(seconds=1)
    await refresh(runtime, True, pluggedIn=True)
    assert not runtime.live_status.live_power_active
    coord.client.stream_live_power.assert_awaited_once()


async def test_earlier_external_change_survives_rejected_stop(
    enphase_ev_command_site, monkeypatch
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    captured = dt_util.utcnow() + timedelta(seconds=1)
    monkeypatch.setattr(dt_util, "utcnow", lambda: captured + timedelta(seconds=1))

    async def reject_stop(*args, on_dispatch, **kwargs):
        on_dispatch()
        runtime.observe_evse_charging({RANDOM_SERIAL: (True, captured)})
        return {"status": "rejected"}

    coord.client.stop_charging.side_effect = reject_stop
    with pytest.raises(HomeAssistantError):
        await _command(coord, False)
    assert runtime.live_status.live_power_active


async def _refresh_shared_gateway(runtime, first, second):
    coord = runtime.coordinator
    coord.client.status.return_value = {
        "evChargerData": [
            {"sn": RANDOM_SERIAL, "charging": first, "pluggedIn": True},
            {"sn": RANDOM_SERIAL_ALT, "charging": second, "pluggedIn": True},
        ]
    }
    await coord.async_refresh()
    assert coord.last_update_success
    await asyncio.sleep(0)


@pytest.mark.parametrize("source", ["command", "report", "manual"])
@pytest.mark.parametrize("charging", [True, False])
async def test_shared_session_covers_delayed_confirmation(
    enphase_ev_command_site, monkeypatch, source, charging
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    live = runtime.live_status
    await _refresh_shared_gateway(runtime, not charging, False)
    await live.async_stop()
    coord.client.stream_live_power.reset_mock()

    with monkeypatch.context() as patch:
        _block_live_power(patch, live)
        assert await _command(coord, charging) == {"status": "ok"}
        assert not live.live_power_active

    if source == "command":
        assert await coord.async_start_charging(RANDOM_SERIAL_ALT) == {"status": "ok"}
    elif source == "report":
        await _refresh_shared_gateway(runtime, not charging, True)
    else:
        assert runtime.start_live_power(coord.hass)
    await asyncio.sleep(0)
    assert live.live_power_active
    await LivePowerSwitch(runtime).async_turn_off()
    await _refresh_shared_gateway(runtime, charging, source != "manual")
    assert not live.live_power_active
    coord.client.stream_live_power.assert_awaited_once()

    # The next external transition is independent of the shared session.
    await _refresh_shared_gateway(runtime, not charging, source != "manual")
    assert live.live_power_active


async def _run_standalone_session(runtime, monkeypatch, serial, *, report=False):
    with monkeypatch.context() as patch:
        patch.setattr(
            type(runtime),
            "live_power_route",
            lambda self: ("standalone_evse", serial),
        )
        patch.setattr(
            "custom_components.enphase_ev.runtime_data.stream_standalone_evse",
            AsyncMock(),
        )
        assert runtime.start_live_power(runtime.coordinator.hass)
    if report:
        # A repeated On after gateway rediscovery keeps the original stream.
        assert runtime.start_live_power(runtime.coordinator.hass)
        runtime.observe_evse_charging({RANDOM_SERIAL: (True, dt_util.utcnow())})
    await LivePowerSwitch(runtime).async_turn_off()


async def test_standalone_session_only_covers_selected_charger(
    enphase_ev_command_site, monkeypatch
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    live = runtime.live_status
    await _refresh_shared_gateway(runtime, False, False)
    with monkeypatch.context() as patch:
        _block_live_power(patch, live)
        await _command(coord, True)
        await coord.async_start_charging(RANDOM_SERIAL_ALT)
    assert not live.live_power_active

    await _run_standalone_session(runtime, monkeypatch, RANDOM_SERIAL)

    await _refresh_shared_gateway(runtime, True, False)
    assert not live.live_power_active
    await _refresh_shared_gateway(runtime, True, True)
    assert live.live_power_active


@pytest.mark.parametrize("charging", [True, False])
@pytest.mark.parametrize(
    "source", ["manual", "other_charger", "standalone", "unrelated_standalone"]
)
@pytest.mark.parametrize("gap", [True, False])
async def test_session_after_report_before_acknowledgement(
    enphase_ev_command_site, monkeypatch, charging, source, gap
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    live = runtime.live_status
    await _refresh_shared_gateway(runtime, not charging, charging)
    await live.async_stop()
    coord.client.stream_live_power.reset_mock()

    async def delayed_response(*args, **kwargs):
        with monkeypatch.context() as patch:
            _block_live_power(patch, live)
            if gap:
                runtime.observe_evse_charging(None)
            await _refresh_shared_gateway(runtime, charging, charging)
        assert not live.live_power_active
        if source in ("standalone", "unrelated_standalone"):
            serial = RANDOM_SERIAL if source == "standalone" else RANDOM_SERIAL_ALT
            await _run_standalone_session(runtime, monkeypatch, serial)
            return {"status": "ok"}
        if source == "manual":
            assert runtime.start_live_power(coord.hass)
        elif charging:
            await coord.async_stop_charging(RANDOM_SERIAL_ALT)
        else:
            await coord.async_start_charging(RANDOM_SERIAL_ALT)
        await asyncio.sleep(0)
        assert live.live_power_active
        await LivePowerSwitch(runtime).async_turn_off()
        return {"status": "ok"}

    _command_api(coord, charging).side_effect = delayed_response
    assert await _command(coord, charging) == {"status": "ok"}
    assert live.live_power_active == (source == "unrelated_standalone")
    assert coord.client.stream_live_power.await_count == (
        0 if source == "standalone" else 1
    )


@pytest.mark.parametrize("serial", [RANDOM_SERIAL, RANDOM_SERIAL_ALT])
async def test_report_during_standalone_session(
    enphase_ev_command_site, monkeypatch, serial
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator

    async def delayed_response(*args, **kwargs):
        await _run_standalone_session(runtime, monkeypatch, serial, report=True)
        return {"status": "ok"}

    coord.client.start_charging.side_effect = delayed_response
    await _command(coord, True)
    assert runtime.live_status.live_power_active == (serial != RANDOM_SERIAL)


async def _retry_with_delayed_report(runtime, charging, report, in_flight, **kwargs):
    """Deliver a captured poll while retrying or just after acceptance."""
    coord = runtime.coordinator

    async def retry(*args, **options):
        if in_flight:
            runtime.observe_evse_charging({RANDOM_SERIAL: report})
        return {"status": "ok"}

    _command_api(coord, charging).side_effect = retry
    await _command(coord, charging, **kwargs)
    if not in_flight:
        runtime.observe_evse_charging({RANDOM_SERIAL: report})


@pytest.mark.parametrize("charging", [True, False])
@pytest.mark.parametrize("blocked", [True, False])
@pytest.mark.parametrize("in_flight", [True, False])
async def test_delayed_confirmation_before_retry(
    enphase_ev_command_site, monkeypatch, charging, blocked, in_flight
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    await _prepare_command_baseline(runtime, not charging)
    now = dt_util.utcnow() + timedelta(seconds=1)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    kwargs = {"requested_amps": 16} if charging else {}
    with monkeypatch.context() as patch:
        if blocked:
            _block_live_power(patch, runtime.live_status)
        await _command(coord, charging, **kwargs)
    await LivePowerSwitch(runtime).async_turn_off()
    captured = now + timedelta(seconds=1)
    now += timedelta(seconds=2)

    await _retry_with_delayed_report(
        runtime, charging, (charging, captured), in_flight, **kwargs
    )
    assert runtime.live_status.live_power_active == blocked
    await LivePowerSwitch(runtime).async_turn_off()
    assert not runtime.live_status.live_power_active

    now += timedelta(seconds=1)
    await refresh(runtime, not charging, pluggedIn=True)
    assert runtime.live_status.live_power_active
    await LivePowerSwitch(runtime).async_turn_off()
    now += timedelta(seconds=1)
    await refresh(runtime, charging, pluggedIn=True)
    assert runtime.live_status.live_power_active


@pytest.mark.parametrize("blocked", [False, True])
async def test_report_before_revised_current(
    enphase_ev_command_site, monkeypatch, blocked
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    await _prepare_command_baseline(runtime, not blocked)
    await _command(coord, True, requested_amps=16)
    await LivePowerSwitch(runtime).async_turn_off()
    captured = dt_util.utcnow()
    with monkeypatch.context() as patch:
        if blocked:
            _block_live_power(patch, runtime.live_status)
        await _command(coord, True, requested_amps=24)
    assert runtime.live_status.live_power_active == (not blocked)
    await LivePowerSwitch(runtime).async_turn_off()
    runtime.observe_evse_charging({RANDOM_SERIAL: (True, captured)})
    assert not runtime.live_status.live_power_active
    await _command(coord, True, requested_amps=24)
    assert runtime.live_status.live_power_active == blocked


async def test_switching_connector_is_not_a_retry(enphase_ev_command_site):
    runtime = enphase_ev_command_site
    await _command(runtime.coordinator, True, requested_amps=16)
    await LivePowerSwitch(runtime).async_turn_off()
    await _command(runtime.coordinator, True, requested_amps=16, connector_id=2)
    assert runtime.live_status.live_power_active


@pytest.mark.parametrize("charging", [True, False])
@pytest.mark.parametrize("in_flight", [True, False])
async def test_delayed_baseline_classifies_explicit_start(
    enphase_ev_command_site, charging, in_flight
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    await _prepare_command_baseline(runtime, not charging)
    if charging:
        await _command(coord, True, requested_amps=16)
        await LivePowerSwitch(runtime).async_turn_off()
    captured = dt_util.utcnow()

    def finish_poll():
        runtime.observe_evse_charging({RANDOM_SERIAL: (charging, captured)})

    async def start(*args, on_dispatch, **kwargs):
        on_dispatch(True)
        if in_flight:
            finish_poll()
        return {"status": "ok"}

    coord.client.start_charging.side_effect = start
    await _command(coord, True, requested_amps=24)
    if not in_flight:
        finish_poll()
    await LivePowerSwitch(runtime).async_turn_off()
    runtime.observe_evse_charging(None)
    await refresh(runtime, False, pluggedIn=True)
    await refresh(runtime, True, pluggedIn=True)
    assert runtime.live_status.live_power_active == charging


@pytest.mark.parametrize("charging", [True, False])
@pytest.mark.parametrize("in_flight", [True, False])
async def test_opposite_report_predating_retry(
    enphase_ev_command_site, charging, in_flight
):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    await _prepare_command_baseline(runtime, charging)
    kwargs = {"requested_amps": 16} if charging else {}
    await _command(coord, charging, **kwargs)
    await LivePowerSwitch(runtime).async_turn_off()
    captured = dt_util.utcnow()

    await _retry_with_delayed_report(
        runtime, charging, (not charging, captured), in_flight, **kwargs
    )
    await LivePowerSwitch(runtime).async_turn_off()
    await refresh(runtime, charging, pluggedIn=True)
    assert not runtime.live_status.live_power_active


async def test_revise_blocked_start(enphase_ev_command_site, monkeypatch):
    runtime = enphase_ev_command_site
    with monkeypatch.context() as patch:
        _block_live_power(patch, runtime.live_status)
        await _command(runtime.coordinator, True, requested_amps=16)
    await _command(runtime.coordinator, True, requested_amps=24)
    assert runtime.live_status.live_power_active
    await LivePowerSwitch(runtime).async_turn_off()
    await refresh(runtime, True, pluggedIn=True)
    assert not runtime.live_status.live_power_active


@pytest.mark.parametrize("amps", [12, 16])
async def test_pending_default_start_retry(enphase_ev_command_site, monkeypatch, amps):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    monkeypatch.setattr(
        coord.evse_runtime, "native_manual_charge_control", lambda sn: True
    )
    monkeypatch.setattr(
        coord.evse_runtime, "native_default_charge_control_ready", lambda sn: True
    )

    async def submit(limit):
        update = ControlUpdate(
            "default_charge_level",
            {"amps": limit},
            asyncio.get_running_loop().time(),
            submitting=False,
        )
        update.submission_done.set()
        monkeypatch.setitem(
            coord.control_updates.updates,
            ("default_charge_level", RANDOM_SERIAL),
            update,
        )
        await _command(coord, True)
        assert coord.client.start_charging.await_args.args[1] == limit

    await submit(12)
    await LivePowerSwitch(runtime).async_turn_off()
    await submit(amps)
    assert runtime.live_status.live_power_active == (amps != 12)


@pytest.mark.parametrize("charging", [False, True])
async def test_status_changes_before_start_headers(enphase_ev_command_site, charging):
    runtime = enphase_ev_command_site
    coord = runtime.coordinator
    await _prepare_command_baseline(runtime, not charging)

    async def start(*args, on_dispatch, **kwargs):
        await refresh(runtime, charging, pluggedIn=True)
        on_dispatch(True)
        return {"status": "ok"}

    coord.client.start_charging.side_effect = start
    await _command(coord, True, requested_amps=16)
    await LivePowerSwitch(runtime).async_turn_off()
    runtime.observe_evse_charging(None)
    await refresh(runtime, False, pluggedIn=True)
    await refresh(runtime, True, pluggedIn=True)
    assert runtime.live_status.live_power_active == charging
