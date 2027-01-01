"""Credential-free discovery and pinned IQ Gateway settings transport."""

from __future__ import annotations
import asyncio
import base64
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
import json
import re
import ssl
from typing import TYPE_CHECKING, Any
from xml.etree import ElementTree

import aiohttp
from cryptography import x509

from ..cloud_retry import retry_after_seconds
from .export_limit_surface import SiteLimit, parse_limit_data, read_gateway_document

if TYPE_CHECKING:
    from ..api import EnphaseEVClient


@dataclass(frozen=True, slots=True)
class GatewayResponse:
    """Keep credentials and raw headers inside the transport."""

    status: int
    retry_after: float | None

    @classmethod
    def from_http(cls, response: aiohttp.ClientResponse) -> GatewayResponse:
        return cls(
            response.status, retry_after_seconds(response.headers.get("Retry-After"))
        )

    @property
    def denied(self) -> bool:
        return self.status in (401, 403)

    @property
    def rejected(self) -> bool:
        return self.denied or self.status in (400, 422, 429)

    @property
    def accepted(self) -> bool:
        return 200 <= self.status < 300


class GatewayResourceMissing(ValueError):
    """The gateway does not expose this resource."""


ResponseHook = Callable[[GatewayResponse], Awaitable[None]]
_HOST = "envoy.local"
_GATEWAY = f"https://{_HOST}"
_SETTINGS_PATH = "/ivp/ss/dpel"
_SETTINGS_FILE = "site_settings"
_WRITABLE_VERSION = "00.01.01"


@dataclass(frozen=True, slots=True)
class OwnerCredential:
    token: str = field(default="", repr=False)
    serial: str = field(default="", repr=False)
    expires: int = 0

    @property
    def usable(self) -> bool:
        return self.expires > time.time() + 60


def parse_owner_token(raw: bytes, serial: str) -> OwnerCredential:
    """Check binding and freshness. The pinned gateway authenticates the JWT."""
    token = json.loads(raw)["token"]
    if not re.fullmatch(r"[\w-]+\.[\w-]+\.[\w-]+", token, re.ASCII):
        raise ValueError
    header_raw, claims_raw, signature = (
        base64.urlsafe_b64decode(segment + "===") for segment in token.split(".")
    )
    header = json.loads(header_raw)
    algorithm = header.get("alg") if isinstance(header, dict) else None
    if algorithm != "ES256" or len(signature) != 64:
        raise ValueError
    claims = json.loads(claims_raw)
    expiry = claims["exp"]
    if (
        claims["iss"] != "Entrez"
        or claims["aud"] != serial
        or claims["enphaseUser"] != "owner"
        or type(expiry) is not int
        or expiry >= datetime.max.replace(tzinfo=UTC).timestamp()
    ):
        raise ValueError
    credential = OwnerCredential(token, serial, expiry)
    if not credential.usable:
        raise ValueError
    return credential


@dataclass(frozen=True, slots=True)
class GatewayCandidate:
    """Credential-free first contact for automatic pairing."""

    serial: str
    fingerprint: str


def _candidate(der: bytes) -> GatewayCandidate:
    certificate = x509.load_der_x509_certificate(der)
    (name,) = certificate.subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)
    match = re.fullmatch(
        r"([0-9]{12})\.[\w-]+\._mDevice\.enphaseenergy\.com", str(name.value), re.ASCII
    )
    if (
        not match
        or not certificate.not_valid_before_utc
        <= datetime.now(UTC)
        <= certificate.not_valid_after_utc
    ):
        raise ValueError("Invalid gateway certificate")
    return GatewayCandidate(match[1], sha256(der).hexdigest())


async def discover_gateway(
    on_response: ResponseHook, client: EnphaseEVClient
) -> GatewayCandidate:
    """Inspect the leaf certificate without sending HTTP headers or credentials."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    async with asyncio.timeout(20):
        _, writer = await asyncio.open_connection(
            _HOST, 443, ssl=context, server_hostname=_HOST
        )
        try:
            candidate = _candidate(
                writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
            )
        finally:
            writer.close()
            await writer.wait_closed()
        async with client.gateway_session() as session:
            await PinnedGateway(
                session,
                aiohttp.Fingerprint(bytes.fromhex(candidate.fingerprint)),
                on_response,
            ).verify_device(candidate.serial)
    return candidate


@dataclass(frozen=True, slots=True)
class PinnedGateway:
    """Bind each local request to the same isolated session and certificate."""

    session: aiohttp.ClientSession
    pin: aiohttp.Fingerprint
    on_response: ResponseHook

    async def verify_device(
        self,
        serial: str,
    ) -> str | None:
        async with self.session.get(
            f"{_GATEWAY}/info.xml",
            ssl=self.pin,
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=20),
        ) as response:
            await self.on_response(GatewayResponse.from_http(response))
            if response.status != 200:
                raise ValueError
            body = await read_gateway_document(response)
            if b"<!DOCTYPE" in body:
                raise ValueError
            root = ElementTree.fromstring(body)
            if [sn.text for sn in root.findall("./device/sn")] != [serial]:
                raise ValueError

            versions = root.findall("./device/software")
            if len(versions) == 1 and (
                version := re.fullmatch(
                    r"D?(\d{1,4}\.\d{1,4}\.\d{1,8})",
                    (versions[0].text or "").strip(),
                    re.ASCII,
                )
            ):
                return version[1]
            return None

    async def read_json(
        self, path: str, token: str, before_headers: Callable[[], None]
    ) -> Any:
        """Read a bounded document from the pinned gateway only."""
        async with self.session.get(
            f"{_GATEWAY}{path}",
            ssl=self.pin,
            timeout=aiohttp.ClientTimeout(total=40),
            trace_request_ctx=before_headers,
            headers={"Authorization": f"Bearer {token}"},
            allow_redirects=False,
        ) as response:
            result = GatewayResponse.from_http(response)
            await self.on_response(result)
            if result.denied:
                raise PermissionError
            if response.status == 404:
                raise GatewayResourceMissing
            if response.status != 200:
                raise ValueError
            document = await read_gateway_document(response)
            try:
                return json.loads(document)
            except RecursionError as err:
                raise ValueError("Excessive gateway JSON nesting") from err

    async def read_settings(
        self,
        token: str,
        serial: str,
        before_headers: Callable[[], None],
    ) -> tuple[SiteLimit | None, bool]:
        data = await self.read_json(_SETTINGS_PATH, token, before_headers)
        if data["filename"] != _SETTINGS_FILE or data.get("err"):
            raise ValueError
        # Some gateways authenticate successfully but expose only file metadata.
        if (
            data.get("version") == "00.00.01"
            and set(data) == {"filename", "version", "date"}
            and isinstance(data["date"], str)
        ):
            return None, False
        writable = (
            data.get("version") == _WRITABLE_VERSION
            and set(data) == {"filename", "version", "date", "dynamic_pel_settings"}
            and isinstance(data["date"], str)
            and set(data["dynamic_pel_settings"])
            in (
                {"enable"},
                {
                    "enable",
                    "export_limit",
                    "enable_dynamic_limiting",
                    "limit_value_W",
                    "slew_rate",
                },
            )
        )
        return parse_limit_data(serial, data["dynamic_pel_settings"]), writable

    @asynccontextmanager
    async def submit(
        self,
        token: str,
        watts: int | None,
        slew: float,
        before_headers: Callable[[], None],
    ) -> AsyncIterator[GatewayResponse]:
        target: dict[str, object] = {"enable": watts is not None}
        if watts is not None:
            target.update(
                export_limit=True,
                limit_value_W=watts,
                slew_rate=slew,
                enable_dynamic_limiting=False,
            )
        body = {
            "filename": _SETTINGS_FILE,
            "version": _WRITABLE_VERSION,
            "date": datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S"),
            "dynamic_pel_settings": target,
        }
        async with self.session.post(
            f"{_GATEWAY}{_SETTINGS_PATH}",
            ssl=self.pin,
            timeout=aiohttp.ClientTimeout(total=20),
            headers={"Authorization": f"Bearer {token}"},
            json=body,
            trace_request_ctx=before_headers,
            allow_redirects=False,
        ) as response:
            yield GatewayResponse.from_http(response)

    async def scheduler_request(
        self, token: str, guard: Callable[[], None], mode: int | None = None
    ) -> dict[str, object]:
        """Send one pinned scheduler request without redirects or automatic write retries."""
        request = self.session.get if mode is None else self.session.post
        async with request(
            f"{_GATEWAY}/ivp/sc/sched",
            ssl=self.pin,
            timeout=aiohttp.ClientTimeout(total=8),
            trace_request_ctx=guard,
            headers={"Authorization": f"Bearer {token}"},
            allow_redirects=False,
            **({} if mode is None else {"json": {"acb_debug_mode": mode}}),
        ) as response:
            await self.on_response(GatewayResponse.from_http(response))
            if response.status != 200:
                raise ValueError
            data = json.loads(await read_gateway_document(response))
            if not isinstance(data, dict) or data.get("err"):
                raise ValueError
            return data
