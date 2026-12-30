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
    reader.last_timestamp = stamp + 1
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
    reports[AGGREGATE].update(Max_energy=10000, ENC_agg_avail_energy=2550)
    read = AsyncMock(side_effect=reports.__getitem__)
    refresh = AsyncMock()
    for start, latency, count in ((100, 0.5, 1), (105, 0.25, 1), (130, 0.1, 2)):
        _advance_meter_timestamp(reports)
        monkeypatch.setattr(
            "custom_components.enphase_ev.api_client.local_power.time",
            Mock(monotonic=lambda: start + latency, time=time.time),
        )
        await reader.sample(
            read, BATTERY_SITE, started=start, refresh_inventory=refresh
        )
        assert refresh.await_count == count
        assert sum(c.args == (AGGREGATE,) for c in read.await_args_list) == count
