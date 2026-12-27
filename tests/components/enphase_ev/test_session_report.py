"""Exercise historical reporting through the Home Assistant service registry."""

import asyncio
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock

import aiohttp
import pytest
from freezegun import freeze_time
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant.common import MockConfigEntry

from custom_components.enphase_ev.api import Unauthorized, SessionHistoryUnavailable
from custom_components.enphase_ev.api_client.errors import HttpUnauthorized
from custom_components.enphase_ev.const import CONF_SITE_ID, DOMAIN
from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData
from custom_components.enphase_ev.services import async_setup_services
from custom_components.enphase_ev.session_history import SessionHistoryManager

ACTION = "get_charging_sessions"
DAY = "2024-04-07"
ZONE = "Australia/Melbourne"


def row(i=1, **values):
    return dict(
        {
            "sessionId": i,
            "startTime": "2024-04-06T15:30:00Z[UTC]",
            "endTime": "2024-04-06T16:30:00Z",
            "activeChargeTime": 3600,
            "aggEnergyValue": 1.23456,
            "sessionCost": 0,
            "currency": "AUD",
            "costCalculated": True,
            "sessionCostState": "COST_CALCULATED",
            "authType": "RFID",
            "authIdentifier": "secret",
            "authToken": "secret",
        },
        **values
    )


def page(*rows, more=False, **echo):
    return {"data": {"result": list(rows), "hasMore": more, **echo}}


@pytest.fixture
def reports(hass):
    async_setup_services(hass)
    devices = []
    for sn in ("EVSE123", "EVSE456"):
        entry = MockConfigEntry(domain=DOMAIN, data={CONF_SITE_ID: sn}, unique_id=sn)
        entry.add_to_hass(hass)
        client = SimpleNamespace(session_history=AsyncMock(return_value=page()))
        coord = SimpleNamespace(
            site_id=sn,
            serials={sn},
            data={sn: {"sn": sn}},
            battery_timezone=None,
            inventory_state=SimpleNamespace(cloud_metadata={"timezone": ZONE}),
            session_history=SessionHistoryManager(
                hass, lambda client=client: client, cache_ttl=600
            ),
            client=client,
        )
        entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
        object.__setattr__(entry, "state", ConfigEntryState.LOADED)
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, sn)}
        )
        devices.append((device.id, coord))

    async def query(start=DAY, end=DAY, device=devices[0][0]):
        return await hass.services.async_call(
            DOMAIN,
            ACTION,
            {"device_id": device, "start_date": start, "end_date": end},
            blocking=True,
            return_response=True,
        )

    return query, devices[0][1], devices[1][1], [d for d, _ in devices]


async def test_target_and_range(hass, reports):
    query, first, second, ids = reports
    assert hass.services.supports_response(DOMAIN, ACTION) == SupportsResponse.ONLY
    for device in [ids, "unknown"]:
        with pytest.raises(ServiceValidationError):
            await query(device=device)
    for start, end in [
        ("2024-02-30", DAY),
        ("20240407", DAY),
        (DAY, "2024-04-06"),
        ("2024-01-01", "2025-01-01"),
    ]:
        with pytest.raises(ServiceValidationError):
            await query(start, end)
    first.client.session_history.assert_not_called()
    result = await query("2024-01-01", "2024-12-31", ids[1])
    second.client.session_history.assert_awaited_once_with(
        "EVSE456",
        start_date="01-01-2024",
        end_date="31-12-2024",
        offset=0,
        limit=50,
        timezone=ZONE,
        request_id=ANY,
    )
    assert result["sessions"] == []
    assert result["summary"]["total_energy_kwh"] == 0
    assert result["summary"]["total_cost"] is None
    first.battery_timezone = "Invalid/Zone"
    with pytest.raises(HomeAssistantError):
        await query()


async def test_full_month_and_fold(reports, caplog):
    query, c, _, _ = reports
    api = c.client.session_history
    overnight = row(
        2,
        startTime="2024-04-30T13:59:00Z",
        endTime="2024-04-30T15:00:00Z",
        sessionCost=1.4567,
        authType="secret",
    )
    api.side_effect = [
        page(row(), overnight, more=True),
        page(
            overnight,
            row(3, startTime="2024-04-30T14:00:00Z", endTime=None),
            row(4, startTime="2024-03-31T12:59:59Z"),
            offset=2,
        ),
    ]
    result = await query("2024-04-01", "2024-04-30")
    api.assert_awaited_with(
        "EVSE123",
        start_date="01-04-2024",
        end_date="30-04-2024",
        offset=2,
        limit=50,
        timezone=ZONE,
        request_id=ANY,
    )
    assert api.await_count == 2
    a, b = result["sessions"]
    assert a["authentication_type"] == "RFID" and a["cost"] == 0
    assert a["start"] == "2024-04-07T02:30:00+11:00"
    assert a["end"] == "2024-04-07T02:30:00+10:00"
    assert b["authentication_type"] is None
    assert "secret" not in str(result) + caplog.text + str(
        c.session_history.pagination_diagnostics
    )
    assert result["summary"] == dict(
        start_date="2024-04-01",
        end_date="2024-04-30",
        timezone=ZONE,
        session_count=2,
        complete=True,
        total_energy_kwh=2.46912,
        total_active_seconds=7200,
        total_cost=1.4567,
        currency="AUD",
        cost_complete=True,
        missing_or_unconfirmed_costs=0,
        mixed_currencies=False,
    )
    assert c.session_history.cache_key_count == 0
    assert c.session_history.pagination_diagnostics == {}


@pytest.mark.parametrize(
    "changes,missing,mixed",
    [
        (dict(sessionCost=None), 1, False),
        (dict(sessionCostState="PENDING"), 1, False),
        (dict(costCalculated=False), 1, False),
        (dict(currency=None), 0, False),
        (dict(currency="EUR"), 0, True),
        (dict(sessionCostState="secret"), 1, False),
        (dict(sessionCost=True), 1, False),
        (dict(endTime=None), 0, False),
    ],
)
async def test_costs(reports, changes, missing, mixed):
    query, c, _, _ = reports
    c.client.session_history.return_value = page(row(), row(2, **changes))
    result = await query()
    summary = result["summary"]
    assert summary["mixed_currencies"] == mixed
    assert summary["missing_or_unconfirmed_costs"] == missing
    assert summary["total_cost"] is None and not summary["cost_complete"]
    assert "secret" not in str(result)


async def test_missing_values(reports):
    query, c, _, _ = reports
    c.client.session_history.return_value = page(
        row(activeChargeTime=-1, aggEnergyValue="unknown")
    )
    summary = (await query())["summary"]
    assert not summary["complete"]
    assert summary["total_active_seconds"] is summary["total_energy_kwh"] is None
    assert summary["total_cost"] == 0


@pytest.mark.parametrize(
    "pages",
    [
        [page(row(startTime=DAY))],
        [page(row(startTime=True))],
        [page(row(startTime="2024-04-07T00:00:00Z"))],
        [page(row(sessionId=None))],
        [page(row(startTime=None))],
        [page(row(endTime="bad"))],
        [page(row(), offset=1)],
        [page(row(), more=True), page(row())],
        [page(row(), more=True), page()],
        [page(row(), row(sessionCost=123))],
        [{"data": {"result": []}}],
        [page(more=True)],
        [page(row(i), more=True) for i in range(1, 41)],
    ],
)
async def test_reject_incomplete(reports, pages):
    query, c, _, _ = reports
    c.client.session_history.side_effect = pages
    with pytest.raises(HomeAssistantError) as error:
        await query()
    assert error.value.translation_key == "report_failed"
    assert c.client.session_history.await_count == len(pages)


@pytest.mark.parametrize(
    "failure",
    [
        Unauthorized("secret"),
        HttpUnauthorized(retry_after="3600"),
        TimeoutError("secret"),
        SessionHistoryUnavailable("secret"),
        aiohttp.ClientResponseError(
            None, (), status=429, headers={"Retry-After": "3600"}, message="secret"
        ),
    ],
)
async def test_errors(reports, failure, caplog):
    query, c, _, _ = reports
    c.client.session_history.side_effect = failure
    with pytest.raises(HomeAssistantError) as error:
        await query()
    assert "secret" not in str(error.value) + caplog.text + str(
        c.session_history.service_last_error
    )
    if isinstance(failure, (aiohttp.ClientResponseError, HttpUnauthorized)):
        assert (
            c.session_history.capture_cooldown().until
            - asyncio.get_running_loop().time()
            > 3500
        )
        with pytest.raises(HomeAssistantError):
            await query()
        c.client.session_history.assert_awaited_once()


@pytest.mark.parametrize("unload", [False, True])
async def test_share_and_unload(reports, unload):
    query, c, _, _ = reports
    entered = asyncio.Event()
    release = asyncio.Event()

    async def wait(*args, **kwargs):
        entered.set()
        await release.wait()
        return page()

    c.client.session_history.side_effect = wait
    tasks = [asyncio.create_task(query()) for _ in range(2)]
    await asyncio.wait_for(entered.wait(), 3)
    with pytest.raises(HomeAssistantError):
        await query("2024-04-01")
    assert len(c.session_history._enrichment_tasks) == 1
    if unload:
        c.session_history.clear()
    release.set()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    if unload:
        assert all(isinstance(r, asyncio.CancelledError) for r in results)
    else:
        assert results[0] == results[1] and results[0]["sessions"] == []
    c.client.session_history.assert_awaited_once()


async def test_range_rejection_preserves_daily_history(reports):
    query, c, _, _ = reports
    api = c.client.session_history
    api.side_effect = [
        aiohttp.ClientResponseError(None, (), status=400),
        page(),
        page(row(activeChargeTime=3700)),
    ]
    with pytest.raises(HomeAssistantError):
        await query("2024-01-01")
    history = c.session_history
    await history._async_fetch_sessions_today("EVSE123")
    assert api.await_count == 2
    assert history.cache_key_count == 1
    daily = history.pagination_diagnostics
    assert (await query())["summary"]["total_active_seconds"] is None
    await history._async_fetch_sessions_today("EVSE123")
    assert api.await_count == 3 and history.pagination_diagnostics == daily


async def test_server_error_blocks_serial(reports):
    query, c, _, _ = reports
    c.client.session_history.side_effect = aiohttp.ClientResponseError(
        None, (), status=503
    )
    for _ in range(2):
        with pytest.raises(HomeAssistantError):
            await query()
    c.client.session_history.assert_awaited_once()


async def test_cancel_last_caller(reports):
    query, c, _, _ = reports
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def pending(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    c.client.session_history.side_effect = pending
    task = asyncio.create_task(query())
    await asyncio.wait_for(started.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(stopped.wait(), 3)


async def test_unknown_site_zone_and_spring_transition(reports):
    query, c, _, _ = reports
    c.inventory_state.cloud_metadata.clear()
    with pytest.raises(HomeAssistantError):
        await query()
    c.client.session_history.assert_not_called()
    c.battery_timezone = ZONE
    c.client.session_history.return_value = page(
        row(startTime="2024-10-05T15:30:00Z", endTime="2024-10-05T16:30:00Z")
    )
    result = await query("2024-10-06", "2024-10-06")
    assert result["sessions"][0]["end"] == "2024-10-06T03:30:00+11:00"
    assert result["summary"]["complete"]


async def test_read_crossing_midnight_stays_provisional(reports):
    query, c, _, _ = reports

    async def fetch(*args, **kwargs):
        freezer.tick(2)
        return page(row())

    with freeze_time("2024-04-07T13:59:59Z", real_asyncio=True) as freezer:
        c.client.session_history.side_effect = fetch
        summary = (await query())["summary"]
        assert not summary["complete"] and not summary["cost_complete"]
        assert summary["total_cost"] is None
        assert (await query())["summary"]["complete"]


async def test_annual_history_beyond_daily_page_limit(reports):
    query, c, _, _ = reports
    api = c.client.session_history
    api.side_effect = [
        page(
            *(row(i) for i in range(offset, offset + 50)),
            offset=offset,
            more=offset < 250
        )
        for offset in range(0, 300, 50)
    ]
    summary = (await query("2024-01-01", "2024-12-31"))["summary"]
    assert summary["session_count"] == 300
    assert summary["total_active_seconds"] == 1080000
    assert [call.kwargs["offset"] for call in api.await_args_list] == list(
        range(0, 300, 50)
    )
