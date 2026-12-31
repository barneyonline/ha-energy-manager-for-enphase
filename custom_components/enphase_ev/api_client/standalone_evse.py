"""Bounded Live Power transport for an IQ EV Charger without a gateway."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing, suppress
from datetime import datetime, timezone
from functools import partial
import json
import logging
import re
from typing import TYPE_CHECKING
import uuid

import aiohttp

from ..api_models import (
    LiveChargerPower,
    LiveStatusFrame,
    LiveStatusObservation,
    PhaseMeasurements,
)
from ..cloud_retry import live_status_retry_delay
from ..const import BASE_URL
from ..power_validation import EXTREME_SITE_POWER_W
from .errors import Unauthorized

if TYPE_CHECKING:
    from ..api import EnphaseEVClient

EVSE_LIVE_FRESHNESS_S = 15
_MAX_SESSION_S = 900
_MAX_PACKET = 64 * 1024
_KEEPALIVE_S = 15
_ENDPOINT = re.compile(r"[a-z0-9-]+\.iot\.[a-z0-9-]+\.amazonaws\.com")
_SERIAL = re.compile(r"[A-Za-z0-9_-]{1,64}")
_LOGGER = logging.getLogger(__name__)


_PHASES = ("l1", "l2", "l3")
_CHARGER_PHASE_FIELDS = (
    ("power_imp", "charger_w", 25_000.0, False),
    ("ac_rms_v_imp", "voltage_v", 1_000.0, False),
    ("ac_rms_i_imp", "current_a", 1_000.0, False),
)
_SITE_PHASE_FIELDS = (
    ("meter", "grid_w", EXTREME_SITE_POWER_W, True),
    *_CHARGER_PHASE_FIELDS,
)


def _measurement(
    data: dict[str, object], key: str, channel: str, limit: float
) -> float | None:
    group = data.get(key)
    value = group.get(channel) if isinstance(group, dict) else None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if -limit < value < limit:
            return float(value)
    return None


def _phase_measurements(
    data: dict[str, object], fields: tuple[tuple[str, str, float, bool], ...]
) -> PhaseMeasurements | None:
    """Return only explicitly reported, plausible phase fields."""
    phases: PhaseMeasurements = {}
    for phase in _PHASES:
        values: dict[str, float] = {}
        for group, name, limit, signed in fields:
            value = _measurement(data, group, phase, limit)
            if value is not None and (signed or value >= 0):
                values[name] = value
        if values:
            phases[phase] = values
    return phases or None


def decode_evse_frame(
    serial: str, payload: bytes, now: datetime
) -> tuple[datetime, LiveStatusFrame, LiveChargerPower | None] | None:
    """Decode the observed v2 JSON (including its JSON-string envelope)."""
    try:
        data = json.loads(payload)
        if isinstance(data, str):
            data = json.loads(data)
        if not isinstance(data, dict) or not isinstance(data.get("ts"), str):
            return None
        timestamp = datetime.fromisoformat(data["ts"])
    except (ValueError, UnicodeError):
        return None
    if timestamp.tzinfo is None:
        return None
    age = (now - timestamp).total_seconds()
    if not -5 <= age <= EVSE_LIVE_FRESHNESS_S:
        return None
    grid = _measurement(data, "meter", "agg", EXTREME_SITE_POWER_W)
    power = _measurement(data, "power_imp", "agg", 25_000)
    if power is not None and power < 0:
        power = None
    phases = _phase_measurements(data, _SITE_PHASE_FIELDS)
    if grid is None and power is None and phases is None:
        return None
    charger_phases = _phase_measurements(data, _CHARGER_PHASE_FIELDS)
    charger = (
        LiveChargerPower(serial, power, now, charger_phases)
        if power is not None or charger_phases is not None
        else None
    )
    frame = LiveStatusFrame(
        None,
        None,
        grid,
        None,
        None,
        now,
        phase_measurements=phases,
    )
    return timestamp, frame, charger


async def _disconnect_mqtt(ws: aiohttp.ClientWebSocketResponse) -> None:
    """Bound the best-effort MQTT disconnect without masking cancellation."""
    try:
        async with asyncio.timeout(2):
            await ws.send_bytes(b"\xe0\x00")
    except (aiohttp.ClientError, OSError):
        pass


async def stream_standalone_evse(
    client: EnphaseEVClient,
    serial: str,
    receive: Callable[[LiveStatusObservation], None],
    stream_ended: Callable[[], None],
    set_deadline: Callable[[float], None],
    *,
    receive_charger: Callable[[LiveChargerPower], None],
    control_stream_active: Callable[[], bool],
) -> None:
    """Use the EVSE authorizer and lease, with the shared MQTT transport."""
    events = _standalone_events(client, serial, stream_ended, control_stream_active)
    async with aclosing(events):
        async for event in events:
            try:
                if isinstance(event, float):
                    set_deadline(event)
                else:
                    frame, charger = event
                    receive(frame)
                    if charger is not None:
                        receive_charger(charger)
            except (aiohttp.ClientError, OSError, Unauthorized, ValueError) as err:
                # LiveStatusRuntime treats these exceptions as transport failures.
                raise RuntimeError("Standalone Live Power callback failed") from err


async def _standalone_events(
    client: EnphaseEVClient,
    serial: str,
    stream_ended: Callable[[], None],
    control_stream_active: Callable[[], bool],
) -> AsyncGenerator[float | tuple[LiveStatusFrame, LiveChargerPower | None]]:
    """Yield the lease deadline followed by decoded readings from the transport."""
    sessions = client._live_status_sessions
    if (
        not _SERIAL.fullmatch(serial)
        or sessions.trial is not None
        or sessions.readbacks
    ):
        stream_ended()
        return
    sessions.trial = asyncio.current_task()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _MAX_SESSION_S
    started = False
    try:
        async with asyncio.timeout_at(deadline) as timeout:
            await sessions.stop_site_stream()
            response = await client._json(
                "GET",
                f"{BASE_URL}/service/evse_controller/api/v1/aws_sigv4/livestream/{client._site}",
                headers=partial(client._control_request_headers, client._today_headers),
                allow_reauth=False,
                sensitive_response=True,
                retry_after_from_headers=True,
            )
            auth = response.get("data") if isinstance(response, dict) else None
            if not isinstance(auth, dict):
                _LOGGER.debug("Standalone EVSE Live Power authorizer unavailable")
                return
            endpoint = auth.get("aws_iot_endpoint")
            username = client._site_livestream_mqtt_username(auth, charger_count=1)
            if (
                not isinstance(endpoint, str)
                or not _ENDPOINT.fullmatch(endpoint)
                or username is None
            ):
                _LOGGER.debug("Standalone EVSE Live Power authorizer invalid")
                return
            client._mqtt_string(username)
            # Charging-command confirmation shares this site-wide EVSE window.
            sessions.charger_monitoring_until = deadline
            lease = await client.start_live_stream(allow_reauth=False)
            started = True
            data = lease.get("data") if isinstance(lease, dict) else None
            if not isinstance(data, dict):
                _LOGGER.debug("Standalone EVSE Live Power lease unavailable")
                return
            topic = f"v2/evse/prod/live-stream/{serial}"
            topics = data.get("liveStreamTopicList")
            duration = data.get("liveStreamDuration")
            if (
                not isinstance(topics, list)
                or topic not in topics
                or not isinstance(duration, (int, float))
                or isinstance(duration, bool)
                or not 0 < duration <= _MAX_SESSION_S
            ):
                _LOGGER.debug("Standalone EVSE Live Power lease invalid")
                return
            deadline = min(deadline, loop.time() + duration)
            timeout.reschedule(deadline)
            sessions.charger_monitoring_until = deadline
            yield deadline
            async with client._mqtt_subscription(
                endpoint,
                topic,
                username,
                client_id=f"ha-enphase-ev-{uuid.uuid4().hex[:20]}",
                origin=BASE_URL,
                deadline=min(deadline, loop.time() + 10),
                close_timeout=2,
                max_packet_size=_MAX_PACKET,
            ) as (ws, buffer):
                topic_field = client._mqtt_string(topic)
                last_timestamp = None
                next_ping = loop.time() + _KEEPALIVE_S
                try:
                    while loop.time() < deadline:
                        for header, body in client._mqtt_packets(buffer):
                            if header != 0x30 or not body.startswith(topic_field):
                                continue
                            decoded = decode_evse_frame(
                                serial,
                                body[len(topic_field) :],
                                datetime.now(timezone.utc),
                            )
                            if decoded is None:
                                continue
                            timestamp, frame, charger = decoded
                            if (
                                last_timestamp is not None
                                and timestamp <= last_timestamp
                            ):
                                continue
                            last_timestamp = timestamp
                            yield frame, charger
                        if loop.time() >= next_ping:
                            await ws.send_bytes(client._mqtt_pingreq_packet())
                            next_ping = loop.time() + _KEEPALIVE_S
                        try:
                            message = await client._receive_mqtt_message(
                                ws,
                                buffer,
                                client._mqtt_remaining_timeout(
                                    min(next_ping, deadline)
                                ),
                                max_packet_size=_MAX_PACKET,
                            )
                        except TimeoutError:
                            continue
                        if message in {
                            aiohttp.WSMsgType.CLOSE,
                            aiohttp.WSMsgType.CLOSING,
                            aiohttp.WSMsgType.CLOSED,
                            aiohttp.WSMsgType.ERROR,
                        }:
                            return
                finally:
                    await _disconnect_mqtt(ws)
    except (
        aiohttp.ClientError,
        OSError,
        Unauthorized,
        ValueError,
        OverflowError,
    ) as err:
        # Let LiveStatusRuntime enforce provider delays after transport cleanup.
        if live_status_retry_delay(err) is not None:
            raise
        # Do not log authorizer credentials or signed WebSocket parameters.
        _LOGGER.debug("Standalone EVSE Live Power ended with %s", type(err).__name__)
    finally:
        try:
            stream_ended()
            if started and not control_stream_active():
                with suppress(aiohttp.ClientError, OSError, Unauthorized, ValueError):
                    async with asyncio.timeout(5):
                        await client.stop_live_stream()
        finally:
            sessions.charger_monitoring_until = 0.0
            sessions.trial = None
