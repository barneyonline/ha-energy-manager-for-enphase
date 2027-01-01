"""Bounded VPP and HEMS renewal using only an entry's existing Enlighten session.

JWT claims below are cross-account consistency guards, not signature validation.
The trusted HTTPS token endpoint and Grid Services remain the authenticators.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from http.cookies import CookieError, SimpleCookie
from typing import TYPE_CHECKING

import aiohttp
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.util import dt as dt_util
from yarl import URL

from .api_client.common import _decode_jwt_payload, _serialize_cookie_jar
from .api_client.header_surface import HemsRetry, hems_needs_session_token
from .api_client.vpp_auth import (
    _expiry_state,
    select_vpp_token,
    strict_account_identity as _identity,
)
from .api_models import AuthTokens
from .cloud_retry import (
    active_hems_deadlines,
    active_retry_deadline,
    token_retry_seconds,
)
from .const import (
    CONF_HEMS_RETRY_DEADLINES,
    BASE_URL,
    CONF_ACCESS_TOKEN,
    CONF_COOKIE,
    CONF_EAUTH,
    CONF_SESSION_ID,
    CONF_TOKEN_EXPIRES_AT,
    SELF_TOKEN_URL,
)

if TYPE_CHECKING:
    from .coordinator import EnphaseCoordinator

STATE_KEY = "vpp_session_renewal"
COOLDOWN_S = 900.0
_SESSION_COOKIES = ("_enlighten_4_session", "enlighten_session", "_enlighten_session")
_MANAGER = "enlighten_manager_token_production"


class _TokenRejection(StrEnum):
    """Safe reasons shared by validation, persisted state and diagnostics."""

    MISSING_TOKEN = "missing_token"
    EXPIRED_TOKEN = "expired_token"
    PROVIDER_ERROR = "provider_error"
    INVALID_FORMAT = "invalid_format"
    CONFLICTING_TOKENS = "conflicting_tokens"
    INVALID_IDENTITY = "invalid_identity"
    ACCOUNT_MISMATCH = "account_mismatch"
    MISSING_EXPIRY = "missing_expiry"
    INVALID_EXPIRY = "invalid_expiry"
    MANAGER_IDENTITY_MISMATCH = "manager_identity_mismatch"


_TRANSIENT_REJECTIONS = (_TokenRejection.MISSING_TOKEN, _TokenRejection.EXPIRED_TOKEN)
_SUSPENSION_REASONS = (
    "missing_session",
    "ambiguous_account",
    "session_rejected",
    "redirect",
    "non_json_response",
    "token_rejected",
)


def _credential_binding(snapshot: tuple[object, ...]) -> str:
    """Bind retry and suspension state to the same credentials across reloads."""
    return hashlib.sha256(json.dumps(snapshot).encode()).hexdigest()


def _cookies(header: str) -> SimpleCookie:
    """Reject ambiguous or malformed snapshots instead of guessing a session."""
    cookies: SimpleCookie = SimpleCookie()
    names = []
    for part in header.split(";"):
        name, sep, _ = part.strip().partition("=")
        if not sep or not name or name in names:
            return cookies
        names.append(name)
    try:
        cookies.load(header)
    except CookieError:
        return SimpleCookie()
    if set(cookies) != set(names):
        return SimpleCookie()
    return cookies


def _retry_deadlines(value: str | None, now: float) -> tuple[float, float | None]:
    """Return the renewal deadline and the separate provider-only deadline."""
    floor = now + COOLDOWN_S
    delay = token_retry_seconds(value, now=datetime.fromtimestamp(now, UTC))
    if delay is None:
        return floor, None
    deadline = now + delay
    return max(floor, deadline), deadline


def _merge_token_deadlines(
    raw_state: object, *, next_attempt: object, provider_retry_at: object
) -> dict[str, object]:
    """Keep the later valid deadline for each of the two renewal limits."""
    state = dict(raw_state) if isinstance(raw_state, dict) else {}
    now = dt_util.utcnow().timestamp()
    for key, deadline in (
        ("next_attempt", next_attempt),
        ("provider_retry_at", provider_retry_at),
    ):
        current = state.get(key)
        if active_retry_deadline(deadline, now) and (
            not active_retry_deadline(current, now) or current < deadline
        ):
            state[key] = deadline
    return state


def token_provider_wait_active(data: Mapping[str, object]) -> bool:
    """Check the provider deadline independently of the local renewal floor."""
    state = data.get(STATE_KEY)
    deadline = state.get("provider_retry_at") if isinstance(state, dict) else None
    return active_retry_deadline(deadline, dt_util.utcnow().timestamp())


def preserve_login_deadlines(
    data: dict[str, object],
    token_retry_at: float | None,
    inventory_retry_at: float = 0.0,
) -> None:
    """Merge only provider waits, independent of any credential changes."""
    now = dt_util.utcnow().timestamp()
    if active_retry_deadline(token_retry_at, now):
        data[STATE_KEY] = _merge_token_deadlines(
            data.get(STATE_KEY),
            next_attempt=token_retry_at,
            provider_retry_at=token_retry_at,
        )
    if active_retry_deadline(inventory_retry_at, now):
        deadlines = active_hems_deadlines(data.get(CONF_HEMS_RETRY_DEADLINES), now)
        if deadlines.get("hems_devices", 0.0) < inventory_retry_at:
            deadlines["hems_devices"] = inventory_retry_at
            data[CONF_HEMS_RETRY_DEADLINES] = deadlines


@dataclass(frozen=True, slots=True, repr=False)
class _Replacement:
    token: str
    expires_at: int


def _validate_replacement(
    payload: dict[str, object], expected: str
) -> _Replacement | _TokenRejection:
    """Classify a rejected response without exporting any of its contents."""
    if payload.get("error") or payload.get("errors") or payload.get("success") is False:
        return _TokenRejection.PROVIDER_ERROR
    tokens: set[str] = set()
    for key in ("token", "auth_token", "access_token"):
        if key in payload:
            value = payload[key]
            if not isinstance(value, str) or not value:
                return _TokenRejection.INVALID_FORMAT
            tokens.add(value)
    if not tokens:
        return _TokenRejection.MISSING_TOKEN
    if len(tokens) != 1:
        return _TokenRejection.CONFLICTING_TOKENS
    token = tokens.pop()
    claims = _decode_jwt_payload(token)
    if claims is None:
        return _TokenRejection.INVALID_FORMAT
    identity = _identity(token)
    if identity is None:
        return _TokenRejection.INVALID_IDENTITY
    if identity != expected:
        return _TokenRejection.ACCOUNT_MISMATCH
    if "exp" not in claims:
        return _TokenRejection.MISSING_EXPIRY
    expiry = _expiry_state(token, dt_util.utcnow().timestamp())
    if expiry != "not_expired":
        return (
            _TokenRejection.EXPIRED_TOKEN
            if expiry == "expired"
            else _TokenRejection.INVALID_EXPIRY
        )
    return _Replacement(token, int(claims["exp"]))


class VppSessionRenewal:
    """Entry-owned single-flight renewal, independent of password authentication."""

    def __init__(self, coordinator: EnphaseCoordinator) -> None:
        self.coordinator = coordinator
        self._lock = asyncio.Lock()
        self._last_attempt_utc: str | None = None
        self._last_http_status: int | None = None
        self._last_outcome = "not_attempted"
        self._last_reason = "not_attempted"
        self._last_check_reason = "not_checked"

    def _skip(self, reason: str) -> bool:
        self._last_check_reason = reason
        return False

    def _result(self, outcome: str, reason: str) -> None:
        self._last_outcome = outcome
        self._last_reason = reason

    def diagnostics(self) -> dict[str, object]:
        """Return fixed reasons and times without credentials or response text.

        Attempt details belong to this runtime; the persisted cooldown survives
        reloads even when no attempt has occurred in the new runtime.
        """
        entry = self.coordinator.config_entry
        raw_state = entry.data.get(STATE_KEY) if entry is not None else None
        state = raw_state if isinstance(raw_state, dict) else {}
        bound = state.get("auth_identifier") is not None and state.get(
            "auth_identifier"
        ) == _credential_binding(self._credentials())
        suspended = bound and state.get("suspended") is True
        rejection = state.get("token_rejection") if bound else None
        if (
            suspended
            and state.get("suspension_reason") == "token_rejected"
            and rejection is None
        ):
            rejection = "legacy_unspecified"
        deadline = state.get("next_attempt")
        next_attempt = None
        if isinstance(deadline, (int, float)) and not isinstance(deadline, bool):
            try:
                if math.isfinite(deadline):
                    next_attempt = datetime.fromtimestamp(deadline, UTC).isoformat()
            except (ValueError, OverflowError, OSError):
                pass
        return {
            "last_attempt_utc": self._last_attempt_utc,
            "last_http_status": self._last_http_status,
            "last_outcome": self._last_outcome,
            "last_reason": self._last_reason,
            "last_check_reason": self._last_check_reason,
            "next_attempt_utc": next_attempt,
            "token_rejection": (
                rejection
                if rejection in (*_TokenRejection, "legacy_unspecified")
                else None
            ),
            "retry_pending": not suspended and rejection in _TRANSIENT_REJECTIONS,
            "suspended": suspended,
            "suspension_reason": (
                reason
                if suspended
                and (reason := state.get("suspension_reason")) in _SUSPENSION_REASONS
                else None
            ),
        }

    def _credentials(self) -> tuple[object, ...]:
        coord = self.coordinator
        entry = coord.config_entry
        assert entry is not None
        return (
            entry.data.get(CONF_COOKIE),
            entry.data.get(CONF_EAUTH),
            entry.data.get(CONF_ACCESS_TOKEN),
            coord.client._cookie,
            coord.client._eauth,
            coord._tokens.cookie,
            coord._tokens.access_token,
            entry.data.get(CONF_SESSION_ID),
            entry.data.get(CONF_EMAIL),
            entry.data.get(CONF_PASSWORD),
            coord._tokens.session_id,
        )

    def _store(self, state: dict[str, object], **updates: object) -> bool:
        coord = self.coordinator
        assert coord.config_entry is not None
        data = dict(coord.config_entry.data)
        data.update(updates)
        current = data.get(STATE_KEY)
        if isinstance(current, dict):
            state = _merge_token_deadlines(
                state,
                next_attempt=current.get("next_attempt"),
                provider_retry_at=current.get("provider_retry_at"),
            )
        data[STATE_KEY] = dict(state)
        return coord._async_update_config_entry_data_internal(
            data, reason="vpp_session_renewal"
        )

    def _extend_cooldown(self, deadline: float, provider_retry_at: float) -> None:
        """Extend the entry's current cooldown without restoring stale auth state."""
        entry = self.coordinator.config_entry
        assert entry is not None
        raw_state = entry.data.get(STATE_KEY)
        state = _merge_token_deadlines(
            raw_state, next_attempt=deadline, provider_retry_at=provider_retry_at
        )
        if state != raw_state:
            self._store(state)

    async def async_prepare(self, hems_retry: HemsRetry | None = None) -> bool:
        """Return usable credentials, making at most one bounded session request."""
        async with self._lock:
            coord = self.coordinator
            if not coord.runtime_active:
                return self._skip("runtime_inactive")
            client = coord.client
            # Preflight must not replace the last actual GS request's diagnostics.
            # A rejected HEMS manager bearer may still look usable to VPP.
            # Never renew from a different session after waiting for the lock.
            if hems_retry is not None:
                if (
                    client.credential_revision != hems_retry.revision
                    or not hems_needs_session_token(client, hems_retry)
                ):
                    return self._skip("credential_snapshot_mismatch")
            elif select_vpp_token(
                client._bearer(),
                client._eauth,
                getattr(client._s, "cookie_jar", None),
                ignored_live_token=client._vpp_ignored_live_token,
            ):
                self._last_check_reason = "usable_token"
                return True
            entry = coord.config_entry
            if entry is None:
                return self._skip("missing_entry")
            snapshot = self._credentials()
            account_credentials = (
                entry.data.get(CONF_EMAIL),
                entry.data.get(CONF_PASSWORD),
            )
            # The entry, live client and coordinator must describe the same snapshot.
            cookie = client._cookie
            access = client._eauth
            if (
                cookie != entry.data.get(CONF_COOKIE, "")
                or cookie != coord._tokens.cookie
                or access != coord._tokens.access_token
                or access
                != (entry.data.get(CONF_EAUTH) or entry.data.get(CONF_ACCESS_TOKEN))
            ):
                return self._skip("credential_snapshot_mismatch")
            binding = _credential_binding(snapshot)
            raw_state = entry.data.get(STATE_KEY)
            state = dict(raw_state) if isinstance(raw_state, dict) else {}
            # Store the private binding under an existing diagnostics redaction key.
            if state.get("auth_identifier") != binding:
                # Credential replacement releases suspension, never the per-entry floor.
                state = {
                    "auth_identifier": binding,
                    "next_attempt": state.get("next_attempt"),
                }
            now = dt_util.utcnow().timestamp()
            deadline = state.get("next_attempt")
            if state.get("suspended") is True:
                return self._skip("suspended")
            if active_retry_deadline(deadline, now):
                return self._skip("cooldown")
            cookies = _cookies(cookie)
            manager = cookies.get(_MANAGER)
            tokens = [
                token
                for token in (
                    manager.value if manager else None,
                    access,
                    entry.data.get(CONF_EAUTH),
                    entry.data.get(CONF_ACCESS_TOKEN),
                )
                if isinstance(token, str) and token
            ]
            identities = {_identity(token) for token in tokens}
            has_session = any(
                cookies.get(name) and cookies[name].value for name in _SESSION_COOKIES
            )
            if not has_session or len(identities) != 1 or None in identities:
                state["suspended"] = True
                state["suspension_reason"] = (
                    "missing_session" if not has_session else "ambiguous_account"
                )
                self._store(state)
                return self._skip(str(state["suspension_reason"]))
            expected = identities.pop()
            assert expected is not None
            state["next_attempt"] = now + COOLDOWN_S
            # Persist consumption before I/O so cancellation and reload cannot
            # turn a single follow-up into repeated requests for the same session.
            if state.get("token_rejection") in _TRANSIENT_REJECTIONS:
                state.update(suspended=True, suspension_reason="token_rejected")
            # Reserve before I/O so reloads cannot defeat the attempt floor.
            if not self._store(state):
                return self._skip("entry_update_rejected")
            self._last_check_reason = "attempted"
            self._last_attempt_utc = dt_util.utcnow().isoformat()
            self._last_http_status = None
            self._result("pending", "request_started")
            jar = aiohttp.CookieJar()
            jar.update_cookies(cookies, response_url=URL(BASE_URL))
            try:
                async with aiohttp.ClientSession(
                    cookie_jar=jar, trust_env=False
                ) as session:
                    async with session.get(
                        SELF_TOKEN_URL,
                        headers={
                            "Accept": "application/json",
                            "Referer": f"{BASE_URL}/",
                        },
                        allow_redirects=False,
                        timeout=aiohttp.ClientTimeout(total=15),
                    ) as response:
                        self._last_http_status = response.status
                        retry_after = response.headers.get("Retry-After")
                        deadline, provider_retry_at = _retry_deadlines(
                            retry_after, dt_util.utcnow().timestamp()
                        )
                        # Backoff belongs to the entry even if credentials changed
                        # in flight or reading the response body fails/cancels.
                        if (
                            provider_retry_at is not None
                            and coord.hass.config_entries.async_get_entry(
                                entry.entry_id
                            )
                            is entry
                            and coord.config_entry is entry
                        ):
                            self._extend_cooldown(deadline, provider_retry_at)
                        state["next_attempt"] = deadline
                        # Validate response cookies before parsing any body, including
                        # malformed JSON or a token issued alongside a revoked session.
                        cookie_header, cookie_map = _serialize_cookie_jar(
                            jar, (SELF_TOKEN_URL,)
                        )
                        session_id = next(
                            (
                                cookie_map[name]
                                for name in _SESSION_COOKIES
                                if cookie_map.get(name)
                            ),
                            None,
                        )
                        returned_manager = cookie_map.get(_MANAGER)
                        if not session_id:
                            state.update(
                                suspended=True, suspension_reason="missing_session"
                            )
                            self._result("failed", "missing_session")
                            payload = None
                        elif (
                            returned_manager is not None
                            and _identity(returned_manager) != expected
                        ):
                            state.update(
                                suspended=True,
                                suspension_reason="token_rejected",
                                token_rejection=_TokenRejection.MANAGER_IDENTITY_MISMATCH.value,
                            )
                            self._result("failed", "token_rejected")
                            payload = None
                        # Never follow even same-origin redirects into login/MFA.
                        elif response.status in (301, 302, 303, 307, 308, 401, 403):
                            state["suspended"] = True
                            self._result(
                                "failed",
                                (
                                    "session_rejected"
                                    if response.status in (401, 403)
                                    else "redirect"
                                ),
                            )
                            state["suspension_reason"] = self._last_reason
                            payload = None
                        elif response.status != 200:
                            self._result("failed", "http_error")
                            payload = None
                        elif response.content_type != "application/json":
                            state["suspended"] = True
                            self._result("failed", "non_json_response")
                            state["suspension_reason"] = self._last_reason
                            payload = None
                        else:
                            self._result("failed", "invalid_payload")
                            payload = await response.json()
                if (
                    not coord.runtime_active
                    or coord.config_entry is not entry
                    or coord.client is not client
                    or (
                        hems_retry is not None
                        and client.credential_revision != hems_retry.revision
                    )
                    or self._credentials() != snapshot
                ):
                    self._result("discarded", "credential_snapshot_changed")
                    return False
                if not isinstance(payload, dict):
                    self._store(state)
                    return False
                replacement = _validate_replacement(payload, expected)
                if isinstance(replacement, _TokenRejection):
                    state["token_rejection"] = replacement.value
                    if replacement not in _TRANSIENT_REJECTIONS:
                        state.update(suspended=True, suspension_reason="token_rejected")
                    self._result("failed", "token_rejected")
                    self._store(state)
                    return False
                token = replacement.token
                # Do not promote the rejected bearer to the entry-wide access
                # token if the session endpoint simply echoes it.
                if hems_retry is not None and hems_retry.rejects(token):
                    self._result("failed", "unchanged_token")
                    self._store(state)
                    return False
                for key in ("suspended", "suspension_reason", "token_rejection"):
                    state.pop(key, None)
                expiry = replacement.expires_at
                updates = {
                    CONF_COOKIE: cookie_header,
                    CONF_EAUTH: token,
                    CONF_ACCESS_TOKEN: token,
                    CONF_SESSION_ID: session_id,
                    CONF_TOKEN_EXPIRES_AT: expiry,
                }
                # Bind persisted backoff to the accepted snapshot for reloads.
                accepted = (
                    cookie_header,
                    token,
                    token,
                    cookie_header,
                    token,
                    cookie_header,
                    token,
                    session_id,
                    *account_credentials,
                    session_id,
                )
                state["auth_identifier"] = _credential_binding(accepted)
                if not self._store(state, **updates):
                    self._result("discarded", "entry_update_rejected")
                    return False
                coord._tokens = AuthTokens(
                    cookie=cookie_header,
                    access_token=token,
                    session_id=session_id,
                    token_expires_at=expiry,
                    raw_cookies=cookie_map,
                )
                client.update_credentials(eauth=token, cookie=cookie_header)
                self._result("succeeded", "renewed")
                return True
            except asyncio.CancelledError:
                self._result("cancelled", "request_cancelled")
                raise
            except (aiohttp.ClientError, TimeoutError, ValueError):
                self._result("failed", "request_error")
                # No exception text, response bodies or credentials enter diagnostics.
                if (
                    coord.runtime_active
                    and coord.config_entry is entry
                    and coord.client is client
                    and self._credentials() == snapshot
                ):
                    self._store(state)
                return False
