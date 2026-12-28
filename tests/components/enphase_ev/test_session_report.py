"""Exercise historical reporting through the Home Assistant service registry."""

import asyncio
from datetime import UTC, datetime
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
async def enphase_session_reports(hass):
    async_setup_services(hass)
    devices = []
    bindings = []
    for sn in ("EVSE123", "EVSE456"):
        entry = MockConfigEntry(domain=DOMAIN, data={CONF_SITE_ID: sn}, unique_id=sn)
        entry.add_to_hass(hass)
        client = SimpleNamespace(session_history=AsyncMock(return_value=page()))
        coord = SimpleNamespace(
            inventory_view=SimpleNamespace(),
            site_id=sn,
            serials={sn},
            data={sn: {"sn": sn}},
            reported_site_timezone=ZONE,
            session_history=SessionHistoryManager(
                hass, lambda client=client: client, cache_ttl=600
            ),
            client=client,
        )
        bindings.append(
            (
                entry,
                entry.state,
                getattr(entry, "runtime_data", None),
                coord.session_history,
            )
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

    yield query, devices[0][1], devices[1][1], [d for d, _ in devices]
    for entry, state, runtime, history in bindings:
        pending = tuple(history._enrichment_tasks)
        history.clear()
        await asyncio.gather(*pending, return_exceptions=True)
        entry.runtime_data = runtime
        object.__setattr__(entry, "state", state)


async def test_target_and_range(hass, enphase_session_reports):
    query, first, second, ids = enphase_session_reports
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
    first.reported_site_timezone = "Invalid/Zone"
    with pytest.raises(HomeAssistantError):
        await query()


async def test_full_month_and_fold(enphase_session_reports, caplog):
    query, coord, _, _ = enphase_session_reports
    api = coord.client.session_history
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
    fold, crossing = result["sessions"]
    assert fold["authentication_type"] == "RFID" and fold["cost"] == 0
    assert fold["start"] == "2024-04-07T02:30:00+11:00"
    assert fold["end"] == "2024-04-07T02:30:00+10:00"
    assert crossing["authentication_type"] is None
    assert "secret" not in str(result) + caplog.text + str(
        coord.session_history.pagination_diagnostics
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
    assert coord.session_history.cache_key_count == 0
    assert coord.session_history.pagination_diagnostics == {}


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
async def test_costs(enphase_session_reports, changes, missing, mixed):
    query, coord, _, _ = enphase_session_reports
    coord.client.session_history.return_value = page(row(), row(2, **changes))
    result = await query()
    summary = result["summary"]
    assert summary["mixed_currencies"] == mixed
    assert summary["missing_or_unconfirmed_costs"] == missing
    assert summary["total_cost"] is None and not summary["cost_complete"]
    assert "secret" not in str(result)


async def test_missing_values(enphase_session_reports):
    query, coord, _, _ = enphase_session_reports
    coord.client.session_history.return_value = page(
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
        [page(row(endTime="2099-05-01T00:00:00Z"))],
        [page(row(startTime="2099-05-01T00:00:00Z", endTime=None))],
        [page(row(), offset=1)],
        [page(row(), offset=False)],
        [page(row(), timezone="UTC")],
        [page(row(startTime="2024-04-06T15:30:00+00:70"))],
        [page(row(startTime="2024-04-06T15:30:00+11:00[UTC]"))],
        [page(row(), more=True), page(row())],
        [page(row(), more=True), page()],
        [page(row(), row(sessionCost=123))],
        [
            page(
                row(activeChargeTime=0),
                row(startTime="2024-04-06T16:30:00Z", activeChargeTime=0),
            )
        ],
        [{"data": {"result": []}}],
        [page(more=True)],
        [page(row(i), more=True) for i in range(1, 41)],
    ],
)
async def test_reject_incomplete(enphase_session_reports, pages):
    query, coord, _, _ = enphase_session_reports
    coord.client.session_history.side_effect = pages
    with pytest.raises(HomeAssistantError) as error:
        await query()
    assert error.value.translation_key == "report_failed"
    assert coord.client.session_history.await_count == len(pages)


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
async def test_errors(enphase_session_reports, failure, caplog):
    query, coord, _, _ = enphase_session_reports
    coord.client.session_history.side_effect = failure
    with pytest.raises(HomeAssistantError) as error:
        await query()
    assert "secret" not in str(error.value) + caplog.text + str(
        coord.session_history.service_last_error
    )
    if isinstance(failure, (aiohttp.ClientResponseError, HttpUnauthorized)):
        assert (
            coord.session_history.capture_cooldown().until
            - asyncio.get_running_loop().time()
            > 3500
        )
        with pytest.raises(HomeAssistantError):
            await query()
        coord.client.session_history.assert_awaited_once()


@pytest.fixture
def enphase_history_barrier():
    entered = asyncio.Event()
    release = asyncio.Event()

    async def block():
        entered.set()
        await release.wait()

    return entered, release, block


@pytest.mark.parametrize("unload", [False, True])
async def test_share_and_unload(
    enphase_session_reports, unload, enphase_history_barrier
):
    query, coord, _, _ = enphase_session_reports
    entered, release, block = enphase_history_barrier

    async def wait(*args, **kwargs):
        await block()
        return page()

    coord.client.session_history.side_effect = wait
    tasks = [asyncio.create_task(query()) for _ in range(2)]
    await asyncio.wait_for(entered.wait(), 3)
    # Each service call awaits time zone resolution independently. The first
    # request reaching the API does not mean the second has joined it yet.
    async with asyncio.timeout(3):
        while coord.session_history._report.callers != 2:
            await asyncio.sleep(0)
    with pytest.raises(HomeAssistantError):
        await query("2024-04-01")
    assert len(coord.session_history._enrichment_tasks) == 1
    if unload:
        coord.session_history.clear()
    release.set()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    if unload:
        assert all(isinstance(r, asyncio.CancelledError) for r in results)
    else:
        assert results[0] == results[1] and results[0]["sessions"] == []
    coord.client.session_history.assert_awaited_once()


async def test_range_rejection_preserves_daily_history(enphase_session_reports):
    query, coord, _, _ = enphase_session_reports
    api = coord.client.session_history
    api.side_effect = [
        aiohttp.ClientResponseError(None, (), status=400),
        page(),
        page(row(activeChargeTime=3700)),
    ]
    with pytest.raises(HomeAssistantError):
        await query("2024-01-01")
    history = coord.session_history
    await history._async_fetch_sessions_today("EVSE123")
    assert api.await_count == 2
    assert history.cache_key_count == 1
    daily = history.pagination_diagnostics
    assert (await query())["summary"]["total_active_seconds"] is None
    await history._async_fetch_sessions_today("EVSE123")
    assert api.await_count == 3 and history.pagination_diagnostics == daily


async def test_server_error_blocks_serial(enphase_session_reports):
    query, coord, _, _ = enphase_session_reports
    coord.client.session_history.side_effect = aiohttp.ClientResponseError(
        None, (), status=503
    )
    for _ in range(2):
        with pytest.raises(HomeAssistantError):
            await query()
    coord.client.session_history.assert_awaited_once()


async def test_cancel_last_caller(enphase_session_reports):
    query, coord, _, _ = enphase_session_reports
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def pending(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    coord.client.session_history.side_effect = pending
    task = asyncio.create_task(query())
    await asyncio.wait_for(started.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(stopped.wait(), 3)


async def test_unknown_site_zone_and_spring_transition(enphase_session_reports):
    query, coord, _, _ = enphase_session_reports
    coord.reported_site_timezone = None
    with pytest.raises(HomeAssistantError):
        await query()
    coord.client.session_history.assert_not_called()
    coord.reported_site_timezone = ZONE
    coord.client.session_history.return_value = page(
        row(startTime="2024-10-05T15:30:00Z", endTime="2024-10-05T16:30:00Z")
    )
    result = await query("2024-10-06", "2024-10-06")
    assert result["sessions"][0]["end"] == "2024-10-06T03:30:00+11:00"
    assert result["summary"]["complete"]


async def test_read_crossing_midnight_stays_provisional(enphase_session_reports):
    query, coord, _, _ = enphase_session_reports

    async def fetch(*args, **kwargs):
        freezer.tick(2)
        return page(row())

    with freeze_time("2024-04-07T13:59:59Z", real_asyncio=True) as freezer:
        coord.client.session_history.side_effect = fetch
        summary = (await query())["summary"]
        assert not summary["complete"] and not summary["cost_complete"]
        assert summary["total_cost"] is None
        assert (await query())["summary"]["complete"]


async def test_annual_history_beyond_daily_page_limit(enphase_session_reports):
    query, coord, _, _ = enphase_session_reports
    api = coord.client.session_history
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


async def test_signed_cost_and_nonnegative_energy(enphase_session_reports):
    query, coord, _, _ = enphase_session_reports
    coord.client.session_history.return_value = page(
        row(sessionCost=-0.25, aggEnergyValue=-1), row(2, sessionCost=0.86)
    )
    result = await query()
    assert result["sessions"][0]["cost"] == -0.25
    assert result["summary"]["total_cost"] == 0.61
    assert result["summary"]["total_energy_kwh"] is None
    assert not result["summary"]["complete"]


async def test_enphase_report_zone_never_uses_ha_fallback(coordinator_factory):
    coord = coordinator_factory()
    assert coord.reported_site_timezone is None
    assert coord.site_timezone
    coord.inventory_state.cloud_metadata["timezone"] = ZONE
    assert coord.reported_site_timezone == ZONE


@pytest.mark.parametrize(
    "outcome", ["ok", "cancel", "cooldown", "limited", "rejected", "invalid"]
)
async def test_concurrent_enphase_daily_page(
    enphase_session_reports, monkeypatch, outcome, enphase_history_barrier
):
    query, coord, _, _ = enphase_session_reports
    history = coord.session_history
    api = coord.client.session_history
    monkeypatch.setattr(history, "_history_timezone", lambda: ZONE)
    entered, release, block = enphase_history_barrier

    async def fetch(*args, **kwargs):
        await block()
        if outcome in ("limited", "rejected"):
            raise aiohttp.ClientResponseError(
                None, (), status=429 if outcome == "limited" else 400, message="failed"
            )
        if outcome == "invalid":
            return None
        return page(row())

    api.side_effect = fetch
    report = asyncio.create_task(query())
    await asyncio.wait_for(entered.wait(), 3)
    daily = asyncio.create_task(
        history._async_fetch_sessions_today(
            "EVSE123", day_local=datetime(2024, 4, 7, 12, tzinfo=UTC)
        )
    )
    await asyncio.sleep(0)
    if outcome in ("cancel", "cooldown"):
        if outcome == "cooldown":
            history._note_service_unavailable("busy")
        report.cancel()
        with pytest.raises(asyncio.CancelledError):
            await report
    release.set()
    await daily
    if outcome == "ok":
        assert (await report)["summary"]["session_count"] == 1
    elif outcome in ("limited", "rejected", "invalid"):
        with pytest.raises(HomeAssistantError):
            await report
    if outcome == "limited":
        assert history.service_failures == 1
    assert api.await_count == (2 if outcome == "cancel" else 1)


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("daily_first", [True, False])
async def test_history_retry_deadlines_shared_both_ways(
    enphase_session_reports, status, daily_first
):
    query, coord, _, _ = enphase_session_reports
    api = coord.client.session_history
    api.side_effect = (
        HttpUnauthorized(retry_after="3600")
        if status == 401
        else aiohttp.ClientResponseError(
            SimpleNamespace(real_url="https://example.invalid"),
            (),
            status=status,
            headers={"Retry-After": "3600"},
        )
    )
    if daily_first:
        await coord.session_history._async_fetch_sessions_today("EVSE123")
    with pytest.raises(HomeAssistantError):
        await query("2024-04-01", "2024-04-30")
    if not daily_first:
        await coord.session_history._async_fetch_sessions_today("EVSE123")
    assert (
        coord.session_history.capture_cooldown().until
        - asyncio.get_running_loop().time()
        > 3500
    )
    api.assert_awaited_once()


async def test_report_joins_daily_read_started_before_midnight(
    enphase_session_reports, monkeypatch, enphase_history_barrier
):
    query, coord, _, _ = enphase_session_reports
    history = coord.session_history
    monkeypatch.setattr(history, "_history_timezone", lambda: ZONE)
    entered, release, block = enphase_history_barrier

    async def fetch(*args, **kwargs):
        await block()
        return page(row())

    coord.client.session_history.side_effect = fetch
    with freeze_time("2024-04-07T13:59:59Z", real_asyncio=True) as freezer:
        daily = asyncio.create_task(
            history._async_fetch_sessions_today(
                "EVSE123", day_local=datetime(2024, 4, 7, 12, tzinfo=UTC)
            )
        )
        await asyncio.wait_for(entered.wait(), 3)
        freezer.tick(2)
        original = history._fetch_history_page

        async def join(*args):
            release.set()
            return await original(*args)

        monkeypatch.setattr(history, "_fetch_history_page", join)
        result = await query()
        await daily
    assert result["summary"]["complete"] is False
    assert result["summary"]["total_cost"] is None
    coord.client.session_history.assert_awaited_once()


@pytest.mark.parametrize("currency", ["XXX", "UNK", "XTS", "ZZZ", []])
async def test_unknown_currency_never_qualifies_for_reimbursement(
    enphase_session_reports, currency
):
    query, coord, _, _ = enphase_session_reports
    coord.client.session_history.return_value = page(
        row(currency=currency, sessionCost=2.75)
    )
    result = await query()
    assert result["sessions"][0]["cost"] == 2.75
    assert result["summary"]["currency"] is None
    assert result["summary"]["total_cost"] is None
    assert not result["summary"]["cost_complete"]


@pytest.mark.parametrize("status", ["estimated", "COST_CALCULATED"])
async def test_numeric_history_strings(enphase_session_reports, status):
    query, coord, _, _ = enphase_session_reports
    coord.client.session_history.return_value = page(
        row(
            aggEnergyValue="1.2349",
            activeChargeTime="3600",
            sessionCost="3.51234",
            sessionCostState=status,
            costCalculated="Yes",
        )
    )
    result = await query()
    session = result["sessions"][0]
    assert session["cost_status"] == status
    assert session["cost"] == 3.51234
    assert session["cost_calculated"] is True
    assert result["summary"]["total_active_seconds"] == 3600
    assert result["summary"]["total_energy_kwh"] == 1.2349
    assert result["summary"]["total_cost"] == (
        None if status == "estimated" else 3.51234
    )


async def test_enphase_criteria_retry_blocks_other_charger_report(
    enphase_session_reports,
):
    query, coord, _, _ = enphase_session_reports
    coord.client.session_history_filter_criteria = AsyncMock(
        side_effect=aiohttp.ClientResponseError(
            SimpleNamespace(real_url="https://example.invalid"),
            (),
            status=503,
            headers={"Retry-After": "3600"},
        )
    )
    await coord.session_history._async_fetch_sessions_today("OTHER")
    with pytest.raises(HomeAssistantError):
        await query()
    assert (
        coord.session_history.capture_cooldown().until
        - asyncio.get_running_loop().time()
        > 3500
    )
    coord.client.session_history.assert_not_awaited()


async def test_enphase_future_start_rejected_in_site_zone(enphase_session_reports):
    query, coord, _, _ = enphase_session_reports
    with freeze_time("2024-04-06T13:00:00Z", real_asyncio=True):
        with pytest.raises(ServiceValidationError) as error:
            await query("2024-04-08", "2024-04-08")
        assert error.value.translation_key == "report_future"
        coord.client.session_history.assert_not_awaited()
        assert not (await query())["summary"]["complete"]
