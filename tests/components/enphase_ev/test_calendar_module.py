from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from custom_components.enphase_ev import DOMAIN
from custom_components.enphase_ev.calendar import (
    BackupHistoryCalendarEntity,
    SystemEventHistoryCalendarEntity,
    async_setup_entry,
)
from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData
from custom_components.enphase_ev.system_events import SystemEventHistoryEntry

from .device_info_helpers import device_info_fields


def test_site_has_battery_helper_defaults_and_strict() -> None:
    from custom_components.enphase_ev import calendar as calendar_mod

    coord = SimpleNamespace()
    assert calendar_mod._site_has_battery(coord) is True
    assert calendar_mod._site_has_battery(coord, strict=True) is False

    coord.battery_has_encharge = False
    assert calendar_mod._site_has_battery(coord) is False
    assert calendar_mod._site_has_battery(coord, strict=True) is False

    coord.battery_has_encharge = True
    assert calendar_mod._site_has_battery(coord) is True
    assert calendar_mod._site_has_battery(coord, strict=True) is True


def test_calendar_type_available_uses_inventory_view() -> None:
    from custom_components.enphase_ev import calendar as calendar_mod

    coord = SimpleNamespace(
        inventory_view=SimpleNamespace(
            has_type_for_entities=lambda type_key: type_key == "encharge"
        )
    )
    assert calendar_mod._type_available(coord, "encharge") is True
    assert calendar_mod._type_available(coord, "envoy") is False


@pytest.mark.asyncio
async def test_async_setup_entry_adds_backup_history_calendar(
    hass, config_entry, coordinator_factory
) -> None:
    coord = coordinator_factory()
    coord._battery_has_encharge = True  # noqa: SLF001
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)

    added = []

    def _capture(entities, update_before_add=False):
        added.extend(entities)

    await async_setup_entry(hass, config_entry, _capture)

    assert (
        len([ent for ent in added if isinstance(ent, BackupHistoryCalendarEntity)]) == 1
    )


@pytest.mark.asyncio
async def test_async_setup_entry_does_not_duplicate_backup_history_calendar(
    hass, config_entry, coordinator_factory
) -> None:
    coord = coordinator_factory()
    coord._battery_has_encharge = True  # noqa: SLF001
    callbacks: list = []

    def _capture_listener(callback):
        callbacks.append(callback)
        return lambda: None

    coord.async_add_listener = _capture_listener  # type: ignore[assignment]
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)

    added = []

    def _capture(entities, update_before_add=False):
        added.extend(entities)

    await async_setup_entry(hass, config_entry, _capture)
    assert (
        len([ent for ent in added if isinstance(ent, BackupHistoryCalendarEntity)]) == 1
    )
    assert callbacks

    callbacks[0]()
    assert (
        len([ent for ent in added if isinstance(ent, BackupHistoryCalendarEntity)]) == 1
    )


@pytest.mark.asyncio
async def test_async_setup_entry_waits_for_explicit_battery_detection(
    hass, config_entry, coordinator_factory
) -> None:
    coord = coordinator_factory()
    coord._battery_has_encharge = None  # noqa: SLF001
    callbacks: list = []

    def _capture_listener(callback):
        callbacks.append(callback)
        return lambda: None

    coord.async_add_listener = _capture_listener  # type: ignore[assignment]
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)

    added = []

    def _capture(entities, update_before_add=False):
        added.extend(entities)

    await async_setup_entry(hass, config_entry, _capture)
    assert not any(isinstance(ent, BackupHistoryCalendarEntity) for ent in added)
    assert callbacks

    coord._battery_has_encharge = True  # noqa: SLF001
    callbacks[0]()
    assert (
        len([ent for ent in added if isinstance(ent, BackupHistoryCalendarEntity)]) == 1
    )


@pytest.mark.asyncio
async def test_async_setup_entry_skips_backup_history_calendar_without_battery(
    hass, config_entry, coordinator_factory
) -> None:
    coord = coordinator_factory()
    coord._battery_has_encharge = False  # noqa: SLF001
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)

    added = []

    def _capture(entities, update_before_add=False):
        added.extend(entities)

    await async_setup_entry(hass, config_entry, _capture)

    assert not any(isinstance(ent, BackupHistoryCalendarEntity) for ent in added)


@pytest.mark.asyncio
async def test_async_setup_entry_adds_system_event_history_after_first_success(
    hass, config_entry, coordinator_factory
) -> None:
    coord = coordinator_factory()
    coord._battery_has_encharge = False  # noqa: SLF001
    coord.system_events_runtime._history_last_success_utc = datetime.now(
        timezone.utc
    )  # noqa: SLF001
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    added: list[object] = []

    await async_setup_entry(
        hass,
        config_entry,
        lambda entities, update_before_add=False: added.extend(entities),
    )

    assert (
        len(
            [
                entity
                for entity in added
                if isinstance(entity, SystemEventHistoryCalendarEntity)
            ]
        )
        == 1
    )


@pytest.mark.asyncio
async def test_system_event_history_calendar_retains_registry_then_suppresses(
    hass, config_entry, coordinator_factory
) -> None:
    from homeassistant.helpers import entity_registry as er

    coord = coordinator_factory()
    coord._battery_has_encharge = False  # noqa: SLF001
    coord._devices_inventory_ready = True  # noqa: SLF001
    coord.system_events_runtime._history_last_success_utc = datetime.now(
        timezone.utc
    )  # noqa: SLF001
    callbacks: list = []
    coord.async_add_listener = lambda callback: (  # type: ignore[method-assign]
        callbacks.append(callback) or (lambda: None)
    )
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    ent_reg = er.async_get(hass)
    existing = ent_reg.async_get_or_create(
        "calendar",
        DOMAIN,
        f"{DOMAIN}_site_{coord.site_id}_system_event_history",
        config_entry=config_entry,
    )
    added: list[object] = []

    await async_setup_entry(
        hass,
        config_entry,
        lambda entities, update_before_add=False: added.extend(entities),
    )

    assert ent_reg.async_get(existing.entity_id) is not None
    history_entity = next(
        entity
        for entity in added
        if isinstance(entity, SystemEventHistoryCalendarEntity)
    )
    assert history_entity.available is True
    coord._endpoint_family_state("system_event_history").support_state = "suppressed"
    callbacks[0]()
    assert ent_reg.async_get(existing.entity_id) is None
    assert history_entity.available is False


def test_system_event_history_calendar_metadata_and_availability(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    entity = SystemEventHistoryCalendarEntity(coord)

    assert entity.translation_key == "system_event_history"
    assert entity.unique_id == f"{DOMAIN}_site_{coord.site_id}_system_event_history"
    assert entity.available is False
    assert entity.event is None
    assert device_info_fields(entity.device_info)["identifiers"] == {
        (DOMAIN, f"type:{coord.site_id}:cloud")
    }

    coord.system_events_runtime._history_last_success_utc = datetime.now(
        timezone.utc
    )  # noqa: SLF001
    assert entity.available is True

    coord._endpoint_family_state("system_event_history").support_state = "suppressed"
    assert entity.available is False


def test_system_event_history_calendar_device_info_fallback(
    coordinator_factory, monkeypatch
) -> None:
    from custom_components.enphase_ev import calendar as calendar_mod

    coord = coordinator_factory()
    monkeypatch.setattr(calendar_mod, "_type_device_info", lambda *_args: None)

    assert device_info_fields(SystemEventHistoryCalendarEntity(coord).device_info) == {
        "identifiers": {(DOMAIN, f"type:{coord.site_id}:cloud")},
        "manufacturer": "Enphase",
    }


@pytest.mark.asyncio
async def test_system_event_history_calendar_get_events_and_naive_range(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    entry = SystemEventHistoryEntry(
        fingerprint="safe",
        summary="Charging started",
        description="No action is required.",
        start=datetime(2026, 2, 1, 8, 0, tzinfo=timezone.utc),
        end=datetime(2026, 2, 1, 8, 1, tzinfo=timezone.utc),
    )
    coord.system_events_runtime.async_history_events = AsyncMock(return_value=(entry,))
    entity = SystemEventHistoryCalendarEntity(coord)

    events = await entity.async_get_events(
        None,
        datetime(2026, 2, 1, 0, 0),
        datetime(2026, 2, 2, 0, 0),
    )

    assert len(events) == 1
    assert events[0].summary == "Charging started"
    assert events[0].description == "No action is required."
    assert events[0].start == entry.start
    assert events[0].end == entry.end
    coord.system_events_runtime.async_history_events.assert_awaited_once()

    assert (
        await entity.async_get_events(
            None,
            datetime(2026, 2, 2, tzinfo=timezone.utc),
            datetime(2026, 2, 1, tzinfo=timezone.utc),
        )
        == []
    )


async def test_system_history_empty_requires_covered_range(coordinator_factory):
    from homeassistant.exceptions import HomeAssistantError

    coord = coordinator_factory()
    calendar = SystemEventHistoryCalendarEntity(coord)
    start = datetime(2026, 2, 1, tzinfo=timezone.utc)
    end = start + timedelta(days=1)
    fetch = coord.client.homeowner_events_page = AsyncMock(
        side_effect=[{"events": []}, TimeoutError()]
    )
    assert await calendar.async_get_events(None, start, end) == []
    for _ in range(2):
        with pytest.raises(HomeAssistantError) as error:
            await calendar.async_get_events(None, end, end + timedelta(days=1))
        assert error.value.translation_key == "report_failed"
        diagnostics = coord.system_events_runtime.history_diagnostics()
        assert not diagnostics["using_cached_data"]
        assert not diagnostics["truncated"]
    assert fetch.await_count == 2
    assert await calendar.async_get_events(None, start, end) == []


def test_system_event_history_calendar_summary_fallbacks(
    coordinator_factory, monkeypatch
) -> None:
    coord = coordinator_factory()
    entity = SystemEventHistoryCalendarEntity(coord)
    entry = SystemEventHistoryEntry(
        fingerprint="safe",
        summary=None,
        description=None,
        start=datetime(2026, 2, 1, 8, 0, tzinfo=timezone.utc),
        end=datetime(2026, 2, 1, 8, 1, tzinfo=timezone.utc),
    )
    monkeypatch.setattr(
        SystemEventHistoryCalendarEntity,
        "name",
        property(lambda self: " System Event History "),
    )
    assert (
        entity._to_calendar_event(entry).summary == "System Event History"
    )  # noqa: SLF001

    monkeypatch.setattr(
        SystemEventHistoryCalendarEntity,
        "name",
        property(lambda self: "   "),
    )
    monkeypatch.setattr(
        SystemEventHistoryCalendarEntity,
        "entity_id",
        property(lambda self: " calendar.system_event_history "),
        raising=False,
    )
    assert (  # noqa: SLF001
        entity._to_calendar_event(entry).summary == "calendar.system_event_history"
    )

    def _raise_name(_self):
        raise RuntimeError

    monkeypatch.setattr(
        SystemEventHistoryCalendarEntity,
        "name",
        property(_raise_name),
    )
    monkeypatch.setattr(
        SystemEventHistoryCalendarEntity,
        "entity_id",
        property(lambda self: None),
        raising=False,
    )
    assert entity._to_calendar_event(entry).summary == entity.unique_id  # noqa: SLF001


def test_backup_history_calendar_available_gating(coordinator_factory) -> None:
    coord = coordinator_factory()
    coord.last_update_success = True
    coord._battery_has_encharge = True  # noqa: SLF001
    entity = BackupHistoryCalendarEntity(coord)

    assert not entity.available
    coord.note_endpoint_family_success("battery_backup_history")
    assert entity.available

    coord.last_update_success = False
    assert entity.available

    coord.last_update_success = True
    coord.inventory_view.has_type_for_entities = lambda _type_key: False
    assert entity.available is False

    coord.inventory_view.has_type_for_entities = lambda _type_key: True
    coord._battery_has_encharge = False  # noqa: SLF001
    assert entity.available is False


def test_backup_history_calendar_device_info_uses_encharge(coordinator_factory) -> None:
    coord = coordinator_factory()
    entity = BackupHistoryCalendarEntity(coord)

    info = device_info_fields(entity.device_info)
    assert (DOMAIN, f"type:{coord.site_id}:encharge") in info["identifiers"]


def test_backup_history_calendar_device_info_fallback(coordinator_factory) -> None:
    coord = coordinator_factory()
    coord.inventory_view.type_device_info = lambda _type_key: None
    entity = BackupHistoryCalendarEntity(coord)

    info = device_info_fields(entity.device_info)
    assert info["manufacturer"] == "Enphase"
    assert (DOMAIN, f"type:{coord.site_id}:encharge") in info["identifiers"]


def test_backup_history_index_filters_invalid_rows(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    now = datetime.now(timezone.utc)
    coord._battery_backup_history_events = [
        "bad-row",
        {
            "start": "bad",
            "end": now + timedelta(minutes=1),
            "duration_seconds": 60,
        },
        {
            "start": datetime(2026, 2, 1, 10, 0),
            "end": now,
            "duration_seconds": 60,
        },
        {
            "start": now + timedelta(minutes=5),
            "end": now + timedelta(minutes=4),
            "duration_seconds": 60,
        },
        {
            "start": now + timedelta(minutes=1),
            "end": now + timedelta(minutes=2),
            "duration_seconds": 60,
        },
    ]
    events = coord.battery_backup_history_index.intervals
    assert len(events) == 1
    assert events[0][0] == now + timedelta(minutes=1)
    assert events[0][1] == now + timedelta(minutes=2)


def test_backup_history_calendar_to_calendar_event_summary_prefers_name(
    coordinator_factory, monkeypatch
) -> None:
    coord = coordinator_factory()
    entity = BackupHistoryCalendarEntity(coord)
    monkeypatch.setattr(
        BackupHistoryCalendarEntity,
        "name",
        property(lambda self: " Backup History "),
    )

    event = entity._to_calendar_event(  # noqa: SLF001
        datetime(2026, 2, 1, 8, 0, tzinfo=timezone.utc),
        datetime(2026, 2, 1, 8, 1, tzinfo=timezone.utc),
    )
    assert event.summary == "Backup History"


def test_backup_history_calendar_to_calendar_event_summary_uses_entity_id(
    coordinator_factory, monkeypatch
) -> None:
    coord = coordinator_factory()
    entity = BackupHistoryCalendarEntity(coord)
    monkeypatch.setattr(
        BackupHistoryCalendarEntity,
        "name",
        property(lambda self: "   "),
    )
    monkeypatch.setattr(
        BackupHistoryCalendarEntity,
        "entity_id",
        property(lambda self: " calendar.backup_history "),
        raising=False,
    )

    event = entity._to_calendar_event(  # noqa: SLF001
        datetime(2026, 2, 1, 8, 0, tzinfo=timezone.utc),
        datetime(2026, 2, 1, 8, 1, tzinfo=timezone.utc),
    )
    assert event.summary == "calendar.backup_history"


@pytest.mark.asyncio
async def test_backup_history_search_across_repeated_hour(coordinator_factory):
    coord = coordinator_factory()
    coord._battery_timezone = "America/New_York"
    zone = ZoneInfo(coord._battery_timezone)
    coord.client.battery_backup_history = AsyncMock(
        return_value={
            "histories": [
                {"start_time": "2026-11-01T01:40:00", "duration": 300},
                {"start_time": "2026-11-01T01:15:00-05:00", "duration": 300},
            ]
        }
    )
    await coord._async_refresh_battery_backup_history(force=True)
    calendar = BackupHistoryCalendarEntity(coord)
    midnight = datetime(2026, 11, 1, tzinfo=zone)
    cutoff = midnight.replace(hour=1, minute=30, fold=1)
    events = await calendar.async_get_events(None, midnight, cutoff)
    assert [event.start.astimezone(timezone.utc).hour for event in events] == [5, 6]
    second_hour = cutoff.replace(minute=0)
    assert await calendar.async_get_events(None, second_hour, cutoff) == events[1:]


@pytest.mark.asyncio
async def test_backup_history_refresh_updates_display_offset(coordinator_factory):
    coord = coordinator_factory()
    calendar = BackupHistoryCalendarEntity(coord)
    fetch = coord.client.battery_backup_history = AsyncMock()
    midnight = datetime(2026, 2, 1, tzinfo=timezone.utc)
    for offset in (0, 1):
        zone = timezone(timedelta(hours=offset))
        start = midnight.astimezone(zone)
        fetch.return_value = {
            "histories": [{"start_time": start.isoformat(), "duration": 60}]
        }
        await coord._async_refresh_battery_backup_history(force=True)
        events = await calendar.async_get_events(
            None, midnight, midnight + timedelta(hours=1)
        )
        assert events[0].start.isoformat() == start.isoformat()
        assert (
            coord.battery_backup_history_events[0]["start"].isoformat()
            == start.isoformat()
        )


@pytest.mark.asyncio
async def test_backup_history_reuses_intervals_across_reads_and_refreshes(
    coordinator_factory, freezer
):
    coord = coordinator_factory()
    calendar = BackupHistoryCalendarEntity(coord)
    now = datetime.now(timezone.utc)
    first = now - timedelta(seconds=10)
    payload = {
        "histories": [
            {"start_time": first.isoformat(), "duration": 20},
            {"start_time": now.isoformat(), "duration": 2},
            {"start_time": now.isoformat(), "duration": 30},
        ]
    }
    fetch = coord.client.battery_backup_history = AsyncMock(return_value=payload)
    await coord._async_refresh_battery_backup_history(force=True)
    index = coord.battery_backup_history_index
    with pytest.raises(FrozenInstanceError):
        index.intervals = ()
    coord.battery_backup_history_events[0].clear()
    assert coord.battery_backup_history_events[0]["start"] == first
    assert calendar.event.start == first
    freezer.tick(5)
    assert calendar.event.start == first
    assert coord.battery_backup_history_index is index
    await coord._async_refresh_battery_backup_history(force=True)
    assert fetch.await_count == 2
    assert coord.battery_backup_history_index is index
    assert (
        len(
            await calendar.async_get_events(
                None, now + timedelta(seconds=5), now + timedelta(minutes=1)
            )
        )
        == 2
    )
    freezer.tick(5)
    assert calendar.event.start == now
    assert calendar.event.end == now + timedelta(seconds=30)
    freezer.tick(20)
    assert calendar.event is None
    assert (
        len(await calendar.async_get_events(None, first, now + timedelta(minutes=1)))
        == 3
    )
    freezer.move_to(now)
    assert calendar.event.start == first
    fetch.return_value = {"histories": [{"start_time": now.isoformat(), "duration": 5}]}
    await coord._async_refresh_battery_backup_history(force=True)
    assert calendar.event.end == now + timedelta(seconds=5)
    fetch.return_value = {"histories": []}
    await coord._async_refresh_battery_backup_history(force=True)
    assert calendar.event is None


def test_backup_history_calendar_event_current_next_none(coordinator_factory) -> None:
    coord = coordinator_factory()
    coord.last_update_success = True
    now = datetime.now(timezone.utc)
    coord._battery_backup_history_events = [  # noqa: SLF001
        {
            "start": now - timedelta(minutes=3),
            "end": now - timedelta(minutes=1),
            "duration_seconds": 120,
        },
        {
            "start": now - timedelta(minutes=1),
            "end": now + timedelta(minutes=1),
            "duration_seconds": 120,
        },
        {
            "start": now + timedelta(minutes=3),
            "end": now + timedelta(minutes=4),
            "duration_seconds": 60,
        },
    ]
    entity = BackupHistoryCalendarEntity(coord)

    current = entity.event
    assert current is not None
    assert current.start <= now <= current.end

    coord._battery_backup_history_events = [  # noqa: SLF001
        {
            "start": now + timedelta(minutes=2),
            "end": now + timedelta(minutes=4),
            "duration_seconds": 120,
        }
    ]
    upcoming = entity.event
    assert upcoming is not None
    assert upcoming.start > now

    coord._battery_backup_history_events = []  # noqa: SLF001
    assert entity.event is None


@pytest.mark.asyncio
async def test_backup_history_calendar_get_events_range_filter(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord.last_update_success = True
    start = datetime(2026, 2, 1, 0, 0, tzinfo=timezone.utc)
    coord._battery_backup_history_events = [  # noqa: SLF001
        {
            "start": datetime(2026, 2, 1, 8, 0, tzinfo=timezone.utc),
            "end": datetime(2026, 2, 1, 8, 2, tzinfo=timezone.utc),
            "duration_seconds": 120,
        },
        {
            "start": datetime(2026, 2, 2, 8, 0, tzinfo=timezone.utc),
            "end": datetime(2026, 2, 2, 8, 1, tzinfo=timezone.utc),
            "duration_seconds": 60,
        },
        {
            "start": datetime(2026, 2, 10, 8, 0, tzinfo=timezone.utc),
            "end": datetime(2026, 2, 10, 8, 1, tzinfo=timezone.utc),
            "duration_seconds": 60,
        },
    ]
    entity = BackupHistoryCalendarEntity(coord)

    coord.note_endpoint_family_success("battery_backup_history")
    events = await entity.async_get_events(
        None, start, datetime(2026, 2, 3, 0, 0, tzinfo=timezone.utc)
    )
    assert len(events) == 2
    assert all(
        event.start < datetime(2026, 2, 3, 0, 0, tzinfo=timezone.utc)
        for event in events
    )


@pytest.mark.asyncio
async def test_backup_history_calendar_get_events_accepts_naive_range(
    coordinator_factory,
) -> None:
    coord = coordinator_factory()
    coord.last_update_success = True
    coord._battery_backup_history_events = [  # noqa: SLF001
        {
            "start": datetime(2026, 2, 1, 8, 0, tzinfo=timezone.utc),
            "end": datetime(2026, 2, 1, 8, 2, tzinfo=timezone.utc),
            "duration_seconds": 120,
        }
    ]
    entity = BackupHistoryCalendarEntity(coord)

    coord.note_endpoint_family_success("battery_backup_history")
    events = await entity.async_get_events(
        None,
        datetime(2026, 2, 1, 0, 0),
        datetime(2026, 2, 2, 0, 0),
    )
    assert len(events) == 1


async def test_history_failed_refresh_preserves_covered_dates(coordinator_factory):
    from homeassistant.exceptions import HomeAssistantError

    coord = coordinator_factory()
    coord._battery_has_encharge = True
    calendar = BackupHistoryCalendarEntity(coord)
    coord.note_endpoint_family_success("battery_backup_history")
    verified = coord.endpoint_family_last_success_utc("battery_backup_history")
    start = verified - timedelta(days=1)
    coord.note_endpoint_family_failure("battery_backup_history", TimeoutError())
    assert not calendar.available
    assert await calendar.async_get_events(None, start, verified) == []
    with pytest.raises(HomeAssistantError):
        await calendar.async_get_events(None, start, verified + timedelta(days=1))
    coord.note_endpoint_family_success("battery_backup_history")
    assert calendar.available


@pytest.mark.parametrize("covered", [True, False])
async def test_stale_empty_history_covers_only_scanned_time(
    coordinator_factory, freezer, covered
):
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.util import dt as dt_util

    coord = coordinator_factory()
    calendar = SystemEventHistoryCalendarEntity(coord)
    now = dt_util.utcnow()
    start = now - timedelta(days=1)
    end = now + timedelta(minutes=-10 if covered else 10)
    coord.client.homeowner_events_page = AsyncMock(
        side_effect=[{"events": []}, TimeoutError()]
    )
    assert await calendar.async_get_events(None, start, end) == []
    freezer.tick(timedelta(minutes=20))
    if covered:
        assert await calendar.async_get_events(None, start, end) == []
    else:
        with pytest.raises(HomeAssistantError):
            await calendar.async_get_events(None, start, end)
    assert coord.system_events_runtime.history_diagnostics()["using_cached_data"]


async def test_backup_history_no_poll_preserves_only_covered_ranges(
    coordinator_factory, freezer
):
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.util import dt as dt_util

    coord = coordinator_factory()
    coord._battery_has_encharge = True
    entity = BackupHistoryCalendarEntity(coord)
    coord.note_endpoint_family_success("battery_backup_history")
    now = dt_util.utcnow()
    assert entity.available
    freezer.tick(timedelta(minutes=15))
    assert entity.available
    freezer.tick(coord.configured_slow_poll_interval + 30)
    assert not entity.available
    assert await entity.async_get_events(None, now - timedelta(days=1), now) == []
    with pytest.raises(HomeAssistantError):
        await entity.async_get_events(None, now, dt_util.utcnow())


@pytest.mark.parametrize("interval", [60, 300, 600, 899, 900])
async def test_backup_history_waits_for_regular_refresh(
    coordinator_factory, freezer, interval
):
    coord = coordinator_factory()
    coord._configured_slow_poll_interval = interval
    coord._battery_has_encharge = True
    calendar = BackupHistoryCalendarEntity(coord)
    payload = {"histories": [{"start_time": "2025-10-17T14:38:30Z", "duration": 120}]}
    fetch = coord.client.battery_backup_history = AsyncMock(return_value=payload)
    await coord._async_refresh_battery_backup_history()
    verified = coord.battery_backup_history_events
    assert len(verified) == 1
    freezer.tick(899)
    await coord._async_refresh_battery_backup_history()
    fetch.assert_awaited_once()

    async def delayed_read():
        freezer.tick(16)
        assert calendar.available
        assert coord.battery_backup_history_events == verified
        return payload

    fetch.side_effect = delayed_read
    freezer.tick(interval)
    await coord._async_refresh_battery_backup_history()
    assert fetch.await_count == 2
    freezer.tick(900 + interval + 29)
    assert calendar.available
    freezer.tick(1)
    assert not calendar.available
    assert fetch.await_count == 2


def test_backup_history_poll_change_cannot_revive_expired_read(
    coordinator_factory, freezer
):
    coord = coordinator_factory()
    coord._configured_slow_poll_interval = 60
    coord._battery_has_encharge = True
    calendar = BackupHistoryCalendarEntity(coord)
    coord.note_endpoint_family_success("battery_backup_history")
    before = coord._build_integration_snapshot(coord.data)
    freezer.tick(1000)
    assert not calendar.available
    coord._configured_slow_poll_interval = 600
    assert not calendar.available
    coord.note_endpoint_family_success("battery_backup_history")
    after = coord._build_integration_snapshot(coord.data)
    assert (
        dict(after.runtime_revisions)["freshness:battery_backup_history"]
        > dict(before.runtime_revisions)["freshness:battery_backup_history"]
    )
    freezer.tick(1529)
    assert calendar.available
    freezer.tick(1)
    assert not calendar.available
