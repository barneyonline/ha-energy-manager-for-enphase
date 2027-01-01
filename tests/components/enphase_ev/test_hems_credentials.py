"""HEMS recovery uses only entry credentials and never invokes password login."""

import json
from unittest.mock import AsyncMock

import pytest

from custom_components.enphase_ev import api, diagnostics
from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData
from .api_test_helpers import FakeResponse, FakeSession, make_token
from .test_heatpump_runtime import (
    _seed_heatpump_auth_test_topology,
    _site_today_payload,
)

pytestmark = pytest.mark.no_enphase_session_stubs

ACCOUNT = "synthetic-account"
FUTURE = 4102444800
MANAGER = make_token({"user_id": ACCOUNT, "exp": FUTURE})
ACCESS = make_token({"data": {"userId": ACCOUNT}, "exp": FUTURE})
EXPIRED = make_token({"user_id": ACCOUNT, "exp": 1})
OTHER = make_token({"user_id": "other", "exp": FUTURE})
CONFLICT = make_token({"user_id": ACCOUNT, "data": {"userId": "other"}, "exp": FUTURE})


class HemsRead:
    """Exercise the real client against scripted responses and observe login attempts."""

    def __init__(self, manager, access, *statuses):
        self.session = FakeSession(
            [FakeResponse(status=status, json_body={"data": {}}) for status in statuses]
        )
        self.login = AsyncMock(return_value=True)
        cookie = f"enlighten_manager_token_production={manager}" if manager else ""
        self.client = api.EnphaseEVClient(
            self.session, "SITE", access, cookie, reauth_callback=self.login
        )

    async def assert_rejected_once(self, request):
        with pytest.raises(api.Unauthorized):
            await request
        assert len(self.session.calls) == 1
        self.login.assert_not_awaited()


@pytest.mark.parametrize(
    "manager,access,expected",
    [
        (EXPIRED, ACCESS, ACCESS),
        (make_token({"user_id": ACCOUNT}), ACCESS, ACCESS),
        (EXPIRED, OTHER, None),
        (EXPIRED, CONFLICT, None),
        (EXPIRED, EXPIRED, None),
        (None, EXPIRED, None),
        (None, ACCESS, ACCESS),
        (None, "opaque", "opaque"),
        ("opaque", ACCESS, "opaque"),
        (MANAGER, ACCESS, MANAGER),
    ],
)
async def test_initial_bearer(manager, access, expected):
    read = HemsRead(manager, access, 200)
    await read.client.hems_devices()
    headers = read.session.calls[0][2]["headers"]
    assert headers.get("Authorization") == (f"Bearer {expected}" if expected else None)
    assert headers.get("username") == (
        ACCOUNT if expected in (MANAGER, ACCESS) else None
    )
    assert read.client.scheduler_bearer() == manager
    read.login.assert_not_awaited()


@pytest.mark.parametrize(
    "method,args,kwargs",
    [
        ("hems_devices", (), {}),
        ("hems_heatpump_state", ("HP",), {}),
        (
            "hems_energy_consumption",
            (),
            {"start_at": "2026-12-22", "end_at": "2026-12-23", "timezone": "UTC"},
        ),
    ],
)
async def test_retry_only_one_read_with_distinct_account_bound_access(
    method, args, kwargs
):
    read = HemsRead(MANAGER, ACCESS, 401, 200)
    await getattr(read.client, method)(*args, **kwargs)
    first, second = read.session.calls
    assert first[:2] == second[:2]
    assert first[0] == "GET"
    original = first[2]["headers"]
    retry = second[2]["headers"]
    assert original["Authorization"] == f"Bearer {MANAGER}"
    assert retry["Authorization"] == f"Bearer {ACCESS}"
    assert retry["username"] == ACCOUNT
    assert retry["requestId"] != original["requestId"]
    assert retry["Cookie"] == original["Cookie"]
    assert read.client.scheduler_bearer() == MANAGER
    read.login.assert_not_awaited()


@pytest.mark.parametrize(
    "manager,access",
    [
        (MANAGER, MANAGER),
        (MANAGER, EXPIRED),
        (MANAGER, OTHER),
        (MANAGER, CONFLICT),
        (MANAGER, None),
        (MANAGER, "opaque"),
        ("opaque", ACCESS),
        (None, ACCESS),
        (MANAGER, make_token({"user_id": ACCOUNT})),
        (EXPIRED, ACCESS),
    ],
)
async def test_no_unsafe_retry(manager, access):
    read = HemsRead(manager, access, 401)
    await read.assert_rejected_once(read.client.hems_devices())


@pytest.mark.parametrize("delay", ["120", "invalid"])
async def test_retry_after_prevents_retry(delay):
    read = HemsRead(MANAGER, ACCESS, 401)
    read.session._responses[0].headers["Retry-After"] = delay
    await read.assert_rejected_once(read.client.hems_devices())


async def test_credentials_replaced_during_request(monkeypatch):
    read = HemsRead(MANAGER, ACCESS, 401)
    request = read.session.request

    def rotate(*args, **kwargs):
        read.client.update_credentials(cookie="session=changed")
        return request(*args, **kwargs)

    monkeypatch.setattr(read.session, "request", rotate)
    await read.assert_rejected_once(read.client.hems_devices())


@pytest.mark.parametrize(
    "method,host,allow_replay",
    [
        ("POST", "hems-integration.enphaseenergy.com", True),
        ("GET", "hems-integration.enphaseenergy.com", False),
        ("GET", "other.invalid", True),
    ],
)
async def test_retry_scope(method, host, allow_replay):
    read = HemsRead(MANAGER, ACCESS, 401)
    await read.assert_rejected_once(
        read.client._json(
            method,
            f"https://{host}/api/v1/hems/SITE/hems-devices",
            headers=read.client._hems_headers,
            allow_reauth=False,
            allow_replay=allow_replay,
            hems_token_fallback=True,
        ),
    )


async def test_credentials_changed_during_response_cleanup(monkeypatch):
    read = HemsRead(MANAGER, ACCESS, 401)

    async def rotate(response, *args):
        read.client.update_credentials(eauth=OTHER)

    monkeypatch.setattr(FakeResponse, "__aexit__", rotate)
    await read.assert_rejected_once(read.client.hems_devices())
    assert not read.client._hems_credential_diagnostics["fallback_attempted"]


async def test_retry_builds_username_from_selected_bearer():
    manager = make_token({"user_id": f" {ACCOUNT} ", "exp": FUTURE})
    read = HemsRead(manager, ACCESS, 401, 200)
    await read.client.hems_devices()
    first, retry = read.session.calls
    assert first[2]["headers"]["username"] == f" {ACCOUNT} "
    assert retry[2]["headers"]["username"] == ACCOUNT


async def test_successful_alternate_restores_inventory(coordinator_factory):
    read = HemsRead(MANAGER, ACCESS, 401, 200)
    read.session._responses[-1]._json_body = {
        "data": {
            "hems-devices": {
                "heat-pump": [{"device-uid": "HP-1", "device-type": "HEAT_PUMP"}]
            }
        }
    }
    coord = coordinator_factory(client=read.client)
    coord._hems_auth_failure_count = 2
    read.client._hems_site_supported = True
    await coord.inventory_runtime._async_refresh_hems_devices(force=True)
    assert coord._hems_auth_failure_count == 0
    assert coord._hems_auth_last_success_utc is not None
    assert not coord._hems_auth_circuit_active()
    assert len(read.session.calls) == 2
    read.login.assert_not_awaited()


async def test_missing_energy_split_does_not_reset_failures(coordinator_factory):
    coord = coordinator_factory(serials=[])
    _seed_heatpump_auth_test_topology(coord)
    coord.client.pv_system_today = AsyncMock(return_value=_site_today_payload(100.0))
    coord.client.hems_energy_consumption = AsyncMock(return_value=None)
    coord._hems_auth_failure_count = 2
    await coord.heatpump_runtime._async_refresh_heatpump_daily_consumption(force=True)
    coord.client.hems_energy_consumption.assert_awaited_once()
    assert coord._hems_auth_failure_count == 2
    assert coord._hems_auth_last_success_utc is None


async def test_failed_retry_opens_circuit_and_exports_safe_selection(
    hass, config_entry, coordinator_factory, caplog
):
    read = HemsRead(MANAGER, ACCESS, 401, 401)
    coord = coordinator_factory(client=read.client)
    config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    before = await diagnostics.async_get_config_entry_diagnostics(hass, config_entry)
    assert (
        before["coordinator"]["hems_credential_selection"]["source"] == "not_attempted"
    )
    read.client._hems_site_supported = True
    await coord.inventory_runtime._async_refresh_hems_devices(force=True)
    assert coord._hems_auth_failure_count == 1
    assert coord._hems_auth_circuit_active()
    assert len(read.session.calls) == 2
    read.login.assert_not_awaited()
    exported = await diagnostics.async_get_config_entry_diagnostics(hass, config_entry)
    heatpump = exported["coordinator"]["heatpump_runtime"]
    assert heatpump["last_hems_success_utc"] is None
    assert heatpump["session_renewal"]["last_outcome"] == "not_attempted"
    selection = exported["coordinator"]["hems_credential_selection"]
    assert set(selection["candidates"]) == {"stored_manager", "stored_access"}
    assert "retained_candidate_excluded" not in selection
    assert selection["source"] == "stored_access"
    assert selection["fallback_attempted"] is True
    assert selection["account_match"] == "match"
    assert selection["candidates"]["stored_manager"]["expiry"] == "not_expired"
    assert selection["candidates"]["stored_access"]["expiry"] == "not_expired"
    for secret in (MANAGER, ACCESS, ACCOUNT):
        assert secret not in json.dumps(exported) + caplog.text


@pytest.mark.parametrize("status", [200, 404])
async def test_events_do_not_reset_hems_failures(
    status, coordinator_factory, monkeypatch
):
    coord = coordinator_factory(serials=[])
    _seed_heatpump_auth_test_topology(coord)
    runtime = coord.heatpump_runtime
    for name in (
        "_async_refresh_heatpump_runtime_state",
        "_async_refresh_heatpump_daily_consumption",
        "_async_refresh_heatpump_power",
    ):
        monkeypatch.setattr(runtime, name, AsyncMock())
    read = HemsRead(MANAGER, ACCESS, status)
    coord.client.heat_pump_events_json = read.client.heat_pump_events_json
    coord.client.show_livestream = None
    coord._hems_auth_failure_count = 5
    coord._hems_auth_last_success_utc = None
    await runtime.async_ensure_heatpump_runtime_diagnostics(force=True)
    assert "Authorization" not in read.session.calls[0][2]["headers"]
    assert coord._hems_auth_last_success_utc is None
    assert coord._hems_auth_failure_count == 5


@pytest.mark.parametrize(
    "old,expiry,changed,expected",
    [
        (ACCESS, FUTURE, False, ACCESS),
        (ACCESS, None, False, ACCESS),
        (ACCESS, 1, False, None),
        (OTHER, FUTURE, False, None),
        (None, None, False, None),
        (EXPIRED, FUTURE, False, None),
        (ACCESS, FUTURE, True, None),
    ],
)
async def test_cookie_only_refresh_keeps_only_same_session_access(
    coordinator_factory, monkeypatch, old, expiry, changed, expected
):
    from custom_components.enphase_ev.api_models import AuthTokens

    read = HemsRead(MANAGER, old)
    coord = coordinator_factory(client=read.client)
    coord._email = "user@example.invalid"
    coord._stored_password = "synthetic"
    cookie = read.client._cookie
    coord._tokens = AuthTokens(cookie, "session", old, expiry)
    if old is None:
        coord._hems_auth_failure_count = 2
    refreshed = AuthTokens(cookie, "different" if changed else "session")
    monkeypatch.setattr(
        "custom_components.enphase_ev.auth_refresh_runtime.async_authenticate",
        AsyncMock(return_value=(refreshed, [])),
    )
    assert not await coord.auth_refresh_runtime.async_run_auto_refresh()
    if old is None:
        assert coord._hems_auth_failure_count == 2
        assert coord.auth_refresh_runtime.token_retry_state()["pending"] is False
    coord.auth_refresh_runtime.cancel_pending_refresh()
    assert coord._auth_refresh_last_failure_reason == "token_unavailable"
    assert coord._auth_refresh_failure_count == 1
    assert coord._auth_refresh_success_count == 0
    assert coord._tokens.access_token == read.client._eauth == expected
    assert read.client._h.get("e-auth-token") == expected
    assert refreshed.token_expires_at == (expiry if expected else None)


async def test_endpoint_deadline_survives_shared_clear_and_reload(
    coordinator_factory, hass, site_retry_clock
):
    from pytest_homeassistant.common import MockConfigEntry
    from custom_components.enphase_ev.api_client.errors import HttpUnauthorized
    from custom_components.enphase_ev.const import (
        CONF_SITE_ID,
        CONF_HEMS_RETRY_DEADLINES,
        DOMAIN,
    )

    entry = MockConfigEntry(domain=DOMAIN, data={CONF_SITE_ID: "synthetic-site"})
    entry.add_to_hass(hass)
    coord = coordinator_factory(config=dict(entry.data))
    coord.config_entry = entry
    coord.note_hems_auth_failure(
        HttpUnauthorized(retry_after="7200"), endpoint="hems_devices"
    )
    coord._clear_hems_auth_circuit()
    saved = dict(entry.data)
    saved[CONF_HEMS_RETRY_DEADLINES] = {
        **saved[CONF_HEMS_RETRY_DEADLINES],
        "hems_heatpump_state": "bad",
        "hems_energy_consumption": 1,
    }
    restored = coordinator_factory(config=saved)
    assert not restored._hems_auth_circuit_active()
    assert not restored.skip_hems_polling_due_to_auth_circuit(
        endpoint="hems_heatpump_state"
    )
    site_retry_clock.value += 7199
    assert restored.skip_hems_polling_due_to_auth_circuit(endpoint="hems_devices")
    site_retry_clock.value += 2
    assert not restored.skip_hems_polling_due_to_auth_circuit(endpoint="hems_devices")


async def test_throttled_replay_keeps_endpoint_wait_without_auth_failure(
    coordinator_factory, hass
):
    from pytest_homeassistant.common import MockConfigEntry
    from custom_components.enphase_ev.const import CONF_SITE_ID, DOMAIN
    from .api_test_helpers import make_cre

    entry = MockConfigEntry(domain=DOMAIN, data={CONF_SITE_ID: "synthetic-site"})
    entry.add_to_hass(hass)
    coord = coordinator_factory(config=dict(entry.data))
    coord.config_entry = entry
    throttled = make_cre(429)
    throttled.headers = {"Retry-After": "7200"}
    assert not coord.note_hems_auth_failure(throttled, endpoint="hems_heatpump_state")
    restored = coordinator_factory(config=dict(entry.data))
    assert not restored._hems_auth_circuit_active()
    assert restored.skip_hems_polling_due_to_auth_circuit(
        endpoint="hems_heatpump_state"
    )
    assert not restored.skip_hems_polling_due_to_auth_circuit(endpoint="hems_devices")


@pytest.mark.parametrize("status", [404, 429, 503])
@pytest.mark.parametrize(
    "method,kwargs",
    [
        ("hems_devices", {}),
        ("hems_heatpump_state", {"device_uid": "HP"}),
        (
            "hems_energy_consumption",
            {"start_at": "2026-12-22", "end_at": "2026-12-23", "timezone": "UTC"},
        ),
    ],
)
async def test_hems_replay_preserves_wait_without_reading_error_body(
    status, method, kwargs
):
    import aiohttp
    from custom_components.enphase_ev.cloud_retry import retry_after_delay

    read = HemsRead(MANAGER, ACCESS, 401, status)
    response = read.session._responses[-1]
    response.headers["Retry-After"] = "7200"
    response.text = AsyncMock(side_effect=TimeoutError)
    with pytest.raises(aiohttp.ClientResponseError) as error:
        await getattr(read.client, method)(**kwargs)
    response.text.assert_not_awaited()
    assert retry_after_delay(error.value) == 7200
    assert len(read.session.calls) == 2
    read.login.assert_not_awaited()


@pytest.mark.parametrize("header", ["0", "Wed, 01 Jan 2020 00:00:00 GMT"])
async def test_elapsed_wait_preserves_invalid_site_detection(header):
    read = HemsRead(MANAGER, ACCESS, 550)
    response = read.session._responses[0]
    response.headers["Retry-After"] = header
    response.text = AsyncMock(return_value='{"error":{"status":"INVALID_SITE"}}')
    assert await read.client.hems_heatpump_state("HP") is None
    assert read.client.hems_site_supported is False


@pytest.mark.parametrize("reload", [False, True])
async def test_cookie_only_manual_retry_after_clear_and_recovery(
    coordinator_factory, monkeypatch, reload
):
    from custom_components.enphase_ev.api_models import AuthTokens
    from custom_components.enphase_ev.api_client.errors import HttpUnauthorized
    from custom_components.enphase_ev.const import (
        CONF_AUTH_TOKEN_RETRY,
        CONF_COOKIE,
        CONF_SITE_ID,
    )

    cookie = f"enlighten_manager_token_production={MANAGER}"
    config = {CONF_SITE_ID: "synthetic", CONF_COOKIE: cookie}
    coord = coordinator_factory(config=config)
    coord._email = "user@example.invalid"
    coord._remember_password = True
    coord._stored_password = "synthetic"
    login = AsyncMock(return_value=(AuthTokens(cookie, "session"), []))
    monkeypatch.setattr(
        "custom_components.enphase_ev.auth_refresh_runtime.async_authenticate", login
    )
    assert (await coord.async_try_reauth_now()).success
    coord.note_hems_auth_failure(HttpUnauthorized(), endpoint="hems_devices")
    monkeypatch.setattr(coord, "async_request_refresh", AsyncMock())
    await coord.async_clear_hems_auth_backoff()
    assert not coord._hems_auth_circuit_active()
    assert not (await coord.async_try_reauth_now()).success
    assert login.await_count == 2
    assert coord.hems_auth_snapshot.count == 1
    retry = coord.auth_refresh_runtime.token_retry_state()
    assert not retry["pending"] and not retry["requires_access"]
    if reload:
        coord = coordinator_factory(config={**config, CONF_AUTH_TOKEN_RETRY: retry})
        coord._email = "user@example.invalid"
        coord._stored_password = "synthetic"
    assert coord.auth_refresh_runtime.token_retry_remaining() > 0
    coord.note_hems_auth_success(endpoint="hems_devices")
    assert coord.heatpump_runtime_diagnostics()["last_hems_success_utc"] is not None
    assert await coord.auth_refresh_runtime.async_run_auto_refresh()
    assert coord.auth_refresh_runtime.token_retry_state() is None
