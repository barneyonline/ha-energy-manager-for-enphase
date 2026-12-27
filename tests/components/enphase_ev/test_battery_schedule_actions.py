"""Service contracts for fresh inventory and owned battery schedules."""

import asyncio
from unittest.mock import AsyncMock

import aiohttp
import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.enphase_ev.battery_schedule_actions import (
    BatteryScheduleActions,
)
from custom_components.enphase_ev.battery_schedule_editor import (
    battery_schedule_inventory,
)
from custom_components.enphase_ev.const import DOMAIN
from custom_components.enphase_ev.control_values import (
    fresh_control_values,
    matches_requested,
)
from custom_components.enphase_ev.services import async_setup_services

CREATE = dict(
    schedule_type="cfg", start_time="02:00", end_time="05:00", limit=95, days=[1, 3]
)
OWNED = dict(**CREATE, owner="ha_energy_planner", external_id="export-1")
ROW = dict(
    scheduleId="new",
    startTime="02:00:00",
    endTime="05:00",
    days=[3, 1],
    limit=95,
    timezone="Australia/Melbourne",
    isEnabled=True,
    createdBy="private",
)


def report(*rows):
    return dict(
        cfg=dict(
            details=list(rows), scheduleStatus="active", timezone="Australia/Melbourne"
        ),
        anySchedulePending=False,
        dtg=dict(count=0),
        rbd=dict(count=0),
    )


@pytest.fixture
def enphase_schedule_actions(
    hass, coordinator_factory, config_entry, bind_loaded_enphase_entry
):
    coord = coordinator_factory()
    coord.config_entry = config_entry
    coord._battery_user_is_owner = True
    coord.client.battery_settings_details = AsyncMock(
        return_value={
            "data": {
                "chargeFromGridScheduleEnabled": False,
                "dtgControl": {"enabled": True},
            }
        }
    )
    coord.client.battery_schedules = AsyncMock(return_value=report())
    coord.client.validate_battery_schedule = AsyncMock(return_value={"valid": True})
    coord.client.create_battery_schedule = AsyncMock(
        return_value={"data": {"scheduleId": "new"}}
    )
    coord.client.set_battery_settings = AsyncMock(return_value={"success": True})
    coord.async_request_background_refresh = AsyncMock()
    bind_loaded_enphase_entry(coord)
    async_setup_services(hass)

    async def call(data=None, respond=True):
        return await hass.services.async_call(
            DOMAIN,
            "refresh_battery_schedules" if data is None else "add_schedule",
            {"config_entry_id": config_entry.entry_id, **(data or {})},
            blocking=True,
            return_response=respond,
        )

    return coord, call


def assert_enphase_schedule_post(coord, family):
    coord.client.create_battery_schedule.assert_awaited_once_with(
        schedule_type=family.upper(),
        start_time="02:00",
        end_time="05:00",
        limit=95,
        days=[1, 3],
        timezone="Australia/Melbourne",
        is_enabled=True,
    )


async def test_owned_create_and_replay(enphase_schedule_actions):
    coord, call = enphase_schedule_actions
    result = await call(OWNED)
    assert_enphase_schedule_post(coord, "cfg")
    assert result == dict(
        schedule_id="new",
        schedule_type="cfg",
        id_source="api_response",
        status="pending",
        ownership_verified=True,
    )
    coord.client.battery_schedules.assert_awaited_once()
    coord.client.battery_schedules.return_value = report(
        ROW,
        dict(ROW, scheduleId="other", scheduleStatus="pending"),
        dict(ROW, scheduleId="deleted", isDeleted=True),
    )
    coord.battery_runtime.schedule_actions = BatteryScheduleActions(
        coord.battery_runtime
    )
    inventory = await call()
    assert inventory["authoritative"] and inventory["any_schedule_pending"]
    cfg = inventory["families"]["cfg"]
    assert cfg["enabled"] is False and cfg["count"] == 2
    assert inventory["families"]["dtg"]["enabled"] is True
    first, other = cfg["schedules"]
    assert first["enabled"] and first["ownership"]["owner"] == "ha_energy_planner"
    assert first["ownership"]["ownership_verified"]
    assert other["ownership"] is None and "private" not in str(inventory)
    assert (await call(OWNED))["id_source"] == "existing"
    await call(OWNED, False)
    with pytest.raises(ServiceValidationError):
        await call(dict(OWNED, limit=90))
    coord.client.battery_schedules.return_value = report(dict(ROW, limit=85))
    assert (await call())["families"]["cfg"]["schedules"][0]["ownership"][
        "externally_modified"
    ]
    coord.client.battery_schedules.return_value = report(ROW)
    with pytest.raises(ServiceValidationError):
        await call(OWNED)
    coord.client.battery_schedules.return_value = report()
    await call(respond=False)
    await call()
    coord.client.battery_schedules.return_value = report(ROW)
    assert (await call())["families"]["cfg"]["schedules"][0]["ownership"] is None
    coord.client.create_battery_schedule.assert_awaited_once()


@pytest.mark.parametrize(
    "rows,source",
    [
        ([], "unresolved"),
        ([ROW], "inventory"),
        ([ROW, dict(ROW, scheduleId="other")], "unresolved"),
    ],
)
async def test_opaque_create(enphase_schedule_actions, rows, source):
    coord, call = enphase_schedule_actions
    coord.client.create_battery_schedule.return_value = {"status": "ok"}
    coord.client.battery_schedules.side_effect = [
        report(),
        report(*rows),
        report(*rows),
    ]
    result = await call(OWNED)
    assert result["id_source"] == source
    assert result["schedule_id"] == ("new" if source == "inventory" else None)
    assert not result["ownership_verified"]
    with pytest.raises(ServiceValidationError):
        await call(OWNED)
    coord.client.create_battery_schedule.assert_awaited_once()


async def test_response_without_owner(enphase_schedule_actions):
    coord, call = enphase_schedule_actions
    assert not (await call(CREATE))["ownership_verified"]
    with pytest.raises(ServiceValidationError):
        await call(OWNED)
    assert not coord.battery_runtime.schedule_actions.records


async def test_failed_reconciliation(enphase_schedule_actions):
    coord, call = enphase_schedule_actions
    coord.client.create_battery_schedule.return_value = None
    coord.client.battery_schedules.side_effect = [report(), TimeoutError()]
    assert (await call(CREATE))["id_source"] == "unresolved"


async def test_partial_create(enphase_schedule_actions):
    coord, call = enphase_schedule_actions
    coord.client.set_battery_settings.side_effect = HomeAssistantError()
    with pytest.raises(HomeAssistantError):
        await call(OWNED)
    await call()
    coord.client.battery_schedules.return_value = report(ROW)
    with pytest.raises(ServiceValidationError):
        await call(OWNED)
    coord.client.create_battery_schedule.assert_awaited_once()


async def test_failed_read(enphase_schedule_actions, monkeypatch):
    coord, call = enphase_schedule_actions
    await call()
    coord.client.battery_settings_details.side_effect = TimeoutError()
    with pytest.raises(HomeAssistantError):
        await call()
    monkeypatch.setattr(
        coord, "endpoint_family_can_refresh_readback", lambda family: False
    )
    with pytest.raises(HomeAssistantError):
        await call(CREATE)
    coord.client.create_battery_schedule.assert_not_called()
    coord.config_entry = None
    with pytest.raises(HomeAssistantError):
        await coord.battery_runtime.schedule_actions.refresh()


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"cfg": {"count": 0}},
        dict(report(), cfg={"count": 2, "details": []}),
        report(ROW, ROW),
        report(dict(ROW, days=[9])),
        report(dict(ROW, isDeleted="bad")),
    ],
)
async def test_incomplete_inventory(enphase_schedule_actions, payload):
    coord, call = enphase_schedule_actions
    coord.client.battery_schedules.return_value = payload
    with pytest.raises(HomeAssistantError):
        await call()


async def test_unrelated_settings_are_not_authoritative(enphase_schedule_actions):
    coord, call = enphase_schedule_actions
    coord.client.battery_settings_details.return_value = {"batteryGridMode": "on_grid"}
    with pytest.raises(HomeAssistantError):
        await call()
    coord.client.battery_schedules.assert_not_awaited()
    assert coord.battery_runtime.settings_read_failed
    assert coord.endpoint_family_can_refresh_readback("battery_schedules")


async def test_failed_reservation_blocks_post(enphase_schedule_actions, monkeypatch):
    coord, call = enphase_schedule_actions
    monkeypatch.setattr(
        "custom_components.enphase_ev.battery_schedule_actions.AcknowledgedStore.async_save",
        AsyncMock(side_effect=OSError()),
    )
    with pytest.raises(HomeAssistantError):
        await call(OWNED)
    coord.client.create_battery_schedule.assert_not_called()


@pytest.mark.parametrize(
    "response",
    [
        {"scheduleId": "existing"},
        {"scheduleId": "bad/id"},
        {"scheduleId": "new", "data": {"scheduleId": "other"}},
        {"data": None},
    ],
)
async def test_invalid_response_cannot_claim_schedule(
    enphase_schedule_actions, response
):
    coord, call = enphase_schedule_actions
    coord.client.create_battery_schedule.return_value = response
    coord.client.battery_schedules.return_value = report(
        dict(ROW, scheduleId="existing", days=[2])
    )
    assert (await call(OWNED))["id_source"] == "unresolved"


async def test_concurrent_managed_requests(enphase_schedule_actions):
    coord, call = enphase_schedule_actions
    coord.client.create_battery_schedule.return_value = {
        "scheduleId": "new",
        "scheduleType": "CFG",
    }
    coord.client.battery_schedules.side_effect = [report(), report(ROW)]
    first, second = await asyncio.gather(call(OWNED), call(OWNED))
    assert {first["id_source"], second["id_source"]} == {"existing", "api_response"}
    coord.client.create_battery_schedule.assert_awaited_once()


@pytest.mark.parametrize("family", ["dtg", "rbd"])
async def test_create_other_family_and_unknown_status(enphase_schedule_actions, family):
    coord, call = enphase_schedule_actions
    coord.client.battery_schedules.return_value[family]["timezone"] = ROW["timezone"]
    result = await call(dict(OWNED, schedule_type=family))
    assert_enphase_schedule_post(coord, family)
    assert result["schedule_id"] == "new"
    coord.client.set_battery_settings.assert_awaited_once()
    assert (
        coord.client.set_battery_settings.await_args.kwargs["schedule_type"] == family
    )
    assert (
        coord.client.set_battery_settings.await_args.args[0][family + "Control"][
            "enabled"
        ]
        is True
    )
    coord.client.battery_schedules.return_value[family] = {"details": [ROW]}
    inventory = await call()
    entry = inventory["families"][family]["schedules"][0]
    assert entry["status"] is None
    assert entry["ownership"]["ownership_verified"]
    assert entry["ownership"]["settings_write_completed"]


@pytest.mark.parametrize(
    "result",
    [
        {"scheduleStatus": "failed", "data": {"scheduleId": "new"}},
        {"success": False, "data": {"scheduleId": "new"}},
        {"data": {"error": "rejected", "scheduleId": "new"}},
        {"error": "rejected", "scheduleId": "new"},
    ],
)
async def test_create_rejected_before_enabling_family(enphase_schedule_actions, result):
    coord, call = enphase_schedule_actions
    coord.client.create_battery_schedule.return_value = result
    with pytest.raises(HomeAssistantError):
        await call(OWNED)
    coord.client.set_battery_settings.assert_not_called()
    coord.client.battery_schedules.return_value = report(ROW)
    assert (await call())["families"]["cfg"]["schedules"][0]["ownership"] is None


async def test_stale_inventory_cannot_reassign_id(enphase_schedule_actions):
    coord, call = enphase_schedule_actions
    await call(OWNED)
    # Simulate a restart before the first inventory exposes the new row.
    coord.battery_runtime.schedule_actions = BatteryScheduleActions(
        coord.battery_runtime
    )

    coord.control_updates.cleanup()
    result = await call(dict(OWNED, external_id="different"))
    assert not result["ownership_verified"] and result["schedule_id"] is None
    coord.client.battery_schedules.return_value = report(ROW)
    assert (await call())["families"]["cfg"]["schedules"][0]["ownership"][
        "external_id"
    ] == OWNED["external_id"]


async def test_equivalent_and_incomplete_fields(enphase_schedule_actions):
    coord, call = enphase_schedule_actions
    coord.client.create_battery_schedule.return_value = {
        "scheduleId": 123,
        "isDeleted": "false",
        "data": {},
    }
    assert (await call(OWNED))["schedule_id"] == "123"
    row = dict(ROW, scheduleId="123", days=["3", "1"], startTime="2:00", limit="95")
    coord.client.battery_schedules.return_value = report(dict(row, timezone=None))
    refreshed = (await call())["families"]["cfg"]["schedules"][0]
    assert refreshed["ownership"]["ownership_verified"]
    assert refreshed["limit"] == coord._battery_cfg_schedule_limit == 95
    assert battery_schedule_inventory(coord)[0].limit == 95
    coord.client.battery_schedules.return_value = report(dict(row, isEnabled=None))
    ownership = (await call())["families"]["cfg"]["schedules"][0]["ownership"]
    assert not ownership["ownership_verified"] and not ownership["externally_modified"]
    with pytest.raises(ServiceValidationError):
        await call(OWNED)
    coord.client.battery_schedules.return_value = report(row)
    assert (await call(OWNED))["id_source"] == "existing"
    payload = report()
    del payload["anySchedulePending"]
    coord.client.battery_schedules.return_value = payload
    assert (await call())["any_schedule_pending"] is None
    coord.client.battery_schedules.return_value = report(row)
    assert (await call(OWNED))["id_source"] == "existing"
    payload["cfg"]["scheduleStatus"] = "PENDING"
    coord.client.battery_schedules.return_value = payload
    assert (await call())["any_schedule_pending"] is True


@pytest.mark.parametrize(
    "fields", [{"scheduleStatus": {}}, {"limit": 101}, {"startTime": "invalid"}]
)
async def test_malformed_schedule_fields(enphase_schedule_actions, fields):
    coord, call = enphase_schedule_actions
    coord.client.battery_schedules.return_value = report(dict(ROW, **fields))
    with pytest.raises(HomeAssistantError):
        await call()


@pytest.mark.parametrize("family", ["cfg", "dtg", "rbd"])
@pytest.mark.parametrize("compat", [True, False])
async def test_settings_rejection_never_completes_request(
    enphase_schedule_actions, family, compat
):
    coord, call = enphase_schedule_actions
    coord.client.battery_schedules.return_value[family]["timezone"] = ROW["timezone"]
    if compat:
        coord.client.set_battery_settings.side_effect = aiohttp.ClientResponseError(
            None, (), status=403
        )
        coord.client.set_battery_settings_compat = AsyncMock(
            return_value={"data": {"error": "rejected"}}
        )
    else:
        coord.client.set_battery_settings.return_value = {"success": False}
    request = dict(OWNED, schedule_type=family)
    with pytest.raises(HomeAssistantError):
        await call(request)
    coord.client.battery_schedules.return_value[family] = {"details": [ROW]}
    inventory = await call()
    assert not inventory["families"][family]["schedules"][0]["ownership"][
        "settings_write_completed"
    ]
    with pytest.raises(ServiceValidationError):
        await call(request)
    coord.client.create_battery_schedule.assert_awaited_once()


@pytest.mark.parametrize("source", ["family", "row"])
async def test_nested_schedule_error_preserves_ownership(
    enphase_schedule_actions, source
):
    coord, call = enphase_schedule_actions
    await call(OWNED)
    coord.client.battery_schedules.return_value = report(ROW)
    await call()
    bad = report()
    bad["cfg"] = (
        {"count": 0, "success": False}
        if source == "family"
        else {"details": [dict(ROW, error="unavailable")]}
    )
    coord.client.battery_schedules.return_value = bad
    with pytest.raises(HomeAssistantError):
        await call()
    assert coord._battery_schedules_payload["cfg"]["details"][0]["scheduleId"] == "new"


async def test_family_status_never_confirms_row_and_reversion_publishes(
    enphase_schedule_actions,
):
    coord, call = enphase_schedule_actions
    await call()
    before = coord.integration_snapshot
    coord.client.battery_schedules.return_value = report(ROW)
    cfg = (await call())["families"]["cfg"]
    assert cfg["status"] == "active" and cfg["schedules"][0]["status"] is None
    assert coord.integration_snapshot != before
    changed = coord.integration_snapshot
    coord.client.battery_schedules.return_value = report()
    await call()
    assert coord.integration_snapshot != changed


async def test_retirement_during_reservation(enphase_schedule_actions, monkeypatch):
    coord, call = enphase_schedule_actions
    actions = coord.battery_runtime.schedule_actions
    save = actions.save

    async def retire():
        await save()
        coord.mark_runtime_stopped()

    monkeypatch.setattr(actions, "save", retire)
    with pytest.raises(HomeAssistantError):
        await call(OWNED)
    coord.client.create_battery_schedule.assert_not_called()


async def test_retirement_during_post_and_removal(enphase_schedule_actions):
    from custom_components.enphase_ev import async_remove_entry
    from custom_components.enphase_ev.battery_schedule_actions import ownership_store

    coord, call = enphase_schedule_actions
    started = asyncio.Event()
    resume = asyncio.Event()

    async def post(**kwargs):
        started.set()
        await resume.wait()
        return {"scheduleId": "new"}

    coord.client.create_battery_schedule.side_effect = post
    creation = asyncio.create_task(call(OWNED))
    await started.wait()
    coord.mark_runtime_stopped()
    removal = asyncio.create_task(async_remove_entry(coord.hass, coord.config_entry))
    await asyncio.sleep(0)
    assert not removal.done()
    resume.set()
    with pytest.raises(HomeAssistantError):
        await creation
    await removal
    coord.client.set_battery_settings.assert_not_called()
    assert (
        await ownership_store(coord.hass, coord.config_entry.entry_id).async_load()
        is None
    )


@pytest.mark.parametrize("direct", [False, True])
async def test_retirement_after_settings_ack(enphase_schedule_actions, direct):
    coord, call = enphase_schedule_actions

    async def commit(*args, **kwargs):
        coord.mark_runtime_stopped()
        return {"success": True}

    coord.client.set_battery_settings.side_effect = commit
    coord.client.create_battery_schedule.return_value = (
        {"scheduleId": "new"} if direct else {}
    )
    result = await call(OWNED)
    assert result["schedule_id"] == ("new" if direct else None)
    coord.client.battery_schedules.assert_awaited_once()
    coord.async_request_background_refresh.assert_not_called()


@pytest.mark.parametrize(
    "echo",
    [
        {"scheduleId": None},
        {"scheduleId": "bad/id"},
        {"isEnabled": False},
        {"isEnabled": 2},
        {"isDeleted": "unknown"},
        {"timezone": 123},
        {"timezone": None},
        {"isDeleted": True},
        {"isEnabled": None},
        {"limit": 80},
        {"limit": None},
        {"startTime": "invalid"},
        {"scheduleType": "DTG"},
    ],
)
async def test_direct_id_survives_inconsistent_echo(enphase_schedule_actions, echo):
    coord, call = enphase_schedule_actions
    coord.client.create_battery_schedule.return_value = {
        "scheduleId": "new",
        "data": echo,
    }
    result = await call(OWNED)
    assert result["schedule_id"] == "new" and result["id_source"] == "api_response"
    assert not result["ownership_verified"]
    coord.client.battery_schedules.assert_awaited_once()
    coord.client.battery_schedules.return_value = report(ROW)
    assert (await call())["families"]["cfg"]["schedules"][0]["ownership"] is None
    with pytest.raises(ServiceValidationError):
        await call(OWNED)


@pytest.mark.parametrize(
    "invalid", [{"count": 2, "details": []}, {"details": [dict(ROW, days=[9])]}]
)
async def test_rejected_inventory_preserves_cache_and_blocks_edits(
    enphase_schedule_actions, invalid
):
    coord, call = enphase_schedule_actions
    coord.client.battery_schedules.return_value = report(ROW)
    await call()
    coord.client.battery_schedules.return_value = dict(report(), cfg=invalid)
    with pytest.raises(HomeAssistantError):
        await call()
    assert coord.battery_schedule_read_failed
    assert coord._battery_schedules_payload["cfg"]["details"][0]["scheduleId"] == "new"
    with pytest.raises(ServiceValidationError):
        await call(dict(CREATE, days=[2]), respond=False)
    coord.client.create_battery_schedule.assert_not_called()


async def test_enphase_poll_remembers_reverted_edit(enphase_schedule_actions):
    coord, call = enphase_schedule_actions
    await call(OWNED)
    coord.client.battery_schedules.return_value = report(dict(ROW, limit=65))
    await coord.battery_runtime.async_refresh_battery_schedules(force=True)
    coord.client.battery_schedules.return_value = report(ROW)
    with pytest.raises(ServiceValidationError):
        await call(OWNED)
    assert (await call())["families"]["cfg"]["schedules"][0]["ownership"][
        "externally_modified"
    ]
    coord.client.create_battery_schedule.assert_awaited_once()


async def test_enphase_partial_poll_preserves_record(enphase_schedule_actions):
    coord, call = enphase_schedule_actions
    await call(OWNED)
    coord.client.battery_schedules.return_value = report(ROW)
    await call()
    coord.client.battery_schedules.return_value = {
        "cfg": {"count": 0},
        "anySchedulePending": False,
    }
    await coord.battery_runtime.async_refresh_battery_schedules(force=True)
    coord.client.battery_schedules.return_value = report(ROW)
    assert (await call(OWNED))["id_source"] == "existing"


async def test_enphase_retired_reconciliation_stops_preflight(
    enphase_schedule_actions, monkeypatch
):
    coord, call = enphase_schedule_actions
    await call(OWNED)
    coord.client.validate_battery_schedule.reset_mock()
    coord.client.battery_schedules.return_value = report(ROW)
    actions = coord.battery_runtime.schedule_actions
    save = actions.save

    async def retire():
        await save()
        coord.mark_runtime_stopped()

    monkeypatch.setattr(actions, "save", retire)
    with pytest.raises(HomeAssistantError):
        await call(dict(OWNED, external_id="different", days=[5]))
    coord.client.validate_battery_schedule.assert_not_called()


@pytest.mark.parametrize("stage", ["load", "save", "failure"])
async def test_enphase_poll_journal_interruption(
    enphase_schedule_actions, monkeypatch, stage
):
    coord, call = enphase_schedule_actions
    await call(OWNED)
    old = coord._battery_schedules_payload

    async def load(*args):
        if stage == "load":
            coord.mark_runtime_stopped()
        return actions.records

    async def save():
        if stage == "save":
            coord.mark_runtime_stopped()
        else:
            raise HomeAssistantError()

    actions = coord.battery_runtime.schedule_actions
    coord.client.battery_schedules.return_value = report(ROW)
    monkeypatch.setattr(
        "custom_components.enphase_ev.battery_schedule_actions.AcknowledgedStore.async_load",
        load,
    )
    monkeypatch.setattr(coord.battery_runtime.schedule_actions, "save", save)
    await coord.battery_runtime.async_refresh_battery_schedules(force=True)
    assert coord._battery_schedules_payload == old
    assert coord.battery_runtime.schedules_read_failed == (stage == "failure")
    if stage == "failure":
        assert coord.endpoint_family_can_refresh_readback("battery_schedules")


@pytest.mark.parametrize("older_fails", [False, True])
async def test_enphase_concurrent_settings_cannot_supply_snapshot(
    enphase_schedule_actions, older_fails
):
    coord, call = enphase_schedule_actions
    started = asyncio.Event()
    resume = asyncio.Event()

    async def settings():
        if not started.is_set():
            started.set()
            await resume.wait()
            if older_fails:
                raise TimeoutError()
        return {"chargeFromGridScheduleEnabled": True}

    coord.client.battery_settings_details = AsyncMock(side_effect=settings)
    task = asyncio.create_task(call())
    await started.wait()
    assert await coord.battery_runtime.async_refresh_battery_settings(force=True)
    resume.set()
    with pytest.raises(HomeAssistantError):
        await task
    coord.client.battery_schedules.assert_not_called()


async def test_enphase_settings_are_bound_before_schedules(enphase_schedule_actions):
    coord, call = enphase_schedule_actions

    async def schedules():
        coord.client.battery_settings_details.return_value = {
            "chargeFromGridScheduleEnabled": True
        }
        assert await coord.battery_runtime.async_refresh_battery_settings(force=True)
        return report()

    coord.client.battery_schedules.side_effect = schedules
    assert (await call())["families"]["cfg"]["enabled"] is False


@pytest.mark.parametrize("partial", [True, False])
async def test_enphase_invalid_poll_keeps_write_block(
    enphase_schedule_actions, partial
):
    coord, call = enphase_schedule_actions
    coord.client.battery_schedules.return_value = report(ROW)
    await call()
    invalid = report(dict(ROW, days=[9]))
    coord.client.battery_schedules.return_value = (
        {"cfg": invalid["cfg"]} if partial else invalid
    )
    await coord.battery_runtime.async_refresh_battery_schedules(force=True)
    assert coord.battery_schedule_read_failed
    assert coord._battery_schedules_payload["cfg"]["details"][0]["days"] == ROW["days"]


@pytest.mark.parametrize("key", ["cfgControl", "dtgControl", "rbdControl"])
async def test_enphase_nested_settings_rejection(enphase_schedule_actions, key):
    coord, call = enphase_schedule_actions
    coord.client.battery_settings_details.return_value = {
        "data": {
            "chargeFromGridScheduleEnabled": True,
            key: {"success": False, "enabled": True},
        }
    }
    with pytest.raises(HomeAssistantError):
        await call()
    assert coord.battery_settings_read_failed
    coord.client.battery_schedules.assert_not_called()


async def test_enphase_deleted_window_can_be_recreated(enphase_schedule_actions):
    coord, call = enphase_schedule_actions
    coord.client.battery_schedules.return_value = report(
        dict(ROW, scheduleId="old", isDeleted=True)
    )
    result = await call(OWNED)
    assert result["schedule_id"] == "new"
    assert_enphase_schedule_post(coord, "cfg")
    assert coord._battery_schedules_payload["cfg"]["details"] == []


async def test_enphase_pending_deletion_rollback(enphase_schedule_actions):
    coord, call = enphase_schedule_actions
    await call(OWNED)
    coord.client.battery_schedules.return_value = report(ROW)
    await call()
    coord.client.battery_schedules.return_value = report(
        dict(ROW, isDeleted=True, scheduleStatus="pending")
    )
    pending = await call()
    assert pending["any_schedule_pending"]
    assert pending["families"]["cfg"]["count"] == 0
    coord.client.battery_schedules.return_value = report(ROW)
    assert (await call(OWNED))["id_source"] == "existing"


async def test_enphase_invalid_timezone_cannot_use_fallback(enphase_schedule_actions):
    coord, call = enphase_schedule_actions
    await call(OWNED)
    coord.client.battery_schedules.return_value = report(dict(ROW, timezone=123))
    with pytest.raises(HomeAssistantError):
        await call(OWNED)
    coord.client.create_battery_schedule.assert_awaited_once()


async def test_enphase_create_requires_matching_active_row(enphase_schedule_actions):
    coord, call = enphase_schedule_actions
    await call(OWNED)
    coord.client.battery_settings_details.return_value = {
        "chargeFromGridScheduleEnabled": True
    }
    update = coord.control_updates.updates[("battery_schedule_create", None)]
    coord.client.battery_schedules.return_value = report(ROW)
    assert (await call())["families"]["cfg"]["schedules"][0]["status"] is None
    assert update.status == "pending"
    coord.client.battery_schedules.return_value = report(
        dict(ROW, scheduleId="other", scheduleStatus="active")
    )
    await call()
    assert update.status == "pending"
    pending = report(dict(ROW, scheduleStatus="active"))
    pending["cfg"]["scheduleStatus"] = "pending"
    coord.client.battery_schedules.return_value = pending
    await call()
    assert update.status == "pending"
    coord.client.battery_schedules.return_value = report(
        dict(ROW, scheduleStatus="active", timezone=None)
    )
    await call()
    assert update.status == "confirmed"


async def test_enphase_pending_delete_cannot_be_adopted(enphase_schedule_actions):
    coord, call = enphase_schedule_actions
    coord.client.battery_schedules.return_value = report(
        dict(ROW, isDeleted=True, scheduleStatus="pending")
    )
    with pytest.raises(ServiceValidationError) as error:
        await call(OWNED)
    assert error.value.translation_key == "battery_schedule_overlap"
    coord.client.create_battery_schedule.assert_not_awaited()
    coord.client.battery_schedules.return_value = report(ROW)
    assert (await call())["families"]["cfg"]["schedules"][0]["ownership"] is None


async def test_enphase_family_pending_delete_reserves_window(enphase_schedule_actions):
    coord, call = enphase_schedule_actions
    payload = report(dict(ROW, isDeleted=True, scheduleStatus="active"))
    payload["cfg"]["scheduleStatus"] = "pending"
    coord.client.battery_schedules.return_value = payload
    with pytest.raises(ServiceValidationError):
        await call(OWNED)
    coord.client.create_battery_schedule.assert_not_awaited()
    payload["cfg"]["scheduleStatus"] = "active"
    assert (await call(OWNED))["id_source"] == "unresolved"


async def test_enphase_incomplete_pending_delete_blocks_create(
    enphase_schedule_actions,
):
    coord, call = enphase_schedule_actions
    coord.client.battery_schedules.return_value = report(
        dict(scheduleId="old", isDeleted=True, scheduleStatus="pending")
    )
    with pytest.raises(HomeAssistantError):
        await call(OWNED)
    coord.client.create_battery_schedule.assert_not_awaited()


@pytest.mark.parametrize(
    ("entry_flag", "family_flag"),
    [(False, True), (None, True), (True, 2), (True, False)],
)
async def test_enphase_create_requires_both_flags(
    enphase_schedule_actions, entry_flag, family_flag
):
    coord, call = enphase_schedule_actions
    await call(OWNED)
    coord.client.battery_settings_details.return_value = {
        "chargeFromGridScheduleEnabled": family_flag
    }
    row = dict(ROW, scheduleStatus="active", isEnabled=entry_flag)
    if entry_flag is None:
        del row["isEnabled"]
    coord.client.battery_schedules.return_value = report(row)
    cfg = (await call())["families"]["cfg"]
    assert cfg["enabled"] is (None if family_flag == 2 else family_flag)
    assert cfg["schedules"][0]["enabled"] is entry_flag
    assert coord.control_updates.pending("battery_schedule_create")


@pytest.mark.parametrize(
    "first_enabled,second_enabled,second_rows",
    [
        (True, 2, [dict(ROW, scheduleStatus="active")]),
        (False, True, []),
    ],
)
async def test_enphase_confirmation_uses_same_refresh(
    enphase_schedule_actions, first_enabled, second_enabled, second_rows
):
    coord, call = enphase_schedule_actions
    await call(OWNED)
    coord.client.battery_settings_details.return_value = {
        "chargeFromGridScheduleEnabled": first_enabled
    }
    coord.client.battery_schedules.return_value = report(
        dict(ROW, scheduleStatus="pending" if first_enabled else "active")
    )
    await call()
    assert coord.control_updates.pending("battery_schedule_create")
    coord.client.battery_settings_details.return_value = {
        "chargeFromGridScheduleEnabled": second_enabled
    }
    coord.client.battery_schedules.return_value = report(*second_rows)
    await call()
    assert coord.control_updates.pending("battery_schedule_create")


async def test_enphase_failed_save_preserves_external_edit(
    enphase_schedule_actions, monkeypatch
):
    coord, call = enphase_schedule_actions
    await call(OWNED)
    failed_save = AsyncMock(side_effect=OSError())
    with monkeypatch.context() as patch:
        patch.setattr(
            "custom_components.enphase_ev.battery_schedule_actions.AcknowledgedStore.async_save",
            failed_save,
        )
        for row in (ROW, dict(ROW, limit=70)):
            coord.client.battery_schedules.return_value = report(row)
            await coord.battery_runtime.async_refresh_battery_schedules(force=True)
    assert failed_save.await_count == 2
    assert coord.endpoint_family_can_refresh_readback("battery_schedules")
    coord.battery_runtime.schedule_actions = BatteryScheduleActions(
        coord.battery_runtime
    )
    coord.client.battery_schedules.return_value = report(ROW)
    with pytest.raises(ServiceValidationError):
        await call(OWNED)
    assert (await call())["families"]["cfg"]["schedules"][0]["ownership"][
        "externally_modified"
    ]


async def test_enphase_ambiguous_create_does_not_confirm(enphase_schedule_actions):
    coord, call = enphase_schedule_actions
    coord.client.create_battery_schedule.return_value = {}
    coord.client.battery_settings_details.return_value = {
        "chargeFromGridScheduleEnabled": True
    }
    row = dict(ROW, scheduleStatus="active")
    coord.client.battery_schedules.side_effect = [
        report(),
        report(row, dict(row, scheduleId="other")),
    ]
    result = await call(OWNED)
    assert result["id_source"] == "unresolved"
    assert coord.control_updates.pending("battery_schedule_create")


async def test_enphase_rejected_inventory_retains_reserved_window(
    enphase_schedule_actions,
):
    coord, call = enphase_schedule_actions
    coord.client.battery_schedules.side_effect = [
        report(dict(ROW, isDeleted=True, scheduleStatus="pending")),
        report(dict(ROW, scheduleId="invalid", days=[])),
    ]
    await call()
    with pytest.raises(HomeAssistantError):
        await call()
    with pytest.raises(ServiceValidationError) as error:
        coord.battery_runtime.validate_schedule_overlap(
            start_time="02:30", end_time="04:00", days=[1]
        )
    assert error.value.translation_key == "battery_schedule_overlap"
    assert coord.battery_runtime.schedule_actions.reservations.reported_ids == {"new"}


async def test_enphase_single_digit_hours_block_overlapping_create(
    enphase_schedule_actions,
):
    coord, call = enphase_schedule_actions
    coord.client.battery_schedules.return_value = report(
        dict(ROW, startTime="2:00", endTime="5:00:00")
    )
    with pytest.raises(ServiceValidationError) as error:
        await call(OWNED)
    assert error.value.translation_key == "battery_schedule_overlap"
    coord.client.create_battery_schedule.assert_not_awaited()


@pytest.mark.parametrize(("raw", "normalized"), [(" new ", "new"), (123, "123")])
async def test_enphase_id_matches_editor_inventory(
    enphase_schedule_actions, raw, normalized
):
    coord, call = enphase_schedule_actions
    coord.client.battery_schedules.return_value = report(dict(ROW, scheduleId=raw))
    row = (await call())["families"]["cfg"]["schedules"][0]
    assert row["schedule_id"] == normalized
    assert (
        str(coord._battery_schedules_payload["cfg"]["details"][0]["scheduleId"])
        == normalized
    )


@pytest.mark.parametrize(
    "partial",
    [{"dtg": {"count": 0}}, {"cfg": {"count": 0}, "anySchedulePending": False}],
)
async def test_enphase_pending_window_survives_missing_rows(
    enphase_schedule_actions, partial
):
    coord, call = enphase_schedule_actions
    pending = report()
    pending["cfg"]["scheduleStatus"] = "pending"
    coord.client.battery_schedules.side_effect = [
        report(dict(ROW, scheduleId="old", isDeleted=True, scheduleStatus="pending")),
        partial,
        dict(report(dict(ROW, scheduleId="old")), anySchedulePending=True),
        pending,
        report(),
    ]
    await call()
    runtime = coord.battery_runtime
    runtime.schedule_actions = BatteryScheduleActions(runtime)
    await runtime.async_refresh_battery_schedules(force=True)
    with pytest.raises(ServiceValidationError):
        runtime.validate_schedule_overlap(
            start_time="02:00", end_time="05:00", days=[1]
        )
    assert (await call())["any_schedule_pending"]
    with pytest.raises(ServiceValidationError):
        await call(OWNED)
    coord.client.create_battery_schedule.assert_not_awaited()
    assert (await call(OWNED))["schedule_id"] == "new"
    assert_enphase_schedule_post(coord, "cfg")


def deletion_request(batch):
    deletion = {"deleted_schedule": "new", "deleted_schedule_type": "cfg"}
    return (
        {
            "deleted_schedules": [
                deletion,
                {"deleted_schedule": "other", "deleted_schedule_type": "dtg"},
            ]
        }
        if batch
        else deletion
    )


@pytest.mark.parametrize("batch", [False, True])
async def test_enphase_pending_deletion_cannot_confirm_missing_row(
    enphase_schedule_actions, batch
):
    coord, call = enphase_schedule_actions
    requested = deletion_request(batch)
    coord.client.battery_schedules.side_effect = [
        dict(report(dict(ROW, isDeleted=True)), anySchedulePending=True),
        dict(report(), anySchedulePending=True),
        report(),
    ]
    for settled in (False, False, True):
        await call()
        observed = fresh_control_values(
            coord, "battery_schedule_delete", "battery_schedules"
        )
        assert matches_requested(requested, observed) is settled
        family = fresh_control_values(coord, "cfg_schedule", "battery_schedules")
        assert family["schedule_ready"] is settled


async def test_enphase_other_family_pending_keeps_deleted_window(
    enphase_schedule_actions,
):
    coord, call = enphase_schedule_actions
    payload = report(dict(ROW, isDeleted=True))
    del payload["anySchedulePending"]
    payload["dtg"] = {
        "details": [dict(ROW, scheduleId="other", days=[2], scheduleStatus="pending")]
    }
    coord.client.battery_schedules.return_value = payload
    assert (await call())["any_schedule_pending"] is True
    with pytest.raises(ServiceValidationError) as error:
        await call(OWNED)
    assert error.value.translation_key == "battery_schedule_overlap"
    coord.client.create_battery_schedule.assert_not_awaited()


@pytest.mark.parametrize("deleted", [False, True])
async def test_enphase_disappearing_window_retained_until_settled(
    enphase_schedule_actions, deleted
):
    coord, call = enphase_schedule_actions
    original = dict(ROW, scheduleId="old", isDeleted=deleted)
    moved = dict(original, days=[2], isDeleted=True)
    coord.client.battery_schedules.side_effect = [
        dict(report(original), anySchedulePending=deleted),
        dict(report(moved) if deleted else report(), anySchedulePending=True),
        report(),
    ]
    await call()
    with pytest.raises(ServiceValidationError) as error:
        await call(OWNED)
    assert error.value.translation_key == "battery_schedule_overlap"
    coord.client.create_battery_schedule.assert_not_awaited()
    observed = fresh_control_values(
        coord, "battery_schedule_delete", "battery_schedules"
    )
    assert not matches_requested(
        {"deleted_schedule": "old", "deleted_schedule_type": "cfg"}, observed
    )
    if deleted:
        with pytest.raises(ServiceValidationError):
            coord.battery_runtime.validate_schedule_overlap(
                start_time="02:00", end_time="05:00", days=[2]
            )
    assert (await call(OWNED))["schedule_id"] == "new"


@pytest.mark.parametrize("flag", [None, 2, "invalid", "omitted"])
async def test_enphase_unknown_pending_cannot_release_window(
    enphase_schedule_actions, flag
):
    coord, call = enphase_schedule_actions
    following = dict(report(), anySchedulePending=flag)
    if flag == "omitted":
        del following["anySchedulePending"]
    coord.client.battery_schedules.side_effect = [
        report(dict(ROW, isDeleted=True, scheduleStatus="pending")),
        following,
    ]
    await call()
    with pytest.raises(ServiceValidationError) as error:
        await call(OWNED)
    assert error.value.translation_key == "battery_schedule_overlap"
    coord.client.create_battery_schedule.assert_not_awaited()


async def test_enphase_invalid_family_flags_are_unknown(enphase_schedule_actions):
    coord, call = enphase_schedule_actions
    coord.client.battery_settings_details.return_value = {
        "chargeFromGridScheduleEnabled": 2,
        "cfgControl": {"show": True, "forceScheduleSupported": True},
        "dtgControl": {"enabled": 2},
        "rbdControl": {"enabled": 2},
    }
    families = (await call())["families"]
    assert all(family["enabled"] is None for family in families.values())
    assert coord.battery_charge_from_grid_schedule_enabled is None
    assert coord.battery_runtime.battery_state.reported_cfg_schedule is None
    assert coord.battery_dtg_control_enabled is None
    assert coord.battery_rbd_control_enabled is None


async def test_enphase_missing_family_flag_clears_previous_value(
    enphase_schedule_actions,
):
    coord, call = enphase_schedule_actions
    coord.client.battery_settings_details.side_effect = [
        {"chargeFromGridScheduleEnabled": True},
        {"dtgControl": {"enabled": False}},
    ]
    assert (await call())["families"]["cfg"]["enabled"] is True
    assert coord.battery_charge_from_grid_schedule_enabled is True
    assert (await call())["families"]["cfg"]["enabled"] is None
    assert coord.battery_charge_from_grid_schedule_enabled is None


async def test_enphase_pending_delete_records_external_edit(enphase_schedule_actions):
    coord, call = enphase_schedule_actions
    await call(OWNED)
    coord.client.battery_schedules.return_value = report(
        dict(ROW, isDeleted=True, days=[2], scheduleStatus="pending")
    )
    assert (await call())["families"]["cfg"]["count"] == 0
    coord.client.battery_schedules.return_value = report(ROW)
    ownership = (await call())["families"]["cfg"]["schedules"][0]["ownership"]
    assert ownership["externally_modified"]
    assert not ownership["ownership_verified"]
    with pytest.raises(ServiceValidationError):
        await call(OWNED)
    coord.client.create_battery_schedule.assert_awaited_once()


async def test_enphase_duplicate_deleted_id_prevents_replay(enphase_schedule_actions):
    coord, call = enphase_schedule_actions
    await call(OWNED)
    coord.client.battery_schedules.return_value = report(
        ROW, dict(ROW, isDeleted=True, scheduleStatus="pending")
    )
    with pytest.raises(HomeAssistantError):
        await call(OWNED)
    coord.client.create_battery_schedule.assert_awaited_once()


async def test_enphase_family_confirmation_normalizes_hours(enphase_schedule_actions):
    coord, call = enphase_schedule_actions
    coord.client.battery_schedules.return_value = report(
        dict(ROW, startTime="2:00:00", endTime="5:00")
    )
    await call()
    result = fresh_control_values(coord, "cfg_schedule", "battery_schedules")
    assert result["start_time"] == "02:00"
    assert result["end_time"] == "05:00"


async def test_enphase_explicit_deletion_before_first_live_read(
    enphase_schedule_actions,
):
    coord, call = enphase_schedule_actions
    await call(OWNED)
    coord.client.battery_schedules.return_value = report(dict(ROW, isDeleted=True))
    assert (await call())["families"]["cfg"]["count"] == 0
    coord.client.battery_schedules.return_value = report(ROW)
    assert (await call())["families"]["cfg"]["schedules"][0]["ownership"] is None
    with pytest.raises(ServiceValidationError):
        await call(OWNED)
    coord.client.create_battery_schedule.assert_awaited_once()


async def test_enphase_first_sighting_pending_delete_then_absent(
    enphase_schedule_actions,
):
    coord, call = enphase_schedule_actions
    await call(OWNED)
    coord.client.battery_schedules.side_effect = [
        report(dict(ROW, isDeleted=True, scheduleStatus="pending")),
        report(),
        report(ROW),
        report(ROW),
    ]
    assert (await call())["any_schedule_pending"]
    runtime = coord.battery_runtime
    runtime.schedule_actions = BatteryScheduleActions(runtime)
    assert not (await call())["any_schedule_pending"]
    assert (await call())["families"]["cfg"]["schedules"][0]["ownership"] is None
    with pytest.raises(ServiceValidationError):
        await call(OWNED)
    coord.client.create_battery_schedule.assert_awaited_once()


async def test_enphase_malformed_deleted_id_rejected(enphase_schedule_actions):
    coord, call = enphase_schedule_actions
    coord.client.battery_schedules.return_value = report(
        dict(ROW, isDeleted=True, scheduleId="bad/id")
    )
    with pytest.raises(HomeAssistantError):
        await call()


@pytest.mark.parametrize("family", ["dtg", "rbd"])
async def test_enphase_entry_cannot_verify_family_toggle(
    enphase_schedule_actions, monkeypatch, family
):
    coord, _ = enphase_schedule_actions
    coord.client.battery_settings_details.return_value = {
        family + "Control": {"enabled": 2}
    }
    payload = report()
    payload[family] = {"details": [ROW]}
    coord.client.battery_schedules.return_value = payload
    monkeypatch.setattr(
        "custom_components.enphase_ev.battery_runtime.asyncio.sleep", AsyncMock()
    )
    with pytest.raises(ServiceValidationError):
        await coord.battery_runtime._async_verify_schedule_family_toggle_applied(
            family, enabled=True
        )
    assert coord.client.battery_settings_details.await_count == 4


async def test_enphase_null_outer_id_keeps_valid_nested_id(enphase_schedule_actions):
    coord, call = enphase_schedule_actions
    coord.client.create_battery_schedule.return_value = {
        "scheduleId": None,
        "data": {"scheduleId": "new"},
    }
    created = await call(OWNED)
    assert created["schedule_id"] == "new"
    assert not created["ownership_verified"]
    coord.client.battery_schedules.assert_awaited_once()


async def test_enphase_full_settings_clear_stale_family_flags(enphase_schedule_actions):
    coord, _ = enphase_schedule_actions
    runtime = coord.battery_runtime
    for value, expected in [(True, True), (2, None)]:
        coord.client.battery_settings_details.return_value = {
            "dtgControl": {"enabled": value},
            "rbdControl": {"enabled": value},
        }
        assert await runtime.async_refresh_battery_settings(force=True)
        assert coord._battery_dtg_schedule_enabled is expected
        assert coord._battery_rbd_schedule_enabled is expected


async def test_enphase_empty_string_count_confirms_schedule_family(
    enphase_schedule_actions,
):
    coord, call = enphase_schedule_actions
    payload = report()
    payload["cfg"] = {"count": "0", "scheduleStatus": "active"}
    coord.client.battery_schedules.return_value = payload
    assert (await call())["families"]["cfg"]["count"] == 0
    assert fresh_control_values(coord, "cfg_schedule", "battery_schedules") == {
        "schedule_ready": True
    }


@pytest.mark.parametrize("batch", [False, True])
async def test_enphase_failed_deletion_cannot_confirm(enphase_schedule_actions, batch):
    coord, call = enphase_schedule_actions
    coord.client.battery_schedules.return_value = report(ROW)
    await call()
    requested = deletion_request(batch)
    updates = coord.control_updates
    update = updates.begin("battery_schedule_delete", None, requested, {})
    updates.finish(("battery_schedule_delete", None), update)
    coord.client.battery_schedules.return_value = report(
        dict(ROW, isDeleted=True, scheduleStatus="failed")
    )
    with pytest.raises(HomeAssistantError):
        await call()
    assert update.status == "pending"
    assert coord._battery_schedules_payload["cfg"]["details"][0]["scheduleId"] == "new"


async def test_enphase_malformed_pending_deletion_flag_is_rejected(
    enphase_schedule_actions,
):
    coord, call = enphase_schedule_actions
    coord.client.battery_schedules.return_value = report(
        dict(ROW, isDeleted=True, isEnabled=2, scheduleStatus="pending")
    )
    with pytest.raises(HomeAssistantError):
        await call()


@pytest.mark.parametrize("deleted", [False, True])
@pytest.mark.parametrize("create", [False, True])
async def test_enphase_zero_length_window_rejects_inventory(
    enphase_schedule_actions, deleted, create
):
    coord, call = enphase_schedule_actions
    coord.client.battery_schedules.return_value = report(
        dict(
            ROW,
            startTime="2:00",
            endTime="02:00:00",
            isDeleted=deleted,
            scheduleStatus="pending",
        )
    )
    with pytest.raises(HomeAssistantError):
        await call(OWNED if create else None)
    coord.client.create_battery_schedule.assert_not_awaited()


@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize("pending", [True, None, 2])
async def test_enphase_empty_first_inventory_needs_settlement(
    enphase_schedule_actions, batch, pending
):
    coord, call = enphase_schedule_actions
    empty = dict(report(), cfg={"count": 0}, anySchedulePending=pending)
    omitted = empty.copy()
    del omitted["anySchedulePending"]
    coord.client.battery_schedules.side_effect = [
        empty,
        omitted,
        dict(empty, anySchedulePending=False),
    ]
    for settled in (False, False, True):
        await call()
        values = fresh_control_values(
            coord, "battery_schedule_delete", "battery_schedules"
        )
        assert matches_requested(deletion_request(batch), values) is settled
        family = fresh_control_values(coord, "cfg_schedule", "battery_schedules")
        assert family["schedule_ready"] is settled


async def test_enphase_legacy_family_acknowledgement_releases_deleted_window(
    enphase_schedule_actions,
):
    coord, call = enphase_schedule_actions
    pending = report(
        dict(ROW, scheduleId="old", isDeleted=True, scheduleStatus="pending")
    )
    settled = report()
    del pending["anySchedulePending"], settled["anySchedulePending"]
    coord.client.battery_schedules.side_effect = [pending, settled]
    with pytest.raises(ServiceValidationError):
        await call(OWNED)
    assert (await call(OWNED))["schedule_id"] == "new"
    assert_enphase_schedule_post(coord, "cfg")


@pytest.mark.parametrize(
    "response",
    [{"scheduleId": "known"}, {"scheduleId": "one", "data": {"scheduleId": "two"}}],
)
async def test_enphase_conflicting_response_cannot_substitute_inventory_id(
    enphase_schedule_actions, response
):
    coord, call = enphase_schedule_actions
    existing = dict(ROW, scheduleId="known", days=[2])
    coord.client.battery_schedules.side_effect = [
        report(existing),
        report(existing, ROW),
    ]
    coord.client.create_battery_schedule.return_value = response
    result = await call(OWNED)
    assert result["schedule_id"] is None
    assert result["id_source"] == "unresolved"
    coord.client.battery_schedules.assert_awaited_once()
