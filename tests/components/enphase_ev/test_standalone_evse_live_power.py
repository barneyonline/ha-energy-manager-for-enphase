"""Regression coverage for the standalone EVSE Live Power proof of concept."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
from unittest.mock import ANY, AsyncMock, Mock

import aiohttp
import pytest

from custom_components.enphase_ev.api_client import standalone_evse
from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData
from custom_components.enphase_ev.sensor import EnphasePowerSensor
from custom_components.enphase_ev.sensor_site_energy import EnphaseGridPowerSensor
from custom_components.enphase_ev.switch import LivePowerSwitch

from .api_test_helpers import make_client
from .random_ids import RANDOM_SERIAL

TOPIC = f"v2/evse/prod/live-stream/{RANDOM_SERIAL}"
AUTH = {
    "aws_authorizer": "fixture",
    "aws_digest": "signature",
    "aws_token_key": "enph_token",
    "aws_token_value": "token",
    "aws_iot_endpoint": "example-ats.iot.us-east-1.amazonaws.com",
}
LEASE = {"liveStreamTopicList": [TOPIC], "liveStreamDuration": 900}


def _payload(now, **fields):
    return json.dumps({"ts": now.isoformat(), **fields}).encode()


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("grid", [-200.5, 0, 379.03])
def test_decode_evse_frame(wrapped, grid):
    now = datetime.now(timezone.utc)
    payload = _payload(now, meter={"agg": grid}, power_imp={"agg": 1200})
    if wrapped:
        payload = json.dumps(payload.decode()).encode()
    timestamp, frame, charger = standalone_evse.decode_evse_frame(
        RANDOM_SERIAL, payload, now
    )
    assert timestamp == now
    assert frame.grid_w == grid
    assert frame.solar_w is None
    assert frame.home_w is None
    assert frame.battery_w is None
    assert frame.battery_charge_pct is None
    assert frame.received_at == now
    assert charger.serial == RANDOM_SERIAL
    assert charger.watts == 1200


def test_decode_standalone_phase_measurements():
    now = datetime.now(timezone.utc)
    _, frame, charger = standalone_evse.decode_evse_frame(
        RANDOM_SERIAL,
        _payload(
            now,
            meter={"agg": 11, "l1": -100, "l2": 0, "l3": 120},
            power_imp={"agg": 500, "l1": 0, "l2": 400, "l3": 200},
            ac_rms_v_imp={"l1": 230.5, "l2": 231, "l3": 232},
            ac_rms_i_imp={"l1": 0, "l2": 1.8, "l3": 0.9},
        ),
        now,
    )
    assert frame.grid_w == 11
    assert charger.watts == 500
    assert frame.phase_measurements == {
        "l1": {"grid_w": -100, "charger_w": 0, "voltage_v": 230.5, "current_a": 0},
        "l2": {"grid_w": 0, "charger_w": 400, "voltage_v": 231, "current_a": 1.8},
        "l3": {"grid_w": 120, "charger_w": 200, "voltage_v": 232, "current_a": 0.9},
    }
    assert charger.phase_measurements == {
        "l1": {"charger_w": 0, "voltage_v": 230.5, "current_a": 0},
        "l2": {"charger_w": 400, "voltage_v": 231, "current_a": 1.8},
        "l3": {"charger_w": 200, "voltage_v": 232, "current_a": 0.9},
    }


def test_invalid_or_missing_phase_measurements_are_not_invented():
    now = datetime.now(timezone.utc)
    _, frame, charger = standalone_evse.decode_evse_frame(
        RANDOM_SERIAL,
        _payload(
            now,
            meter={"agg": 0, "l1": True, "l2": -3, "l3": float("inf")},
            power_imp={"agg": 0, "l1": -1, "l2": 25_000, "l3": 0},
            ac_rms_v_imp={"l1": "230", "l2": -1, "l3": float("nan")},
            ac_rms_i_imp=["invalid"],
        ),
        now,
    )
    assert frame.phase_measurements == {
        "l2": {"grid_w": -3},
        "l3": {"charger_w": 0},
    }
    assert charger.phase_measurements == {"l3": {"charger_w": 0}}
    _, frame, charger = standalone_evse.decode_evse_frame(
        RANDOM_SERIAL, _payload(now, meter={"agg": 0}, power_imp={"agg": 0}), now
    )
    assert frame.phase_measurements is None
    assert charger.phase_measurements is None


def test_standalone_phase_only_readings_keep_totals_unknown():
    now = datetime.now(timezone.utc)
    _, frame, charger = standalone_evse.decode_evse_frame(
        RANDOM_SERIAL, _payload(now, meter={"l1": -10}), now
    )
    assert frame.grid_w is None
    assert frame.phase_measurements == {"l1": {"grid_w": -10}}
    assert charger is None

    _, frame, charger = standalone_evse.decode_evse_frame(
        RANDOM_SERIAL, _payload(now, power_imp={"l2": 0}, ac_rms_v_imp={"l2": 230}), now
    )
    assert frame.grid_w is None
    assert charger.watts is None
    assert (
        frame.phase_measurements
        == charger.phase_measurements
        == {"l2": {"charger_w": 0, "voltage_v": 230}}
    )


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"meter": {"agg": True}},
        {"meter": {"agg": "12"}},
        {"meter": {"agg": float("inf")}},
        {"meter": {"agg": float("nan")}},
        {"meter": {"agg": 1_000_000}},
        {"power_imp": {"agg": -1}},
        {"power_imp": {"agg": 25_000}},
        {"meter": [], "power_imp": None},
    ],
)
def test_invalid_measurements(fields):
    now = datetime.now(timezone.utc)
    assert (
        standalone_evse.decode_evse_frame(RANDOM_SERIAL, _payload(now, **fields), now)
        is None
    )


@pytest.mark.parametrize("offset", [-16, 6])
def test_invalid_sample_age(offset):
    now = datetime.now(timezone.utc)
    raw = _payload(now + timedelta(seconds=offset), meter={"agg": 5})
    assert standalone_evse.decode_evse_frame(RANDOM_SERIAL, raw, now) is None


@pytest.mark.parametrize(
    "payload",
    [b"invalid", b"[]", b"{}", b'{"ts":"bad"}', b'{"ts":"2026-01-01T10:00:00"}'],
)
def test_invalid_timestamp_or_json(payload):
    assert (
        standalone_evse.decode_evse_frame(
            RANDOM_SERIAL, payload, datetime.now(timezone.utc)
        )
        is None
    )


def test_partial_evse_measurements_are_not_invented():
    now = datetime.now(timezone.utc)
    _, frame, charger = standalone_evse.decode_evse_frame(
        RANDOM_SERIAL, _payload(now, meter={"agg": 0}), now
    )
    assert frame.grid_w == 0
    assert charger is None
    _, frame, charger = standalone_evse.decode_evse_frame(
        RANDOM_SERIAL, _payload(now, power_imp={"agg": 0}), now
    )
    assert frame.grid_w is None
    assert charger.watts == 0


@pytest.mark.parametrize("control_active", [False, True])
async def test_standalone_stream_reuses_mqtt_and_cleans_up(control_active):
    client = make_client()
    client._json = AsyncMock(return_value={"data": AUTH})
    client.start_live_stream = AsyncMock(return_value={"data": LEASE})
    client.stop_live_stream = AsyncMock()
    now = datetime.now(timezone.utc)
    payload = _payload(now, meter={"agg": -123}, power_imp={"agg": 700})
    topic_field = client._mqtt_string(TOPIC)
    packet = client._mqtt_packet(0x30, topic_field + payload)
    buffer = bytearray(
        client._mqtt_packet(0x31, topic_field + payload)
        + client._mqtt_packet(0x30, client._mqtt_string("other") + payload)
        + client._mqtt_packet(0x30, topic_field + b"bad")
        + packet
        + packet
    )
    ws = Mock(send_bytes=AsyncMock())
    subscribed = Mock()

    @asynccontextmanager
    async def subscription(*args, **kwargs):
        subscribed(*args, **kwargs)
        yield ws, buffer

    client._mqtt_subscription = subscription
    client._receive_mqtt_message = AsyncMock(return_value=aiohttp.WSMsgType.CLOSED)
    receive, ended, deadline, charger = Mock(), Mock(), Mock(), Mock()
    await standalone_evse.stream_standalone_evse(
        client,
        RANDOM_SERIAL,
        receive,
        ended,
        deadline,
        receive_charger=charger,
        control_stream_active=lambda: control_active,
    )
    client._json.assert_awaited_once_with(
        "GET",
        ANY,
        headers=ANY,
        allow_reauth=False,
        sensitive_response=True,
        retry_after_from_headers=True,
    )
    assert (
        "/evse_controller/api/v1/aws_sigv4/livestream/"
        in client._json.call_args.args[1]
    )
    client.start_live_stream.assert_awaited_once_with(allow_reauth=False)
    endpoint, topic, username = subscribed.call_args.args
    assert endpoint == AUTH["aws_iot_endpoint"]
    assert topic == TOPIC
    assert "evse-count=1" in username and "env=prod" in username
    assert receive.call_count == charger.call_count == 1
    assert receive.call_args.args[0].grid_w == -123
    assert charger.call_args.args[0].watts == 700
    assert 0 < deadline.call_args.args[0] - asyncio.get_running_loop().time() <= 900
    ws.send_bytes.assert_awaited_once_with(b"\xe0\x00")
    ended.assert_called_once()
    assert client.stop_live_stream.await_count == (0 if control_active else 1)
    assert client._live_status_sessions.trial is None
    assert not client.charger_monitoring_active


@pytest.mark.parametrize(
    ("auth", "lease", "started"),
    [
        (None, LEASE, False),
        ({**AUTH, "aws_iot_endpoint": "other.example"}, LEASE, False),
        ({**AUTH, "aws_digest": None}, LEASE, False),
        (AUTH, None, True),
        (AUTH, {**LEASE, "liveStreamTopicList": ["wrong"]}, True),
        (AUTH, {**LEASE, "liveStreamDuration": 0}, True),
        (AUTH, {**LEASE, "liveStreamDuration": True}, True),
        (AUTH, {**LEASE, "liveStreamDuration": 901}, True),
    ],
)
async def test_invalid_authorizer_or_lease(auth, lease, started):
    client = make_client()
    client._json = AsyncMock(return_value={"data": auth})
    client.start_live_stream = AsyncMock(return_value={"data": lease})
    client.stop_live_stream = AsyncMock()
    client._mqtt_subscription = Mock()
    receive, ended, deadline = Mock(), Mock(), Mock()
    await standalone_evse.stream_standalone_evse(
        client,
        RANDOM_SERIAL,
        receive,
        ended,
        deadline,
        receive_charger=Mock(),
        control_stream_active=lambda: False,
    )
    client._mqtt_subscription.assert_not_called()
    assert client.start_live_stream.await_count == int(started)
    assert client.stop_live_stream.await_count == int(started)
    assert client._live_status_sessions.trial is None
    ended.assert_called_once()
    receive.assert_not_called()


async def test_cancel_standalone_stream_releases_lease():
    client = make_client()
    client._json = AsyncMock(return_value={"data": AUTH})
    client.start_live_stream = AsyncMock(return_value={"data": LEASE})
    client.stop_live_stream = AsyncMock()
    ws = Mock(send_bytes=AsyncMock())
    waiting = asyncio.Event()

    @asynccontextmanager
    async def subscription(*args, **kwargs):
        yield ws, bytearray()

    async def read(*args, **kwargs):
        waiting.set()
        await asyncio.Future()

    client._mqtt_subscription = subscription
    client._receive_mqtt_message = read
    ended = Mock()
    task = asyncio.create_task(
        standalone_evse.stream_standalone_evse(
            client,
            RANDOM_SERIAL,
            Mock(),
            ended,
            Mock(),
            receive_charger=Mock(),
            control_stream_active=lambda: False,
        )
    )
    await asyncio.wait_for(waiting.wait(), 1)
    assert client.charger_monitoring_active
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    client.stop_live_stream.assert_awaited_once()
    ended.assert_called_once()
    assert not client.charger_monitoring_active


@pytest.mark.parametrize("failure", ["deadline", "grid", "charger"])
async def test_callback_error_surfaces_after_lease_cleanup(failure):
    client = make_client()
    client._json = AsyncMock(return_value={"data": AUTH})
    client.start_live_stream = AsyncMock(return_value={"data": LEASE})
    client.stop_live_stream = AsyncMock()
    payload = _payload(datetime.now(timezone.utc), power_imp={"agg": 0})

    @asynccontextmanager
    async def subscription(*args, **kwargs):
        packet = client._mqtt_packet(0x30, client._mqtt_string(TOPIC) + payload)
        yield Mock(send_bytes=AsyncMock()), bytearray(packet)

    client._mqtt_subscription = subscription
    callbacks = {name: Mock() for name in ("deadline", "grid", "charger")}
    error = ValueError("invalid entity update")
    callbacks[failure].side_effect = error
    ended = Mock()
    with pytest.raises(RuntimeError, match="callback failed") as exc:
        await standalone_evse.stream_standalone_evse(
            client,
            RANDOM_SERIAL,
            callbacks["grid"],
            ended,
            callbacks["deadline"],
            receive_charger=callbacks["charger"],
            control_stream_active=lambda: False,
        )
    assert exc.value.__cause__ is error
    ended.assert_called_once()
    client.stop_live_stream.assert_awaited_once()
    assert client._live_status_sessions.trial is None
    assert not client.charger_monitoring_active


def _confirm_standalone(coord):
    """Reproduce a standalone site's independently confirmed inventories."""
    coord._devices_inventory_ready = False
    coord._type_device_buckets = {}
    coord.inventory_runtime._gateway_inventory_observed = True
    coord.inventory_runtime._gateway_inventory_empty = True
    coord._status_charger_data_authoritative = True
    coord._status_charger_data_serials = [RANDOM_SERIAL]


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("empty_dashboard", ("standalone_evse", RANDOM_SERIAL)),
        ("complete_dashboard", ("standalone_evse", RANDOM_SERIAL)),
        ("gateway", ("gateway", "gateway")),
        ("envoy_bucket", (None, None)),
        ("expired_empty", (None, None)),
        ("unknown_gateway", (None, None)),
        ("nonempty_gateway", (None, None)),
        ("unverified_gateway", (None, None)),
        ("missing_inventory", (None, None)),
        ("missing_runtime", (None, None)),
        ("gateway_error", (None, None)),
        ("envoy_error", (None, None)),
        ("non_authoritative_status", (None, None)),
        ("missing_status_serials", (None, None)),
        ("empty_status", (None, None)),
        ("blank_serial", (None, None)),
        ("multiple_chargers", (None, None)),
        ("site_only", (None, None)),
        ("reload_pending", (None, None)),
    ],
)
def test_route_selection(coordinator_factory, monkeypatch, case, expected):
    coord = coordinator_factory()
    _confirm_standalone(coord)
    if case == "complete_dashboard":
        coord._devices_inventory_ready = True
    elif case == "gateway":
        monkeypatch.setattr(
            coord.inventory_view, "primary_gateway_serial", lambda: "gateway"
        )
    elif case == "envoy_bucket":
        monkeypatch.setattr(coord.inventory_view, "has_type", lambda _: True)
    elif case == "expired_empty":
        coord.inventory_runtime._gateway_inventory_verified_until = 0
    elif case == "unknown_gateway":
        coord.inventory_runtime._gateway_inventory_observed = False
        coord.inventory_runtime._dashboard_inventory_observed = True
    elif case == "nonempty_gateway":
        coord.inventory_runtime._gateway_inventory_empty = False
    elif case == "unverified_gateway":
        coord.inventory_runtime._unverified_gateway_serials = {"gateway"}
    elif case == "missing_inventory":
        monkeypatch.setattr(coord, "inventory_view", None)
    elif case == "missing_runtime":
        monkeypatch.setattr(coord, "inventory_runtime", None)
        monkeypatch.setattr(
            coord.inventory_view, "primary_gateway_serial", lambda: None
        )
    elif case == "gateway_error":
        monkeypatch.setattr(
            coord.inventory_view,
            "primary_gateway_serial",
            Mock(side_effect=RuntimeError("inventory unavailable")),
        )
    elif case == "envoy_error":
        monkeypatch.setattr(
            coord.inventory_view,
            "has_type",
            Mock(side_effect=RuntimeError("inventory unavailable")),
        )
    elif case == "non_authoritative_status":
        coord._status_charger_data_authoritative = False
    elif case == "missing_status_serials":
        coord._status_charger_data_serials = None
    elif case == "empty_status":
        coord._status_charger_data_serials = []
    elif case == "blank_serial":
        coord._status_charger_data_serials = [""]
    elif case == "multiple_chargers":
        coord._status_charger_data_serials = [RANDOM_SERIAL, "second"]
    elif case == "site_only":
        coord.site_only = True
    elif case == "reload_pending":
        coord._reload_core_pending = True
    runtime = EnphaseRuntimeData(coord)
    assert runtime.live_power_route() == expected
    assert runtime.live_power_serial() == expected[1]
    assert runtime.standalone_live_serial() == (
        expected[1] if expected[0] == "standalone_evse" else None
    )
    if expected[0] == "standalone_evse":
        expected_capability = True
    elif case in {"empty_status", "multiple_chargers", "site_only"}:
        expected_capability = False
    else:
        expected_capability = None
    assert runtime.standalone_live_capability() is expected_capability


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("confirmed", False),
        ("reload_pending", None),
        ("missing_inventory", None),
        ("unready", None),
        ("conflicting_empty", None),
        ("unverified", None),
        ("expired", None),
    ],
)
def test_gateway_capability_requires_confirmed_inventory(
    coordinator_factory, monkeypatch, case, expected
):
    """Keep the original gateway route, but do not prune on a cached identity."""
    coord = coordinator_factory()
    _confirm_standalone(coord)
    inventory = coord.inventory_runtime
    inventory._gateway_inventory_empty = False
    monkeypatch.setattr(
        coord.inventory_view, "primary_gateway_serial", lambda: "gateway"
    )
    if case == "reload_pending":
        coord._reload_core_pending = True
    elif case == "missing_inventory":
        monkeypatch.setattr(coord, "inventory_runtime", None)
    elif case == "unready":
        inventory._gateway_inventory_observed = False
        inventory._dashboard_inventory_observed = True
    elif case == "conflicting_empty":
        inventory._gateway_inventory_empty = True
    elif case == "unverified":
        inventory._unverified_gateway_serials = {"gateway"}
    elif case == "expired":
        inventory._gateway_inventory_verified_until = 0

    runtime = EnphaseRuntimeData(coord)
    assert runtime.live_power_route() == ("gateway", "gateway")
    assert runtime.standalone_live_capability() is expected


async def test_standalone_runtime_uses_grid_listener_and_stops_on_gateway_discovery(
    hass, coordinator_factory, monkeypatch
):
    coord = coordinator_factory()
    _confirm_standalone(coord)
    assert coord.active_evse_serials() is None
    runtime = EnphaseRuntimeData(coord)
    runtime.configure_live_meters(battery=False, consumption=False, grid=False)
    assert coord.client.live_power_fields == {"solar_w"}
    assert not runtime.live_status.sensors_ready
    remove = runtime.live_status.subscribe(
        "grid_power", Mock(), Mock(return_value=None), entity_id=lambda: "sensor.grid"
    )
    assert runtime.live_status.sensor_entity_ids == {"grid_w": "sensor.grid"}
    assert runtime.live_status.sensors_ready
    switch = LivePowerSwitch(runtime)
    assert switch.available
    assert switch.device_info is not None
    assert switch.device_info.name == "Enphase Cloud"
    grid_sensor = EnphaseGridPowerSensor(coord)
    grid_sensor._live_status = runtime.live_status
    charger_sensor = EnphasePowerSensor(coord, RANDOM_SERIAL)
    charger_sensor._charger_live_status = runtime.live_status
    remove_charger = runtime.live_status.subscribe_charger(RANDOM_SERIAL, Mock())
    ready = asyncio.Event()

    async def stream(client, serial, receive, ended, set_deadline, **kwargs):
        assert client is coord.client
        assert serial == RANDOM_SERIAL
        now = datetime.now(timezone.utc)
        _, frame, charger = standalone_evse.decode_evse_frame(
            serial,
            _payload(
                now,
                meter={"agg": 123, "l1": 123, "l2": 0},
                power_imp={"agg": 700, "l1": 700},
            ),
            now,
        )
        receive(frame)
        kwargs["receive_charger"](charger)
        ready.set()
        await asyncio.Future()

    monkeypatch.setattr(
        "custom_components.enphase_ev.runtime_data.stream_standalone_evse", stream
    )
    try:
        assert runtime.start_live_power(hass)
        await asyncio.wait_for(ready.wait(), 1)
        assert runtime.live_status.snapshot.grid_w == 123
        grid_attrs = grid_sensor.extra_state_attributes
        charger_attrs = charger_sensor.extra_state_attributes
        assert grid_attrs["phase_measurements"] == {
            "l1": {"grid_w": 123, "charger_w": 700},
            "l2": {"grid_w": 0},
        }
        assert charger_attrs["phase_measurements"] == {"l1": {"charger_w": 700}}
        assert (
            grid_attrs["live_status_received_at_utc"] == charger_attrs["sampled_at_utc"]
        )
        assert (
            runtime.live_status._expiry.when() - asyncio.get_running_loop().time()
        ) == pytest.approx(standalone_evse.EVSE_LIVE_FRESHNESS_S, abs=1)
        monkeypatch.setattr(
            coord.inventory_view, "primary_gateway_serial", lambda: "gateway"
        )
        runtime.sync_live_status_gateway()
        assert not runtime.live_status.live_power_active
        assert runtime.live_status.snapshot is None
        assert runtime.live_power_serial() == "gateway"
        assert "phase_measurements" not in grid_sensor.extra_state_attributes
        assert "phase_measurements" not in charger_sensor.extra_state_attributes
    finally:
        await runtime.live_status.async_stop()
        remove_charger()
        remove()


async def test_grid_only_updates_do_not_extend_charger_freshness(
    hass, coordinator_factory, monkeypatch, advance_enphase_loop_time
):
    coord = coordinator_factory()
    _confirm_standalone(coord)
    runtime = EnphaseRuntimeData(coord)
    runtime.configure_live_meters(battery=False, consumption=False, grid=False)
    live = runtime.live_status
    remove = live.subscribe(
        "grid_power", Mock(), Mock(return_value=None), entity_id=lambda: "sensor.grid"
    )
    remove_charger = live.subscribe_charger(RANDOM_SERIAL, Mock())
    sensor = EnphasePowerSensor(coord, RANDOM_SERIAL)
    sensor._charger_live_status = live
    ready = asyncio.Event()

    async def stream(client, serial, receive, ended, set_deadline, **kwargs):
        now = datetime.now(timezone.utc)
        _, frame, charger = standalone_evse.decode_evse_frame(
            serial, _payload(now, power_imp={"l1": 700}), now
        )
        receive(frame)
        kwargs["receive_charger"](charger)
        ready.set()
        await asyncio.Future()

    monkeypatch.setattr(
        "custom_components.enphase_ev.runtime_data.stream_standalone_evse", stream
    )
    try:
        assert runtime.start_live_power(hass)
        await asyncio.wait_for(ready.wait(), 1)
        assert sensor.native_value is None
        assert sensor.extra_state_attributes["phase_measurements"] == {
            "l1": {"charger_w": 700}
        }
        advance_enphase_loop_time(10)
        now = datetime.now(timezone.utc)
        _, frame, _ = standalone_evse.decode_evse_frame(
            RANDOM_SERIAL, _payload(now, meter={"agg": 100}), now
        )
        live._queue_frame(asyncio.get_running_loop(), frame)
        advance_enphase_loop_time(6)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert live.live_power_active
        assert live.snapshot.grid_w == 100
        assert live.charger_reading(RANDOM_SERIAL, idle_reported_at_ts=None) is None
        assert "phase_measurements" not in sensor.extra_state_attributes
    finally:
        await live.async_stop()
        remove_charger()
        remove()


async def test_automatic_control_stop_keeps_standalone_lease(coordinator_factory):
    coord = coordinator_factory()
    coord._streaming = True
    coord._streaming_until = None
    coord.client._live_status_sessions.charger_monitoring_until = (
        asyncio.get_running_loop().time() + 60
    )
    coord.client.stop_live_stream = AsyncMock()
    await coord.async_stop_streaming(manual=False)
    coord.client.stop_live_stream.assert_not_awaited()
    assert not coord._streaming


@pytest.mark.parametrize("reason", ["serial", "trial", "readback"])
async def test_busy_or_invalid_route_does_not_request_cloud(reason):
    client = make_client()
    client._json = AsyncMock()
    sessions = client._live_status_sessions
    if reason == "trial":
        sessions.trial = asyncio.current_task()
    if reason == "readback":
        sessions.readbacks = 1
    ended = Mock()
    await standalone_evse.stream_standalone_evse(
        client,
        "bad/#" if reason == "serial" else RANDOM_SERIAL,
        Mock(),
        ended,
        Mock(),
        receive_charger=Mock(),
        control_stream_active=lambda: False,
    )
    ended.assert_called_once()
    client._json.assert_not_awaited()


@pytest.mark.parametrize("failure", ["authorizer", "start", "socket", "stop"])
async def test_cloud_failure_does_not_leave_monitoring_active(failure):
    client = make_client()
    client._json = AsyncMock(return_value={"data": AUTH})
    client.start_live_stream = AsyncMock(return_value={"data": LEASE})
    client.stop_live_stream = AsyncMock()
    error = aiohttp.ClientConnectionError("private details")
    if failure == "authorizer":
        client._json.side_effect = error
    if failure == "start":
        client.start_live_stream.side_effect = error
    if failure == "stop":
        client.stop_live_stream.side_effect = error

    @asynccontextmanager
    async def subscription(*args, **kwargs):
        if failure == "socket":
            raise error
        yield Mock(send_bytes=AsyncMock()), bytearray()

    client._mqtt_subscription = subscription
    client._receive_mqtt_message = AsyncMock(return_value=aiohttp.WSMsgType.CLOSED)
    ended = Mock()
    await standalone_evse.stream_standalone_evse(
        client,
        RANDOM_SERIAL,
        Mock(),
        ended,
        Mock(),
        receive_charger=Mock(),
        control_stream_active=lambda: False,
    )
    assert client.stop_live_stream.await_count == int(failure in {"socket", "stop"})
    assert not client.charger_monitoring_active
    assert client._live_status_sessions.trial is None
    ended.assert_called_once()


@pytest.mark.parametrize("disconnect_error", [False, True])
@pytest.mark.parametrize("expiry", ["loop", "timeout"])
async def test_standalone_stream_keepalive_and_lease_expiry(
    advance_enphase_loop_time, disconnect_error, expiry
):
    """Keep the stream alive after a quiet period and release its bounded lease."""
    client = make_client()
    client._json = AsyncMock(return_value={"data": AUTH})
    client.start_live_stream = AsyncMock(
        return_value={"data": {**LEASE, "liveStreamDuration": 45}}
    )
    client.stop_live_stream = AsyncMock()
    topic_field = client._mqtt_string(TOPIC)
    now = datetime.now(timezone.utc)
    buffer = bytearray(
        client._mqtt_packet(0x30, topic_field + _payload(now, meter={"agg": 123}))
    )
    second_packet = client._mqtt_packet(
        0x30,
        topic_field
        + _payload(
            now + timedelta(seconds=1), meter={"agg": 456}, power_imp={"agg": 700}
        ),
    )

    async def send(data):
        if data == b"\xe0\x00" and disconnect_error:
            raise aiohttp.ClientConnectionError("disconnect failed")

    ws = Mock(send_bytes=AsyncMock(side_effect=send))

    @asynccontextmanager
    async def subscription(*args, **kwargs):
        yield ws, buffer

    read_count = 0

    async def read(_ws, incoming, timeout, *, max_packet_size):
        nonlocal read_count
        read_count += 1
        assert _ws is ws
        assert timeout > 0
        assert max_packet_size == 64 * 1024
        if read_count == 1:
            # Quiet socket: the next iteration must send a keepalive packet.
            advance_enphase_loop_time(16)
            raise TimeoutError
        if read_count == 2:
            incoming.extend(b"\xd0\x00" + second_packet)
            return aiohttp.WSMsgType.BINARY
        assert read_count == 3
        # Exceed the provider's 45-second lease without real-time sleeps.
        advance_enphase_loop_time(45)
        if expiry == "timeout":
            # The real asyncio deadline cancels this pending receive.
            await asyncio.Future()
        return aiohttp.WSMsgType.BINARY

    client._mqtt_subscription = subscription
    client._receive_mqtt_message = AsyncMock(side_effect=read)
    receive, ended, deadline, charger = Mock(), Mock(), Mock(), Mock()
    started_at = asyncio.get_running_loop().time()
    await standalone_evse.stream_standalone_evse(
        client,
        RANDOM_SERIAL,
        receive,
        ended,
        deadline,
        receive_charger=charger,
        control_stream_active=lambda: False,
    )

    client.start_live_stream.assert_awaited_once_with(allow_reauth=False)
    deadline.assert_called_once()
    assert deadline.call_args.args[0] == pytest.approx(started_at + 45, abs=1)
    assert client._receive_mqtt_message.await_count == 3
    assert [entry.args[0].grid_w for entry in receive.call_args_list] == [123, 456]
    charger.assert_called_once()
    assert charger.call_args.args[0].watts == 700
    assert [entry.args[0] for entry in ws.send_bytes.await_args_list] == [
        b"\xc0\x00",
        b"\xe0\x00",
    ]
    client.stop_live_stream.assert_awaited_once()
    ended.assert_called_once()
    assert not client.charger_monitoring_active
    assert client._live_status_sessions.trial is None


async def test_standalone_stream_disconnect_timeout_releases_lease(
    advance_enphase_loop_time,
):
    """A stalled disconnect must not prevent release of the site-wide lease."""
    client = make_client()
    client._json = AsyncMock(return_value={"data": AUTH})
    client.start_live_stream = AsyncMock(return_value={"data": LEASE})
    client.stop_live_stream = AsyncMock()

    async def send(data):
        assert data == b"\xe0\x00"
        advance_enphase_loop_time(3)
        await asyncio.Future()

    ws = Mock(send_bytes=AsyncMock(side_effect=send))

    @asynccontextmanager
    async def subscription(*args, **kwargs):
        yield ws, bytearray()

    client._mqtt_subscription = subscription
    client._receive_mqtt_message = AsyncMock(return_value=aiohttp.WSMsgType.CLOSED)
    ended = Mock()
    await standalone_evse.stream_standalone_evse(
        client,
        RANDOM_SERIAL,
        Mock(),
        ended,
        Mock(),
        receive_charger=Mock(),
        control_stream_active=lambda: False,
    )

    ws.send_bytes.assert_awaited_once_with(b"\xe0\x00")
    client.stop_live_stream.assert_awaited_once()
    ended.assert_called_once()
    assert not client.charger_monitoring_active
    assert client._live_status_sessions.trial is None
