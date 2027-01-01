"""Installer PEL forms; never replay a configuration mutation."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from html.parser import HTMLParser
import json
import logging
import re
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlencode, urljoin

import aiohttp

from ..cloud_retry import retry_after_delay, retry_after_seconds
from ..const import BASE_URL
from ..device_types import member_is_retired
from .common import (
    authorize_write_headers,
    _timed_enlighten_read_request_guard,
    check_enlighten_read_admission,
    check_guarded_read_response,
    guarded_read_allows_reauth,
    guarded_write_trace,
    observe_read_response,
    runtime_read_scope,
)
from .errors import (
    ActivationSessionExpired,
    OptionalEndpointUnavailable,
    Unauthorized,
    make_response_error,
)
from .request_surface import (
    _probe_html_login,
    _single_attempt_middleware,
    is_login_redirect,
)

if TYPE_CHECKING:
    from ..api import EnphaseEVClient


_LOGGER = logging.getLogger(__name__)
_RETRY_RESPONSE_STATUSES = (429, *range(500, 600))

authorize_export_limit_headers = authorize_write_headers
export_limit_write_trace = guarded_write_trace


class InvalidExportLimitForm(ValueError):
    """The response cannot safely be submitted as a PEL form."""


class _FormParser(HTMLParser):
    """Collect successful controls without flattening repeated field names."""

    _FOREIGN_ROOTS = frozenset({"math", "svg"})
    _FORM_ASSOCIATED_TAGS = frozenset(
        {"button", "fieldset", "input", "object", "output", "select", "textarea"}
    )

    def __init__(self, action: str) -> None:
        super().__init__(scripting=True)
        self.action = action
        self.matches = 0
        self.inside = False
        self.fields: list[tuple[str, str]] = []
        self.radio_fields: dict[str, tuple[str, str]] = {}
        self.textarea: str | None = None
        self.text = ""
        self.select: str | None = None
        self.multiple = False
        self.options: list[tuple[str, bool, bool]] = []
        self.option: dict[str, str | None] | None = None
        self.invalid = False
        self._form_open = False
        self.form_id: str | None = None
        self.explicit_owners: set[str] = set()
        self._inactive_elements: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "template" or tag in self._FOREIGN_ROOTS:
            self._inactive_elements.append(tag)
        if "template" in self._inactive_elements:
            return
        attr = dict(attrs)
        if tag in self._FORM_ASSOCIATED_TAGS and (owner := attr.get("form")):
            self.explicit_owners.add(owner)
        if self._inactive_elements:
            if self.inside:
                # Foreign content can re-enter HTML and introduce successful controls.
                self.invalid |= tag == "form" or tag in self._FORM_ASSOCIATED_TAGS
            return
        if tag == "select" and not self.inside:
            self._inactive_elements.append(tag)
            return
        if tag == "form":
            try:
                matches = urljoin(BASE_URL, attr.get("action") or "") == self.action
            except ValueError as err:
                raise InvalidExportLimitForm("Export Limit form unavailable") from err
            if self._form_open:
                self.invalid |= self.inside or matches
                return
            self._form_open = True
            self.inside = matches
            if self.inside:
                self.matches += 1
                self.form_id = attr.get("id")
            return
        if not self.inside:
            return
        # Explicit form ownership can override the enclosing form. Do not guess.
        self.invalid |= "form" in attr
        if tag == "fieldset":
            # Disabled fieldset/legend exceptions are not part of the verified form.
            self.invalid |= "disabled" in attr
        disabled = "disabled" in attr
        name = attr.get("name")
        if tag == "input" and name:
            kind = (attr.get("type") or "text").lower()
            if kind == "radio" and "checked" in attr:
                # HTML radio groups select the last checked control, including
                # disabled controls (which are then omitted from submission).
                previous = self.radio_fields.pop(name, None)
                if previous is not None:
                    self.fields = [
                        field for field in self.fields if field is not previous
                    ]
            if disabled:
                return
            if kind in {"submit", "button", "reset", "image"}:
                return
            if kind in {"checkbox", "radio"} and "checked" not in attr:
                return
            if kind in {"password", "file"}:
                self.invalid = True
                return
            field = (
                name,
                (
                    (attr.get("value") or "")
                    if "value" in attr
                    else ("on" if kind in {"checkbox", "radio"} else "")
                ),
            )
            self.fields.append(field)
            if kind == "radio":
                self.radio_fields[name] = field
        elif tag == "textarea" and name and not disabled:
            self.textarea, self.text = name, ""
        elif tag == "select" and name and not disabled:
            self.select, self.multiple, self.options = name, "multiple" in attr, []
        elif tag == "option" and self.select:
            self.handle_endtag("option")
            self.option, self.text = attr, ""
        elif tag == "optgroup" and disabled:
            self.invalid = True

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # In HTML the trailing slash does not close non-void HTML elements.
        if tag in self._FOREIGN_ROOTS:
            return
        self.handle_starttag(tag, attrs)
        if tag in self.RCDATA_CONTENT_ELEMENTS:
            self.set_cdata_mode(tag, escapable=True)
        elif tag in self.CDATA_CONTENT_ELEMENTS or tag in {"noscript", "plaintext"}:
            self.set_cdata_mode(tag)

    def handle_data(self, data: str) -> None:
        if not self._inactive_elements and (
            self.textarea is not None or self.option is not None
        ):
            self.text += data

    def handle_endtag(self, tag: str) -> None:
        if self._inactive_elements:
            if tag == self._inactive_elements[-1]:
                self._inactive_elements.pop()
            return
        if tag == "form":
            self.invalid |= self.textarea is not None or self.select is not None
            self._form_open = False
            self.inside = False
        elif tag == "textarea" and self.textarea is not None:
            self.fields.append((self.textarea, self.text))
            self.textarea = None
        elif tag == "option" and self.option is not None:
            value = self.option.get("value")
            self.options.append(
                (
                    value if value is not None else self.text,
                    "selected" in self.option,
                    "disabled" in self.option,
                )
            )
            self.option = None
        elif tag == "select" and self.select is not None:
            self.handle_endtag("option")
            selected = [item for item in self.options if item[1]]
            if not self.multiple:
                selected = (
                    selected[-1:] or [item for item in self.options if not item[2]][:1]
                )
            self.fields.extend(
                (self.select, value) for value, _, disabled in selected if not disabled
            )
            self.select = None


def _required_fields(fields: list[tuple[str, str]]) -> dict[str, str]:
    """Require one unambiguous successful control for each verified PEL input."""
    required = ["authenticity_token"] + [
        f"info_pel_settings_info[{name}]"
        for name in (
            "enable_dynamic_limiting",
            "export_limit",
            "reference_value",
            "free_limit_value",
            "slew_rate",
        )
    ]
    result = {}
    for name in required:
        values = [value for key, value in fields if key == name]
        if len(values) != 1 or not values[0].strip():
            raise InvalidExportLimitForm("Export Limit form unavailable")
        result[name] = values[0]
    return result


def form_matches_configuration(
    fields: list[tuple[str, str]],
    *,
    enabled: bool,
    watts: float,
    slew: float,
    export_target: bool = True,
    reference: float = 3,
    allow_zero_slew: bool = False,
) -> bool:
    """Block a stale or unsupported live form before recording a write intent."""
    values = _required_fields(fields)
    prefix = "info_pel_settings_info"
    try:
        return (
            values[f"{prefix}[enable_dynamic_limiting]"]
            in ({"false"} if enabled else {"false", "disable_settings"})
            and values[f"{prefix}[export_limit]"]
            == ("true" if export_target else "false")
            and float(values[f"{prefix}[reference_value]"]) == reference
            and float(values[f"{prefix}[free_limit_value]"]) == watts
            and (
                float(values[f"{prefix}[slew_rate]"]) == slew
                or (allow_zero_slew and float(values[f"{prefix}[slew_rate]"]) == 0)
            )
        )
    except ValueError:
        return False


def parse_form(html: str, site_id: str) -> list[tuple[str, str]]:
    """Validate the intended same-origin form and its live authenticity token."""
    parser = _FormParser(f"{BASE_URL}/site_pel_settings/{site_id}")
    parser.feed(html)
    fields = parser.fields
    if (
        parser.matches != 1
        or parser.inside
        or parser.invalid
        or parser.form_id in parser.explicit_owners
    ):
        raise InvalidExportLimitForm("Export Limit form unavailable")
    _required_fields(fields)
    return fields


# A readback can cross several endpoints. Keep its current stage task-local
# without carrying request URLs, headers or response data into diagnostics.
export_limit_read_stage: ContextVar[str | None] = ContextVar(
    "export_limit_read_stage", default=None
)


def _mark_stage(stage: str) -> None:
    if export_limit_read_stage.get() is not None:
        export_limit_read_stage.set(stage)


type ExportLimitRead = Literal["inventory", "settings", "form"]


@contextmanager
def export_limit_read_scope(
    is_active: Callable[[], bool], source: ExportLimitRead
) -> Iterator[None]:
    """Retain provider deadlines even when a reload discards the response."""
    throttled: aiohttp.ClientResponseError | None = None

    async def observe_headers(response: aiohttp.ClientResponse) -> None:
        nonlocal throttled
        if not retry_after_seconds(response.headers.get("Retry-After")):
            return
        throttled = make_response_error(response, None)
        # The form and settings clients classify auth failures themselves.
        # The form also checks successful HTML responses for login pages.
        if source != "inventory" and (
            response.status >= 400 or (source == "form" and response.status < 300)
        ):
            return
        # Stop redirects and dashboard fallback before another request is sent.
        try:
            # Keep the deadline here until we are outside dashboard fallback.
            # A raw 403 raised by the transport on timeout permits a second GET.
            if (
                response.status == 401
                or is_login_redirect(
                    response.status, response.headers.get("Location"), str(response.url)
                )
                or (
                    (200 <= response.status < 300 or response.status == 403)
                    and await _probe_html_login(response)
                )
            ):
                raise ActivationSessionExpired(
                    "Gateway session rejected"
                ) from throttled
        finally:
            response.close()
        if response.status in (403, 404):
            raise OptionalEndpointUnavailable("Gateway lookup deferred") from throttled
        raise throttled

    try:
        with runtime_read_scope(is_active), observe_read_response(observe_headers):
            yield
    except (asyncio.CancelledError, TimeoutError) as err:
        if throttled is not None:
            raise err from throttled
        raise


@dataclass(frozen=True)
class SiteLimit:
    """Site-level absolute watts, scoped to the only listed gateway."""

    serial: str
    enabled: bool
    export: bool
    watts: float
    slew: float

    def same_limit(self, other: SiteLimit) -> bool:
        """Compare enabled state and active watts independently of slew."""
        return self.enabled == other.enabled and (
            not self.enabled or self.watts == other.watts
        )

    def same_active_settings(self, other: SiteLimit) -> bool:
        """Only an enabled limit has an active rate to compare."""
        return self.same_limit(other) and (not self.enabled or self.slew == other.slew)

    def agrees_with_cloud(self, cloud: SiteLimit) -> bool:
        """A zero cloud rate is a placeholder, a positive one must match."""
        return self.same_limit(cloud) and (
            not self.enabled or cloud.slew in (0, self.slew)
        )

    def matches_target(self, watts: int | None, slew: float) -> bool:
        """Disabled settings have no active wattage or rate."""
        if watts is None:
            return not self.enabled
        return self.enabled and self.watts == watts and self.slew == slew


def parse_site_limit(payload: Any) -> SiteLimit:
    """Keep compliance PEL flags separate from the actual site limit."""
    try:
        settings = payload["pel_settings_config"]["data"]
        (gateway,) = payload["site_pel_settings_config"]["data"]["gateway_settings"]
        serial = gateway["envoy_serial_num"]
        if not isinstance(serial, str) or not serial.strip() or payload.get("errors"):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise OptionalEndpointUnavailable("Invalid site export settings") from None
    return parse_limit_data(serial, settings)


def parse_limit_data(serial: str, settings: Any) -> SiteLimit:
    """Validate absolute export settings shared by Activation and gateway DPEL."""
    try:
        enabled = settings["enable"]
        if enabled is False and len(settings) == 1:
            # The inactive v5 response omits every target field. Require the
            # matching inactive installer form defaults before a future write.
            return SiteLimit(serial, False, False, 0.0, 0.0)
        export = settings["export_limit"]
        dynamic = settings["enable_dynamic_limiting"]
        watts = settings["limit_value_W"]
        slew = settings["slew_rate"]
        if (
            type(enabled) is not bool
            or type(export) is not bool
            or dynamic is not False
            or (enabled and not export)
            or type(watts) not in (float, int)
            or not 0 <= watts <= 100000
            or not float(watts).is_integer()
            or type(slew) not in (float, int)
            or not 0 <= slew < float("inf")
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise OptionalEndpointUnavailable("Invalid site export settings") from None
    return SiteLimit(serial, enabled, export, float(watts), float(slew))


_ACTIVATION_API = "https://api.enphaseenergy.com"
_OAUTH_PATH = "/api/v4/oauth2_token"


async def _read_activation_json(
    client: EnphaseEVClient, path: str, stage: str
) -> object:
    """Exchange only the Manager credential on the fixed Activation origin."""
    refresh = False
    while True:
        _mark_stage("activation auth")
        if (
            not await client.async_prepare_activation_auth(
                force=refresh, propagate_transient=True
            )
            or not client._activation_token
        ):
            raise OptionalEndpointUnavailable("Activation session unavailable")
        manager = client._activation_token
        try:
            return await _fetch_activation_json(client, manager, path, stage)
        except aiohttp.ClientResponseError as err:
            if err.status != 401 or retry_after_delay(err):
                raise
            # A concurrent read may already have replaced the rejected token.
            if client._activation_token == manager:
                client._clear_activation_auth_context()
            if refresh or not guarded_read_allows_reauth():
                raise ActivationSessionExpired("Activation session expired") from err
            refresh = True


async def _fetch_activation_json(
    client: EnphaseEVClient, manager: str, path: str, stage: str
) -> object:
    """Exchange one Manager token and read the site without replaying writes."""
    headers = {
        "Origin": BASE_URL,
        "Referer": BASE_URL + "/",
        "Accept": "application/json",
    }

    async def fetch(path: str, auth: dict[str, str]) -> str:
        check_enlighten_read_admission()
        async with client._request_session(cookie_header_only=True) as session:
            async with session.get(
                _ACTIVATION_API + path,
                headers={**headers, **auth},
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=client._timeout),
            ) as response:
                await check_guarded_read_response(response)
                if response.status != 200 or retry_after_seconds(
                    response.headers.get("Retry-After")
                ):
                    raise make_response_error(response, None)
                try:
                    return str(await response.text(encoding="utf-8"))
                except UnicodeError:
                    raise OptionalEndpointUnavailable(
                        "Invalid Activation response"
                    ) from None

    _mark_stage("oauth")
    token = (
        await fetch(_OAUTH_PATH, {"Authorization": manager, "enlm-token": manager})
    ).strip()
    if not re.fullmatch(r"[\w-]+\.[\w-]+\.[\w-]+", token, re.ASCII):
        raise OptionalEndpointUnavailable("Invalid Activation session")
    _mark_stage(stage)
    body = await fetch(
        path,
        {"Authorization": f"Bearer {token}"},
    )
    try:
        return json.loads(body)
    except ValueError:
        raise OptionalEndpointUnavailable("Invalid Activation response") from None


def _gateway_status_path(site: str) -> str:
    """Use the same Activation inventory query for both gateway reads."""
    return (
        f"/api/gateway/v4/systems/{site}/status"
        "?exclude=integrator_gateways,arrays,battery_arrays,enstore_orders&locale=en"
    )


def gateway_status_urls(client: EnphaseEVClient) -> tuple[str, str]:
    """Observe retry deadlines for both the exchange and the status read."""
    return _ACTIVATION_API + _OAUTH_PATH, _ACTIVATION_API + _gateway_status_path(
        str(client._site)
    )


async def read_gateway_status_payload(client: EnphaseEVClient, stage: str) -> object:
    """Fetch OAuth status before projecting the consumer-specific fields."""
    return await _read_activation_json(
        client, _gateway_status_path(str(client._site)), stage
    )


async def read_gateway_status(client: EnphaseEVClient) -> dict[str, object]:
    """Expose only verified identity to Export Limit."""
    payload = await read_gateway_status_payload(client, "gateway identity")
    return parse_gateway_status(payload, str(client._site))


def _inactive_gateway(record: dict[str, Any]) -> bool:
    """Reject conflicting lifecycle signals on either Activation record."""
    return (
        member_is_retired(record)
        or record.get("retired", False) is not False
        or record.get("is_retired", False) is not False
        or record.get("active", True) is not True
    )


def parse_gateway_status(payload: Any, site_id: str) -> dict[str, object]:
    """Keep the Export Limit identity contract independent of profile display."""
    gateway = verified_gateway_row(payload, site_id)
    return {
        "envoys": [
            {"id": gateway["envoy_id"], "serial_number": gateway["serial_number"]}
        ]
    }


def matches_activation_site(payload: dict[str, Any], site_id: str) -> bool:
    """Reject any supplied site identifier that contradicts the request."""
    return all(
        str(payload.get(key, site_id)) == site_id for key in ("site_id", "system_id")
    )


def verified_gateway_row(payload: Any, site_id: str) -> dict[str, Any]:
    """Require consistent inventory, provisioning and status before using the ID."""
    try:
        envoys = payload["envoys"]
        provisioned = payload["provisioned_envoys"]
        if not isinstance(envoys, list) or not isinstance(provisioned, list):
            raise ValueError
        (gateway,) = envoys
        (registration,) = provisioned
        if not isinstance(gateway, dict) or not isinstance(registration, dict):
            raise ValueError
        serial = gateway["serial_number"]
        gateway_id = gateway["envoy_id"]
        if (
            payload.get("errors")
            or not matches_activation_site(payload, site_id)
            or gateway["status"] != "normal"
            or _inactive_gateway(gateway)
            or _inactive_gateway(registration)
            or str(registration.get("envoy_id", gateway_id)) != str(gateway_id)
            or not isinstance(serial, str)
            or not serial.strip()
            or any(
                record[key] != serial
                for record in (gateway, registration)
                for key in (
                    "serial_num",
                    "serialNum",
                    "serial_number",
                    "serialNumber",
                    "envoy_serial_num",
                    "envoy_serial_number",
                    "envoySerialNum",
                    "envoySerialNumber",
                )
                if key in record
            )
            or payload["envoy_serial_numbers"] != [serial]
            or registration["envoy_serial_number"] != serial
            or type(gateway_id) not in (int, str)
            or not re.fullmatch(r"[1-9][0-9]{0,19}", str(gateway_id))
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise OptionalEndpointUnavailable("Unverified Activation gateway") from None
    return gateway


async def read_settings(client: EnphaseEVClient) -> SiteLimit:
    """Read the absolute limit and gateway serial from Activation v5."""
    return parse_site_limit(
        await _read_activation_json(
            client,
            f"/api/v5/systems/{client._site}/system_config"
            "?include=pel_settings_config,site_pel_settings_config",
            "site_config",
        )
    )


async def read_summary(client: EnphaseEVClient) -> object:
    """Read the portal's site-level PEL summary for diagnostics."""
    return await client._json(
        "GET",
        f"{BASE_URL}/app-api/{client._site}/get_pel_details",
        headers={
            "Authorization": None,
            "e-auth-token": None,
            "X-CSRF-Token": None,
            "X-Requested-With": None,
        },
        allow_redirects=False,
        allow_reauth=False,
        use_cookie_header_only=True,
        mark_payload_success=False,
        log_invalid_payload=False,
        sensitive_response=True,
    )


async def read_form(client: EnphaseEVClient) -> list[tuple[str, str]]:
    """Fetch a fresh form, without following login redirects."""
    try:
        response = await client._text_response(
            "GET",
            f"{BASE_URL}/site_pel_settings/{client._site}/edit?settings_view=true",
            headers={
                "Accept": "text/html,application/xhtml+xml",
                "X-Requested-With": None,
            },
            allow_redirects=False,
            use_cookie_header_only=True,
            mark_payload_success=False,
            check_forbidden_login=True,
            reject_statuses_from_headers=_RETRY_RESPONSE_STATUSES,
            raise_on_retry_after=True,
        )
    except Unauthorized as err:
        raise ActivationSessionExpired("PEL session rejected") from err

    if is_login_redirect(response.status, response.location, BASE_URL):
        raise ActivationSessionExpired("PEL form redirected to login")
    if response.status != 200:
        raise InvalidExportLimitForm("Export Limit form unavailable")
    return parse_form(response.text, str(client._site))


async def write_settings(
    client: EnphaseEVClient,
    fields: list[tuple[str, str]],
    watts: int | None,
    slew_rate: float,
    *,
    before_write: Callable[[], None] | None = None,
) -> bool:
    """Submit once; only subsequent settings readback establishes success."""
    _required_fields(fields)
    # Match the native installer submission. Never try a second transport
    # after dispatch, even if the portal returns an unexpected redirect.
    action = f"{BASE_URL}/site_pel_settings/{client._site}"
    overrides = {
        "_method": "put",
        "commit": "Save",
        "info_pel_settings_info[enable_dynamic_limiting]": (
            "disable_settings" if watts is None else "false"
        ),
        "info_pel_settings_info[slew_rate]": str(slew_rate).removesuffix(".0"),
    }
    if watts is not None:
        overrides.update(
            {
                "info_pel_settings_info[export_limit]": "true",
                "info_pel_settings_info[reference_value]": "3",
                "info_pel_settings_info[free_limit_value]": str(watts),
            }
        )
    body = [(k, v) for k, v in fields if k not in overrides]
    body.extend(overrides.items())
    request_options: dict[str, Any] = (
        {"trace_request_ctx": before_write} if before_write is not None else {}
    )
    try:
        response = await client._text_response(
            "POST",
            action,
            data=urlencode(body),
            headers={
                "Accept": "text/html,application/xhtml+xml",
                "Origin": BASE_URL,
                "Referer": f"{action}/edit?settings_view=true",
                "e-auth-token": None,
                "X-CSRF-Token": None,
                "X-Requested-With": None,
                "Content-Type": "application/x-www-form-urlencoded",
            },
            allow_redirects=False,
            allow_reauth=False,
            allow_replay=False,
            check_forbidden_login=True,
            reject_statuses_from_headers=range(400, 600),
            raise_on_retry_after=True,
            use_cookie_header_only=True,
            mark_payload_success=False,
            **request_options,
        )
    except Unauthorized as err:
        raise ActivationSessionExpired("PEL session rejected") from err

    if is_login_redirect(response.status, response.location, BASE_URL):
        raise ActivationSessionExpired("PEL form redirected to login")
    # Enlighten shows "sent to Gateway" on this redirect. It does not mean
    # the task completed. Never log the location, which can contain secrets.
    sent = f"/systems/{client._site}/details?dpelSaved=true"
    acknowledged = response.status in (302, 303) and response.location in (
        sent,
        f"{BASE_URL}{sent}",
    )
    _LOGGER.debug(
        "Export Limit form returned HTTP %s (gateway task acknowledged: %s, "
        "redirect to not-found page: %s); awaiting readback",
        response.status,
        acknowledged,
        response.location in ("/public/not_found", f"{BASE_URL}/public/not_found"),
    )
    return acknowledged


async def read_gateway_document(response: aiohttp.ClientResponse) -> bytes:
    """Cap the decompressed gateway or owner response before parsing XML or JSON."""
    body = bytearray()
    async for chunk in response.content.iter_chunked(8192):
        body.extend(chunk)
        if len(body) > 65536:
            raise ValueError("Oversized gateway document")
    return bytes(body)


class OwnerAccessDenied(ValueError):
    """The issuer refused to provide a gateway credential."""


async def gateway_owner_body(
    client: EnphaseEVClient,
    serial: str,
    require_current: Callable[[], None],
    on_headers: Callable[[int, float], None],
) -> bytes:
    """Keep Enlighten credentials on the fixed owner-token origin."""
    if not client._cookie:
        raise ValueError
    url = BASE_URL + "/entrez-auth-token"
    async with (
        _timed_enlighten_read_request_guard("GET", url),
        client.gateway_session(guarded=True) as session,
    ):
        check_enlighten_read_admission()
        require_current()
        async with session.get(
            url,
            params={"serial_num": serial},
            trace_request_ctx=require_current,
            middlewares=(_single_attempt_middleware(),),
            headers={
                "Accept": "application/json",
                "X-Requested-With": client._h["X-Requested-With"],
                "User-Agent": client._h["User-Agent"],
                "Cookie": client._cookie,
            },
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=client._timeout),
        ) as response:
            on_headers(
                response.status,
                retry_after_seconds(response.headers.get("Retry-After")) or 0,
            )
            if response.status in (408, 429) or 500 <= response.status < 600:
                raise ConnectionError
            if response.status != 200:
                raise OwnerAccessDenied
            return await read_gateway_document(response)
