"""Allow-listed diagnostic readings from a single paired IQ Gateway."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
import logging
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, NamedTuple

from homeassistant.util import dt as dt_util

from .const import OPT_LOCAL_GATEWAY_ENABLED
from .local_equipment_health import EquipmentHealth

if TYPE_CHECKING:
    from .coordinator import EnphaseCoordinator

_LOGGER = logging.getLogger(__name__)
POLL_SECONDS = 30
HOME = "/home.json"
LIVE = "/ivp/livedata/status"
_METHODS = {"wifi": "Wi-Fi", "ethernet": "Ethernet", "cellular": "Cellular"}
_STATES = {
    "mqtt_state": ("connected", "disconnected", "connecting"),
    "auth_state": ("ok", "failed", "error"),
    "prov_state": ("configured", "unconfigured"),
}


def _interfaces(network: dict[str, Any], attrs: dict[str, object]) -> None:
    rows = network.get("interfaces")
    if not isinstance(rows, list):
        return
    primary = network.get("primary_interface")
    methods = []
    for row in rows:
        if not isinstance(row, dict) or row.get("carrier") is not True:
            continue
        kind = row.get("type")
        if not isinstance(kind, str) or kind not in _METHODS:
            continue
        if isinstance(primary, str) and primary and primary == row.get("interface"):
            methods.append(_METHODS[kind])
        strength, maximum = row.get("signal_strength"), row.get("signal_strength_max")
        if (
            kind != "ethernet"
            and type(strength) is int
            and type(maximum) is int
            and 0 < maximum <= 255
            and 0 <= strength <= maximum
        ):
            attrs[f"{kind}_signal_strength"] = strength
            attrs[f"{kind}_signal_strength_max"] = maximum
    if len(methods) == 1:
        attrs["connection_method"] = methods[0]


def _section(payload: object, key: str) -> dict[str, Any]:
    value = (
        payload.get(key)
        if isinstance(payload, dict) and not payload.get("err")
        else None
    )
    return value if isinstance(value, dict) else {}


@dataclass(frozen=True, slots=True)
class GatewayHealth:
    serial: str
    received: datetime
    reported: datetime | None
    attributes: Mapping[str, object]

    @property
    def timing(self) -> dict[str, object]:
        result: dict[str, object] = {
            "last_local_communication_utc": self.received.isoformat()
        }
        if self.reported is not None:
            result["last_enlighten_report_utc"] = self.reported.isoformat()
            result["enlighten_report_age_seconds"] = max(
                0, int((self.received - self.reported).total_seconds())
            )
        return result


def parse_health(serial: str, home: object, live: object) -> GatewayHealth | None:
    """Never publish raw network configuration, task IDs, counters or credentials."""
    received = dt_util.utcnow()
    network = _section(home, "network")
    connection = _section(live, "connection")
    attrs: dict[str, object] = {}
    reported = None
    for key, allowed in _STATES.items():
        if connection.get(key) in allowed:
            attrs[key] = connection[key]
    if isinstance(network.get("web_comm"), bool):
        attrs["enlighten_connected"] = network["web_comm"]
    _interfaces(network, attrs)
    stamp = network.get("last_enlighten_report_time")
    if (
        network.get("ever_reported_to_enlighten") is not False
        and type(stamp) is int
        and 0 < stamp <= received.timestamp() + 5
    ):
        reported = datetime.fromtimestamp(stamp, UTC)
    level = _section(_section(home, "comm"), "pcu").get("level")
    if type(level) is int and 0 <= level <= 5:
        attrs["plc_signal_level"] = level
    if not attrs and reported is None:
        return None
    attrs["local_reachable"] = True
    return GatewayHealth(serial, received, reported, MappingProxyType(attrs))


class GatewayFirmware(NamedTuple):
    serial: str
    version: str


class HealthFeed:
    """Withdraw expired readings even when a poll stalls or is cancelled."""

    def __init__(self) -> None:
        self.equipment_listeners: set[Callable[[], None]] = set()
        self.equipment = EquipmentHealth(self.publish_equipment)
        self.sample: GatewayHealth | None = None
        self.listeners: set[Callable[[], None]] = set()
        self._expiry: asyncio.TimerHandle | None = None
        self.firmware_listeners: set[Callable[[], None]] = set()
        self.firmware: GatewayFirmware | None = None
        self._firmware_expiry: asyncio.TimerHandle | None = None

    def subscribe(
        self, listener: Callable[[], None], *, firmware: bool = False
    ) -> Callable[[], None]:
        listeners = self.firmware_listeners if firmware else self.listeners
        listeners.add(listener)
        return lambda: listeners.discard(listener)

    def publish_equipment(self) -> None:
        notify_listeners(self.equipment_listeners)

    def subscribe_equipment(self, listener: Callable[[], None]) -> Callable[[], None]:
        self.equipment_listeners.add(listener)
        return lambda: self.equipment_listeners.discard(listener)

    def publish_firmware(self, value: GatewayFirmware | None, ttl: float = 0) -> None:
        """Keep the verified serial and version independent of JSON availability."""
        if self._firmware_expiry is not None:
            self._firmware_expiry.cancel()
            self._firmware_expiry = None
        if value and ttl > 0:
            self._firmware_expiry = asyncio.get_running_loop().call_later(
                ttl, self.publish_firmware, None
            )
        else:
            value = None
        if self.firmware != value:
            self.firmware = value
            notify_listeners(self.firmware_listeners)

    def publish(self, sample: GatewayHealth | None) -> None:
        if self._expiry is not None:
            self._expiry.cancel()
            self._expiry = None
        if sample is None and self.sample is None:
            return
        self.sample = sample
        if sample is not None:
            self._expiry = asyncio.get_running_loop().call_later(
                2 * POLL_SECONDS, self.publish, None
            )
        notify_listeners(self.listeners)


def notify_listeners(
    listeners: set[Callable[[], None]], source: str = "health"
) -> None:
    """Keep a rejected entity update from interrupting the shared gateway feed."""
    for listener in tuple(listeners):
        try:
            listener()
        except ValueError:
            _LOGGER.warning("A gateway entity rejected its %s update", source)


def local_feed[T](coord: EnphaseCoordinator, name: str, expected: type[T]) -> T | None:
    """Expose only active, correctly typed feeds for opted-in entries."""
    entry = getattr(coord, "config_entry", None)
    feed = getattr(getattr(coord, "live_status_runtime", None), name, None)
    if (
        isinstance(feed, expected)
        and entry
        and entry.options.get(OPT_LOCAL_GATEWAY_ENABLED)
    ):
        return feed
    return None


def feed_for(coord: EnphaseCoordinator) -> HealthFeed | None:
    return local_feed(coord, "gateway_health", HealthFeed)


def current_health(coord: EnphaseCoordinator) -> GatewayHealth | None:
    feed = feed_for(coord)
    if (
        feed
        and (sample := feed.sample)
        and coord.inventory_view.matches_monitor(sample.serial)
    ):
        return sample
    return None


def current_firmware(coord: EnphaseCoordinator) -> str | None:
    feed = feed_for(coord)
    if (
        feed
        and (firmware := feed.firmware)
        and coord.inventory_view.matches_monitor(firmware.serial)
    ):
        return firmware.version
    return None
