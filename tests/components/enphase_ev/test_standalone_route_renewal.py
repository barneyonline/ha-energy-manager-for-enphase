"""Keep standalone Live Power stable while its inventory proof is renewed."""

import asyncio
import time
from datetime import timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData
from custom_components.enphase_ev.switch import LivePowerSwitch

from .random_ids import RANDOM_SERIAL
from .test_standalone_evse_live_power import _confirm_standalone


@pytest.fixture
def site(coordinator_factory, monkeypatch):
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


def test_renewal_gap_keeps_display_but_not_the_command_route(hass, site):
    switch = LivePowerSwitch(site)
    switch.hass = hass
    _expire(site, 5)
    assert switch.available
    assert switch.device_info.name == "Enphase Cloud"
    assert switch.extra_state_attributes["data_source"] == "standalone_evse"
    assert site.standalone_live_serial() == RANDOM_SERIAL
    assert site.live_power_route() == (None, None)


@pytest.mark.parametrize(
    "case", ["overdue", "failed", "unconfirmed", "no_interval", "gateway"]
)
def test_renewal_gap_requires_a_pending_regular_read(site, case):
    coord = site.coordinator
    inventory = coord.inventory_runtime
    _expire(site, 89)
    assert LivePowerSwitch(site).available
    if case == "overdue":
        _expire(site, 91)
    elif case == "failed":
        coord._note_endpoint_family_failure("inventory_topology", TimeoutError())
    elif case == "unconfirmed":
        inventory._devices_inventory_cache_until = time.monotonic() + 500
    elif case == "no_interval":
        coord.update_interval = None
    else:
        inventory._gateway_inventory_empty = False
    assert not LivePowerSwitch(site).available


async def test_renewal_gap_keeps_the_running_session(hass, site):
    try:
        assert site.start_live_power(hass)
        _expire(site, 5)
        site.sync_live_status_gateway()
        assert site.live_status.live_power_active
        # The same transition without a pending renewal still ends the stream.
        _expire(site, 91)
        site.sync_live_status_gateway()
        assert not site.live_status.live_power_active
    finally:
        await site.live_status.async_stop()


@pytest.mark.parametrize("gateway", [False, True])
async def test_turn_on_renews_the_proof_first(hass, site, gateway):
    coord = site.coordinator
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
    switch = LivePowerSwitch(site)
    switch.hass = hass
    _expire(site, 5)
    try:
        await switch.async_turn_on()
        coord.client.devices_inventory.assert_awaited_once()
        assert site.live_power_route()[0] == (
            "gateway" if gateway else "standalone_evse"
        )
        await switch.async_turn_on()
        coord.client.devices_inventory.assert_awaited_once()
    finally:
        await site.live_status.async_stop()


async def test_turn_on_rejects_an_unconfirmed_source(hass, site):
    site.coordinator.client.devices_inventory = AsyncMock(side_effect=TimeoutError)
    switch = LivePowerSwitch(site)
    switch.hass = hass
    _expire(site, 5)
    with pytest.raises(ServiceValidationError):
        await switch.async_turn_on()
    assert not site.live_status.live_power_active
