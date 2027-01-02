"""Regression coverage for charger current readback precedence (issue #959)."""

from unittest.mock import AsyncMock, MagicMock, call

import pytest

from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.enphase_ev.const import DEFAULT_CHARGE_LEVEL_SETTING, DOMAIN
from custom_components.enphase_ev.number import (
    ChargingAmpsNumber,
    DefaultChargeLevelNumber,
    async_setup_entry,
)
from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData
from custom_components.enphase_ev.sensor import EnphaseChargingLevelSensor
from tests.components.enphase_ev.random_ids import RANDOM_SERIAL


async def _current_readback_coordinator(
    coordinator_factory, summary_default, initial_default
):
    """Refresh a charger with distinct session and persistent current values."""
    coord = coordinator_factory(serials=[RANDOM_SERIAL])
    coord._has_successful_refresh = True  # noqa: SLF001
    coord.client.status = AsyncMock(
        return_value={
            "evChargerData": [
                {
                    "sn": RANDOM_SERIAL,
                    "connectors": [{}],
                    "charging": True,
                    "pluggedIn": True,
                    "chargingLevel": 16,
                }
            ]
        }
    )
    coord.client.charger_auth_settings = AsyncMock(return_value=[])
    coord.client.green_charging_settings = AsyncMock(return_value=[])
    coord.summary.prepare_refresh = MagicMock(return_value=False)
    summary = [
        {
            "serialNumber": RANDOM_SERIAL,
            "chargeLevelDetails": {
                "min": "6",
                "max": "32",
                "defaultChargeLevel": summary_default,
            },
        }
    ]
    coord.summary.async_fetch = AsyncMock(return_value=summary)
    coord.energy._async_refresh_site_energy = AsyncMock()  # noqa: SLF001
    coord.client.charger_config = AsyncMock(
        return_value=[{"key": DEFAULT_CHARGE_LEVEL_SETTING, "value": initial_default}]
    )
    await coord.async_refresh()
    return coord, summary


@pytest.mark.asyncio
async def test_applied_current_echo_refreshes_manual_slider(coordinator_factory):
    """A matching retained request reaches both current entities via refresh."""
    coord, _summary = await _current_readback_coordinator(coordinator_factory, "14", 14)
    coord._parse_evse_feature_flags_payload(  # noqa: SLF001
        {"data": {RANDOM_SERIAL: {"evse_charge_level_gen1": False}}}
    )
    coord.evse_runtime.set_charge_mode_cache(RANDOM_SERIAL, "MANUAL_CHARGING")
    slider = ChargingAmpsNumber(coord, RANDOM_SERIAL)
    number = DefaultChargeLevelNumber(coord, RANDOM_SERIAL)
    for entity in (number, slider):
        entity.async_write_ha_state = MagicMock()
        coord.async_add_listener(entity._handle_coordinator_update)  # noqa: SLF001
    coord.client.set_default_charge_level = AsyncMock(return_value={})
    coord.async_request_refresh = coord.async_refresh
    coord.client.charger_config.return_value = [
        {
            "key": DEFAULT_CHARGE_LEVEL_SETTING,
            "value": "17.0",
            "reqValue": "17.0",
            "status": 1,
        }
    ]
    assert slider.native_value == 14
    await slider.async_set_native_value(17)
    coord.client.set_default_charge_level.assert_awaited_once_with(RANDOM_SERIAL, 17)
    assert coord.control_updates.status(RANDOM_SERIAL) == "idle"
    assert slider.native_value == number.native_value == 17


@pytest.mark.asyncio
@pytest.mark.parametrize("decimal_strings", [False, True])
@pytest.mark.parametrize("summary_default", ["disabled", "16", None])
@pytest.mark.parametrize("initial_default", [6, None])
async def test_default_current_survives_write_readback_and_summary(
    coordinator_factory, summary_default, initial_default, decimal_strings
):
    """Summary labels and older defaults cannot overwrite config readback."""
    coord, summary = await _current_readback_coordinator(
        coordinator_factory, summary_default, initial_default
    )
    number = DefaultChargeLevelNumber(coord, RANDOM_SERIAL)
    sensor = EnphaseChargingLevelSensor(coord, RANDOM_SERIAL)
    for entity in (number, sensor):
        entity.async_write_ha_state = MagicMock()
        coord.async_add_listener(entity._handle_coordinator_update)  # noqa: SLF001
    assert number.native_value == initial_default
    # Session setpoint and persistent default are distinct cloud settings.
    assert sensor.native_value == 16

    coord.client.set_default_charge_level = AsyncMock(return_value={})
    coord.async_request_refresh = coord.async_refresh
    for amps in (12, 10, 9, 8):
        coord.client.charger_config.return_value = [
            {
                "key": DEFAULT_CHARGE_LEVEL_SETTING,
                "value": f"{amps}.0" if decimal_strings else str(amps),
            }
        ]
        coord.client.status.return_value["evChargerData"][0]["chargingLevel"] = amps
        await number.async_set_native_value(amps)
        assert number.available
        assert number.native_value == amps
        assert sensor.native_value == amps
        assert coord.control_updates.status(RANDOM_SERIAL) == "idle"
        coord.apply_warmup_evse_summary(summary, coord.data)
        assert number.native_value == amps

    assert coord.client.set_default_charge_level.await_args_list == [
        call(RANDOM_SERIAL, amps) for amps in (12, 10, 9, 8)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("readback", [None, "", "invalid", "inf", "-inf", "1e309"])
async def test_pending_default_current_keeps_last_numeric_readback(
    coordinator_factory, readback
):
    """Invalid readback during a write cannot erase the confirmed current."""
    coord = coordinator_factory(
        serials=[RANDOM_SERIAL],
        data={
            RANDOM_SERIAL: {
                "default_charge_level_supported": True,
                "default_charge_level": 6,
            }
        },
    )
    coord.client.set_default_charge_level = AsyncMock(return_value={})
    coord.async_request_refresh = AsyncMock()
    number = DefaultChargeLevelNumber(coord, RANDOM_SERIAL)
    number.async_write_ha_state = MagicMock()
    coord.async_add_listener(number._handle_coordinator_update)  # noqa: SLF001
    await number.async_set_native_value(12)
    coord.client.charger_config = AsyncMock(
        return_value=[{"key": DEFAULT_CHARGE_LEVEL_SETTING, "value": readback}]
    )
    result = await coord.evse_runtime.async_get_charger_config(
        RANDOM_SERIAL, keys=[DEFAULT_CHARGE_LEVEL_SETTING]
    )
    coord.data[RANDOM_SERIAL]["default_charge_level"] = result[
        DEFAULT_CHARGE_LEVEL_SETTING
    ]
    assert number.native_value == 6
    assert coord.control_updates.status(RANDOM_SERIAL) == "pending"
    coord.client.charger_config.return_value = [
        {"key": DEFAULT_CHARGE_LEVEL_SETTING, "value": "12"}
    ]
    result = await coord.evse_runtime.async_get_charger_config(
        RANDOM_SERIAL, keys=[DEFAULT_CHARGE_LEVEL_SETTING]
    )
    coord.data[RANDOM_SERIAL]["default_charge_level"] = result[
        DEFAULT_CHARGE_LEVEL_SETTING
    ]
    assert number.native_value == 12
    assert coord.control_updates.status(RANDOM_SERIAL) == "idle"


@pytest.mark.asyncio
@pytest.mark.parametrize("readback", ["inf", "-inf", "1e309"])
@pytest.mark.parametrize("cached", [False, True])
async def test_default_current_write_recovers_from_nonfinite_readback(
    coordinator_factory, readback, cached
):
    """Malformed current values cannot prevent a new write and confirmation."""
    coord = coordinator_factory(
        serials=[RANDOM_SERIAL],
        data={
            RANDOM_SERIAL: {
                "default_charge_level_supported": True,
                "default_charge_level": readback,
            }
        },
    )
    if cached:
        coord.evse_state._charger_config_cache[RANDOM_SERIAL] = (  # noqa: SLF001
            {DEFAULT_CHARGE_LEVEL_SETTING: readback},
            0,
        )
    coord.client.set_default_charge_level = AsyncMock(return_value={})
    coord.async_request_refresh = AsyncMock()
    number = DefaultChargeLevelNumber(coord, RANDOM_SERIAL)
    number.async_write_ha_state = MagicMock()
    coord.async_add_listener(number._handle_coordinator_update)  # noqa: SLF001
    assert number.native_value is None

    await number.async_set_native_value(12)
    coord.client.set_default_charge_level.assert_awaited_once_with(RANDOM_SERIAL, 12)
    assert coord.control_updates.status(RANDOM_SERIAL) == "pending"
    coord.client.charger_config = AsyncMock(
        return_value=[{"key": DEFAULT_CHARGE_LEVEL_SETTING, "value": "12.0"}]
    )
    result = await coord.evse_runtime.async_get_charger_config(
        RANDOM_SERIAL, keys=[DEFAULT_CHARGE_LEVEL_SETTING]
    )
    coord.data[RANDOM_SERIAL]["default_charge_level"] = result[
        DEFAULT_CHARGE_LEVEL_SETTING
    ]
    assert number.native_value == 12
    assert coord.control_updates.status(RANDOM_SERIAL) == "idle"


@pytest.mark.parametrize(
    ("summary_default", "previous", "expected"),
    [("20", None, 20), (None, 18, 18), ("disabled", None, None)],
)
def test_warmup_summary_default_fallback(
    coordinator_factory, summary_default, previous, expected
):
    """Summary and previous data can still fill a missing config field."""
    coord = coordinator_factory(
        serials=[RANDOM_SERIAL],
        data={RANDOM_SERIAL: {"default_charge_level": previous}},
    )
    target = {RANDOM_SERIAL: {}}
    coord.apply_warmup_evse_summary(
        [
            {
                "serialNumber": RANDOM_SERIAL,
                "chargeLevelDetails": {"defaultChargeLevel": summary_default},
            }
        ],
        target,
    )
    assert target[RANDOM_SERIAL].get("default_charge_level") == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["failed", "cancelled"])
async def test_unset_readback_after_default_current_command_ends(
    coordinator_factory, outcome
):
    """Ended commands cannot hide a later authoritative unset configuration."""
    coord = coordinator_factory(
        serials=[RANDOM_SERIAL],
        data={
            RANDOM_SERIAL: {
                "default_charge_level_supported": True,
                "default_charge_level": 6,
            }
        },
    )
    number = DefaultChargeLevelNumber(coord, RANDOM_SERIAL)
    number.async_write_ha_state = MagicMock()
    coord.async_add_listener(number._handle_coordinator_update)  # noqa: SLF001
    coord.async_request_refresh = AsyncMock()
    coord.client.set_default_charge_level = AsyncMock(return_value={})
    if outcome == "failed":
        coord.client.set_default_charge_level.side_effect = RuntimeError("write failed")
        with pytest.raises(RuntimeError, match="write failed"):
            await number.async_set_native_value(12)
    else:
        await number.async_set_native_value(12)
        coord.control_updates.cancel_group("default_charge_level", RANDOM_SERIAL)
    assert number.native_value == 6
    coord.client.charger_config = AsyncMock(
        return_value=[{"key": DEFAULT_CHARGE_LEVEL_SETTING, "value": None}]
    )
    result = await coord.evse_runtime.async_get_charger_config(
        RANDOM_SERIAL, keys=[DEFAULT_CHARGE_LEVEL_SETTING]
    )
    coord.data[RANDOM_SERIAL]["default_charge_level"] = result[
        DEFAULT_CHARGE_LEVEL_SETTING
    ]
    assert number.native_value is None
    update = coord.control_updates.updates[("default_charge_level", RANDOM_SERIAL)]
    assert update.status == outcome


@pytest.mark.parametrize("previous", [6, None])
@pytest.mark.parametrize("config_supported", [False, None])
def test_warmup_refreshes_existing_summary_default(
    coordinator_factory, previous, config_supported
):
    """Fresh summary data can replace a fallback without config readback."""
    coord = coordinator_factory(serials=[RANDOM_SERIAL])
    target = {
        RANDOM_SERIAL: {
            "default_charge_level": previous,
            "default_charge_level_supported": config_supported,
        }
    }
    coord.apply_warmup_evse_summary(
        [
            {
                "serialNumber": RANDOM_SERIAL,
                "chargeLevelDetails": {"defaultChargeLevel": "12"},
            }
        ],
        target,
    )
    assert target[RANDOM_SERIAL]["default_charge_level"] == 12


def _native_current_coordinator(coordinator_factory, gen1=False, **row):
    """Provide confirmed configuration support and a generation flag."""
    coord = coordinator_factory(
        data={
            RANDOM_SERIAL: {
                "charge_mode_pref": "MANUAL_CHARGING",
                "default_charge_level_supported": True,
                "default_charge_level_supported_source": "charger_config",
                "default_charge_level": 8,
                "charging_level": 16,
                "charging_level_source": "last_set_amps",
                "min_amp": 6,
                "max_amp": 16,
                **row,
            }
        }
    )
    coord._parse_evse_feature_flags_payload(  # noqa: SLF001
        {"data": {RANDOM_SERIAL: {"evse_charge_level_gen1": gen1}}}
    )
    return coord


@pytest.mark.asyncio
@pytest.mark.parametrize("gen1", [False, True, None])
@pytest.mark.parametrize("charging", [False, True])
async def test_current_slider_uses_native_write_only_on_supported_generation(
    coordinator_factory, gen1, charging
):
    """Native writes do not interrupt charging; the legacy contract is unchanged."""
    coord = _native_current_coordinator(
        coordinator_factory, gen1, charging=charging, amp_granularity=2
    )
    coord.client.set_default_charge_level = AsyncMock(return_value={})
    coord.async_request_refresh = AsyncMock()
    coord.schedule_amp_restart = MagicMock()
    number = ChargingAmpsNumber(coord, RANDOM_SERIAL)
    default = DefaultChargeLevelNumber(coord, RANDOM_SERIAL)

    for entity in (number, default):
        entity.async_write_ha_state = MagicMock()
        coord.async_add_listener(entity._handle_coordinator_update)  # noqa: SLF001

    assert number.available
    assert number.native_value == (8 if gen1 is False else 16)
    assert number.native_step == (2 if gen1 is False else 1)
    await number.async_set_native_value(12)
    if gen1 is False:
        coord.client.set_default_charge_level.assert_awaited_once_with(
            RANDOM_SERIAL, 12
        )
        coord.schedule_amp_restart.assert_not_called()
        assert RANDOM_SERIAL not in coord.last_set_amps
        assert number.native_value == default.native_value == 8
        coord.client.charger_config = AsyncMock(
            return_value=[{"key": DEFAULT_CHARGE_LEVEL_SETTING, "value": "12"}]
        )
        result = await coord.evse_runtime.async_get_charger_config(
            RANDOM_SERIAL, keys=[DEFAULT_CHARGE_LEVEL_SETTING]
        )
        coord.data[RANDOM_SERIAL]["default_charge_level"] = result[
            DEFAULT_CHARGE_LEVEL_SETTING
        ]
        coord.async_set_updated_data(coord.data)

        assert number.native_value == default.native_value == 12
        assert coord.control_updates.status(RANDOM_SERIAL) == "idle"
    else:
        coord.client.set_default_charge_level.assert_not_awaited()
        assert coord.last_set_amps[RANDOM_SERIAL] == 12
        assert coord.schedule_amp_restart.call_count == int(charging)
        assert default.native_value == 8


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ({}, 8),
        ({"charging": True}, 8),
        (
            {"charging": True, "charging_level_source": "status_payload"},
            8,
        ),
        (
            {
                "charging": True,
                "charging_level_source": "status_payload",
                "charging_level": None,
                "session_charge_level": 10,
            },
            10,
        ),
        ({"charging": True, "session_charge_level": 12}, 12),
        ({"charging": True, "safe_limit_state": 1}, 6),
        ({"default_charge_level": None}, None),
        ({"charge_mode_pref": "SCHEDULED_CHARGING"}, 16),
        ({"charge_mode_pref": "GREEN_CHARGING"}, None),
        ({"charge_mode_pref": "SMART_CHARGING"}, None),
        ({"default_charge_level_supported_source": "summary"}, 16),
        ({"default_charge_level_supported": False}, 16),
    ],
)
def test_native_current_sensor_readback(coordinator_factory, row, expected):
    """Do not present a synthetic last-set current as native idle current."""
    coord = _native_current_coordinator(coordinator_factory, **row)
    assert EnphaseChargingLevelSensor(coord, RANDOM_SERIAL).native_value == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "missing",
    ["default_charge_level_supported", "default_charge_level_supported_source"],
)
async def test_native_current_does_not_restart_on_missing_config(
    coordinator_factory, missing
):
    """A discovered native charger must not revert to legacy restart behavior."""
    coord = _native_current_coordinator(coordinator_factory, charging=True)
    number = ChargingAmpsNumber(coord, RANDOM_SERIAL)
    assert number.native_value == 8
    coord.data[RANDOM_SERIAL].pop(missing)
    coord.schedule_amp_restart = MagicMock()
    coord.client.set_default_charge_level = AsyncMock()
    assert not number.available
    assert number.native_value is None
    with pytest.raises(ServiceValidationError) as error:
        await number.async_set_native_value(12)
    assert error.value.translation_key == "default_charge_level_unavailable"
    coord.client.set_default_charge_level.assert_not_awaited()
    coord.schedule_amp_restart.assert_not_called()


@pytest.mark.parametrize(
    ("gen1", "mode", "default", "session", "explicit", "known_start", "expected"),
    [
        # A reload or external start leaves the session limit unknown.
        (False, "MANUAL_CHARGING", 6, None, None, False, 16),
        (False, "MANUAL_CHARGING", 6, 10, None, False, 10),
        (False, "MANUAL_CHARGING", 6, None, None, True, 6),
        (False, "MANUAL_CHARGING", 12, None, None, True, 12),
        (False, "MANUAL_CHARGING", 12, 8, None, True, 8),
        (False, "MANUAL_CHARGING", 12, None, 8, True, 8),
        (False, "MANUAL_CHARGING", 12, 10, 8, True, 10),
        (False, "MANUAL_CHARGING", None, None, None, True, 16),
        (False, "SCHEDULED_CHARGING", 12, None, None, True, 6),
        (False, "GREEN_CHARGING", 12, None, None, True, 6),
        (True, "MANUAL_CHARGING", 12, None, None, True, 6),
        (None, "MANUAL_CHARGING", 12, None, None, True, 6),
    ],
)
def test_native_current_power_estimation(
    coordinator_factory, gen1, mode, default, session, explicit, known_start, expected
):
    """Fresh config and session evidence outrank a stale synthetic current."""
    from datetime import UTC, datetime, timedelta

    from custom_components.enphase_ev.evse_power import EvseLifetimeObservation
    from custom_components.enphase_ev.sensor import EnphasePowerSensor

    coord = _native_current_coordinator(
        coordinator_factory,
        gen1,
        charge_mode_pref=mode,
        default_charge_level=6,
        charging_level=6,
        actual_charging=True,
        charging=True,
        operating_v=230,
        lifetime_kwh=40.0,
    )
    runtime = coord.evse_runtime
    if known_start:
        runtime._record_session_start_intent(RANDOM_SERIAL, 1, explicit)  # noqa: SLF001

    # Simulate the readback arriving in the new refresh before coord.data changes.
    old = coord.data[RANDOM_SERIAL].copy()
    old["session_charge_level"] = session
    started = datetime(2026, 12, 24, 8, 0, tzinfo=UTC)
    runtime.apply_power_observation(
        RANDOM_SERIAL,
        old,
        None,
        has_live_charging_state=True,
        lifetime=EvseLifetimeObservation(started, started + timedelta(minutes=5)),
    )
    fresh = {
        **coord.data[RANDOM_SERIAL],
        "default_charge_level": default,
        "session_charge_level": session,
        "lifetime_kwh": 40.1,
    }
    later = started + timedelta(minutes=1)
    runtime.apply_power_observation(
        RANDOM_SERIAL,
        fresh,
        old,
        has_live_charging_state=True,
        lifetime=EvseLifetimeObservation(later, later + timedelta(minutes=5)),
    )
    assert fresh["charging_level"] == 6
    assert fresh["derived_power_max_throughput_amps"] == expected
    assert fresh["derived_power_w"] == 230 * expected
    # The fallback path outside the coordinator's derived snapshot agrees.
    sensor = EnphasePowerSensor(coord, RANDOM_SERIAL)
    assert sensor._resolve_max_throughput(fresh)[0] == 230 * expected  # noqa: SLF001
    if gen1 is False and mode == "MANUAL_CHARGING":
        coord.data[RANDOM_SERIAL] = fresh
        assert EnphaseChargingLevelSensor(coord, RANDOM_SERIAL).native_value == (
            session
            if session is not None
            else explicit if explicit is not None else default
        )


@pytest.mark.asyncio
async def test_native_current_unknown_mode_blocks_legacy_restart(coordinator_factory):
    coord = _native_current_coordinator(coordinator_factory, charging=True)
    number = ChargingAmpsNumber(coord, RANDOM_SERIAL)
    assert number.native_value == 8
    coord.data[RANDOM_SERIAL].pop("charge_mode_pref")
    coord.client.set_default_charge_level = AsyncMock()
    coord.schedule_amp_restart = MagicMock()
    coord.async_stop_charging = AsyncMock()
    coord.client.start_charging = AsyncMock()
    assert not number.available
    with pytest.raises(ServiceValidationError):
        await number.async_set_native_value(12)
    coord.data[RANDOM_SERIAL].update(plugged=True, charging=False)
    with pytest.raises(ServiceValidationError):
        await coord.async_start_charging(RANDOM_SERIAL)
    await coord.evse_runtime.async_restart_after_amp_change(RANDOM_SERIAL, 0)
    coord.client.set_default_charge_level.assert_not_awaited()
    coord.schedule_amp_restart.assert_not_called()
    coord.async_stop_charging.assert_not_awaited()
    coord.client.start_charging.assert_not_awaited()


@pytest.mark.parametrize("gen1", [None, True])
def test_native_current_rechecks_generation_evidence(coordinator_factory, gen1):
    coord = _native_current_coordinator(coordinator_factory)
    runtime = coord.evse_runtime
    assert runtime.native_default_charge_control(RANDOM_SERIAL)
    coord._parse_evse_feature_flags_payload(  # noqa: SLF001
        {"data": {RANDOM_SERIAL: {"evse_charge_level_gen1": gen1}}}
    )
    assert runtime.native_default_charge_control(RANDOM_SERIAL) is (gen1 is None)


@pytest.mark.asyncio
@pytest.mark.parametrize("new_mode", ["MANUAL_CHARGING", None])
async def test_native_legacy_slider_refresh_discovers_manual_or_unknown(
    coordinator_factory, new_mode
):
    coord = _native_current_coordinator(
        coordinator_factory, charge_mode_pref="SCHEDULED_CHARGING", charging=True
    )

    async def refresh():
        coord.data[RANDOM_SERIAL]["charge_mode_pref"] = new_mode

    coord.async_request_refresh = AsyncMock(side_effect=refresh)
    coord.schedule_amp_restart = MagicMock()
    coord.async_stop_charging = AsyncMock()
    with pytest.raises(ServiceValidationError) as exc:
        await ChargingAmpsNumber(coord, RANDOM_SERIAL).async_set_native_value(12)
    assert exc.value.translation_key == "charger_status_unavailable"
    coord.schedule_amp_restart.assert_not_called()
    await coord.evse_runtime.async_restart_after_amp_change(RANDOM_SERIAL, 0)
    coord.async_stop_charging.assert_not_awaited()


@pytest.mark.parametrize("gen1", [False, True])
@pytest.mark.parametrize("fallback", [False, True])
def test_native_power_window_keeps_previous_limit_until_meter_advances(
    coordinator_factory, gen1, fallback
):
    from datetime import UTC, datetime, timedelta

    from custom_components.enphase_ev.evse_power import EvseLifetimeObservation
    from custom_components.enphase_ev.sensor import EnphasePowerSensor

    coord = _native_current_coordinator(
        coordinator_factory,
        gen1,
        default_charge_level=16,
        charging_level=16,
        actual_charging=True,
        charging=True,
        operating_v=230,
        lifetime_kwh=40.0,
    )
    runtime = coord.evse_runtime
    runtime._record_session_start_intent(RANDOM_SERIAL, 1, None)  # noqa: SLF001
    sensor = EnphasePowerSensor(coord, RANDOM_SERIAL)
    sensor.async_write_ha_state = MagicMock()
    start = datetime(2026, 12, 24, 8, 0, tzinfo=UTC)

    def publish(minute, current, energy, *, lifetime=True):
        old = coord.data[RANDOM_SERIAL]
        entry = {
            **old,
            "default_charge_level": current,
            "charging_level": current,
            "lifetime_kwh": energy,
            "sampled_at_ts": (start + timedelta(minutes=minute)).timestamp(),
        }
        if not fallback:
            observed = start + timedelta(minutes=minute)
            runtime.apply_power_observation(
                RANDOM_SERIAL,
                entry,
                old,
                has_live_charging_state=True,
                lifetime=(
                    EvseLifetimeObservation(observed, observed + timedelta(minutes=5))
                    if lifetime
                    else None
                ),
            )
        coord.data[RANDOM_SERIAL] = entry
        # The entity caches its row until the coordinator notifies listeners.
        sensor._handle_coordinator_update()  # noqa: SLF001
        return sensor.native_value

    assert publish(0, 16, 40.0) == 0
    assert publish(4, 6, 40.0, lifetime=False) == 0
    assert publish(5, 6, 40.25) == (3000 if not gen1 else 1380)
    # The next complete interval is capped by the new current.
    assert publish(10, 6, 40.5) == 1380


@pytest.mark.parametrize("previous", [None, 10, 14])
async def test_current_discovery_rejects_temporary_setting(
    coordinator_factory, previous
):
    """Discovery during refresh must not report success or overwrite a newer setting."""
    coord = _native_current_coordinator(coordinator_factory, gen1=None, charging=True)
    serial = RANDOM_SERIAL
    if previous is not None:
        coord.last_set_amps[serial] = previous

    async def discover():
        coord._parse_evse_feature_flags_payload(
            {"data": {serial: {"evse_charge_level_gen1": False}}}
        )
        if previous == 14:
            coord.last_set_amps[serial] = 16

    coord.async_request_refresh = discover
    coord.schedule_amp_restart = MagicMock()
    coord.client.set_default_charge_level = AsyncMock(return_value={})
    number = ChargingAmpsNumber(coord, serial)
    with pytest.raises(ServiceValidationError) as exc:
        await number.async_set_native_value(12)
    assert exc.value.translation_key == "charger_status_unavailable"
    assert coord.last_set_amps.get(serial) == (16 if previous == 14 else previous)
    coord.schedule_amp_restart.assert_not_called()
    coord.client.set_default_charge_level.assert_not_awaited()
    await number.async_set_native_value(12)
    coord.client.set_default_charge_level.assert_awaited_once_with(serial, 12)
    coord.control_updates.cleanup()


@pytest.mark.parametrize("change", ["mode", "config", "generation"])
async def test_native_current_rechecks_before_dispatch(coordinator_factory, change):
    """Revalidate only the Manual slider when a queued write reaches the transport."""
    from custom_components.enphase_ev.api_client.common import (
        check_evse_write_authority,
    )

    coord = _native_current_coordinator(coordinator_factory)
    serial = RANDOM_SERIAL
    sent = MagicMock()

    async def dispatch(sn, amps):
        if change == "mode":
            coord.data[sn]["charge_mode_pref"] = "GREEN_CHARGING"
        elif change == "config":
            coord.data[sn].pop("default_charge_level_supported_source")
        else:
            coord._parse_evse_feature_flags_payload(
                {"data": {sn: {"evse_charge_level_gen1": True}}}
            )
        check_evse_write_authority()
        sent(sn, amps)
        return {}

    coord.client.set_default_charge_level = AsyncMock(side_effect=dispatch)
    coord.async_request_refresh = AsyncMock()
    with pytest.raises(ServiceValidationError):
        await ChargingAmpsNumber(coord, serial).async_set_native_value(12)
    coord.client.set_default_charge_level.assert_awaited_once_with(serial, 12)
    sent.assert_not_called()
    if change == "mode":
        await DefaultChargeLevelNumber(coord, serial).async_set_native_value(10)
        sent.assert_called_once_with(serial, 10)
    coord.control_updates.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("phases", "gateway", "maximum", "default", "session"),
    [
        (1, True, 48, None, 32),
        (1, True, 48, 40, 32),
        (3, False, 16, 11, 6),
        (3, False, 16, 6, 16),
        (1, True, 16, 16, 10),
    ],
)
async def test_session_current_skips_empty_alias(
    coordinator_factory, phases, gateway, maximum, default, session
):
    """An empty session field must not hide a valid alternate setpoint."""
    coord = _native_current_coordinator(coordinator_factory)
    coord._has_successful_refresh = True  # noqa: SLF001
    coord.last_set_amps[RANDOM_SERIAL] = 9
    coord.client.status = AsyncMock(
        return_value={
            "evChargerData": [
                {
                    "sn": RANDOM_SERIAL,
                    "connectors": [{}],
                    "charging": True,
                    "pluggedIn": True,
                    "session_d": {"chargeLevel": "", "chargingLevel": str(session)},
                }
            ]
        }
    )
    coord.client.charger_auth_settings = AsyncMock(return_value=[])
    coord.client.green_charging_settings = AsyncMock(return_value=[])
    coord.summary.prepare_refresh = MagicMock(return_value=False)
    coord.summary.async_fetch = AsyncMock(
        return_value=[
            {
                "serialNumber": RANDOM_SERIAL,
                "phaseCount": phases,
                "gatewayConnectivityDetails": [{"connected": True}] if gateway else [],
                "chargeLevelDetails": {"min": "6", "max": str(maximum)},
            }
        ]
    )
    coord.energy._async_refresh_site_energy = AsyncMock()  # noqa: SLF001
    coord.client.charger_config = AsyncMock(
        return_value=[{"key": DEFAULT_CHARGE_LEVEL_SETTING, "value": default}]
    )
    coord.client.set_default_charge_level = AsyncMock()
    await coord.async_refresh()
    assert coord.last_update_success
    row = coord.data[RANDOM_SERIAL]
    assert row["session_charge_level"] == session
    row["charge_mode_pref"] = "MANUAL_CHARGING"
    sensor = EnphaseChargingLevelSensor(coord, RANDOM_SERIAL)
    assert sensor.native_value == session
    assert ChargingAmpsNumber(coord, RANDOM_SERIAL).native_value == default
    assert DefaultChargeLevelNumber(coord, RANDOM_SERIAL).native_value == default
    row["charge_mode_pref"] = "SMART_CHARGING"
    assert sensor.native_value is None
    row.update(charge_mode_pref="MANUAL_CHARGING", charging=False, plugged=True)
    assert sensor.native_value == default
    coord.client.set_default_charge_level.assert_not_awaited()


def _charger_number_registry(hass, config_entry, coord):
    """Bind the charger coordinator and identify the original automation target."""
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    return er.async_get(hass), f"{DOMAIN}_{RANDOM_SERIAL}_default_charge_level_number"


@pytest.mark.asyncio
@pytest.mark.parametrize("default_registration", ["new", "existing", "removed"])
async def test_native_charging_amps_is_the_only_visible_control(
    hass, config_entry, coordinator_factory, default_registration, monkeypatch
):
    """Keep custom automation targets live without duplicating the slider."""
    from homeassistant.components import number
    from homeassistant.setup import async_setup_component

    coord = _native_current_coordinator(coordinator_factory, charging=True)
    registry, default_uid = _charger_number_registry(hass, config_entry, coord)
    if default_registration != "new":
        registry.async_get_or_create(
            "number",
            DOMAIN,
            default_uid,
            config_entry=config_entry,
            suggested_object_id="garage_limit",
        )
        if default_registration == "removed":
            registry.async_remove("number.garage_limit")
    monkeypatch.setattr(
        "custom_components.enphase_ev.async_setup_entry", AsyncMock(return_value=True)
    )
    assert await async_setup_component(hass, "number", {})
    await number.async_setup_entry(hass, config_entry)
    try:
        slider = registry.async_get_entity_id(
            "number", DOMAIN, f"{DOMAIN}_{RANDOM_SERIAL}_amps_number"
        )
        assert slider and not registry.async_get(slider).hidden
        coord.client.set_default_charge_level = AsyncMock(return_value={})
        coord.async_request_refresh = AsyncMock()
        coord.schedule_amp_restart = MagicMock()

        async def set_amps(target, amps):
            await hass.services.async_call(
                "number",
                "set_value",
                {"entity_id": target, "value": amps},
                blocking=True,
            )

        await set_amps(slider, 10)
        coord.client.set_default_charge_level.assert_awaited_once_with(
            RANDOM_SERIAL, 10
        )
        coord.client.charger_config = AsyncMock(
            return_value=[{"key": DEFAULT_CHARGE_LEVEL_SETTING, "value": "10"}]
        )
        await coord.evse_runtime.async_get_charger_config(
            RANDOM_SERIAL, keys=[DEFAULT_CHARGE_LEVEL_SETTING]
        )
        coord.async_set_updated_data(
            {
                RANDOM_SERIAL: {
                    **coord.data[RANDOM_SERIAL],
                    "default_charge_level": 10,
                    "charge_mode_pref": "GREEN_CHARGING",
                }
            }
        )
        await set_amps(slider, 11)
        assert coord.last_set_amps[RANDOM_SERIAL] == 11
        coord.schedule_amp_restart.assert_not_called()
        assert coord.client.set_default_charge_level.await_count == 1
        if default_registration == "new":
            assert registry.async_get_entity_id("number", DOMAIN, default_uid) is None
            return
        entry = registry.async_get("number.garage_limit")
        assert entry.hidden_by is er.RegistryEntryHider.INTEGRATION
        assert registry.async_get(slider).device_id is not None
        assert entry.device_id is None
        assert not entry.disabled
        await set_amps(entry.entity_id, 12)
        coord.client.set_default_charge_level.assert_awaited_with(RANDOM_SERIAL, 12)
    finally:
        await number.async_unload_entry(hass, config_entry)


def _register_charger_device(hass, config_entry):
    """Register the charger for tests that bypass platform setup."""
    return dr.async_get(hass).async_get_or_create(
        config_entry_id=config_entry.entry_id, identifiers={(DOMAIN, RANDOM_SERIAL)}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("user_hidden", [False, True])
async def test_default_visibility_tracks_late_capability(
    hass, config_entry, coordinator_factory, user_hidden
):
    """Preserve the registry entry through discovery and respect user hiding."""

    coord = _native_current_coordinator(
        coordinator_factory, gen1=None, default_charge_level_supported=None
    )
    coord._devices_inventory_ready = True
    registry, default_uid = _charger_number_registry(hass, config_entry, coord)
    device = _register_charger_device(hass, config_entry)
    original = er.RegistryEntryHider.USER if user_hidden else None
    target = registry.async_get_or_create(
        "number",
        DOMAIN,
        default_uid,
        config_entry=config_entry,
        hidden_by=original,
        device_id=device.id,
    )
    added = []
    await async_setup_entry(
        hass, config_entry, lambda entities, **_: added.extend(entities)
    )
    assert registry.async_get(target.entity_id) is target
    coord.data[RANDOM_SERIAL]["default_charge_level_supported"] = True
    for gen1, hidden in [
        (None, original),
        (False, original or er.RegistryEntryHider.INTEGRATION),
        (True, original),
    ]:
        coord._parse_evse_feature_flags_payload(
            {"data": {RANDOM_SERIAL: {"evse_charge_level_gen1": gen1}}}
        )
        coord.async_update_listeners()
        current = registry.async_get(target.entity_id)
        assert current.hidden_by is hidden
        assert current.device_id == (None if gen1 is False else device.id)
        default = next(
            item for item in added if isinstance(item, DefaultChargeLevelNumber)
        )
        assert (default.device_info is None) == (gen1 is False)
    assert sum(isinstance(item, DefaultChargeLevelNumber) for item in added) == 1
    assert default.device_info.identifiers == {(DOMAIN, RANDOM_SERIAL)}

    coord.data[RANDOM_SERIAL]["default_charge_level_supported"] = False
    coord.async_update_listeners()
    assert registry.async_get(target.entity_id) is None
    added.clear()
    coord.data[RANDOM_SERIAL]["default_charge_level_supported"] = True
    coord.async_update_listeners()
    assert registry.async_get(target.entity_id).device_id == device.id
    assert sum(isinstance(item, DefaultChargeLevelNumber) for item in added) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("disabled", [False, True])
@pytest.mark.parametrize("restoring", [False, True])
async def test_upgrade_preserves_only_visible_current_control(
    hass, config_entry, coordinator_factory, disabled, restoring
):
    coord = _native_current_coordinator(coordinator_factory)
    registry, default_uid = _charger_number_registry(hass, config_entry, coord)
    device = _register_charger_device(hass, config_entry)
    primary = registry.async_get_or_create(
        "number",
        DOMAIN,
        f"{DOMAIN}_{RANDOM_SERIAL}_amps_number",
        device_id=device.id,
        config_entry=config_entry,
        disabled_by=er.RegistryEntryDisabler.USER if disabled else None,
        hidden_by=None if disabled else er.RegistryEntryHider.USER,
    )
    default = registry.async_get_or_create(
        "number",
        DOMAIN,
        default_uid,
        config_entry=config_entry,
    )
    if restoring:
        registry.async_remove(primary.entity_id)
        registry.async_remove(default.entity_id)
    await async_setup_entry(hass, config_entry, lambda entities, **_: None)
    if restoring:
        # Home Assistant registers Charging Amps after the platform callback.
        primary = registry.async_get_or_create(
            "number", DOMAIN, primary.unique_id, config_entry=config_entry
        )
    assert primary.disabled is disabled
    assert primary.hidden is not disabled
    fallback = registry.async_get(default.entity_id)
    assert not fallback.hidden
    assert fallback.device_id == (device.id if disabled else None)
    registry.async_update_entity(primary.entity_id, disabled_by=None, hidden_by=None)
    coord.async_update_listeners()
    assert registry.async_get(default.entity_id).hidden
    assert registry.async_get(default.entity_id).device_id is None


@pytest.mark.asyncio
async def test_default_visibility_leaves_other_entries_alone(
    hass, config_entry, coordinator_factory
):
    coord = _native_current_coordinator(coordinator_factory)
    registry, default_uid = _charger_number_registry(hass, config_entry, coord)
    target = registry.async_get_or_create("number", DOMAIN, default_uid)
    added = []
    await async_setup_entry(
        hass, config_entry, lambda entities, **_: added.extend(entities)
    )
    assert registry.async_get(target.entity_id) is target
    assert not any(isinstance(item, DefaultChargeLevelNumber) for item in added)
