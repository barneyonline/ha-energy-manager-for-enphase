"""Background polling and command readback under cloud pressure."""

import asyncio
import time
from unittest.mock import AsyncMock

import pytest

from custom_components.enphase_ev.control_updates import ControlUpdate


def test_rate_limits_protect_idle_reads_and_allow_confirmation(coordinator_factory):
    coord = coordinator_factory()
    coord._endpoint_manual_bypass_active = True
    now = time.monotonic()
    for family in ("battery_status", "system_events"):
        state = coord._endpoint_family_state(family)
        state.last_status = 429
        state.cooldown_active = True
        state.next_retry_mono = now + 60
    assert not coord.endpoint_family_should_run("system_events")
    assert not coord.endpoint_family_should_run("storm_alert")
    assert coord.endpoint_family_should_run("battery_site_settings")
    coord.control_updates.updates["cfg_schedule", None] = ControlUpdate(
        "battery_settings", {}, now
    )
    coord.note_endpoint_family_success("battery_schedules")
    coord._endpoint_manual_bypass_active = False
    assert coord.endpoint_family_should_run("battery_schedules")
    assert not coord.endpoint_family_should_run("storm_guard")
    state.next_retry_mono = now - 1
    assert coord.endpoint_family_should_run("storm_guard")
    coord.note_endpoint_family_success("system_events")
    assert 900 <= state.next_retry_mono - state.last_success_mono <= 990
    assert not coord.endpoint_family_should_run("system_events")
    assert not coord.endpoint_family_should_run("battery_status")


@pytest.mark.asyncio
async def test_overlapping_outage_reads_share_sample(coordinator_factory):
    coord = coordinator_factory()

    async def read():
        await asyncio.sleep(0)
        return {"is_grid_outage": False, "has_battery": True}

    coord.client.off_grid_due_to_grid_outage = AsyncMock(side_effect=read)
    refresh = coord.battery_runtime.async_refresh_grid_outage_context
    await asyncio.gather(refresh(), refresh())
    coord.client.off_grid_due_to_grid_outage.assert_awaited_once_with()
    await refresh(force=True)
    assert coord.client.off_grid_due_to_grid_outage.await_count == 2


def test_http_attempts_roll_off_independently_of_poll_reset(coordinator_factory):
    coord = coordinator_factory()
    now = time.monotonic()
    coord.client._request_attempts.extend([now - 3601, now - 10, now])
    coord.client.reset_request_count()
    assert coord.collect_site_metrics()["http_attempts_last_hour"] == 2


def test_locked_ai_keeps_short_confirmation_window(coordinator_factory):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    runtime._reserve_profile_lock = True
    coord._battery_profile = "ai_optimisation"
    coord._battery_polling_interval_s = 60
    assert runtime._idle_profile_ttl(
        300.0
    ) == runtime._battery_profile_refresh_cache_ttl_seconds(300.0)


@pytest.mark.asyncio
async def test_targeted_schedule_readback_skips_unrelated_events(coordinator_factory):
    coord = coordinator_factory()
    coord.client.battery_schedules = AsyncMock(return_value={"cfg": {"details": []}})
    coord.client.system_dashboard_events = AsyncMock()
    coord.note_endpoint_family_success("battery_schedules")
    coord.note_endpoint_family_success("system_events")
    coord.control_updates.updates["cfg_schedule", None] = ControlUpdate(
        "battery_settings", {}, time.monotonic()
    )
    await coord.system_events_runtime.async_refresh()
    await coord.battery_runtime.async_refresh_battery_schedules()
    coord.client.system_dashboard_events.assert_not_awaited()
    coord.client.battery_schedules.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_profile_confirmation_reads_live_status_during_cache(coordinator_factory):
    coord = coordinator_factory()
    coord.client.battery_status = AsyncMock(return_value={})
    runtime = coord.battery_runtime
    await runtime.async_refresh_battery_status()
    assert not runtime.battery_status_refresh_due()
    coord.control_updates.updates["system_profile", None] = ControlUpdate(
        "battery_profile", {}, time.monotonic()
    )
    assert runtime.battery_status_refresh_due()
    await runtime.async_refresh_battery_status()
    assert coord.client.battery_status.await_count == 2
    coord.note_endpoint_family_success("tariff")
    assert not coord.endpoint_family_should_run("tariff")


@pytest.mark.asyncio
async def test_grid_outage_fallback_keeps_early_retry(coordinator_factory, monkeypatch):
    from .test_grid_profile_restart import _activation_error

    coord = coordinator_factory()
    now = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: now)
    coord.client.off_grid_due_to_grid_outage = AsyncMock(
        side_effect=[
            {
                "is_grid_outage": False,
                "show_grid_connect": False,
                "has_battery": True,
                "is_sunlight_backup": False,
            },
            _activation_error(429),
        ]
    )
    refresh = coord.battery_runtime.async_refresh_grid_outage_context
    await refresh()
    now += 60
    await refresh()
    assert coord.client.off_grid_due_to_grid_outage.await_count == 2
    now += 299
    assert coord.grid_mode == "on_grid"


@pytest.mark.asyncio
async def test_grid_mode_confirmation_bypasses_success_only(coordinator_factory):
    from .test_grid_profile_restart import _activation_error

    coord = coordinator_factory()
    runtime = coord.battery_runtime
    coord.client.site_livestream_payload = AsyncMock(
        return_value={"meters": {"gridRelay": "OPER_RELAY_CLOSED"}}
    )
    await runtime.async_refresh_grid_mode_status(force=True)
    assert not runtime.grid_mode_status_refresh_due()
    coord.control_updates.updates["grid_mode", None] = ControlUpdate(
        "grid_mode", {"mode": "off_grid"}, time.monotonic()
    )
    assert runtime.grid_mode_status_refresh_due()
    await runtime.async_refresh_grid_mode_status()
    assert coord.client.site_livestream_payload.await_count == 2
    coord.note_endpoint_family_failure("grid_mode_status", _activation_error(429))
    assert not runtime.grid_mode_status_refresh_due()


@pytest.mark.asyncio
async def test_acknowledged_command_refresh_stays_targeted(
    coordinator_factory, monkeypatch
):
    from custom_components.enphase_ev.control_updates import tracked_control
    from custom_components.enphase_ev.coordinator import DataUpdateCoordinator

    coord = coordinator_factory()
    coord.note_endpoint_family_success("system_events")
    observed = []

    async def refresh(self):
        observed.append(self.endpoint_family_should_run("system_events"))

    monkeypatch.setattr(DataUpdateCoordinator, "async_request_refresh", refresh)

    @tracked_control("battery_reserve", arguments=("reserve",), group="battery_profile")
    async def reserve_command(runtime, reserve):
        key = ("battery_reserve", None)
        controls = runtime.coordinator.control_updates
        controls.finish(key, controls.updates[key], acknowledged=True)
        assert not controls.pending_controls
        await asyncio.create_task(runtime.coordinator.async_request_refresh())

    await reserve_command(coord.battery_runtime, 20)
    await coord.async_request_refresh()
    assert observed == [False, True]


@pytest.mark.asyncio
async def test_outage_check_tracks_expiring_relay(coordinator_factory):
    coord = coordinator_factory()
    coord._grid_mode_status_supported = True
    coord._grid_mode_status = "on_grid"
    coord._grid_mode_status_last_success_mono = time.monotonic() - 301
    coord.client.off_grid_due_to_grid_outage = AsyncMock(
        return_value={"is_grid_outage": False}
    )
    await coord.battery_runtime.async_refresh_grid_outage_context()
    state = coord._endpoint_family_state("grid_outage_context")
    assert state.next_retry_mono - state.last_success_mono == pytest.approx(60)


@pytest.mark.asyncio
async def test_queued_outage_refresh_respects_retirement(coordinator_factory):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    coord.client.off_grid_due_to_grid_outage = AsyncMock()
    async with runtime._outage_refresh_lock:
        queued = asyncio.create_task(
            runtime.async_refresh_grid_outage_context(force=True)
        )
        await asyncio.sleep(0)
        coord.mark_runtime_stopped()
    await queued
    coord.client.off_grid_due_to_grid_outage.assert_not_awaited()


@pytest.mark.parametrize(
    "begin,end,expected",
    [(None, None, (90, 240)), (0, None, (0, 240)), (None, 15, (90, 15))],
)
def test_cfg_omitted_hours_use_matching_schedule(
    coordinator_factory, begin, end, expected
):
    coord = coordinator_factory()
    coord._battery_cfg_schedule_id = "chosen"
    coord._battery_charge_begin_time = begin
    coord._battery_charge_end_time = end
    coord._battery_schedules_payload = {
        "cfg": {
            "details": [
                {"scheduleId": "other"},
                {"scheduleId": "chosen", "startTime": "01:30", "endTime": "04:00"},
            ]
        }
    }
    assert coord.battery_runtime.current_charge_from_grid_schedule_window() == expected
    for payload in ({}, {"cfg": {"details": []}}):
        coord._battery_schedules_payload = payload
        assert coord.battery_runtime.current_charge_from_grid_schedule_window() == (
            120 if begin is None else begin,
            300 if end is None else end,
        )


def test_settings_preceding_ai_lock_expire_early(coordinator_factory):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    coord._battery_polling_interval_s = 60
    coord._battery_settings_cache_until = time.monotonic() + 240
    coord.note_endpoint_family_success("battery_settings", success_ttl_s=300)
    health = coord._endpoint_family_state("battery_settings")
    health.last_success_mono -= 61
    assert not runtime.battery_settings_refresh_due()
    coord._battery_profile = "ai_optimisation"
    runtime._reserve_profile_lock = True
    assert runtime.battery_settings_refresh_due()
    health.cooldown_active = True
    assert not runtime.battery_settings_refresh_due()


@pytest.mark.asyncio
async def test_edit_shares_pending_profile_read(coordinator_factory):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    coord.note_endpoint_family_success("storm_guard")
    coord._endpoint_family_state("storm_guard").last_success_mono -= 90
    lock = runtime._profile_read_locks["storm_guard"]
    fetch = AsyncMock()
    async with lock:
        waiting = asyncio.create_task(
            runtime._async_prepare_edit_source("storm_guard", lock, fetch)
        )
        await asyncio.sleep(0)
        coord.note_endpoint_family_success("storm_guard")
    await waiting
    fetch.assert_not_awaited()


def test_throttled_background_reads_yield_to_site_recovery(
    coordinator_factory, monkeypatch
):
    from .test_grid_profile_restart import _activation_error

    coord = coordinator_factory()
    now = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: now)
    for family, delay in (
        ("inverter_parameter_telemetry", 1800),
        ("inverter_dashboard_inventory", 2100),
        ("battery_backup_history", 1200),
    ):
        coord.note_endpoint_family_failure(
            family, _activation_error(429, retry_after=delay)
        )
    assert not coord.endpoint_family_should_run("battery_status")
    now += 1201
    assert not coord.endpoint_family_should_run("battery_backup_history")
    assert not coord.endpoint_family_should_run("inverter_parameter_catalog")
    now += 600
    assert not coord.endpoint_family_should_run("inverter_parameter_telemetry")
    assert not coord.endpoint_family_should_run("inverter_dashboard_inventory")
    assert not coord.endpoint_family_should_run("battery_backup_history")
    for family in (
        "storm_alert",
        "system_events",
        "battery_settings",
        "battery_status",
        "battery_schedules",
    ):
        assert coord.endpoint_family_should_run(family)
    now += 300
    assert coord.endpoint_family_should_run("battery_backup_history")
    assert coord.endpoint_family_should_run("inverter_parameter_telemetry")


@pytest.mark.parametrize("status", ["active", "pending"])
def test_read_only_cfg_schedule_status(coordinator_factory, freezer, status):
    from custom_components.enphase_ev.sensor import (
        EnphaseBatteryCfgScheduleStatusSensor,
    )

    coord = coordinator_factory()
    coord._battery_has_encharge = True
    coord._battery_cfg_control_locked = True
    coord.last_update_success = True
    coord.parse_battery_schedules_payload({"cfg": {"scheduleStatus": status}})
    sensor = EnphaseBatteryCfgScheduleStatusSensor(coord)
    assert not coord.charge_from_grid_control_available
    assert not sensor.available
    coord.note_endpoint_family_success("battery_schedules")
    assert sensor.available and sensor.native_value == status
    assert coord.collect_site_metrics()["battery_cfg_schedule_status_sensor_available"]
    assert not coord.charge_from_grid_control_available
    coord.note_endpoint_family_failure("battery_schedules", TimeoutError())
    assert not sensor.available
    coord.note_endpoint_family_success("battery_schedules")
    freezer.tick(1801)
    assert not sensor.available


@pytest.fixture
def local_battery_site(coordinator_factory, monkeypatch):
    """One known battery with a replaceable gateway frame and a controlled clock."""
    from types import SimpleNamespace
    from homeassistant.util import dt as dt_util
    from custom_components.enphase_ev.local_battery_telemetry import (
        BatteryReading,
        GatewayBatteries,
        StoredEnergy,
    )

    coord = coordinator_factory()
    stamp = dt_util.utcnow()
    sample = GatewayBatteries(
        {"A": BatteryReading(stamp, 60, 14, 200)}, StoredEnergy(3, 1, stamp)
    )
    live = SimpleNamespace(
        has_local_power=True, snapshot=SimpleNamespace(gateway_batteries=sample)
    )
    clock = SimpleNamespace(now=time.monotonic())
    monkeypatch.setattr(time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(type(coord), "live_status_runtime", property(lambda self: live))
    monkeypatch.setattr(coord, "iter_battery_serials", lambda: ["A"])
    return coord, live, clock


@pytest.mark.parametrize("local", [False, True])
@pytest.mark.parametrize("profile", ["self-consumption", "ai_optimisation"])
@pytest.mark.asyncio
async def test_hour_of_idle_battery_reads(local_battery_site, local, profile):
    coord, live, clock = local_battery_site
    live.has_local_power = local
    runtime = coord.battery_runtime
    client = coord.client
    client.battery_status = AsyncMock(return_value={})
    client.battery_settings_details = AsyncMock(
        return_value={"data": {"batteryBackupPercentage": 20, "profile": profile}}
    )
    client.battery_backup_history = AsyncMock(return_value={"histories": []})
    calls = (
        client.battery_status,
        client.battery_settings_details,
        client.battery_backup_history,
    )
    for _ in range(60):
        if runtime.battery_status_refresh_due():
            await runtime.async_refresh_battery_status()
        if runtime.battery_settings_refresh_due():
            await runtime.async_refresh_battery_settings()
        if runtime.battery_backup_history_refresh_due():
            await runtime.async_refresh_battery_backup_history()
        clock.now += 60
    # v6.2.0 made twelve reads per family for this sixty-poll trace.
    assert tuple(call.await_count for call in calls) == (
        6 if local else 12,
        12 if profile == "ai_optimisation" else 6,
        4,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["startup", "family", "site", "reload"])
async def test_cloud_spacing_and_immediate_confirmation(
    coordinator_factory, monkeypatch, phase
):
    from unittest.mock import Mock

    from custom_components.enphase_ev import refresh_runner
    from custom_components.enphase_ev.api_client import common
    from .test_grid_profile_restart import _activation_error

    coord = coordinator_factory()
    runner = coord.refresh_runner
    assert not coord.pace_background_reads()
    if phase == "startup":
        coord.begin_warmup_tracking()
    elif phase == "site":
        from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

        async def confirm_background_poll(self):
            assert self.pace_background_reads("tariff")
            assert not self.endpoint_manual_bypass_active()
            assert not self.endpoint_family_should_run("battery_settings")

        coord.note_endpoint_family_success("battery_settings")
        monkeypatch.setattr(
            DataUpdateCoordinator, "async_request_refresh", confirm_background_poll
        )
        coord._schedule_backoff_timer(0)
        await asyncio.gather(*coord._backoff_refresh_tasks)
    else:
        coord.note_endpoint_family_failure("battery_status", _activation_error(429))
        assert coord.pace_background_reads()
        if phase == "reload":
            previous = coord.capture_reload_cooldowns()
            coord = coordinator_factory()
            coord.restore_reload_cooldowns(previous)
            runner = coord.refresh_runner
        health = coord._endpoint_family_state("battery_status")
        health.next_retry_mono = time.monotonic() - 1
        assert coord.endpoint_family_should_run("battery_status")
        coord.note_endpoint_family_success("battery_status")
    assert coord.pace_background_reads()
    entered = asyncio.Event()
    release = asyncio.Event()
    reads = []

    clock = Mock(return_value=100.0)
    monkeypatch.setattr(refresh_runner, "time", Mock(monotonic=clock))

    async def wait(delay):
        assert delay == 0.25
        entered.set()
        await release.wait()

    async def read(label):
        async with common._enlighten_read_request_guard(
            "GET", f"{common.BASE_URL}/pv/settings/example"
        ):
            reads.append(label)

    async def run(label, family):
        await runner.async_run_refresh_call(
            label, label, lambda: read(label), endpoint_family=family
        )

    monkeypatch.setattr(common, "asyncio", Mock(wraps=asyncio, sleep=wait))
    # Hold both optional slots so concurrent reads have to queue first.
    slots = asyncio.Semaphore(0)
    monkeypatch.setattr(common, "_get_enlighten_optional_read_semaphore", lambda: slots)
    first = asyncio.create_task(run("first", "system_events"))
    queued = asyncio.create_task(run("queued", "tariff"))
    await asyncio.sleep(0)
    assert not reads and not entered.is_set()
    slots.release()
    slots.release()
    await first
    try:
        await asyncio.wait_for(entered.wait(), 1)
        await run("power", "current_power")
        coord.control_updates.updates["system_profile", None] = ControlUpdate(
            "battery_profile", {}, time.monotonic()
        )
        assert coord.pace_background_reads("tariff")
        await asyncio.wait_for(run("confirmation", "battery_status"), 1)
        assert reads == ["first", "power", "confirmation"]
    finally:
        clock.return_value += 0.25
        release.set()
        await queued
    assert reads[-1] == "queued"
    coord.control_updates.updates.clear()
    coord._endpoint_manual_bypass_active = True
    assert not coord.pace_background_reads()


@pytest.mark.asyncio
async def test_local_status_yields_to_fallback_and_control(
    local_battery_site, monkeypatch
):
    from datetime import timedelta
    from custom_components.enphase_ev.local_battery_telemetry import BatteryReading
    from .test_grid_profile_restart import _activation_error

    coord, live, clock = local_battery_site
    runtime = coord.battery_runtime
    frame = live.snapshot
    members = frame.gateway_batteries.members
    stamp = members["A"].reported_at
    coord.client.battery_status = AsyncMock(return_value={})
    await runtime.async_refresh_battery_status()
    clock.now += 301
    assert not runtime.battery_status_refresh_due()
    coord._battery_aggregate_status = "warning"
    assert runtime.battery_status_refresh_due()
    coord._battery_aggregate_status = None
    with monkeypatch.context() as patch:
        patch.setattr(coord, "battery_storage", lambda serial: {"led_status": 7})
        assert runtime.battery_status_refresh_due()
    live.snapshot = None
    assert runtime.battery_status_refresh_due()
    live.snapshot = frame
    members["B"] = members["A"]
    assert runtime.battery_status_refresh_due()
    members.pop("B")
    members["A"] = BatteryReading(stamp, 60, 7, 200)
    assert runtime.battery_status_refresh_due()
    members["A"] = BatteryReading(stamp - timedelta(minutes=6), 60, 14, 200)
    assert runtime.battery_status_refresh_due()
    members["A"] = BatteryReading(stamp, 60, 14, 200)
    assert not runtime.battery_status_refresh_due()
    coord.control_updates.updates["system_profile", None] = ControlUpdate(
        "battery_profile", {}, clock.now
    )
    await runtime.async_refresh_battery_status()
    assert coord.client.battery_status.await_count == 2
    coord.control_updates.updates.clear()
    coord.note_endpoint_family_failure("battery_status", _activation_error(429))
    assert not runtime.battery_status_refresh_due()
    clock.now = coord.endpoint_family_next_retry_mono("battery_status")
    assert runtime.battery_status_refresh_due()


@pytest.mark.asyncio
async def test_idle_settings_yield_to_grid_control_and_ai(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory()
    runtime = coord.battery_runtime
    now = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: now)
    fetch = coord.client.battery_settings_details = AsyncMock(
        return_value={"data": {"profile": "self-consumption", "chargeFromGrid": False}}
    )
    await runtime.async_refresh_battery_settings()
    now += 301
    assert not runtime.battery_settings_refresh_due()
    with monkeypatch.context() as patch:
        patch.setattr(
            type(runtime), "ai_grid_controls_managed", property(lambda self: True)
        )
        assert runtime.battery_settings_refresh_due()
    coord.control_updates.updates["charge_from_grid", None] = ControlUpdate(
        "battery_settings", {}, now
    )
    assert runtime.battery_settings_refresh_due()
    await runtime.async_refresh_battery_settings()
    assert fetch.await_count == 2
