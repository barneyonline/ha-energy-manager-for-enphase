"""Automatic Live Power uses only fresh EVSE status transitions."""

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest

from custom_components.enphase_ev.api_client import evse_surface
from custom_components.enphase_ev.options_flow import OptionsFlowHandler
from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData
from custom_components.enphase_ev.switch import LivePowerSwitch

from .random_ids import RANDOM_SERIAL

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
    client.trigger_message = AsyncMock()

    async def read_frames(*args, chargers=None, **kwargs):
        if chargers and chargers.request_readings:
            await chargers.request_readings(set(chargers.topics.values()))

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
