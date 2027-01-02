"""Outage, recovery and frozen source regressions."""

import asyncio
import time
from datetime import timedelta
from types import SimpleNamespace
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from homeassistant.util import dt as dt_util

from custom_components.enphase_ev.api_models import (
    LiveChargerPower,
    LivePowerSample,
    LiveStatusFrame,
)
from custom_components.enphase_ev.binary_sensor import (
    SiteActiveSystemEventsBinarySensor,
)
from custom_components.enphase_ev.cloud_incident import stale_sources
from custom_components.enphase_ev.const import (
    EVSE_LAST_REPORT_FALLBACK,
    EVSE_OBSERVED_IDLE,
    EVSE_RESTORED_POWER_UNTIL,
    EVSE_STATUS_VALID_UNTIL,
    OPT_DEGRADED_SERVICE_REPAIR_ISSUES,
)
from custom_components.enphase_ev.live_status import LIVE_STATUS_FIELDS
from custom_components.enphase_ev.refresh_plan import build_followup_plan
from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData
from custom_components.enphase_ev.sensor import EnphaseSiteServiceStatusSensor
from custom_components.enphase_ev.sensor_site_energy import (
    EnphaseDirectionalBatteryEnergySensor,
)

from .random_ids import RANDOM_SERIAL, RANDOM_SERIAL_ALT
from .test_grid_profile_restart import _activation_error
from .test_standalone_evse_live_power import _confirm_standalone


async def test_correlated_outage_recovery(
    coordinator_factory, monkeypatch, mock_issue_registry
):
    coord = coordinator_factory(serials=[])
    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    coord.config_entry = SimpleNamespace(
        options={OPT_DEGRADED_SERVICE_REPAIR_ISSUES: True}, entry_id="test"
    )
    monkeypatch.setattr(coord, "_async_update_data_impl", AsyncMock(return_value={}))
    observe = coord.async_refresh

    def status():
        return EnphaseSiteServiceStatusSensor(coord)

    families = [
        "battery_settings",
        "battery_status",
        "system_events",
        "grid_mode_status",
    ]
    for family in families[:-1]:
        coord.note_endpoint_family_failure(family, _activation_error(503))
    await observe()
    assert status().native_value == "degraded"
    coord.note_endpoint_family_failure(families[-1], TimeoutError())
    await observe()
    sensor = status()
    assert sensor.native_value == "outage"
    assert sensor.icon == "mdi:cloud-off-outline"
    attrs = sensor.extra_state_attributes
    assert attrs["outage_started_utc"] == now.isoformat()
    assert attrs["next_retry_utc"] == min(attrs["retry_schedule"].values())
    mock_issue_registry.deleted.clear()
    now += timedelta(minutes=16)
    await observe()
    await observe()
    assert (
        len(
            [
                i
                for i in mock_issue_registry.created
                if i[2]["translation_key"] == "cloud_outage"
            ]
        )
        == 1
    )
    for family in families:
        coord.note_endpoint_family_failure(
            family, _activation_error(429, retry_after=120)
        )
    await observe()
    assert status().native_value == "outage"
    assert not any(i[1] == "cloud_outage_test" for i in mock_issue_registry.deleted)
    coord.note_endpoint_family_success("system_events")
    await observe()
    assert status().native_value == "recovering"
    assert status().icon == "mdi:cloud-sync"
    await observe()
    assert status().native_value == "recovering"
    for family in families:
        coord.note_endpoint_family_success(family)
    await observe()
    assert status().native_value == "ok"
    assert any(i[1] == "cloud_outage_test" for i in mock_issue_registry.deleted)


@pytest.mark.parametrize(("active", "minutes"), [(False, 75), (True, 30), (None, 30)])
async def test_charger_service_status_expiry(
    coordinator_factory, monkeypatch, active, minutes
):
    coord = coordinator_factory()
    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    stamp = now - timedelta(minutes=minutes)
    row = {"actual_charging": active, "last_reported_at": stamp + timedelta(seconds=1)}
    coord.observe_cloud_incident({"EVSE": row})
    assert EnphaseSiteServiceStatusSensor(coord).native_value == "ok"

    row["last_reported_at"] = stamp
    coord.observe_cloud_incident({"EVSE": row})
    status = EnphaseSiteServiceStatusSensor(coord)
    assert status.native_value == "degraded"
    assert status.extra_state_attributes["stale_sources"] == {
        "charger": stamp.isoformat()
    }


async def test_idle_charger_does_not_mask_stale_active_charger(coordinator_factory):
    coord = coordinator_factory()
    now = dt_util.utcnow()
    active_stamp = now - timedelta(minutes=35)
    data = {
        "idle": {
            "actual_charging": False,
            "last_reported_at": now - timedelta(hours=1),
        },
        "active": {"actual_charging": True, "last_reported_at": active_stamp},
    }
    assert stale_sources(coord, now, data) == {"charger": active_stamp.isoformat()}
    data["active"]["actual_charging"] = False
    assert stale_sources(coord, now, data) == {}


async def test_frozen_sources_and_mqtt(coordinator_factory, monkeypatch, hass):
    now = dt_util.utcnow()
    old = now - timedelta(hours=2)
    coord = coordinator_factory(data={"EVSE": {"last_reported_at": old.isoformat()}})
    coord._battery_status_payload = {"storages": [{"last_report": old.isoformat()}]}
    coord.energy._record_site_energy_source(old, "initial")
    coord.energy._record_site_energy_source(old, "unchanged")
    coord.current_power_runtime.replace_snapshot(sample_utc=old, w=0.0)
    coord.gateway_inventory_summary = lambda: {"latest_reported": old}
    coord.microinverter_inventory_summary = lambda: {"latest_reported": old}
    hass.states.async_set("sun.sun", "above_horizon")
    later = now + timedelta(hours=1)
    assert set(stale_sources(coord, later, coord.data)) == {
        "site_energy",
        "battery",
        "charger",
        "current_power",
        "gateway",
        "microinverters",
    }
    monkeypatch.setattr(type(coord), "mqtt_power_readings_available", True)
    assert "current_power" not in stale_sources(coord, later, coord.data)
    coord.include_inverters = False
    assert "microinverters" not in stale_sources(coord, later, coord.data)
    hass.states.async_set("sun.sun", "below_horizon")
    coord.observe_cloud_incident(coord.data)
    sensor = EnphaseSiteServiceStatusSensor(coord)
    assert sensor.native_value == "degraded"
    assert (
        sensor.extra_state_attributes["stale_sources"]["site_energy"] == old.isoformat()
    )
    coord.energy._record_site_energy_source(now, "advanced")
    assert "site_energy" not in stale_sources(coord, now, coord.data)


async def test_failed_event_read_grace_and_early_retry(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory()
    sensor = SiteActiveSystemEventsBinarySensor(coord)
    runtime = coord.system_events_runtime
    await runtime.async_refresh()
    assert sensor.is_on is False
    timeout = asyncio.timeout

    def expire(seconds):
        assert seconds == 8
        return timeout(0)

    monkeypatch.setattr(asyncio, "timeout", expire)
    await coord.refresh_runner.async_run_refresh_call(
        "system_events_s",
        "system events",
        asyncio.Event().wait,
        endpoint_family="system_events",
    )
    health = coord._endpoint_family_state("system_events")
    assert health.next_retry_utc == health.last_failure_utc + timedelta(seconds=30)
    assert not runtime.refresh_due()
    assert sensor.is_on is False
    assert sensor.extra_state_attributes["using_cached_data"]
    success = runtime.last_success_utc
    assert sensor.extra_state_attributes["last_success_utc"] == success.isoformat()
    now = success + timedelta(minutes=20) - timedelta(seconds=1)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    assert sensor.is_on is False
    cached = coord._build_integration_snapshot({})
    now += timedelta(seconds=1)
    assert sensor.is_on is None
    assert coord._build_integration_snapshot({}).features != cached.features
    coord.note_endpoint_family_failure("system_events", TimeoutError())
    assert health.next_retry_utc > now + timedelta(seconds=30)
    assert sensor.is_on is None
    monkeypatch.setattr(type(runtime), "problem_active", True)
    assert sensor.is_on is True


async def test_system_events_retry_after_longest_routine_poll(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory()
    sensor = SiteActiveSystemEventsBinarySensor(coord)
    runtime = coord.system_events_runtime
    start = dt_util.utcnow()
    base = time.monotonic()
    elapsed = 0
    monkeypatch.setattr(
        "custom_components.enphase_ev.coordinator.time",
        SimpleNamespace(monotonic=lambda: base + elapsed),
    )
    monkeypatch.setattr(
        "custom_components.enphase_ev.coordinator.random",
        SimpleNamespace(uniform=lambda low, high: high),
    )
    monkeypatch.setattr(dt_util, "utcnow", lambda: start + timedelta(seconds=elapsed))
    coord.client.system_dashboard_events.side_effect = [
        {"events": []},
        TimeoutError(),
        {"events": []},
    ]
    await runtime.async_refresh()
    assert sensor.is_on is False
    elapsed = 989
    assert not runtime.refresh_due()
    elapsed = 990
    await coord.refresh_runner.async_run_refresh_call(
        "system_events_s",
        "system events",
        runtime.async_refresh,
        endpoint_family="system_events",
    )
    assert sensor.is_on is False
    assert sensor.extra_state_attributes["using_cached_data"]
    assert runtime.last_success_utc == start
    elapsed += 29
    assert not runtime.refresh_due()
    elapsed += 1
    await runtime.async_refresh()
    assert sensor.is_on is False
    assert not sensor.extra_state_attributes["using_cached_data"]
    assert runtime.last_success_utc == start + timedelta(minutes=17)


async def test_system_events_grace_requires_recent_success_and_transient_error(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory()
    sensor = SiteActiveSystemEventsBinarySensor(coord)
    runtime = coord.system_events_runtime
    start = dt_util.utcnow()
    # Keep (base + 30) + 1800 and base + 1830 identical at the retry boundary.
    base = 1000.0
    elapsed = 0
    clock = SimpleNamespace(monotonic=lambda: base + elapsed)
    monkeypatch.setattr("custom_components.enphase_ev.coordinator.time", clock)
    monkeypatch.setattr(dt_util, "utcnow", lambda: start + timedelta(seconds=elapsed))
    coord.note_endpoint_family_failure("system_events", TimeoutError())
    assert not sensor.available
    assert sensor.is_on is None
    elapsed = 29
    await runtime.async_refresh()
    assert not sensor.available
    elapsed = 30
    await runtime.async_refresh()
    assert sensor.available
    coord.note_endpoint_family_failure("system_events", _activation_error(503))
    assert sensor.is_on is False
    coord.note_endpoint_family_failure(
        "system_events", _activation_error(429, retry_after=1800)
    )
    elapsed += 1799
    await runtime.async_refresh()
    assert sensor.is_on is None
    assert sensor.extra_state_attributes["using_cached_data"]
    elapsed += 1
    await runtime.async_refresh()
    assert sensor.is_on is False
    coord.note_endpoint_family_failure("system_events", _activation_error(422))
    assert sensor.is_on is None
    elapsed += 3600
    await runtime.async_refresh()
    assert sensor.is_on is False
    assert not sensor.extra_state_attributes["using_cached_data"]


async def test_system_events_http_timeout_expires_without_affecting_history(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory()
    runtime = coord.system_events_runtime
    sensor = SiteActiveSystemEventsBinarySensor(coord)
    await runtime.async_refresh()
    success = runtime.last_success_utc
    timeout = _activation_error(408, retry_after=1200)
    assert not coord.note_endpoint_family_failure("system_event_history", timeout)
    assert not coord.endpoint_family_has_failures("system_event_history")
    await coord.refresh_runner.async_run_refresh_call(
        "system_events_s",
        "system events",
        AsyncMock(side_effect=timeout),
        endpoint_family="system_events",
    )
    assert sensor.extra_state_attributes["using_cached_data"]
    assert sensor.is_on is False
    assert (
        coord.endpoint_family_next_retry_mono("system_events") > time.monotonic() + 1190
    )
    monkeypatch.setattr(dt_util, "utcnow", lambda: success + timedelta(minutes=20))
    assert sensor.is_on is None


async def test_event_cache_flag_publishes_even_when_problem_rows_match(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory(serials=["EVSE"])
    runtime = coord.system_events_runtime
    base = time.monotonic()
    elapsed = 0
    monkeypatch.setattr(
        "custom_components.enphase_ev.coordinator.time",
        SimpleNamespace(monotonic=lambda: base + elapsed),
    )
    event = {"id": "fault", "severity": "critical"}
    coord.client.system_dashboard_events.side_effect = [
        {"events": [event]},
        {"events": [{"id": "fault"}]},
        {"events": [event]},
    ]
    snapshots = []
    for _ in range(3):
        await runtime.async_refresh()
        snapshots.append(coord._build_integration_snapshot({}).features.system_events)
        elapsed = coord.endpoint_family_next_retry_mono("system_events") - base + 1
    fresh, cached, restored = snapshots
    assert fresh == restored
    assert fresh["problem_state"] is True
    assert fresh["using_cached_data"] is False
    assert cached == {**fresh, "using_cached_data": True}


async def test_retry_budget_and_provider_deadline(coordinator_factory, monkeypatch):
    coord = coordinator_factory()
    families = ["battery_settings", "battery_schedules", "battery_status"]
    for family in families:
        monkeypatch.setattr(
            coord.battery_runtime, f"{family}_refresh_due", lambda: True
        )
        coord.note_endpoint_family_failure(family, TimeoutError())
        coord._endpoint_family_state(family).next_retry_mono = 0
    coord.cloud_incident = replace(coord.cloud_incident, phase="recovering")

    def planned():
        return [
            t.endpoint_family
            for stage in build_followup_plan(coord).stages
            for t in (*stage.parallel_tasks, *stage.ordered_tasks)
            if t.endpoint_family in families
        ]

    assert planned() == families
    for family in families:
        coord.note_endpoint_family_failure(family, TimeoutError())
        coord._endpoint_family_state(family).next_retry_mono = 0
    assert planned() == families[:2]
    coord.note_endpoint_family_success(families[0])
    assert planned() == families
    health = coord._endpoint_family_state("activation_grid_profile")
    health.support_state = "suppressed"
    for _ in range(8):
        coord.note_endpoint_family_failure(
            "activation_grid_profile", _activation_error(503)
        )
    assert health.support_state == "unknown"
    assert (health.next_retry_utc - dt_util.utcnow()).total_seconds() <= 900
    coord.note_endpoint_family_failure(
        "activation_grid_profile", _activation_error(503, retry_after=7200)
    )
    assert (health.next_retry_utc - dt_util.utcnow()).total_seconds() > 7190


async def test_directional_total_hold(coordinator_factory, monkeypatch):
    coord = coordinator_factory()
    coord.last_update_success = True
    monkeypatch.setattr(
        "custom_components.enphase_ev.sensor_site_energy.site_battery_device_available",
        lambda _: True,
    )
    sensor = EnphaseDirectionalBatteryEnergySensor(coord, "battery_grid")
    with monkeypatch.context() as patch:
        patch.setattr(
            "custom_components.enphase_ev.sensor_site_energy.site_battery_device_available",
            lambda _: False,
        )
        assert not sensor.available
    old = dt_util.utcnow() - timedelta(hours=1)
    coord.energy._record_site_energy_source(old, "initial")
    assert not sensor.available and sensor.native_value is None
    assert "using_stale" not in sensor.extra_state_attributes
    assert "last_verified_utc" not in sensor.extra_state_attributes
    coord.energy.site_energy["battery_grid"] = {
        "last_report_date": old,
        "value_kwh": 1.25,
    }
    sensor._process_energy_report()
    assert not sensor.available and sensor.native_value == 1.25
    coord.energy.site_energy["battery_grid"][
        "last_report_date"
    ] = dt_util.utcnow() + timedelta(hours=1)
    assert not sensor.available
    coord.energy.site_energy.clear()
    assert not sensor.available and sensor.native_value == 1.25
    assert sensor.extra_state_attributes["using_stale"]
    coord.energy._record_site_energy_source(dt_util.utcnow(), "advanced")
    assert not sensor.available and sensor.native_value == 1.25
    assert sensor.extra_state_attributes["using_stale"]
    coord.energy._note_service_unavailable(TimeoutError())
    assert not sensor.available and sensor.native_value == 1.25
    assert sensor.extra_state_attributes["using_stale"]


async def test_independent_sources_and_stale_settings(coordinator_factory):
    from custom_components.enphase_ev.sensor import EnphaseSystemProfileStatusSensor

    coord = coordinator_factory()
    coord.last_update_success = False
    coord.evse_status_health.available = False
    coord.energy._service_available = False
    coord.energy._service_backoff_ends_utc = dt_util.utcnow() + timedelta(minutes=5)
    coord.note_endpoint_family_failure("battery_settings", TimeoutError())
    coord.observe_cloud_incident(coord.data)
    sensor = EnphaseSiteServiceStatusSensor(coord)
    assert sensor.available and sensor.native_value == "outage"
    assert "site_energy" in sensor.extra_state_attributes["retry_schedule"]
    assert "cloud" in sensor.extra_state_attributes["degraded_services"]
    profile = EnphaseSystemProfileStatusSensor(coord)
    assert profile.extra_state_attributes["settings_last_success_utc"] is None
    coord.note_endpoint_family_success("battery_settings")
    assert "settings_stale" not in profile.extra_state_attributes
    coord.note_endpoint_family_failure("battery_settings", TimeoutError())
    assert profile.extra_state_attributes["settings_stale"]
    assert profile.extra_state_attributes["settings_last_success_utc"]


async def test_cache_hits_never_log_recovery(coordinator_factory, caplog):
    coord = coordinator_factory()
    family = "battery_settings"
    with caplog.at_level("INFO"):
        coord.note_endpoint_family_success(family)
        coord.note_endpoint_family_success(family)
        assert "battery_settings recovered" not in caplog.text
        coord.note_endpoint_family_failure(family, TimeoutError())
        coord._endpoint_family_state(family).next_retry_mono = 0
        assert coord.endpoint_family_should_run(family)
        coord.note_endpoint_family_failure(family, TimeoutError())
        assert caplog.text.count("battery_settings entered cooldown") == 1
        coord.note_endpoint_family_success(family)
        assert caplog.text.count("battery_settings recovered") == 1


async def test_partial_inventory_and_new_charger_rows(coordinator_factory, monkeypatch):
    from homeassistant.helpers.update_coordinator import UpdateFailed
    from dataclasses import FrozenInstanceError

    coord = coordinator_factory(serials=["EVSE"])
    now = dt_util.utcnow()
    old = now - timedelta(hours=2)
    coord.gateway_inventory_summary = lambda: (_ for _ in ()).throw(ValueError())
    coord.energy._record_site_energy_source(old, "initial")
    monkeypatch.setattr(
        coord,
        "_async_update_data_impl",
        AsyncMock(
            side_effect=[
                {"EVSE": {"last_reported_at": old.isoformat()}},
                {"EVSE": {"last_reported_at": now.isoformat()}},
                UpdateFailed("cloud temporarily unavailable"),
            ]
        ),
    )
    await coord.async_refresh()
    original = coord.cloud_incident
    assert dict(original.stale) == {
        "charger": old.isoformat(),
        "site_energy": old.isoformat(),
    }
    with pytest.raises(FrozenInstanceError):
        original.phase = "outage"
    await coord.async_refresh()
    assert "charger" not in dict(coord.cloud_incident.stale)
    assert "charger" in dict(original.stale)
    await coord.async_refresh()
    assert not coord.last_update_success
    assert (
        "cloud"
        in EnphaseSiteServiceStatusSensor(coord).extra_state_attributes[
            "degraded_services"
        ]
    )


async def test_idle_fallback_does_not_block_recovery(coordinator_factory, monkeypatch):
    coord = coordinator_factory()
    coord.note_endpoint_family_failure(
        "activation_grid_profile", _activation_error(503)
    )
    coord.note_endpoint_family_failure(
        "inverter_parameter_telemetry", _activation_error(429)
    )
    coord.note_endpoint_family_failure("battery_status", TimeoutError())
    coord.observe_cloud_incident(coord.data)
    assert EnphaseSiteServiceStatusSensor(coord).native_value == "degraded"
    for family in ("system_events", "current_power"):
        coord.note_endpoint_family_failure(family, TimeoutError())
    coord.observe_cloud_incident(coord.data)
    assert coord.cloud_incident.phase == "outage"
    monkeypatch.setattr(type(coord), "mqtt_power_readings_available", True)
    for family in ("system_events", "battery_status"):
        coord.note_endpoint_family_success(family)
    coord.observe_cloud_incident(coord.data)
    assert coord.cloud_incident.phase == "recovering"
    coord.observe_cloud_incident(coord.data)
    assert EnphaseSiteServiceStatusSensor(coord).native_value == "ok"


async def test_gateway_inventory_refresh_prevents_false_degradation(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory(serials=[])
    runtime = coord.inventory_runtime
    start = dt_util.utcnow().replace(microsecond=0)
    base = time.monotonic()
    elapsed = 0
    clock = SimpleNamespace(monotonic=lambda: base + elapsed)
    monkeypatch.setattr("custom_components.enphase_ev.coordinator.time", clock)
    monkeypatch.setattr("custom_components.enphase_ev.inventory_runtime.time", clock)
    monkeypatch.setattr(dt_util, "utcnow", lambda: start + timedelta(seconds=elapsed))

    def inventory(stamp):
        gateway = {
            "serial_number": "GW1",
            "status": "normal",
            "last_report": stamp.isoformat(),
        }
        return {"result": [{"type": "envoy", "devices": [gateway]}]}

    recent = start + timedelta(minutes=29)
    coord.client.devices_inventory = AsyncMock(
        side_effect=[
            inventory(start),
            inventory(start),
            inventory(recent),
            inventory(recent),
        ]
    )
    coord.client.phase_map_multiple_envoy = None

    async def poll():
        if runtime.devices_inventory_refresh_due():
            await runtime._async_refresh_devices_inventory()
        coord.observe_cloud_incident({})
        return EnphaseSiteServiceStatusSensor(coord)

    await poll()
    assert coord.gateway_inventory_summary()["latest_reported"] == start
    elapsed = 599
    await poll()
    assert coord.client.devices_inventory.await_count == 1
    elapsed = 600
    await poll()
    assert coord.client.devices_inventory.await_count == 2
    elapsed = 1800
    sensor = await poll()
    assert sensor.native_value == "ok"
    assert coord.gateway_inventory_summary()["latest_reported"] == recent
    elapsed = 3540
    sensor = await poll()
    assert coord.client.devices_inventory.await_count == 4
    assert sensor.native_value == "degraded"
    assert (
        sensor.extra_state_attributes["stale_sources"]["gateway"] == recent.isoformat()
    )
    coord.note_endpoint_family_failure(
        "inventory_topology", _activation_error(429, retry_after=1200)
    )
    elapsed += 601
    await poll()
    assert coord.client.devices_inventory.await_count == 4


def _inverter_clock_site(coordinator_factory, hass, monkeypatch):
    coord = coordinator_factory(serials=[])
    coord.include_inverters = True
    hass.states.async_set("sun.sun", "above_horizon")
    stamp = dt_util.utcnow().replace(microsecond=0) + timedelta(seconds=1)
    monkeypatch.setattr(dt_util, "utcnow", lambda: stamp)
    coord.client.inverters_inventory = AsyncMock(
        return_value={
            "inverters": [{"serial_number": "INV-A", "last_report": stamp.isoformat()}]
        }
    )
    coord.client.inverter_status = AsyncMock(return_value={})
    coord.client.system_dashboard_envoy_inverters = None
    coord.client.system_dashboard_master_data = AsyncMock(
        return_value={"parameters": [{"id": "power"}]}
    )
    return coord, stamp


@pytest.mark.parametrize("report_age", [332, 1790])
async def test_inventory_only_inverter_clock_matches_cache(
    coordinator_factory, hass, monkeypatch, site_retry_clock, report_age
):
    """A healthy cached report must not reproduce discussion #1156."""
    coord, stamp = _inverter_clock_site(coordinator_factory, hass, monkeypatch)
    acquired = stamp + timedelta(seconds=report_age)
    monkeypatch.setattr(dt_util, "utcnow", lambda: acquired)

    async def delayed_power(*args, **kwargs):
        # Telemetry may finish after the inventory report crosses 30 minutes.
        finished = dt_util.utcnow() + timedelta(seconds=12)
        monkeypatch.setattr(dt_util, "utcnow", lambda: finished)
        return {"intervals": [{"serial_number": "INV-A", "value": 42}]}

    coord.client.system_dashboard_parameter_view = AsyncMock(side_effect=delayed_power)
    await coord.inventory_runtime._async_refresh_inverters()
    assert coord.microinverter_inventory_summary()["latest_reported"] == stamp
    assert coord.inventory_runtime.inventory_only_report_received_utc == acquired
    later = stamp + timedelta(hours=1, minutes=1, seconds=19)
    monkeypatch.setattr(dt_util, "utcnow", lambda: later)
    coord.observe_cloud_incident(coord.data)
    status = EnphaseSiteServiceStatusSensor(coord)
    assert status.native_value == "ok"
    assert "microinverters" not in status.extra_state_attributes["stale_sources"]
    expiry = max(
        stamp + timedelta(hours=6, minutes=30),
        acquired + timedelta(hours=6, seconds=12),
    )
    assert "microinverters" not in stale_sources(
        coord, expiry - timedelta(seconds=1), coord.data
    )
    assert (
        stale_sources(coord, expiry, coord.data)["microinverters"] == stamp.isoformat()
    )
    # A new successful inventory that still has the old clock cannot renew it.
    coord.client.inverters_inventory.assert_awaited_once()
    site_retry_clock.value += 21601
    await coord.inventory_runtime._async_refresh_inverters()
    assert coord.client.inverters_inventory.await_count == 2
    coord.observe_cloud_incident(coord.data)
    status = EnphaseSiteServiceStatusSensor(coord)
    assert status.native_value == "degraded"
    assert (
        status.extra_state_attributes["stale_sources"]["microinverters"]
        == stamp.isoformat()
    )


async def test_timestamped_inverter_power_keeps_normal_expiry(
    coordinator_factory, hass, monkeypatch
):
    coord, stamp = _inverter_clock_site(coordinator_factory, hass, monkeypatch)
    coord.client.system_dashboard_parameter_view = AsyncMock(
        return_value={
            "intervals": [
                {"serial_number": "INV-A", "value": 0, "timestamp": stamp.isoformat()}
            ]
        }
    )
    await coord.inventory_runtime._async_refresh_inverters()
    assert coord.inventory_runtime.inventory_only_report_received_utc is None
    assert (
        stale_sources(coord, stamp + timedelta(minutes=30), coord.data)[
            "microinverters"
        ]
        == stamp.isoformat()
    )


def _confirm_charger_only_site(coord):
    _confirm_standalone(coord)
    coord.inventory_runtime._gateway_inventory_verified_until = time.monotonic() + 600
    coord.inventory_runtime._charger_only_inventory = True
    state = coord.battery_runtime.battery_state
    state._battery_site_settings_cache_until = time.monotonic() + 600
    state._battery_site_settings_payload = {
        "data": {"hasEncharge": False, "hasAcb": False}
    }
    coord.battery_runtime.parse_battery_site_settings_payload(
        state._battery_site_settings_payload
    )


def _idle_row(now):
    return {
        "actual_charging": False,
        EVSE_OBSERVED_IDLE: True,
        EVSE_STATUS_VALID_UNTIL: now + timedelta(minutes=1),
        "last_reported_at": now,
    }


@pytest.fixture
def standalone_energy(coordinator_factory):
    """A charger-only site whose energy clock follows the last idle report."""
    coord = coordinator_factory()
    _confirm_charger_only_site(coord)
    now = dt_util.utcnow()
    row = _idle_row(now)

    def stale(minutes, rows=None):
        coord.energy._site_energy_source_timestamp = now - timedelta(minutes=minutes)
        return "site_energy" in stale_sources(
            coord, now, rows if rows is not None else {RANDOM_SERIAL: row}
        )

    return coord, row, stale


def test_standalone_site_energy_follows_idle_reports(standalone_energy):
    coord, row, stale = standalone_energy
    assert not stale(31)
    coord._devices_inventory_ready = True
    coord._type_device_buckets = {
        "iqevse": {"count": 1, "devices": [{"serial": RANDOM_SERIAL}]}
    }
    assert not stale(75 - 1 / 60)
    assert stale(75)
    # An active session reports every few minutes.
    row["actual_charging"] = True
    assert stale(31)
    row["session_start"] = (dt_util.utcnow() - timedelta(minutes=29)).timestamp()
    assert stale(59)
    assert stale(30)
    assert not stale(30 - 1 / 60)
    assert stale(75)
    row["session_start"] = (dt_util.utcnow() - timedelta(minutes=31)).timestamp()
    assert stale(31)
    assert not stale(29)
    row["actual_charging"] = False
    assert not stale(30)
    row["actual_charging"] = None
    assert stale(31)
    assert "site_energy" in stale_sources(coord, dt_util.utcnow(), {})


@pytest.mark.parametrize(
    "case",
    [
        "gateway",
        "extra_charger",
        "generator",
        "heatpump",
        "empty_evse",
        "failed_energy",
        "missing_deadline",
        "phase_map",
        "unconfirmed_refresh",
        "renewal_error",
        "settings_expired",
        "settings_failure",
        "missing_flags",
        "unknown_battery",
        "controller",
        "grid_battery",
        "missing_serials",
        "unknown",
        "expired",
        "failed",
        "unverified",
        "status",
        "reload",
        "envoy",
        "encharge",
        "storage_flag",
        "acb_flag",
        "microinverter",
    ],
)
def test_site_energy_keeps_normal_limit_with_other_meters(standalone_energy, case):
    coord, _, stale = standalone_energy
    inventory = coord.inventory_runtime
    assert not stale(31)
    state = coord.battery_runtime.battery_state
    if case == "extra_charger":
        coord._devices_inventory_ready = True
        coord._type_device_buckets = {
            "iqevse": {"count": 1, "devices": [{"serial": RANDOM_SERIAL_ALT}]}
        }
    elif case == "empty_evse":
        inventory._explicit_empty_evse_inventory = True
    elif case == "failed_energy":
        coord.energy._note_service_unavailable(TimeoutError(), transient=True)
    elif case == "missing_deadline":
        inventory._gateway_inventory_verified_until = None
    elif case == "phase_map":
        inventory._gateway_phase_map = {"GW": {}}
    elif case == "unconfirmed_refresh":
        inventory._charger_only_inventory = inventory._dashboard_confirms_charger_only(
            {"result": [{"type": "iqevse", "devices": []}]}
        )
    elif case == "renewal_error":
        inventory._fail_gateway_renewal()
    elif case == "settings_expired":
        state._battery_site_settings_cache_until = time.monotonic() - 1
    elif case == "settings_failure":
        coord.note_endpoint_family_failure("battery_site_settings", TimeoutError())
    elif case == "missing_flags":
        state._battery_site_settings_payload = {"data": {"hasAcb": False}}
    elif case == "unknown_battery":
        state._battery_has_acb = None
    elif case == "controller":
        state._battery_has_enpower = True
    elif case == "grid_battery":
        coord.battery_runtime.parse_grid_outage_context_payload({"has_battery": True})
    elif case == "missing_serials":
        coord._status_charger_data_serials = None
    elif case == "gateway":
        inventory._gateway_inventory_empty = False
    elif case == "unknown":
        inventory._gateway_inventory_observed = False
        inventory._dashboard_inventory_observed = True
    elif case == "expired":
        inventory._gateway_inventory_verified_until = time.monotonic() - 1000
    elif case == "failed":
        inventory._gateway_inventory_verified_until = time.monotonic() - 1
        assert not stale(31)
        coord.note_endpoint_family_failure("inventory_topology", TimeoutError())
    elif case == "unverified":
        inventory._unverified_gateway_serials = {"GW"}
    elif case == "status":
        coord._status_charger_data_authoritative = False
    elif case == "reload":
        coord._reload_core_pending = True
    elif case == "storage_flag":
        coord.battery_runtime.battery_state._battery_has_encharge = True
    elif case == "acb_flag":
        coord.battery_runtime.battery_state._battery_has_acb = True
    else:
        coord._type_device_buckets = {case: {"count": 1, "devices": [{"name": case}]}}
    assert not stale(30 - 1 / 60)
    assert stale(30)


def test_idle_energy_requires_all_current_chargers(standalone_energy):
    coord, row, stale = standalone_energy
    coord._status_charger_data_serials = [RANDOM_SERIAL, RANDOM_SERIAL_ALT]
    assert stale(30)
    second = row.copy()
    rows = {RANDOM_SERIAL: row, RANDOM_SERIAL_ALT: second}
    assert not stale(30, rows)
    for key, value in (
        ("actual_charging", True),
        ("charging", True),
        ("mqtt_charging", True),
        (EVSE_OBSERVED_IDLE, None),
        (EVSE_LAST_REPORT_FALLBACK, True),
        (EVSE_RESTORED_POWER_UNTIL, row[EVSE_STATUS_VALID_UNTIL]),
        (EVSE_STATUS_VALID_UNTIL, None),
        (EVSE_STATUS_VALID_UNTIL, row["last_reported_at"]),
        ("last_reported_at", None),
        ("last_reported_at", row["last_reported_at"] - timedelta(minutes=75)),
        ("last_reported_at", row["last_reported_at"] + timedelta(seconds=1)),
    ):
        second.clear()
        second.update(row)
        second[key] = value
        assert stale(30, rows), key
    second.clear()
    second.update(row)
    assert not stale(30, rows)
    coord._status_charger_data_serials = [RANDOM_SERIAL]
    assert stale(30, rows)


@pytest.mark.parametrize("live", [False, True])
async def test_standalone_hourly_reports_keep_service_status_ok(
    config_entry, coordinator_factory, monkeypatch, live
):
    """Replay hourly idle reports that the energy response follows minutes later."""
    coord = coordinator_factory()
    _confirm_charger_only_site(coord)
    start = now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    coord.config_entry = config_entry
    config_entry.runtime_data = EnphaseRuntimeData(coord)
    config_entry.runtime_data.live_status._live_power_active = live
    assert coord.live_status_runtime.live_power_active is live

    def status():
        return EnphaseSiteServiceStatusSensor(coord)

    for minute in range(0, 240, 5):
        now = start + timedelta(minutes=minute)
        report = start + timedelta(minutes=minute // 60 * 60)
        energy = start + timedelta(minutes=max(0, minute - 5) // 60 * 60)
        progress = coord.energy._site_energy_source_progress(
            energy, coord.energy.source_timestamp
        )
        coord.energy._record_site_energy_source(energy, progress)
        coord.observe_cloud_incident(
            {RANDOM_SERIAL: {**_idle_row(now), "last_reported_at": report}}
        )
        assert status().native_value == "ok", minute
    # The clock stops: the real failure is still reported.
    now = energy + timedelta(minutes=75)
    coord.observe_cloud_incident({RANDOM_SERIAL: _idle_row(now)})
    assert status().native_value == "degraded"
    assert set(status().extra_state_attributes["stale_sources"]) == {"site_energy"}
    # Failed energy requests degrade the status without waiting for the clock.
    coord.energy._record_site_energy_source(now, "advanced")
    coord.energy._note_service_unavailable(TimeoutError(), transient=True)
    coord.observe_cloud_incident({RANDOM_SERIAL: _idle_row(now)})
    assert status().native_value == "degraded"


async def test_site_energy_uses_published_idle_evidence(coordinator_factory):
    """Use actual coordinator rows, including a status without charging evidence."""
    client = SimpleNamespace(
        site_bootstrap=AsyncMock(return_value={}),
        system_dashboard_summary=AsyncMock(return_value={}),
        devices_inventory=AsyncMock(
            return_value={"result": [{"type": "envoy", "devices": []}]}
        ),
        battery_site_settings=AsyncMock(
            return_value={"data": {"hasEncharge": False, "hasAcb": False}}
        ),
        status=AsyncMock(),
    )
    coord = coordinator_factory(client=client)
    coord._type_device_buckets = {}
    coord._devices_inventory_ready = False
    await coord.inventory_runtime._async_refresh_devices_inventory()
    await coord._async_refresh_battery_site_settings()
    coord.summary.async_fetch = AsyncMock(return_value=[])
    coord.energy._async_refresh_site_energy = AsyncMock()
    stamp = dt_util.utcnow() - timedelta(minutes=45)
    coord.energy._record_site_energy_source(stamp, "initial")
    for charging, stale in [(False, False), (True, True), (None, True), (False, False)]:
        row = {"sn": RANDOM_SERIAL, "lastReportedAt": dt_util.utcnow().isoformat()}
        if charging is not None:
            row["charging"] = charging
        client.status.return_value = {"evChargerData": [row]}
        coord.data = await coord._async_update_data()
        assert ("site_energy" in dict(coord.cloud_incident.stale)) is stale, charging
        assert coord.energy.source_timestamp == stamp
    assert client.status.await_count == 4
    client.devices_inventory.assert_awaited_once()
    client.battery_site_settings.assert_awaited_once()


@pytest.mark.parametrize(
    "bucket",
    [
        {"type": "envoy", "count": 1, "devices": []},
        {"type": "envoy", "devices": [None]},
        {"type": "iqevse", "count": 2, "devices": []},
        {"type": "iqevse", "devices": [None]},
        {"type": "iqevse"},
    ],
)
async def test_ambiguous_inventory_ends_idle_allowance(standalone_energy, bucket):
    coord, _, stale = standalone_energy
    assert not stale(31)
    coord.client.phase_map_multiple_envoy = None
    coord.client.devices_inventory = AsyncMock(
        return_value={"result": [{"type": "envoy", "devices": []}, bucket]}
    )
    await coord.inventory_runtime._async_refresh_devices_inventory(force=True)
    assert stale(31)


@pytest.fixture
def charger_mqtt(standalone_energy, config_entry):
    coord, _, _ = standalone_energy
    coord.config_entry = config_entry
    config_entry.runtime_data = EnphaseRuntimeData(coord)
    return coord.live_status_runtime


@pytest.mark.parametrize(
    ("watts", "phases", "charging"),
    [
        (0.0, None, False),
        (None, {"l1": {"voltage_v": 230}}, False),
        (None, {"l2": {"charger_w": 2300}}, True),
        (3520.0, None, True),
    ],
)
async def test_idle_energy_live_charger_power(
    standalone_energy, charger_mqtt, watts, phases, charging
):
    """Only measured charging power overrides an otherwise valid idle poll."""
    _, row, stale = standalone_energy
    live = charger_mqtt
    live._live_power_active = True
    remove = live.subscribe_charger(RANDOM_SERIAL, lambda: None)
    try:
        now = row["last_reported_at"]
        row["derived_power_w"] = 7000
        live._snapshot = LiveStatusFrame(None, None, 4000, None, None, now)
        reading = LiveChargerPower(RANDOM_SERIAL, watts, now, phases)
        live.receive_live_charger(reading)
        assert not stale(30 - 1 / 60)
        assert stale(30) is charging
        assert stale(75 - 1 / 60) is charging
        assert stale(75)
        live._expire_live_charger(RANDOM_SERIAL)
        assert not stale(30)
    finally:
        remove()


async def test_idle_energy_one_live_charger_changes_state(
    standalone_energy, charger_mqtt
):
    coord, row, stale = standalone_energy
    coord._status_charger_data_serials = [RANDOM_SERIAL, RANDOM_SERIAL_ALT]
    rows = {RANDOM_SERIAL: row, RANDOM_SERIAL_ALT: row.copy()}
    live = charger_mqtt
    live._live_power_active = True
    remove = [live.subscribe_charger(sn, lambda: None) for sn in rows]
    try:
        now = row["last_reported_at"]
        live.receive_live_charger(LiveChargerPower(RANDOM_SERIAL, 0, now))
        for watts, expected in [(0, False), (7200, True), (0, False)]:
            live.receive_live_charger(LiveChargerPower(RANDOM_SERIAL_ALT, watts, now))
            assert stale(30, rows) is expected
        row["actual_charging"] = True
        assert stale(30, rows)
    finally:
        for unsubscribe in remove:
            unsubscribe()


async def test_idle_energy_newer_idle_supersedes_mqtt_sample(
    hass, standalone_energy, charger_mqtt
):
    _, row, stale = standalone_energy
    live = charger_mqtt
    remove = live.subscribe_charger(RANDOM_SERIAL, lambda: None)
    now = row["last_reported_at"]
    reading = LiveChargerPower(RANDOM_SERIAL, 3520, now - timedelta(seconds=1))
    for key in LIVE_STATUS_FIELDS:
        live.subscribe(key, lambda: None, lambda: None)
    live.start_sampling(
        hass,
        lambda: RANDOM_SERIAL,
        AsyncMock(return_value=LivePowerSample(None, (reading,))),
        interval=timedelta(minutes=5),
    )
    try:
        assert await live.async_wait_for_sample()
        row["idle_reported_at_ts"] = now.timestamp() - 2
        assert stale(30)
        row["idle_reported_at_ts"] = now.timestamp()
        assert not stale(30)
    finally:
        await live.async_stop_sampling()
        remove()
