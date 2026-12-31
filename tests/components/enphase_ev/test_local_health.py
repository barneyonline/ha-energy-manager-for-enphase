"""IQ Gateway health is read-only and distinct from site and control status."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import logging
import time
from unittest.mock import Mock

import pytest
from homeassistant.helpers.entity_component import EntityComponent
from homeassistant.util import dt as dt_util

from custom_components.enphase_ev.const import OPT_LOCAL_GATEWAY_ENABLED
from custom_components.enphase_ev.local_health import HealthFeed, parse_health
from custom_components.enphase_ev.sensor_gateway import (
    EnphaseGatewayConnectivityStatusSensor,
    EnphaseGatewayLastReportedSensor,
)


def home(stamp, connected=True):
    return {
        "network": {
            "web_comm": connected,
            "ever_reported_to_enlighten": True,
            "last_enlighten_report_time": stamp,
            "primary_interface": "eth0",
            "interfaces": [
                {
                    "interface": "eth0",
                    "type": "ethernet",
                    "carrier": True,
                    "ip": "secret",
                    "signal_strength": 1,
                    "signal_strength_max": 1,
                },
                {
                    "interface": "wlan0",
                    "type": "wifi",
                    "carrier": True,
                    "ssid": "secret",
                    "signal_strength": 2,
                    "signal_strength_max": 5,
                },
                {
                    "interface": "ppp0",
                    "type": "cellular",
                    "carrier": True,
                    "signal_strength": 18,
                    "signal_strength_max": 31,
                },
            ],
        },
        "comm": {"pcu": {"num": 14, "level": 5}},
    }


LIVE = {
    "connection": {
        "mqtt_state": "connected",
        "auth_state": "ok",
        "prov_state": "configured",
        "sc_debug": "secret",
    },
    "tasks": {"task_id": "secret"},
}


def test_health_allows_only_diagnostic_fields():
    stamp = int(time.time()) - 21
    data = home(stamp)
    health = parse_health("A", data, LIVE)
    assert health.attributes == {
        "enlighten_connected": True,
        "local_reachable": True,
        "connection_method": "Ethernet",
        "plc_signal_level": 5,
        "mqtt_state": "connected",
        "auth_state": "ok",
        "prov_state": "configured",
        "wifi_signal_strength": 2,
        "wifi_signal_strength_max": 5,
        "cellular_signal_strength": 18,
        "cellular_signal_strength_max": 31,
    }
    assert health.reported == datetime.fromtimestamp(stamp, UTC)
    assert (
        health.timing["enlighten_report_age_seconds"]
        == int(health.received.timestamp()) - stamp
    )
    assert "secret" not in str(health)
    assert (
        parse_health("A", {"err": 1, **data}, {"connection": {"mqtt_state": "secret"}})
        is None
    )
    assert parse_health("A", {"network": {"web_comm": 1}}, None) is None
    data["network"]["interfaces"] = [
        None,
        {},
        {"carrier": True, "type": []},
        *data["network"]["interfaces"][:1] * 2,
        {
            "carrier": True,
            "type": "wifi",
            "signal_strength": 7,
            "signal_strength_max": 5,
        },
    ]
    data["comm"]["pcu"]["level"] = True
    assert parse_health("A", data, None).attributes == {
        "local_reachable": True,
        "enlighten_connected": True,
    }


def test_upload_without_network_status():
    stamp = int(time.time()) - 20
    sample = parse_health("A", {"network": {"last_enlighten_report_time": stamp}}, None)
    assert sample.reported == datetime.fromtimestamp(stamp, UTC)
    assert sample.attributes == {"local_reachable": True}


@pytest.mark.parametrize("stamp", [None, True, 0, -1, 10**20])
def test_bad_upload_does_not_simulate_new_report(stamp):
    reading = parse_health(
        "A",
        {"network": {"web_comm": False, "last_enlighten_report_time": stamp}},
        None,
    )
    assert reading.reported is None
    assert set(reading.timing) == {"last_local_communication_utc"}
    assert reading.attributes == {"local_reachable": True, "enlighten_connected": False}


async def test_gateway_health_expiry(caplog, monkeypatch):
    feed = HealthFeed()
    feed.subscribe(Mock(side_effect=ValueError("secret")))
    seen = []
    unsubscribe = feed.subscribe(lambda: seen.append(feed.sample))
    sample = parse_health("A", None, LIVE)
    schedule = Mock()
    with monkeypatch.context() as patch:
        patch.setattr(asyncio.get_running_loop(), "call_later", schedule)
        feed.publish(sample)
    delay, expire, value = schedule.call_args.args
    assert delay == 60
    expire(value)
    assert seen == [sample, None]
    unsubscribe()
    feed.publish(None)
    assert "secret" not in caplog.text


@pytest.mark.parametrize("enabled", [False, True])
async def test_gateway_entities(
    hass,
    config_entry,
    bind_loaded_enphase_entry,
    coordinator_factory,
    monkeypatch,
    enabled,
):
    coord = coordinator_factory(serials=[])
    coord.update_interval = None
    coord.last_update_success = True
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_LOCAL_GATEWAY_ENABLED: enabled}
    )
    bind_loaded_enphase_entry(coord)
    coord.config_entry = config_entry
    from custom_components.enphase_ev.export_limit_runtime import ExportLimitRuntime

    export = coord.export_limit_runtime = ExportLimitRuntime(coord)
    coord.inventory_runtime._set_type_device_buckets(
        {
            "envoy": {
                "count": 1,
                "devices": [{"name": "IQ Gateway", "serial_number": "A"}],
            }
        },
        ["envoy"],
    )
    identity = Mock(return_value=("A", False))
    monkeypatch.setattr(
        coord.inventory_view, "verified_primary_gateway_identity", identity
    )
    now = dt_util.utcnow().replace(microsecond=0)
    previous = now - timedelta(seconds=300)
    snapshot = {
        "total_devices": 2,
        "connected_devices": 2,
        "latest_reported": previous,
        "data_update_pending": True,
    }
    monkeypatch.setattr(coord, "gateway_inventory_summary", lambda: snapshot)
    component = EntityComponent(logging.getLogger(__name__), "sensor", hass)
    component._platforms["sensor"].config_entry = config_entry
    link = EnphaseGatewayConnectivityStatusSensor(coord)
    last = EnphaseGatewayLastReportedSensor(coord)
    last._attr_entity_registry_enabled_default = True
    link.entity_id = "sensor.test_gateway_connectivity"
    last.entity_id = "sensor.test_gateway_report"
    await component.async_add_entities([link, last])
    runtime = coord.live_status_runtime
    feed = runtime.gateway_health
    try:
        assert last.native_value == previous
        assert len(feed.listeners) == (2 if enabled else 0)
        if not enabled:
            return
        snapshot["oldest_connected"] = now - timedelta(days=1)
        feed.publish(parse_health("A", None, LIVE))
        state = hass.states.get(link.entity_id)
        assert state.state == "unknown"
        assert state.attributes["mqtt_state"] == "connected"
        assert state.attributes["local_reachable"] is True
        for monitoring in (True, False):
            export._local.monitor_only = monitoring
            export._publish()
            assert (
                hass.states.get(link.entity_id).attributes.get(
                    "local_monitoring_only", False
                )
                is monitoring
            )
        feed.publish(None)
        assert hass.states.get(link.entity_id).state == "unavailable"
        snapshot.pop("oldest_connected")
        partial = home(int(now.timestamp()))
        del partial["network"]["web_comm"]
        feed.publish(parse_health("A", partial, None))
        assert link.native_value == "Online"
        assert "enlighten_connected" not in link.extra_state_attributes
        assert link.extra_state_attributes["wifi_signal_strength"] == 2
        assert link.extra_state_attributes["plc_signal_level"] == 5
        assert last.native_value == now
        reading = parse_health("A", home(int(now.timestamp())), LIVE)
        feed.publish(reading)
        assert (
            hass.states.get(link.entity_id).attributes["connection_method"]
            == "Ethernet"
        )
        assert link.extra_state_attributes["data_update_pending"] is True
        assert link.native_value == "Online" and link.available
        coord.last_update_success = False
        coord.last_success_utc = None
        assert last.native_value == now and last.available
        coord.last_update_success = True
        assert hass.states.get(last.entity_id).attributes["source"] == "local_gateway"
        assert snapshot["latest_reported"] == previous
        feed.publish(parse_health("A", home(int(previous.timestamp()), False), LIVE))
        assert link.native_value == "Degraded"
        assert "source" not in last.extra_state_attributes
        snapshot["connected_devices"] = 0
        snapshot["unknown_connection_devices"] = 2
        assert link.native_value == "Offline"
        identity.return_value = ("B", False)
        assert "local_reachable" not in link.extra_state_attributes
        identity.return_value = ("A", False)
        runtime.sync_gateway(lambda: "A")
        assert feed.sample
        runtime.sync_gateway(lambda: "B")
        assert not feed.sample
        assert "local_reachable" not in hass.states.get(link.entity_id).attributes
        assert last.native_value == previous
    finally:
        feed.publish(None)
        await link.async_remove()
        await last.async_remove()
        assert not feed.listeners


@pytest.mark.parametrize("enabled", [True, False])
async def test_profile_and_export_diagnostics(
    hass,
    config_entry,
    coordinator_factory,
    bind_loaded_enphase_entry,
    monkeypatch,
    enabled,
):
    from unittest.mock import AsyncMock
    from custom_components.enphase_ev.const import OPT_GRID_PROFILE_CONTROLS_ENABLED
    from custom_components.enphase_ev.export_limit_runtime import ExportLimitRuntime
    from custom_components.enphase_ev.sensor import (
        EnphaseCurrentGridProfileSensor,
        EnphaseExportLimitSensor,
    )

    coord = coordinator_factory(serials=[])
    coord.update_interval = None
    coord.last_update_success = True
    hass.config_entries.async_update_entry(
        config_entry,
        options={
            OPT_LOCAL_GATEWAY_ENABLED: enabled,
            OPT_GRID_PROFILE_CONTROLS_ENABLED: True,
        },
    )
    bind_loaded_enphase_entry(coord)
    coord.config_entry = config_entry
    coord.export_limit_runtime = ExportLimitRuntime(coord)
    coord.grid_profile_runtime = Mock()
    coord.grid_profile_runtime.current_profile_available = True
    name = "AS/NZS 4777.2: 2020 Australia A Region"
    coord.grid_profile_runtime.current_profile_display.return_value = name + " (1.3.12)"
    coord.grid_profile_runtime.current_profile_attributes.side_effect = lambda: {
        "profile_id": "grid"
    }
    monkeypatch.setattr(
        coord.inventory_view, "matches_monitor", lambda serial: serial == "A"
    )
    monkeypatch.setattr(
        "custom_components.enphase_ev.sensor_base.inventory_type_available",
        lambda *_args: True,
    )
    component = EntityComponent(logging.getLogger(__name__), "sensor", hass)
    component._platforms["sensor"].config_entry = config_entry
    grid, export = EnphaseCurrentGridProfileSensor(coord), EnphaseExportLimitSensor(
        coord
    )
    grid.entity_id = "sensor.test_local_profile"
    export.entity_id = "sensor.test_local_export"
    await component.async_add_entities([grid, export])
    runtime = coord.live_status_runtime
    feed = runtime.scheduler_status
    try:
        assert len(feed.listeners) == (2 if enabled else 0)
        fetch = AsyncMock(
            return_value={
                "profile": {"profile_name": name},
                "events": ["PEL Active", "0"],
                "disco": {"status": "Closed"},
            }
        )
        await feed.poll("A", fetch)
        if enabled:
            fetch.assert_awaited_once()
            assert (
                hass.states.get(grid.entity_id).attributes["local_profile_name_matches"]
                is True
            )
            assert grid.extra_state_attributes["local_disconnect_state"] == "closed"
            assert export.extra_state_attributes["local_pel_active"] is False
            assert export.native_value is None
            runtime.sync_gateway(lambda: "A")
            assert feed.sample
            runtime.sync_gateway(lambda: "B")
            assert feed.sample is None
        else:
            fetch.assert_not_awaited()
        assert "local_pel_active" not in export.extra_state_attributes
        assert grid.extra_state_attributes == {"profile_id": "grid"}
    finally:
        await grid.async_remove()
        await export.async_remove()
        assert not feed.listeners
