"""Optional HEMS discovery must not degrade unrelated cloud services."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.util import dt as dt_util

from custom_components.enphase_ev import coordinator as coord_mod, diagnostics
from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData
from custom_components.enphase_ev.sensor import EnphaseSiteServiceStatusSensor

SOLAR = {"envoy", "encharge", "microinverter"}
LIFETIME = "hems_consumption_lifetime"


def _assert_same_retry(actual: str, expected: str) -> None:
    """Allow subsecond drift when projecting monotonic deadlines to UTC."""
    delta = dt_util.parse_datetime(actual) - dt_util.parse_datetime(expected)
    assert abs(delta) < timedelta(seconds=1)


@pytest.mark.parametrize(
    ("selected", "support", "payload", "known_water", "calls", "state"),
    [
        (SOLAR, None, {}, False, 0, "ok"),
        (
            SOLAR,
            None,
            {"evse": [0], "heatpump": [0], "water_heater": [0]},
            False,
            0,
            "ok",
        ),
        (SOLAR, True, {}, False, 1, "ok"),
        (SOLAR, None, {}, True, 1, "degraded"),
        ({"iqevse"}, None, {"evse": [12]}, False, 0, "ok"),
        ({"iqevse"}, True, {"evse": [12]}, False, 1, "ok"),
        ({"iqevse"}, None, {}, False, 1, "degraded"),
        ({"heatpump"}, None, {}, False, 1, "degraded"),
        ({"heatpump"}, False, {}, False, 0, "ok"),
        (None, None, {}, False, 1, "ok"),
    ],
)
async def test_lifetime_auth_status(
    coordinator_factory, selected, support, payload, known_water, calls, state
):
    client = SimpleNamespace(
        hems_site_supported=support,
        lifetime_energy=AsyncMock(return_value={"production": [123], **payload}),
        hems_consumption_lifetime=AsyncMock(side_effect=coord_mod.Unauthorized()),
    )
    coord = coordinator_factory(serials=[], client=client)
    coord._selected_type_keys = selected
    if known_water:
        coord._restored_site_energy_channels = {"water_heater"}
    await coord.energy._async_refresh_site_energy(force=True)
    coord.discovery_snapshot.sync_site_energy_discovery_state()
    assert client.hems_consumption_lifetime.await_count == calls
    sensor = EnphaseSiteServiceStatusSensor(coord)
    assert sensor.native_value == state
    attrs = sensor.extra_state_attributes
    assert attrs["degraded_endpoint_families"] == []
    if state == "degraded":
        assert attrs["degraded_services"] == ["hems_auth"]
        assert attrs["hems_auth_last_endpoint"] == LIFETIME
        assert attrs["hems_auth_last_reason"] == "unauthorized"
        assert attrs["hems_auth_last_status"] == 401
        assert attrs["hems_auth_failure_count"] == 1
        assert (
            dt_util.parse_datetime(attrs["hems_auth_backoff_until"]) > dt_util.utcnow()
        )
        assert dt_util.parse_datetime(
            attrs["retry_schedule"]["hems_auth"]
        ) > dt_util.utcnow() + timedelta(minutes=59)
        coord.note_hems_auth_success(endpoint=LIFETIME)
        assert EnphaseSiteServiceStatusSensor(coord).native_value == "ok"
    else:
        assert not any(key.startswith("hems_auth_") for key in attrs)
        assert coord._hems_auth_circuit_active() == bool(calls)


async def test_lifetime_auth_cleanup_after_restart(coordinator_factory, monkeypatch):
    coord = coordinator_factory(
        serials=[],
        config={
            coord_mod.CONF_SITE_ID: "123456",
            coord_mod.CONF_SELECTED_TYPE_KEYS: list(SOLAR),
            coord_mod.CONF_HEMS_AUTH_BACKOFF_UNTIL: (
                dt_util.utcnow() + timedelta(hours=1)
            ).isoformat(),
            coord_mod.CONF_HEMS_AUTH_LAST_ENDPOINT: LIFETIME,
            coord_mod.CONF_HEMS_AUTH_FAILURE_COUNT: 13,
            coord_mod.CONF_HEMS_AUTH_LAST_STATUS: 200,
            coord_mod.CONF_HEMS_AUTH_LAST_REASON: "login_wall",
        },
    )
    persist = Mock()
    monkeypatch.setattr(coord, "_persist_hems_auth_circuit_state", persist)
    coord.discovery_snapshot.async_restore_state = AsyncMock()
    coord.refresh_runner.async_start_startup_power = AsyncMock()
    assert coord._hems_auth_circuit_active()
    assert EnphaseSiteServiceStatusSensor(coord).native_value == "ok"
    await coord._async_setup()
    assert not coord._hems_auth_circuit_active()
    assert coord._hems_auth_failure_count == 0
    assert coord._hems_auth_last_endpoint is None
    persist.assert_called_once_with()


def test_lifetime_auth_cleanup_on_reuse(coordinator_factory):
    coord = coordinator_factory()
    coord.note_hems_auth_failure(coord_mod.Unauthorized(), endpoint=LIFETIME)
    config = {coord_mod.CONF_SITE_ID: coord.site_id}
    coord.apply_config_entry_data(
        {**config, coord_mod.CONF_SELECTED_TYPE_KEYS: ["iqevse"]}
    )
    assert coord._hems_auth_circuit_active()
    coord.apply_config_entry_data(
        {**config, coord_mod.CONF_SELECTED_TYPE_KEYS: list(SOLAR)}
    )
    assert not coord._hems_auth_circuit_active()
    assert coord._last_error is None


async def test_hems_auth_attributes_redact_identifiers(
    coordinator_factory, hass, config_entry
):
    coord = coordinator_factory()
    coord._selected_type_keys = {"heatpump"}
    coord.note_hems_auth_failure(coord_mod.Unauthorized(), endpoint="hems_devices")
    coord._hems_auth_last_endpoint = f"endpoint {coord.site_id} owner@example.com"
    coord._hems_auth_last_reason = f"reason {coord.site_id} owner@example.com"
    attrs = EnphaseSiteServiceStatusSensor(coord).extra_state_attributes
    assert attrs["hems_auth_last_endpoint"] == "endpoint [site] [redacted]"
    assert attrs["hems_auth_last_reason"] == "reason [site] [redacted]"
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    exported = await diagnostics.async_get_config_entry_diagnostics(hass, config_entry)
    metrics = exported["coordinator"]["site_metrics"]
    assert metrics["hems_auth_last_endpoint"] == attrs["hems_auth_last_endpoint"]
    assert metrics["hems_auth_last_reason"] == attrs["hems_auth_last_reason"]


@pytest.mark.parametrize(
    ("flow", "channel"), [("evse_charging", "evse"), ("water_heater", "water_heater")]
)
async def test_known_site_flow_survives_failed_and_paused_reads(
    coordinator_factory, flow, channel
):
    coord = coordinator_factory(serials=[])
    coord._selected_type_keys = SOLAR
    coord._restored_site_energy_channels = {flow}
    coord.client.lifetime_energy = AsyncMock(return_value={"production": [123]})
    coord.client.hems_consumption_lifetime = AsyncMock(
        side_effect=[coord_mod.Unauthorized(), {channel: [1500]}]
    )
    for _ in range(2):
        await coord.energy._async_refresh_site_energy(force=True)
        coord.discovery_snapshot.sync_site_energy_discovery_state()
        assert flow in coord.discovery_snapshot.capture()["site_energy_channels"]
        assert flow not in coord.energy.site_energy
        assert EnphaseSiteServiceStatusSensor(coord).native_value == "degraded"
    coord.client.hems_consumption_lifetime.assert_awaited_once_with()
    coord._hems_auth_backoff_until = 0.0
    coord.energy._hems_lifetime_backoff_until = 0.0
    await coord.energy._async_refresh_site_energy(force=True)
    assert coord.energy.site_energy[flow].value_kwh == 1.5
    assert EnphaseSiteServiceStatusSensor(coord).native_value == "ok"


async def test_restored_lifetime_pause_needs_missing_primary_data(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory(
        config={
            coord_mod.CONF_SITE_ID: "123456",
            coord_mod.CONF_SELECTED_TYPE_KEYS: ["iqevse"],
            coord_mod.CONF_HEMS_AUTH_BACKOFF_UNTIL: (
                dt_util.utcnow() + timedelta(hours=1)
            ).isoformat(),
            coord_mod.CONF_HEMS_AUTH_LAST_ENDPOINT: LIFETIME,
            coord_mod.CONF_HEMS_AUTH_LAST_REASON: "unauthorized",
        }
    )
    coord.discovery_snapshot.async_restore_state = AsyncMock()
    coord.refresh_runner.async_start_startup_power = AsyncMock()
    await coord._async_setup()
    coord.client.lifetime_energy = AsyncMock(
        side_effect=[
            {"production": [123], "evse": [12]},
            {"production": [123]},
            {"production": [123], "evse": [14]},
        ]
    )
    coord.client.hems_consumption_lifetime = AsyncMock()
    sensor = EnphaseSiteServiceStatusSensor(coord)
    assert sensor.native_value == "ok"
    monkeypatch.setattr(sensor, "async_write_ha_state", Mock())
    coord.async_set_updated_data(coord.data)
    remove = coord.async_add_listener(sensor._handle_coordinator_update)
    try:
        for state in ("ok", "degraded", "ok"):
            await coord.energy._async_refresh_site_energy(force=True)
            coord.publish_enrichment(dict(coord.data), only_when_changed=True)
            assert sensor.native_value == state
            if state == "degraded":
                metrics = coord.collect_site_metrics()
                assert "hems_auth" in metrics["retry_schedule"]
                filtered = coord.diagnostics._repair_issue_metrics("other", metrics)
                assert "hems_auth" not in filtered["retry_schedule"]
                assert filtered["next_retry_utc"] is None
                coord.client._hems_site_supported = False
                coord.publish_enrichment(dict(coord.data), only_when_changed=True)
                assert sensor.native_value == "ok"
                coord.client._hems_site_supported = True
    finally:
        remove()
    coord.client.hems_consumption_lifetime.assert_not_awaited()
    assert coord._hems_auth_circuit_active()
    with pytest.raises(AttributeError):
        coord.energy.hems_lifetime_snapshot.missing = frozenset()


def test_overlapping_failure_preserves_longer_shared_pause(coordinator_factory):
    deadline = dt_util.utcnow() + timedelta(hours=2)
    coord = coordinator_factory(
        config={
            coord_mod.CONF_SITE_ID: "123456",
            coord_mod.CONF_SELECTED_TYPE_KEYS: ["heatpump"],
            coord_mod.CONF_HEMS_AUTH_BACKOFF_UNTIL: deadline.isoformat(),
        }
    )
    coord.note_hems_auth_failure(
        coord_mod.Unauthorized(), endpoint="hems_heatpump_state"
    )
    assert coord.hems_auth_backoff_ends_utc == deadline


async def test_discovery_only_pause_survives_reuse(
    coordinator_factory, hass, config_entry
):
    coord = coordinator_factory(serials=[])
    coord._selected_type_keys = SOLAR
    coord.client._hems_site_supported = True
    coord.client.lifetime_energy = AsyncMock(return_value={"production": [123]})
    coord.client.hems_consumption_lifetime = AsyncMock(
        side_effect=coord_mod.Unauthorized()
    )
    await coord.energy._async_refresh_site_energy(force=True)
    deadline = coord._hems_auth_backoff_ends_utc
    assert deadline is not None
    coord.apply_config_entry_data(
        {
            coord_mod.CONF_SITE_ID: coord.site_id,
            coord_mod.CONF_SELECTED_TYPE_KEYS: list(SOLAR),
        }
    )
    await coord.energy._async_refresh_site_energy(force=True)
    assert coord._hems_auth_backoff_ends_utc == deadline
    coord.client.hems_consumption_lifetime.assert_awaited_once_with()
    assert EnphaseSiteServiceStatusSensor(coord).native_value == "ok"

    coord.note_hems_auth_success(endpoint="hems_devices")
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    exported = await diagnostics.async_get_config_entry_diagnostics(hass, config_entry)
    metrics = exported["coordinator"]["site_metrics"]
    assert not metrics["hems_auth_circuit_active"]
    assert metrics["hems_auth_last_endpoint"] == LIFETIME
    assert metrics["hems_auth_last_reason"] == "unauthorized"
    assert metrics["hems_auth_backoff_until"] is not None
    assert "hems_auth" not in metrics["retry_schedule"]
    assert EnphaseSiteServiceStatusSensor(coord).native_value == "ok"


async def test_legacy_charger_affected_by_inventory_auth_pause(coordinator_factory):
    coord = coordinator_factory()
    coord.client.lifetime_energy = AsyncMock(return_value={"production": [123]})
    coord.client.hems_consumption_lifetime = AsyncMock()
    coord.note_hems_auth_failure(coord_mod.Unauthorized(), endpoint="hems_devices")
    assert EnphaseSiteServiceStatusSensor(coord).native_value == "ok"
    await coord.energy._async_refresh_site_energy(force=True)
    coord.client.hems_consumption_lifetime.assert_not_awaited()
    sensor = EnphaseSiteServiceStatusSensor(coord)
    assert sensor.native_value == "degraded"
    assert sensor.extra_state_attributes["hems_auth_last_endpoint"] == "hems_devices"


async def _charger_with_lifetime_retry(coordinator_factory):
    coord = coordinator_factory()
    coord._selected_type_keys = {"iqevse"}
    error = coord_mod.Unauthorized()
    error.retry_after = "7200"
    coord.client.lifetime_energy = AsyncMock(return_value={"production": [123]})
    coord.client.hems_consumption_lifetime = AsyncMock(side_effect=error)
    await coord.energy._async_refresh_site_energy(force=True)
    return coord


async def test_inventory_success_preserves_lifetime_retry_after(
    coordinator_factory, hass, config_entry
):
    coord = await _charger_with_lifetime_retry(coordinator_factory)
    attrs = EnphaseSiteServiceStatusSensor(coord).extra_state_attributes
    assert dt_util.parse_datetime(
        attrs["retry_schedule"]["hems_auth"]
    ) >= dt_util.utcnow() + timedelta(minutes=119)
    assert dt_util.parse_datetime(
        attrs["hems_auth_backoff_until"]
    ) < dt_util.utcnow() + timedelta(minutes=16)
    coord.note_hems_auth_success(endpoint="hems_devices")
    assert not coord._hems_auth_circuit_active()
    await coord.energy._async_refresh_site_energy(force=True)
    coord.client.hems_consumption_lifetime.assert_awaited_once_with()
    status = EnphaseSiteServiceStatusSensor(coord)
    assert status.native_value == "degraded"
    assert status.extra_state_attributes["hems_auth_last_endpoint"] == LIFETIME
    assert status.extra_state_attributes["hems_auth_last_status"] == 401
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    exported = await diagnostics.async_get_config_entry_diagnostics(hass, config_entry)
    metrics = exported["coordinator"]["site_metrics"]
    assert not metrics["hems_auth_circuit_active"]
    assert metrics["hems_auth_last_status"] == 401
    assert metrics["hems_auth_last_endpoint"] == LIFETIME
    assert metrics["hems_auth_last_reason"] == "unauthorized"
    assert metrics["hems_auth_failure_count"] == 1
    assert (
        dt_util.parse_datetime(metrics["hems_auth_last_failure_utc"])
        == coord.lifetime_auth_pause.failed_at
    )
    _assert_same_retry(
        metrics["hems_auth_backoff_until"], attrs["retry_schedule"]["hems_auth"]
    )
    _assert_same_retry(
        status.extra_state_attributes["retry_schedule"]["hems_auth"],
        attrs["retry_schedule"]["hems_auth"],
    )


async def test_invalid_primary_cannot_create_missing_channels(coordinator_factory):
    coord = coordinator_factory()
    coord._selected_type_keys = {"iqevse"}
    coord.client.lifetime_energy = AsyncMock(side_effect=[{"evse": [10]}, {}])
    coord.client.hems_consumption_lifetime = AsyncMock(
        side_effect=coord_mod.Unauthorized()
    )
    await coord.energy._async_refresh_site_energy(force=True)
    accepted = coord.energy.hems_lifetime_snapshot
    assert "evse" not in accepted.missing
    await coord.energy._async_refresh_site_energy(force=True)
    coord.client.hems_consumption_lifetime.assert_awaited_once_with()
    assert coord.energy.hems_lifetime_snapshot == accepted
    assert EnphaseSiteServiceStatusSensor(coord).native_value == "ok"


@pytest.mark.parametrize("heatpump", [False, True])
async def test_legacy_load_retains_longer_lifetime_pause(coordinator_factory, heatpump):
    coord = coordinator_factory(serials=[] if heatpump else ["EVSE"])
    coord._heatpump_known_present = heatpump
    coord.client.lifetime_energy = AsyncMock(return_value={"production": [123]})
    coord.client.hems_consumption_lifetime = AsyncMock(
        side_effect=coord_mod.Unauthorized()
    )
    await coord.energy._async_refresh_site_energy(force=True)
    coord.note_hems_auth_success(endpoint="hems_devices")
    status = EnphaseSiteServiceStatusSensor(coord)
    assert status.native_value == "degraded"
    deadline = status.extra_state_attributes["retry_schedule"]["hems_auth"]
    coord.note_hems_auth_failure(coord_mod.Unauthorized(), endpoint="hems_devices")
    attrs = EnphaseSiteServiceStatusSensor(coord).extra_state_attributes
    assert attrs["hems_auth_last_endpoint"] == "hems_devices"
    _assert_same_retry(attrs["retry_schedule"]["hems_auth"], deadline)
    assert dt_util.parse_datetime(deadline) > coord.hems_auth_backoff_ends_utc


async def test_login_wall_lifetime_pause_uses_monotonic_expiry(
    coordinator_factory, monkeypatch
):
    coord = coordinator_factory()
    coord._selected_type_keys = {"iqevse"}
    coord.client.lifetime_energy = AsyncMock(return_value={"production": [123]})
    coord.client.hems_consumption_lifetime = AsyncMock(
        side_effect=coord_mod.EnphaseLoginWallUnauthorized(
            endpoint=LIFETIME, request_label="lifetime", status=200
        )
    )
    await coord.energy._async_refresh_site_energy(force=True)
    coord.note_hems_auth_success(endpoint="hems_devices")
    jumped = dt_util.utcnow() + timedelta(hours=3)
    monkeypatch.setattr(dt_util, "utcnow", lambda: jumped)
    attrs = EnphaseSiteServiceStatusSensor(coord).extra_state_attributes
    assert attrs["hems_auth_last_status"] == 200
    assert attrs["hems_auth_last_reason"] == "login_wall"
    assert dt_util.parse_datetime(attrs["next_retry_utc"]) > jumped
    coord.energy._hems_lifetime_backoff_until = 0.0
    assert EnphaseSiteServiceStatusSensor(coord).native_value == "ok"


async def test_incomplete_lifetime_response_keeps_known_evse_flow(coordinator_factory):
    coord = coordinator_factory(serials=[])
    coord._selected_type_keys = SOLAR
    coord._restored_site_energy_channels = {"evse_charging"}
    coord.client.lifetime_energy = AsyncMock(return_value={"water_heater": [10]})
    coord.client.hems_consumption_lifetime = AsyncMock(
        side_effect=[{}, {"update_pending": True, "evse": []}, {"evse": [1200]}]
    )
    for _ in range(2):
        await coord.energy._async_refresh_site_energy(force=True)
        coord.discovery_snapshot.sync_site_energy_discovery_state()
        assert coord.discovery_snapshot.site_energy_channel_known("evse_charging")
        assert "evse_charging" not in coord.energy.site_energy
    await coord.energy._async_refresh_site_energy(force=True)
    assert coord.energy.site_energy["evse_charging"].value_kwh == 1.2
    assert not coord.energy.hems_lifetime_snapshot.pending_flows


@pytest.mark.parametrize("inventory_success", [True, False])
async def test_remove_last_load_forgets_warning_but_honors_provider_limit(
    coordinator_factory, inventory_success
):
    coord = await _charger_with_lifetime_retry(coordinator_factory)
    if inventory_success:
        coord.note_hems_auth_success(endpoint="hems_devices")
    assert coord.lifetime_auth_pause
    assert EnphaseSiteServiceStatusSensor(coord).native_value == "degraded"
    for selection in (list(SOLAR), ["iqevse"]):
        coord.apply_config_entry_data(
            {
                coord_mod.CONF_SITE_ID: coord.site_id,
                coord_mod.CONF_SELECTED_TYPE_KEYS: selection,
            }
        )
        await coord.energy._async_refresh_site_energy(force=True)
        assert coord.lifetime_auth_pause is None
        assert EnphaseSiteServiceStatusSensor(coord).native_value == "ok"
    coord.client.hems_consumption_lifetime.assert_awaited_once_with()
    with pytest.raises(AttributeError):
        coord.hems_auth_snapshot.count = 123


async def test_deselect_heatpump_clears_repair_during_discovery_pause(
    coordinator_factory, mock_issue_registry, monkeypatch
):
    from .test_coordinator_additional_coverage import _enable_degraded_service_repairs

    coord = coordinator_factory(serials=[])
    _enable_degraded_service_repairs(mock_issue_registry, monkeypatch)
    coord._selected_type_keys = {"heatpump"}
    coord.client._hems_site_supported = True
    coord.client.lifetime_energy = AsyncMock(return_value={"production": [123]})
    coord.client.hems_consumption_lifetime = AsyncMock(
        side_effect=coord_mod.Unauthorized()
    )
    await coord.energy._async_refresh_site_energy(force=True)
    assert coord._hems_auth_issue_reported
    assert coord._last_error == "hems_auth_degraded"
    coord.apply_config_entry_data(
        {
            coord_mod.CONF_SITE_ID: coord.site_id,
            coord_mod.CONF_SELECTED_TYPE_KEYS: list(SOLAR),
        }
    )
    assert not coord._hems_auth_issue_reported
    assert coord._last_error is None
    assert coord._hems_auth_circuit_active()
    assert EnphaseSiteServiceStatusSensor(coord).native_value == "ok"
