"""Local site energy continuity and source handoff."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
import logging
from unittest.mock import AsyncMock

import pytest
from homeassistant.helpers.entity_component import EntityComponent

from custom_components.enphase_ev.api_models import GatewayEnergy, LiveStatusFrame
from custom_components.enphase_ev.local_energy import LocalEnergy
from custom_components.enphase_ev import sensor_site_energy as sensors


def frame(t, solar=100, battery=-720, home=360, epoch="meter"):
    return LiveStatusFrame(
        1000,
        home,
        80,
        battery,
        50,
        datetime.now(UTC),
        gateway_energy=GatewayEnergy(
            t, epoch, solar, 200 + t, 300 + t / 10, str(epoch)
        ),
    )


@pytest.mark.parametrize(
    ("flow", "expected"),
    [
        ("solar_production", 0.005),
        ("grid_import", 0.005),
        ("grid_export", 0.0005),
        ("consumption", 0.0005),
        ("battery_charge", 0.00025),
        ("battery_discharge", 0.00025),
    ],
)
def test_energy_directions(flow, expected):
    energy = LocalEnergy()
    energy.observe(flow, frame(1), 5, 10)
    energy.observe(flow, frame(6, 105, 720), 5, 10)
    assert energy.projected_kwh == pytest.approx(10 + expected)
    assert energy.active_timestamp == 6


def test_energy_gaps_and_resets():
    energy = LocalEnergy()
    for invalid in (None, True, -1.0, float("inf"), "12"):
        energy.restore(invalid, 10)
    for sample in (
        frame(1),
        frame(1),
        frame(12, 99),
        frame(13, 99),
        frame(13.5, 98),
        frame(14),
        frame(15, 2000000),
        frame(16),
        frame(17, None),
        frame(18, epoch="another"),
        frame(19, 101, epoch="new"),
        frame(1900, 102, epoch="new"),
        None,
    ):
        energy.observe("solar_production", sample, 5, 10)
        assert energy.active_timestamp is None
        assert energy.projected_kwh is None
    energy = LocalEnergy()
    energy.observe("consumption", frame(20), 5, None)
    energy.observe("consumption", frame(21, home=1e9), 5, 10)
    assert energy.projected_kwh is None
    energy.observe("consumption", frame(22), 30, 10)
    energy.observe("consumption", frame(52), 5, 10)
    assert energy.projected_kwh == 10.003
    energy.observe("consumption", frame(57, home=0), 5, 10)
    energy.observe("consumption", frame(62, home=0), 5, 10)
    assert energy.projected_kwh == pytest.approx(10.00325)


@pytest.mark.parametrize("flow", ["solar_production", "battery_charge"])
async def test_local_energy_handoff(
    hass,
    config_entry,
    coordinator_factory,
    bind_loaded_enphase_entry,
    flow,
):
    coord = coordinator_factory()
    bind_loaded_enphase_entry(coord)
    coord.config_entry = config_entry
    display = coord.live_status_runtime
    base = datetime.now(UTC) - timedelta(minutes=5)

    def reading(t, solar=100):
        return frame(base.timestamp() + t, solar)

    report = {"value_kwh": 10.0, "last_report_date": base}
    coord.energy.site_energy = {flow: report}

    component = EntityComponent(logging.getLogger(__name__), "sensor", hass)

    async def add(saved=None):
        entity = sensors.EnphaseSiteEnergySensor(coord, flow, f"site_{flow}", flow)
        entity.entity_id = f"sensor.site_{flow}"
        entity.async_get_last_sensor_data = AsyncMock(return_value=saved)
        entity.async_get_last_extra_data = AsyncMock(return_value=saved)
        entity.async_get_last_state = AsyncMock(return_value=None)
        await component.async_add_entities([entity])
        return entity

    sensor = await add()
    display.set_local_power("gateway", reading(1))
    assert sensor.native_value == 10
    display.set_local_power("gateway", reading(31, 106))
    assert sensor.available
    assert sensor.native_value == 10.006
    assert float(hass.states.get(sensor.entity_id).state) == 10.006
    assert sensor.extra_state_attributes["source"] == "local_gateway"
    assert sensor.extra_state_attributes["local_energy_estimated"] is (
        flow == "battery_charge"
    )
    display.clear_local_power()
    assert sensor.extra_state_attributes["source"] == "held_local_total"
    saved = sensor.extra_restore_state_data
    assert saved.native_value == 10.0
    await component.async_remove_entity(sensor.entity_id)
    assert not display._energy_listeners
    restored = await add(sensors._SiteEnergyRestoreData.from_dict(saved.as_dict()))
    assert restored.native_value == 10.006
    display.set_local_power("gateway", reading(61, 112))
    assert restored.native_value == (10.012 if flow == "solar_production" else 10.006)
    display.set_local_power("gateway", reading(91, 118))
    expected = 10.018 if flow == "solar_production" else 10.012
    assert restored.native_value == expected
    report.update(value_kwh=10.01, last_report_date=base + timedelta(seconds=91))
    restored._handle_coordinator_update()
    assert restored.native_value == expected
    report.update(value_kwh=10.02, last_report_date=base + timedelta(seconds=100))
    restored._handle_coordinator_update()
    assert restored.native_value == 10.02
    display.set_local_power("gateway", reading(121, 124))
    assert restored.native_value == 10.02
    display.set_local_power("gateway", reading(151, 130))
    assert restored.native_value == 10.026
    report.update(value_kwh=1, last_reset_at="reset")
    restored._handle_coordinator_update()
    assert restored.native_value == 1
    display.clear_local_power()
    await component.async_remove_entity(restored.entity_id)


def test_meter_deltas_preserve_fractional_wh():
    """Replay two field observations with interpolated intermediate readings."""
    trackers = {
        key: LocalEnergy() for key in ("solar_production", "grid_import", "grid_export")
    }
    for step in range(5):
        report = frame(1798664207 + step * 30)
        sample = GatewayEnergy(
            1798664207 + step * 30,
            "meter",
            5950422.808 + step * 36.273 / 4,
            5594948.858 + step * 0.930 / 4,
            1231545.406 + step * 0.062 / 4,
            "meter",
        )
        for key, tracker in trackers.items():
            tracker.observe(key, replace(report, gateway_energy=sample), 30, 5000)
    for tracker, delta in zip(trackers.values(), (36.273, 0.930, 0.062), strict=True):
        assert (tracker.projected_kwh - 5000) * 1000 == pytest.approx(delta, abs=1e-8)


def test_estimate_correction_and_clock_gaps():
    energy = LocalEnergy()
    for t in (1, 31, 61, 91):
        energy.observe("consumption", frame(t, home=3600), 30, 10)
    assert energy.projected_kwh == 10.09
    # The cloud covers two of the three intervals, correcting 60 Wh down to 40.
    energy.reconcile(10.04, 61)
    assert energy.projected_kwh == 10.09
    energy.observe("consumption", frame(101, home=3600), 30, 10.04)
    assert energy.projected_kwh == 10.09
    energy.observe("consumption", frame(121, home=3600), 30, 10.04)
    assert energy.projected_kwh == pytest.approx(10.10)
    energy.observe("consumption", frame(190, home=3600), 30, 10.04)
    assert energy.active_timestamp is None
    energy.observe("consumption", frame(195, epoch="replacement"), 5, 10.04)
    assert energy.active_timestamp is None
    energy.observe("battery_charge", frame(200, battery=None), 5, 10.04)
    assert energy.active_timestamp is None


def test_bounded_pending_and_malformed_checkpoints():
    energy = LocalEnergy()
    for saved in (
        {},
        {"pending": 1},
        {"pending": [1]},
        {"latest": -1},
        {"pending": [(2, 0), (1, 0)]},
        {"pending": [(1, 1)]},
        {"pending": [(-1, 0)]},
        {"meter": {"wh": 1}},
    ):
        energy.restore({"latest": 5, **saved}, 10)
        assert energy.checkpoint() is None
    energy = LocalEnergy()
    for i in range(1, 366):
        energy.observe("grid_import", frame(5 * i), 5, 10)
    assert energy.projected_kwh == pytest.approx(11.82)
    assert len(energy.checkpoint()["pending"]) == 360
    energy.reconcile(11.80, 1805)
    assert energy.projected_kwh == pytest.approx(11.82)


@pytest.mark.parametrize("flow", ["solar_production", "consumption"])
def test_restart_rejects_cached_gateway_reports(flow):
    original = LocalEnergy()
    original.observe(flow, frame(30, 100, home=1200), 30, 10)
    original.observe(flow, frame(60, 110, home=1200), 30, 10)
    assert original.projected_kwh == 10.01
    restored = LocalEnergy()
    restored.restore(original.checkpoint(), 10)
    restored.observe(flow, frame(45, 105, home=1200), 30, 10)
    restored.observe(flow, frame(75, 115, home=1200), 30, 10)
    assert restored.projected_kwh == (10.015 if flow == "solar_production" else 10.01)


def test_gateway_clock_ahead_of_cloud():
    energy = LocalEnergy()
    for t in (5, 10):
        report = replace(
            frame(t, 100 + t), received_at=datetime.fromtimestamp(t - 5, UTC)
        )
        energy.observe("solar_production", report, 5, 10)
    assert energy.projected_kwh == 10.005
    energy.reconcile(10.005, 5)
    assert energy.projected_kwh is None
    assert energy.active_timestamp is None
