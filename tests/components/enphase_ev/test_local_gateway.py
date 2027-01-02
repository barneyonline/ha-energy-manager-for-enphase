"""Local export reads, writes and owner credential boundaries."""

from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from dataclasses import replace
import json
from types import SimpleNamespace
import time
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import aiohttp
import pytest

from .api_test_helpers import (
    inverter_inventory,
    inverter_power_row,
    inverter_report_row,
    panel_device,
)

from custom_components.enphase_ev.api import EnphaseEVClient
from custom_components.enphase_ev.api_client.export_limit_surface import (
    SiteLimit,
    export_limit_write_trace,
)
from custom_components.enphase_ev.const import (
    BASE_URL,
    OPT_LOCAL_GATEWAY_PIN,
    BatteryOverride,
)
from custom_components.enphase_ev.diagnostics import _redact_diagnostics_payload
from custom_components.enphase_ev.local_gateway import (
    GatewayScope,
    LocalWriteResult,
    LocalGateway,
)
from custom_components.enphase_ev.api_client.local_gateway_surface import (
    parse_owner_token,
)

SERIAL = "123456789012"
PIN = "ab" * 32
CLOUD = SiteLimit(SERIAL, True, True, 0.0, 0.0)
INFO = f"<envoy><device><sn>{SERIAL}</sn></device></envoy>".encode()
METADATA_ONLY = {
    "filename": "site_settings",
    "version": "00.00.01",
    "date": "2018-04-11 16:40:45 UTC",
}
BODY = {
    "filename": "site_settings",
    "dynamic_pel_settings": {
        "enable": True,
        "export_limit": True,
        "enable_dynamic_limiting": False,
        "limit_value_W": 0.0,
        "slew_rate": 6980.0,
    },
}


def owner(**changes):
    claims = {
        "iss": "Entrez",
        "aud": SERIAL,
        "enphaseUser": "owner",
        "exp": int(time.time()) + 86400,
        **changes,
    }
    encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    header = (
        base64.urlsafe_b64encode(b'{"alg":"ES256","typ":"JWT"}').decode().rstrip("=")
    )
    signature = base64.urlsafe_b64encode(bytes(64)).decode().rstrip("=")
    return json.dumps({"token": f"{header}.{encoded}.{signature}"})


@pytest.mark.parametrize(
    "changes",
    [
        {"aud": "other"},
        {"iss": "elsewhere"},
        {"enphaseUser": "installer"},
        {"exp": False},
        {"exp": 10**400},
        {"exp": 1},
    ],
)
def test_invalid_owner(changes):
    with pytest.raises(ValueError):
        parse_owner_token(owner(**changes), SERIAL)


def _gateway_coordinator(hass, client):
    return SimpleNamespace(
        hass=hass,
        client=client,
        inventory_view=SimpleNamespace(),
        live_status_runtime=None,
    )


def response(content=b"", status=200):
    r = MagicMock(
        status=status, headers={"Retry-After": "600"} if status in (429, 503) else {}
    )
    r.content.iter_chunked.return_value.__aiter__.return_value = [
        content.encode() if isinstance(content, str) else content
    ]
    r.text = AsyncMock(return_value=content)
    r.__aenter__.return_value = r
    return r


def _gateway_session():
    session = MagicMock(trust_env=False, cookie_jar=aiohttp.DummyCookieJar())
    session.trace_configs = [export_limit_write_trace()]
    session.get = MagicMock()
    session.get.client = EnphaseEVClient(
        session, "123", None, "session", cookie_header_session=session
    )
    return session


@pytest.fixture
async def http():
    return _gateway_session().get


async def test_gateway_rejects_environment_proxy(http):
    http.client._cookie_header_session.trust_env = True
    with pytest.raises(ValueError):
        await LocalGateway(PIN).read(SERIAL, http.client)
    http.assert_not_called()


async def test_scoped_reads_and_renewal(http):
    g = LocalGateway(PIN)
    jwt = owner()
    local = response(json.dumps(BODY))
    http.side_effect = [
        response(INFO),
        response(jwt),
        local,
        response(INFO),
        local,
        response(INFO),
        response(owner()),
        local,
    ]
    assert await g.read(SERIAL, http.client) == replace(CLOUD, slew=6980.0)
    assert await g.read(SERIAL, http.client) == replace(CLOUD, slew=6980.0)
    g._owner = replace(g._owner, expires=int(time.time()) + 120)
    g._mint_after = 0
    await g.read(SERIAL, http.client)
    calls = http.call_args_list
    assert len(calls) == 8
    for index, call in enumerate(calls):
        assert call.kwargs["allow_redirects"] is False
        if index in (1, 6):
            assert call.args == (BASE_URL + "/entrez-auth-token",)
            assert call.kwargs["headers"] == {
                "Accept": "application/json",
                "X-Requested-With": "XMLHttpRequest",
                "User-Agent": http.client._h["User-Agent"],
                "Cookie": "session",
            }
            assert call.kwargs["params"] == {"serial_num": SERIAL}
            assert "ssl" not in call.kwargs
        else:
            assert call.kwargs["ssl"].fingerprint == bytes.fromhex(PIN)
            if index in (0, 3, 5):
                assert call.args == ("https://envoy.local/info.xml",)
                assert "headers" not in call.kwargs
            else:
                assert call.args == ("https://envoy.local/ivp/ss/dpel",)
                assert set(call.kwargs["headers"]) == {"Authorization"}


@pytest.mark.parametrize("serial,pin", [("bad", PIN), (SERIAL, ""), (SERIAL, "aa")])
async def test_bad_identity_before_network(http, serial, pin):
    with pytest.raises(ValueError):
        await LocalGateway(pin).read(serial, http.client)
    http.assert_not_called()


@pytest.mark.parametrize(
    "body,status",
    [
        (b"x" * 65537, 200),
        (b"<!DOCTYPE x>", 200),
        (INFO, 302),
        (b"<d/>", 200),
        (INFO.replace(SERIAL.encode(), b"other"), 200),
    ],
)
async def test_untrusted_gateway(http, body, status):
    http.return_value = response(body, status)
    with pytest.raises(ValueError):
        await LocalGateway(PIN).read(SERIAL, http.client)
    assert http.call_count == 1


async def test_denied_issuance(http):
    g = LocalGateway(PIN)
    http.side_effect = [
        response(INFO),
        response(INFO),
        response(status=429),
        response(INFO),
    ]
    for cookie in ("", "session", "session"):
        if cookie and http.call_count == 1:
            g._mint_after = 0
        with pytest.raises(ValueError):
            http.client._cookie = cookie
            await g.read(SERIAL, http.client)
    assert g._mint_after > time.monotonic() + 500
    assert http.call_count == 4
    with pytest.raises(ValueError):
        parse_owner_token('{"token":"unexpected"}', SERIAL)


@pytest.mark.parametrize("code", [401, 403, 302])
async def test_auth_failure_does_not_replay(http, code):
    g = LocalGateway(PIN)
    http.side_effect = [response(INFO), response(owner()), response(status=code)]
    with pytest.raises(ValueError):
        await g.read(SERIAL, http.client)
    assert http.call_count == 3
    assert bool(g._owner.token) == (code == 302)


@pytest.mark.parametrize("data", [{"filename": "wrong"}, dict(BODY, err="unexpected")])
async def test_bad_site_settings(http, data):
    http.side_effect = [response(INFO), response(owner()), response(json.dumps(data))]
    with pytest.raises(ValueError):
        await LocalGateway(PIN).read(SERIAL, http.client)


@pytest.mark.parametrize(
    "value,status",
    [
        (CLOUD, "matched"),
        (replace(CLOUD, enabled=False), "different"),
        (replace(CLOUD, watts=1.0), "different"),
        (
            aiohttp.ServerFingerprintMismatch(b"a", b"b", "host", 443),
            "certificate_mismatch",
        ),
        (TimeoutError("secret"), "unavailable"),
    ],
)
async def test_observe(hass, value, status):
    g = LocalGateway(PIN)
    coord = _gateway_coordinator(
        hass=hass, client=SimpleNamespace(credential_revision=1, _cookie="secret")
    )
    notify = Mock()
    with patch.object(g, "read", new=AsyncMock(side_effect=[value])) as read:
        g.observe(coord, CLOUD, notify)
        g.observe(coord, CLOUD, notify)
        await g._task
        g.observe(coord, CLOUD, notify)
        read.assert_awaited_once()
    assert g.attributes()["local_gateway"]["status"] == status
    assert "secret" not in str(g.attributes())
    notify.assert_called_once()
    g.clear()
    assert g.attributes() == {}


async def test_cancel_and_changed_credentials(hass):
    g = LocalGateway(PIN)
    coord = _gateway_coordinator(
        hass=hass, client=SimpleNamespace(credential_revision=1, _cookie="secret")
    )
    publish = Mock()
    with patch.object(g, "read", side_effect=lambda *_: CLOUD):
        await g._observe_gateway(coord, GatewayScope(SERIAL, 1), publish)
        g._scope = (SERIAL, 0)
        g._cloud = CLOUD
        await g._observe_gateway(coord, GatewayScope(SERIAL, 0), publish)
    publish.assert_not_called()
    blocked = asyncio.Event()

    async def slow_read(*_):
        await blocked.wait()
        return CLOUD

    with patch.object(g, "read", side_effect=slow_read):
        g.observe(coord, CLOUD, publish)
        task = g._task
        await asyncio.sleep(0)
        g.clear()
        await g.drain()
        assert task.cancelled()
        publish.assert_not_called()


def test_certificate_is_not_in_shared_diagnostics():
    result = _redact_diagnostics_payload(
        {"entry_options": {OPT_LOCAL_GATEWAY_PIN: PIN}}
    )
    assert PIN not in str(result)


async def test_disabled_local_limit_is_distinct_from_zero(hass, http):
    observer = LocalGateway(PIN)
    device = _gateway_coordinator(hass, client=http.client)
    http.side_effect = [
        response(INFO),
        response(owner()),
        response(json.dumps(dict(BODY, dynamic_pel_settings={"enable": False}))),
    ]
    observer.observe(device, replace(CLOUD, enabled=False, export=False), Mock())
    await observer._task
    result = observer.attributes()["local_gateway"]
    assert result["status"] == "matched"
    assert result["enabled"] is False
    assert result["watts"] is result["slew_rate"] is result["slew_rate_matches"] is None
    observer.clear()


@pytest.mark.parametrize("case", ["valid", "expired", "other", "mismatch", "malformed"])
async def test_credential_free_pairing_discovery(http, case):
    from custom_components.enphase_ev.api_client.local_gateway_surface import (
        discover_gateway,
    )

    writer = MagicMock()
    writer.wait_closed = AsyncMock()
    writer.get_extra_info.return_value.getpeercert.return_value = b"leaf"
    cert = Mock()
    name = "other" if case == "other" else f"{SERIAL}.model._mDevice.enphaseenergy.com"
    cert.subject.get_attributes_for_oid.return_value = [SimpleNamespace(value=name)]
    now = datetime.now(UTC)
    cert.not_valid_before_utc = now - timedelta(days=2)
    cert.not_valid_after_utc = now + timedelta(days=-1 if case == "expired" else 1)
    http.return_value = response(INFO if case != "mismatch" else b"<root/>")
    with (
        patch("asyncio.open_connection", return_value=(None, writer)),
        patch(
            "cryptography.x509.load_der_x509_certificate",
            return_value=cert,
            side_effect=ValueError if case == "malformed" else None,
        ),
    ):
        if case == "valid":
            candidate = await discover_gateway(
                LocalGateway(None)._device_response, http.client
            )
            assert candidate.serial == SERIAL
            assert candidate.fingerprint == sha256(b"leaf").hexdigest()
        else:
            with pytest.raises(ValueError):
                await discover_gateway(LocalGateway(None)._device_response, http.client)
    writer.close.assert_called_once()
    writer.wait_closed.assert_awaited_once()
    if case in ("valid", "mismatch"):
        http.assert_called_once()
        assert http.call_args.args == ("https://envoy.local/info.xml",)
        assert "headers" not in http.call_args.kwargs
        assert http.call_args.kwargs["ssl"].fingerprint == sha256(b"leaf").digest()
        assert http.call_args.kwargs["allow_redirects"] is False
    else:
        http.assert_not_called()


async def _prepared_gateway(
    hass,
    *,
    enabled=True,
    watts=250,
    known_schema=True,
    document_date="2026-01-01 00:00:00",
    stale_reads=0,
    status=200,
    expire=False,
    lose_response=False,
):
    base = replace(
        CLOUD, enabled=enabled, export=enabled, slew=6980.0 if enabled else 0.0
    )

    def settings(limit):
        data = dict(BODY, version="00.01.01", date=document_date)
        if not limit.enabled:
            data["dynamic_pel_settings"] = {"enable": False}
        else:
            data["dynamic_pel_settings"] = dict(
                BODY["dynamic_pel_settings"],
                limit_value_W=limit.watts,
                slew_rate=limit.slew,
            )
        if not known_schema:
            data["version"] = "unknown"
        return response(json.dumps(data))

    target = replace(
        base,
        enabled=watts is not None,
        export=watts is not None,
        watts=float(watts or 0),
        slew=6980.0 if watts is not None else 0.0,
    )
    g = LocalGateway(PIN)
    s = _gateway_session()
    client = s.get.client
    coord = _gateway_coordinator(hass, client=client)
    s.get = MagicMock(
        side_effect=[
            response(INFO),
            response(owner()),
            settings(base),
            response(INFO),
            settings(base),
            response(INFO),
            settings(base if stale_reads else target),
            response(INFO),
            settings(base if stale_reads > 1 else target),
        ]
    )
    s.post = MagicMock(return_value=response(status=status))

    def post(*args, trace_request_ctx, **kwargs):
        if expire:
            g._owner = replace(g._owner, expires=time.time() + 60)
        trace_request_ctx()
        if lose_response:
            raise TimeoutError
        return s.post.return_value

    s.post.side_effect = post
    g.observe(coord, base, Mock())
    await g._task
    return SimpleNamespace(
        gateway=g,
        session=s,
        client=client,
        coordinator=coord,
        baseline=base,
        target=target,
        watts=watts,
    )


@pytest.mark.parametrize(
    "case",
    [
        "invalid",
        "invalid_date",
        "changed",
        "offline",
        "bad_scope",
        "rate",
        "watts",
        "unverified",
        "unpaired",
    ],
)
async def test_refuse_unverified_baseline(hass, case):
    device = await _prepared_gateway(
        hass,
        known_schema=case != "invalid",
        **({"document_date": None} if case == "invalid_date" else {}),
    )
    if case == "unpaired":
        device.gateway._fingerprint = None
    if case == "offline":
        device.gateway._task = None
        device.gateway._cloud = None
    if case == "bad_scope":
        device.client.credential_revision = 1
    if case == "rate":
        device.gateway._cloud = replace(device.baseline, slew=100.0)
    if case == "watts":
        device.gateway._cloud = replace(device.baseline, watts=1.0)
    if case == "unverified":
        device.gateway._cloud = replace(device.baseline, enabled=False)
    authorize = Mock()
    with pytest.raises(ValueError):
        await device.gateway.write(
            device.client,
            (
                replace(device.baseline, slew=100.0)
                if case == "changed"
                else device.baseline
            ),
            device.watts,
            6980.0,
            authorize,
            AsyncMock(),
        )
    device.session.post.assert_not_called()
    authorize.assert_not_called()


@pytest.mark.parametrize(
    "case", ["retired", "stale", "mid_read", "throttled", "denied", "expiry"]
)
async def test_interrupted_write_never_replays(hass, case):
    device = await _prepared_gateway(
        hass,
        stale_reads=int(case == "retired"),
        expire=case == "expiry",
        status={"throttled": 429, "denied": 403}.get(case, 200),
    )
    authorize = Mock()
    if case == "stale":
        authorize.side_effect = lambda: setattr(device.client, "credential_revision", 1)
    if case == "mid_read":
        original = device.gateway.read

        async def retire_after_get(*args):
            result = await original(*args)
            if device.session.post.called:
                device.gateway.clear()
            return result

        device.gateway.read = retire_after_get
    with patch(
        "custom_components.enphase_ev.local_gateway.asyncio.sleep",
        new=AsyncMock(side_effect=lambda _: device.gateway.clear()),
    ):
        with pytest.raises(ValueError):
            await device.gateway.write(
                device.client,
                device.baseline,
                device.watts,
                6980.0,
                authorize,
                AsyncMock(),
            )
    device.session.post.assert_called_once()
    if case == "throttled":
        assert device.gateway.diagnostics()["next_check_in_seconds"] > 590
        assert device.gateway.diagnostics()["last_write"] == "rejected"
    if case == "stale":
        assert device.session.get.call_count == 5


@pytest.mark.parametrize("case", ["enable", "disable", "timeout", "delayed", "wrong"])
async def test_single_pinned_write_and_device_readback(hass, case, monkeypatch):
    # Keep setup, write and readback on one clock. A fractional start can
    # round the 60-second countdown down to 59.
    clock = SimpleNamespace(monotonic=Mock(return_value=500.0), time=time.time)
    monkeypatch.setattr("custom_components.enphase_ev.local_gateway.time", clock)
    device = await _prepared_gateway(
        hass,
        enabled=case != "enable",
        watts=None if case == "disable" else 250,
        stale_reads={"wrong": 2, "delayed": 1}.get(case, 0),
        lose_response=case == "timeout",
    )
    authorize = Mock()
    with patch(
        "custom_components.enphase_ev.local_gateway.asyncio.sleep",
        new_callable=AsyncMock,
    ) as delay:
        assert await device.gateway.write(
            device.client, device.baseline, device.watts, 6980.0, authorize, AsyncMock()
        ) is (
            LocalWriteResult.MISMATCH if case == "wrong" else LocalWriteResult.CONFIRMED
        )
        assert device.gateway.diagnostics()["next_check_in_seconds"] == 60
        assert delay.await_count == int(case in {"wrong", "delayed"})
    authorize.assert_called_once()
    device.session.post.assert_called_once()
    args = device.session.post.call_args
    assert args.args == ("https://envoy.local/ivp/ss/dpel",)
    assert args.kwargs["allow_redirects"] is False
    assert args.kwargs["ssl"].fingerprint == bytes.fromhex(PIN)
    assert set(args.kwargs["headers"]) == {"Authorization"}
    body = args.kwargs["json"]
    assert body["filename"] == "site_settings" and body["version"] == "00.01.01"
    assert body["dynamic_pel_settings"] == (
        {"enable": False}
        if device.watts is None
        else dict(BODY["dynamic_pel_settings"], limit_value_W=device.watts)
    )
    if case != "wrong":
        assert device.gateway.last_reading == device.target
        device.gateway.observe(device.coordinator, device.target, Mock())
        assert device.gateway.attributes()["local_gateway"]["status"] == "matched"
        device.gateway._next = 0
        with patch.object(device.gateway, "read", return_value=device.baseline):
            device.gateway.observe(device.coordinator, device.target, Mock())
            await device.gateway._task
        assert device.gateway.last_reading == device.baseline


@pytest.mark.parametrize("code", [401, 403])
async def test_cached_access_rejection_renews_once(http, code):
    g = LocalGateway(PIN)
    original = owner()
    fresh = owner(exp=int(time.time()) + 43200)
    http.side_effect = [
        response(INFO),
        response(original),
        response(json.dumps(BODY)),
        response(INFO),
        response(status=code),
        response(fresh),
        response(json.dumps(BODY)),
    ]
    await g.read(SERIAL, http.client)
    g._mint_after = 0
    assert (await g.read(SERIAL, http.client)).watts == 0
    assert http.call_count == 7
    assert http.call_args.kwargs["headers"] == {
        "Authorization": "Bearer " + json.loads(fresh)["token"]
    }
    assert g.diagnostics()["renewal_status"] == "valid"
    assert g.diagnostics()["owner_access_remaining_seconds"] > 42000
    assert g.diagnostics()["renewal_cooldown_seconds"] > 290
    output = json.dumps(g.diagnostics())
    for private in (SERIAL, PIN, "private-session", json.loads(fresh)["token"]):
        assert private not in output
    g.clear()
    assert g.diagnostics()["owner_access_remaining_seconds"] == 0


@pytest.mark.parametrize("problem", [TimeoutError("private-session"), 408, 429, 503])
async def test_early_renewal_outage_uses_only_unexpired_owner_access(http, problem):
    g = LocalGateway(PIN)
    http.side_effect = [
        response(INFO),
        response(owner(exp=int(time.time()) + 900)),
        response(json.dumps(BODY)),
        response(INFO),
        response(status=problem) if isinstance(problem, int) else problem,
        response(json.dumps(BODY)),
        response(INFO),
        response(json.dumps(BODY)),
        response(INFO),
    ]
    await g.read(SERIAL, http.client)
    g._mint_after = 0
    for _ in range(2):
        assert (await g.read(SERIAL, http.client)).watts == 0
    assert g.diagnostics()["renewal_status"] == "deferred"
    g._owner = replace(g._owner, expires=int(time.time()) + 30)
    with pytest.raises(ValueError):
        await g.read(SERIAL, http.client)
    assert not g._owner.token and http.call_count == 9
    assert "private-session" not in str(g.diagnostics())


@pytest.fixture
async def denied_renewal(http):
    g = LocalGateway(PIN)
    http.side_effect = [
        response(INFO),
        response(owner(exp=int(time.time()) + 120)),
        response(json.dumps(BODY)),
        response(INFO),
        response(status=403),
    ]
    await g.read(SERIAL, http.client)
    g._mint_after = 0
    return g


async def test_owner_denial_drops_previous_token(http, denied_renewal):
    g = denied_renewal
    with pytest.raises(ValueError):
        await g.read(SERIAL, http.client)
    assert not g._owner.token
    assert g.diagnostics()["renewal_status"] == "denied"
    assert http.call_count == 5


async def test_local_backoff_and_recovery_health(hass):
    coord = _gateway_coordinator(
        hass=hass,
        client=SimpleNamespace(credential_revision=1, _cookie="private-session"),
    )
    g = LocalGateway(PIN)
    clock = SimpleNamespace(monotonic=Mock(return_value=100.0), time=time.time)
    with (
        patch("custom_components.enphase_ev.local_gateway.time", clock),
        patch.object(
            g, "read", side_effect=[TimeoutError("private-session")] * 4 + [CLOUD]
        ) as read,
    ):
        for count, delay in enumerate((60, 120, 240, 300), 1):
            g._next = 0
            g.observe(coord, CLOUD, Mock())
            await g._task
            g.observe(coord, CLOUD, Mock())
            assert read.await_count == count
            diag = g.diagnostics()
            assert diag["consecutive_failures"] == count
            assert diag["next_check_in_seconds"] == delay
            assert diag["last_failure"]["reason"] == "timeout"
            assert "private-session" not in str(diag)
        g._next = 0
        g.observe(coord, CLOUD, Mock())
        await g._task
        assert g.diagnostics()["consecutive_failures"] == 0
        assert g.diagnostics()["status"] == "matched"
        assert g.diagnostics()["last_success"]


async def test_bad_refresh_never_reuses_untrusted_binding(http):
    gateway = LocalGateway(PIN)
    http.side_effect = [
        response(INFO),
        response(owner(exp=int(time.time()) + 900)),
        response(json.dumps(BODY)),
        response(INFO),
        response(owner(aud="other")),
    ]
    await gateway.read(SERIAL, http.client)
    gateway._mint_after = 0
    with pytest.raises(ValueError):
        await gateway.read(SERIAL, http.client)
    assert not gateway._owner.token
    assert gateway.diagnostics()["last_renewal_http_status"] == 200
    assert gateway.diagnostics()["renewal_status"] == "failed"
    await gateway.foreground_failure(
        aiohttp.ServerFingerprintMismatch(b"a", b"b", "private-session", 443)
    )
    assert gateway.diagnostics()["status"] == "certificate_mismatch"
    assert "private-session" not in str(gateway.diagnostics())


@pytest.mark.parametrize("origin", ["device", "owner"])
async def test_reload_respects_retry_after(hass, http, origin):
    g = LocalGateway(PIN)
    store = SimpleNamespace(
        async_load=AsyncMock(return_value=None), async_save=AsyncMock()
    )
    await g.restore_deadlines(store)
    http.side_effect = ([response(INFO)] if origin == "owner" else []) + [
        response(status=429)
    ]
    with pytest.raises(ValueError):
        await g.read(SERIAL, http.client)
    saved = store.async_save.call_args.args[0]
    assert saved[origin] > time.time() + 590
    assert set(saved) == {
        "owner",
        "device",
        "failures",
        "next",
        "power",
        "grid",
        "health",
        "mqtt",
        "scheduler_status",
        "contacts",
        "reserve",
        "inventory",
        "battery_status",
        "battery_flags",
        "inverter_power",
        "inverter_inventory",
        "inverter_energy",
    }
    store.async_load.return_value = saved
    replacement = LocalGateway(PIN)
    await replacement.restore_deadlines(store)
    replacement.observe(_gateway_coordinator(hass, http.client), CLOUD, Mock())
    assert replacement._task is None
    assert replacement.diagnostics()["next_check_in_seconds"] > 590
    http.reset_mock()
    http.side_effect = [response(INFO)]
    with pytest.raises(ValueError):
        await replacement.read(SERIAL, http.client)
    assert http.call_count == int(origin == "owner")


@pytest.mark.parametrize("case", ["connect", "trace"])
async def test_block_unguarded_dispatch(hass, case):
    device = await _prepared_gateway(
        hass,
    )
    authorize = Mock()
    if case == "trace":
        device.session.trace_configs = []
    else:
        device.session.post.side_effect = TimeoutError
    device.gateway._write_status = 200
    device.gateway._write_outcome = "confirmed"
    with pytest.raises(RuntimeError if case == "trace" else TimeoutError) as failure:
        await device.gateway.write(
            device.client, device.baseline, device.watts, 6980.0, authorize, AsyncMock()
        )
    authorize.assert_not_called()
    if case == "trace":
        assert device.session.get.call_count == 3
        device.session.post.assert_not_called()
        return
    assert device.session.get.call_count == 5
    await device.gateway.foreground_failure(failure.value)
    health = device.gateway.diagnostics()
    assert health["last_failure"]["stage"] == "submission"
    assert health["last_write"] == "not_sent"
    assert health["last_write_http_status"] is None


async def test_reload_preserves_observation_backoff(hass, http, caplog):
    store = SimpleNamespace(
        async_load=AsyncMock(return_value={"owner": 0, "device": 0}),
        async_save=AsyncMock(),
    )
    coord = _gateway_coordinator(hass, client=http.client)
    gateway = LocalGateway(PIN)
    await gateway.restore_deadlines(store)
    http.side_effect = TimeoutError
    gateway.observe(coord, CLOUD, Mock())
    await gateway._task
    store.async_load.return_value = store.async_save.call_args.args[0]
    replacement = LocalGateway(PIN)
    await replacement.restore_deadlines(store)
    replacement.observe(coord, CLOUD, Mock())
    assert replacement._task is None
    assert replacement.diagnostics()["consecutive_failures"] == 1
    replacement._next = 0
    with patch.object(replacement, "read", return_value=CLOUD):
        replacement.observe(coord, CLOUD, Mock())
        await replacement._task
    assert store.async_save.call_args.args[0]["failures"] == 0
    http.client.credential_revision += 1
    store.async_save.side_effect = OSError
    replacement.observe(coord, CLOUD, Mock())
    await replacement._task
    assert replacement.status == "unavailable"
    assert "Could not save local gateway retry deadlines" in caplog.text


@pytest.mark.parametrize("stage", ["identity", "issuance", "settings"])
async def test_credential_change_during_read(http, stage):
    gateway = LocalGateway(PIN)

    def retire():
        http.client.credential_revision += 1

    def request(url, **kwargs):
        if url.endswith("/info.xml"):
            if stage == "identity":
                retire()
            return response(INFO)
        if url.endswith("/ivp/ss/dpel"):
            assert stage == "settings"
            retire()
            return response(json.dumps(BODY))
        assert stage != "identity"
        if stage == "issuance":
            retire()
        return response(owner())

    http.side_effect = request
    with pytest.raises(ValueError):
        await gateway.read(SERIAL, http.client)
    assert not gateway._owner.token


@pytest.mark.parametrize("retire", [False, True])
async def test_write_readback_clears_persisted_backoff(hass, retire):
    device = await _prepared_gateway(hass, enabled=False)
    gateway = device.gateway
    store = SimpleNamespace(
        async_load=AsyncMock(return_value=None), async_save=AsyncMock()
    )
    await gateway.restore_deadlines(store)
    await gateway.foreground_failure(TimeoutError())
    assert store.async_save.call_args.args[0]["failures"] == 1
    if retire:
        store.async_save.side_effect = lambda _: gateway.clear()
    write = gateway.write(
        device.client, device.baseline, device.watts, 6980.0, Mock(), AsyncMock()
    )
    if retire:
        with pytest.raises(ValueError):
            await write
    else:
        assert await write is LocalWriteResult.CONFIRMED
    store.async_load.return_value = store.async_save.call_args.args[0]
    replacement = LocalGateway(PIN)
    await replacement.restore_deadlines(store)
    assert replacement.diagnostics()["consecutive_failures"] == 0
    assert store.async_load.return_value["failures"] == 0


async def test_cancel_during_denial_save_revokes_access(http, denied_renewal):
    gateway = denied_renewal
    with patch.object(
        gateway, "_save_deadlines", side_effect=[None, asyncio.CancelledError]
    ):
        with pytest.raises(asyncio.CancelledError):
            await gateway.read(SERIAL, http.client)
    assert not gateway._owner.token
    assert gateway.diagnostics()["renewal_status"] == "denied"


async def test_inventory_gap_preserves_backoff(hass, http):
    gateway = LocalGateway(PIN)
    coord = _gateway_coordinator(hass, client=http.client)
    await gateway.foreground_failure(TimeoutError())
    gateway.clear(preserve_schedule=True)
    gateway.observe(coord, CLOUD, Mock())
    assert gateway._task is None
    assert gateway.diagnostics()["consecutive_failures"] == 1
    assert gateway.diagnostics()["last_failure"]["reason"] == "timeout"


async def test_cloud_change_does_not_hide_backoff(hass, http):
    gateway = LocalGateway(PIN)
    coord = _gateway_coordinator(hass, client=http.client)
    http.side_effect = TimeoutError
    gateway.observe(coord, CLOUD, Mock())
    await gateway._task
    gateway.observe(coord, replace(CLOUD, watts=150.0), Mock())
    assert gateway.status == "unavailable"
    assert http.call_count == 1


async def test_renewal_cooldown_includes_admission_delay(http):
    gateway = LocalGateway(PIN)
    clock = SimpleNamespace(monotonic=Mock(return_value=100.0), time=time.time)

    async def issue(serial, require_current, on_headers):
        clock.monotonic.return_value = 130.0
        on_headers(200, 0)
        return owner().encode()

    with (
        patch("custom_components.enphase_ev.local_gateway.time", clock),
        patch.object(http.client, "async_gateway_owner_body", side_effect=issue),
    ):
        await gateway._ensure_token(SERIAL, http.client, Mock())
        assert gateway.diagnostics()["renewal_cooldown_seconds"] == 300


async def test_cancel_saving_recovery_keeps_consistent_readback(hass):
    device = await _prepared_gateway(hass, enabled=False)
    gateway = device.gateway
    await gateway.foreground_failure(TimeoutError())
    with patch.object(gateway, "_save_deadlines", side_effect=asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await gateway.write(
                device.client,
                device.baseline,
                device.watts,
                6980.0,
                Mock(),
                AsyncMock(),
            )
    gateway.observe(device.coordinator, device.target, Mock())
    assert gateway.status == "different"
    assert gateway.attributes()["local_gateway"]["sampled_at"]
    device.session.post.assert_not_called()


async def test_revision_changes_before_scheduled_read(hass, http):
    gateway = LocalGateway(PIN)
    coord = _gateway_coordinator(hass, http.client)
    gateway._owner = parse_owner_token(owner(), SERIAL)
    gateway._scope = GatewayScope(SERIAL, http.client.credential_revision)
    gateway._cloud = CLOUD
    http.client.credential_revision += 1
    publish = Mock()
    await gateway._observe_gateway(coord, gateway._scope, publish)
    http.assert_not_called()
    publish.assert_not_called()
    assert not gateway._owner.token


async def test_queued_settings_read_rechecks_expiry(http):
    gateway = LocalGateway(PIN)
    clock = SimpleNamespace(
        time=Mock(return_value=time.time()), monotonic=time.monotonic
    )
    gateway._owner = parse_owner_token(owner(), SERIAL)

    def request(url, **kwargs):
        if url.endswith("/info.xml"):
            return response(INFO)
        clock.time.return_value = gateway._owner.expires - 60
        kwargs["trace_request_ctx"]()
        pytest.fail("Expired credential was sent")

    http.side_effect = request
    with (
        patch(
            "custom_components.enphase_ev.api_client.local_gateway_surface.time", clock
        ),
        pytest.raises(ValueError),
    ):
        await gateway.read(SERIAL, http.client)
    assert http.call_count == 2


async def test_pairing_aborts_if_entry_removed(hass, http):
    from custom_components.enphase_ev.api_client.local_gateway_surface import (
        GatewayCandidate,
    )

    gateway = LocalGateway(None)
    coord = _gateway_coordinator(hass, http.client)
    coord.config_entry = None
    with patch(
        "custom_components.enphase_ev.local_gateway.surface.discover_gateway",
        return_value=GatewayCandidate(SERIAL, PIN),
    ):
        gateway.observe(coord, CLOUD, Mock())
        await gateway._task
    assert not gateway.diagnostics()["paired"]
    http.assert_not_called()


@pytest.mark.parametrize("stage", ["save", "dispatch"])
async def test_owner_request_rechecks_revision(http, stage):
    gateway = LocalGateway(PIN)

    def rotate():
        http.client.credential_revision += 1

    def request(url, **kwargs):
        if url.endswith("/info.xml"):
            return response(INFO)
        assert stage == "dispatch"
        rotate()
        kwargs["trace_request_ctx"]()
        pytest.fail("Attempted owner issuance for stale inventory")

    http.side_effect = request
    with (
        patch.object(
            gateway, "_save_deadlines", side_effect=rotate if stage == "save" else None
        ),
        pytest.raises(ValueError),
    ):
        await gateway.read(SERIAL, http.client)
    assert http.call_count == (1 if stage == "save" else 2)
    assert not gateway._owner.token


async def test_owner_renewal_decoding_failure_revokes_cached_access(http):
    gateway = LocalGateway(PIN)
    gateway._owner = parse_owner_token(owner(exp=int(time.time()) + 120), SERIAL)
    gateway.cache = AsyncMock()
    malformed = response(b"\xff")
    http.side_effect = [response(INFO), malformed]
    with pytest.raises(UnicodeError):
        await gateway.read(SERIAL, http.client)
    gateway.cache.forget.assert_awaited_once()
    assert not gateway._owner.token


@pytest.mark.parametrize("cancel", [True, False])
async def test_accepted_write_waits_for_gateway_delay(hass, cancel):
    device = await _prepared_gateway(hass, status=202)
    device.session.post.return_value.headers = {"Retry-After": "900"}
    store = SimpleNamespace(
        async_load=AsyncMock(return_value=None), async_save=AsyncMock()
    )
    await device.gateway.restore_deadlines(store)
    acknowledged = AsyncMock(side_effect=asyncio.CancelledError if cancel else None)
    write = device.gateway.write(
        device.client, device.baseline, device.watts, 6980.0, Mock(), acknowledged
    )
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await write
    else:
        assert await write is LocalWriteResult.DEFERRED
    store.async_load.return_value = store.async_save.call_args.args[0]
    restored = LocalGateway(PIN)
    await restored.restore_deadlines(store)
    assert restored.diagnostics()["next_check_in_seconds"] > 890
    acknowledged.assert_awaited_once()
    assert device.session.get.call_count == 5
    assert device.gateway.diagnostics()["next_check_in_seconds"] > 890


@pytest.mark.parametrize("origin", ["owner", "identity"])
async def test_success_with_provider_delay(http, origin):
    gateway = LocalGateway(PIN)
    limited = response(INFO if origin == "identity" else b"{}")
    limited.headers = {"Retry-After": "900"}
    http.side_effect = [limited] if origin == "identity" else [response(INFO), limited]
    with pytest.raises((KeyError, ValueError)):
        await gateway.read(SERIAL, http.client)
    assert gateway.diagnostics()["next_check_in_seconds"] > 890


async def test_truncated_owner_body_preserves_delay_after_reload(http):
    gateway = LocalGateway(PIN)
    store = SimpleNamespace(
        async_load=AsyncMock(return_value=None), async_save=AsyncMock()
    )
    await gateway.restore_deadlines(store)
    truncated = response()
    truncated.headers = {"Retry-After": "900"}
    truncated.content.iter_chunked.side_effect = aiohttp.ClientPayloadError()
    http.side_effect = [response(INFO), truncated]
    with pytest.raises(ValueError):
        await gateway.read(SERIAL, http.client)
    store.async_load.return_value = store.async_save.call_args.args[0]
    restored = LocalGateway(PIN)
    await restored.restore_deadlines(store)
    assert restored.diagnostics()["renewal_cooldown_seconds"] > 890


@pytest.mark.parametrize(
    "part,replacement",
    [
        (0, b"bad"),
        (0, b'{"alg":"garbage"}'),
        (0, b'{"alg":"none"}'),
        (0, b"[]"),
        (0, b'{"alg":""}'),
        (2, b"short"),
        (2, None),
    ],
)
def test_invalid_owner_envelope(part, replacement):
    parts = json.loads(owner())["token"].split(".")
    parts[part] = (
        base64.urlsafe_b64encode(replacement).decode().rstrip("=")
        if replacement
        else "x"
    )
    with pytest.raises(ValueError):
        parse_owner_token(json.dumps({"token": ".".join(parts)}).encode(), SERIAL)


async def test_pairing_storage_failure_is_distinct(hass, http):
    from custom_components.enphase_ev.api_client.local_gateway_surface import (
        GatewayCandidate,
    )
    from custom_components.enphase_ev.const import OPT_LOCAL_GATEWAY_ENABLED

    gateway = LocalGateway(None)
    coord = _gateway_coordinator(hass, http.client)
    coord.config_entry = SimpleNamespace(options={OPT_LOCAL_GATEWAY_ENABLED: True})
    with (
        patch(
            "custom_components.enphase_ev.local_gateway.surface.discover_gateway",
            return_value=GatewayCandidate(SERIAL, PIN),
        ),
        patch.object(
            hass.config_entries,
            "async_update_entry",
            side_effect=RuntimeError("private"),
        ),
    ):
        gateway.observe(coord, CLOUD, Mock())
        await gateway._task
    assert gateway.diagnostics()["last_failure"]["reason"] == "entry_update_failed"
    assert not gateway.diagnostics()["paired"]
    assert "private" not in str(gateway.diagnostics())


async def test_reload_keeps_successful_poll_deadline_without_per_poll_save(hass, http):
    gateway = LocalGateway(PIN)
    coord = _gateway_coordinator(hass, http.client)
    store = SimpleNamespace(
        async_load=AsyncMock(return_value=None), async_save=AsyncMock()
    )
    await gateway.restore_deadlines(store)
    clock = SimpleNamespace(
        time=Mock(return_value=10000.0), monotonic=Mock(return_value=500.0)
    )
    with (
        patch("custom_components.enphase_ev.local_gateway.time", clock),
        patch.object(gateway, "read", return_value=CLOUD),
    ):
        gateway.observe(coord, CLOUD, Mock())
        await gateway._task
        store.async_save.assert_not_called()
        gateway.clear(preserve_schedule=True)
        await gateway.drain()
        store.async_load.return_value = store.async_save.call_args.args[0]
        restored = LocalGateway(PIN)
        await restored.restore_deadlines(store)
        restored.observe(coord, CLOUD, Mock())
        assert restored._task is None
        assert restored.diagnostics()["next_check_in_seconds"] == 60
        assert restored.diagnostics()["renewal_cooldown_seconds"] == 0


async def test_unexpected_comparison_error_is_sanitized(hass, http, caplog):
    gateway = LocalGateway(PIN)
    with patch.object(gateway, "read", side_effect=AssertionError("private-marker")):
        gateway.observe(_gateway_coordinator(hass, http.client), CLOUD, Mock())
        await gateway._task
    assert "Unexpected local gateway error" in caplog.text
    assert "private-marker" not in caplog.text


async def test_gateway_rejects_oversized_chunked_settings(http):
    oversized = response()
    oversized.content.iter_chunked.return_value.__aiter__.return_value = [
        b" " * 8192
    ] * 8 + [json.dumps(BODY).encode()]
    http.side_effect = [response(INFO), response(owner()), oversized]
    with pytest.raises(ValueError, match="Oversized gateway document"):
        await LocalGateway(PIN).read(SERIAL, http.client)


async def test_server_error_needs_readback_without_acknowledging(hass):
    device = await _prepared_gateway(hass, status=500)
    acknowledge = AsyncMock()
    result = await device.gateway.write(
        device.client, device.baseline, device.watts, 6980.0, Mock(), acknowledge
    )
    assert result is LocalWriteResult.CONFIRMED
    acknowledge.assert_not_called()
    device.session.post.assert_called_once()


@pytest.mark.parametrize("invalid", [float("inf"), float("nan"), 10**400])
async def test_invalid_observation_deadline_keeps_owner_cooldown(invalid):
    gateway = LocalGateway(PIN)
    saved = {"device": 0, "owner": time.time() + 900, "failures": 2, "next": invalid}
    await gateway.restore_deadlines(
        SimpleNamespace(async_load=AsyncMock(return_value=saved))
    )
    attrs = gateway.diagnostics()
    assert attrs["consecutive_failures"] == 0
    assert 890 < attrs["next_check_in_seconds"] <= 900
    assert attrs["renewal_cooldown_seconds"] > 890


async def test_owner_response_is_bounded_before_parsing(http):
    gateway = LocalGateway(PIN)
    gateway._owner = parse_owner_token(owner(exp=int(time.time()) + 120), SERIAL)
    oversized = response(" " * 65536 + owner())
    http.side_effect = [response(INFO), oversized]
    with pytest.raises(ValueError, match="Oversized gateway document"):
        await gateway.read(SERIAL, http.client)
    assert not gateway._owner.token
    assert http.call_count == 2


@pytest.mark.parametrize("invalid", ["device", "owner"])
async def test_recover_independent_cooldowns(invalid):
    gateway = LocalGateway(PIN)
    saved = dict.fromkeys(("owner", "device", "next"), time.time() + 600)
    saved.update(failures=2, next=time.time() + 60)
    saved[invalid] = float("inf")
    await gateway.restore_deadlines(
        SimpleNamespace(async_load=AsyncMock(return_value=saved))
    )
    attrs = gateway.diagnostics()
    assert attrs["consecutive_failures"] == 2
    assert 590 < attrs["next_check_in_seconds"] <= 600
    assert (attrs["renewal_cooldown_seconds"] == 0) == (invalid == "owner")


async def test_issuer_disconnect_does_not_replay_token_request(http):
    gateway = LocalGateway(PIN)
    http.side_effect = [response(INFO), aiohttp.ServerDisconnectedError()]
    with pytest.raises(ValueError):
        await gateway.read(SERIAL, http.client)
    assert gateway.diagnostics()["renewal_cooldown_seconds"] > 290
    (send_once,) = http.call_args.kwargs["middlewares"]
    handler = AsyncMock(side_effect=aiohttp.ServerDisconnectedError())
    request = Mock()
    with pytest.raises(aiohttp.ServerDisconnectedError):
        await send_once(request, handler)
    with pytest.raises(aiohttp.ClientConnectionError, match="replay disabled"):
        await send_once(request, handler)
    handler.assert_awaited_once_with(request)


async def test_unpaired_discovery_mismatch_is_not_a_replacement():
    gateway = LocalGateway(None)
    await gateway.foreground_failure(
        aiohttp.ServerFingerprintMismatch(b"a", b"b", "host", 443)
    )
    assert gateway.status == "unavailable"


async def test_delayed_enable_ignores_inactive_baseline_fields(hass):
    device = await _prepared_gateway(hass, enabled=False)
    baseline = device.baseline
    with (
        patch.object(
            device.gateway,
            "read",
            side_effect=[
                baseline,
                replace(baseline, slew=10.0, watts=100.0),
                replace(
                    baseline, enabled=True, export=True, watts=device.watts, slew=6980.0
                ),
            ],
        ),
        patch("custom_components.enphase_ev.local_gateway.asyncio.sleep") as sleep,
    ):
        result = await device.gateway.write(
            device.client, baseline, device.watts, 6980.0, Mock(), AsyncMock()
        )
        assert result == LocalWriteResult.CONFIRMED
        sleep.assert_awaited_once_with(1)
        device.session.post.assert_called_once()


def scheduler(mode=-1, **fields):
    return response(
        json.dumps(
            {
                "acb_debug_mode": mode,
                "acb_current_mode": 1,
                "Charge From Grid Allowed": True,
                "sched_mode_key": [
                    "ID - Idle",
                    "ZN - Zero Net",
                    "CG - Charge From Grid",
                    "DG - Discharge to Grid",
                    "ND - No Discharge",
                    "DL - Discharge to Load",
                ],
                **fields,
            }
        )
    )


async def test_existing_battery_controls(
    hass, config_entry, coordinator_factory, caplog
):
    from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
    from custom_components.enphase_ev.select import SystemProfileSelect
    from custom_components.enphase_ev.switch import ChargeFromGridSwitch
    from custom_components.enphase_ev.export_limit_runtime import ExportLimitRuntime
    from custom_components.enphase_ev.const import (
        OPT_LOCAL_GATEWAY_ENABLED,
        OPT_LOCAL_BATTERY_CONTROL,
    )

    device = await _prepared_gateway(hass)
    coord = coordinator_factory()
    coord.config_entry = config_entry
    hass.config_entries.async_update_entry(
        config_entry,
        options={OPT_LOCAL_GATEWAY_ENABLED: True, OPT_LOCAL_BATTERY_CONTROL: True},
    )
    coord.client = device.client
    coord.battery_runtime._record_grid_mode("ImportExport")
    coord._battery_charge_from_grid = True
    coord._battery_user_is_owner = True
    coord._battery_profile = "self-consumption"
    with patch(
        "custom_components.enphase_ev.export_limit_runtime.LocalGateway",
        return_value=device.gateway,
    ):
        coord.export_limit_runtime = ExportLimitRuntime(coord)
    control = coord.export_limit_runtime.local_battery
    profile = SystemProfileSelect(coord)
    switch = ChargeFromGridSwitch(coord)
    session = device.session
    session.get.side_effect = [
        scheduler(),
        scheduler(),
        scheduler(2),
        scheduler(2),
        scheduler(),
        scheduler(),
        scheduler(4),
        scheduler(4),
        scheduler(),
        scheduler(99),
        response(status=403),
    ]
    session.post.return_value = response('{"acb_debug_mode":2}')
    assert not switch.available
    assert switch.is_on is None
    assert control.modes == {}
    assert profile.options == []
    assert not profile.available
    assert profile.current_option is None
    for entity in (profile, switch):
        entity.hass = hass
        entity.async_write_ha_state = Mock()
        await entity.async_added_to_hass()
    await asyncio.sleep(0)
    assert switch.available
    assert switch.is_on is False
    assert "Local · Charge from grid" in profile.options
    with patch.object(
        coord.battery_runtime, "async_set_system_profile", new_callable=AsyncMock
    ) as cloud:
        await profile.async_select_option("Self-Consumption")
        cloud.assert_awaited_once_with("self-consumption")
    coord._battery_charge_from_grid = False
    assert "Local · Charge from grid" not in profile.options
    with pytest.raises(ValueError):
        control._authorize(2, dispatch=False)
    coord._battery_charge_from_grid = True
    await switch.async_turn_on()
    assert profile.current_option == "Local · Charge from grid"
    assert profile.extra_state_attributes["acb_debug_mode"] == 2
    assert switch.extra_state_attributes["acb_current_mode"] == 1
    assert switch.is_on
    assert profile.available
    assert switch.async_write_ha_state.called
    assert profile.async_write_ha_state.called
    args, kw = session.post.call_args
    assert args == ("https://envoy.local/ivp/sc/sched",)
    assert kw["json"] == {"acb_debug_mode": 2}
    assert kw["ssl"].fingerprint == bytes.fromhex(PIN)
    assert kw["allow_redirects"] is False
    assert kw["headers"] == {"Authorization": f"Bearer {device.gateway._owner.token}"}
    coord._storm_alert_active = True
    assert profile.options == ["Local · Release override", "Local · Charge from grid"]
    with pytest.raises(ServiceValidationError):
        await profile.async_select_option("Savings")
    session.post.return_value = response('{"acb_debug_mode":-1}')
    await switch.async_turn_off()
    assert switch.is_on is False
    assert session.post.call_args.kwargs["json"] == {"acb_debug_mode": -1}
    coord._storm_alert_active = False
    session.post.return_value = response('{"acb_debug_mode":4}')
    await profile.async_select_option("Local · No discharge")
    assert profile.current_option == "Local · No discharge"
    await switch.async_turn_off()
    assert session.post.call_count == 3
    assert profile.current_option == "Local · No discharge"
    await control.refresh()
    assert profile.current_option == "Self-Consumption"
    await control.refresh()
    assert profile.options == ["Local · Release override"]
    assert profile.current_option is None
    with pytest.raises(HomeAssistantError):
        await profile.async_select_option("Local · Release override")
    assert not switch.available
    await control.refresh()
    for entity in (switch, profile):
        entity._call_on_remove_callbacks()
    coord.export_limit_runtime.stop()
    assert "override may remain active" in caplog.text
    control.stop()
    await control.refresh()


@pytest.mark.parametrize(
    "case",
    [
        "invalid",
        "missing",
        "label",
        "foreign",
        "stale",
        "ack",
        "repeat",
        "expired",
        "error",
        "retry",
        "boolean",
    ],
)
async def test_battery_override_guards(hass, case):
    device = await _prepared_gateway(hass)
    gateway, session = device.gateway, device.session
    first = scheduler()
    if case == "invalid":
        first = scheduler(acb_current_mode=True)
    elif case == "missing":
        gateway.clear()
    elif case == "label":
        first = scheduler(sched_mode_key=["Idle", "Zero Net", "HEMS Charge From Grid"])
    elif case == "foreign":
        first = scheduler(7)
    elif case == "expired":
        gateway._owner = replace(gateway._owner, expires=0)
    elif case == "error":
        first = scheduler(err="error")
    elif case == "retry":
        first = response(status=429)
    session.get.side_effect = [first, scheduler(-1 if case == "stale" else 2)]
    session.post.return_value = response(
        json.dumps(
            {"acb_debug_mode": True if case == "boolean" else 4 if case == "ack" else 2}
        )
    )
    if case == "repeat":

        def duplicate(*args, trace_request_ctx, **kwargs):
            trace_request_ctx()
            trace_request_ctx()

        session.post.side_effect = duplicate
    with pytest.raises(ValueError):
        await gateway.battery_scheduler(device.client, Mock(), 2)
    assert session.post.call_count == int(case in ("stale", "ack", "repeat", "boolean"))


async def test_scheduler_conflict_and_lost_response(hass):
    device = await _prepared_gateway(hass)
    session = device.session
    session.get.side_effect = [scheduler(4), scheduler(), scheduler(), scheduler(2)]

    def failed(*args, trace_request_ctx, **kwargs):
        if session.post.call_count == 2:
            trace_request_ctx()
        raise TimeoutError

    session.post.side_effect = failed
    control = device.gateway.battery_scheduler
    with pytest.raises(ValueError):
        await control(device.client, Mock(), 2, expected=-1)
    session.post.assert_not_called()
    with pytest.raises(TimeoutError):
        await control(device.client, Mock(), 2)
    with pytest.raises(ValueError):
        await control(device.client, Mock(), 2)
    assert session.post.call_count == 2
    assert session.get.call_args.args[0].endswith("/ivp/sc/sched")


async def test_local_overrides_with_locked_ai_settings(
    hass, config_entry, coordinator_factory
):
    """D8.3.6023 reports Zero Net while Enlighten manages the saved AI profile."""
    from homeassistant.exceptions import HomeAssistantError
    from custom_components.enphase_ev.const import (
        OPT_LOCAL_GATEWAY_ENABLED,
        OPT_LOCAL_BATTERY_CONTROL,
    )
    from custom_components.enphase_ev.export_limit_runtime import ExportLimitRuntime
    from custom_components.enphase_ev.number import BatteryReserveNumber
    from custom_components.enphase_ev.select import SystemProfileSelect
    from custom_components.enphase_ev.switch import (
        ChargeFromGridSwitch,
        ChargeFromGridScheduleSwitch,
        DischargeToGridScheduleSwitch,
        RestrictBatteryDischargeScheduleSwitch,
    )

    device = await _prepared_gateway(hass)
    coord = coordinator_factory()
    coord.config_entry = config_entry
    coord.client = device.client
    coord._battery_user_is_owner = True
    payload = {
        "profile": "ai_optimisation",
        "batteryBackupPercentage": 20,
        "siteProfileStatus": "READY",
        "isBatteryChangePending": False,
        "systemTask": False,
        "cfgControl": {
            "show": True,
            "locked": True,
            "enabled": True,
            "scheduleSupported": False,
        },
        "dtgControl": {
            "show": True,
            "locked": True,
            "enabled": True,
            "scheduleSupported": False,
        },
        "rbdControl": {
            "show": True,
            "locked": True,
            "enabled": False,
            "scheduleSupported": False,
        },
    }
    coord.battery_runtime.parse_battery_profile_payload(payload)
    coord.battery_runtime.parse_battery_settings_payload(
        {
            **payload,
            "batteryGridMode": "ImportExport",
            "chargeFromGrid": True,
            "chargeFromGridScheduleEnabled": False,
        }
    )
    assert coord.battery_ai_optimisation_blocks_writes
    assert coord.battery_cfg_control_locked
    assert not coord.charge_from_grid_control_available
    profile = SystemProfileSelect(coord)
    switch = ChargeFromGridSwitch(coord)
    reserve = BatteryReserveNumber(coord)
    schedules = [
        ChargeFromGridScheduleSwitch(coord),
        DischargeToGridScheduleSwitch(coord),
        RestrictBatteryDischargeScheduleSwitch(coord),
    ]
    options = {OPT_LOCAL_GATEWAY_ENABLED: True}
    hass.config_entries.async_update_entry(config_entry, options=options)
    coord.export_limit_runtime = ExportLimitRuntime(coord)
    assert coord.export_limit_runtime.local_battery is None
    assert switch.extra_state_attributes["read_only"] is True
    assert "Local · No discharge" not in profile.options
    hass.config_entries.async_update_entry(
        config_entry, options={**options, OPT_LOCAL_BATTERY_CONTROL: True}
    )
    with patch(
        "custom_components.enphase_ev.export_limit_runtime.LocalGateway",
        return_value=device.gateway,
    ):
        coord.export_limit_runtime = ExportLimitRuntime(coord)
    control = coord.export_limit_runtime.local_battery
    session = device.session
    session.get.side_effect = [
        scheduler(),
        scheduler(),
        scheduler(2),
        scheduler(2),
        scheduler(4),
        scheduler(4),
        scheduler(),
    ]
    await control.refresh()
    assert profile.current_option == "AI Optimisation"
    assert switch.available and not switch.is_on
    assert switch.extra_state_attributes["gateway_charge_from_grid_allowed"] is True
    assert "Local · Discharge to grid" in profile.options
    coord._battery_grid_mode = "ImportOnly"
    assert "Local · Discharge to grid" not in profile.options
    coord._battery_grid_mode = "ImportExport"
    coord._battery_user_is_owner = False
    assert not switch.available
    assert list(control.modes) == ["Local · Release override"]
    coord._battery_user_is_owner = True
    assert reserve.native_value == 20
    assert [s.is_on for s in schedules] == [False, True, False]
    session.post.return_value = response('{"acb_debug_mode":2}')
    await switch.async_turn_on()
    assert switch.is_on
    assert profile.current_option == "Local · Charge from grid"
    assert profile.extra_state_attributes["cloud_system_profile"] == "ai_optimisation"
    session.post.return_value = response('{"acb_debug_mode":4}')
    await profile.async_select_option("Local · No discharge")
    assert reserve.native_value == 20
    assert all(s.extra_state_attributes["read_only"] for s in schedules)
    assert [s.is_on for s in schedules] == [False, True, False]
    session.post.return_value = response('{"acb_debug_mode":-1}')
    await profile.async_select_option("Local · Release override")
    assert profile.current_option == "AI Optimisation"
    assert [call.kwargs["json"] for call in session.post.call_args_list] == [
        {"acb_debug_mode": mode} for mode in (2, 4, -1)
    ]
    assert all(
        call.args[0] == "https://envoy.local/ivp/sc/sched"
        for call in session.post.call_args_list
    )
    assert coord.battery_ai_optimisation_blocks_writes
    for permission in [False, None, 1]:
        session.get.side_effect = [
            scheduler(**{"Charge From Grid Allowed": permission})
        ]
        await control.refresh()
        assert not switch.available
        assert "Local · Charge from grid" not in profile.options
    session.get.side_effect = [
        scheduler(),
        scheduler(**{"Charge From Grid Allowed": False}),
    ]
    await control.refresh()
    assert switch.available
    with pytest.raises(HomeAssistantError):
        await switch.async_turn_on()
    assert session.post.call_count == 3


@pytest.fixture
async def local_controls(hass, config_entry, coordinator_factory):
    from custom_components.enphase_ev.const import (
        OPT_LOCAL_GATEWAY_ENABLED,
        OPT_LOCAL_BATTERY_CONTROL,
    )
    from custom_components.enphase_ev.local_battery import LocalBattery
    from custom_components.enphase_ev.select import SystemProfileSelect
    from custom_components.enphase_ev.switch import ChargeFromGridSwitch

    device = await _prepared_gateway(hass)
    coord = coordinator_factory()
    coord.config_entry = config_entry
    hass.config_entries.async_update_entry(
        config_entry,
        options={OPT_LOCAL_GATEWAY_ENABLED: True, OPT_LOCAL_BATTERY_CONTROL: True},
    )
    coord.client = device.client
    coord._battery_user_is_owner = True
    coord.battery_runtime._record_grid_mode("ImportExport")
    coord._battery_charge_from_grid = True
    coord._battery_profile = "self-consumption"
    control = LocalBattery(coord, device.gateway)
    coord.export_limit_runtime.local_battery = control
    return (
        control,
        device.session,
        SystemProfileSelect(coord),
        ChargeFromGridSwitch(coord),
    )


async def test_changed_mode_label_blocks_switch_release(local_controls):
    from homeassistant.exceptions import HomeAssistantError

    control, session, profile, switch = local_controls

    def changed():
        return scheduler(
            2, sched_mode_key=["ID - Idle", "ZN - Zero Net", "HEMS Charge From Grid"]
        )

    session.get.side_effect = [scheduler(2), changed(), changed(), scheduler()]
    await control.refresh()
    assert switch.available and switch.is_on
    with pytest.raises(HomeAssistantError):
        await switch.async_turn_off()
    session.post.assert_not_called()
    assert not switch.available and switch.is_on is None
    assert profile.options == ["Local · Release override"]
    session.post.return_value = response('{"acb_debug_mode":-1}')
    await profile.async_select_option("Local · Release override")
    assert session.post.call_args.kwargs["json"] == {"acb_debug_mode": -1}


async def test_scheduler_loss_and_recovery(local_controls, caplog):
    import logging

    control, session, profile, switch = local_controls
    caplog.set_level(logging.INFO, logger="custom_components.enphase_ev.local_battery")
    session.get.side_effect = [
        scheduler(4),
        TimeoutError("secret"),
        response(status=500),
        scheduler(),
        scheduler(),
    ]
    await control.refresh()
    assert profile.current_option == "Local · No discharge"
    await control.refresh()
    await control.refresh()
    assert not profile.available and not switch.available
    await control.refresh()
    await control.refresh()
    assert caplog.text.count("battery scheduler unavailable") == 1
    assert caplog.text.count("battery scheduler available again") == 1
    assert caplog.text.count("override changed unexpectedly") == 1
    assert "secret" not in caplog.text
    assert profile.current_option == "Self-Consumption"
    session.post.assert_not_called()


async def test_release_available_during_system_task(local_controls):
    from custom_components.enphase_ev.select import _retain_system_profile

    control, session, profile, _ = local_controls
    control.coord._battery_system_task = True
    with patch(
        "custom_components.enphase_ev.select._type_available", return_value=True
    ):
        assert _retain_system_profile(control.coord)
    session.get.side_effect = [scheduler(4), scheduler(4), scheduler()]
    session.post.return_value = response('{"acb_debug_mode":-1}')
    await control.refresh()
    assert profile.available
    assert set(profile.options) == {"Local · No discharge", "Local · Release override"}
    await profile.async_select_option("Local · Release override")
    assert session.post.call_args.kwargs["json"] == {"acb_debug_mode": -1}


async def test_cancelled_override_invalidates_old_reading(local_controls, caplog):
    control, session, profile, switch = local_controls
    session.get.side_effect = [scheduler(), scheduler(), asyncio.CancelledError()]
    session.post.return_value = response('{"acb_debug_mode":2}')
    await control.refresh()
    with pytest.raises(asyncio.CancelledError):
        await switch.async_turn_on()
    assert not profile.available
    assert switch.is_on is None
    control.stop()
    assert "override may remain active" in caplog.text


async def test_local_profile_keeps_cloud_eligibility(local_controls):
    from homeassistant.exceptions import ServiceValidationError

    control, session, profile, _ = local_controls
    session.get.side_effect = [scheduler()]
    await control.refresh()
    assert "Self-Consumption" in profile.options
    control.coord._battery_system_task = True
    assert "Self-Consumption" not in profile.options
    assert profile.current_option is None
    with pytest.raises(ServiceValidationError):
        await profile.async_select_option("Self-Consumption")
    control.coord._battery_system_task = False
    control.coord._battery_user_is_owner = False
    control.coord._battery_user_is_installer = False
    assert control.coord.battery_write_access is False
    assert "Self-Consumption" not in profile.options
    assert profile.current_option is None
    session.post.assert_not_called()


@pytest.mark.parametrize("stop", [True, False])
async def test_scheduler_poll_teardown(local_controls, stop):
    control, session, _, _ = local_controls
    entered = asyncio.Event()
    listener = Mock()
    session.get.side_effect = [scheduler(2)]
    await control.refresh()
    previous = control.state

    async def blocked(*args, **kwargs):
        entered.set()
        await asyncio.Future()

    with patch.object(
        control.gateway, "battery_scheduler", side_effect=blocked
    ) as read:
        remove = control.subscribe(listener)
        control._poll()
        await entered.wait()
        task = control._poll_task
        if stop:
            control.stop()
            control._poll()
        else:
            remove()
        with pytest.raises(asyncio.CancelledError):
            await task
        if stop:
            assert control.state is previous
            remove()
        read.assert_awaited_once()
        listener.assert_not_called()


async def test_busy_gateway_keeps_grid_switch_on_reload(local_controls):
    from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData
    from custom_components.enphase_ev.switch import (
        ChargeFromGridSwitch,
        async_setup_entry,
    )

    control, session, _, _ = local_controls
    coord = control.coord
    coord._battery_system_task = True
    coord._devices_inventory_ready = True
    entry = coord.config_entry
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    added = []
    with patch(
        "custom_components.enphase_ev.switch._type_available", return_value=True
    ):
        await async_setup_entry(
            coord.hass, entry, lambda entities, **kwargs: added.extend(entities)
        )
    (switch,) = [entity for entity in added if isinstance(entity, ChargeFromGridSwitch)]
    session.get.side_effect = [scheduler(2), scheduler(2), scheduler()]
    session.post.return_value = response('{"acb_debug_mode":-1}')
    await control.refresh()
    assert switch.available and switch.is_on
    await switch.async_turn_off()
    assert session.post.call_args.kwargs["json"] == {"acb_debug_mode": -1}


async def test_switch_off_detects_already_lost_override(local_controls, caplog):
    control, session, _, switch = local_controls
    session.get.side_effect = [scheduler(2), scheduler(), scheduler()]
    await control.refresh()
    assert switch.is_on
    await switch.async_turn_off()
    assert switch.is_on is False
    await control.refresh()
    session.post.assert_not_called()
    assert caplog.text.count("override changed unexpectedly") == 1


async def test_shutdown_warns_after_last_entity_removed(hass, local_controls, caplog):
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP

    control, session, _, _ = local_controls
    session.get.side_effect = [scheduler(2), scheduler(2)]
    for _ in range(2):
        remove = control.subscribe(Mock())
        await control._poll_task
        remove()
    assert "override may remain active" not in caplog.text
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    control.stop()
    assert caplog.text.count("override may remain active") == 1


async def test_retired_coordinator_ignores_completed_scheduler_read(local_controls):
    control, session, _, _ = local_controls
    listener = Mock()
    session.get.side_effect = [scheduler(2)]
    await control.refresh()
    previous = control.state

    async def retire_before_return(*args, **kwargs):
        control.coord._runtime_stopped = True
        return previous._replace(override=-1), False

    with patch.object(
        control.gateway, "battery_scheduler", side_effect=retire_before_return
    ):
        remove = control.subscribe(listener)
        await control._poll_task
        assert control.state is previous
        listener.assert_not_called()
        remove()
        control.stop()


@pytest.mark.parametrize("reason", ["failed", "expired", "unknown"])
async def test_grid_overrides_require_fresh_permissions(local_controls, reason):
    from homeassistant.exceptions import HomeAssistantError
    from custom_components.enphase_ev.const import BatteryOverride

    control, session, profile, switch = local_controls
    session.get.side_effect = [
        scheduler(),
        scheduler(),
        scheduler(),
        scheduler(2),
        scheduler(2),
        scheduler(),
    ]
    await control.refresh()
    assert switch.available
    assert "Local · Discharge to grid" in profile.options
    runtime = control.coord.battery_runtime
    if reason == "failed":
        runtime.settings_read_failed = True
    elif reason == "expired":
        runtime.grid_mode_verified_at = datetime.now(UTC) - timedelta(days=1)
    else:
        runtime.grid_mode_verified_at = None
    assert not switch.available
    assert "Local · Discharge to grid" not in profile.options
    for mode in (BatteryOverride.CHARGE_FROM_GRID, BatteryOverride.DISCHARGE_TO_GRID):
        with pytest.raises(HomeAssistantError):
            await control.set_override(mode)
    session.post.assert_not_called()
    await control.refresh()
    assert switch.available and switch.is_on
    session.post.return_value = response('{"acb_debug_mode":-1}')
    await switch.async_turn_off()
    assert control.released


async def test_denied_override_does_not_warn_at_shutdown(local_controls, caplog):
    from homeassistant.exceptions import HomeAssistantError

    control, session, _, switch = local_controls
    session.get.side_effect = [scheduler(), scheduler()]
    await control.refresh()
    control.coord._battery_system_task = True
    with pytest.raises(HomeAssistantError):
        await switch.async_turn_on()
    session.post.assert_not_called()
    control.stop()
    assert "override may remain active" not in caplog.text


async def test_nested_ack_still_verifies_override(local_controls):
    from homeassistant.exceptions import HomeAssistantError

    control, session, _, switch = local_controls
    session.get.side_effect = [scheduler(), scheduler(), scheduler(2)]
    session.post.return_value = response("[" * 5000 + "]" * 5000)
    await control.refresh()
    with pytest.raises(HomeAssistantError):
        await switch.async_turn_on()
    session.post.assert_called_once()
    assert switch.is_on


def _set_iq_gateway_inventory(coord):
    from custom_components.enphase_ev.inventory_view import InventoryView

    coord.inventory_view = InventoryView(coord)
    coord.inventory_runtime = SimpleNamespace(
        gateway_phase_map=Mock(return_value={}),
        gateway_inventory_empty=False,
        gateway_inventory_ready=True,
        unverified_gateway_serials=set(),
        gateway_phase_map_preferred_serial=lambda: SERIAL,
        gateway_phase_map_explicit_preference=lambda: (SERIAL, False),
    )
    coord.inventory_view._type_bucket_members = Mock(
        return_value=[{"serial_number": SERIAL, "name": "IQ Gateway"}]
    )
    coord.battery_has_encharge = False
    coord.battery_has_enpower = False
    coord.battery_has_acb = False


class _MonitorClock:
    """Pause one reader at its next poll or cooldown."""

    def __init__(self, display):
        self.display = display
        self.intervals = asyncio.Queue()
        self.resume = asyncio.Event()

    async def sleep(self, delay):
        self.intervals.put_nowait(delay)
        await self.resume.wait()
        self.resume.clear()

    async def wait_for_poll(self, started, *, deadline=None):
        await self.sleep(self.display.local_power_interval)

    async def advance(self):
        self.resume.set()
        return await asyncio.wait_for(self.intervals.get(), 2)


@pytest.fixture
async def iq_gateway_power_monitor(hass, http, iq_gateway_production_meter, request):
    """Pause at each poll or cooldown until the test advances the reader."""
    from custom_components.enphase_ev.live_status import LiveStatusRuntime
    from custom_components.enphase_ev.const import OPT_LOCAL_GATEWAY_ENABLED

    display = LiveStatusRuntime()
    display.configure_fields(frozenset({"solar_w"}))
    gateway = LocalGateway(PIN)
    coord = _gateway_coordinator(hass, http.client)
    coord.config_entry = SimpleNamespace(
        options={OPT_LOCAL_GATEWAY_ENABLED: True, OPT_LOCAL_GATEWAY_PIN: PIN}
    )
    coord.live_status_runtime = display
    coord.runtime_active = True
    _set_iq_gateway_inventory(coord)
    coord.iter_battery_serials = lambda: []
    config = [iq_gateway_production_meter]
    reading = dict(eid=1, timestamp=int(time.time()) - 21, activePower=812.3)
    meters = json.dumps(config)
    sample = json.dumps([reading])
    http.side_effect = [
        response(INFO),
        response(owner()),
        response(json.dumps(getattr(request, "param", BODY))),
        response(meters),
        response(sample),
    ]
    seen = []
    display.subscribe(
        "current_production_power", lambda: seen.append(display.source), Mock()
    )
    clock = _MonitorClock(display)

    async def resume_until_stopped():
        clock.resume.set()
        await asyncio.wait_for(asyncio.shield(gateway._power_task), 2)

    with (
        patch(
            "custom_components.enphase_ev.local_gateway.asyncio",
            Mock(wraps=asyncio, sleep=clock.sleep),
        ),
        patch.object(display, "wait_for_local_poll", side_effect=clock.wait_for_poll),
    ):
        gateway.observe(coord, CLOUD, Mock())
        await gateway._task
        task = gateway._power_task
        try:
            assert await asyncio.wait_for(clock.intervals.get(), 2) == 30
            assert display.snapshot.solar_w == 812.3
            health = gateway.diagnostics()
            assert health["power_status"] == "active"
            assert health["power_last_success"] == int(
                display.snapshot.received_at.timestamp()
            )
            for private in (SERIAL, PIN, gateway._owner.token):
                assert private not in str(health)
            assert http.call_args_list[3].args[0] == "https://envoy.local/ivp/meters"
            assert (
                http.call_args_list[4].args[0]
                == "https://envoy.local/ivp/meters/readings"
            )
            yield SimpleNamespace(
                gateway=gateway,
                display=display,
                coord=coord,
                advance=clock.advance,
                intervals=clock.intervals,
                resume_until_stopped=resume_until_stopped,
                seen=seen,
                sample=sample,
                meters=meters,
                fresh=json.dumps([dict(reading, timestamp=reading["timestamp"] + 1)]),
            )
        finally:
            gateway.clear()
            await gateway.drain()
        assert task.done()
        assert gateway.diagnostics()["power_last_success"] is None
        for call in http.call_args_list[3:]:
            if call.args[0].endswith("/info.xml"):
                continue
            assert call.kwargs["allow_redirects"] is False
            assert call.kwargs["ssl"].fingerprint == bytes.fromhex(PIN)
            assert set(call.kwargs["headers"]) == {"Authorization"}


@pytest.mark.parametrize("iq_gateway_power_monitor", [METADATA_ONLY], indirect=True)
async def test_metadata_only_power_without_export_control(
    iq_gateway_power_monitor, http
):
    monitor = iq_gateway_power_monitor
    gateway = monitor.gateway
    assert monitor.display.source == "local_gateway"
    assert gateway.attributes() == {"local_gateway": {"status": "metadata_only"}}
    assert gateway.last_reading is None
    assert not gateway.synchronized
    assert not gateway._writable
    http.side_effect = [response(INFO), response(json.dumps(METADATA_ONLY))]
    with pytest.raises(ValueError):
        await gateway.prepare(http.client)
    assert http.call_count == 7


@pytest.mark.parametrize(
    "data",
    [
        dict(METADATA_ONLY, version="unknown"),
        dict(METADATA_ONLY, date=None),
        dict(METADATA_ONLY, unexpected=True),
    ],
)
async def test_unknown_settings_do_not_start_monitors(hass, http, data):
    gateway = LocalGateway(PIN)
    http.side_effect = [response(INFO), response(owner()), response(json.dumps(data))]
    with patch.object(gateway, "_start_monitors") as start:
        gateway.observe(_gateway_coordinator(hass, http.client), CLOUD, Mock())
        await gateway._task
        start.assert_not_called()
    assert gateway.diagnostics()["last_failure"]["stage"] == "settings"
    gateway.clear()


@pytest.mark.parametrize(
    "reason",
    [
        "expired",
        "stopped",
        "has_generator",
        "acb",
        "has_acb",
        "encharge",
        "has_iq_battery",
        "ambiguous",
        "phase_only",
        "denied",
    ],
)
async def test_gateway_power_stops(iq_gateway_power_monitor, http, reason):
    monitor = iq_gateway_power_monitor
    gateway = monitor.gateway
    http.side_effect = [response(status=401)]
    if reason == "expired":
        gateway._owner = replace(gateway._owner, expires=0)
    elif reason == "stopped":
        monitor.coord.runtime_active = False
    elif reason in ("ambiguous", "phase_only"):
        second = {"serial_number": "111111111111"}
        if reason == "phase_only":
            monitor.coord.inventory_runtime.gateway_phase_map_for_serial = (
                lambda serial: ({} if serial == second["serial_number"] else None)
            )
        else:
            second["name"] = "IQ Gateway"
        monitor.coord.inventory_view._type_bucket_members.return_value.append(second)
        assert monitor.coord.inventory_view.primary_gateway_serial() == SERIAL
    elif reason != "denied":
        monitor.coord.battery_has_acb = True if reason == "acb" else None
        monitor.coord.battery_has_encharge = reason == "encharge"
        monitor.coord.inventory_runtime.gateway_phase_map.return_value = {
            SERIAL: {reason: True}
        }
        monitor.display.configure_fields(frozenset({"solar_w", "grid_w", "home_w"}))
    await monitor.resume_until_stopped()
    assert http.call_count == (6 if reason == "denied" else 5)
    if reason not in ("expired", "denied"):
        assert gateway.diagnostics()["power_failure_stage"] == (
            "session_retired" if reason == "stopped" else "inventory"
        )
    assert monitor.seen == ["local_gateway", "polling"]


@pytest.mark.parametrize("lead", [None, 20, 31])
async def test_iq_gateway_restart_rejects_frozen_meter(
    iq_gateway_power_monitor, http, monkeypatch, lead
):
    monitor = iq_gateway_power_monitor
    gateway = monitor.gateway
    now = int(time.time())
    clock = Mock(wraps=time)
    monkeypatch.setattr(
        "custom_components.enphase_ev.api_client.local_power.time", clock
    )
    clock.time.return_value = now
    frozen = monitor.sample
    if lead is not None:
        frozen = json.dumps([dict(eid=1, timestamp=now + lead, activePower=999)])
        http.side_effect = [response(frozen)]
        assert await monitor.advance() == 30
    monitor.coord.runtime_active = False
    await monitor.resume_until_stopped()
    assert monitor.seen == ["local_gateway", "polling"]
    monitor.coord.runtime_active = True
    clock.time.return_value = now + 30
    http.side_effect = [
        response(INFO),
        response(json.dumps(BODY)),
        response(monitor.meters),
        response(frozen),
        response(json.dumps([dict(eid=1, timestamp=now + 32, activePower=810)])),
    ]
    gateway._next = 0
    gateway.observe(monitor.coord, CLOUD, Mock())
    await gateway._task
    assert await asyncio.wait_for(monitor.intervals.get(), 2) == 30
    assert monitor.display.source == "polling"
    assert await monitor.advance() == 30
    assert monitor.display.snapshot.solar_w == 810
    assert monitor.seen == ["local_gateway", "polling", "local_gateway"]


@pytest.mark.parametrize("state", ["steady", "trial", "expired"])
async def test_gateway_power_duplicate(iq_gateway_power_monitor, http, state):
    monitor = iq_gateway_power_monitor
    display = monitor.display
    http.side_effect = [response(monitor.sample)]
    if state == "trial":
        display._snapshot = replace(display.snapshot, solar_w=10)
        assert display.source == "live_status"
    elif state == "expired":
        display.clear_local_power()
        assert monitor.gateway.diagnostics()["power_status"] == "stale"
    assert await monitor.advance() == 30
    assert monitor.gateway.diagnostics()["power_status"] == (
        "stale" if state == "expired" else "active"
    )
    assert display.has_local_power == (state != "expired")


async def test_local_power_transport_retries(iq_gateway_power_monitor, http):
    """Keep successful discovery and charge data through lost readings."""
    monitor = iq_gateway_power_monitor
    monitor.display._set_live_power_active(True)
    monitor.coord.iter_battery_serials = lambda: ["a"]
    monitor.display.configure_fields(
        frozenset({"solar_w", "battery_w", "battery_charge_pct"})
    )
    paths = []

    def fail_reading(url, **kwargs):
        path = url.rsplit("/", 1)[-1]
        paths.append(path)
        if path == "meters":
            return response(monitor.meters)
        if path == "secctrl":
            return response('{"agg_soc": 28}')
        if path == "power":
            return response('{"devices:":[{"serial_num":"a","real_power_mw":0}]}')
        assert path == "readings"
        raise aiohttp.ServerDisconnectedError()

    http.side_effect = fail_reading
    for _ in range(6):
        assert await monitor.advance() == 5
        assert not monitor.display.has_local_power
    assert paths == ["secctrl"] + ["power", "readings"] * 6


async def test_gateway_write_during_stalled_power_read(hass):
    """Foreground preflight, dispatch and confirmation never await telemetry."""
    from custom_components.enphase_ev.const import OPT_LOCAL_GATEWAY_ENABLED
    from custom_components.enphase_ev.live_status import LiveStatusRuntime

    device = await _prepared_gateway(hass)
    gateway, coord = device.gateway, device.coordinator
    coord.config_entry = SimpleNamespace(
        options={OPT_LOCAL_GATEWAY_ENABLED: True, OPT_LOCAL_GATEWAY_PIN: PIN}
    )
    coord.runtime_active = True
    _set_iq_gateway_inventory(coord)
    coord.iter_battery_serials = lambda: []
    coord.live_status_runtime = LiveStatusRuntime()
    coord.live_status_runtime.configure_fields(frozenset({"solar_w"}))
    pending = asyncio.Event()
    original_get = device.session.get
    stalled = response()

    async def wait_for_cancel():
        pending.set()
        await asyncio.Event().wait()

    stalled.__aenter__.side_effect = wait_for_cancel

    def get(url, **kwargs):
        if url.endswith("/ivp/meters"):
            return stalled
        return original_get(url, **kwargs)

    device.session.get = get
    gateway._start_monitors(coord, gateway._scope)
    try:
        async with asyncio.timeout(2):
            await pending.wait()
            result = await gateway.write(
                device.client,
                device.baseline,
                device.watts,
                6980.0,
                Mock(),
                AsyncMock(),
            )
        assert result is LocalWriteResult.CONFIRMED
        device.session.post.assert_called_once()
        assert not gateway._power_task.done()
    finally:
        gateway.clear()
        await gateway.drain()


async def _assert_iq_gateway_recovery(monitor, http, *, rediscover=True):
    assert monitor.gateway.diagnostics()["power_status"] == "unavailable"
    assert monitor.gateway._owner.usable
    assert monitor.seen == ["local_gateway", "polling"]
    before = http.call_count
    discovery = [response(monitor.meters)] if rediscover else []
    http.side_effect = [*discovery, response(monitor.fresh)]
    assert await monitor.advance() == 30
    expected = ["https://envoy.local/ivp/meters"] if rediscover else []
    expected.append("https://envoy.local/ivp/meters/readings")
    assert [call.args[0] for call in http.call_args_list[before:]] == expected
    assert monitor.seen == ["local_gateway", "polling", "local_gateway"]
    assert monitor.gateway.diagnostics()["power_status"] == "active"


@pytest.mark.parametrize(
    ("failure", "rediscover"),
    [
        (TimeoutError(), False),
        (OSError(), False),
        (aiohttp.ClientPayloadError(), False),
        (PermissionError(), True),
        (aiohttp.ServerFingerprintMismatch(b"a", b"b", "host", 443), True),
    ],
)
async def test_iq_gateway_power_network_recovery(
    iq_gateway_power_monitor, http, failure, rediscover
):
    monitor = iq_gateway_power_monitor
    http.side_effect = [failure]
    assert await monitor.advance() == 30
    await _assert_iq_gateway_recovery(monitor, http, rediscover=rediscover)


async def test_iq_gateway_power_retry_after(iq_gateway_power_monitor, http):
    monitor = iq_gateway_power_monitor
    http.side_effect = [response(status=503)]
    assert await monitor.advance() == 30
    assert await monitor.advance() > 590
    monitor.gateway._device_after = 0
    await _assert_iq_gateway_recovery(monitor, http)


async def test_iq_gateway_power_parser_recovery(iq_gateway_power_monitor, http):
    monitor = iq_gateway_power_monitor
    http.side_effect = [response("[]")]
    # Python JSON depth limits vary by build. Simulate the parser failure.
    with patch(
        "custom_components.enphase_ev.api_client.local_gateway_surface.json"
    ) as parser:
        parser.loads.side_effect = RecursionError
        assert await monitor.advance() == 30
        parser.loads.assert_called_once()
    await _assert_iq_gateway_recovery(monitor, http)


async def test_iq_gateway_power_denial_recovery(iq_gateway_power_monitor, http):
    monitor = iq_gateway_power_monitor
    failure = response(status=403)
    http.side_effect = [failure]

    async def save_after_release():
        failure.__aexit__.assert_awaited_once()
        assert monitor.gateway._power_status == "unavailable"

    monitor.gateway._save_deadlines = AsyncMock(side_effect=save_after_release)
    assert await monitor.advance() > 290
    monitor.gateway._save_deadlines.assert_awaited_once()
    monitor.gateway._access_retry["power"] = 0
    await _assert_iq_gateway_recovery(monitor, http)


async def test_gateway_power_denial_is_scoped_and_persisted():
    from custom_components.enphase_ev.api_client.local_gateway_surface import (
        GatewayResponse,
    )

    store = SimpleNamespace(
        async_load=AsyncMock(return_value=None), async_save=AsyncMock()
    )
    gateway = LocalGateway(PIN)
    await gateway.restore_deadlines(store)
    previous = gateway._owner
    gateway._owner = parse_owner_token(owner(), SERIAL)
    await gateway._optional_response(
        GatewayResponse(401, None), previous, resource="power"
    )
    assert gateway._owner.usable
    await gateway._optional_response(
        GatewayResponse(403, 900), gateway._owner, resource="power"
    )
    store.async_load.return_value = store.async_save.await_args.args[0]
    restored = LocalGateway(PIN)
    await restored.restore_deadlines(store)
    assert restored._access_retry["power"] > time.monotonic() + 890
    assert restored._device_after < time.monotonic()
    await gateway._optional_response(
        GatewayResponse(401, 600), previous, resource="power"
    )
    assert gateway._owner.usable
    assert gateway._device_after > time.monotonic() + 590
    assert store.async_save.await_args.args[0]["device"] > time.time() + 590


def test_iq_gateway_complete_household_balance():
    coord = SimpleNamespace()
    _set_iq_gateway_inventory(coord)
    coord.inventory_runtime.gateway_phase_map.return_value = {
        SERIAL: {"has_iq_battery": True}
    }
    view = coord.inventory_view
    assert view.supports_local_power(
        SERIAL, frozenset({"home_w", "grid_w", "solar_w", "battery_w"})
    )


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {},
        {"configured_backup_soc": 20, "adjusted_backup_soc": True},
        {"configured_backup_soc": "20", "adjusted_backup_soc": 20},
        {"configured_backup_soc": 101, "adjusted_backup_soc": 20},
        {"configured_backup_soc": 0, "adjusted_backup_soc": float("nan")},
    ],
)
def test_invalid_local_reserve(payload):
    from custom_components.enphase_ev.local_reserve import ReserveReading

    with pytest.raises(ValueError):
        ReserveReading.parse(payload)


@pytest.fixture
async def reserve_site(hass, config_entry, coordinator_factory):
    from custom_components.enphase_ev.const import OPT_LOCAL_GATEWAY_ENABLED
    from custom_components.enphase_ev.export_limit_runtime import ExportLimitRuntime
    from custom_components.enphase_ev.number import BatteryReserveNumber

    device = await _prepared_gateway(hass)
    coord = coordinator_factory()
    coord.config_entry = config_entry
    coord.client = device.client
    coord._battery_backup_percentage = 20
    coord.async_set_battery_reserve = AsyncMock()
    hass.config_entries.async_update_entry(
        config_entry,
        options={OPT_LOCAL_GATEWAY_ENABLED: True, OPT_LOCAL_GATEWAY_PIN: PIN},
    )
    with patch(
        "custom_components.enphase_ev.export_limit_runtime.LocalGateway",
        return_value=device.gateway,
    ):
        coord.export_limit_runtime = ExportLimitRuntime(coord)
    entity = BatteryReserveNumber(coord)
    entity.hass = hass
    entity.async_write_ha_state = Mock()
    get = device.session.get
    get.reset_mock()

    with patch.object(
        type(coord.inventory_view),
        "verified_primary_gateway_identity",
        return_value=(SERIAL, False),
    ) as identity:
        try:
            yield coord, entity, device, identity
        finally:
            entity._call_on_remove_callbacks()
            await device.gateway.drain()


def _reserve_response(configured, adjusted):
    return response(
        json.dumps(
            {
                "configured_backup_soc": configured,
                "adjusted_backup_soc": adjusted,
                "ENC_agg_backup_energy": configured * 100,
                "Max_energy": 10000,
            }
        )
    )


async def _start_reserve_monitor(entity):
    """Wait for the first read attempt, including a denied response."""
    await entity.async_added_to_hass()
    local = entity._local
    async with asyncio.timeout(3):
        while local._last_read_started_at == float("-inf"):
            await asyncio.sleep(0)
    return local


@pytest.mark.parametrize(
    ("cloud", "configured", "adjusted", "expect_write"),
    [
        (20, 20, 20, False),
        (20, 20, 21, False),
        (21, 20, 20, True),
        (20, 21, 20, True),
        (20, 21, 21, True),
    ],
)
async def test_reserve_noop_requires_both_sources(
    reserve_site, cloud, configured, adjusted, expect_write
):
    coord, entity, device, _ = reserve_site
    coord._battery_backup_percentage = cloud
    device.session.get.side_effect = [_reserve_response(configured, adjusted)]
    await _start_reserve_monitor(entity)
    assert entity.native_value == adjusted
    await entity.async_set_native_value(20)
    if expect_write:
        coord.async_set_battery_reserve.assert_awaited_once_with(20)
    else:
        coord.async_set_battery_reserve.assert_not_awaited()
    device.session.post.assert_not_called()


async def test_reserve_waits_for_configured_and_adjusted_match(reserve_site):
    from custom_components.enphase_ev.control_updates import ControlUpdate

    coord, entity, device, _ = reserve_site
    get = device.session.get

    get.side_effect = [
        _reserve_response(20, 20),
        _reserve_response(21, 20),
        _reserve_response(21, 21),
    ]
    local = await _start_reserve_monitor(entity)
    assert local.reading == (20, 20)
    assert entity.extra_state_attributes["reserve_source"] == "local_gateway"
    assert get.call_args.args[0].endswith("/ivp/ensemble/secctrl")
    assert get.call_args.kwargs["allow_redirects"] is False
    assert isinstance(get.call_args.kwargs["ssl"], aiohttp.Fingerprint)
    start = local._last_read_started_at
    publish = entity.async_write_ha_state
    await local.poll(start + 5, publish)
    get.assert_called_once()
    await entity.async_set_native_value(21)
    coord.async_set_battery_reserve.assert_awaited_once_with(21)
    key = ("battery_reserve", None)
    update = ControlUpdate(
        "battery_profile", {"reserve": 21}, start + 6, submitting=False
    )
    coord.control_updates.updates[key] = update
    await local.poll(start + 10, publish)
    assert entity.native_value == 20
    assert not entity.extra_state_attributes["locally_confirmed"]
    await local.poll(start + 15, publish)
    assert entity.native_value == 21
    attrs = entity.extra_state_attributes
    assert attrs["locally_confirmed"] and attrs["pending"]
    assert attrs["control_update_status"] == "locally_confirmed"
    assert attrs["cloud_reserve_percentage"] == 20
    assert update.status == "pending"
    update.status = "confirmed"
    coord._battery_backup_percentage = 21
    assert entity.extra_state_attributes["control_update_status"] == "confirmed"
    await local.poll(start + 20, publish)
    assert get.call_count == 3
    device.session.post.assert_not_called()


async def test_profile_restore_supersedes_previous_reserve_confirmation(reserve_site):
    from custom_components.enphase_ev.control_updates import ControlUpdate

    coord, entity, device, _ = reserve_site
    coord._battery_backup_percentage = 21
    device.session.get.side_effect = [
        _reserve_response(21, 21),
        _reserve_response(20, 20),
    ]
    key = ("battery_reserve", None)
    update = ControlUpdate(
        "battery_profile",
        {"reserve": 21},
        time.monotonic(),
        status="confirmed",
        submitting=False,
    )
    coord.control_updates.updates[key] = update
    local = await _start_reserve_monitor(entity)
    assert entity.extra_state_attributes["locally_confirmed"]
    start = local._last_read_started_at
    restore = ControlUpdate(
        "battery_profile", {"reserve": 20}, start + 1, submitting=False
    )
    # The profile transaction holds the reserve over the older direct edit.
    coord.control_updates.updates[("system_profile", None)] = restore
    coord.control_updates.hold_related(
        "battery_reserve", None, restore, {"reserve": 21}
    )
    assert coord.control_updates.updates[key] is update
    assert entity.extra_state_attributes["control_update_status"] == "pending"
    assert not entity.extra_state_attributes["locally_confirmed"]
    await local.poll(start + 5, entity.async_write_ha_state)
    assert entity.native_value == 20
    assert entity.extra_state_attributes["locally_confirmed"]
    device.session.post.assert_not_called()


async def test_reserve_falls_back_on_expiry_and_ambiguous_identity(reserve_site):
    coord, entity, device, identity = reserve_site
    coord._battery_backup_percentage = 21
    device.session.get.side_effect = [_reserve_response(20, 20)]
    local = await _start_reserve_monitor(entity)
    assert entity.native_value == 20
    start = local._last_read_started_at
    local._last_read_started_at = time.monotonic() - 41
    assert entity.native_value == 21
    local._last_read_started_at = start
    identity.return_value = (None, True)
    await local.poll(start + 5, entity.async_write_ha_state)
    assert local.reading is None
    device.session.post.assert_not_called()


async def test_reserve_denial_recovery(reserve_site):
    coord, entity, device, _ = reserve_site
    get = device.session.get
    get.side_effect = [response(status=403), response(status=401)]
    coord._battery_backup_percentage = 21
    store = SimpleNamespace(
        async_load=AsyncMock(return_value=None), async_save=AsyncMock()
    )
    await device.gateway.restore_deadlines(store)
    local = await _start_reserve_monitor(entity)
    publish = entity.async_write_ha_state
    start = local._last_read_started_at
    assert entity.extra_state_attributes["reserve_source"] == "battery_config"
    assert device.gateway._owner.usable
    # Pass the idle interval so the gateway cooldown blocks this read.
    await local.poll(start + 31, publish)
    assert local._last_read_started_at == start + 31
    assert get.call_count == 1
    store.async_load.return_value = store.async_save.await_args.args[0]
    restored = LocalGateway(PIN)
    await restored.restore_deadlines(store)
    assert restored._access_retry["reserve"] > time.monotonic() + 290
    assert restored._access_retry["power"] < time.monotonic()
    device.gateway._access_retry["reserve"] = 0
    await local.poll(start + 62, publish)
    assert not device.gateway._owner.usable
    assert entity.native_value == 21
    device.session.post.assert_not_called()
    coord.mark_runtime_stopped()
    await local.monitor(publish)


async def test_reserve_retirement_during_read(hass, config_entry, coordinator_factory):
    from custom_components.enphase_ev.const import OPT_LOCAL_GATEWAY_ENABLED
    from custom_components.enphase_ev.export_limit_runtime import ExportLimitRuntime
    from custom_components.enphase_ev.local_reserve import ReserveReading

    coord = coordinator_factory()
    coord.config_entry = config_entry
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_LOCAL_GATEWAY_ENABLED: True}
    )
    runtime = ExportLimitRuntime(coord)
    local = runtime.local_reserve
    publish = Mock()

    async def retire(*args):
        coord.mark_runtime_stopped()
        raise ValueError

    with (
        patch.object(
            local.gateway, "reserve_scope", return_value=GatewayScope(SERIAL, 0)
        ),
        patch.object(local.gateway, "read_reserve", side_effect=retire),
    ):
        remove = local.subscribe(publish)
        local._reading = ReserveReading(20, 20)
        await asyncio.sleep(0)
        publish.assert_not_called()
        runtime.stop()
        remove()
        await local.gateway.drain()


@pytest.mark.parametrize("stop", ["disabled", "expired", "denied", "unload", "pin"])
async def test_gateway_grid_monitor(iq_gateway_power_monitor, http, stop, monkeypatch):
    """Exercise the real pinned GET with a paused, independent power monitor."""
    from custom_components.enphase_ev.const import OPT_LOCAL_GATEWAY_ENABLED

    monitor = iq_gateway_power_monitor
    gateway, display, coord = monitor.gateway, monitor.display, monitor.coord
    clock = _MonitorClock(display)
    monkeypatch.setattr(display, "wait_for_local_poll", clock.wait_for_poll)
    monkeypatch.setattr(
        "custom_components.enphase_ev.local_gateway.asyncio.sleep", clock.sleep
    )
    coord.battery_has_enpower = True
    gateway._next = 0
    relay = {
        "mains_admin_state": "closed",
        "mains_oper_state": "closed",
        "srt12_state": "open",
        "srt13_state": "open",
        "der1_state": 1,
        "der2_state": 0,
        "der3_state": 0,
        "user_commanded_offgrid_vls_offset": 0,
        "Enchg_grid_mode": "multimode-ongrid",
        "Solar_grid_mode": "multimode-ongrid",
    }
    http.side_effect = [
        response(INFO),
        response(json.dumps(BODY)),
        response(json.dumps(relay)),
    ]
    gateway.observe(coord, CLOUD, Mock())
    await gateway._task
    task = gateway._grid_task
    assert await asyncio.wait_for(clock.intervals.get(), 2) == 30
    assert http.call_args.args[0] == "https://envoy.local/ivp/ensemble/relay"
    assert display.local_relay.mode == "on_grid"
    assert not display.covers_grid_mode_read
    if stop == "unload":
        gateway.clear()
        await gateway.drain()
        assert display.local_relay is None
        return
    http.side_effect = [
        response(json.dumps(dict(relay, mains_oper_state="open"))),
        response('{"mains_oper_state":"unknown"}'),
        response(status=403),
    ]
    assert await clock.advance() == 30
    assert display.local_relay.mode == "off_grid"
    assert await clock.advance() == 30
    assert display.local_relay is None
    assert await clock.advance() == 30
    assert gateway._access_retry["power"] == gateway._access_retry["reserve"] == 0
    assert 290 < await clock.advance() <= 300
    assert display.snapshot.solar_w == 812.3
    gateway._access_retry["grid"] = 0
    calls_before_stop = http.call_count
    http.side_effect = [response(status=401)]
    if stop == "disabled":
        coord.config_entry.options[OPT_LOCAL_GATEWAY_ENABLED] = False
    if stop == "expired":
        gateway._owner = replace(gateway._owner, expires=0)
    if stop == "pin":
        coord.config_entry.options.pop(OPT_LOCAL_GATEWAY_PIN)
    clock.resume.set()
    await asyncio.wait_for(asyncio.shield(task), 2)
    assert http.call_count == calls_before_stop + int(stop == "denied")
    assert display.local_relay is None


def _window_sample(mode=-1, soc=70, *, backup=2000):
    """Replay the scheduler fields from an on-grid 10 kWh installation."""
    return scheduler(
        mode, agg_soc=soc, max_energy=10000, **{"Agg Backup Energy": backup}
    )


@pytest.fixture
async def timed_battery(hass, local_controls, monkeypatch):
    from homeassistant.config_entries import ConfigEntryState
    from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData

    control, session, profile, switch = local_controls
    coord = control.coord
    entry = coord.config_entry
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, OPT_LOCAL_GATEWAY_PIN: PIN}
    )
    entry.runtime_data = EnphaseRuntimeData(coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)
    coord._battery_profile = "ai_optimisation"
    coord._battery_cfg_control_show = True
    monkeypatch.setattr(
        coord.inventory_view,
        "verified_primary_gateway_identity",
        Mock(return_value=(SERIAL, False)),
    )
    display = entry.runtime_data.live_status
    from custom_components.enphase_ev.live_status import LocalRelay

    display.set_local_relay(
        LocalRelay.from_payload(SERIAL, {"mains_oper_state": "closed"})
    )
    try:
        yield control, session, profile, switch
    finally:
        control.stop()
        display.clear_local_relay()
        object.__setattr__(entry, "state", ConfigEntryState.NOT_LOADED)


async def test_timed_action(hass, timed_battery):
    from custom_components.enphase_ev.services import async_setup_services
    from homeassistant.auth.const import GROUP_ID_ADMIN
    from homeassistant.core import Context
    from homeassistant.exceptions import ServiceValidationError
    import voluptuous as vol

    control, session, profile, switch = timed_battery
    async_setup_services(hass)
    admin = await hass.auth.async_create_user("Owner", group_ids=[GROUP_ID_ADMIN])

    async def run(**fields):
        data = dict(
            config_entry_id=control.coord.config_entry.entry_id,
            mode="charge_from_grid",
            duration_minutes=15.0,
            target_soc=80,
        )
        await hass.services.async_call(
            "enphase_ev",
            "start_battery_override",
            {**data, **fields},
            blocking=True,
            context=Context(user_id=admin.id),
        )

    with pytest.raises(ServiceValidationError) as missing:
        await run(config_entry_id="missing")
    assert missing.value.translation_key == "battery_override_unavailable"
    with (
        patch.object(control.coord.export_limit_runtime, "local_battery", None),
        pytest.raises(ServiceValidationError) as disabled,
    ):
        await run()
    assert disabled.value.translation_key == "battery_override_unavailable"
    session.post.assert_not_called()
    for fields in (
        dict(mode="no_discharge"),
        dict(duration_minutes=True),
        dict(target_soc=30.5),
    ):
        with pytest.raises(ServiceValidationError) as exc:
            await run(**fields)
        assert exc.value.translation_key == "battery_override_invalid"
    for fields in (
        dict(duration_minutes=0),
        dict(target_soc=101),
        dict(mode="discharge_to_grid"),
    ):
        with pytest.raises(vol.Invalid):
            await run(**fields)
    session.get.side_effect = [
        _window_sample(),
        _window_sample(),
        _window_sample(BatteryOverride.CHARGE_FROM_GRID),
    ]
    session.post.return_value = response('{"acb_debug_mode":2}')
    await run()
    assert switch.is_on and profile.current_option == "Local · Charge from grid"
    assert switch.extra_state_attributes["override_target_soc"] == 80
    assert profile.extra_state_attributes["override_mode"] == "charge_from_grid"
    assert not control.attributes["override_release_pending"]
    assert session.post.call_args.kwargs["json"] == {"acb_debug_mode": 2}
    _expect_release(session, BatteryOverride.CHARGE_FROM_GRID, soc=81)
    await control._monitor()
    assert control.released and control._window is None and control._timer is None
    assert [c.kwargs["json"] for c in session.post.call_args_list] == [
        {"acb_debug_mode": 2},
        {"acb_debug_mode": -1},
    ]
    assert all(c.args[0].endswith("/ivp/sc/sched") for c in session.post.call_args_list)
    assert control.coord.battery_profile == "ai_optimisation"


@pytest.mark.parametrize(
    ("mode", "target", "end"),
    [
        (BatteryOverride.DISCHARGE_TO_LOAD, 40, 40),
        (BatteryOverride.DISCHARGE_TO_LOAD, None, 20),
        (BatteryOverride.DISCHARGE_TO_LOAD, 45, None),
        (BatteryOverride.CHARGE_FROM_GRID, None, 100),
        (BatteryOverride.NO_DISCHARGE, None, 70),
    ],
)
async def test_window_automatic_release(timed_battery, mode, target, end):
    from homeassistant.exceptions import HomeAssistantError

    control, session, _, _ = timed_battery
    session.get.side_effect = [
        _window_sample(),
        _window_sample(),
        _window_sample(mode),
        _window_sample(mode),
    ]
    session.post.return_value = response(json.dumps({"acb_debug_mode": mode}))
    await control.start_timed_override(mode, 1, target)
    assert control.charge_block_reason == "timed_override_pending"
    assert control._timer
    await control._monitor()
    assert session.post.call_count == 1
    with pytest.raises(HomeAssistantError):
        await control.start_timed_override(mode, 1, target)
    with pytest.raises(HomeAssistantError):
        await control.set_override(BatteryOverride.ZERO_NET)
    if mode == BatteryOverride.NO_DISCHARGE:
        control._window = replace(control._window, expires=time.time() - 1)
    _expect_release(session, mode, soc=end)
    await control._monitor()
    assert control.released and control._window is None
    assert session.post.call_count == 2


@pytest.mark.parametrize(
    ("mode", "target", "reason"),
    [
        (BatteryOverride.CHARGE_FROM_GRID, 70, "reached"),
        (BatteryOverride.DISCHARGE_TO_LOAD, 10, "reserve"),
        (BatteryOverride.NO_DISCHARGE, 80, "hold"),
        (BatteryOverride.DISCHARGE_TO_LOAD, 80, "wrong_direction"),
        (BatteryOverride.DISCHARGE_TO_LOAD, 60, "existing"),
        (BatteryOverride.NO_DISCHARGE, None, "offline"),
        (BatteryOverride.NO_DISCHARGE, None, "storage"),
        (BatteryOverride.NO_DISCHARGE, None, "changed"),
        (BatteryOverride.NO_DISCHARGE, None, "changed_mode"),
    ],
)
async def test_window_rejects_unsafe_start(timed_battery, mode, target, reason):
    from homeassistant.exceptions import HomeAssistantError

    control, session, _, _ = timed_battery
    session.get.side_effect = [
        _window_sample(BatteryOverride.NO_DISCHARGE if reason == "existing" else -1),
        _window_sample(
            BatteryOverride.CHARGE_FROM_GRID if reason == "changed_mode" else -1
        ),
    ]
    if reason == "offline":
        control.coord.live_status_runtime.clear_local_relay()
    if reason == "storage":
        control._store.async_save = AsyncMock(side_effect=OSError)
    if reason == "changed":
        control._store.async_save = AsyncMock(
            side_effect=lambda data: control.coord.live_status_runtime.clear_local_relay()
        )
    with pytest.raises(HomeAssistantError):
        await control.start_timed_override(mode, 10, target)
    session.post.assert_not_called()
    assert control._window is None


@asynccontextmanager
async def _restored_battery(original):
    from custom_components.enphase_ev.local_battery import LocalBattery

    restored = LocalBattery(original.coord, original.gateway)
    try:
        await restored.restore()
        yield restored
    finally:
        restored.stop()


async def test_window_restart_and_recovery(timed_battery):

    control, session, _, _ = timed_battery
    session.get.side_effect = [
        _window_sample(),
        _window_sample(),
        _window_sample(BatteryOverride.NO_DISCHARGE),
    ]
    session.post.return_value = response('{"acb_debug_mode":4}')
    await control.start_timed_override(BatteryOverride.NO_DISCHARGE, 30, None)
    control.stop()
    async with _restored_battery(control) as restored:
        assert restored._window == control._window
        restored._timer.cancel()
        restored._timer = None
        with patch.object(restored, "_paired_serial", return_value=None):
            await restored._monitor()
        session.get.side_effect = [
            OSError(),
            _window_sample(BatteryOverride.NO_DISCHARGE),
            _window_sample(BatteryOverride.DISCHARGE_TO_LOAD),
        ]
        await _expect_start_recheck(restored)
        assert restored._window
        display = restored.coord.live_status_runtime
        relay = display.local_relay
        display.clear_local_relay()
        with patch.object(restored, "_paired_serial", return_value=None):
            await restored._monitor()
        assert restored.attributes["override_release_pending"]
        display.set_local_relay(relay)
        await restored._monitor()
        assert not restored._window
        assert session.post.call_count == 1
        await restored._monitor()


async def _expect_start_recheck(control):
    before = asyncio.get_running_loop().time()
    await _run_next_battery_check(control)
    assert before + 1 <= control._timer.when() <= asyncio.get_running_loop().time() + 1


async def _run_next_battery_check(control):
    control._timer.cancel()
    control._wake()
    await control._watch


async def test_window_pending_release(timed_battery, caplog):
    control, session, _, _ = timed_battery
    session.get.side_effect = [
        _window_sample(),
        _window_sample(),
        _window_sample(BatteryOverride.DISCHARGE_TO_LOAD),
        _window_sample(BatteryOverride.DISCHARGE_TO_LOAD, 40),
        OSError(),
        _window_sample(BatteryOverride.DISCHARGE_TO_LOAD),
        _window_sample(BatteryOverride.DISCHARGE_TO_LOAD),
        _window_sample(),
    ]
    session.post.return_value = response('{"acb_debug_mode":5}')
    await control.start_timed_override(BatteryOverride.DISCHARGE_TO_LOAD, 5, 40)
    control._store.async_save = AsyncMock(side_effect=OSError)
    await control._monitor()
    assert control.attributes["override_release_pending"]
    session.post.return_value = response('{"acb_debug_mode":-1}')
    await _run_next_battery_check(control)
    assert control.released and not control._window
    assert session.post.call_count == 2
    assert "Could not save early battery release" in caplog.text
    assert "Could not clear saved battery timer" in caplog.text
    assert "Battery release unconfirmed" in caplog.text


@pytest.mark.parametrize(
    "saved", [{"bad": True}, dict(serial=SERIAL, mode=4, expires=10, target=50)]
)
async def test_window_invalid_store(timed_battery, saved, caplog):
    from homeassistant.exceptions import HomeAssistantError

    control, session, _, _ = timed_battery
    control._store.async_load = AsyncMock(return_value=saved)
    with pytest.raises(HomeAssistantError):
        await control.start_timed_override(BatteryOverride.CHARGE_FROM_GRID, 15, 80)
    session.post.assert_not_called()
    assert "Cannot restore local battery timer" in caplog.text


async def test_window_startup(timed_battery):
    control, _, _, _ = timed_battery
    runtime = control.coord.export_limit_runtime
    with patch.object(runtime, "async_refresh", new_callable=AsyncMock):
        await runtime.async_start()
    assert control._loaded


def _lost_start_response(*args, trace_request_ctx, **kwargs):
    trace_request_ctx()
    raise TimeoutError


@pytest.mark.parametrize("reason", ["lost_ack", "changed_mode", "lost_read"])
async def test_window_unconfirmed_start(timed_battery, reason):
    from homeassistant.exceptions import HomeAssistantError

    control, session, _, _ = timed_battery
    session.post.return_value = response('{"acb_debug_mode":2}')
    if reason == "lost_ack":
        session.post.side_effect = _lost_start_response
    actual = (
        OSError()
        if reason == "lost_read"
        else _window_sample(
            BatteryOverride.NO_DISCHARGE
            if reason == "changed_mode"
            else BatteryOverride.CHARGE_FROM_GRID
        )
    )
    session.get.side_effect = [_window_sample(), _window_sample(), actual]
    before = asyncio.get_running_loop().time()
    with pytest.raises(HomeAssistantError):
        await control.start_timed_override(BatteryOverride.CHARGE_FROM_GRID, 15, 80)
    assert bool(control._window) == bool(control._timer) == (reason != "changed_mode")
    session.post.assert_called_once()
    if reason == "lost_read":
        assert control._timer.when() >= before + 1
        _expect_release(session, BatteryOverride.CHARGE_FROM_GRID)
        await _run_next_battery_check(control)
        assert control.released and not control._window
        assert session.post.call_args.kwargs["json"] == {"acb_debug_mode": -1}


async def _start_charge(control, session, soc=71):
    session.get.side_effect = [
        _window_sample(),
        _window_sample(),
        _window_sample(BatteryOverride.CHARGE_FROM_GRID, soc),
    ]
    session.post.return_value = response('{"acb_debug_mode":2}')
    await control.start_timed_override(BatteryOverride.CHARGE_FROM_GRID, 15, 80)


async def test_window_already_done(timed_battery):
    control, session, _, _ = timed_battery
    await _start_charge(control, session, 80)
    assert control.attributes["override_release_pending"]


async def test_window_external_change(timed_battery):
    control, session, _, _ = timed_battery
    await _start_charge(control, session)
    session.get.side_effect = [_window_sample(BatteryOverride.DISCHARGE_TO_LOAD)]
    await control._monitor()
    assert control._window is None and session.post.call_count == 1


async def test_monitor_only_rejects_manual_stop_without_changing_timer(timed_battery):
    from homeassistant.exceptions import HomeAssistantError

    control, session, profile, switch = timed_battery
    await _start_charge(control, session)
    original = control._window
    saved = await control._store.async_load()
    control.gateway.monitor_only = True
    assert not switch.available and not profile.available
    with pytest.raises(HomeAssistantError):
        await switch.async_turn_off()
    with pytest.raises(HomeAssistantError):
        await control.start_timed_override(BatteryOverride.CHARGE_FROM_GRID, 15, 80)
    assert control._window is original
    assert await control._store.async_load() == saved
    control.gateway.monitor_only = False
    session.get.side_effect = [_window_sample(BatteryOverride.CHARGE_FROM_GRID, 71)]
    await control._monitor()
    assert control._window is original and session.post.call_count == 1


async def test_window_manual_release(timed_battery):
    control, session, _, switch = timed_battery
    await _start_charge(control, session)
    session.post.return_value = response('{"acb_debug_mode":-1}')
    session.get.side_effect = [
        _window_sample(BatteryOverride.CHARGE_FROM_GRID),
        _window_sample(),
    ]
    await switch.async_turn_off()
    assert not control._window and not switch.is_on


async def test_window_scope_change(timed_battery):
    control, session, _, _ = timed_battery
    await _start_charge(control, session)
    session.get.side_effect = [
        _window_sample(BatteryOverride.CHARGE_FROM_GRID, 80),
        _window_sample(BatteryOverride.CHARGE_FROM_GRID, 80),
    ]
    with patch.object(control, "_paired_serial", side_effect=[SERIAL, None]):
        await control._monitor()
    assert control.attributes["override_release_pending"]
    assert session.post.call_count == 1


@pytest.mark.parametrize(
    "reason",
    ["elapsed", "clock_rollback", "replacement", "manual_after_external_change"],
)
async def test_due_window_recovers_without_replaying_start(
    timed_battery, reason, caplog
):

    original, session, _, _ = timed_battery
    await original._store.async_save(
        dict(
            serial=SERIAL,
            mode=4,
            expires=time.time() + (86500 if reason == "clock_rollback" else -15),
            target=None,
        )
    )
    _expect_release(session, BatteryOverride.NO_DISCHARGE)
    async with _restored_battery(original) as control:
        assert control.attributes["override_release_pending"]
        if reason == "replacement":
            with patch.object(control, "_paired_serial", return_value="111111111111"):
                await control._monitor()
            session.post.assert_not_called()
            assert "Paired gateway changed" in caplog.text
        elif reason == "manual_after_external_change":
            from homeassistant.exceptions import HomeAssistantError

            session.get.side_effect = [
                _window_sample(BatteryOverride.DISCHARGE_TO_LOAD)
            ]
            with pytest.raises(HomeAssistantError):
                await control.set_override(BatteryOverride.RELEASE)
            session.post.assert_not_called()
        else:
            await control._monitor()
            assert control.released
            session.post.assert_called_once()
            assert session.post.call_args.kwargs["json"] == {"acb_debug_mode": -1}
        assert control._window is None


@pytest.mark.parametrize("reload_entry", [True, False])
async def test_window_concurrent_dispatch(timed_battery, reload_entry):
    from homeassistant.exceptions import HomeAssistantError

    control, session, _, _ = timed_battery

    started = asyncio.Event()
    resume = asyncio.Event()

    async def wait_for_ack():
        started.set()
        await resume.wait()
        return ack

    ack = response('{"acb_debug_mode":5}')
    ack.__aenter__.side_effect = wait_for_ack

    def handle_post(*args, trace_request_ctx, **kwargs):
        trace_request_ctx()
        if reload_entry:
            control.stop()
        return ack

    session.get.side_effect = [
        _window_sample(-1, backup=1400),
        _window_sample(-1, backup=1400),
        _window_sample(BatteryOverride.DISCHARGE_TO_LOAD, backup=1400),
    ]
    session.post.side_effect = handle_post
    start = asyncio.create_task(
        control.start_timed_override(BatteryOverride.DISCHARGE_TO_LOAD, 10, 14)
    )
    await asyncio.wait_for(started.wait(), 2)
    concurrent = asyncio.create_task(
        control.coord.export_limit_runtime.async_wait_for_intent_transactions()
        if reload_entry
        else control.set_override(BatteryOverride.RELEASE)
    )
    await asyncio.sleep(0)
    assert not concurrent.done()
    resume.set()
    await start
    if not reload_entry:
        with pytest.raises(HomeAssistantError):
            await concurrent
        session.post.assert_called_once()
        assert not control.attributes["override_release_pending"]
        return
    await concurrent
    async with _restored_battery(control) as restored:
        assert restored._window.target == 14
        session.get.side_effect = [
            _window_sample(),
            _window_sample(BatteryOverride.DISCHARGE_TO_LOAD, backup=1400),
        ]
        await _expect_start_recheck(restored)
        await _run_next_battery_check(restored)
        assert restored._window.target == 14 and restored._timer
        session.post.assert_called_once()


def _expect_release(session, mode, *, soc=70):
    session.get.side_effect = [
        _window_sample(mode, soc),
        _window_sample(mode, soc),
        _window_sample(),
    ]
    session.post.return_value = response('{"acb_debug_mode":-1}')


async def test_window_manual_stop_retry(timed_battery):
    from homeassistant.exceptions import HomeAssistantError

    control, session, _, switch = timed_battery
    await _start_charge(control, session)
    session.get.side_effect = [_window_sample(BatteryOverride.CHARGE_FROM_GRID)]
    with (
        patch.object(control, "_paired_serial", return_value="111111111111"),
        pytest.raises(HomeAssistantError),
    ):
        await switch.async_turn_off()
    session.post.assert_called_once()
    assert control.attributes["override_release_pending"]
    _expect_release(session, BatteryOverride.CHARGE_FROM_GRID)
    await control._monitor()
    assert control.released and not control._window
    assert session.post.call_count == 2


async def test_window_switch_preserves_external_charge(timed_battery):
    from homeassistant.exceptions import HomeAssistantError

    control, session, _, switch = timed_battery
    session.get.side_effect = [
        _window_sample(),
        _window_sample(),
        _window_sample(BatteryOverride.DISCHARGE_TO_LOAD),
        _window_sample(BatteryOverride.CHARGE_FROM_GRID),
    ]
    session.post.return_value = response('{"acb_debug_mode":5}')
    await control.start_timed_override(BatteryOverride.DISCHARGE_TO_LOAD, 10, 40)
    await switch.async_turn_off()
    assert not control.attributes["override_release_pending"]
    control._store.async_save = AsyncMock(side_effect=OSError)
    await control.refresh()
    assert switch.is_on and not control._window
    with pytest.raises(HomeAssistantError):
        await control.set_override(BatteryOverride.DISCHARGE_TO_LOAD)
    session.post.assert_called_once()


@pytest.mark.parametrize("grid_lost", [True, False])
async def test_window_release_after_missed_percentage_check(timed_battery, grid_lost):
    control, session, _, _ = timed_battery
    await _start_charge(control, session)
    display = control.coord.live_status_runtime
    relay = display.local_relay
    if grid_lost:
        display.clear_local_relay()
    session.get.side_effect = [OSError() if grid_lost else TimeoutError()]
    await control._monitor()
    assert control.attributes["override_release_pending"]
    if grid_lost:
        display.set_local_relay(relay)
    _expect_release(session, BatteryOverride.CHARGE_FROM_GRID)
    await control._monitor()
    assert control.released and not control._window


@pytest.mark.parametrize(
    "actual",
    [
        BatteryOverride.CHARGE_FROM_GRID,
        BatteryOverride.DISCHARGE_TO_LOAD,
        BatteryOverride.RELEASE,
    ],
)
async def test_window_lost_stop_ack(timed_battery, actual):
    from homeassistant.exceptions import HomeAssistantError

    control, session, _, switch = timed_battery
    await _start_charge(control, session)
    session.get.side_effect = [
        _window_sample(BatteryOverride.CHARGE_FROM_GRID),
        _window_sample(actual),
    ]
    session.post.return_value = response(status=500)
    with pytest.raises(HomeAssistantError):
        await switch.async_turn_off()
    assert bool(control._window) == (actual == BatteryOverride.CHARGE_FROM_GRID)
    assert session.post.call_count == 2


async def test_window_stop_during_release(timed_battery):
    control, session, _, switch = timed_battery
    await _start_charge(control, session)

    def stop_after_release(*args, trace_request_ctx, **kwargs):
        trace_request_ctx()
        control.stop()
        return response('{"acb_debug_mode":-1}')

    session.post.side_effect = stop_after_release
    session.get.side_effect = [
        _window_sample(BatteryOverride.CHARGE_FROM_GRID),
        _window_sample(),
    ]
    await switch.async_turn_off()
    assert control.attributes["override_release_pending"]
    assert control._timer is None
    assert session.post.call_count == 2


async def test_window_lost_pairing_and_relay(timed_battery):
    control, session, _, _ = timed_battery
    await _start_charge(control, session)
    control.coord.live_status_runtime.clear_local_relay()
    with patch.object(control, "_paired_serial", return_value=None):
        await control._monitor()
    assert control.attributes["override_release_pending"]
    assert session.post.call_count == 1


async def test_window_permission_revoked_on_readback(timed_battery):
    control, session, _, _ = timed_battery
    session.get.side_effect = [
        _window_sample(),
        _window_sample(),
        scheduler(2, agg_soc=71, **{"Charge From Grid Allowed": False}),
    ]
    session.post.return_value = response('{"acb_debug_mode":2}')
    await control.start_timed_override(BatteryOverride.CHARGE_FROM_GRID, 15, 80)
    assert control.attributes["override_release_pending"]
    session.post.assert_called_once()


@pytest.mark.parametrize("starting", [True, False])
async def test_window_grid_loss_inside_request(timed_battery, starting):
    from homeassistant.exceptions import HomeAssistantError

    control, session, _, _ = timed_battery
    if not starting:
        await _start_charge(control, session)

    session.get.reset_mock()

    def fail(*args, **kwargs):
        if starting and session.get.call_count <= 2:
            return _window_sample()
        control.coord.live_status_runtime.clear_local_relay()
        raise OSError

    session.get.side_effect = fail
    session.post.return_value = response('{"acb_debug_mode":2}')
    if starting:
        with pytest.raises(HomeAssistantError):
            await control.start_timed_override(BatteryOverride.CHARGE_FROM_GRID, 15, 80)
    else:
        await control._monitor()
    assert control.attributes["override_release_pending"]
    session.post.assert_called_once()


async def test_window_explicit_release_after_label_change(timed_battery):
    control, session, profile, _ = timed_battery
    await _start_charge(control, session)

    def changed():
        return scheduler(
            2, sched_mode_key=["ID - Idle", "ZN - Zero Net", "HEMS Charge From Grid"]
        )

    session.get.side_effect = [changed(), changed(), changed(), _window_sample()]
    session.post.return_value = response('{"acb_debug_mode":-1}')
    await control._monitor()
    session.post.assert_called_once()
    assert control.attributes["override_release_pending"]
    await profile.async_select_option("Local · Release override")
    assert control.released and not control._window
    assert session.post.call_count == 2


async def test_window_retry_storage_without_entities(timed_battery, caplog):
    control, session, _, _ = timed_battery
    saved = dict(serial=SERIAL, mode=4, expires=time.time() - 1, target=None)
    control._store.async_load = AsyncMock(side_effect=[OSError(), OSError(), saved])
    control._store.async_save = AsyncMock(side_effect=[OSError(), OSError(), None])
    await control.restore()
    assert not control._loaded
    assert "Cannot read local battery timer. Will retry" in caplog.text
    _expect_release(session, BatteryOverride.NO_DISCHARGE)
    for _ in range(5):
        await _run_next_battery_check(control)
    assert caplog.text.count("Cannot read local battery timer") == 1
    assert caplog.text.count("Could not clear saved battery timer") == 1
    assert control.released and not control._clear_pending
    assert control._timer is None
    session.post.assert_called_once()


async def test_window_elapsed_despite_clock_rollback(timed_battery):
    control, session, _, _ = timed_battery
    await _start_charge(control, session)
    _expect_release(session, BatteryOverride.CHARGE_FROM_GRID)
    clock = Mock()
    clock.time.return_value = time.time() - 3600
    clock.monotonic.return_value = time.monotonic() + 901
    with patch("custom_components.enphase_ev.battery_window.time", clock):
        assert control.attributes["override_release_pending"]
        await control._monitor()
    assert control.released and not control._window
    assert session.post.call_count == 2


async def test_window_retry_early_stop_save_while_disconnected(timed_battery):
    from homeassistant.exceptions import HomeAssistantError

    control, session, _, switch = timed_battery
    await _start_charge(control, session)
    session.get.side_effect = [OSError()]
    with (
        patch.object(control._store, "async_save", side_effect=OSError),
        pytest.raises(HomeAssistantError),
    ):
        await switch.async_turn_off()
    with patch.object(control, "_paired_serial", return_value=None):
        await _run_next_battery_check(control)
    control.stop()
    async with _restored_battery(control) as restored:
        assert restored.attributes["override_release_pending"]
        _expect_release(session, BatteryOverride.CHARGE_FROM_GRID)
        await _run_next_battery_check(restored)
        assert restored.released and not restored._window
        assert session.post.call_count == 2


@pytest.mark.parametrize("soc", [71, 80])
async def test_window_rechecks_target_after_storage(timed_battery, soc):
    from homeassistant.exceptions import ServiceValidationError

    control, session, _, _ = timed_battery
    session.get.side_effect = [
        _window_sample(),
        _window_sample(soc=soc),
        _window_sample(BatteryOverride.CHARGE_FROM_GRID, soc),
    ]
    session.post.return_value = response('{"acb_debug_mode":2}')
    start = control.start_timed_override(BatteryOverride.CHARGE_FROM_GRID, 15, 80)
    if soc == 80:
        with pytest.raises(ServiceValidationError):
            await start
        session.post.assert_not_called()
        assert not control._window
    else:
        await start
        session.post.assert_called_once()
        assert control._window


async def test_window_no_discharge_missing_readback(timed_battery):
    from homeassistant.exceptions import HomeAssistantError

    control, session, _, _ = timed_battery
    session.get.side_effect = [_window_sample(), _window_sample(), OSError()]
    session.post.return_value = response('{"acb_debug_mode":4}')
    with pytest.raises(HomeAssistantError):
        await control.start_timed_override(BatteryOverride.NO_DISCHARGE, 15, None)
    assert not control.attributes["override_release_pending"]
    assert control._timer
    session.post.assert_called_once()


@pytest.mark.parametrize(
    "actual",
    [
        BatteryOverride.CHARGE_FROM_GRID,
        BatteryOverride.RELEASE,
        BatteryOverride.NO_DISCHARGE,
    ],
)
@pytest.mark.parametrize("lost_ack", [True, False])
async def test_timed_start_delayed_readback(
    timed_battery, actual, monkeypatch, lost_ack
):
    from homeassistant.exceptions import HomeAssistantError

    sleep = AsyncMock()
    monkeypatch.setattr(
        "custom_components.enphase_ev.local_gateway.asyncio",
        SimpleNamespace(sleep=sleep),
    )
    control, session, _, _ = timed_battery
    session.get.side_effect = [
        _window_sample(),
        _window_sample(),
        _window_sample(),
        _window_sample(actual),
    ]
    session.post.return_value = response('{"acb_debug_mode":2}')
    if lost_ack:
        session.post.side_effect = _lost_start_response
    start = control.start_timed_override(BatteryOverride.CHARGE_FROM_GRID, 15, 80)
    if actual == BatteryOverride.CHARGE_FROM_GRID and not lost_ack:
        await start
    else:
        with pytest.raises(HomeAssistantError):
            await start
    assert (
        bool(control._window)
        == bool(control._timer)
        == (actual == BatteryOverride.CHARGE_FROM_GRID)
    )
    session.post.assert_called_once()
    sleep.assert_awaited_once_with(1)


@pytest.mark.parametrize("error", [KeyError, TypeError, NotImplementedError])
async def test_window_invalid_storage_envelope_allows_release(
    timed_battery, error, caplog
):
    from homeassistant.exceptions import HomeAssistantError

    control, session, profile, _ = timed_battery
    control._store.async_load = AsyncMock(side_effect=error)
    await control.restore()
    assert "Cannot restore local battery timer" in caplog.text
    with pytest.raises(HomeAssistantError):
        await control.start_timed_override(BatteryOverride.CHARGE_FROM_GRID, 15, 80)
    session.post.assert_not_called()
    _expect_release(session, BatteryOverride.CHARGE_FROM_GRID)
    await control.refresh()
    await profile.async_select_option("Local · Release override")
    assert control.released
    session.post.assert_called_once()
    assert session.post.call_args.kwargs["json"] == {"acb_debug_mode": -1}


def _enphase_battery_responses(monitor, status=200):
    monitor.coord.iter_battery_serials = lambda: ["a"]
    monitor.display.configure_fields(
        frozenset({"solar_w", "battery_w", "battery_charge_pct"})
    )
    device = dict(
        serial_num="a",
        communicating=True,
        last_rpt_date=int(time.time()),
        led_status=12,
    )
    inventory = response(
        json.dumps([dict(type="ENCHARGE", devices=[device])]),
        status=status if isinstance(status, int) else 200,
    )
    if status == "slow":

        async def stall():
            await asyncio.Event().wait()

        inventory.__aenter__.side_effect = stall
    if status == "cooldown":
        monitor.gateway._access_retry["inventory"] = time.monotonic() + 60
    return [
        response(
            json.dumps(
                dict(
                    agg_soc=28,
                    ENC_agg_avail_energy=1400,
                    Max_energy=5000,
                    ENC_agg_soh=98,
                )
            )
        ),
        response(
            json.dumps(
                {"devices:": [dict(serial_num="a", soc=28, real_power_mw=-358000)]}
            )
        ),
        response(monitor.fresh),
        *([] if status == "cooldown" else [inventory]),
    ]


async def test_enphase_battery_denied_ratings_invalid_scheduler_and_live_cooldown(
    iq_gateway_power_monitor, http
):
    monitor = iq_gateway_power_monitor
    monitor.gateway._access_retry["mqtt"] = time.monotonic() + 60
    http.side_effect = [
        *_enphase_battery_responses(monitor),
        response("{}", status=403),
        response("invalid"),
    ]
    assert await monitor.advance() == 30
    assert monitor.display.snapshot.battery_w == -358
    sample = monitor.display.snapshot.gateway_batteries
    assert sample.diagnostics() == {"state_of_health_pct": 98}
    assert monitor.display.snapshot.power_match is None
    assert monitor.gateway._access_delay("battery_status") > 0
    assert monitor.gateway._access_delay("power") <= 0
    assert http.call_args_list[-1].args[0].endswith("/ivp/sc/sched")


@pytest.mark.parametrize("status", [200, 403, 404, "slow", "cooldown"])
async def test_local_battery_inventory_is_optional(
    iq_gateway_power_monitor, http, status
):
    """The pinned reader isolates inventory denial from battery power."""
    monitor = iq_gateway_power_monitor
    replies = _enphase_battery_responses(monitor, status)
    if status == 200:
        rating = {"device_type": 13, "encharge_rated_power": 3840}
        replies.append(
            response(json.dumps({"inventory": {"serial_nums": {"a": rating}}}))
        )
        flags = {
            "Num_of_enc": 1,
            "Force Discharge": False,
            "Charge From Grid Allowed": True,
        }
        replies.append(response(json.dumps(flags)))
    http.side_effect = [
        *replies,
        response(
            json.dumps(
                {
                    "meters": {
                        "last_update": int(time.time()),
                        "IQPM status": {
                            "issupported": True,
                            "status": True,
                            "running_PCU_count": 1,
                            "total_PCU_count": 6,
                        },
                    }
                }
            )
        ),
    ]
    assert await monitor.advance() == 30
    assert any(
        call.args[0].endswith("/ivp/ensemble/inventory") for call in http.call_args_list
    ) is (status != "cooldown")
    assert monitor.display.snapshot.battery_w == -358
    sample = monitor.display.snapshot.gateway_batteries
    assert monitor.display.snapshot.power_match.active_microinverters == 1
    if status == 200:
        assert sample.members["a"].charge_pct == 28
        assert sample.energy.available_kwh == 1.4
        assert sample.diagnostics() == {
            "rated_power_w": 3840,
            "force_discharge": False,
            "charge_from_grid_allowed": True,
            "state_of_health_pct": 98,
        }
        assert [c.args[0].split(".local")[-1] for c in http.call_args_list[-3:]] == [
            "/ivp/ensemble/status",
            "/ivp/sc/sched",
            "/ivp/livedata/status",
        ]
    else:
        assert sample is None
    assert (monitor.gateway._access_delay("inventory") > 0) is (
        status in (403, "cooldown")
    )


@pytest.mark.parametrize("stop", ["roster", "clear", "expired"])
async def test_local_inverter_monitor(
    iq_gateway_power_monitor, http, stop, monkeypatch, freezer, caplog
):
    """All reads use the existing pinned owner session, independently of power."""
    monitor = iq_gateway_power_monitor
    gateway, display, coord = monitor.gateway, monitor.display, monitor.coord
    clock = _MonitorClock(display)
    monkeypatch.setattr(
        "custom_components.enphase_ev.local_gateway.asyncio.sleep", clock.sleep
    )
    coord.include_inverters = True
    coord.hass.states.async_set("sun.sun", "above_horizon")
    coord.configured_slow_poll_interval = 300
    coord.reported_site_timezone = "UTC"
    coord.inventory_runtime.inverter_roster = lambda: frozenset({"A"})
    stamp = int(time.time())
    power = json.dumps([inverter_power_row("A", stamp, 90)])
    inventory = json.dumps(inverter_inventory(inverter_report_row("A", stamp)))
    gateway._next = 0
    http.side_effect = [
        response(INFO),
        response(json.dumps(BODY)),
        response(power),
        response(inventory),
        response(json.dumps({"1": panel_device("A", stamp)})),
    ]
    gateway.observe(coord, CLOUD, Mock())
    await gateway._task
    task = gateway._inverter_task
    assert 58 <= await asyncio.wait_for(clock.intervals.get(), 2) <= 60
    assert [c.args[0] for c in http.call_args_list[-3:]] == [
        "https://envoy.local/api/v1/production/inverters",
        "https://envoy.local/inventory.json?deleted=1",
        "https://envoy.local/ivp/pdm/device_data",
    ]
    assert display.local_inverters.power["A"].watts == 90
    assert display.local_inverters.reports["A"].communicating
    assert "inverter" not in display.gateway_health.equipment.attributes(coord).get(
        "local_equipment", {}
    )
    assert display.local_inverters.energy.rows["A"].today == 500
    assert not display.local_inverters.energy.weekly_peaks
    # A hung inventory must not hide the independently sampled counters.
    energy = json.dumps({"1": panel_device("A", stamp)})
    publications = []
    remove = display.subscribe_local_inverters(
        lambda: publications.append(
            display.local_inverters.panel_display(("A",)).attributes
        )
    )
    http.side_effect = [response(power), TimeoutError(), response(energy)]
    await clock.advance()
    remove()
    assert len(publications) == 2
    assert all(item["today_wh"] == 500 for item in publications)
    assert all(
        item["panels"]["A"]["status"] == "communication_unknown"
        for item in publications
    )
    for _ in range(2):
        sample = display.local_inverters
        assert not sample.complete_reports
        details = sample.panel_display(("A",)).attributes
        assert details["today_wh"] == 500
        assert details["panels"]["A"]["status"] == "communication_unknown"
        http.side_effect = [response(power), response(energy)]
        await clock.advance()
    freezer.tick(301)
    http.side_effect = [response(power), response(inventory), response(energy)]
    await clock.advance()
    recovered = display.local_inverters.panel_display(("A",)).attributes
    assert recovered["panels"]["A"]["status"] == "reporting"
    gateway.detach_cloud()
    http.side_effect = [response(power), response(status=429)]
    assert 598 <= await clock.advance() <= 600
    assert display.local_inverters is None
    gateway._device_after = 0
    sun = coord.hass.states.get("sun.sun")
    sun.last_changed = datetime.now(UTC) - timedelta(minutes=30)
    http.side_effect = [response(power), response(inventory), response("{}")]
    await clock.advance()
    assert (
        display.gateway_health.equipment.attributes(coord)["local_equipment"][
            "inverter"
        ]["observed"]
        == 1
    )
    assert display.local_inverters.panel_display(("A",)).attributes["panels"]["A"] == {
        "status": "missing"
    }
    offline = json.dumps(
        inverter_inventory(inverter_report_row("A", stamp, online=False))
    )
    equipment = display.gateway_health.equipment
    http.side_effect = [response(power), response(offline), response("{}")]
    await clock.advance()
    assert (
        equipment.attributes(coord)["local_equipment"]["inverter"]["warning_count"] == 1
    )
    with patch.object(equipment, "inverters", side_effect=ValueError):
        http.side_effect = [response(power), response(inventory), response("{}")]
        await clock.advance()
        assert display.local_inverters.reports["A"].communicating
        assert "Could not update inverter health observations" in caplog.text
    coord.hass.states.async_remove("sun.sun")
    http.side_effect = [response(power), response(inventory), response("{}")]
    await clock.advance()
    assert (
        equipment.attributes(coord)["local_equipment"]["inverter"]["warning_count"] == 1
    )
    coord.inventory_runtime.inverter_roster = lambda: frozenset({"A", "B"})
    coord.hass.states.async_set("sun.sun", "above_horizon")
    coord.hass.states.get("sun.sun").last_changed = datetime.now(UTC) - timedelta(
        minutes=30
    )
    mixed = inverter_inventory(
        inverter_report_row("A", stamp, online=False),
        dict(inverter_report_row("B", stamp), device_status=["unknown"]),
    )
    http.side_effect = [response(power), response(json.dumps(mixed)), response("{}")]
    await clock.advance()
    summary = equipment.attributes(coord)["local_equipment"]["inverter"]
    assert summary["observed"] == summary["warning_count"] == 1
    assert not display.local_inverters.reports
    coord.hass.states.async_set("sun.sun", "below_horizon")
    http.side_effect = [response(power), response(offline), response("{}")]
    await clock.advance()
    assert not equipment.attributes(coord)
    coord.inventory_runtime.inverter_roster = lambda: frozenset({"A", "B", "C"})
    http.side_effect = [
        response(json.dumps([inverter_power_row(sn, stamp, 90) for sn in "ABC"])),
        response(
            json.dumps(
                inverter_inventory(*(inverter_report_row(sn, stamp) for sn in "AB"))
            )
        ),
        response(json.dumps({sn: panel_device(sn, stamp) for sn in "ABC"})),
    ]
    await clock.advance()
    partial = display.local_inverters
    assert not partial.complete_reports
    assert partial.panel_display(("A", "B")).attributes["today_wh"] == 1000
    assert partial.panel_display(("C",)).attributes["panels"]["C"] == {
        "status": "missing"
    }
    coord.inventory_runtime.inverter_roster = lambda: frozenset({"A"})
    coord.reported_site_timezone = None
    http.side_effect = [response(power), response(inventory), response(status=403)]
    await clock.advance()
    assert gateway._access_delay("inverter_energy") > 0
    assert display.local_inverters.energy is None
    assert display.local_inverters.power["A"].watts == 90
    if stop == "clear":

        def malformed_then_inventory(url, **kwargs):
            if url.endswith("/inverters"):
                return response("[]")
            assert not display.local_inverters.power
            return response(inventory)

        http.side_effect = malformed_then_inventory
        await clock.advance()
        gateway.clear()
        await gateway.drain()
    else:

        if stop == "roster":
            http.side_effect = [response(power), response(status=500)]
            await clock.advance()
            assert not display.local_inverters.reports

        def denied_then_inventory(url, **kwargs):
            if url.endswith("/inverters"):
                return response(status=403)
            # A slow inventory request must never extend a failed power read.
            assert not display.local_inverters.power
            assert display.local_inverters.latest_by_serial["A"].timestamp() == stamp
            return response(inventory)

        http.side_effect = denied_then_inventory
        await clock.advance()
        assert not display.local_inverters.power
        assert display.local_inverters.reports["A"].communicating
        http.side_effect = [response(status=500)]
        await clock.advance()
        assert display.local_inverters is None
        listener = Mock()
        unsubscribe = display.subscribe_local_inverters(listener)
        for _ in range(2):
            http.side_effect = [response(status=500)]
            await clock.advance()
            assert display.local_inverters is None
        listener.assert_not_called()
        gateway._access_retry["inverter_energy"] = 0
        http.side_effect = [response(status=500), response("{}")]
        await clock.advance()
        assert display.local_inverters.energy is not None
        assert not display.local_inverters.latest_by_serial
        listener.reset_mock()
        http.side_effect = [response(status=500), response(status=500)]
        await clock.advance()
        assert display.local_inverters is None
        listener.assert_called_once_with()

        # Only newly received documents should publish after recovery.
        gateway._access_retry["inverter_power"] = 0
        for _ in range(2):
            listener.reset_mock()
            http.side_effect = [
                response(status=500),
                response(inventory),
                response(status=500),
            ]
            await clock.advance()
            listener.assert_called_once_with()
            assert display.local_inverters.reports["A"].communicating
        for expected in (2, 1):  # Withdraw reports once, then only publish power.
            listener.reset_mock()
            http.side_effect = [
                response(power),
                response(status=500),
                response(status=500),
            ]
            await clock.advance()
            assert listener.call_count == expected
        unsubscribe()
        if stop == "expired":
            gateway._owner = replace(gateway._owner, expires=0)
        else:
            coord.inventory_runtime.inverter_roster = frozenset
        clock.resume.set()
        await asyncio.wait_for(task, 2)
    assert display.local_inverters is None
    if stop == "roster":
        coord.inventory_runtime.inverter_roster = lambda: frozenset({"A"})
        http.side_effect = [response(power), response(inventory), response("{}")]
        gateway.resume_monitor(coord)
        assert gateway._inverter_task is not task
        await asyncio.wait_for(clock.intervals.get(), 2)
        assert display.local_inverters.reports["A"].communicating


async def test_enphase_meter_recovery_with_repeated_power_timestamp(
    iq_gateway_power_monitor, http
):
    monitor = iq_gateway_power_monitor
    display = monitor.display
    # Incompatible readings require immediate meter rediscovery.
    http.side_effect = [response("[]")]
    await monitor.advance()
    config = json.loads(monitor.meters)
    config[0]["statusFlags"] = ["phase_loss"]
    http.side_effect = [response(json.dumps(config))]
    await monitor.advance()
    http.side_effect = [response(monitor.meters), response(monitor.sample)]
    await monitor.advance()
    meter = display.gateway_health.equipment.attributes(monitor.coord)[
        "local_equipment"
    ]["production_meter"]
    assert meter["warning_count"] == 0
    assert "last_recovered_utc" in meter
    assert not display.local_meters and not display.has_local_power
    http.side_effect = [response(monitor.fresh)]
    await monitor.advance()
    assert display.has_local_power


async def test_meter_fault_withdraws_power_and_recovers(iq_gateway_power_monitor, http):
    monitor = iq_gateway_power_monitor
    display = monitor.display
    assert display.local_meters[0].healthy
    http.side_effect = [response("[]")]
    assert await monitor.advance() == 30
    assert not display.local_meters
    config = json.loads(monitor.meters)
    config[0]["statusFlags"] = ["phase_loss"]
    http.side_effect = [response(json.dumps(config))]
    assert await monitor.advance() == 30
    assert display.local_meters[0].flags == ("phase_loss",)
    equipment = display.gateway_health.equipment
    assert (
        equipment.attributes(monitor.coord)["local_equipment"]["production_meter"][
            "warning_count"
        ]
        == 1
    )
    # A missing row is not confirmation that the meter has been disabled.
    http.side_effect = [response("[]")]
    assert await monitor.advance() == 30
    assert equipment.attributes(monitor.coord)
    for eid in (2, 1):
        config[0].update(state="disabled", eid=eid)
        http.side_effect = [response(json.dumps(config))]
        assert await monitor.advance() == 30
        assert bool(equipment.attributes(monitor.coord)) == (eid != 1)
    assert not display.has_local_power
    await _assert_iq_gateway_recovery(monitor, http)
    assert display.local_meters[0].healthy


@pytest.mark.parametrize("failure", [403, 401, 500])
async def test_gateway_controller_diagnostics(
    iq_gateway_power_monitor, http, monkeypatch, failure
):
    """Optional diagnostic failures preserve the independent relay when authorized."""
    from custom_components.enphase_ev import local_controller
    from custom_components.enphase_ev.local_battery_telemetry import INVENTORY

    monitor = iq_gateway_power_monitor
    gateway, display, coord = monitor.gateway, monitor.display, monitor.coord
    clock = _MonitorClock(display)
    monkeypatch.setattr(display, "wait_for_local_poll", clock.wait_for_poll)
    coord.battery_has_enpower = True
    gateway._next = 0
    display.subscribe_controller(Mock(), contacts=True)
    report = [
        dict(
            type="ENPOWER",
            devices=[
                dict(
                    serial_num="SC-1",
                    last_rpt_date=int(time.time()),
                    communicating=True,
                    device_status=["envoy.global.ok"],
                )
            ],
        )
    ]
    coord.iter_battery_serials = lambda: ["battery"]
    report.append(
        dict(
            type="ENCHARGE",
            devices=[
                dict(
                    serial_num="battery",
                    communicating=False,
                    device_status=[],
                    last_rpt_date=int(time.time()),
                )
            ],
        )
    )
    http.side_effect = [
        response(INFO),
        response(json.dumps(BODY)),
        response('{"mains_oper_state":"closed"}'),
        response(json.dumps(report)),
        response('{"dry_contacts":[{"id":"NC1","status":"open"}]}'),
        response('{"dry_contacts":[{"id":"NC1","type":"LOAD"}]}'),
    ]
    gateway.observe(coord, CLOUD, Mock())
    await gateway._task
    assert await asyncio.wait_for(clock.intervals.get(), 2) == 30
    assert [call.args[0] for call in http.call_args_list[-3:]] == [
        "https://envoy.local" + path
        for path in (INVENTORY, local_controller.CONTACTS, local_controller.SETTINGS)
    ]
    from custom_components.enphase_ev.local_equipment_health import equipment_attributes

    coord.inventory_view.type_bucket = lambda key: {}
    assert (
        equipment_attributes(coord)["local_equipment"]["battery"]["warning_count"] == 1
    )
    assert display.local_contacts["NC1"]["relay_state"] == "open"
    assert display.local_controller.connected
    http.side_effect = [response('{"mains_oper_state":"open"}')]
    assert await clock.advance() == 30
    assert display.local_relay.mode == "off_grid"
    gateway._controller_cache = display.local_controller
    http.side_effect = [response(status=failure)]

    async def poll():
        def authorize():
            if not gateway._owner.usable:
                raise ValueError

        await gateway._controller_diagnostics(
            coord,
            gateway._owner,
            authorize,
            display,
            frozenset(coord.iter_battery_serials()),
        )

    await poll()
    assert not display.local_contacts
    if failure == 401:
        assert display.local_relay is None
        return
    assert display.local_controller.connected
    assert display.local_relay.mode == "off_grid"
    if failure == 403:
        assert gateway._access_delay("contacts") > 0
        await poll()
    gateway._controller_cache = replace(
        display.local_controller,
        received_mono=time.monotonic() - 20,
        reported=int(time.time()) - 100,
    )
    http.side_effect = [response(json.dumps(report)), response(status=500)]
    await poll()
    assert display.local_controller.fresh()
    assert not display.local_contacts
    gateway._controller_cache = None
    http.side_effect = [response(status=500)]
    await poll()
    assert display.local_controller is None
    assert display.local_relay.mode == "off_grid"
    gateway._access_retry["inventory"] = time.monotonic() + 30
    await poll()
    assert display.local_controller is None


@pytest.mark.parametrize("stop", ["clear", "remove", "denied"])
async def test_gateway_health_monitor(
    iq_gateway_power_monitor, http, monkeypatch, stop
):
    """Sample separately from power even if home.json fails or credentials expire."""
    monitor = iq_gateway_power_monitor
    gateway, display, coord = monitor.gateway, monitor.display, monitor.coord
    feed = display.gateway_health
    clock = _MonitorClock(display)
    monkeypatch.setattr(
        "custom_components.enphase_ev.local_gateway.asyncio.sleep", clock.sleep
    )
    remove = feed.subscribe(Mock())
    feed.subscribe(Mock(), firmware=True)
    gateway._next = 0
    info = INFO.replace(b"</device>", b"<software>D8.3.6023</software></device>")
    home = json.dumps({"network": {"web_comm": True}})
    live = json.dumps({"connection": {"mqtt_state": "connected"}})
    http.side_effect = [
        response(info),
        response(json.dumps(BODY)),
        response(home),
        response(live),
    ]
    gateway.observe(coord, CLOUD, Mock())
    await gateway._task
    task = gateway._health_task
    assert 29 <= await asyncio.wait_for(clock.intervals.get(), 2) <= 30
    assert [c.args[0] for c in http.call_args_list[-2:]] == [
        "https://envoy.local/home.json",
        "https://envoy.local/ivp/livedata/status",
    ]
    assert feed.firmware == (gateway._scope.serial, "8.3.6023")
    assert feed.sample.attributes["enlighten_connected"] is True
    assert feed.sample.attributes["mqtt_state"] == "connected"
    gateway.detach_cloud()
    http.side_effect = [response(status=429)]
    assert 598 <= await clock.advance() <= 600
    assert feed.sample is None
    gateway._device_after = 0
    http.side_effect = [response(home), response(live)]
    await clock.advance()
    assert feed.sample.attributes["enlighten_connected"] is True
    assert display.snapshot.solar_w == 812.3
    if stop == "clear":
        gateway.clear()
        await gateway.drain()
    else:
        http.side_effect = [response(status=403), response(live)]
        await clock.advance()
        assert feed.sample.attributes["mqtt_state"] == "connected"
        assert "enlighten_connected" not in feed.sample.attributes
        assert gateway._access_delay("health") > 290
        assert gateway._access_delay("power") < 0
        http.side_effect = [response(status=500)]
        await clock.advance()
        assert feed.sample is None
        assert feed.firmware == (gateway._scope.serial, "8.3.6023")
        gateway._access_retry["health"] = 0
        http.side_effect = [response(home), response(status=500)]
        await clock.advance()
        assert feed.sample.attributes["enlighten_connected"]
        if stop == "remove":
            remove()
        else:
            http.side_effect = [response(status=401)]
        clock.resume.set()
        await asyncio.wait_for(task, 2)
    assert feed.sample is None


def test_panel_export_freshness_tracks_settings_poll(freezer):
    gateway = LocalGateway(PIN)
    gateway.last_reading = replace(CLOUD, enabled=False)
    gateway.last_success = time.time() - 300
    assert gateway._consume_export_evidence(SERIAL, 300)
    assert not gateway._consume_export_evidence(SERIAL, 60)
    assert not gateway._consume_export_evidence("other", 300)

    off = replace(CLOUD, enabled=False)
    gateway._success(CLOUD, CLOUD)
    gateway._success(off, off)
    assert not gateway._consume_export_evidence(SERIAL, 300)
    assert gateway._consume_export_evidence(SERIAL, 300)
    gateway.last_success = time.time() - 400
    gateway._success(off, off)
    assert not gateway._consume_export_evidence(SERIAL, 300)


def _monitor_cache(hass, entry):
    from custom_components.enphase_ev.local_recovery import MonitorCache, recovery_store

    return MonitorCache(recovery_store(hass, entry.entry_id))


def _enable_pairing(hass, entry, **options):
    from custom_components.enphase_ev.const import OPT_LOCAL_GATEWAY_ENABLED

    hass.config_entries.async_update_entry(
        entry,
        options={
            OPT_LOCAL_GATEWAY_ENABLED: True,
            OPT_LOCAL_GATEWAY_PIN: PIN,
            **options,
        },
    )


@pytest.fixture
def single_gateway_inventory():
    return {
        "envoy": {
            "count": 1,
            "devices": [{"name": "IQ Gateway", "serial_number": SERIAL}],
        }
    }


@pytest.mark.parametrize("settings", [BODY, METADATA_ONLY])
async def test_offline_bootstrap_and_reconciliation(
    settings,
    single_gateway_inventory,
    hass,
    http,
    config_entry,
    coordinator_factory,
    bind_loaded_enphase_entry,
    iq_gateway_production_meter,
    monkeypatch,
):
    from homeassistant.exceptions import ConfigEntryNotReady
    from homeassistant.helpers.update_coordinator import UpdateFailed
    from custom_components.enphase_ev.export_limit_runtime import ExportLimitRuntime
    from custom_components.enphase_ev.sensor import EnphaseSiteServiceStatusSensor
    from custom_components.enphase_ev.sensor_gateway import (
        EnphaseGatewayConnectivityStatusSensor,
    )
    from custom_components.enphase_ev.local_health import parse_health

    coord = coordinator_factory(serials=[])
    coord.update_interval = None
    assert not await coord.export_limit_runtime.restore_monitor()
    _enable_pairing(hass, config_entry)
    bind_loaded_enphase_entry(coord)
    coord.config_entry = config_entry
    coord.client = http.client
    coord.export_limit_runtime = runtime = ExportLimitRuntime(coord)
    gateway = runtime._local
    display = coord.live_status_runtime
    display.configure_fields(frozenset({"solar_w"}))
    bucket = single_gateway_inventory
    coord.inventory_runtime._set_type_device_buckets(bucket, ["envoy"])
    cache = _monitor_cache(hass, config_entry)
    assert not await cache.load(coord)
    credential = parse_owner_token(owner(), SERIAL)
    await cache.remember(coord, credential)
    await cache.remember(coord, credential)
    assert credential.token not in str(await cache.store.async_load())
    assert await cache.load(coord) == credential
    coord._devices_inventory_ready = False
    coord.inventory_runtime._set_type_device_buckets(
        bucket, ["envoy"], authoritative=False
    )
    assert coord.inventory_view.verified_primary_gateway_identity(
        require_single=True
    ) == (None, False)
    assert coord.inventory_view.matches_monitor(SERIAL)
    assert not coord.inventory_view.matches_monitor("other")
    with patch.object(coord.inventory_runtime, "gateway_phase_map") as phase_map:
        phase_map.return_value = {"other": {}}
        assert not coord.inventory_view.matches_monitor(SERIAL)
        phase_map.return_value[SERIAL] = {"is_primary_gateway": True}
        assert not coord.inventory_view.matches_monitor(SERIAL)
        phase_map.return_value = {"other": {"is_primary_gateway": True}}
        assert not coord.inventory_view.matches_monitor(SERIAL)
        phase_map.return_value[SERIAL] = {"is_primary_gateway": True}
        assert not coord.inventory_view.matches_monitor(SERIAL)
        del phase_map.return_value["other"]
        assert coord.inventory_view.matches_monitor(SERIAL)
    failure = ConfigEntryNotReady()
    failure.__cause__ = UpdateFailed("network")
    failure.__cause__.__context__ = ConnectionError()
    monkeypatch.setattr(
        coord, "async_config_entry_first_refresh", AsyncMock(side_effect=failure)
    )
    coord.last_update_success = False
    http.side_effect = [
        response(INFO),
        response(json.dumps(settings)),
        response(json.dumps([iq_gateway_production_meter])),
        response(
            json.dumps([dict(eid=1, timestamp=int(time.time()), activePower=812.3)])
        ),
    ]
    with patch.object(runtime._store, "async_load", side_effect=OSError):
        with pytest.raises(ConfigEntryNotReady) as raised:
            await coord.async_bootstrap_first_refresh()
        assert raised.value is failure
    ready = asyncio.Event()
    display.subscribe("current_production_power", ready.set, Mock())
    try:
        await coord.async_bootstrap_first_refresh()
        await asyncio.wait_for(ready.wait(), 2)
        assert not coord.last_update_success
        assert display.snapshot.solar_w == 812.3
        assert runtime.monitor_only and not runtime.write_access_available
        assert runtime.snapshot is None and gateway.last_reading is None
        assert all(
            c.args[0].startswith("https://envoy.local/") for c in http.call_args_list
        )
        with pytest.raises(ValueError):
            await gateway.battery_scheduler(coord.client, Mock(), mode=1)
        with pytest.raises(ValueError):
            await gateway.prepare(coord.client)
        assert not await runtime.restore_monitor()
        await runtime._publish_deferred_read(background=True)
        assert EnphaseSiteServiceStatusSensor(coord).extra_state_attributes[
            "local_monitoring_only"
        ]
        display.gateway_health.publish(
            parse_health(SERIAL, {"network": {"web_comm": False}}, None)
        )
        assert EnphaseGatewayConnectivityStatusSensor(coord).extra_state_attributes[
            "local_monitoring_only"
        ]
        display.gateway_health.publish(None)
        coord._devices_inventory_ready = True
        coord.inventory_runtime._set_type_device_buckets(bucket, ["envoy"])
        gateway._failures = 1
        gateway._next = time.monotonic() + 60
        gateway.observe(coord, CLOUD, Mock())
        assert gateway._task is None
        gateway._failures = 0
        gateway.monitor_only = True
        if settings == METADATA_ONLY:
            http.side_effect = [TimeoutError()]
            gateway.observe(coord, CLOUD, Mock())
            await gateway._task
            assert not runtime.monitor_only
            assert gateway.settings_missing
            gateway._next = 0
        http.side_effect = [response(INFO), response(json.dumps(BODY))]
        gateway.observe(coord, CLOUD, Mock())
        await gateway._task
        assert not runtime.monitor_only
        assert gateway.last_reading.watts == 0
        assert not gateway.settings_missing
        task = gateway._power_task
        # A manual read can restore verification before the automatic retry.
        runtime._expire_display()
        assert runtime.monitor_only and gateway._power_task is task
        assert gateway.last_reading is None and not runtime.write_access_available
        await runtime._handle_read_error(
            "settings",
            aiohttp.ClientResponseError(None, (), status=404),
            background=True,
        )
        assert runtime.monitor_only and gateway.last_reading is None
        assert not await cache.load(coord)
        await runtime._handle_read_error("settings", TimeoutError(), background=True)
        assert runtime.monitor_only and gateway._power_task is task
        assert gateway.last_reading is None
        assert display.snapshot.solar_w == 812.3
        assert credential.token not in str(gateway.diagnostics())
        runtime._expire_display()
        assert not task.cancelled() and gateway._owner.usable
        await runtime._handle_read_error(
            "settings",
            aiohttp.ClientResponseError(None, (), status=403),
            background=True,
        )
        assert not gateway._owner.usable and not display.has_local_power
    finally:
        runtime.stop()
        await runtime.async_wait_for_intent_transactions()


async def test_monitor_cache_rejects_changes(hass, http, config_entry, caplog):

    coord = _gateway_coordinator(hass, http.client)
    _set_iq_gateway_inventory(coord)
    coord.runtime_active = True
    coord.config_entry = config_entry
    coord.site_id = "123"
    coord.iter_battery_serials = lambda: []
    cache = _monitor_cache(hass, config_entry)
    storage = cache.store
    credential = parse_owner_token(owner(), SERIAL)
    await cache.remember(coord, credential)
    assert not await cache.load(coord)
    _enable_pairing(hass, config_entry)
    await cache.remember(coord, credential)
    async with cache._lock:
        saving = asyncio.create_task(
            cache.remember(coord, replace(credential, token="changed"))
        )
        await asyncio.sleep(0)
        coord.config_entry = None
    await saving
    assert not await cache.load(coord)
    coord.config_entry = config_entry
    with patch(
        "custom_components.enphase_ev.api_client.local_gateway_surface.time.time",
        return_value=credential.expires - 60,
    ):
        assert not await cache.load(coord)
    coord.site_id = "other"
    assert not await cache.load(coord)
    coord.site_id = "123"
    coord.inventory_runtime.gateway_inventory_empty = True
    assert not await cache.load(coord)
    await cache.remember(coord, credential)
    coord.inventory_runtime.gateway_inventory_empty = False
    assert not await cache.load(coord)
    await cache.remember(coord, credential)
    g = LocalGateway(PIN)
    g.cache = cache
    with patch.object(storage, "async_load", return_value={"sealed": 42}):
        assert not await cache.load(coord)
    with patch.object(storage, "async_load", side_effect=NotImplementedError):
        assert not await cache.load(coord)
    http.side_effect = [asyncio.CancelledError()]
    with pytest.raises(asyncio.CancelledError):
        await g.restore_monitor(coord)
    assert not g.monitor_only
    http.side_effect = [response(b'<?xml version="1.0" encoding="x-unknown"?><envoy/>')]
    assert not await g.restore_monitor(coord)
    assert not g.monitor_only
    http.side_effect = [response(INFO), response("{}")]
    assert not await g.restore_monitor(coord)
    coord.runtime_active = False
    assert not await g.restore_monitor(coord)
    coord.runtime_active = True
    http.side_effect = [response(INFO), response(status=401)]
    assert not await g.restore_monitor(coord)
    assert not await cache.load(coord)
    assert not await g.restore_monitor(coord)
    with patch.object(storage, "async_save", side_effect=OSError):
        await cache.remember(coord, credential)
    assert "Could not save local monitoring cache" in caplog.text
    await cache.remember(coord, credential)
    assert await cache.load(coord) == credential
    with patch.object(storage, "async_remove", side_effect=OSError):
        await cache.forget()
    assert "Could not remove local monitoring cache" in caplog.text
    assert not await cache.load(coord)
    assert not await _monitor_cache(hass, config_entry).load(coord)
    await cache.remember(coord, credential)
    with (
        patch.object(storage, "async_remove", side_effect=OSError),
        patch.object(storage, "async_save", side_effect=OSError),
    ):
        await cache.forget()
    assert "Could not erase cached local credential" in caplog.text
    assert not await _monitor_cache(hass, config_entry).load(coord)
    await cache.remember(coord, credential)
    assert await cache.load(coord) == credential
    assert credential.token not in caplog.text


async def test_owner_renewal_denied_clears_disk(denied_renewal, http):
    g = denied_renewal
    g.cache = AsyncMock()
    with pytest.raises(ValueError):
        await g.read(SERIAL, http.client)
    g.cache.forget.assert_awaited_once()


async def test_cloud_outage_entry_setup(
    hass, config_entry, coordinator_factory, http, monkeypatch, single_gateway_inventory
):
    """Cold start with the real HA first-refresh wrapper and stored discovery."""
    from homeassistant.config_entries import ConfigEntryState
    from homeassistant.helpers.storage import Store
    from custom_components.enphase_ev import async_setup_entry, async_unload_entry
    from custom_components.enphase_ev.const import (
        DOMAIN,
        OPT_MICROINVERTER_POWER_ENABLED,
    )
    from custom_components.enphase_ev import sensor
    from custom_components.enphase_ev.sensor_inverter_array import (
        EnphaseInverterArraySensor,
    )
    from custom_components.enphase_ev.refresh_runner import RefreshRunner

    _enable_pairing(hass, config_entry, **{OPT_MICROINVERTER_POWER_ENABLED: True})
    before = coordinator_factory()
    before.config_entry = config_entry
    before.inventory_runtime._set_type_device_buckets(
        single_gateway_inventory, ["envoy"]
    )
    before._inverter_order = ["A"]
    before._inverter_data = {"A": dict(name="IQ7A", array_name="North")}
    snapshot = before.discovery_snapshot.capture()
    await Store(
        hass, 1, f"{DOMAIN}.discovery_snapshot.{config_entry.entry_id}"
    ).async_save(snapshot)
    cache = _monitor_cache(hass, config_entry)
    await cache.remember(before, parse_owner_token(owner(), SERIAL))
    object.__setattr__(config_entry, "state", ConfigEntryState.SETUP_IN_PROGRESS)
    monkeypatch.setattr(RefreshRunner, "async_start_startup_power", AsyncMock())
    monkeypatch.setattr(RefreshRunner, "async_start_startup_warmup", AsyncMock())
    monkeypatch.setattr(
        EnphaseEVClient,
        "status",
        AsyncMock(side_effect=aiohttp.ClientConnectionError()),
    )
    monkeypatch.setattr(
        EnphaseEVClient,
        "async_get_export_limit_settings",
        AsyncMock(side_effect=TimeoutError()),
    )
    monkeypatch.setattr(EnphaseEVClient, "gateway_session", http.client.gateway_session)
    from itertools import chain, repeat

    http.side_effect = chain(
        [response(INFO), response(json.dumps(BODY))], repeat(TimeoutError())
    )
    forward = AsyncMock()
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", forward)
    monkeypatch.setattr(
        hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
    )
    assert await async_setup_entry(hass, config_entry)
    try:
        coord = config_entry.runtime_data.coordinator
        assert not coord.last_update_success
        assert coord.export_limit_runtime.monitor_only
        assert coord.inventory_view.primary_gateway_serial() == SERIAL
        forward.assert_awaited_once()
        from custom_components.enphase_ev.serial_discovery import monitored_inverters

        with patch.object(
            coord.inventory_view, "primary_gateway_serial", return_value="other"
        ):
            assert not monitored_inverters(coord)
        # Site-only setup can register entities before the first export read.
        coord.export_limit_runtime._local.monitor_only = False
        entities = []
        await sensor.async_setup_entry(
            hass, config_entry, lambda rows, **kwargs: entities.extend(rows)
        )
        coord.export_limit_runtime._local.monitor_only = True
        assert [
            e._sn
            for e in entities
            if isinstance(e, sensor.EnphaseInverterTelemetrySensor)
        ] == ["A"]
        assert [
            (e._array_name, e._power)
            for e in entities
            if isinstance(e, EnphaseInverterArraySensor)
        ] == [("North", True)]
        assert not any(
            isinstance(e, sensor.EnphaseInverterLifetimeEnergySensor) for e in entities
        )
    finally:
        await async_unload_entry(hass, config_entry)


@pytest.mark.parametrize(
    "cause",
    [
        TimeoutError(),
        aiohttp.ClientResponseError(None, (), status=403),
        aiohttp.ServerFingerprintMismatch(b"a", b"b", "test", 443),
    ],
)
async def test_offline_setup_requires_recoverable_failure(
    coordinator_factory, monkeypatch, cause
):
    """Only transient failures can attempt recovery, and a failed probe retries setup."""
    from homeassistant.exceptions import ConfigEntryNotReady

    coord = coordinator_factory()
    error = ConfigEntryNotReady()
    error.__cause__ = cause
    monkeypatch.setattr(
        coord, "async_config_entry_first_refresh", AsyncMock(side_effect=error)
    )
    restore = AsyncMock(return_value=False)
    monkeypatch.setattr(coord.export_limit_runtime, "restore_monitor", restore)
    with pytest.raises(ConfigEntryNotReady) as raised:
        await coord.async_bootstrap_first_refresh()
    assert raised.value is error
    assert restore.await_count == int(isinstance(cause, TimeoutError))


@pytest.mark.parametrize("status", [200, 401, 403, 429, 503])
async def test_shared_scheduler_monitor(
    iq_gateway_power_monitor, http, monkeypatch, status
):
    """Two consumers share one scheduled GET and an optional denial stays local."""
    monitor = iq_gateway_power_monitor
    gateway, display, coord = monitor.gateway, monitor.display, monitor.coord
    clock = _MonitorClock(display)
    # Whole seconds keep exact deadline subtraction independent of host uptime.
    monotonic = Mock(return_value=int(time.monotonic()) + 1)
    monkeypatch.setattr(
        "custom_components.enphase_ev.local_gateway.time",
        Mock(wraps=time, monotonic=monotonic),
    )
    monkeypatch.setattr(
        "custom_components.enphase_ev.local_gateway.asyncio.sleep", clock.sleep
    )
    listeners = [Mock(), Mock()]
    for listener in listeners:
        display.scheduler_status.subscribe(listener)
    gateway._next = 0
    report = {"events": ["PEL Active", "0"], "profile": {"profile_name": "Grid A"}}
    http.side_effect = [
        response(INFO),
        response(json.dumps(BODY)),
        response(json.dumps(report)),
    ]
    gateway.observe(coord, CLOUD, Mock())
    await gateway._task
    assert await asyncio.wait_for(clock.intervals.get(), 2) == 30
    assert display.scheduler_status.sample.pel_active is False
    assert all(listener.call_count == 1 for listener in listeners)
    assert [
        c.args[0] for c in http.call_args_list if c.args[0].endswith("/ivp/sc/status")
    ] == ["https://envoy.local/ivp/sc/status"]
    assert http.call_args_list[-1].args[0].endswith("/ivp/sc/status")
    # An existing short cooldown must not start another five-minute delay.
    gateway._access_retry["scheduler_status"] = monotonic() + 10
    before = http.call_count
    await clock.advance()
    assert http.call_count == before
    monotonic.return_value += 30
    store = SimpleNamespace(
        async_load=AsyncMock(return_value=None), async_save=AsyncMock()
    )
    await gateway.restore_deadlines(store)
    owner_before = gateway._owner
    http.side_effect = [response(status=status)]
    await clock.advance()
    assert gateway._owner is owner_before
    assert gateway._access_delay("scheduler_status") == (
        600 if status in (429, 503) else 300
    )
    assert gateway._access_delay("grid") < 0
    assert gateway._access_delay("power") < 0
    store.async_load.return_value = store.async_save.call_args.args[0]
    restored = LocalGateway(PIN)
    await restored.restore_deadlines(store)
    assert restored._access_delay("scheduler_status") == pytest.approx(
        gateway._access_delay("scheduler_status"), abs=1
    )
    assert display.scheduler_status.sample is None
    assert display.snapshot.solar_w == 812.3


@pytest.mark.parametrize("communicating", [True, False])
async def test_battery_read_supplies_controller_health_without_optional_entities(
    iq_gateway_power_monitor, http, communicating
):
    from custom_components.enphase_ev.local_equipment_health import equipment_attributes

    monitor = iq_gateway_power_monitor
    assert not monitor.display.controller_requested
    monitor.coord.inventory_view.type_bucket = lambda key: {
        "devices": [{"serial_number": "ctrl", "channel_type": "enpower"}]
    }
    device = dict(
        serial_num="ctrl",
        last_rpt_date=int(time.time()),
        communicating=communicating,
        device_status=["envoy.global.ok", "prop.done"],
    )
    replies = _enphase_battery_responses(monitor)
    replies[-1] = response(
        json.dumps(
            [
                dict(type="ENPOWER", devices=[device]),
                dict(
                    type="ENCHARGE",
                    devices=[dict(device, serial_num="a", communicating=True)],
                ),
            ]
        )
    )
    http.side_effect = [*replies, response("{}"), response("{}"), response("{}")]
    await monitor.advance()
    groups = equipment_attributes(monitor.coord)["local_equipment"]
    assert groups["controller"]["warning_count"] == int(not communicating)
    assert groups["battery"]["observed"] == 1
    assert monitor.display.local_controller is None
    assert (
        sum(
            call.args[0].endswith("/ivp/ensemble/inventory")
            for call in http.call_args_list
        )
        == 1
    )


@pytest.mark.parametrize("status", [200, 500, "stall"])
@pytest.mark.parametrize("first", ["power", "controller"])
async def test_enphase_concurrent_inventory_readers_share_request(
    iq_gateway_power_monitor, http, first, status
):
    monitor = iq_gateway_power_monitor
    gateway = monitor.gateway
    started = asyncio.Event()
    resume = asyncio.Event()
    reply = response("[]", status=status)
    sample = reply.__aenter__.return_value

    async def pause():
        started.set()
        await resume.wait()
        return sample

    reply.__aenter__.side_effect = pause
    http.side_effect = [reply, response("[]")]
    authorize = Mock()

    def read(source, timeout=2):
        return gateway._read_inventory(
            monitor.coord,
            gateway._owner,
            authorize,
            timeout,
            monitor.display,
            frozenset({"a"}),
            source=source,
        )

    second = "power" if first == "controller" else "controller"
    if status == "stall":
        with pytest.raises(TimeoutError):
            await read(first, 0)
        assert started.is_set()
        with pytest.raises(ValueError):
            await read(second)
        assert http.call_args_list[-1].args[0].endswith("/ivp/ensemble/inventory")
        return
    pending = asyncio.create_task(read(first))
    try:
        await asyncio.wait_for(started.wait(), 2)
        with pytest.raises(TimeoutError):
            await read(second, 0)
        follower = asyncio.create_task(read(second))
    finally:
        resume.set()
    if status == 500:
        for task in (pending, follower):
            with pytest.raises(ValueError):
                await task
    else:
        assert await pending == await follower == ([], None)
    authorize.side_effect = ValueError
    with pytest.raises(ValueError):
        await read(second)
    authorize.side_effect = None
    gateway._access_retry["inventory"] = time.monotonic() + 10
    with pytest.raises(ValueError):
        await read(first)
    gateway._access_retry["inventory"] = 0

    def inventory_count():
        return sum(
            call.args[0].endswith("/ivp/ensemble/inventory")
            for call in http.call_args_list
        )

    assert inventory_count() == 1
    assert await read(first) == ([], None)
    assert inventory_count() == 2
    http.side_effect = [response(status=401)]
    with pytest.raises(ValueError):
        await read(first)
    assert not gateway._owner.usable


@pytest.mark.parametrize("automatic", [True, False])
async def test_overall_status_tracks_scheduler_release(
    hass, timed_battery, automatic, monkeypatch
):
    import logging
    from homeassistant.helpers.entity_component import EntityComponent
    from custom_components.enphase_ev.sensor import EnphaseBatteryOverallStatusSensor
    from custom_components.enphase_ev.local_battery_telemetry import (
        GatewayBatteries,
        SchedulerFlags,
        StoredEnergy,
    )

    control, session, profile, _ = timed_battery
    coord = control.coord
    coord._battery_aggregate_status = "normal"
    coord.last_success_utc = datetime.now(UTC)
    coord.note_endpoint_family_success("battery_status")
    monkeypatch.setattr(
        "custom_components.enphase_ev.sensor_base.inventory_type_available",
        lambda *_: True,
    )
    sensor = EnphaseBatteryOverallStatusSensor(coord)
    sensor.entity_id = "sensor.test_overall_status"
    sensor._attr_entity_registry_enabled_default = True
    component = EntityComponent(logging.getLogger(__name__), "sensor", hass)
    component._platforms["sensor"].config_entry = coord.config_entry
    session.get.side_effect = [_window_sample()]
    await component.async_add_entities([sensor])
    await hass.async_block_till_done()

    def details():
        return hass.states.get(sensor.entity_id).attributes.get("local_gateway", {})

    try:
        session.get.side_effect = [
            _window_sample(),
            _window_sample(),
            _window_sample(4),
        ]
        session.post.return_value = response('{"acb_debug_mode":4}')
        await control.start_timed_override(BatteryOverride.NO_DISCHARGE, 1, None)
        cached = GatewayBatteries(
            {},
            StoredEnergy(2, 1, datetime.now(UTC), 99),
            SchedulerFlags(acb_debug_mode=4, acb_current_mode=4),
        )
        monkeypatch.setattr(sensor, "_local_site", lambda: cached)
        sensor.async_write_ha_state()
        assert details()["acb_debug_mode"] == 4
        _expect_release(session, 4)
        if automatic:
            control._window = replace(control._window, expires=time.time() - 1)
            await control._monitor()
        else:
            session.get.side_effect = [_window_sample(4), _window_sample()]
            await profile.async_select_option("Local · Release override")
        assert control.released
        assert details()["acb_debug_mode"] == -1
        assert details()["acb_current_mode"] == 1
        assert details()["state_of_health_pct"] == 99
        sensor.async_write_ha_state()
        assert details()["acb_debug_mode"] == -1
        session.get.side_effect = [response(status=403)]
        await control.refresh()
        assert "acb_debug_mode" not in details()
        assert "acb_current_mode" not in details()
        assert session.post.call_count == 2
    finally:
        await component.async_remove_entity(sensor.entity_id)
    assert not control._listeners


@pytest.fixture
async def owner_monitor(
    hass,
    http,
    config_entry,
    coordinator_factory,
    bind_loaded_enphase_entry,
    single_gateway_inventory,
    request,
):
    """A tokenless settings page must not gate the homeowner's meter reads."""
    controls = getattr(request, "param", False)
    from custom_components.enphase_ev.api_client.local_gateway_surface import (
        GatewayCandidate,
    )
    from custom_components.enphase_ev.const import (
        OPT_LOCAL_GATEWAY_ENABLED,
        OPT_LOCAL_BATTERY_CONTROL,
        OPT_EXPORT_LIMIT_CONTROLS_ENABLED,
    )
    from custom_components.enphase_ev.export_limit_runtime import ExportLimitRuntime

    coord = coordinator_factory(serials=[])
    bind_loaded_enphase_entry(coord)
    hass.config_entries.async_update_entry(
        config_entry,
        options={
            OPT_LOCAL_GATEWAY_ENABLED: True,
            OPT_LOCAL_BATTERY_CONTROL: controls,
            OPT_EXPORT_LIMIT_CONTROLS_ENABLED: controls,
        },
    )
    coord.config_entry = config_entry
    coord.client = http.client
    coord.client._text = AsyncMock(return_value="<html>Settings</html>")
    coord.export_limit_runtime = runtime = ExportLimitRuntime(coord)
    gateway = runtime._local
    display = coord.live_status_runtime
    display.configure_fields(frozenset({"solar_w"}))
    ready = asyncio.Event()
    display.subscribe("current_production_power", ready.set, Mock())
    inventory = coord.inventory_runtime
    inventory._set_type_device_buckets(single_gateway_inventory, ["envoy"])
    with patch(
        "custom_components.enphase_ev.api_client.local_gateway_surface.discover_gateway",
        return_value=GatewayCandidate(SERIAL, PIN),
    ) as discovery:
        try:
            yield SimpleNamespace(
                runtime=runtime,
                gateway=gateway,
                discovery=discovery,
                ready=ready,
                inventory=inventory,
            )
        finally:
            runtime.stop()
            await runtime.async_wait_for_intent_transactions()


async def _refresh_without_activation(runtime):
    from homeassistant.exceptions import ServiceValidationError

    runtime._retry_at = 0
    with pytest.raises(ServiceValidationError):
        await runtime.async_refresh(background=True)
    assert runtime.attributes()["read_error"] == {
        "stage": "activation auth",
        "reason": "ActivationContextUnavailable",
    }
    assert runtime.snapshot is None and runtime._local.last_reading is None


async def test_activation_denial_does_not_start_monitor(owner_monitor, http):
    from homeassistant.exceptions import ServiceValidationError

    http.client._text.side_effect = aiohttp.ClientResponseError(None, (), status=403)
    with pytest.raises(ServiceValidationError):
        await owner_monitor.runtime.async_refresh(background=True)
    owner_monitor.discovery.assert_not_called()
    assert not owner_monitor.runtime.monitor_only


async def test_owner_monitor_requires_single_gateway(
    owner_monitor, single_gateway_inventory
):
    bucket = single_gateway_inventory["envoy"]
    bucket["devices"].append({"serial_number": "123456789013", "name": "IQ Gateway"})
    bucket["count"] = 2
    owner_monitor.inventory._set_type_device_buckets(
        single_gateway_inventory, ["envoy"]
    )
    await _refresh_without_activation(owner_monitor.runtime)
    owner_monitor.discovery.assert_not_called()


async def _assert_owner_monitor_blocked(monitor):
    await _refresh_without_activation(monitor.runtime)
    await monitor.gateway._task
    assert not monitor.gateway._owner.usable
    assert monitor.gateway._power_task is None


async def test_owner_monitor_loses_inventory_before_pairing(owner_monitor, http):
    coord = owner_monitor.runtime.coordinator

    async def changed(*args):
        owner_monitor.inventory._set_type_device_buckets({}, ["envoy"])
        return owner_monitor.discovery.return_value

    owner_monitor.discovery.side_effect = changed
    await _assert_owner_monitor_blocked(owner_monitor)
    assert OPT_LOCAL_GATEWAY_PIN not in coord.config_entry.options
    http.assert_not_called()


async def test_owner_monitor_loses_inventory_before_token(owner_monitor, http):
    def changed_info(*args, **kwargs):
        owner_monitor.inventory._set_type_device_buckets({}, ["envoy"])
        return response(INFO)

    http.side_effect = changed_info
    await _assert_owner_monitor_blocked(owner_monitor)
    http.assert_called_once()


async def test_owner_monitor_denied(owner_monitor, http):
    http.side_effect = [response(INFO), response(status=403)]
    await _assert_owner_monitor_blocked(owner_monitor)
    assert http.call_count == 2


@pytest.mark.parametrize(
    "owner_monitor", [False, True], indirect=True, ids=["owner", "controls"]
)
async def test_missing_activation_local_monitor(
    owner_monitor, http, iq_gateway_production_meter
):
    runtime = owner_monitor.runtime
    coord = runtime.coordinator
    gateway = owner_monitor.gateway
    display = coord.live_status_runtime
    http.side_effect = [
        response(INFO),
        response(owner()),
        response(json.dumps([iq_gateway_production_meter])),
        response(
            json.dumps([dict(eid=1, timestamp=int(time.time()), activePower=812.3)])
        ),
    ]

    await _refresh_without_activation(runtime)
    await gateway._task
    owner_monitor.discovery.assert_awaited_once()
    await asyncio.wait_for(owner_monitor.ready.wait(), 2)
    assert display.source == "local_gateway"
    assert display.snapshot.solar_w == 812.3
    diagnostics = runtime.diagnostics()
    health = diagnostics["local_health"]
    assert health["status"] == "monitoring"
    assert health["power_status"] == "active"
    assert not diagnostics["gateway_identity_verified"]
    for private in (SERIAL, PIN, gateway._owner.token):
        assert private not in str(diagnostics)
    assert coord.config_entry.options[OPT_LOCAL_GATEWAY_PIN] == PIN
    assert runtime.monitor_only and not runtime.write_access_available
    assert http.call_args_list[1].args[0] == BASE_URL + "/entrez-auth-token"
    assert http.call_args_list[1].kwargs["params"] == {"serial_num": SERIAL}
    assert http.call_args_list[3].kwargs["ssl"].fingerprint == bytes.fromhex(PIN)
    if runtime.local_battery is not None:
        assert not runtime.local_battery.commands_available
        with pytest.raises(ValueError):
            await gateway.battery_scheduler(coord.client, Mock(), mode=1)
        with pytest.raises(ValueError):
            await gateway.prepare(coord.client)
    task = gateway._power_task
    await _refresh_without_activation(runtime)
    assert gateway._power_task is task and display.has_local_power
    assert http.call_count == 4
    coord.client.async_get_export_limit_summary = AsyncMock(return_value={})
    read_settings = coord.client.async_get_export_limit_settings
    coord.client.async_get_export_limit_settings = AsyncMock(return_value=CLOUD)
    coord.client.devices_details = AsyncMock(
        return_value={"envoys": [{"id": 1, "serial_number": SERIAL}]}
    )
    http.side_effect = [response(INFO), response(json.dumps(BODY))]
    await runtime.async_refresh()
    await gateway._task
    assert gateway.last_reading.watts == 0
    assert not runtime.monitor_only and runtime.snapshot is not None
    if runtime.local_battery is not None:
        assert (
            runtime.local_battery.commands_available and runtime.write_access_available
        )
    coord.client.async_get_export_limit_settings = read_settings
    await _refresh_without_activation(runtime)
    assert runtime.monitor_only and not runtime.write_access_available
    assert gateway._power_task is task and display.has_local_power


async def test_owner_monitor_clears_certificate_repair(
    mock_issue_registry, owner_monitor, http
):
    from custom_components.enphase_ev.const import DOMAIN

    runtime = owner_monitor.runtime
    gateway = owner_monitor.gateway
    issue_id = f"gateway_certificate_{runtime.coordinator.config_entry.entry_id}"
    http.side_effect = [
        aiohttp.ServerFingerprintMismatch(b"a", b"b", "host", 443),
        response(INFO),
        response(owner()),
    ]
    await _refresh_without_activation(runtime)
    await gateway._task
    assert gateway.status == "certificate_mismatch", gateway.diagnostics()
    assert any(
        (domain, key) == (DOMAIN, issue_id)
        for domain, key, _ in mock_issue_registry.created
    )
    assert (DOMAIN, issue_id) not in mock_issue_registry.deleted
    gateway._next = 0
    await _refresh_without_activation(runtime)
    await gateway._task
    assert (DOMAIN, issue_id) in mock_issue_registry.deleted


async def test_activation_recovers_during_owner_discovery(hass, http, config_entry):
    """A recovered cloud observation must supersede pending read-only pairing."""
    from custom_components.enphase_ev.const import OPT_LOCAL_GATEWAY_ENABLED
    from custom_components.enphase_ev.api_client.local_gateway_surface import (
        GatewayCandidate,
    )

    coord = _gateway_coordinator(hass, http.client)
    _set_iq_gateway_inventory(coord)
    coord.runtime_active = True
    coord.config_entry = config_entry
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_LOCAL_GATEWAY_ENABLED: True}
    )
    gateway = LocalGateway(None)
    started = asyncio.Event()

    async def discover(*args):
        if not started.is_set():
            started.set()
            await asyncio.Event().wait()
        return GatewayCandidate(SERIAL, PIN)

    http.side_effect = [response(INFO), response(owner()), response(json.dumps(BODY))]
    try:
        with patch(
            "custom_components.enphase_ev.api_client.local_gateway_surface.discover_gateway",
            side_effect=discover,
        ):
            assert gateway.start_owner_monitor(coord, Mock())
            await asyncio.wait_for(started.wait(), 2)
            first = gateway._task
            gateway.observe(coord, CLOUD, Mock())
            await gateway._task
            await gateway.drain()
            assert first.cancelled()
            assert not gateway.monitor_only and gateway.last_reading.watts == 0
            assert http.call_count == 3
    finally:
        gateway.clear()
        await gateway.drain()


async def test_local_import_without_cloud_grid_mode(local_controls):
    from homeassistant.exceptions import HomeAssistantError

    control, session, profile, switch = local_controls
    coord = control.coord
    coord._battery_grid_mode = None
    coord.battery_runtime.grid_mode_verified_at = None
    assert control.charge_block_reason == "scheduler_mode_unavailable"
    session.get.side_effect = [
        scheduler(),
        scheduler(),
        scheduler(),
        scheduler(**{"Charge From Grid Allowed": False}),
        scheduler(),
        scheduler(),
        scheduler(2),
    ]
    await control.refresh()
    assert control.charge_block_reason == "settings_unavailable"
    coord.export_limit_runtime._local = control.gateway
    diagnostics = coord.export_limit_runtime.diagnostics()["local_health"]
    assert diagnostics["grid_charge_block_reason"] == "settings_unavailable"
    assert all(
        secret not in str(diagnostics)
        for secret in (PIN, SERIAL, control.gateway._owner.token)
    )
    with patch.object(
        coord.client,
        "battery_settings_details",
        new=AsyncMock(
            side_effect=[
                {"data": {"profile": "self-consumption", "chargeFromGrid": True}},
                {"data": {"profile": "self-consumption"}},
                {"data": {"profile": "self-consumption", "chargeFromGrid": True}},
            ]
        ),
    ):
        assert await coord.battery_runtime.async_refresh_battery_settings(force=True)
        assert switch.available
        with patch.object(
            coord,
            "endpoint_family_last_success_utc",
            return_value=datetime.now(UTC) - timedelta(days=1),
        ):
            assert not switch.available
        assert await coord.battery_runtime.async_refresh_battery_settings(force=True)
        assert coord.battery_charge_from_grid_enabled is True
        assert control.charge_block_reason == "cloud_charging_unconfirmed"
        assert not switch.available
        with pytest.raises(HomeAssistantError):
            await switch.async_turn_on()
        session.post.assert_not_called()
        await control.refresh()
        assert await coord.battery_runtime.async_refresh_battery_settings(force=True)
        assert control.charge_block_reason is None
        assert switch.available and "Local · Charge from grid" in profile.options
        assert "Local · Discharge to grid" not in profile.options
        coord._battery_hide_charge_from_grid = True
        assert control.charge_block_reason == "cloud_control_restricted"
        coord._battery_hide_charge_from_grid = False
        coord._battery_grid_mode = "ExportOnly"
        assert control.charge_block_reason == "import_unverified"
        coord._battery_grid_mode = None
        with pytest.raises(HomeAssistantError):
            await switch.async_turn_on()
        session.post.assert_not_called()
        assert control.charge_block_reason == "gateway_permission_unverified"
        await control.refresh()
        session.post.return_value = response('{"acb_debug_mode":2}')
        await switch.async_turn_on()
        assert switch.is_on
        session.post.assert_called_once()
    control.gateway.monitor_only = True
    assert control.charge_block_reason == "monitor_only"


@pytest.mark.parametrize("stage", ["session_open", "meter_readings"])
async def test_local_power_failure_stage(iq_gateway_power_monitor, http, stage):
    monitor = iq_gateway_power_monitor
    http.side_effect = [response("[]")]
    if stage == "session_open":
        with patch.object(monitor.coord.client, "gateway_session", side_effect=OSError):
            await monitor.advance()
    else:
        await monitor.advance()
    health = monitor.gateway.diagnostics()
    assert health["power_failure_stage"] == stage
    assert health["live_power"]["source"] == "polling"
    await _assert_iq_gateway_recovery(
        monitor, http, rediscover=stage == "meter_readings"
    )
    assert monitor.gateway.diagnostics()["power_failure_stage"] is None


@pytest.mark.parametrize("cooldown", [True, False])
async def test_scheduler_charge_reuses_battery_flags(
    iq_gateway_power_monitor, http, cooldown
):
    monitor = iq_gateway_power_monitor
    replies = _enphase_battery_responses(monitor)
    if cooldown:
        monitor.gateway._access_retry["battery_flags"] = time.monotonic() + 60
    http.side_effect = [
        response(status=404),
        scheduler(agg_soc=29),
        *replies[1:],
        response("{}"),
        response("{}"),
    ]
    assert await monitor.advance() == 30
    requests = [
        call.args[0]
        for call in http.call_args_list
        if call.args[0].endswith("/ivp/sc/sched")
    ]
    if cooldown:
        assert not requests
        assert (
            monitor.gateway.diagnostics()["power_failure_stage"] == "scheduler_charge"
        )
        assert not monitor.display.has_local_power
    else:
        assert len(requests) == 1
        assert monitor.display.snapshot.battery_charge_pct == 29
        assert monitor.display.snapshot.gateway_batteries is not None


async def test_gateway_live_health_excludes_frame_details(
    hass, iq_gateway_power_monitor
):
    from custom_components.enphase_ev.api_models import LiveStatusFrameRejection

    monitor = iq_gateway_power_monitor
    display = monitor.display
    frame = display.snapshot
    ready = asyncio.Event()

    async def stream(serial, receive, _ended, _deadline):
        receive(frame)
        receive(LiveStatusFrameRejection(datetime.now(UTC), (serial,)))
        receive(LiveStatusFrameRejection(datetime.now(UTC)))
        ready.set()
        await asyncio.Event().wait()

    assert display.start_live_power(hass, stream, SERIAL)
    try:
        await asyncio.wait_for(ready.wait(), 2)
        health = monitor.gateway.diagnostics()
        assert health["live_power"] == {
            "status": "displaying",
            "source": "local_gateway",
            "complete_mqtt_frames": 1,
            "rejected_mqtt_frames": 2,
        }
        assert _redact_diagnostics_payload(health)["live_power"] == health["live_power"]
        assert all(
            secret not in str(health)
            for secret in (SERIAL, PIN, monitor.gateway._owner.token)
        )
    finally:
        await display.async_stop()


async def test_superseded_reader_preserves_active_gateway_health(
    iq_gateway_power_monitor,
):
    monitor = iq_gateway_power_monitor
    gateway = monitor.gateway
    old_scope = gateway._scope._replace(revision=gateway._scope.revision + 1)
    await gateway._monitor_power(monitor.coord, old_scope, monitor.display)
    assert gateway.diagnostics()["power_failure_stage"] is None
    assert gateway.diagnostics()["power_status"] == "active"
