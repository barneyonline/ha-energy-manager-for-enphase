"""Synthetic, offline session-renewal safety regressions."""

from __future__ import annotations

import asyncio
import base64
import json
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
import pytest_asyncio
from pytest_homeassistant.common import MockConfigEntry
from homeassistant.helpers.redact import async_redact_data
from homeassistant.util import dt as dt_util
from yarl import URL

from custom_components.enphase_ev.api import EnphaseEVClient, Unauthorized
from custom_components.enphase_ev.api_client.header_surface import HemsRetry
from custom_components.enphase_ev.api_models import AuthTokens
from custom_components.enphase_ev.const import (
    BASE_URL,
    CONF_ACCESS_TOKEN,
    CONF_COOKIE,
    CONF_EAUTH,
    CONF_SESSION_ID,
    CONF_SITE_ID,
    DOMAIN,
    OPT_VPP_EVENTS_ENABLED,
    SELF_TOKEN_URL,
)
from custom_components.enphase_ev.diagnostics import TO_REDACT
from custom_components.enphase_ev.vpp_runtime import VppRuntime
from custom_components.enphase_ev.vpp_session import (
    STATE_KEY,
    VppSessionRenewal,
    _cookies,
    _identity,
    _retry_deadlines,
)

from .api_test_helpers import make_token

MANAGER = "enlighten_manager_token_production"


def jwt(*, account="synthetic-account-a", seconds=-60, **claims):
    payload = {
        "user_id": account,
        "exp": dt_util.utcnow().timestamp() + seconds,
        **claims,
    }
    encoded = (
        base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    )
    return f"e30.{encoded}.synthetic"


@pytest_asyncio.fixture
async def context(monkeypatch):
    access = jwt()
    cookie = f"_enlighten_4_session=synthetic-session; {MANAGER}={access}"
    entry = SimpleNamespace(
        entry_id="synthetic-entry",
        data={CONF_COOKIE: cookie, CONF_EAUTH: access, CONF_ACCESS_TOKEN: access},
        options={OPT_VPP_EVENTS_ENABLED: True},
    )
    shared_jar = aiohttp.CookieJar()
    client = EnphaseEVClient(
        SimpleNamespace(cookie_jar=shared_jar),
        "synthetic-site",
        access,
        cookie,
        reauth_callback=AsyncMock(),
    )
    coord = SimpleNamespace(
        config_entry=entry,
        runtime_active=True,
        hass=SimpleNamespace(
            config_entries=SimpleNamespace(async_get_entry=lambda _: entry)
        ),
        client=client,
        _tokens=AuthTokens(cookie=cookie, access_token=access),
        _endpoint_family_should_run=lambda _: True,
        _note_endpoint_family_failure=lambda *_: None,
        _note_endpoint_family_success=lambda *_: None,
    )
    writes = []

    def store(data, *, reason):
        writes.append((data, reason))
        changed = data != entry.data
        entry.data = data
        return changed

    coord._async_update_config_entry_data_internal = store
    response = SimpleNamespace(
        status=200,
        content_type="application/json",
        headers={},
        payload={"token": jwt(seconds=3600)},
        rotation={},
        error=None,
        json_error=None,
        started=asyncio.Event(),
        release=None,
    )
    sessions = []
    calls = []

    class Response:
        async def __aenter__(self):
            response.started.set()
            if response.release:
                await response.release.wait()
            if response.error:
                raise response.error
            for key, value in response.rotation.items():
                sessions[-1].cookie_jar.update_cookies(
                    {key: value}, response_url=URL(SELF_TOKEN_URL)
                )
            return response

        async def __aexit__(self, *_):
            pass

    class Session:
        def __init__(self, *, cookie_jar, trust_env):
            assert trust_env is False
            assert cookie_jar is not shared_jar
            self.cookie_jar = cookie_jar
            sessions.append(self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        def get(self, url, **kwargs):
            calls.append((url, kwargs))
            assert url == SELF_TOKEN_URL
            assert kwargs["allow_redirects"] is False
            assert kwargs["timeout"].total == 15
            assert set(kwargs["headers"]) == {"Accept", "Referer"}
            return Response()

    async def payload():
        if response.json_error is not None:
            raise response.json_error
        return response.payload

    response.json = payload
    monkeypatch.setattr(
        "custom_components.enphase_ev.vpp_session.aiohttp.ClientSession", Session
    )
    return SimpleNamespace(
        coord=coord,
        response=response,
        calls=calls,
        sessions=sessions,
        writes=writes,
        shared=shared_jar,
        renewal=VppSessionRenewal(coord),
    )


def replace_credentials(ctx, *, cookie=None, access=None):
    coord = ctx.coord
    cookie = cookie if cookie is not None else coord.client._cookie
    access = access if access is not None else coord.client._eauth
    coord.config_entry.data = {
        **coord.config_entry.data,
        CONF_COOKIE: cookie,
        CONF_EAUTH: access,
        CONF_ACCESS_TOKEN: access,
    }
    coord._tokens = AuthTokens(cookie=cookie, access_token=access)
    coord.client.update_credentials(eauth=access or "", cookie=cookie)


async def test_success_rotation_atomic_persistence_and_reload(context):
    ctx = context
    ctx.coord.config_entry.data.update(
        {"auth_block_reason": "preserve", "hems_auth_failure_count": 3}
    )
    ctx.response.rotation = {
        "_enlighten_4_session": "synthetic-rotation",
        MANAGER: ctx.response.payload["token"],
    }
    assert await ctx.renewal.async_prepare()
    data = ctx.coord.config_entry.data
    assert (
        ctx.coord._tokens.access_token
        == data[CONF_EAUTH]
        == data[CONF_ACCESS_TOKEN]
        == ctx.response.payload["token"]
    )
    assert ctx.coord._tokens.cookie == ctx.coord.client._cookie == data[CONF_COOKIE]
    assert data[CONF_SESSION_ID] == "synthetic-rotation"
    assert data["auth_block_reason"] == "preserve"
    assert data["hems_auth_failure_count"] == 3
    assert len(ctx.writes) == 2
    assert len(ctx.calls) == 1
    assert await VppSessionRenewal(ctx.coord).async_prepare()
    assert len(ctx.calls) == 1
    serialized = json.dumps(async_redact_data(dict(data), TO_REDACT))
    for private in (
        "synthetic-session",
        "synthetic-account-a",
        "synthetic-rotation",
        data[CONF_EAUTH],
        data[STATE_KEY]["auth_identifier"],
    ):
        assert private not in serialized
    ctx.coord.client._reauth_cb.assert_not_awaited()


@pytest.mark.parametrize(
    "cookie,access",
    [
        ("", None),
        ("other=synthetic", None),
        ("_enlighten_4_session=synthetic", None),
        ("_enlighten_4_session=synthetic", "expired"),
    ],
)
async def test_missing_session_or_identity_never_requests(context, cookie, access):
    replace_credentials(context, cookie=cookie, access=access or "")
    # Opaque access tokens retain the existing selection policy; omit them here.
    if access == "expired":
        replace_credentials(context, access=jwt(account=None))
    assert not await context.renewal.async_prepare()
    assert not context.calls
    assert not await VppSessionRenewal(context.coord).async_prepare()


@pytest.mark.parametrize(
    "claims",
    [
        {"userId": "synthetic-other"},
        {"data": {"user_id": "synthetic-other"}},
        {"userId": []},
    ],
)
async def test_conflicting_expected_identity(context, claims):
    replace_credentials(context, access=jwt(**claims))
    assert not await context.renewal.async_prepare()
    assert not context.calls


@pytest.mark.parametrize(
    "payload_factory,reason,suspended",
    [
        (lambda: None, None, False),
        (lambda: [], None, False),
        (lambda: {}, "missing_token", False),
        (lambda: {"token": 5}, "invalid_format", True),
        (lambda: {"token": "private-message"}, "invalid_format", True),
        (lambda: {"token": ""}, "invalid_format", True),
        (lambda: {"token": jwt(seconds=-1)}, "expired_token", False),
        (
            lambda: {"token": jwt(account="synthetic-other", seconds=600)},
            "account_mismatch",
            True,
        ),
        (lambda: {"token": jwt(account="synthetic-other")}, "account_mismatch", True),
        (
            lambda: {"token": jwt(seconds=600, userId="synthetic-other")},
            "invalid_identity",
            True,
        ),
        (
            lambda: {"token": jwt(seconds=600), "access_token": jwt(seconds=700)},
            "conflicting_tokens",
            True,
        ),
        (
            lambda: {"token": make_token({"user_id": "synthetic-account-a"})},
            "missing_expiry",
            True,
        ),
        (lambda: {"token": jwt(exp=None)}, "invalid_expiry", True),
        (lambda: {"error": "private-message"}, "provider_error", True),
    ],
)
async def test_bad_token_response_fails_closed(
    context, payload_factory, reason, suspended
):
    context.response.payload = payload_factory()
    before = context.coord._tokens
    assert not await context.renewal.async_prepare()
    assert context.coord._tokens is before
    info = context.renewal.diagnostics()
    assert info["token_rejection"] == reason
    assert info["suspended"] is suspended
    assert "private-message" not in json.dumps(info)
    assert not await context.renewal.async_prepare()
    assert len(context.calls) == 1


@pytest.mark.parametrize("missing", [True, False])
async def test_transient_rejection_retries_once_after_provider_wait(
    context, monkeypatch, missing
):
    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    context.response.payload = {} if missing else {"token": jwt()}
    context.response.headers = {"Retry-After": "3600"}
    assert not await context.renewal.async_prepare()
    renewal = VppSessionRenewal(context.coord)
    info = renewal.diagnostics()
    assert info["token_rejection"] == ("missing_token" if missing else "expired_token")
    assert info["retry_pending"] and not info["suspended"]
    now += timedelta(seconds=3599)
    assert not await renewal.async_prepare()
    assert len(context.calls) == 1
    now += timedelta(seconds=1)
    context.response.payload = {"token": jwt(seconds=600)}
    assert await renewal.async_prepare()
    assert len(context.calls) == 2
    info = renewal.diagnostics()
    assert info["token_rejection"] is None
    assert not info["retry_pending"] and not info["suspended"]


@pytest.mark.parametrize("cancelled", [False, True])
async def test_failed_followup_and_legacy_state_stay_suspended(
    context, monkeypatch, cancelled
):
    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    context.response.payload = {}
    assert not await context.renewal.async_prepare()
    now += timedelta(seconds=900)
    if cancelled:
        context.response.error = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):
            await context.renewal.async_prepare()
    else:
        assert not await context.renewal.async_prepare()
    assert len(context.calls) == 2
    for reason in ("missing_token", "legacy_unspecified"):
        now += timedelta(days=1)
        renewal = VppSessionRenewal(context.coord)
        assert not await renewal.async_prepare()
        info = renewal.diagnostics()
        assert info["suspended"] and not info["retry_pending"]
        assert info["token_rejection"] == reason
        assert len(context.calls) == 2
        context.coord.config_entry.data[STATE_KEY].pop("token_rejection", None)


@pytest.mark.parametrize("response", ["missing", "expired", "valid_followup"])
async def test_revoked_session_blocks_renewal(context, monkeypatch, response):
    from http.cookies import SimpleCookie

    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    before = context.coord._tokens
    context.response.payload = {}
    if response == "valid_followup":
        assert not await context.renewal.async_prepare()
        now += timedelta(seconds=900)
        context.response.payload = {"token": jwt(seconds=3600)}
    elif response == "expired":
        context.response.payload = {"token": jwt()}
    context.response.rotation = SimpleCookie(
        "_enlighten_4_session=deleted; Max-Age=0; Path=/"
    )
    assert not await context.renewal.async_prepare()
    assert context.coord._tokens is before
    info = context.renewal.diagnostics()
    assert info["suspended"] and not info["retry_pending"]
    assert info["suspension_reason"] == "missing_session"
    now += timedelta(days=1)
    assert not await VppSessionRenewal(context.coord).async_prepare()
    assert len(context.calls) == (2 if response == "valid_followup" else 1)


@pytest.mark.parametrize("payload", [{}, None, [], {"token": "ignored"}])
async def test_returned_cookie_identity_mismatch(context, monkeypatch, payload):
    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    context.response.payload = payload
    context.response.rotation = {MANAGER: jwt(account="synthetic-other", seconds=600)}
    assert not await context.renewal.async_prepare()
    assert (
        context.renewal.diagnostics()["token_rejection"] == "manager_identity_mismatch"
    )
    assert "synthetic-other" not in context.coord.client._cookie
    now += timedelta(days=1)
    assert not await VppSessionRenewal(context.coord).async_prepare()
    assert len(context.calls) == 1


async def test_shared_cookie_jar_is_not_seed_or_destination(context):
    context.shared.update_cookies(
        {
            "_enlighten_4_session": "foreign-session",
            MANAGER: jwt(account="foreign-account", seconds=600),
        },
        response_url=URL(BASE_URL),
    )
    before = str(context.shared.filter_cookies(URL(BASE_URL)))
    assert await context.renewal.async_prepare()
    sent = context.sessions[0].cookie_jar.filter_cookies(URL(SELF_TOKEN_URL))
    assert sent["_enlighten_4_session"].value == "synthetic-session"
    assert str(context.shared.filter_cookies(URL(BASE_URL))) == before


async def test_single_flight(context):
    ctx = context
    ctx.response.release = asyncio.Event()
    tasks = [asyncio.create_task(ctx.renewal.async_prepare()) for _ in range(4)]
    await ctx.response.started.wait()
    assert len(ctx.calls) == 1
    ctx.response.release.set()
    assert all(await asyncio.gather(*tasks))
    assert len(ctx.calls) == 1


@pytest.mark.parametrize("replacement", ["credentials", "entry", "client", "tokens"])
async def test_concurrent_replacement_discards_response(context, replacement):
    ctx = context
    ctx.response.release = asyncio.Event()
    task = asyncio.create_task(ctx.renewal.async_prepare())
    await ctx.response.started.wait()
    if replacement == "credentials":
        replace_credentials(
            ctx,
            cookie="_enlighten_4_session=replacement",
            access=jwt(account="replacement"),
        )
    elif replacement == "entry":
        ctx.coord.config_entry = SimpleNamespace(data=dict(ctx.coord.config_entry.data))
    elif replacement == "client":
        ctx.coord.client.update_credentials(cookie="replacement")
    else:
        ctx.coord._tokens.cookie = "replacement"
    writes = len(ctx.writes)
    ctx.response.release.set()
    assert not await task
    assert len(ctx.writes) == writes


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308, 401, 403])
async def test_invalid_session_suspends_across_reload(context, status, monkeypatch):
    now = dt_util.utcnow()
    context.response.status = status
    context.response.headers = {"Location": "https://foreign.invalid/login"}
    assert not await context.renewal.async_prepare()
    assert not await VppSessionRenewal(context.coord).async_prepare()
    assert len(context.calls) == 1
    assert context.coord.config_entry.data[STATE_KEY]["suspended"]
    replace_credentials(context, cookie="_enlighten_4_session=explicit-replacement")
    context.response.status = 200
    assert not await context.renewal.async_prepare()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now + timedelta(seconds=901))
    assert await context.renewal.async_prepare()
    assert len(context.calls) == 2


async def test_html_login_wall_suspends(context):
    context.response.content_type = "text/html"
    assert not await context.renewal.async_prepare()
    assert not await VppSessionRenewal(context.coord).async_prepare()
    assert len(context.calls) == 1


@pytest.mark.parametrize(
    "failure",
    [
        429,
        500,
        aiohttp.ClientError("synthetic-secret"),
        TimeoutError(),
        ValueError("invalid json"),
    ],
)
async def test_transient_failure_cooldown_and_reload(context, failure, monkeypatch):
    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    if isinstance(failure, int):
        context.response.status = failure
        context.response.headers = {"Retry-After": "3600"}
        delay = 3600
    else:
        context.response.error = failure
        delay = 900
    assert not await context.renewal.async_prepare()
    runtime = VppSessionRenewal(context.coord)
    assert not await runtime.async_prepare()
    assert len(context.calls) == 1
    monkeypatch.setattr(dt_util, "utcnow", lambda: now + timedelta(seconds=delay - 1))
    assert not await runtime.async_prepare()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now + timedelta(seconds=delay + 1))
    assert not await runtime.async_prepare()
    assert len(context.calls) == 2
    context.coord.client._reauth_cb.assert_not_awaited()


async def test_stale_response_expired_in_flight(context, monkeypatch):
    now = dt_util.utcnow()
    context.response.payload = {"token": jwt(seconds=10)}
    context.response.release = asyncio.Event()
    task = asyncio.create_task(context.renewal.async_prepare())
    await context.response.started.wait()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now + timedelta(seconds=20))
    context.response.release.set()
    assert not await task


async def test_runtime_failed_renewal_skips_all_gs_calls(context):
    context.response.status = 401
    context.coord.client._json = AsyncMock()
    runtime = VppRuntime(context.coord)
    await runtime.async_refresh()
    await runtime.async_refresh()
    assert len(context.calls) == 1
    context.coord.client._json.assert_not_awaited()
    context.coord.client._reauth_cb.assert_not_awaited()


async def test_valid_token_gs_rejection_never_renews(context):
    replace_credentials(context, access=jwt(seconds=600))
    context.coord.client._json = AsyncMock(
        side_effect=Unauthorized("synthetic rejection")
    )
    runtime = VppRuntime(context.coord)
    await runtime.async_refresh()
    assert not context.calls
    assert context.coord.client._json.await_args.kwargs["allow_reauth"] is False
    assert (
        context.coord.client._json.await_args.kwargs["use_cookie_header_only"] is True
    )
    context.coord.client._reauth_cb.assert_not_awaited()


async def test_disabled_or_ineligible_poll_does_not_renew(context):
    runtime = VppRuntime(context.coord)
    context.coord.config_entry.options = {OPT_VPP_EVENTS_ENABLED: False}
    await runtime.async_refresh()
    context.coord.config_entry.options = {OPT_VPP_EVENTS_ENABLED: True}
    context.coord._endpoint_family_should_run = lambda _: False
    await runtime.async_refresh()
    assert not context.calls


async def test_missing_entry_or_inconsistent_snapshot(context):
    context.coord.config_entry = None
    assert not await context.renewal.async_prepare()
    assert not context.calls


@pytest.mark.parametrize(
    "target", ["entry_cookie", "entry_token", "coordinator_cookie", "coordinator_token"]
)
async def test_snapshot_consistency(context, target):
    if target == "entry_cookie":
        context.coord.config_entry.data[CONF_COOKIE] = "different"
    elif target == "entry_token":
        context.coord.config_entry.data[CONF_EAUTH] = "different"
    elif target == "coordinator_cookie":
        context.coord._tokens.cookie = "different"
    else:
        context.coord._tokens.access_token = "different"
    assert not await context.renewal.async_prepare()
    assert not context.calls


@pytest.mark.parametrize("after_response", [False, True])
async def test_failed_persistence_never_adopts(context, after_response):
    original = context.coord._async_update_config_entry_data_internal

    def store(data, *, reason):
        if after_response and not context.calls:
            return original(data, reason=reason)
        return False

    context.coord._async_update_config_entry_data_internal = store
    before = context.coord._tokens
    assert not await context.renewal.async_prepare()
    assert context.coord._tokens is before
    assert len(context.calls) == int(after_response)


@pytest.mark.parametrize(
    "claims,expected",
    [
        ({"user_id": None}, None),
        ({"user_id": True}, None),
        ({"user_id": ""}, None),
        ({"user_id": 5}, "5"),
        ({"data": []}, "synthetic-account-a"),
        ({"userId": "synthetic-account-a"}, "synthetic-account-a"),
        ({"user_id": None, "data": {"user_id": "synthetic-account-a"}}, None),
    ],
)
def test_identity_guards(claims, expected):
    assert _identity(jwt(**claims)) == expected
    assert _identity("bad") is None
    assert _identity("e30.e30.synthetic") is None


@pytest.mark.parametrize(
    "header", ["a=1; a=2", "bad", "=value", "bad@=1", 'a="unterminated', "a=1; invalid"]
)
def test_malformed_cookie_snapshot(header):
    assert not _cookies(header)


@pytest.mark.parametrize(
    "value",
    [
        None,
        "invalid",
        "NaN",
        "-1",
        "600",
        "3600",
        "3600.5",
        "Wed, 01 Jan 2031 00:00:00 GMT",
    ],
)
def test_retry_after(value):
    now = datetime(2030, 1, 1, tzinfo=UTC).timestamp()
    deadline, provider = _retry_deadlines(value, now)
    assert deadline >= now + 900
    if value == "3600":
        assert deadline == provider == now + 3600
    elif value == "3600.5":
        assert deadline == provider == now + 3600.5
    elif value == "600":
        assert deadline == now + 900
        assert provider == now + 600


def test_retry_after_asctime_uses_utc():
    now = datetime(2030, 1, 1, tzinfo=UTC).timestamp()
    assert _retry_deadlines("Tue Jan  1 01:00:00 2030", now) == (now + 3600, now + 3600)


async def test_renewal_then_runtime_uses_raw_stateless_gs_headers(context):
    ctx = context
    ctx.coord.client._json = AsyncMock(return_value={"data": None})
    await VppRuntime(ctx.coord).async_refresh()
    assert len(ctx.calls) == 1
    call = ctx.coord.client._json.await_args
    headers = call.kwargs["headers"]()
    assert headers["Authorization"] == ctx.response.payload["token"]
    assert all(
        headers[name] is None for name in ("Cookie", "e-auth-token", "X-CSRF-Token")
    )
    assert call.kwargs["allow_reauth"] is False
    assert call.kwargs["use_cookie_header_only"] is True


@pytest.mark.parametrize("failure", [False, True])
async def test_removed_entry_discards_success_or_exception(context, failure):
    ctx = context
    ctx.response.release = asyncio.Event()
    if failure:
        ctx.response.error = aiohttp.ClientError("synthetic private error")
    task = asyncio.create_task(ctx.renewal.async_prepare())
    await ctx.response.started.wait()
    ctx.coord.config_entry = None
    ctx.response.release.set()
    assert not await task
    assert len(ctx.writes) == 1


async def test_reload_during_request_and_explicit_replacement(context):
    ctx = context
    ctx.response.release = asyncio.Event()
    task = asyncio.create_task(ctx.renewal.async_prepare())
    await ctx.response.started.wait()
    assert not await VppSessionRenewal(ctx.coord).async_prepare()
    assert len(ctx.calls) == 1
    ctx.response.release.set()
    assert await task


async def test_account_conflict_between_entry_aliases(context):
    context.coord.config_entry.data[CONF_ACCESS_TOKEN] = jwt(account="synthetic-other")
    assert not await context.renewal.async_prepare()
    assert not context.calls


async def test_failed_single_flight(context):
    context.response.status = 429
    context.response.release = asyncio.Event()
    tasks = [asyncio.create_task(context.renewal.async_prepare()) for _ in range(4)]
    await context.response.started.wait()
    context.response.release.set()
    assert not any(await asyncio.gather(*tasks))
    assert len(context.calls) == 1


async def test_complete_diagnostic_export_redacts_renewal_binding(
    context, monkeypatch, hass
):
    from custom_components.enphase_ev import diagnostics

    assert await context.renewal.async_prepare()
    entry = context.coord.config_entry
    entry.entry_id = "synthetic-entry"
    entry.data["site_id"] = "synthetic-site"
    monkeypatch.setattr(
        diagnostics, "get_runtime_data", lambda _: (_ for _ in ()).throw(RuntimeError())
    )
    monkeypatch.setattr(
        diagnostics, "async_load_status_history", AsyncMock(return_value=[])
    )
    output = await diagnostics.async_get_config_entry_diagnostics(hass, entry)
    serialized = json.dumps(output)
    for private in (
        entry.data[CONF_COOKIE],
        entry.data[CONF_EAUTH],
        entry.data[STATE_KEY]["auth_identifier"],
        "synthetic-account-a",
        "synthetic-session",
        "synthetic-site",
    ):
        assert private not in serialized
    assert (
        output["entry_data"][STATE_KEY]["next_attempt"]
        == entry.data[STATE_KEY]["next_attempt"]
    )


@pytest.mark.parametrize("key", ["email", "password", "session_id"])
async def test_explicit_account_credential_change_discards_response(context, key):
    ctx = context
    ctx.response.release = asyncio.Event()
    task = asyncio.create_task(ctx.renewal.async_prepare())
    await ctx.response.started.wait()
    ctx.coord.config_entry.data = {
        **ctx.coord.config_entry.data,
        key: "synthetic-replacement",
    }
    ctx.response.release.set()
    assert not await task
    assert len(ctx.writes) == 1


async def test_successful_renewal_cooldown_survives_token_expiry_and_reload(
    context, monkeypatch
):
    ctx = context
    now = dt_util.utcnow()
    ctx.response.payload = {"token": jwt(seconds=30)}
    assert await ctx.renewal.async_prepare()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now + timedelta(seconds=31))
    assert not await VppSessionRenewal(ctx.coord).async_prepare()
    assert len(ctx.calls) == 1


async def test_retry_after_survives_explicit_credential_replacement(
    context, monkeypatch
):
    now = dt_util.utcnow()
    context.response.status = 429
    context.response.headers = {"Retry-After": "3600"}
    assert not await context.renewal.async_prepare()
    replace_credentials(context, cookie="_enlighten_4_session=synthetic-replacement")
    monkeypatch.setattr(dt_util, "utcnow", lambda: now + timedelta(seconds=901))
    assert not await VppSessionRenewal(context.coord).async_prepare()
    assert len(context.calls) == 1
    monkeypatch.setattr(dt_util, "utcnow", lambda: now + timedelta(seconds=3601))
    assert not await VppSessionRenewal(context.coord).async_prepare()
    assert len(context.calls) == 2


async def test_preflight_keeps_last_request_credential_diagnostics(context):
    previous = {"source": "stored_access", "account_match": "unknown"}
    context.coord.client._vpp_credential_diagnostics = previous
    context.response.status = 401
    assert not await context.renewal.async_prepare()
    assert context.coord.client._vpp_credential_diagnostics is previous


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308, 401, 403])
@pytest.mark.parametrize("retry_after_form", ["seconds", "date"])
async def test_suspended_response_preserves_retry_after_on_replacement(
    context, monkeypatch, status, retry_after_form
):
    ctx = context
    now = dt_util.utcnow().replace(microsecond=0)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    retry_at = now + timedelta(seconds=3600)
    ctx.response.status = status
    ctx.response.headers = {
        "Retry-After": (
            "3600" if retry_after_form == "seconds" else format_datetime(retry_at)
        )
    }
    assert not await ctx.renewal.async_prepare()
    assert ctx.coord.config_entry.data[STATE_KEY]["suspended"]
    assert (
        ctx.coord.config_entry.data[STATE_KEY]["next_attempt"] == retry_at.timestamp()
    )
    replace_credentials(ctx, cookie="_enlighten_4_session=synthetic-replacement")
    monkeypatch.setattr(dt_util, "utcnow", lambda: now + timedelta(seconds=901))
    assert not await VppSessionRenewal(ctx.coord).async_prepare()
    assert len(ctx.calls) == 1
    monkeypatch.setattr(dt_util, "utcnow", lambda: retry_at + timedelta(seconds=1))
    ctx.response.status = 200
    ctx.response.payload = {"token": jwt(seconds=3600)}
    assert await VppSessionRenewal(ctx.coord).async_prepare()
    assert len(ctx.calls) == 2


@pytest.mark.parametrize("retry_after_form", ["seconds", "date"])
async def test_inflight_replacement_preserves_response_retry_after(
    context, monkeypatch, retry_after_form
):
    ctx = context
    now = dt_util.utcnow().replace(microsecond=0)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    retry_at = now + timedelta(seconds=3600)
    ctx.response.status = 429
    ctx.response.headers = {
        "Retry-After": (
            "3600" if retry_after_form == "seconds" else format_datetime(retry_at)
        )
    }
    ctx.response.release = asyncio.Event()
    task = asyncio.create_task(ctx.renewal.async_prepare())
    await ctx.response.started.wait()
    replace_credentials(ctx, cookie="_enlighten_4_session=synthetic-replacement")
    replacement_tokens = ctx.coord._tokens
    ctx.response.release.set()
    assert not await task
    assert ctx.coord._tokens is replacement_tokens
    assert (
        ctx.coord.config_entry.data[STATE_KEY]["next_attempt"] == retry_at.timestamp()
    )
    monkeypatch.setattr(dt_util, "utcnow", lambda: now + timedelta(seconds=901))
    assert not await VppSessionRenewal(ctx.coord).async_prepare()
    assert len(ctx.calls) == 1
    monkeypatch.setattr(dt_util, "utcnow", lambda: retry_at + timedelta(seconds=1))
    ctx.response.status = 200
    ctx.response.payload = {"token": jwt(seconds=3600)}
    assert await VppSessionRenewal(ctx.coord).async_prepare()
    assert len(ctx.calls) == 2


@pytest.mark.parametrize("status", [200, 403, 429])
@pytest.mark.parametrize("current_delay", [None, "invalid", 1800, 3600, 7200])
async def test_retry_after_preserves_current_state_during_replacement(
    context, monkeypatch, status, current_delay
):
    ctx = context
    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    ctx.response.status = status
    ctx.response.headers = {"Retry-After": "3600"}
    ctx.response.release = asyncio.Event()
    task = asyncio.create_task(ctx.renewal.async_prepare())
    await ctx.response.started.wait()
    replace_credentials(ctx, cookie="_enlighten_4_session=synthetic-replacement")
    current_state = {
        "auth_identifier": "synthetic-replacement-binding",
        "suspended": False,
        "next_attempt": (
            now.timestamp() + current_delay
            if isinstance(current_delay, int)
            else current_delay
        ),
    }
    current_state["provider_retry_at"] = current_state["next_attempt"]
    ctx.coord.config_entry.data[STATE_KEY] = dict(current_state)
    ctx.response.release.set()
    assert not await task
    assert ctx.coord.config_entry.data[STATE_KEY] == {
        **current_state,
        "provider_retry_at": now.timestamp()
        + max(3600, current_delay if isinstance(current_delay, int) else 0),
        "next_attempt": now.timestamp()
        + max(3600, current_delay if isinstance(current_delay, int) else 0),
    }


@pytest.mark.parametrize(
    "replacement", ["removed_state", "invalid_state", "removed_entry", "new_entry"]
)
async def test_retry_after_handles_replaced_entry_or_missing_state(
    context, monkeypatch, replacement
):
    ctx = context
    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    ctx.response.status = 429
    ctx.response.headers = {"Retry-After": "3600"}
    ctx.response.release = asyncio.Event()
    task = asyncio.create_task(ctx.renewal.async_prepare())
    await ctx.response.started.wait()
    if replacement == "removed_state":
        replace_credentials(ctx, cookie="_enlighten_4_session=synthetic-replacement")
        ctx.coord.config_entry.data.pop(STATE_KEY)
    elif replacement == "invalid_state":
        replace_credentials(ctx, cookie="_enlighten_4_session=synthetic-replacement")
        ctx.coord.config_entry.data[STATE_KEY] = "invalid"
    elif replacement == "removed_entry":
        ctx.coord.config_entry = None
    else:
        ctx.coord.config_entry = SimpleNamespace(data=dict(ctx.coord.config_entry.data))
    ctx.response.release.set()
    assert not await task
    if replacement in ("removed_state", "invalid_state"):
        assert ctx.coord.config_entry.data[STATE_KEY] == {
            "next_attempt": now.timestamp() + 3600,
            "provider_retry_at": now.timestamp() + 3600,
        }
        assert len(ctx.writes) == 2
    else:
        assert len(ctx.writes) == 1


@pytest.mark.parametrize(
    "error",
    [
        ValueError("invalid JSON"),
        aiohttp.ClientError(),
        TimeoutError(),
        asyncio.CancelledError(),
    ],
)
async def test_retry_after_is_persisted_before_body_failure(
    context, monkeypatch, error
):
    ctx = context
    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    ctx.response.headers = {"Retry-After": "3600"}
    ctx.response.json_error = error
    before = ctx.coord._tokens
    if isinstance(error, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await ctx.renewal.async_prepare()
    else:
        assert not await ctx.renewal.async_prepare()
    assert ctx.coord._tokens is before
    assert (
        ctx.coord.config_entry.data[STATE_KEY]["next_attempt"] == now.timestamp() + 3600
    )
    monkeypatch.setattr(dt_util, "utcnow", lambda: now + timedelta(seconds=901))
    assert not await VppSessionRenewal(ctx.coord).async_prepare()
    assert len(ctx.calls) == 1


async def test_successful_renewal_keeps_retry_after_after_token_expires(
    context, monkeypatch
):
    ctx = context
    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    ctx.response.headers = {"Retry-After": "3600"}
    ctx.response.payload = {"token": jwt(seconds=30)}
    assert await ctx.renewal.async_prepare()
    assert (
        ctx.coord.config_entry.data[STATE_KEY]["next_attempt"] == now.timestamp() + 3600
    )
    monkeypatch.setattr(dt_util, "utcnow", lambda: now + timedelta(seconds=901))
    assert not await VppSessionRenewal(ctx.coord).async_prepare()
    assert len(ctx.calls) == 1


@pytest.mark.parametrize("retry_after", [False, True])
@pytest.mark.parametrize("remove_entry", [False, True])
@pytest.mark.parametrize(
    "outcome", ["success", "invalid_session", "bad_token", "body_failure"]
)
async def test_retired_refresh_cannot_persist_renewal_or_start_gs_requests(
    context, coordinator_factory, hass, monkeypatch, retry_after, remove_entry, outcome
):
    ctx = context
    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    if retry_after:
        ctx.response.headers = {"Retry-After": "3600"}
    if outcome == "invalid_session":
        ctx.response.status = 401
    elif outcome == "bad_token":
        ctx.response.payload = {"token": jwt(account="synthetic-other", seconds=3600)}
    elif outcome == "body_failure":
        ctx.response.json_error = aiohttp.ClientError("synthetic body failure")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=dict(ctx.coord.config_entry.data),
        options=dict(ctx.coord.config_entry.options),
    )
    entry.add_to_hass(hass)
    coord = coordinator_factory(client=ctx.coord.client)
    coord.config_entry = entry
    coord._tokens = ctx.coord._tokens
    before_tokens = coord._tokens
    runtime = VppRuntime(coord)
    coord.client._json = AsyncMock(return_value={"data": None})

    async def refresh():
        await runtime.async_refresh()
        return {}

    monkeypatch.setattr(coord, "_async_update_data_locked", refresh)
    ctx.response.release = asyncio.Event()
    task = asyncio.create_task(coord._async_update_data())
    await ctx.response.started.wait()
    before_data = dict(entry.data)
    coord.mark_runtime_stopped()
    if remove_entry:
        assert await hass.config_entries.async_remove(entry.entry_id)
    ctx.response.release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    if retry_after and not remove_entry:
        before_data[STATE_KEY] = {
            **before_data[STATE_KEY],
            "next_attempt": now.timestamp() + 3600,
            "provider_retry_at": now.timestamp() + 3600,
        }
    assert dict(entry.data) == before_data
    assert coord._tokens is before_tokens
    coord.client._json.assert_not_awaited()


@pytest.mark.parametrize("valid_token", [False, True])
async def test_retired_runtime_neither_renews_nor_uses_valid_token(
    context, valid_token
):
    ctx = context
    if valid_token:
        replace_credentials(ctx, access=jwt(seconds=3600))
    ctx.coord.runtime_active = False
    ctx.coord.client._json = AsyncMock()
    assert not await ctx.renewal.async_prepare()
    await VppRuntime(ctx.coord).async_refresh()
    assert not ctx.calls
    assert not ctx.writes
    ctx.coord.client._json.assert_not_awaited()


async def test_renewal_diagnostics_capture_success_without_credentials(context):
    ctx = context
    initial = ctx.renewal.diagnostics()
    assert initial["last_attempt_utc"] is None
    assert initial["last_outcome"] == "not_attempted"
    assert initial["next_attempt_utc"] is None
    assert await ctx.renewal.async_prepare()
    result = ctx.renewal.diagnostics()
    assert result["last_attempt_utc"] is not None
    assert result["last_http_status"] == 200
    assert result["last_outcome"] == "succeeded"
    assert result["last_reason"] == "renewed"
    assert result["last_check_reason"] == "attempted"
    assert result["next_attempt_utc"] is not None
    assert result["suspended"] is False
    assert result["suspension_reason"] is None
    assert await ctx.renewal.async_prepare()
    later = ctx.renewal.diagnostics()
    assert later["last_check_reason"] == "usable_token"
    assert later["last_attempt_utc"] == result["last_attempt_utc"]
    assert later["last_reason"] == "renewed"
    # Downloads are independent copies and retain no account identifiers.
    result["last_reason"] = "tampered"
    serialized = json.dumps(ctx.renewal.diagnostics())
    for secret in (
        ctx.coord.client._eauth,
        ctx.coord.client._cookie,
        "synthetic-account-a",
        "synthetic-session",
    ):
        assert secret not in serialized
    reloaded = VppSessionRenewal(ctx.coord).diagnostics()
    assert reloaded["last_attempt_utc"] is None
    assert reloaded["next_attempt_utc"] == later["next_attempt_utc"]


@pytest.mark.parametrize(
    "status,content_type,payload,outcome,reason,suspended",
    [
        (401, "application/json", None, "failed", "session_rejected", True),
        (403, "application/json", None, "failed", "session_rejected", True),
        (302, "application/json", None, "failed", "redirect", True),
        (429, "application/json", None, "failed", "http_error", False),
        (200, "text/html", None, "failed", "non_json_response", True),
        (200, "application/json", [], "failed", "invalid_payload", False),
        (
            200,
            "application/json",
            {"token": "synthetic-invalid"},
            "failed",
            "token_rejected",
            True,
        ),
    ],
)
async def test_renewal_failure_diagnostics(
    context, status, content_type, payload, outcome, reason, suspended
):
    ctx = context
    ctx.response.status = status
    ctx.response.content_type = content_type
    ctx.response.payload = payload
    assert not await ctx.renewal.async_prepare()
    result = ctx.renewal.diagnostics()
    assert result["last_http_status"] == status
    assert result["last_outcome"] == outcome
    assert result["last_reason"] == reason
    assert result["suspended"] is suspended
    if suspended:
        assert result["suspension_reason"] == reason
        assert VppSessionRenewal(ctx.coord).diagnostics()["suspension_reason"] == reason
    assert not await ctx.renewal.async_prepare()
    assert ctx.renewal.diagnostics()["last_check_reason"] == (
        "suspended" if suspended else "cooldown"
    )
    assert ctx.renewal.diagnostics()["last_reason"] == reason


async def test_renewal_diagnostics_preserve_missing_session_reason(context):
    ctx = context
    replace_credentials(ctx, cookie=f"{MANAGER}={jwt()}")
    assert not await ctx.renewal.async_prepare()
    assert ctx.renewal.diagnostics()["last_check_reason"] == "missing_session"
    assert ctx.renewal.diagnostics()["suspension_reason"] == "missing_session"
    assert not await ctx.renewal.async_prepare()
    assert ctx.renewal.diagnostics()["last_check_reason"] == "suspended"
    assert ctx.renewal.diagnostics()["suspension_reason"] == "missing_session"
    assert not ctx.calls


@pytest.mark.parametrize(
    "deadline",
    [None, "synthetic-private", True, float("nan"), float("inf"), 1e30, 10**1000],
)
async def test_renewal_diagnostics_reject_unbounded_persisted_state(context, deadline):
    ctx = context
    ctx.coord.config_entry.data[STATE_KEY] = {
        "next_attempt": deadline,
        "suspended": "private",
        "suspension_reason": {"synthetic-private": True},
    }
    result = ctx.renewal.diagnostics()
    assert result["next_attempt_utc"] is None
    assert result["suspended"] is False
    assert result["suspension_reason"] is None
    assert "synthetic-private" not in json.dumps(result)
    ctx.coord.config_entry.data[STATE_KEY] = "synthetic-private"
    assert ctx.renewal.diagnostics() == result
    ctx.coord.config_entry = None
    assert ctx.renewal.diagnostics() == result


async def test_unrepresentable_token_wait_does_not_block_renewal(context):
    entry = context.coord.config_entry
    entry.data[STATE_KEY] = {"next_attempt": 1e30, "provider_retry_at": 1e30}
    context.response.headers["Retry-After"] = "3600"
    assert await context.renewal.async_prepare()
    state = entry.data[STATE_KEY]
    assert dt_util.utcnow().timestamp() < state["next_attempt"] < 253402300800
    assert state["provider_retry_at"] == state["next_attempt"]


async def test_renewal_diagnostics_capture_transport_error(context):
    ctx = context
    ctx.response.error = aiohttp.ClientError("synthetic-private")
    assert not await ctx.renewal.async_prepare()
    result = ctx.renewal.diagnostics()
    assert result["last_http_status"] is None
    assert result["last_reason"] == "request_error"
    assert result["last_outcome"] == "failed"
    assert "synthetic-private" not in json.dumps(result)


@pytest.mark.parametrize("usable", [False, True])
async def test_diagnostics_release_old_suspension_on_credential_replacement(
    context, usable
):
    ctx = context
    ctx.response.status = 403
    assert not await ctx.renewal.async_prepare()
    before = ctx.renewal.diagnostics()
    assert before["suspended"] is True
    assert before["suspension_reason"] == "session_rejected"
    before_data = dict(ctx.coord.config_entry.data)
    replace_credentials(
        ctx,
        cookie="_enlighten_4_session=synthetic-replacement",
        access=jwt(seconds=3600 if usable else -60),
    )
    replacement_data = dict(ctx.coord.config_entry.data)
    # Export reports the effective state before the next poll, without I/O/writes.
    result = ctx.renewal.diagnostics()
    assert result["suspended"] is False
    assert result["suspension_reason"] is None
    assert result["next_attempt_utc"] == before["next_attempt_utc"]
    assert result["last_reason"] == "session_rejected"
    assert ctx.coord.config_entry.data == replacement_data
    assert replacement_data[STATE_KEY] == before_data[STATE_KEY]
    assert await ctx.renewal.async_prepare() is usable
    result = ctx.renewal.diagnostics()
    assert result["last_check_reason"] == ("usable_token" if usable else "cooldown")
    assert result["suspended"] is False
    assert result["suspension_reason"] is None
    assert len(ctx.calls) == 1
    assert ctx.coord.config_entry.data == replacement_data
    reloaded = VppSessionRenewal(ctx.coord).diagnostics()
    assert reloaded["suspended"] is False
    assert reloaded["suspension_reason"] is None
    assert reloaded["next_attempt_utc"] == before["next_attempt_utc"]


async def test_diagnostics_redact_unknown_reason_for_current_suspension(context):
    ctx = context
    ctx.response.status = 403
    assert not await ctx.renewal.async_prepare()
    ctx.coord.config_entry.data[STATE_KEY]["suspension_reason"] = {
        "synthetic-private": True
    }
    ctx.coord.config_entry.data[STATE_KEY]["token_rejection"] = "synthetic-private"
    result = ctx.renewal.diagnostics()
    assert result["suspended"] is True
    assert result["token_rejection"] is None
    assert result["suspension_reason"] is None
    assert "synthetic-private" not in json.dumps(result)


def prepare_hems_rejection(context, manager, access=None):
    from .api_test_helpers import FakeResponse, FakeSession

    client = context.coord.client
    cookie = f"_enlighten_4_session=synthetic-session; {MANAGER}={manager}"
    client.update_credentials(eauth=access or "")
    replace_credentials(context, cookie=cookie)
    client.hems_session_renewal = context.renewal.async_prepare
    client._s = FakeSession(
        [
            FakeResponse(status=401, json_body={}),
            FakeResponse(status=200, json_body={"data": {}}),
        ]
    )
    return client


@pytest.mark.parametrize(
    "access_kind,rotate",
    [
        ("absent", False),
        ("absent", True),
        ("expired", False),
        ("duplicate", False),
        ("primary", False),
    ],
)
async def test_hems_session_recovery(context, access_kind, rotate):
    manager = jwt(seconds=-60 if access_kind == "primary" else 1800)
    access = {"expired": jwt(), "duplicate": manager, "primary": jwt(seconds=1200)}.get(
        access_kind
    )
    client = prepare_hems_rejection(context, manager, access)
    token = context.response.payload["token"]
    if rotate:
        context.response.rotation = {MANAGER: token}

    await client.hems_devices()
    original, retry = client._s.calls
    primary = access if access_kind == "primary" else manager
    assert original[2]["headers"]["Authorization"] == f"Bearer {primary}"
    assert retry[2]["headers"]["Authorization"] == f"Bearer {token}"
    assert retry[2]["headers"]["e-auth-token"] == token
    assert context.coord.config_entry.data[CONF_ACCESS_TOKEN] == token
    assert context.coord._tokens.access_token == token
    assert client._hems_credential_diagnostics["fallback_attempted"]
    assert len(context.calls) == 1
    client._reauth_cb.assert_not_awaited()


@pytest.mark.parametrize("access_first", [False, True])
async def test_hems_rejects_echo_without_persisting_or_disclosing_it(
    context, access_first
):
    manager = jwt(seconds=-60 if access_first else 1800)
    access = jwt(seconds=1200) if access_first else None
    client = prepare_hems_rejection(context, manager, access)
    context.response.payload = {"token": access or manager}
    with pytest.raises(Unauthorized):
        await client.hems_devices()
    assert len(client._s.calls) == len(context.calls) == 1
    assert (
        context.coord.config_entry.data.get(CONF_ACCESS_TOKEN)
        == client._eauth
        == access
    )
    diagnostics = context.renewal.diagnostics()
    assert diagnostics["last_outcome"] == "failed"
    assert diagnostics["last_reason"] == "unchanged_token"
    assert manager not in json.dumps(diagnostics)
    assert (access or manager) not in json.dumps(diagnostics)
    client._reauth_cb.assert_not_awaited()


@pytest.mark.parametrize(
    "failure,attempts", [("session", 1), ("retry_after", 0), ("wrong_account", 1)]
)
async def test_hems_failure_never_replays_or_logs_in(context, failure, attempts):
    client = prepare_hems_rejection(context, jwt(seconds=1800))
    if failure == "session":
        context.response.status = 401
    elif failure == "retry_after":
        client._s._responses[0].headers["Retry-After"] = "120"
    else:
        context.response.payload = {"token": jwt(account="other", seconds=3600)}
    with pytest.raises(Unauthorized):
        await client.hems_devices()
    assert len(client._s.calls) == 1
    assert len(context.calls) == attempts
    client._reauth_cb.assert_not_awaited()


async def test_hems_renewal_rechecks_revision_inside_lock(context):
    client = context.coord.client
    replace_credentials(context, access=jwt(seconds=3600))
    assert not await context.renewal.async_prepare(
        HemsRetry(None, client.credential_revision - 1)
    )
    assert not await context.renewal.async_prepare(
        HemsRetry(None, client.credential_revision)
    )
    assert not context.calls


@pytest.mark.parametrize(
    ("seconds", "defer"), [(1800, False), (-60, False), (1800, True)]
)
async def test_coordinator_hems_recovery_without_vpp(
    context, coordinator_factory, hass, seconds, defer
):
    from .api_test_helpers import FakeResponse, FakeSession

    manager = jwt(seconds=seconds)
    cookie = f"_enlighten_4_session=synthetic-session; {MANAGER}={manager}"
    data = {CONF_SITE_ID: "synthetic-site", CONF_COOKIE: cookie}
    entry = MockConfigEntry(
        domain=DOMAIN, data=data, options={OPT_VPP_EVENTS_ENABLED: False}
    )
    entry.add_to_hass(hass)
    coord = coordinator_factory(config=data)
    coord.config_entry = entry
    assert not coord.vpp_runtime.enabled
    coord.client._hems_site_supported = True
    coord.client._s = session = FakeSession(
        [
            FakeResponse(status=401, json_body={}),
            FakeResponse(
                status=200,
                json_body={
                    "data": {
                        "hems-devices": {
                            "heat-pump": [
                                {"device-uid": "HP-1", "device-type": "HEAT_PUMP"}
                            ]
                        }
                    }
                },
            ),
        ]
    )
    coord._hems_auth_failure_count = 3
    if defer:
        context.response.release = asyncio.Event()
        task = asyncio.create_task(
            coord.inventory_runtime._async_refresh_hems_devices(force=True)
        )
        await context.response.started.wait()
        coord.apply_discovery_deadlines(None, dt_util.utcnow().timestamp() + 7200)
        context.response.release.set()
        await task
        assert len(session.calls) == 1
        assert coord._hems_auth_failure_count == 3
        return
    await coord.inventory_runtime._async_refresh_hems_devices(force=True)
    first, retry = session.calls
    assert first[2]["headers"].get("Authorization") == (
        f"Bearer {manager}" if seconds > 0 else None
    )
    assert len(context.calls) == 1
    assert (
        retry[2]["headers"]["Authorization"]
        == f"Bearer {context.response.payload['token']}"
    )
    assert entry.data[CONF_ACCESS_TOKEN] == context.response.payload["token"]
    assert coord._hems_auth_failure_count == 0
    assert coord._hems_auth_last_success_utc is not None


async def test_hems_discards_renewal_after_credentials_change_and_return(context):
    client = context.coord.client
    original = client._eauth
    retry = HemsRetry(None, client.credential_revision)
    context.response.release = asyncio.Event()
    task = asyncio.create_task(context.renewal.async_prepare(retry))
    await context.response.started.wait()
    client.update_credentials(eauth=jwt(seconds=3600))
    client.update_credentials(eauth=original)
    context.response.release.set()

    assert not await task
    assert context.renewal.diagnostics()["last_reason"] == "credential_snapshot_changed"
    assert (
        client._eauth == context.coord.config_entry.data[CONF_ACCESS_TOKEN] == original
    )


async def test_concurrent_login_cooldown_survives_renewal(context):
    from custom_components.enphase_ev.vpp_session import preserve_login_deadlines

    context.response.release = asyncio.Event()
    task = asyncio.create_task(context.renewal.async_prepare())
    await context.response.started.wait()
    deadline = dt_util.utcnow().timestamp() + 7200
    entry = context.coord.config_entry
    preserve_login_deadlines(
        entry.data,
        deadline,
    )
    context.response.release.set()
    assert await task
    assert entry.data[STATE_KEY]["next_attempt"] == deadline


async def test_hems_only_recovers_on_later_read(context, monkeypatch):
    from .api_test_helpers import FakeResponse

    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    context.coord.config_entry.options[OPT_VPP_EVENTS_ENABLED] = False
    client = prepare_hems_rejection(context, jwt(seconds=3600))
    client._s._responses.insert(0, FakeResponse(status=401, json_body={}))
    context.response.payload = {}
    with pytest.raises(Unauthorized):
        await client.hems_devices()
    assert context.renewal.diagnostics()["retry_pending"]
    now += timedelta(seconds=901)
    token = jwt(seconds=7200)
    context.response.payload = {"token": token}
    await client.hems_devices()
    assert len(context.calls) == 2
    assert len(client._s.calls) == 3
    assert client._s.calls[-1][2]["headers"]["Authorization"] == f"Bearer {token}"
    assert not context.renewal.diagnostics()["retry_pending"]
    client._reauth_cb.assert_not_awaited()
