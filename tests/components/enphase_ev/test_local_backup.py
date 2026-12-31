"""Exercise local backup monitoring without switching a physical relay."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from custom_components.enphase_ev.api_models import GatewayEnergy, LiveStatusFrame
from custom_components.enphase_ev.calendar import BackupHistoryCalendarEntity
from custom_components.enphase_ev.const import OPT_LOCAL_GATEWAY_ENABLED
from custom_components.enphase_ev.live_status import LiveStatusRuntime, LocalRelay
from custom_components.enphase_ev.local_battery_telemetry import (
    BatteryReading,
    GatewayBatteries,
    StoredEnergy,
)
from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData
from custom_components.enphase_ev.sensor import EnphaseGridModeSensor

START = datetime(2026, 1, 5, tzinfo=UTC)


def at(second):
    return START + timedelta(seconds=second)


def relay(second, opened=True, **extra):
    data = {
        "mains_oper_state": "open" if opened else "closed",
        "mains_admin_state": "closed",
        "Enchg_grid_mode": "multimode-offgrid" if opened else "multimode-ongrid",
        **extra,
    }
    return replace(LocalRelay.from_payload("A", data), received_at=at(second))


def frame(second, watts=1000, epoch=1, *, available=8, reserved=2):
    now = at(second)
    members = {"a": BatteryReading(now, 80, None, watts)}
    return LiveStatusFrame(
        200,
        watts + 200,
        0,
        watts,
        80,
        now,
        gateway_energy=GatewayEnergy(now.timestamp(), epoch, None, None, None, "key"),
        gateway_batteries=GatewayBatteries(
            members, StoredEnergy(available, reserved, now)
        ),
    )


@pytest.fixture
async def enphase_backup_site(hass, freezer):
    freezer.move_to(START)
    runtime = LiveStatusRuntime()
    coord = SimpleNamespace(
        live_status_runtime=runtime,
        config_entry=SimpleNamespace(options={OPT_LOCAL_GATEWAY_ENABLED: True}),
        inventory_view=SimpleNamespace(matches_monitor=lambda serial: serial == "A"),
        grid_mode_source="grid_outage_context",
        grid_mode="off_grid",
        grid_outage_is_grid_outage=False,
        grid_outage_show_grid_connect=True,
        site_id="site",
        backup_history_allowance=60,
    )
    sensor = EnphaseGridModeSensor(coord)
    sensor._live_status = runtime
    yield coord, runtime, sensor
    runtime.clear_local_relay()
    runtime.clear_local_power()


@pytest.fixture
async def enphase_active_backup(enphase_backup_site):
    _, runtime, _ = enphase_backup_site
    runtime.set_local_relay(relay(0))
    runtime.set_local_relay(relay(30))
    return enphase_backup_site


async def test_local_outage_and_restoration(enphase_backup_site, coordinator_factory):
    coord, runtime, sensor = enphase_backup_site
    site = coordinator_factory()
    site.config_entry = coord.config_entry
    site.config_entry.runtime_data = EnphaseRuntimeData(site)
    site.config_entry.runtime_data.live_status = runtime
    site.inventory_view = coord.inventory_view
    calendar = BackupHistoryCalendarEntity(site)
    assert sensor.native_value == "unknown"
    coord.grid_outage_is_grid_outage = True
    assert sensor.native_value == "off_grid"
    coord.grid_outage_is_grid_outage = False
    coord.grid_mode = "on_grid"
    assert sensor.native_value == "on_grid"
    assert not site.battery_backup_history_index.intervals
    runtime.set_local_relay(relay(0))
    assert sensor.native_value == "off_grid"
    assert "backup_observed_since_utc" not in sensor.extra_state_attributes
    runtime.backup.record_context(at(-5), True)
    runtime.set_local_relay(relay(30))
    assert sensor.extra_state_attributes["off_grid_cause"] == "unknown"
    runtime.backup.record_context(at(53), True)
    runtime.set_local_relay(relay(60))
    attrs = sensor.extra_state_attributes
    assert attrs["backup_status"] == "active"
    assert attrs["backup_duration_seconds"] == 60
    assert attrs["off_grid_cause"] == "utility_outage"
    assert attrs["mains_oper_state"] == "open"
    assert attrs["mains_admin_state"] == "closed"
    runtime.set_local_relay(relay(90, False))
    assert sensor.extra_state_attributes["backup_status"] == "confirming_reconnection"
    assert sensor.native_value == "on_grid"
    assert not site.battery_backup_history_index.intervals
    runtime.set_local_relay(relay(120, False))
    assert sensor.extra_state_attributes["last_backup_duration_seconds"] == 90
    assert sensor.extra_state_attributes["last_backup_cause"] == "utility_outage"
    assert site.battery_backup_history_index.intervals == ((at(0), at(90)),)
    index = site.battery_backup_history_index
    assert calendar.event.start == at(0)
    assert site.battery_backup_history_index is index
    site.note_endpoint_family_success("battery_backup_history")
    events = await calendar.async_get_events(None, at(-60), at(120))
    assert [(event.start, event.end) for event in events] == [(at(0), at(90))]
    site._battery_backup_history_events = [{"start": at(-2), "end": at(84)}]
    assert site.battery_backup_history_index.intervals == ((at(-2), at(84)),)
    site._battery_backup_history_events = []
    assert site.battery_backup_history_index.intervals == ((at(0), at(90)),)
    site._battery_backup_history_events = [{"start": at(90), "end": at(120)}]
    assert site.battery_backup_history_index.intervals == (
        (at(0), at(90)),
        (at(90), at(120)),
    )
    site._battery_backup_history_events = []
    assert site.battery_backup_history_index.intervals == ((at(0), at(90)),)
    # Replayed observations cannot duplicate an already displayed local event.
    runtime.backup.history = (*runtime.backup.history, runtime.backup.history[0])
    assert site.battery_backup_history_index.intervals == ((at(0), at(90)),)
    coord.config_entry.options.clear()
    assert not site.battery_backup_history_index.intervals
    runtime.sync_gateway(lambda: "B")
    assert not runtime.backup.history


async def test_local_history_retains_latest_64_intervals(enphase_backup_site):
    _, runtime, _ = enphase_backup_site
    monitor = runtime.backup
    for start in range(0, 65 * 120, 120):
        monitor.observe(relay(start))
        monitor.observe(relay(start + 30))
        monitor.observe(relay(start + 60, False))
        monitor.observe(relay(start + 90, False))
    assert len(monitor.history) == 64
    assert monitor.history[0].start == at(120)
    assert monitor.history[-1].start == at(64 * 120)


@pytest.mark.parametrize(
    ("serial", "cause"), [("A", "user_commanded"), ("B", "unknown")]
)
async def test_disconnect_before_first_relay(enphase_backup_site, serial, cause):
    _, runtime, sensor = enphase_backup_site
    runtime.backup.command(serial, "off_grid", at(-1))
    runtime.set_local_relay(relay(0, mains_admin_state="open"))
    runtime.backup.record_context(at(10), False)
    runtime.set_local_relay(relay(30, mains_admin_state="open"))
    assert sensor.extra_state_attributes["off_grid_cause"] == cause


async def test_transients_and_commands(enphase_backup_site):
    _, runtime, sensor = enphase_backup_site
    monitor = runtime.backup
    monitor.command("B", "off_grid", at(-1))
    runtime.set_local_relay(relay(0, False))
    monitor.command("B", "off_grid", at(5))
    assert monitor.requested_at is None
    runtime.set_local_relay(relay(30))
    runtime.set_local_relay(relay(60, False))
    assert not monitor.history
    runtime.set_local_relay(relay(90))
    runtime.set_local_relay(relay(120, Solar_grid_mode="multimode-ongrid"))
    assert not monitor.active
    runtime.set_local_relay(relay(150))
    runtime.clear_local_relay()
    runtime.set_local_relay(relay(180))
    runtime.backup.record_context(at(190), False)
    runtime.set_local_relay(relay(210, mains_admin_state="open"))
    assert sensor.extra_state_attributes["off_grid_cause"] == "unknown"
    runtime.set_local_relay(relay(240, False))
    runtime.set_local_relay(relay(270))
    assert monitor.active and monitor.start == at(180) and not monitor.history
    runtime.set_local_relay(relay(300, False))
    runtime.set_local_relay(relay(305, False))
    assert monitor.history[-1].start == at(180)
    monitor.command("A", "off_grid", at(310))
    runtime.set_local_relay(relay(320))
    runtime.backup.record_context(at(340), False)
    runtime.set_local_relay(relay(350, mains_admin_state="open"))
    assert sensor.extra_state_attributes["off_grid_cause"] == "user_commanded"
    runtime.backup.record_context(at(375), True)
    runtime.set_local_relay(relay(380))
    assert sensor.extra_state_attributes["off_grid_cause"] == "utility_outage"


async def test_local_runtime_smoothing_and_invalidation(enphase_active_backup):
    _, runtime, sensor = enphase_active_backup
    runtime.set_local_power("A", frame(30, 500))
    assert "estimated_backup_minutes" not in sensor.extra_state_attributes
    runtime.set_local_power("A", frame(60, 1500))
    attrs = sensor.extra_state_attributes
    assert attrs["estimated_backup_minutes"] == 480
    assert attrs["backup_battery_discharge_w"] == 1500
    assert attrs["backup_solar_w"] == 200
    assert attrs["backup_load_w"] == 1700
    assert attrs["backup_available_energy_kwh"] == 8
    assert attrs["backup_reserved_energy_kwh"] == 2
    runtime.set_local_power("A", frame(90, -100))
    assert "estimated_backup_minutes" not in sensor.extra_state_attributes
    for second in (120, 150, 180, 210):
        runtime.set_local_power("A", frame(second))
    assert "estimated_backup_minutes" in sensor.extra_state_attributes
    runtime.clear_local_power()
    assert "backup_load_w" not in sensor.extra_state_attributes
    runtime.set_local_power("A", frame(240))
    runtime.clear_local_power(publish=False)
    assert not runtime.backup.power
    runtime.set_local_power("A", replace(frame(270), grid_w=800))
    assert not runtime.backup.power
    runtime.set_local_power("A", replace(frame(300), gateway_batteries=None))
    assert "backup_available_energy_kwh" not in sensor.extra_state_attributes
    runtime.set_local_power(
        "A",
        frame(330, reserved=None),
    )
    assert "backup_reserved_energy_kwh" not in sensor.extra_state_attributes
    runtime.set_local_power(
        "A",
        frame(360, available=None),
    )
    assert sensor.extra_state_attributes["backup_load_w"] == 1200
    assert "backup_available_energy_kwh" not in sensor.extra_state_attributes
    runtime.set_local_power("A", frame(450))
    assert "estimated_backup_minutes" not in sensor.extra_state_attributes


async def test_outage_evidence_before_reconnection(enphase_active_backup):
    _, runtime, sensor = enphase_active_backup
    runtime.backup.record_context(at(45), True)
    runtime.set_local_relay(relay(60, False))
    runtime.set_local_relay(relay(90, False))
    assert sensor.extra_state_attributes["last_backup_cause"] == "utility_outage"
    assert len(runtime.backup.history) == 1


async def test_stale_member_cannot_extend_backup_estimate(
    enphase_active_backup, freezer, monkeypatch
):
    import asyncio
    from unittest.mock import Mock

    _, runtime, sensor = enphase_active_backup
    runtime.set_local_power("A", frame(30, 500))
    freezer.move_to(at(60))
    reading = frame(60, 1500)
    battery = reading.gateway_batteries

    def with_age(age):
        return replace(
            reading,
            gateway_batteries=replace(
                battery, members={"a": BatteryReading(at(60 - age), 80, None, 1500)}
            ),
        )

    with monkeypatch.context() as patch:
        schedule = Mock()
        patch.setattr(asyncio.get_running_loop(), "call_later", schedule)
        runtime.set_local_power("A", with_age(1799))
    delay, expire = schedule.call_args.args
    assert delay == 1
    assert sensor.extra_state_attributes["estimated_backup_minutes"] == 480
    notified = []
    remove = runtime.subscribe_modes(
        lambda: notified.append(sensor.extra_state_attributes)
    )
    expire()
    remove()
    assert "estimated_backup_minutes" not in notified[-1]
    runtime.set_local_power("A", with_age(1800))
    assert not runtime.backup.power
    runtime.set_local_power("A", frame(90))
    assert "estimated_backup_minutes" not in sensor.extra_state_attributes


async def test_live_power_preserves_active_backup(enphase_active_backup, monkeypatch):
    import asyncio

    _, runtime, sensor = enphase_active_backup
    loop = asyncio.get_running_loop()
    now = loop.time()
    with monkeypatch.context() as patch:
        patch.setattr(loop, "time", lambda: now + 15)
        runtime._set_live_power_active(True)
        assert runtime._relay_expiry.when() == now + 25
        runtime.set_local_relay(relay(45, False))
        runtime.set_local_relay(relay(50, False))
    assert sensor.extra_state_attributes["last_backup_duration_seconds"] == 45


async def test_missing_modes_keep_continuous_open_contact(enphase_backup_site):
    _, runtime, sensor = enphase_backup_site
    for second in (0, 30):
        runtime.set_local_relay(relay(second, Enchg_grid_mode=None))
        assert sensor.extra_state_attributes["backup_status"] == "unconfirmed"
    runtime.set_local_relay(relay(60))
    assert sensor.extra_state_attributes["backup_duration_seconds"] == 60
    runtime.set_local_relay(relay(90, Enchg_grid_mode=None))
    assert sensor.extra_state_attributes["backup_status"] == "active"
    runtime.set_local_relay(relay(120, False))
    runtime.set_local_relay(relay(150, False))
    assert runtime.backup.history[-1].start == at(0)
