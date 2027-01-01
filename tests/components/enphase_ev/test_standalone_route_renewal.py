"""Keep standalone Live Power stable while its inventory proof is renewed."""

import asyncio
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.enphase_ev.api_models import LiveStatusFrame
from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData
from custom_components.enphase_ev.switch import LivePowerSwitch

from .random_ids import RANDOM_SERIAL
from .test_standalone_evse_live_power import _confirm_standalone


@pytest.fixture
def enphase_standalone_site(coordinator_factory, monkeypatch):
    coord = coordinator_factory()
    _confirm_standalone(coord)
    coord.update_interval = timedelta(seconds=60)
    runtime = EnphaseRuntimeData(coord)
    runtime.configure_live_meters(battery=False, consumption=False, grid=False)
    runtime.live_status.subscribe(
        "grid_power", Mock(), Mock(return_value=None), entity_id=lambda: "sensor.grid"
    )

    async def stream(client, serial, receive, ended, set_deadline, **kwargs):
        set_deadline(asyncio.get_running_loop().time() + 60)
        await asyncio.Event().wait()

    monkeypatch.setattr(
        "custom_components.enphase_ev.runtime_data.stream_standalone_evse", stream
    )
    return runtime


def _expire(runtime, age):
    inventory = runtime.coordinator.inventory_runtime
    deadline = time.monotonic() - age
    inventory._gateway_inventory_verified_until = deadline
    inventory._devices_inventory_cache_until = deadline


def test_renewal_gap_keeps_display_but_not_the_command_route(
    hass, enphase_standalone_site
):
    switch = LivePowerSwitch(enphase_standalone_site)
    switch.hass = hass
    _expire(enphase_standalone_site, 5)
    assert switch.available
    assert switch.device_info.name == "Enphase Cloud"
    assert switch.extra_state_attributes["data_source"] == "standalone_evse"
    assert enphase_standalone_site.standalone_live_serial() == RANDOM_SERIAL
    assert enphase_standalone_site.live_power_route() == (None, None)


@pytest.mark.parametrize(
    "case", ["overdue", "failed", "unconfirmed", "no_interval", "gateway"]
)
def test_renewal_gap_requires_a_pending_regular_read(enphase_standalone_site, case):
    coord = enphase_standalone_site.coordinator
    inventory = coord.inventory_runtime
    _expire(enphase_standalone_site, 89)
    assert LivePowerSwitch(enphase_standalone_site).available
    if case == "overdue":
        _expire(enphase_standalone_site, 91)
    elif case == "failed":
        coord._note_endpoint_family_failure("inventory_topology", TimeoutError())
    elif case == "unconfirmed":
        inventory._devices_inventory_cache_until = time.monotonic() + 500
    elif case == "no_interval":
        coord.update_interval = None
    else:
        inventory._gateway_inventory_empty = False
    assert not LivePowerSwitch(enphase_standalone_site).available


async def test_renewal_gap_keeps_the_running_session(hass, enphase_standalone_site):
    try:
        assert enphase_standalone_site.start_live_power(hass)
        _expire(enphase_standalone_site, 5)
        enphase_standalone_site.sync_live_status_gateway()
        assert enphase_standalone_site.live_status.live_power_active
        # The same transition without a pending renewal still ends the stream.
        _expire(enphase_standalone_site, 91)
        enphase_standalone_site.sync_live_status_gateway()
        assert not enphase_standalone_site.live_status.live_power_active
    finally:
        await enphase_standalone_site.live_status.async_stop()


@pytest.mark.parametrize("gateway", [False, True])
async def test_turn_on_renews_the_proof_first(hass, enphase_standalone_site, gateway):
    coord = enphase_standalone_site.coordinator
    coord.client.devices_inventory = AsyncMock(
        return_value={
            "result": [
                {
                    "type": "envoy",
                    "devices": (
                        [{"serial_number": "GW", "name": "IQ Gateway"}]
                        if gateway
                        else []
                    ),
                }
            ]
        }
    )
    coord.client.stream_live_power = AsyncMock()
    switch = LivePowerSwitch(enphase_standalone_site)
    switch.hass = hass
    _expire(enphase_standalone_site, 5)
    try:
        await switch.async_turn_on()
        coord.client.devices_inventory.assert_awaited_once()
        assert enphase_standalone_site.live_power_route()[0] == (
            "gateway" if gateway else "standalone_evse"
        )
        await switch.async_turn_on()
        coord.client.devices_inventory.assert_awaited_once()
    finally:
        await enphase_standalone_site.live_status.async_stop()


async def test_turn_on_rejects_an_unconfirmed_source(hass, enphase_standalone_site):
    enphase_standalone_site.coordinator.client.devices_inventory = AsyncMock(
        side_effect=TimeoutError
    )
    switch = LivePowerSwitch(enphase_standalone_site)
    switch.hass = hass
    _expire(enphase_standalone_site, 5)
    with pytest.raises(ServiceValidationError):
        await switch.async_turn_on()
    assert not enphase_standalone_site.live_status.live_power_active


@pytest.mark.parametrize("renewed", [False, True])
async def test_pending_inventory_cannot_extend_live_power(
    hass, enphase_standalone_site, monkeypatch, renewed
):
    frames = asyncio.get_running_loop().create_future()
    reading = asyncio.Event()
    release = asyncio.Event()

    async def stream(client, serial, receive, *args, **kwargs):
        frames.set_result(receive)
        await asyncio.Future()

    async def delayed_inventory(**kwargs):
        reading.set()
        await release.wait()
        return {"result": [{"type": "envoy", "devices": []}]}

    monkeypatch.setattr(
        "custom_components.enphase_ev.runtime_data.stream_standalone_evse", stream
    )
    client = enphase_standalone_site.coordinator.client
    client.devices_inventory = AsyncMock(side_effect=delayed_inventory)
    renewal = None
    try:
        assert enphase_standalone_site.start_live_power(hass)
        receive = await asyncio.wait_for(frames, 1)
        _expire(enphase_standalone_site, 85)
        enphase_standalone_site.sync_live_status_gateway()
        renewal = asyncio.create_task(
            enphase_standalone_site.async_renew_live_power_route()
        )
        await asyncio.wait_for(reading.wait(), 1)
        clock = time.monotonic
        for offset in (0, 4, 6):
            monkeypatch.setattr(
                time, "monotonic", lambda offset=offset: clock() + offset
            )
            receive(LiveStatusFrame(None, None, 123, None, None, datetime.now(UTC)))
            # Let due callbacks run without another coordinator publication.
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            if offset < 5:
                assert enphase_standalone_site.live_status.live_power_active
                assert enphase_standalone_site.live_status.snapshot.grid_w == 123
            if renewed and offset == 4:
                release.set()
                await asyncio.wait_for(renewal, 1)
        assert renewal.done() is renewed
        client.devices_inventory.assert_awaited_once()
        if renewed:
            assert enphase_standalone_site.live_status.live_power_active
            assert enphase_standalone_site.live_status.snapshot.grid_w == 123
            assert (
                enphase_standalone_site.live_status._route_check.when()
                > time.monotonic()
            )
            return
        assert not enphase_standalone_site.live_status.live_power_active
        assert enphase_standalone_site.live_status.snapshot is None
    finally:
        if renewal is not None:
            renewal.cancel()
            await asyncio.gather(renewal, return_exceptions=True)
        await enphase_standalone_site.live_status.async_stop()


@pytest.mark.parametrize("failed", [False, True])
async def test_session_route_timer_tracks_inventory_and_stop(
    hass, enphase_standalone_site, failed
):
    _expire(enphase_standalone_site, -10)
    live = enphase_standalone_site.live_status
    try:
        assert enphase_standalone_site.start_live_power(hass)
        original = live._route_check
        assert original is not None
        enphase_standalone_site.sync_live_status_gateway()
        assert live._route_check is original
        _expire(enphase_standalone_site, 5)
        if failed:
            enphase_standalone_site.coordinator._note_endpoint_family_failure(
                "inventory_topology", TimeoutError()
            )
        enphase_standalone_site.sync_live_status_gateway()
        assert original.cancelled()
        if failed:
            assert not live.live_power_active
            assert live._route_check is None
            return
        pending = live._route_check
        assert pending is not None
        _expire(enphase_standalone_site, -600)
        enphase_standalone_site.sync_live_status_gateway()
        renewed = live._route_check
        assert pending.cancelled()
        assert live.live_power_active
        assert renewed.when() > original.when()
    finally:
        await live.async_stop()
    assert renewed.cancelled()
    assert live._route_check is None


def test_standalone_start_requires_ready_sensors(hass, coordinator_factory):
    coord = coordinator_factory()
    _confirm_standalone(coord)
    runtime = EnphaseRuntimeData(coord)
    assert runtime.live_power_serial() == RANDOM_SERIAL
    assert not runtime.start_live_power(hass)
    assert runtime.live_status._route_check is None


@pytest.mark.parametrize("outcome", ["timeout", "unconfirmed", "renewed"])
async def test_turn_on_rechecks_running_session(
    hass, enphase_standalone_site, monkeypatch, outcome
):
    frames = asyncio.get_running_loop().create_future()

    async def stream(client, serial, receive, *args, **kwargs):
        frames.set_result(receive)
        await asyncio.Future()

    monkeypatch.setattr(
        "custom_components.enphase_ev.runtime_data.stream_standalone_evse", stream
    )
    client = enphase_standalone_site.coordinator.client
    client.devices_inventory = AsyncMock(
        side_effect=TimeoutError if outcome == "timeout" else None,
        return_value={
            "result": [{"type": "envoy", "devices": []}] if outcome == "renewed" else []
        },
    )
    switch = LivePowerSwitch(enphase_standalone_site)
    switch.hass = hass
    live = enphase_standalone_site.live_status
    try:
        await switch.async_turn_on()
        receive = await asyncio.wait_for(frames, 1)
        _expire(enphase_standalone_site, 5)
        enphase_standalone_site.sync_live_status_gateway()
        receive(LiveStatusFrame(None, None, 123, None, None, datetime.now(UTC)))
        assert live.snapshot.grid_w == 123
        assert switch.available
        if outcome == "renewed":
            await switch.async_turn_on()
            assert live.live_power_active
            assert live.snapshot.grid_w == 123
        else:
            with pytest.raises(ServiceValidationError):
                await switch.async_turn_on()
            assert not live.live_power_active
            assert live._route_check is None
        client.devices_inventory.assert_awaited_once()
        # Advance past the display throttle, well within the grace period.
        clock = time.monotonic
        monkeypatch.setattr(time, "monotonic", lambda: clock() + 2)
        receive(LiveStatusFrame(None, None, 456, None, None, datetime.now(UTC)))
        if outcome == "renewed":
            assert live.snapshot.grid_w == 456
        else:
            assert live.snapshot is None
    finally:
        await live.async_stop()


async def test_idle_switch_publishes_expiry_without_poll(
    enphase_standalone_site, monkeypatch
):
    runtime = enphase_standalone_site
    coord = runtime.coordinator
    switch = LivePowerSwitch(runtime)
    published = []
    schedule = Mock(return_value=Mock())
    monkeypatch.setattr(
        "custom_components.enphase_ev.coordinator.async_call_later", schedule
    )
    remove = coord.async_add_listener(lambda: published.append(switch.available))
    try:
        _expire(runtime, 85)
        coord.publish_runtime_state_update("inventory")
        assert published == [True]
        _, delay, expire = schedule.call_args.args
        assert delay == pytest.approx(5, abs=0.5)
        _expire(runtime, 91)
        expire(datetime.now(UTC))
        assert published == [True, False]
        coord.client.devices_inventory = AsyncMock(
            return_value={"result": [{"type": "envoy", "devices": []}]}
        )
        await coord.inventory_runtime._async_refresh_devices_inventory()
        assert published[-1]
    finally:
        remove()
        coord._clear_source_expiry()


@pytest.mark.parametrize("outcome", ["timeout", "http400", "invalid", "inconclusive"])
async def test_scheduled_read_ends_grace_immediately(
    hass, enphase_standalone_site, outcome
):
    runtime = enphase_standalone_site
    coord = runtime.coordinator
    switch = LivePowerSwitch(runtime)
    error = {
        "timeout": TimeoutError(),
        "http400": aiohttp.ClientResponseError(Mock(), (), status=400),
    }.get(outcome)
    coord.client.devices_inventory = AsyncMock(
        side_effect=error, return_value={} if outcome == "invalid" else {"result": []}
    )
    published = []
    unsubscribe = coord.async_add_listener(runtime.sync_live_status_gateway)
    remove = coord.async_add_listener(lambda: published.append(switch.available))
    try:
        assert runtime.start_live_power(hass)
        _expire(runtime, 5)
        assert switch.available
        await coord.inventory_runtime._async_refresh_devices_inventory()
        assert published == [False]
        assert not runtime.live_status.live_power_active
        assert runtime.live_status._route_check is None
    finally:
        remove()
        unsubscribe()
        coord._clear_source_expiry()
        await runtime.live_status.async_stop()


async def test_turn_on_waits_for_standalone_cleanup_before_gateway_start(
    hass, enphase_standalone_site, monkeypatch
):
    runtime = enphase_standalone_site
    coord = runtime.coordinator
    started = asyncio.Event()
    cleaning = asyncio.Event()
    release = asyncio.Event()
    gateway_started = asyncio.Event()

    async def standalone(*args, **kwargs):
        started.set()
        try:
            await asyncio.Future()
        finally:
            cleaning.set()
            await release.wait()

    async def gateway(serial, *args, **kwargs):
        assert serial == "GW"
        gateway_started.set()
        await asyncio.Future()

    monkeypatch.setattr(
        "custom_components.enphase_ev.runtime_data.stream_standalone_evse", standalone
    )
    coord.client.stream_live_power = gateway
    coord.client.devices_inventory = AsyncMock(
        return_value={
            "result": [
                {
                    "type": "envoy",
                    "devices": [{"serial_number": "GW", "name": "IQ Gateway"}],
                }
            ]
        }
    )
    switch = LivePowerSwitch(runtime)
    switch.hass = hass
    remove = coord.async_add_listener(runtime.sync_live_status_gateway)
    command = None
    try:
        await switch.async_turn_on()
        await asyncio.wait_for(started.wait(), 1)
        _expire(runtime, 5)
        command = asyncio.create_task(switch.async_turn_on())
        await asyncio.wait_for(cleaning.wait(), 1)
        assert not command.done()
        assert not gateway_started.is_set()
        release.set()
        await asyncio.wait_for(command, 1)
        await asyncio.wait_for(gateway_started.wait(), 1)
        assert switch.is_on
        coord.client.devices_inventory.assert_awaited_once()
    finally:
        release.set()
        if command is not None:
            await asyncio.gather(command, return_exceptions=True)
        remove()
        await runtime.live_status.async_stop()
