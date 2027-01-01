"""Read-only gateway measurements and display handoff."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import time
from unittest.mock import AsyncMock, Mock

import pytest
from custom_components.enphase_ev.api_client.local_power import (
    AGGREGATE,
    BATTERIES,
    METERS,
    READINGS,
    PowerInventory,
    PowerReader,
)
from custom_components.enphase_ev.api_models import ALL_LIVE_FIELDS
from custom_components.enphase_ev.live_status import LiveStatusRuntime, LocalRelay

ROSTER = frozenset({"a", "b"})
BATTERY_SITE = PowerInventory(fields=ALL_LIVE_FIELDS, batteries=ROSTER)


@pytest.fixture
def iq_gateway_power_reports(iq_gateway_production_meter):
    stamp = int(time.time()) - 21
    return {
        METERS: [
            iq_gateway_production_meter,
            dict(
                eid=2,
                state="enabled",
                measurementType="net-consumption",
                meteringStatus="normal",
                statusFlags=[],
            ),
            dict(eid=3, state="disabled", measurementType="storage"),
        ],
        READINGS: [
            dict(eid=2, activePower=-759.3, timestamp=stamp),
            dict(eid=3, activePower=0, timestamp=0),
            dict(eid=1, activePower=1650.348, timestamp=stamp),
        ],
        BATTERIES: {
            "devices:": [
                dict(serial_num="a", real_power_mw=-396000),
                dict(serial_num="b", real_power_mw=16000),
            ]
        },
        AGGREGATE: {"agg_soc": 100},
    }


def _advance_meter_timestamp(reports):
    for item in reports[READINGS]:
        item["timestamp"] += 1


async def test_iq_gateway_local_power_measurements(iq_gateway_power_reports):
    reader = PowerReader()
    read = AsyncMock(side_effect=iq_gateway_power_reports.__getitem__)
    frame = await reader.sample(read, BATTERY_SITE)
    assert frame.solar_w == 1650.348
    assert frame.grid_w == -759.3
    assert frame.battery_w == -380
    assert frame.home_w == pytest.approx(511.048)
    assert frame.battery_charge_pct == 100
    assert await reader.sample(read, BATTERY_SITE) is None
    assert [c.args[0] for c in read.await_args_list] == [
        METERS,
        AGGREGATE,
        BATTERIES,
        READINGS,
        BATTERIES,
        READINGS,
    ]
    _advance_meter_timestamp(iq_gateway_power_reports)
    iq_gateway_power_reports[READINGS][0]["activePower"] = 10
    reader.charge = replace(reader.charge, expires_at=0)
    iq_gateway_power_reports[AGGREGATE]["agg_soc"] = 99
    frame = await reader.sample(read, BATTERY_SITE)
    assert frame.battery_charge_pct == 99
    assert frame.home_w == pytest.approx(1280.348)


@pytest.mark.parametrize(
    "fields", [{"solar_w"}, {"solar_w", "grid_w"}, {"solar_w", "home_w"}]
)
async def test_iq_gateway_without_battery(iq_gateway_power_reports, fields):
    read = AsyncMock(side_effect=iq_gateway_power_reports.__getitem__)
    frame = await PowerReader().sample(
        read, PowerInventory(fields=frozenset(fields), batteries=frozenset())
    )
    assert frame.battery_charge_pct is frame.battery_w is None
    assert [c.args[0] for c in read.await_args_list] == [METERS, READINGS]
    if "home_w" in fields:
        assert frame.home_w == pytest.approx(891.048)
    else:
        assert frame.home_w is None


@pytest.mark.parametrize(
    "bad",
    [
        lambda r: r[METERS][0].pop("eid"),
        lambda r: r[METERS][0].update(state="disabled"),
        lambda r: r[METERS][0].update(statusFlags=["error"]),
        lambda r: r[METERS][0].update(statusFlags=None),
        lambda r: r[METERS].append(r[METERS][0]),
        lambda r: r[READINGS][0].update(activePower=False),
        lambda r: r[READINGS][2].update(eid=True),
        lambda r: r[READINGS][0].update(activePower=-5000),
        lambda r: r[READINGS][0].update(timestamp=1),
        lambda r: r[READINGS].pop(),
        lambda r: r[READINGS].append(r[READINGS][0]),
        lambda r: [
            row.update(timestamp=time.time() - 100)
            for row in r[READINGS]
            if row["eid"] != 3
        ],
        lambda r: r[BATTERIES]["devices:"].pop(),
        lambda r: r[BATTERIES]["devices:"][1].update(serial_num="a"),
        lambda r: r[BATTERIES]["devices:"][1].update(real_power_mw=float("nan")),
        lambda r: r[AGGREGATE].update(agg_soc=101),
        lambda r: r[AGGREGATE].update(error="unavailable"),
    ],
)
async def test_iq_gateway_discard_invalid_frame(iq_gateway_power_reports, bad):
    bad(iq_gateway_power_reports)
    with pytest.raises(ValueError):
        await PowerReader().sample(
            AsyncMock(side_effect=iq_gateway_power_reports.__getitem__),
            BATTERY_SITE,
        )


@pytest.fixture
async def iq_gateway_power_frame(iq_gateway_power_reports):
    return await PowerReader().sample(
        AsyncMock(side_effect=iq_gateway_power_reports.__getitem__),
        BATTERY_SITE,
    )


async def test_iq_gateway_local_source_lifecycle(iq_gateway_power_frame):
    display = LiveStatusRuntime()
    frame = iq_gateway_power_frame
    publish = Mock()
    display.subscribe("grid_power", publish, Mock())
    display.set_local_power("site", frame)
    assert display.source == "local_gateway"
    assert display.mode_snapshot is None
    assert display.polled_state("battery_power") is None
    expiry = display._local_expiry
    display.set_local_power("site", frame)
    display.sync_gateway(lambda: "site")
    assert display.snapshot == frame
    display.sync_gateway(lambda: "other")
    assert expiry.cancelled()
    assert display.source == "polling"
    with display.defer_removal_fallback():
        display.set_local_power("site", frame)
    display.configure_fields(frozenset({"solar_w"}))
    assert display.snapshot is None
    assert publish.call_count == 3


@pytest.mark.parametrize("three_phase", [False, True])
async def test_gateway_clock_lead_requires_consistent_progress(
    iq_gateway_power_reports, monkeypatch, three_phase
):
    reports = iq_gateway_power_reports
    reader = PowerReader()
    read = AsyncMock(side_effect=reports.__getitem__)
    inventory = PowerInventory(
        fields=frozenset({"solar_w", "grid_w", "home_w"}), batteries=frozenset()
    )
    clock = Mock()
    monkeypatch.setattr(
        "custom_components.enphase_ev.api_client.local_power.time", clock
    )

    if three_phase:
        reports[METERS][1]["phaseCount"] = 3
        grid = reports[READINGS][0]
        del grid["activePower"]

    async def sample(elapsed, lead):
        clock.time.return_value = 1800000000 + elapsed
        for row in reports[READINGS]:
            row["timestamp"] = clock.time.return_value + lead
        if three_phase:
            grid["channels"] = [
                _phase(grid["timestamp"], eid=i, activePower=w)
                for i, w in enumerate((-800, 40, 0.7))
            ]
        return await reader.sample(read, inventory, started=100 + elapsed)

    assert await sample(0, 16.53) is None
    assert reader.clock.last_timestamp == 0
    frame = await sample(30, 20.31)
    assert frame.home_w == pytest.approx(891.048)
    assert frame.grid_w == -759.3
    assert frame.solar_w == 1650.348
    assert await sample(35, 15.31) is None
    assert await sample(60, 30) is None
    assert await sample(90, 30) is not None
    with pytest.raises(ValueError):
        await sample(120, 31)
    reader.invalidate()
    with pytest.raises(ValueError):
        await sample(125, 31)
    reader.invalidate()
    assert await sample(150, 1) is None
    assert await sample(150, 30) is None
    assert await sample(180, 0) is None
    assert await sample(210, 5) is not None
    assert await sample(240, 20) is None
    assert await sample(330, 20) is None
    assert await sample(360, 20) is not None
    with pytest.raises(ValueError):
        await sample(480, -61)


async def test_far_future_outlier_does_not_block_current_meter(
    iq_gateway_power_reports,
):
    reports = iq_gateway_power_reports
    read = AsyncMock(side_effect=reports.__getitem__)
    reader = PowerReader()
    stamp = int(time.time())
    for row in reports[READINGS]:
        row["timestamp"] = stamp + 86400
    for _ in range(2):
        with pytest.raises(ValueError):
            await reader.sample(read, BATTERY_SITE)
        reader.invalidate()
    for row in reports[READINGS]:
        row["timestamp"] = stamp
    assert await reader.sample(read, BATTERY_SITE) is not None


async def test_iq_gateway_stale_and_regressing_timestamps(iq_gateway_power_reports):
    read = AsyncMock(side_effect=iq_gateway_power_reports.__getitem__)
    reader = PowerReader()
    for item in iq_gateway_power_reports[READINGS]:
        item["timestamp"] = 10
    with pytest.raises(ValueError):
        await reader.sample(read, BATTERY_SITE)
    stamp = int(time.time()) - 5
    for item in iq_gateway_power_reports[READINGS]:
        item["timestamp"] = stamp
    reader.clock.last_timestamp = stamp + 1
    with pytest.raises(ValueError):
        await reader.sample(read, BATTERY_SITE)


async def test_iq_gateway_live_session_reschedules_local_poll_and_expiry(
    hass, iq_gateway_power_reports
):
    display = LiveStatusRuntime()
    display.configure_fields(frozenset({"solar_w"}))
    display.subscribe("current_production_power", Mock(), Mock())
    frame = await PowerReader().sample(
        AsyncMock(side_effect=iq_gateway_power_reports.__getitem__),
        PowerInventory(fields=display.local_power_fields, batteries=frozenset()),
    )
    display.set_local_power("site", frame)
    display.set_local_relay(
        LocalRelay.from_payload("site", {"mains_oper_state": "closed"})
    )
    relay_received = display._relay_received_at
    received = display._local_received_at
    assert display.local_power_interval == 30
    assert display._relay_expiry.when() == relay_received + 60
    assert display._local_expiry.when() == received + 60

    async def stream(*args):
        await asyncio.Event().wait()

    # A normal poll started six seconds ago. Switching to Live Power
    # should make the next read due immediately, without waiting 24 seconds.
    pending = asyncio.create_task(display.wait_for_local_poll(received - 6))
    await asyncio.sleep(0)
    assert not pending.done()
    assert display.start_live_power(hass, stream, "site")
    await asyncio.wait_for(pending, 1)
    assert display.local_power_interval == 5
    assert display._relay_expiry.when() == relay_received + 10
    assert display._local_expiry.when() == received + 10
    pending = asyncio.create_task(display.wait_for_local_poll(received))
    await asyncio.sleep(0)
    await display.async_stop()
    assert not pending.done()
    assert display.local_power_interval == 30
    assert display._relay_expiry.when() == relay_received + 60
    assert display._local_expiry.when() == received + 60
    assert display.snapshot is frame
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    display.clear_local_power()
    display.clear_local_relay()


async def test_transport_gap_preserves_deadlines_not_energy(iq_gateway_power_reports):
    reader = PowerReader()
    read = AsyncMock(side_effect=iq_gateway_power_reports.__getitem__)
    first = await reader.sample(read, BATTERY_SITE, started=0)
    reader.invalidate(keep_metadata=True)
    assert await reader.sample(read, BATTERY_SITE, started=5) is None
    for started in (10, 30, 300):
        read.reset_mock()
        _advance_meter_timestamp(iq_gateway_power_reports)
        frame = await reader.sample(read, BATTERY_SITE, started=started)
        assert frame.gateway_energy.epoch is not first.gateway_energy.epoch
        expected = [METERS] if started == 300 else []
        if started >= 30:
            expected.append(AGGREGATE)
        assert [c.args[0] for c in read.await_args_list] == [
            *expected,
            BATTERIES,
            READINGS,
        ]


async def test_iq_gateway_charge_cache_tracks_battery_roster(iq_gateway_power_reports):
    reader = PowerReader()
    read = AsyncMock(side_effect=iq_gateway_power_reports.__getitem__)
    await reader.sample(read, BATTERY_SITE)
    iq_gateway_power_reports[BATTERIES]["devices:"][1]["serial_num"] = "replacement"
    iq_gateway_power_reports[AGGREGATE]["agg_soc"] = 65
    replacement = PowerInventory(
        fields=ALL_LIVE_FIELDS, batteries=frozenset({"a", "replacement"})
    )
    with pytest.raises(ValueError):
        await reader.sample(read, replacement)
    _advance_meter_timestamp(iq_gateway_power_reports)
    frame = await reader.sample(read, replacement)
    assert frame.battery_charge_pct == 65


async def test_iq_gateway_conflicting_battery_roster():
    read = AsyncMock()
    with pytest.raises(ValueError):
        await PowerReader().sample(
            read,
            PowerInventory(
                fields=frozenset({"solar_w", "grid_w", "home_w"}), batteries=ROSTER
            ),
        )
    read.assert_not_awaited()


@pytest.mark.parametrize("trial", [False, True])
@pytest.mark.parametrize("change", ["gateway", "meters"])
async def test_iq_gateway_invalidates_hidden_mqtt_before_fallback(
    iq_gateway_power_frame, change, trial
):
    display = LiveStatusRuntime()
    frame = iq_gateway_power_frame
    display._sample_gateway = "old"
    display._sample = frame
    seen = []
    display.subscribe(
        "current_production_power", lambda: seen.append(display.source), Mock()
    )
    display.set_local_power("old", frame)
    if trial:
        display._snapshot = replace(frame, solar_w=988)
        display._session_gateway = "old"
        display._task = Mock()
        display._task.cancelling.return_value = False
        assert display.source == "live_status"
    if change == "gateway":
        display.sync_gateway(lambda: "new")
    else:
        display.configure_fields(frozenset({"solar_w"}))
    assert seen == ["local_gateway", "polling"]
    assert display.snapshot is None


async def test_iq_gateway_hidden_power_updates_only_modes(iq_gateway_power_frame):
    display = LiveStatusRuntime()
    publish = Mock()
    display.subscribe("grid_power", publish, Mock())
    display.set_local_power("site", iq_gateway_power_frame)
    publish_modes = Mock()
    display.subscribe_modes(publish_modes)
    display._sample = replace(iq_gateway_power_frame, grid_w=123)
    display._publish_mqtt_change()
    publish_modes.assert_called_once()
    display._snapshot = display._sample
    display.set_local_power("site", replace(iq_gateway_power_frame, grid_w=456))
    display.clear_local_power()
    publish.assert_called_once()


async def test_iq_gateway_sensor_joins_after_first_sample(iq_gateway_power_frame):
    display = LiveStatusRuntime()
    display.set_local_power("site", iq_gateway_power_frame)
    seen = []
    display.subscribe("grid_power", lambda: seen.append(display.source), Mock())
    assert display.frame_for("grid_power") is None
    display.set_local_power("site", replace(iq_gateway_power_frame, grid_w=450))
    assert seen == ["local_gateway"]
    display.clear_local_power()


async def test_gateway_energy_meters(iq_gateway_power_reports):
    """Read each direction from its configured meter, even with storage disabled."""
    reports = iq_gateway_power_reports
    grid, _, solar = reports[READINGS]
    solar.update(actEnergyDlvd=1000.25, actEnergyRcvd=42)
    grid.update(actEnergyDlvd=570.625, actEnergyRcvd=420.5)
    reader = PowerReader()
    read = AsyncMock(side_effect=reports.__getitem__)
    frame = await reader.sample(read, BATTERY_SITE)
    meters = frame.gateway_energy
    assert meters.solar_wh == 1000.25
    assert meters.imported_wh == 570.625
    assert meters.exported_wh == 420.5
    assert "gateway_energy" not in frame.as_dict()
    _advance_meter_timestamp(reports)
    solar["actEnergyDlvd"] = True
    grid.update(actEnergyDlvd=-1, actEnergyRcvd=0)
    second = await reader.sample(read, BATTERY_SITE)
    assert second.gateway_energy == replace(
        meters,
        timestamp=meters.timestamp + 1,
        solar_wh=None,
        imported_wh=None,
        exported_wh=0,
    )
    reader.invalidate()
    _advance_meter_timestamp(reports)
    assert (
        await reader.sample(read, BATTERY_SITE)
    ).gateway_energy.epoch is not meters.epoch


@pytest.mark.parametrize("index", [0, 2])
async def test_duplicate_report_still_requires_valid_power(
    iq_gateway_power_reports, index
):
    reader = PowerReader()
    read = AsyncMock(side_effect=iq_gateway_power_reports.__getitem__)
    assert await reader.sample(read, BATTERY_SITE)
    iq_gateway_power_reports[READINGS][index]["activePower"] = None
    with pytest.raises(ValueError):
        await reader.sample(read, BATTERY_SITE)


async def test_inventory_latency_does_not_shift_energy_poll(
    iq_gateway_power_reports, monkeypatch
):
    """Both caches use scheduled starts even if gateway latency varies."""
    reader = PowerReader()
    reports = iq_gateway_power_reports
    reports[AGGREGATE].update(
        Max_energy=10000, ENC_agg_avail_energy=2550, ENC_agg_backup_energy=2000
    )
    read = AsyncMock(side_effect=reports.__getitem__)
    devices = [
        dict(serial_num=serial, communicating=True, last_rpt_date=int(time.time()))
        for serial in ROSTER
    ]
    refresh = AsyncMock(
        side_effect=lambda: reader.battery_inventory.accept(
            [dict(type="ENCHARGE", devices=devices)]
        )
    )
    for start, latency, count in ((100, 0.5, 1), (105, 0.25, 1), (130, 0.1, 2)):
        _advance_meter_timestamp(reports)
        monkeypatch.setattr(
            "custom_components.enphase_ev.api_client.local_power.time",
            Mock(monotonic=lambda: start + latency, time=time.time),
        )
        sample = await reader.sample(
            read, BATTERY_SITE, started=start, refresh_inventory=refresh
        )
        assert sample.gateway_batteries.energy.available_kwh == 2.55
        assert sample.gateway_batteries.energy.reserved_kwh == 2
        assert refresh.await_count == count
        assert sum(c.args == (AGGREGATE,) for c in read.await_args_list) == count


def _phase(stamp, **kwargs):
    return dict(
        dict(
            timestamp=stamp,
            eid=10,
            activePower=940,
            voltage=235,
            freq=50,
            current=5,
            pwrFactor=0.8,
            apparentPower=1175,
            reactivePower=-705,
        ),
        **kwargs,
    )


@pytest.mark.parametrize("count", [1, 2, 3])
async def test_local_meter_channels(iq_gateway_power_reports, count):
    reports = iq_gateway_power_reports
    config = reports[METERS][0]
    config.update(phaseCount=count, phaseMode="three")
    solar = reports[READINGS][2]
    stamp = solar["timestamp"]
    solar.update(
        channels=[_phase(stamp, eid=10 + i) for i in range(count)]
        + [_phase(stamp, voltage=4) for _ in range(3 - count)],
        voltage=245,
        pwrFactor=-1,
    )
    reader = PowerReader()
    read = AsyncMock(side_effect=reports.__getitem__)
    frame = await reader.sample(read, BATTERY_SITE)
    assert frame.solar_w == solar["activePower"]
    production, consumption = reader.meter_samples
    assert (
        set(reader.meters)
        == {production.kind, consumption.kind}
        == {"production", "consumption"}
    )
    assert consumption.channels == ()
    assert production.reported.timestamp() == stamp
    assert [c.channel for c in production.channels] == list(range(1, count + 1))
    assert production.channels[0].voltage_v == 235
    assert production.channels[0].power_factor == 0.8
    assert production.phase_mode == "three"
    assert await reader.sample(read, BATTERY_SITE) is None
    assert [call.args[0] for call in read.await_args_list].count(METERS) == 1


@pytest.mark.parametrize(
    "change",
    [
        dict(voltage=False),
        dict(current=-1),
        dict(reactivePower=float("nan")),
        dict(activePower=True),
        dict(apparentPower=-5),
        dict(freq=0),
        dict(timestamp=1),
    ],
)
async def test_bad_channel_does_not_break_power(iq_gateway_power_reports, change):
    reports = iq_gateway_power_reports
    reports[METERS][0].update(phaseCount=1)
    solar = reports[READINGS][2]
    solar["channels"] = [_phase(solar["timestamp"], **change)]
    await _assert_only_aggregate_power(reports)


async def _add_meter_entities(hass, *entities, config_entry=None):
    import logging
    from homeassistant.helpers.entity_component import EntityComponent

    component = EntityComponent(logging.getLogger(__name__), "sensor", hass)
    component._platforms["sensor"].config_entry = config_entry
    for entity in entities:
        entity._attr_entity_registry_enabled_default = True
        entity.entity_id = f"sensor.test_{entity._meter_kind}_meter"
    await component.async_add_entities(list(entities))


async def test_meter_entity_overlay(
    hass,
    config_entry,
    bind_loaded_enphase_entry,
    coordinator_factory,
    iq_gateway_power_reports,
):
    from custom_components.enphase_ev.sensor_gateway import (
        EnphaseGatewayConsumptionMeterSensor,
        EnphaseGatewayProductionMeterSensor,
    )
    from custom_components.enphase_ev.const import OPT_LOCAL_GATEWAY_ENABLED

    coord = coordinator_factory(serials=[])
    coord.last_update_success = True
    coord.update_interval = None
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_LOCAL_GATEWAY_ENABLED: True}
    )
    bind_loaded_enphase_entry(coord)
    coord.config_entry = config_entry
    devices = [
        dict(
            name=f"{kind} Meter",
            channel_type=f"{kind.lower()}_meter",
            status="not_reporting",
            connected=False,
        )
        for kind in ("Production", "Consumption")
    ]
    coord.inventory_runtime._set_type_device_buckets(
        {"envoy": {"count": 2, "devices": devices}}, ["envoy"]
    )
    runtime = coord.live_status_runtime
    production = EnphaseGatewayProductionMeterSensor(coord)
    consumption = EnphaseGatewayConsumptionMeterSensor(coord)
    await _add_meter_entities(hass, production, consumption, config_entry=config_entry)
    assert hass.states.get(production.entity_id).state == "Not Reporting"
    reports = iq_gateway_power_reports
    grid, _, solar = reports[READINGS]
    for config in reports[METERS][:2]:
        config.update(phaseCount=1, phaseMode="three")
    stamp = solar["timestamp"]
    solar["channels"] = [
        _phase(stamp),
        _phase(stamp, voltage=2),
        _phase(stamp, voltage=6),
    ]
    grid["channels"] = [_phase(stamp, pwrFactor=-1)]
    reader = PowerReader()
    frame = await reader.sample(
        AsyncMock(side_effect=reports.__getitem__), BATTERY_SITE
    )
    coord.last_update_success = False
    coord.last_success_utc = None
    assert not production.available and not consumption.available
    runtime.set_local_power("site", frame, reader.meter_samples)
    assert production.available and consumption.available
    coord.last_update_success = True
    state = hass.states.get(production.entity_id)
    assert state.state == "Normal"
    attrs = state.attributes
    assert attrs["source"] == "local_gateway"
    assert attrs["connected"] is True
    assert attrs["last_reported_utc"] == reader.meter_samples[0].reported.isoformat()
    assert attrs["phase_count"] == 1
    assert attrs["phase_mode"] == "three"
    assert attrs["status_flags"] == []
    assert attrs["phase_measurements"] == [
        dict(
            channel=1,
            voltage_v=235,
            current_a=5,
            frequency_hz=50,
            active_power_w=940,
            apparent_power_va=1175,
            reactive_power_var=-705,
            power_factor=0.8,
        )
    ]
    assert (
        consumption.extra_state_attributes["phase_measurements"][0]["power_factor"]
        is None
    )
    assert devices[0]["connected"] is False
    for status, label in (("error", "Error"), ("warning", "Warning")):
        devices[0].update(status=status, statusText="Normal")
        assert production.native_value == label
        assert devices[0]["statusText"] == "Normal"
        mixed = production.extra_state_attributes
        assert mixed["status_text"] == label
        assert mixed["status_source"] == "cloud"
        assert mixed["connected"] is True
        assert mixed["phase_measurements"] == attrs["phase_measurements"]
    del devices[0]["statusText"]
    devices[0]["status"] = "not_reporting"
    runtime.sync_gateway(lambda: "replacement")
    assert hass.states.get(production.entity_id).state == "Not Reporting"
    assert "phase_measurements" not in hass.states.get(production.entity_id).attributes
    fault = replace(
        reader.meter_samples[0], flags=("phase_loss",), reported=None, channels=()
    )
    runtime.set_local_power("site", None, (fault,))
    assert production.native_value == "Warning"
    assert production.extra_state_attributes["status_flags"] == ["phase_loss"]
    assert "phase_measurements" not in production.extra_state_attributes
    assert consumption.native_value == "Not Reporting"
    assert production.extra_state_attributes["connected"] is None
    runtime.set_local_power("site", None, (replace(fault, status="offline"),))
    assert production.extra_state_attributes["connected"] is False
    runtime.set_local_power("site", None, (replace(fault, flags=("error",)),))
    assert production.native_value == "Error"
    assert production.extra_state_attributes["status_source"] == "local_gateway"
    runtime.set_local_power("site", None, (replace(fault, status="error"),))
    assert production.native_value == "Error"
    runtime.clear_local_power()
    assert hass.states.get(production.entity_id).state == "Not Reporting"
    assert "source" not in production.extra_state_attributes
    for entity in (production, consumption):
        await entity.async_remove()
    assert not runtime._meter_listeners


async def test_meter_without_local_runtime(hass, coordinator_factory):
    from custom_components.enphase_ev.sensor_gateway import (
        EnphaseGatewayProductionMeterSensor,
    )

    coord = coordinator_factory(serials=[])
    coord.update_interval = None
    entity = EnphaseGatewayProductionMeterSensor(coord)
    await _add_meter_entities(hass, entity)
    assert coord.live_status_runtime is None
    assert entity.extra_state_attributes == {}
    await entity.async_remove()


@pytest.mark.parametrize("count,second", [(2, 10), (1, 11), (2, False)])
async def test_ambiguous_channel_inventory(iq_gateway_power_reports, count, second):
    reports = iq_gateway_power_reports
    reports[METERS][0].update(phaseCount=count)
    solar = reports[READINGS][2]
    stamp = solar["timestamp"]
    solar["channels"] = [_phase(stamp), _phase(stamp, eid=second)]
    await _assert_only_aggregate_power(reports)


async def test_meter_listener_failure_and_expiry(iq_gateway_power_frame, caplog):
    from custom_components.enphase_ev.local_meters import GatewayMeter

    runtime = LiveStatusRuntime()
    seen = []
    runtime.subscribe_local_meters(Mock(side_effect=ValueError))
    runtime.subscribe_local_energy(lambda frame, _: seen.append(frame))
    sample = GatewayMeter("production", 1, "normal", (), "three", 1)
    runtime.set_local_power("site", iq_gateway_power_frame, (sample,))
    assert seen == [iq_gateway_power_frame]
    warning = "A meter entity rejected its state update"
    assert caplog.messages.count(warning) == 1
    runtime._local_received_at -= 61
    runtime._schedule_local_expiry()
    expired = asyncio.Event()
    runtime.subscribe_local_meters(expired.set)
    await asyncio.wait_for(expired.wait(), 2)
    assert not runtime.local_meters
    assert seen == [iq_gateway_power_frame, None]
    assert caplog.messages.count(warning) == 2


async def _assert_only_aggregate_power(reports):
    solar = reports[READINGS][2]
    reader = PowerReader()
    frame = await reader.sample(
        AsyncMock(side_effect=reports.__getitem__), BATTERY_SITE
    )
    assert frame.solar_w == solar["activePower"]
    assert reader.meter_samples[0].channels == ()


@pytest.mark.parametrize(
    "factor, expected", [(0.8, 0.8), (0.800001, None), (0.7, 0.7), (0.699999, None)]
)
async def test_power_factor_tolerance(iq_gateway_power_reports, factor, expected):
    reports = iq_gateway_power_reports
    reports[METERS][0].update(phaseCount=1)
    solar = reports[READINGS][2]
    solar["channels"] = [
        _phase(
            solar["timestamp"], activePower=750, apparentPower=1000, pwrFactor=factor
        )
    ]
    reader = PowerReader()
    await reader.sample(AsyncMock(side_effect=reports.__getitem__), BATTERY_SITE)
    assert reader.meter_samples[0].channels[0].power_factor == expected


async def test_meter_publication_deferred_during_unload(iq_gateway_power_frame):
    runtime = LiveStatusRuntime()
    write = Mock()
    runtime.subscribe_local_meters(write)
    runtime.set_local_power("site", iq_gateway_power_frame)
    write.reset_mock()
    with pytest.raises(RuntimeError), runtime.defer_removal_fallback():
        runtime.clear_local_power()
        write.assert_not_called()
        raise RuntimeError
    write.assert_called_once()


@pytest.mark.parametrize("missing", [False, True])
async def test_three_phase_without_controller(iq_gateway_power_reports, missing):
    from custom_components.enphase_ev.api_client.local_gateway_surface import (
        GatewayResourceMissing,
    )
    from custom_components.enphase_ev.local_battery_telemetry import SCHEDULER

    reports = iq_gateway_power_reports
    reports[AGGREGATE] = {}
    reports[SCHEDULER] = {"agg_soc": 57, "Num_of_enc": 2}
    reports[BATTERIES]["devices"] = reports[BATTERIES].pop("devices:")
    reports[METERS][1]["phaseCount"] = 3
    grid = reports[READINGS][0]
    del grid["activePower"]
    grid["channels"] = [
        _phase(grid["timestamp"], eid=i, activePower=w)
        for i, w in enumerate((1100, -500, 80))
    ]

    async def read(path):
        if missing and path == AGGREGATE:
            raise GatewayResourceMissing
        return reports[path]

    reader = PowerReader()
    frame = await reader.sample(read, BATTERY_SITE)
    assert frame.battery_charge_pct == 57
    assert frame.grid_w == 680
    assert reader.charge.energy.available_kwh is None
    grid["channels"][0]["timestamp"] -= 1
    with pytest.raises(ValueError):
        await PowerReader().sample(read, BATTERY_SITE)


async def test_live_power_accepts_only_fresh_matching_local_frames(
    hass, iq_gateway_power_frame
):
    runtime = LiveStatusRuntime()
    runtime.configure_fields(frozenset({"solar_w"}))
    runtime.subscribe("current_production_power", Mock(), Mock())

    async def silent(*args):
        await asyncio.Event().wait()

    assert runtime.start_live_power(hass, silent, "site")
    await asyncio.sleep(0)
    runtime.set_local_power("site", iq_gateway_power_frame)
    runtime._expire_display()
    assert runtime.live_power_active
    assert runtime.source == "local_gateway"
    assert runtime._expiry.when() == runtime._local_expiry.when()
    runtime._local_received_at -= 11
    runtime._schedule_local_expiry()
    runtime._expire_display()
    assert not runtime.has_local_power
    assert not runtime.live_power_active
    assert runtime.session_health["status"] == "stale"
    await runtime.async_stop()


@pytest.mark.parametrize(
    "scheduler",
    [
        {"err": "unavailable", "agg_soc": 60},
        {"error": "unavailable", "agg_soc": 60},
        {"agg_soc": 60, "Num_of_enc": 1},
        {"agg_soc": 60, "Num_of_enc": True},
        {},
        {"agg_soc": -1},
    ],
)
async def test_invalid_scheduler_cannot_supply_charge(
    iq_gateway_power_reports, scheduler
):
    from custom_components.enphase_ev.local_battery_telemetry import SCHEDULER

    reports = iq_gateway_power_reports
    reports[AGGREGATE] = {}
    reports[SCHEDULER] = scheduler
    reader = PowerReader()
    with pytest.raises(ValueError):
        await reader.sample(AsyncMock(side_effect=reports.__getitem__), BATTERY_SITE)
    assert reader.stage == "scheduler_charge"
    assert reader.charge is None


@pytest.mark.parametrize("key", ["devices", "devices:"])
@pytest.mark.parametrize(
    "failure",
    [
        {"err": True},
        {"error": "unavailable"},
        {"Num_of_enc": 1},
        {"devices": [], "devices:": []},
    ],
)
async def test_battery_power_rejects_conflicting_report(
    iq_gateway_power_reports, key, failure
):
    reports = iq_gateway_power_reports
    devices = reports[BATTERIES]["devices:"]
    reports[BATTERIES] = {key: devices, **failure}
    reader = PowerReader()
    with pytest.raises(ValueError):
        await reader.sample(AsyncMock(side_effect=reports.__getitem__), BATTERY_SITE)
    assert reader.stage == "battery_power"
    assert reader.clock.last_timestamp == 0
