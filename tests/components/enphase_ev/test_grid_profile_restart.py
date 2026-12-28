"""Check Grid Profile retry persistence across coordinator lifecycles."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest

from homeassistant.exceptions import ServiceValidationError

from custom_components.enphase_ev.api_models import GatewayProfile
from custom_components.enphase_ev.api_client.errors import (
    ActivationAccessDenied,
    ActivationSessionExpired,
)
from custom_components.enphase_ev.grid_profile_runtime import (
    ACTIVATION_GRID_PROFILE_FAMILY,
    ACTIVATION_GRID_PROFILE_INVENTORY_FAMILY,
    ACTIVATION_GRID_PROFILE_PORTAL_FAMILY,
    ACTIVATION_GRID_PROFILE_RECORD_FAMILY,
    ACTIVATION_GRID_PROFILE_CATALOG_FAMILY,
    GridProfileRuntime,
)

from .test_control_updates import _set_grid_profile_gateway_inventory
from .test_grid_profile_runtime import _FakeGridProfileClient


def _coordinator_with_client(factory, client):
    coord = factory(serials=[], client=client)
    # The factory replaces the client after the runtime captures it.
    coord.grid_profile_runtime = GridProfileRuntime(coord)
    return coord


def _activation_error(
    status: int, *, retry_after: int | None = None
) -> aiohttp.ClientResponseError:
    return aiohttp.ClientResponseError(
        SimpleNamespace(real_url="https://example.invalid/activation"),
        (),
        status=status,
        headers={"Retry-After": str(retry_after)} if retry_after is not None else {},
    )


@pytest.mark.parametrize("status", [503, 429])
async def test_grid_profile_restart_respects_provider_deadline(
    grid_profile_coordinator_factory, status
):
    original = grid_profile_coordinator_factory(serials=[])
    family = ACTIVATION_GRID_PROFILE_FAMILY
    error = _activation_error(status, retry_after=7200)
    original.discovery_snapshot.schedule_save()
    original.note_endpoint_family_failure(family, error)
    store = original.discovery_snapshot._store
    assert await original.async_cleanup_runtime_state()
    snapshot = await store.async_load()
    saved = snapshot["endpoint_retry"][family]
    assert set(saved) == {"status", "failures", "until", "support_state"}
    client = _FakeGridProfileClient()
    client.settings_grid_profiles = [("122532006376", "Matching profile")]
    client.async_get_activation_device_list = AsyncMock(return_value={})
    client.async_get_activation_record = AsyncMock(return_value={})
    restored = _coordinator_with_client(grid_profile_coordinator_factory, client)
    restored.discovery_snapshot._store = store
    await restored.discovery_snapshot.async_restore_state()
    client.devices_inventory = AsyncMock(
        return_value={
            "result": [
                {"type": "envoy", "devices": [{"serial_number": "122532006376"}]}
            ]
        }
    )
    health = restored._endpoint_family_state(family)
    assert (
        health.next_retry_utc == original._endpoint_family_state(family).next_retry_utc
    )
    assert health.consecutive_failures == 1
    assert health.next_retry_mono > time.monotonic() + 7100
    await restored.async_refresh_grid_profile_metadata(force=True, startup=True)
    runtime = restored.grid_profile_runtime
    assert runtime.metadata_refresh_ready
    assert not runtime.settings_fallback_available
    client.phase_map_multiple_envoy = AsyncMock(
        return_value={"122532006376": {"isEnsemble": True}}
    )
    await restored.inventory_runtime._async_refresh_devices_inventory(force=True)
    assert restored.inventory_view.verified_primary_gateway_identity() == (
        "122532006376",
        False,
    )
    assert runtime.settings_fallback_available is (status == 503)
    assert client.activation_auth_prepare_forces == ([True] if status == 503 else [])
    await restored.async_refresh_grid_profile_metadata()
    client.async_get_activation_device_list.assert_not_awaited()
    client.async_get_activation_record.assert_not_awaited()
    health.next_retry_mono = 0
    runtime._entry_writes().read_retries.clear()
    restored._grid_provider_until = 0.0
    await restored.async_refresh_grid_profile_metadata()
    client.async_get_activation_device_list.assert_awaited_once()
    assert await restored.async_cleanup_runtime_state()
    assert "endpoint_retry" not in await store.async_load()


async def test_grid_profile_restart_rejects_invalid_retry(
    grid_profile_coordinator_factory,
):
    coord = grid_profile_coordinator_factory(serials=[])
    snapshot = coord.discovery_snapshot
    family = ACTIVATION_GRID_PROFILE_FAMILY
    health = coord._endpoint_family_state(family)
    health.cooldown_active = True
    assert "endpoint_retry" not in snapshot.capture()
    for until in (None, "invalid", "2026-01-01", "2000-01-01T00:00:00+00:00"):
        snapshot.apply(
            {
                "endpoint_retry": {
                    family: {
                        "until": until,
                        "status": 503,
                        "failures": 1,
                        "support_state": "unknown",
                    }
                }
            }
        )
    assert health.next_retry_mono is None
    error = _activation_error(403)
    coord.note_endpoint_family_failure(family, error)
    assert "endpoint_retry" not in snapshot.capture()
    until = health.next_retry_utc.isoformat()
    snapshot.apply(
        {"grid_profile_retry": {family: {"until": until, "status": 503, "failures": 2}}}
    )
    assert health.last_status == 403
    health.next_retry_mono = 0
    coord.grid_profile_runtime.async_refresh = AsyncMock()
    await coord.async_refresh_grid_profile_metadata(force=True, startup=True)
    coord.grid_profile_runtime.async_refresh.assert_awaited_once_with(
        force=True, load_profiles=True
    )


async def test_restart_record_outage_keeps_device_status_live(
    grid_profile_coordinator_factory,
):
    original = grid_profile_coordinator_factory(serials=[])
    for family in (
        ACTIVATION_GRID_PROFILE_RECORD_FAMILY,
        ACTIVATION_GRID_PROFILE_CATALOG_FAMILY,
    ):
        original.note_endpoint_family_failure(
            family,
            _activation_error(503),
        )
    client = _FakeGridProfileClient()
    restored = _coordinator_with_client(grid_profile_coordinator_factory, client)
    restored.discovery_snapshot.apply(original.discovery_snapshot.capture())
    await restored.async_refresh_grid_profile_metadata(force=True, startup=True)
    assert client.activation_record_requests == 0
    assert client.activation_device_requests == 1
    assert not client.profile_requests
    assert restored.endpoint_retry_snapshot() == original.endpoint_retry_snapshot()


@pytest.mark.parametrize("status", [403, 503, None])
async def test_settings_failure_preserves_restored_activation_wait(
    grid_profile_coordinator_factory, status
):
    coord = grid_profile_coordinator_factory(serials=[])
    coord.note_endpoint_family_failure(
        ACTIVATION_GRID_PROFILE_FAMILY,
        _activation_error(503),
    )
    expected = coord.endpoint_retry_snapshot()
    coord.client.async_prepare_activation_auth = AsyncMock(
        side_effect=(
            ActivationSessionExpired("expired")
            if status is None
            else _activation_error(status, retry_after=1)
        )
    )
    await coord.async_refresh_grid_profile_metadata(force=True, startup=True)
    coord.client.async_prepare_activation_auth.assert_awaited_once()
    assert coord.endpoint_retry_snapshot() == expected
    if status is None:
        assert coord.grid_profile_runtime.support_state == "session_expired"
    restored = grid_profile_coordinator_factory(serials=[])
    restored.discovery_snapshot.apply(coord.discovery_snapshot.capture())
    assert restored.endpoint_retry_snapshot() == expected


async def test_recovery_during_interrupted_endpoint_retry_save(
    grid_profile_coordinator_factory, monkeypatch
):
    coord = grid_profile_coordinator_factory(serials=[])
    store = coord.discovery_snapshot._store
    await coord.discovery_snapshot.async_save()
    save = store.async_save
    written = asyncio.Event()

    async def interrupted_save(snapshot):
        await save(snapshot)
        if "endpoint_retry" in snapshot:
            written.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(store, "async_save", interrupted_save)
    family = ACTIVATION_GRID_PROFILE_FAMILY
    coord.note_endpoint_family_failure(
        family,
        _activation_error(503),
    )
    async with asyncio.timeout(3):
        await written.wait()
        coord.note_endpoint_family_success(family)
        assert await coord.async_cleanup_runtime_state()
    assert "endpoint_retry" not in await store.async_load()


async def test_portal_outage_restart_restores_settings_and_reads_metadata(
    grid_profile_coordinator_factory,
):
    original = grid_profile_coordinator_factory(serials=[])
    family = ACTIVATION_GRID_PROFILE_PORTAL_FAMILY
    original.note_endpoint_family_failure(family, _activation_error(503))
    client = _FakeGridProfileClient()
    client.settings_grid_profiles = [("122532006376", "Matching profile")]
    client.async_get_activation_profile_status = AsyncMock()
    client.async_get_activation_record = AsyncMock(
        return_value=client.activation_record
    )
    restored = _coordinator_with_client(grid_profile_coordinator_factory, client)
    restored.restore_endpoint_retry(original.endpoint_retry_snapshot())
    _set_grid_profile_gateway_inventory(restored, "122532006376")
    assert restored._endpoint_family_state(family).cooldown_active
    await restored.async_refresh_grid_profile_metadata(force=True, startup=True)
    client.async_get_activation_record.assert_awaited_once()
    assert restored.grid_profile_runtime.current_profile_display() == "Matching profile"
    assert restored._endpoint_family_state(family).cooldown_active
    client.async_get_activation_profile_status.assert_not_awaited()
    assert await restored.async_cleanup_runtime_state()


async def test_inventory_retry_after_persists_for_shared_activation_reads(
    grid_profile_coordinator_factory,
):
    client = _FakeGridProfileClient()
    client.async_get_activation_profile_status = AsyncMock(
        return_value=GatewayProfile("122532006376", "agf:common", "Current")
    )
    original = _coordinator_with_client(grid_profile_coordinator_factory, client)
    await original.grid_profile_runtime.async_refresh(force=True)
    client.async_get_activation_device_list = AsyncMock(
        side_effect=_activation_error(503, retry_after=7200)
    )
    with pytest.raises(ServiceValidationError):
        await original.grid_profile_runtime.async_prepare_write_inventory()
    saved = original.endpoint_retry_snapshot()
    assert saved[ACTIVATION_GRID_PROFILE_INVENTORY_FAMILY]["status"] == 503
    assert saved[ACTIVATION_GRID_PROFILE_FAMILY]["status"] == 503
    replacement = _FakeGridProfileClient()
    replacement.async_get_activation_record = AsyncMock()
    replacement.async_get_activation_profile_status = AsyncMock()
    restored = _coordinator_with_client(grid_profile_coordinator_factory, replacement)
    restored.restore_endpoint_retry(saved)
    await restored.async_refresh_grid_profile_metadata(force=True, startup=True)
    assert 7100 < restored.grid_profile_runtime.activation_read_wait <= 7201
    await restored.grid_profile_runtime.async_refresh(force=True, load_profiles=False)
    replacement.async_get_activation_record.assert_not_awaited()
    replacement.async_get_activation_profile_status.assert_not_awaited()
    assert replacement.activation_device_requests == 0
    assert await restored.async_cleanup_runtime_state()


@pytest.mark.parametrize(
    "source",
    [
        ACTIVATION_GRID_PROFILE_PORTAL_FAMILY,
        ACTIVATION_GRID_PROFILE_RECORD_FAMILY,
        ACTIVATION_GRID_PROFILE_INVENTORY_FAMILY,
    ],
)
async def test_one_grid_profile_throttle_keeps_other_site_reads_available(
    grid_profile_coordinator_factory, source
):
    coord = grid_profile_coordinator_factory(serials=[])
    error = _activation_error(429, retry_after=600)
    coord.note_endpoint_family_failure(source, error)
    coord.note_endpoint_family_failure(ACTIVATION_GRID_PROFILE_FAMILY, error)
    assert coord.endpoint_family_should_run("battery_status")
    assert coord.endpoint_family_should_run("system_events")
    assert not coord.endpoint_family_should_run(source)
    assert not coord.endpoint_family_should_run(ACTIVATION_GRID_PROFILE_FAMILY)
    restored = grid_profile_coordinator_factory(serials=[])
    restored.restore_endpoint_retry(coord.endpoint_retry_snapshot())
    assert restored.endpoint_family_should_run("battery_status")
    assert await restored.async_cleanup_runtime_state()
    coord.note_endpoint_family_failure("system_events", _activation_error(429))
    assert not coord.endpoint_family_should_run("battery_status")
    assert await coord.async_cleanup_runtime_state()


async def test_independent_grid_profile_throttles_defer_site_reads(
    grid_profile_coordinator_factory,
):
    client = _FakeGridProfileClient()
    client.async_get_activation_record = AsyncMock(side_effect=_activation_error(429))
    client.async_get_activation_device_list = AsyncMock(
        side_effect=_activation_error(429)
    )
    coord = _coordinator_with_client(grid_profile_coordinator_factory, client)
    await coord.grid_profile_runtime.async_refresh(force=True, load_profiles=False)
    client.async_get_activation_device_list.assert_awaited_once()
    assert not coord.endpoint_family_should_run("battery_status")
    restored = grid_profile_coordinator_factory(serials=[])
    restored.restore_endpoint_retry(coord.endpoint_retry_snapshot())
    assert not restored.endpoint_family_should_run("system_events")
    assert await restored.async_cleanup_runtime_state()
    assert await coord.async_cleanup_runtime_state()


async def test_portal_bare_throttle_blocks_inventory_probe(
    grid_profile_coordinator_factory,
):
    client = _FakeGridProfileClient()
    client.async_get_activation_profile_status = AsyncMock(
        side_effect=_activation_error(429)
    )
    coord = _coordinator_with_client(grid_profile_coordinator_factory, client)
    runtime = coord.grid_profile_runtime
    await runtime.async_refresh(force=True, load_profiles=False)
    with pytest.raises(ServiceValidationError) as caught:
        await runtime.async_prepare_write_inventory()
    assert caught.value.translation_key == "grid_profile_apply_failed"
    assert not client.activation_device_requests
    assert await coord.async_cleanup_runtime_state()


async def test_restart_keeps_only_provider_wait_for_access_denial(
    grid_profile_coordinator_factory,
):
    denied = ActivationAccessDenied("Device list denied")
    denied.__cause__ = _activation_error(403, retry_after=120)
    first = _FakeGridProfileClient()
    first.async_get_activation_device_list = AsyncMock(side_effect=denied)
    original = _coordinator_with_client(grid_profile_coordinator_factory, first)
    current = original.grid_profile_runtime
    current._set_pending_profile("agf:common", "122532006376", explicit=False)
    await current.async_refresh_device_status(settings_refreshed=True)
    first.async_get_activation_device_list.assert_awaited_once()
    assert current.pending_profile_id == "agf:common"
    saved = original.endpoint_retry_snapshot()
    current._clear_pending_profile()
    assert set(saved) == {"activation_read_until"}
    client = _FakeGridProfileClient()
    client.async_get_activation_record = AsyncMock()
    client.async_get_activation_profile_status = AsyncMock()
    restored = _coordinator_with_client(grid_profile_coordinator_factory, client)
    restored.restore_endpoint_retry(saved)
    runtime = restored.grid_profile_runtime
    assert 110 < runtime.activation_read_wait <= 121
    assert restored.endpoint_retry_snapshot() == saved
    assert runtime.write_access_available
    await runtime.async_refresh(force=True, load_profiles=False)
    client.async_get_activation_record.assert_not_awaited()
    client.async_get_activation_profile_status.assert_not_awaited()
    assert client.activation_device_requests == 0
    assert await restored.async_cleanup_runtime_state()
