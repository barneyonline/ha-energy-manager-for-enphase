"""Exercise persistent observation history and partial offline calendars."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from custom_components.enphase_ev.calendar import BackupHistoryCalendarEntity
from custom_components.enphase_ev.const import OPT_LOCAL_GATEWAY_ENABLED
from custom_components.enphase_ev.live_status import LiveStatusRuntime, LocalRelay
from custom_components.enphase_ev.local_backup_store import (
    BackupInterval,
    _intervals,
    _store,
    clear_backup_store,
)
from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData
from custom_components.enphase_ev.storage import AcknowledgedStore

START = datetime(2025, 11, 2, 5, 59, tzinfo=UTC)


def at(second):
    return START + timedelta(seconds=second)


def relay(second, opened=True):
    reading = LocalRelay.from_payload(
        "A",
        {
            "mains_oper_state": "open" if opened else "closed",
            "Enchg_grid_mode": "multimode-offgrid" if opened else "multimode-ongrid",
        },
    )
    return LocalRelay(
        reading.serial,
        reading.mode,
        reading.grid_relay,
        at(second),
        details=reading.details,
    )


def complete(monitor, offset=0):
    monitor.observe(relay(offset))
    monitor.observe(relay(offset + 30))
    monitor.observe(relay(offset + 60, False))
    monitor.observe(relay(offset + 90, False))


@pytest.fixture
def enphase_backup_site(freezer, coordinator_factory):
    freezer.move_to(at(600))
    coord = coordinator_factory()
    coord.config_entry = SimpleNamespace(options={OPT_LOCAL_GATEWAY_ENABLED: True})
    coord.config_entry.runtime_data = EnphaseRuntimeData(coord)
    coord.inventory_view = SimpleNamespace(
        matches_monitor=lambda serial: serial == "A",
        has_type_for_entities=lambda key: True,
    )
    coord.endpoint_family_last_success_utc = lambda family: None
    coord.endpoint_family_has_failures = lambda family: True
    return coord


async def test_store_reload_preserves_only_completed_intervals(
    hass, enphase_backup_site
):
    monitor = enphase_backup_site.live_status_runtime.backup
    await monitor.async_setup_store(hass, "entry", "site", lambda: "A")
    complete(monitor)
    complete(monitor, 120)
    monitor.observe(relay(240))
    monitor.observe(relay(270))
    assert monitor.active
    await monitor.async_close_store()
    restored = LiveStatusRuntime().backup
    await restored.async_setup_store(hass, "entry", "site", lambda: None)
    assert not restored.history
    restored.select("A")
    assert list(restored.history) == [
        BackupInterval(at(0), at(60), "unknown"),
        BackupInterval(at(120), at(180), "unknown"),
    ]
    assert not restored.active and restored.start is None
    restored.observe(relay(300, False))
    restored.observe(relay(330, False))
    assert len(restored.history) == 2
    restored.select(None)
    assert not restored.history
    restored.select("A")
    assert len(restored.history) == 2
    restored.select("B")
    assert not restored.history
    await restored.async_close_store()
    assert await _store(hass, "entry").async_load() is None


async def test_store_late_setup_merges_and_scopes_observations(
    hass, enphase_backup_site
):
    monitor = enphase_backup_site.live_status_runtime.backup
    complete(monitor)
    await monitor.async_setup_store(hass, "entry", "site", lambda: "A")
    await monitor.async_close_store()
    another = LiveStatusRuntime().backup
    another.observe(relay(120))
    await another.async_setup_store(hass, "entry", "site", lambda: "A")
    assert list(another.history) == [BackupInterval(at(0), at(60), "unknown")]
    assert another.start == at(120)
    await another.async_close_store()
    late = LiveStatusRuntime().backup
    complete(late, 30)
    await late.async_setup_store(hass, "entry", "site", lambda: "A")
    assert list(late.history) == [BackupInterval(at(30), at(90), "unknown")]
    await late.async_close_store()
    different = LiveStatusRuntime().backup
    await different.async_setup_store(hass, "entry", "other", lambda: "A")
    assert not different.history
    assert await _store(hass, "entry").async_load() is None
    complete(different)
    await different.async_close_store()
    assert await _store(hass, "entry").async_load()
    await clear_backup_store(hass, "entry")
    assert await _store(hass, "entry").async_load() is None


async def test_storage_failure_keeps_memory_history(
    hass, enphase_backup_site, monkeypatch, caplog
):
    monitor = enphase_backup_site.live_status_runtime.backup
    await monitor.async_setup_store(hass, "entry", "site", lambda: "A")
    for method in ("async_save", "async_remove", "async_load"):
        monkeypatch.setattr(AcknowledgedStore, method, AsyncMock(side_effect=OSError))
    complete(monitor)
    await monitor.async_close_store()
    assert monitor.history
    await clear_backup_store(hass, "entry")
    await monitor.async_setup_store(hass, "entry", "site", lambda: "A")
    complete(monitor, 120)
    assert len(monitor.history) == 2
    assert "Could not persist local backup history" in caplog.text
    assert "Could not remove local backup history" in caplog.text
    assert "Could not load local backup history" in caplog.text
    await monitor.async_close_store()


def test_validate_and_bound_history(enphase_backup_site):
    def record(start, end):
        return {
            "start": at(start).isoformat(),
            "end": at(end).isoformat(),
            "cause": "unknown",
        }

    valid = record(0, 20)
    assert not _intervals(None)
    assert _intervals(
        [
            None,
            {},
            4,
            {"start": "bad"},
            record(20, 20),
            record(40, 30),
            record(590, 650),
            dict(valid, cause=[]),
            dict(valid, start=at(0).replace(tzinfo=None).isoformat()),
            dict(valid, end=at(20).replace(tzinfo=None).isoformat()),
            valid,
            valid,
            record(10, 30),
            record(20, 30),
        ]
    ) == (
        BackupInterval(at(0), at(20), "unknown"),
        BackupInterval(at(20), at(30), "unknown"),
    )
    rows = _intervals([record(i, i + 1) for i in range(100)])
    assert len(rows) == 64 and rows[0].start == at(36)


async def test_partial_history_during_outage_and_recovery(hass, enphase_backup_site):
    monitor = enphase_backup_site.live_status_runtime.backup
    complete(monitor)
    entity = BackupHistoryCalendarEntity(enphase_backup_site)
    assert entity.available
    assert entity.extra_state_attributes == {
        "local_observed_intervals": 1,
        "history_partial": True,
    }
    zone = ZoneInfo("America/New_York")
    start, end = at(-5).astimezone(zone), at(70).astimezone(zone)
    assert start.fold == 0 and end.fold == 1
    for lower, upper in ((20, 20), (40, 20)):
        assert await entity.async_get_events(hass, at(lower), at(upper)) == []
    events = await entity.async_get_events(hass, start, end)
    assert [(e.start, e.end) for e in events] == [(at(0), at(60))]
    for lower, upper in ((-10, 0), (60, 80)):
        with pytest.raises(HomeAssistantError):
            await entity.async_get_events(hass, at(lower), at(upper))
    enphase_backup_site.endpoint_family_last_success_utc = lambda family: at(-30)
    assert not await entity.async_get_events(hass, at(-90), at(-30))
    assert await entity.async_get_events(hass, start, end)
    enphase_backup_site._battery_backup_history_events = [
        {"start": at(-5), "end": at(50)}
    ]
    events = await entity.async_get_events(hass, start, end)
    assert [(e.start, e.end) for e in events] == [(at(-5), at(50))]
    enphase_backup_site.endpoint_family_last_success_utc = (
        lambda family: dt_util.utcnow()
    )
    enphase_backup_site.endpoint_family_has_failures = lambda family: False
    assert not entity.extra_state_attributes["history_partial"]
    assert await entity.async_get_events(hass, at(60), at(80)) == []
    enphase_backup_site.endpoint_family_has_failures = lambda family: True
    enphase_backup_site.config_entry.options.clear()
    assert not entity.available
    assert entity.extra_state_attributes == {}


@pytest.mark.parametrize("enabled", [True, False])
async def test_calendar_refreshes_on_history_change(
    enphase_backup_site, monkeypatch, enabled
):
    enphase_backup_site.config_entry.options[OPT_LOCAL_GATEWAY_ENABLED] = enabled
    entity = BackupHistoryCalendarEntity(enphase_backup_site)
    written = Mock()
    monkeypatch.setattr(CoordinatorEntity, "async_added_to_hass", AsyncMock())
    monkeypatch.setattr(entity, "async_write_ha_state", written)
    await entity.async_added_to_hass()
    runtime = enphase_backup_site.live_status_runtime
    for reading in (
        relay(0),
        relay(30),
        relay(60, False),
        relay(90, False),
        relay(120, False),
    ):
        runtime.set_local_relay(reading)
    runtime.clear_local_relay()
    assert written.call_count == int(enabled)
    entity._call_on_remove_callbacks()
    written.reset_mock()
    for reading in (relay(150), relay(180), relay(210, False), relay(240, False)):
        runtime.set_local_relay(reading)
    runtime.clear_local_relay()
    assert len(runtime.backup.history) == 2
    written.assert_not_called()


async def test_identity_change_during_save_cannot_restore_old_gateway(
    hass, enphase_backup_site, monkeypatch
):
    monitor = enphase_backup_site.live_status_runtime.backup
    await monitor.async_setup_store(hass, "entry", "site", lambda: "A")
    started = asyncio.Event()
    resume = asyncio.Event()
    save = AcknowledgedStore.async_save

    async def delayed_save(store, data):
        started.set()
        await resume.wait()
        await save(store, data)

    monkeypatch.setattr(AcknowledgedStore, "async_save", delayed_save)
    complete(monitor)
    await asyncio.wait_for(started.wait(), timeout=5)
    monitor.select("B")
    resume.set()
    await monitor.async_close_store()
    assert await _store(hass, "entry").async_load() is None


async def test_history_calendars_discover_once_across_offline_refreshes(
    hass, coordinator_factory, config_entry
):
    from custom_components.enphase_ev.calendar import (
        SystemEventHistoryCalendarEntity,
        async_setup_entry,
    )
    from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData

    coord = coordinator_factory()
    coord._battery_has_encharge = True
    coord._devices_inventory_ready = False
    coord.system_events_runtime._history_last_success_utc = dt_util.utcnow()
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    updates = []
    coord.async_add_listener = lambda fn: updates.append(fn) or (lambda: None)
    added = []
    await async_setup_entry(
        hass, config_entry, lambda entities, **kw: added.extend(entities)
    )
    updates[0]()
    coord._endpoint_family_state("system_event_history").support_state = "suppressed"
    updates[0]()
    assert sum(isinstance(e, BackupHistoryCalendarEntity) for e in added) == 1
    assert sum(isinstance(e, SystemEventHistoryCalendarEntity) for e in added) == 1


async def test_dormant_history_tracks_only_verified_monitor(hass, enphase_backup_site):
    runtime = enphase_backup_site.live_status_runtime
    selected = Mock(return_value="A")
    await runtime.backup.async_setup_store(hass, "entry", "site", selected)
    complete(runtime.backup)
    await runtime.backup.async_close_store()
    selected.return_value = None
    await runtime.backup.async_setup_store(hass, "entry", "site", selected)
    runtime.sync_gateway(lambda: "standalone-evse")
    runtime.backup.command("B", "off_grid", at(120))
    assert not runtime.backup.history
    selected.return_value = "A"
    runtime.sync_gateway(lambda: "A")
    assert len(runtime.backup.history) == 1
    selected.return_value = None
    runtime.sync_gateway(lambda: "B")
    assert not runtime.backup.history
    selected.return_value = "A"
    runtime.sync_gateway(lambda: "A")
    assert len(runtime.backup.history) == 1
    selected.return_value = "B"
    runtime.sync_gateway(lambda: "B")
    await runtime.backup.async_close_store()
    assert await _store(hass, "entry").async_load() is None


@pytest.mark.parametrize("remove", [False, True])
async def test_unload_retries_transient_storage_error(
    hass, enphase_backup_site, monkeypatch, remove, caplog
):
    monitor = enphase_backup_site.live_status_runtime.backup
    await monitor.async_setup_store(hass, "entry", "site", lambda: "A")
    if remove:
        complete(monitor)
        await monitor.async_close_store()
    with monkeypatch.context() as patch:
        failed = AsyncMock(side_effect=OSError)
        patch.setattr(
            AcknowledgedStore, "async_remove" if remove else "async_save", failed
        )
        if remove:
            monitor = LiveStatusRuntime().backup
            await monitor.async_setup_store(hass, "entry", "other", lambda: "A")
        else:
            complete(monitor)
        await hass.async_block_till_done()
        failed.assert_awaited_once()
        assert "Could not persist local backup history" in caplog.text
    await monitor.async_close_store()
    data = await _store(hass, "entry").async_load()
    if remove:
        assert data is None
    else:
        assert data["intervals"][0]["end"] == at(60).isoformat()


@pytest.mark.parametrize("switch_interval", [False, True])
async def test_delayed_relay_expiry_does_not_bridge_gap(
    enphase_backup_site, freezer, switch_interval
):
    runtime = enphase_backup_site.live_status_runtime
    try:
        runtime.set_local_relay(relay(0))
        freezer.tick(timedelta(seconds=30))
        runtime.set_local_relay(relay(30))
        assert runtime.backup.active
        # Advance to the expiry without yielding to the pending timer.
        freezer.tick(timedelta(seconds=60))
        if switch_interval:
            runtime._set_live_power_active(True)
            assert runtime.local_relay is None
        runtime.set_local_relay(relay(90, False))
        runtime.set_local_relay(relay(95, False))
        assert not runtime.backup.history
        assert runtime.backup.start is None
    finally:
        runtime.clear_local_relay()
