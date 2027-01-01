"""Refresh Enlighten tokens from stored credentials with cooldown safeguards."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass, fields
from datetime import datetime, timedelta, timezone as _tz
from enum import Enum, auto

from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .api import (
    EnlightenAuthInvalidCredentials,
    EnlightenAuthMFARequired,
    EnlightenAuthTooManySessions,
    EnlightenAuthUnavailable,
    async_authenticate,
)
from .api_client.transport import token_retry_policy
from .api_client.vpp_auth import _expiry_state, strict_account_identity
from .api_models import AuthTokens
from .auth_refresh_protocol import AuthRefreshHost
from .auth_refresh_state import AuthRefreshSnapshot, AuthRefreshState
from .const import (
    AUTH_BLOCKED_COOLDOWN_S,
    AUTH_REFRESH_MANUAL_RETRY_COOLDOWN_S,
    AUTH_REFRESH_REJECTED_COOLDOWN_S,
    AUTH_REFRESH_REJECTED_SUSPEND_THRESHOLD,
    AUTH_REFRESH_SUSPENDED_COOLDOWN_S,
    AUTH_REFRESH_SUCCESS_REUSE_WINDOW_S,
)
from .log_redaction import redact_text

_LOGGER = logging.getLogger(__name__)
_TOKEN_RETRY_DELAY_S = 300


@dataclass(frozen=True, slots=True)
class ManualAuthRefreshResult:
    """Result of a user-requested stored-credential auth refresh."""

    success: bool
    reason: str | None = None
    retry_after_seconds: int | None = None
    performed_refresh: bool = False


_MANUAL_REFRESH_FAILED = ManualAuthRefreshResult(success=False, reason="reauth_failed")


class _TokenRetry(Enum):
    COOLDOWN_ONLY = auto()
    PENDING = auto()
    CONSUMED = auto()


class AuthRefreshRuntime:
    """Stored-credential Enlighten token refresh with coalescing and cooldown."""

    def __init__(self, coordinator: AuthRefreshHost) -> None:
        self.coordinator = coordinator
        self.state = AuthRefreshState()
        # Preserve supported early construction/legacy field writes while making
        # the runtime the sole state owner after attachment.
        for state_field in fields(self.state):
            if state_field.name in coordinator.__dict__:
                setattr(
                    self.state,
                    state_field.name,
                    coordinator.__dict__.pop(state_field.name),
                )
        coordinator.__dict__["auth_state"] = self.state
        self._task_lock = asyncio.Lock()
        self._cancel_token_retry: Callable[[], None] | None = None
        self._token_retry_until_mono = 0.0
        self._token_retry_deadline_utc: datetime | None = None
        self._token_retry = _TokenRetry.COOLDOWN_ONLY

    @property
    def snapshot(self) -> AuthRefreshSnapshot:
        """Return recovery metadata used by aggregate publication equality."""

        state = self.state
        return AuthRefreshSnapshot(
            attempt_count=state._auth_refresh_attempt_count,
            success_count=state._auth_refresh_success_count,
            failure_count=state._auth_refresh_failure_count,
            rejected_count=state._auth_refresh_rejected_count,
            failure_reason=state._auth_refresh_last_failure_reason,
            blocked_until=state._auth_blocked_until_utc,
            block_reason=state._auth_block_reason,
            suspended_until=state._auth_refresh_suspended_until_utc,
        )

    async def attempt_auto_refresh(self) -> bool:
        """Attempt to refresh authentication using stored credentials."""

        coord = self.coordinator
        if not self.stored_credentials_available():
            return False

        if coord._auth_block_active():
            return False

        if coord._auth_refresh_suspended_active():
            return False

        if self.auth_refresh_recent_success_active():
            return True

        if self._automatic_login_cooling_down():
            return False

        task = self.state._auth_refresh_task
        if task is not None and not task.done():
            # Concurrent 401 handlers share the same refresh attempt so Enphase
            # does not see a burst of password logins.
            return await asyncio.shield(task)

        async with self._task_lock:
            if not coord.runtime_active or coord._auth_refresh_suspended_active():
                return False

            if self._automatic_login_cooling_down():
                return False

            if self.auth_refresh_recent_success_active():
                return True

            task = self.state._auth_refresh_task
            if task is None or task.done():
                task = asyncio.create_task(
                    self.async_run_auto_refresh(),
                    name="enphase_ev_auth_refresh",
                )
                self.state._auth_refresh_task = task
                task.add_done_callback(self.clear_auth_refresh_task)

        return await asyncio.shield(task)

    def stored_credentials_available(self) -> bool:
        """Return True when stored credentials can be used for reauthentication."""

        coord = self.coordinator
        return bool(
            coord._email and coord._remember_password and coord._stored_password
        )

    async def attempt_manual_refresh(self) -> ManualAuthRefreshResult:
        """Run one user-requested stored-credential refresh attempt.

        Manual retries intentionally bypass automatic auth-block and rejection
        cooldown checks, but still require stored credentials and share any
        in-flight auth task.
        """

        if not self.coordinator.runtime_active:
            return _MANUAL_REFRESH_FAILED
        if not self.stored_credentials_available():
            return ManualAuthRefreshResult(
                success=False, reason="stored_credentials_unavailable"
            )

        retry_after = self.manual_refresh_retry_after_seconds()
        if retry_after is not None:
            return ManualAuthRefreshResult(
                success=False,
                reason="manual_retry_cooldown_active",
                retry_after_seconds=retry_after,
            )

        if self._recent_manual_success_reusable():
            return self._reuse_recent_manual_success()

        task = self.state._auth_refresh_task
        if task is not None and not task.done():
            return await self._await_manual_refresh_task(task)

        async with self._task_lock:
            if not self.coordinator.runtime_active:
                return _MANUAL_REFRESH_FAILED
            retry_after = self.manual_refresh_retry_after_seconds()
            if retry_after is not None:
                return ManualAuthRefreshResult(
                    success=False,
                    reason="manual_retry_cooldown_active",
                    retry_after_seconds=retry_after,
                )

            if self._recent_manual_success_reusable():
                return self._reuse_recent_manual_success()

            task = self.state._auth_refresh_task
            if task is None or task.done():
                task = asyncio.create_task(
                    self.async_run_auto_refresh(),
                    name="enphase_ev_auth_refresh",
                )
                self.state._auth_refresh_task = task
                task.add_done_callback(self.clear_auth_refresh_task)

        return await self._await_manual_refresh_task(task)

    def _recent_manual_success_reusable(self) -> bool:
        """Return True when recent success can satisfy a manual retry safely."""

        coord = self.coordinator
        if not self.auth_refresh_recent_success_active():
            return False
        return not (
            coord._auth_block_active()
            or coord._auth_refresh_suspended_active()
            or coord._hems_auth_circuit_active()
            or coord.has_unresolved_hems_failure
        )

    def _reuse_recent_manual_success(self) -> ManualAuthRefreshResult:
        """Apply manual-success cleanup when a recent refresh is still valid."""

        coord = self.coordinator
        self.state._auth_refresh_manual_retry_until = None
        coord._clear_auth_block(persist=True)
        coord._clear_auth_refresh_suspension(persist=True)
        coord._clear_hems_auth_circuit(persist=True, reset_failure_count=True)
        return ManualAuthRefreshResult(success=True, performed_refresh=False)

    def manual_refresh_retry_active(self) -> bool:
        """Return True while a failed manual retry is cooling down."""

        return self.manual_refresh_retry_after_seconds() is not None

    def manual_refresh_retry_after_seconds(self) -> int | None:
        """Return remaining seconds for a failed manual retry cooldown."""

        cooldown_until = self.state._auth_refresh_manual_retry_until
        if not isinstance(cooldown_until, (int, float)):
            return None
        remaining = float(cooldown_until) - time.monotonic()
        if remaining > 0:
            return max(1, math.ceil(remaining))
        self.state._auth_refresh_manual_retry_until = None
        return None

    async def _await_manual_refresh_task(
        self, task: asyncio.Task[bool]
    ) -> ManualAuthRefreshResult:
        """Await a manual refresh task and throttle only failed manual attempts."""

        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            waiter = asyncio.current_task()
            assert waiter is not None
            if waiter.cancelling() or self.coordinator.runtime_active:
                raise
            return _MANUAL_REFRESH_FAILED
        if not self.coordinator.runtime_active:
            return _MANUAL_REFRESH_FAILED
        if result:
            self.state._auth_refresh_manual_retry_until = None
            return ManualAuthRefreshResult(success=True, performed_refresh=True)
        else:
            self.state._auth_refresh_manual_retry_until = (
                time.monotonic() + AUTH_REFRESH_MANUAL_RETRY_COOLDOWN_S
            )
            return _MANUAL_REFRESH_FAILED

    def _automatic_login_cooling_down(self) -> bool:
        return self.auth_refresh_rejected_active() or self.token_retry_remaining() > 0

    def token_retry_remaining(self) -> float:
        """Return the automatic login cooldown after a partial refresh."""

        return max(0.0, self._token_retry_until_mono - time.monotonic())

    def token_retry_state(self) -> dict[str, object] | None:
        """Preserve the deadline and one-shot retry budget across setup attempts."""

        if self._token_retry_deadline_utc is None:
            return None
        return {
            "until": self._token_retry_deadline_utc.isoformat(),
            "pending": self._token_retry is _TokenRetry.PENDING,
            "requires_access": self._token_retry is not _TokenRetry.COOLDOWN_ONLY,
        }

    def restore_token_retry(self, deadline: datetime, saved: dict[str, object]) -> None:
        """Older entries only recorded retries for lost access tokens."""
        if saved.get("requires_access") is False:
            mode = _TokenRetry.COOLDOWN_ONLY
        elif saved.get("pending") is True:
            mode = _TokenRetry.PENDING
        else:
            mode = _TokenRetry.CONSUMED
        self._set_token_retry(deadline, mode)

    def _set_token_retry(self, deadline: datetime, mode: _TokenRetry) -> None:
        self._clear_token_retry()
        delay = max(
            0.0,
            min(_TOKEN_RETRY_DELAY_S, (deadline - dt_util.utcnow()).total_seconds()),
        )
        self._token_retry_deadline_utc = deadline
        self._token_retry_until_mono = time.monotonic() + delay
        self._token_retry = mode
        if mode is _TokenRetry.PENDING:
            self._cancel_token_retry = async_call_later(
                self.coordinator.hass, delay, self._retry_missing_token
            )

    def _clear_token_retry(self) -> None:
        if self._cancel_token_retry is not None:
            self._cancel_token_retry()
            self._cancel_token_retry = None
        self._token_retry_until_mono = 0.0
        self._token_retry_deadline_utc = None
        self._token_retry = _TokenRetry.COOLDOWN_ONLY

    async def _retry_missing_token(self, _now: datetime) -> None:
        self._cancel_token_retry = None
        self._token_retry_until_mono = 0.0
        self._token_retry = _TokenRetry.CONSUMED
        await self.attempt_auto_refresh()

    def cancel_pending_refresh(self) -> asyncio.Task[bool] | None:
        """Request cancellation once and return any login still unwinding."""

        self._clear_token_retry()
        task = self.state._auth_refresh_task
        if task is None:
            return None
        if task.done():
            self.clear_auth_refresh_task(task)
            return None
        if not task.cancelling():
            task.cancel()
        return task

    def clear_auth_refresh_task(self, task: asyncio.Task[bool]) -> None:
        """Release the supplied login task if it is still current."""

        if self.state._auth_refresh_task is task:
            self.state._auth_refresh_task = None

    def auth_refresh_rejected_active(self) -> bool:
        """Return True while stored-credential refresh is in cooldown."""

        cooldown_until = self.state._auth_refresh_rejected_until
        if not isinstance(cooldown_until, (int, float)):
            return False
        if time.monotonic() < float(cooldown_until):
            return True
        self.state._auth_refresh_rejected_until = None
        self.state._auth_refresh_rejected_ends_utc = None
        return False

    def note_auth_refresh_rejected(self, message: str) -> None:
        """Start a cooldown after stored credentials are rejected."""

        coord = self.coordinator
        self.state._auth_refresh_rejected_count = (
            int(self.state._auth_refresh_rejected_count) + 1
        )
        delay = float(AUTH_REFRESH_REJECTED_COOLDOWN_S)
        self.state._auth_refresh_last_success_mono = None
        if self.state._auth_refresh_rejected_count >= int(
            AUTH_REFRESH_REJECTED_SUSPEND_THRESHOLD
        ):
            # Repeated credential rejections are treated as durable auth
            # failures and suspended longer than transient service errors.
            self.state._auth_refresh_rejected_until = None
            self.state._auth_refresh_rejected_ends_utc = None
            try:
                suspended_until = dt_util.utcnow() + timedelta(
                    seconds=AUTH_REFRESH_SUSPENDED_COOLDOWN_S
                )
            except Exception:
                suspended_until = datetime.now(_tz.utc) + timedelta(
                    seconds=AUTH_REFRESH_SUSPENDED_COOLDOWN_S
                )
            coord._note_auth_refresh_suspended(suspended_until=suspended_until)
            _LOGGER.warning(
                "Stored-credential automatic reauthentication has been suspended after %s consecutive rejections; reauthenticate via the integration options",
                self.state._auth_refresh_rejected_count,
            )
            return
        self.state._auth_refresh_rejected_until = time.monotonic() + delay
        try:
            self.state._auth_refresh_rejected_ends_utc = dt_util.utcnow() + timedelta(
                seconds=delay
            )
        except Exception:
            self.state._auth_refresh_rejected_ends_utc = None
        _LOGGER.warning(message)

    def auth_refresh_recent_success_active(self) -> bool:
        """Return True when a recent successful refresh can satisfy stale 401s."""

        last_success = self.state._auth_refresh_last_success_mono
        if not isinstance(last_success, (int, float)):
            return False
        return (time.monotonic() - float(last_success)) <= float(
            AUTH_REFRESH_SUCCESS_REUSE_WINDOW_S
        )

    def note_login_wall_block(self, *, reason: str) -> None:
        """Persist a long auth block after Enphase starts serving the login wall."""

        coord = self.coordinator
        coord._note_auth_blocked(
            blocked_until=dt_util.utcnow() + timedelta(seconds=AUTH_BLOCKED_COOLDOWN_S),
            reason=reason,
        )

    async def async_run_auto_refresh(self) -> bool:
        """Run one stored-credential refresh attempt for all concurrent waiters."""

        coord = self.coordinator
        if not coord.runtime_active:
            return False
        session = async_get_clientsession(coord.hass)
        self.state._auth_refresh_last_attempt_utc = dt_util.utcnow()
        email = coord._email
        password = coord._stored_password
        if not isinstance(email, str) or not isinstance(password, str):
            return False
        self.state._auth_refresh_attempt_count += 1
        coord._persist_auth_refresh_state()
        self._publish_counters()
        try:
            with token_retry_policy.set(coord):
                tokens, _ = await async_authenticate(session, email, password)
        except Exception as err:  # noqa: BLE001
            if coord.runtime_active:
                self._note_authentication_failure(err)
            return False
        if not coord.runtime_active:
            return False

        # A lost access token permits one automatic retry. A HEMS-only
        # failure shares the cooldown without creating a token requirement.
        lost_access = not tokens.access_token and bool(
            coord._tokens.access_token
            or self._token_retry is not _TokenRetry.COOLDOWN_ONLY
        )
        if lost_access or (
            not tokens.access_token and coord.has_unresolved_hems_failure
        ):
            mode = self._token_retry
            if lost_access and mode is _TokenRetry.COOLDOWN_ONLY:
                mode = _TokenRetry.PENDING
            self._set_token_retry(
                dt_util.utcnow() + timedelta(seconds=_TOKEN_RETRY_DELAY_S), mode
            )
            self.state._auth_refresh_last_success_mono = None
            if tokens.cookie:
                previous = coord._tokens
                now = dt_util.utcnow().timestamp()
                # A transient token endpoint failure can leave a login cookie-only.
                # Carry forward only a live token bound to the very same session.
                if (
                    tokens.cookie == previous.cookie
                    and tokens.session_id == previous.session_id
                    and previous.access_token
                    and (
                        previous.token_expires_at is None
                        or previous.token_expires_at > now
                    )
                    and _expiry_state(previous.access_token, now) == "not_expired"
                    and (identity := strict_account_identity(previous.access_token))
                    and identity
                    == strict_account_identity(coord.client.scheduler_bearer() or "")
                ):
                    tokens.access_token = previous.access_token
                    tokens.token_expires_at = previous.token_expires_at
                coord._tokens = tokens
                coord.client.update_credentials(
                    eauth=tokens.access_token or "", cookie=tokens.cookie
                )
            self._record_failure("token_unavailable", session=tokens)
            _LOGGER.warning(
                "Stored-credential refresh returned no access token. "
                "Pausing automatic login for %s seconds",
                _TOKEN_RETRY_DELAY_S,
            )
            return False

        self._clear_token_retry()
        self.state._auth_refresh_success_count += 1
        self.state._auth_refresh_rejected_until = None
        self.state._auth_refresh_rejected_ends_utc = None
        self.state._auth_refresh_manual_retry_until = None
        coord._clear_auth_refresh_rejection_state()
        self.state._auth_refresh_suspended_until_utc = None
        self.state._auth_refresh_last_success_mono = time.monotonic()
        self.state._auth_refresh_last_success_utc = dt_util.utcnow()
        self.state._auth_refresh_last_failure_reason = None
        coord._clear_auth_block(persist=False)
        coord._clear_hems_auth_circuit(persist=False, reset_failure_count=True)
        coord._tokens = tokens
        coord.client.update_credentials(
            eauth=tokens.access_token or "",
            cookie=tokens.cookie,
        )
        coord._persist_tokens(tokens)
        self._publish_counters()
        return True

    def _note_authentication_failure(self, err: Exception) -> None:
        if isinstance(err, EnlightenAuthInvalidCredentials):
            self._clear_token_retry()
            self._record_failure("invalid_credentials")
            self.note_auth_refresh_rejected(
                "Stored Enlighten credentials were rejected; reauthenticate via the integration options"
            )
        elif isinstance(err, EnlightenAuthMFARequired):
            self._clear_token_retry()
            self._record_failure("mfa_required")
            self.note_auth_refresh_rejected(
                "Enphase account requires multi-factor authentication; complete MFA in the browser and reauthenticate"
            )
        elif isinstance(err, EnlightenAuthTooManySessions):
            self._clear_token_retry()
            self._record_failure("too_many_active_sessions")
            self.note_login_wall_block(reason="too_many_active_sessions")
            _LOGGER.warning(
                "Enphase rejected stored-credential reauthentication because too many account sessions are active; automatic retries are paused for %s seconds",
                int(AUTH_BLOCKED_COOLDOWN_S),
            )
        elif isinstance(err, EnlightenAuthUnavailable):
            self._record_failure("auth_service_unavailable")
            _LOGGER.debug(
                "Auth service unavailable while refreshing tokens; will retry later"
            )
        else:
            self._record_failure(err.__class__.__name__)
            _LOGGER.debug(
                "Unexpected error refreshing Enlighten auth: %s",
                redact_text(err),
            )

    def _record_failure(
        self, reason: str, *, session: AuthTokens | None = None
    ) -> None:
        """Record and publish one completed stored-credential login failure."""

        self.state._auth_refresh_failure_count += 1
        self.state._auth_refresh_last_failure_reason = reason
        self.coordinator._persist_auth_refresh_state(session=session)
        self._publish_counters()

    def _publish_counters(self) -> None:
        """Publish counters once the coordinator has initialized its data."""

        if isinstance(getattr(self.coordinator, "data", None), dict):
            self.coordinator.publish_auth_refresh_update()
