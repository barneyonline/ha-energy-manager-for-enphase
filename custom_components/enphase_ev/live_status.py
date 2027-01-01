"""Bounded Live Status trials and their display snapshot."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from types import MappingProxyType
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

import aiohttp

from .api_client.errors import Unauthorized
from .api_models import (
    LIVE_STATUS_FIELDS as LIVE_STATUS_FIELDS,
    ALL_LIVE_FIELDS,
    LiveChargerPower,
    LivePowerReading,
    LivePowerSample,
    LiveStatusFrame,
    LiveStatusFrameRejection,
    LiveStatusObservation,
)
from .local_health import HealthFeed
from .local_scheduler_status import SchedulerFeed
from .local_backup import BackupMonitor
from .live_status_observer import FrameObserver, observe_frames
from .battery_grid_helpers import (
    normalize_grid_mode_status_value,
    local_grid_relay,
    RelayDetails,
)
from .cloud_retry import live_status_retry_delay

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant, State
    from .local_controller import Controller
    from .local_meters import GatewayMeter
    from .local_inverters import LocalInverters

LIVE_STATUS_FRESHNESS_S = 5
_LOCAL_POWER_INTERVAL_S = 30
_LOCAL_LIVE_INTERVAL_S = 5
_MAX_CAPTURE_FRAMES = 60
_DISPLAY_UPDATE_INTERVAL_S = 1
_LIVE_POWER_START_TIMEOUT_S = 25
_MQTT_SAMPLE_MAX_AGE_INTERVALS = 2
_LIVE_CHARGER_FRESHNESS_S = 25
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PollingComparison:
    """A settled HA state with independently sourced cloud metadata."""

    state: State
    battery_received_at: datetime | None = None
    charge_aggregation: str | None = None


@dataclass(frozen=True, slots=True)
class LiveStatusSensorListener:
    write_state: Callable[[], None]
    read_polled: Callable[[], PollingComparison | None]
    entity_id: Callable[[], str] | None


@dataclass(frozen=True, slots=True)
class LocalRelay:
    serial: str
    mode: str
    grid_relay: str
    received_at: datetime
    der_states: Mapping[str, int] = field(default_factory=lambda: MappingProxyType({}))
    details: RelayDetails = field(default_factory=RelayDetails)

    @classmethod
    def from_payload(cls, serial: str, payload: object) -> LocalRelay:
        mode, token, states, details = local_grid_relay(payload)
        return cls(
            serial,
            mode,
            token,
            datetime.now(timezone.utc),
            MappingProxyType(states),
            details,
        )


class LiveStatusRuntime:
    """Own Live Status for one loaded entry alongside normal polling."""

    def __init__(self) -> None:
        self._required_fields = ALL_LIVE_FIELDS
        self._snapshot: LiveStatusFrame | None = None
        self._energy_listeners: set[Callable[[LiveStatusFrame | None, int], None]] = (
            set()
        )
        self.meter_observations: tuple[GatewayMeter, ...] = ()
        self.local_meters: tuple[GatewayMeter, ...] = ()
        self._meter_listeners: set[Callable[[], None]] = set()
        self._local_power: LiveStatusFrame | None = None
        self.local_relay: LocalRelay | None = None
        self.backup = BackupMonitor(self._publish_relay_change)
        self._controller_expiry: asyncio.TimerHandle | None = None
        self.local_controller: Controller | None = None
        self.local_contacts: Mapping[str, Mapping[str, object]] = MappingProxyType({})
        self._controller_listeners: dict[Callable[[], None], bool] = {}
        self.gateway_health = HealthFeed()
        self.scheduler_status = SchedulerFeed()
        self.local_inverters: LocalInverters | None = None
        self._inverter_listeners: set[Callable[[], None]] = set()
        self._relay_received_at = 0.0
        self._relay_expiry: asyncio.TimerHandle | None = None
        self._local_gateway: str | None = None
        self._local_expiry: asyncio.TimerHandle | None = None
        self._local_received_at = 0.0
        self._match_expiry: asyncio.TimerHandle | None = None
        self._local_interval_changed = asyncio.Event()
        self._sample: LiveStatusFrame | None = None
        self._sample_gateway: str | None = None
        self._sample_expiry: asyncio.TimerHandle | None = None
        self._sample_timer: asyncio.TimerHandle | None = None
        self._sample_task: asyncio.Task[None] | None = None
        self._sample_relay_ready: asyncio.Event | None = None
        self._sample_tick: Callable[[], None] | None = None
        self._sample_set_interval: Callable[[timedelta], None] | None = None
        self._listeners: dict[str, LiveStatusSensorListener] = {}
        self._session_listeners: set[Callable[[], None]] = set()
        self._mode_listeners: set[Callable[[], None]] = set()
        self._charger_listeners: dict[str, Callable[[], None]] = {}
        self._charger_samples: dict[str, LiveChargerPower] = {}
        self._charger_sample_expiries: dict[str, tuple[float, asyncio.TimerHandle]] = {}
        self._live_chargers: dict[str, LiveChargerPower] = {}
        self._charger_expiry: dict[str, asyncio.TimerHandle] = {}
        self._frame_observers: set[FrameObserver] = set()
        self._frames: deque[LiveStatusFrame] = deque(maxlen=_MAX_CAPTURE_FRAMES)
        self._rejections: deque[LiveStatusFrameRejection] = deque(
            maxlen=_MAX_CAPTURE_FRAMES
        )
        self._received = 0
        self._rejected = 0
        self._capture_gateway: str | None = None
        self._observed_battery_charge = False
        self._observed_grid_import = False
        self._task: asyncio.Task[None] | None = None
        self._route_check: asyncio.TimerHandle | None = None
        self._expiry: asyncio.TimerHandle | None = None
        self._display_update: asyncio.TimerHandle | None = None
        self._pending_frame: LiveStatusFrame | None = None
        self._next_display_update = 0.0
        self._session = 0
        self._session_gateway: str | None = None
        self._status = "idle"
        self._live_power_active = False
        self._auto_retry_at = 0.0
        self._live_power_freshness_s: float | None = None
        self._live_power_ends_at: datetime | None = None
        self._notified_source = "polling"
        self._unloading_platforms = False
        self._deferred_fallback = False

    @property
    def _diagnostic_display_active(self) -> bool:
        return self._snapshot is not None and not self.live_power_active

    @property
    def snapshot(self) -> LiveStatusFrame | None:
        """Return the current frame selected for the available display entities."""
        if self._local_power is not None and not self._diagnostic_display_active:
            return self._local_power
        return self.mqtt_snapshot

    @property
    def mqtt_snapshot(self) -> LiveStatusFrame | None:
        """Keep MQTT evidence separate from local display telemetry."""
        return self._snapshot or self._sample

    @property
    def has_local_power(self) -> bool:
        """A fresh local frame can sit behind a diagnostic display trial."""
        return self._local_power is not None

    @property
    def local_power_fields(self) -> frozenset[str]:
        """Only request measurements needed by this site's inventory."""
        return self._required_fields

    @property
    def local_power_interval(self) -> int:
        """Seconds between local sample starts for the current session."""
        return (
            _LOCAL_LIVE_INTERVAL_S
            if self.live_power_active
            else _LOCAL_POWER_INTERVAL_S
        )

    async def wait_for_local_poll(
        self, started: float, *, deadline: float = float("inf")
    ) -> None:
        """Recalculate the next deadline when Live Power starts or stops."""
        while True:
            self._local_interval_changed.clear()
            try:
                async with asyncio.timeout_at(
                    min(deadline, started + self.local_power_interval)
                ):
                    await self._local_interval_changed.wait()
            except TimeoutError:
                return

    def _local_expiry_timer(
        self, received_at: float, clear: Callable[[], None]
    ) -> asyncio.TimerHandle:
        """Allow two intervals, always measured from the original receipt."""
        return asyncio.get_running_loop().call_at(
            received_at + 2 * self.local_power_interval, clear
        )

    def _schedule_local_expiry(self) -> None:
        if self._local_expiry is not None:
            self._local_expiry.cancel()
            self._local_expiry = None
        if self._local_gateway is not None:
            self._local_expiry = self._local_expiry_timer(
                self._local_received_at, self.clear_local_power
            )

        if self._match_expiry is not None:
            self._match_expiry.cancel()
            self._match_expiry = None
        match = self._local_power.power_match if self._local_power else None
        if match and match.gateway_timestamp is not None:
            remaining = (
                match.gateway_deadline(
                    match.gateway_timestamp, self.local_power_interval
                )
                - time.time()
            )
            self._match_expiry = asyncio.get_running_loop().call_later(
                remaining, self._expire_local_match
            )

    def _expire_local_match(self) -> None:
        """Withdraw only PowerMatch, preserving the independent meter deadline."""
        self._match_expiry = None
        assert self._local_power is not None
        self._local_power = replace(self._local_power, power_match=None)
        if self._unloading_platforms:
            self._deferred_fallback = True
        else:
            self._publish_charge()

    def _withdraw_overdue_relay(self, *, publish: bool) -> None:
        """A delayed event loop may deliver a new reading before its overdue timer."""
        if (
            self._relay_expiry is not None
            and asyncio.get_running_loop().time() >= self._relay_expiry.when()
        ):
            self.clear_local_relay(publish=publish)

    def _set_live_power_active(self, active: bool) -> None:
        # Local and MQTT timers can expire on the same loop tick. Never
        # extend an already expired live sample to the slower polling interval.
        if (
            self._local_expiry is not None
            and self._local_expiry.when() <= asyncio.get_running_loop().time()
        ):
            self.clear_local_power()
        self._live_power_active = active
        self._local_interval_changed.set()
        self._schedule_local_expiry()
        self._withdraw_overdue_relay(publish=True)
        if active and self.backup.start is not None and self._relay_expiry is not None:
            # A successful ordinary poll may already be older than two live
            # intervals. Give the live reader time without extending its old deadline.
            loop = asyncio.get_running_loop()
            until = min(
                self._relay_expiry.when(), loop.time() + 2 * self.local_power_interval
            )
            self._relay_expiry.cancel()
            self._relay_expiry = loop.call_at(until, self.clear_local_relay)
        elif self.local_relay is not None:
            self._schedule_relay_expiry()

    def _schedule_relay_expiry(self) -> None:
        if self._relay_expiry is not None:
            self._relay_expiry.cancel()
        self._relay_expiry = self._local_expiry_timer(
            self._relay_received_at, self.clear_local_relay
        )

    @property
    def controller_requested(self) -> bool:
        return bool(self._controller_listeners)

    @property
    def contacts_requested(self) -> bool:
        return any(self._controller_listeners.values())

    def subscribe_controller(
        self, listener: Callable[[], None], *, contacts: bool
    ) -> Callable[[], None]:
        """Request diagnostics only for enabled entities."""
        self._controller_listeners[listener] = contacts
        unsubscribe = self.subscribe_modes(listener)

        def remove() -> None:
            unsubscribe()
            self._controller_listeners.pop(listener, None)

        return remove

    def set_controller(
        self, reading: Controller | None, contacts: dict[str, dict[str, object]]
    ) -> None:
        self._clear_controller()
        if reading is not None:
            self._controller_expiry = asyncio.get_running_loop().call_later(
                reading.expires_in(),
                self.set_controller,
                None,
                {},
            )
        self.local_controller = reading
        self.local_contacts = MappingProxyType(
            {key: MappingProxyType(dict(value)) for key, value in contacts.items()}
        )
        self._publish_relay_change()

    def _clear_controller(self) -> None:
        if self._controller_expiry is not None:
            self._controller_expiry.cancel()
            self._controller_expiry = None
        self.local_controller = None
        self.local_contacts = MappingProxyType({})

    def set_local_relay(self, reading: LocalRelay) -> None:
        """Publish the validated contact independently of power availability."""
        self._withdraw_overdue_relay(publish=False)
        self.backup.observe(reading)
        self.local_relay = reading
        self._relay_received_at = asyncio.get_running_loop().time()
        self._schedule_relay_expiry()
        self._publish_relay_change()

    def _publish_relay_change(self) -> None:
        if self._unloading_platforms:
            self._deferred_fallback = True
        else:
            self._publish_modes()

    def clear_local_relay(self, *, publish: bool = True) -> None:
        if self._relay_expiry is not None:
            self._relay_expiry.cancel()
            self._relay_expiry = None
            self.local_relay = None
            self.backup.reset()
            self._clear_controller()
            if publish:
                self._publish_relay_change()

    def subscribe_local_inverters(
        self, listener: Callable[[], None]
    ) -> Callable[[], None]:
        self._inverter_listeners.add(listener)
        return lambda: self._inverter_listeners.discard(listener)

    def set_local_inverters(self, sample: LocalInverters | None) -> None:
        """Preserve diagnostics until the poll confirms a complete failure."""
        if sample is not None:
            sample = sample.for_display(self.local_inverters)
        if sample is None and self.local_inverters is None:
            return
        self.local_inverters = sample
        for listener in tuple(self._inverter_listeners):
            listener()

    def subscribe_local_energy(
        self, listener: Callable[[LiveStatusFrame | None, int], None]
    ) -> Callable[[], None]:
        """Forward local samples and withdrawals independently of MQTT display."""
        self._energy_listeners.add(listener)
        return lambda: self._energy_listeners.discard(listener)

    def _publish_meters(self) -> None:
        for write in tuple(self._meter_listeners):
            try:
                write()
            except ValueError:
                _LOGGER.warning("A meter entity rejected its state update")

    def subscribe_local_meters(
        self, listener: Callable[[], None]
    ) -> Callable[[], None]:
        self._meter_listeners.add(listener)
        return lambda: self._meter_listeners.discard(listener)

    def clear_local_power(self, *, publish: bool = True) -> None:
        """Release the local overlay and restore the next available source."""
        self._local_gateway = None
        self._update_local_power(None, publish=publish)

    def set_local_power(
        self,
        serial: str,
        frame: LiveStatusFrame | None,
        meters: tuple[GatewayMeter, ...] = (),
    ) -> None:
        self._local_gateway = serial
        self._update_local_power(frame, meters)

    def _update_local_power(
        self,
        frame: LiveStatusFrame | None,
        meters: tuple[GatewayMeter, ...] = (),
        *,
        publish: bool = True,
    ) -> None:
        """Switch the complete set of site sensors together."""
        frame_changed = frame is not self._local_power
        if not frame_changed and (
            frame is not None or not (meters or self.meter_observations)
        ):
            return

        def evidence(
            samples: tuple[GatewayMeter, ...],
        ) -> set[tuple[str, int, str, tuple[str, ...]]]:
            return {(m.kind, m.eid, m.status, m.flags) for m in samples}

        visibility_changed = evidence(self.meter_observations) != evidence(meters)
        self.meter_observations = meters
        # Only the faulting meters may override cloud meter state on a failed frame.
        self.local_meters = (
            meters if frame is not None else tuple(m for m in meters if not m.healthy)
        )
        self._local_power = frame
        if self._local_gateway:
            self.gateway_health.equipment.meters(
                self._local_gateway, meters, visibility_changed=visibility_changed
            )
        elif visibility_changed:
            self.gateway_health.publish_equipment()
        if self.backup.active:
            self.backup.sample(self._local_gateway, frame, self.local_power_interval)
            if publish:
                self._publish_relay_change()
        self._local_received_at = asyncio.get_running_loop().time()
        self._schedule_local_expiry()
        if self._unloading_platforms:
            self._deferred_fallback = True
        else:
            self._publish_meters()
        if not frame_changed:
            return
        for listener in tuple(self._energy_listeners):
            listener(frame, self.local_power_interval)
        if not publish or self._diagnostic_display_active:
            return
        if self._unloading_platforms:
            self._deferred_fallback = True
        else:
            self._publish(include_modes=False)

    @property
    def source(self) -> str:
        """Identify the active display source."""
        if self._local_power is not None and self.snapshot is self._local_power:
            return "local_gateway"
        return self.mqtt_source

    @property
    def mqtt_source(self) -> str:
        """Identify the source of non-power MQTT attributes."""
        if self._snapshot is not None:
            return "live_status"
        return "mqtt_sample" if self._sample is not None else "polling"

    @property
    def auto_live_power_backoff(self) -> bool:
        """Respect provider delays without changing manual stream control."""
        return asyncio.get_running_loop().time() < self._auto_retry_at

    @property
    def live_power_active(self) -> bool:
        """Indicate whether an on-demand Live Power session is active."""
        return self._live_power_active

    @property
    def live_power_ends_at(self) -> datetime | None:
        """Expose the current on-demand session deadline."""
        return self._live_power_ends_at

    def configure_fields(self, fields: frozenset[str]) -> None:
        """Invalidate the old frame when discovery changes the meter requirements."""
        if fields == self._required_fields:
            return
        self._required_fields = fields
        self._capture_gateway = None
        self._observed_battery_charge = False
        self._observed_grid_import = False
        self._clear_sample()
        self._invalidate_overlays(None, "meters_changed")
        self.notify_session()
        self.prime_sampling()

    @property
    def sensors_ready(self) -> bool:
        """Require every discovered power sensor, even when one was disabled."""
        return self._required_fields <= {
            LIVE_STATUS_FIELDS[key] for key in self._listeners
        }

    def frame_for(self, key: str) -> LiveStatusFrame | None:
        """Exclude provisional listeners after inventory rules out their meter."""
        return (
            self.snapshot if LIVE_STATUS_FIELDS[key] in self._required_fields else None
        )

    @property
    def sampling_enabled(self) -> bool:
        """Return whether the entry enabled scheduled MQTT readings."""
        return self._sample_tick is not None

    @property
    def mode_snapshot(self) -> LiveStatusFrame | None:
        """Use operational readings, excluding diagnostic-only captures."""
        # A diagnostic overlay must neither supply relay data nor relabel an
        # older scheduled reading with the overlay's live timestamp/source.
        if self._diagnostic_display_active:
            return None
        return self.mqtt_snapshot

    @property
    def grid_mode_snapshot(self) -> tuple[str, LiveStatusFrame] | None:
        """Return the meter frame and its usable relay mode for display."""
        if (frame := self.mode_snapshot) is not None:
            if (mode := normalize_grid_mode_status_value(frame.grid_relay)) is not None:
                return mode, frame
        return None

    @property
    def displayed_grid_mode(
        self,
    ) -> tuple[str, str, LocalRelay | LiveStatusFrame] | None:
        """Keep the local display independent of cloud control confirmation."""
        if self.local_relay is not None:
            return self.local_relay.mode, "local_gateway", self.local_relay
        if observation := self.grid_mode_snapshot:
            return observation[0], self.mqtt_source, observation[1]
        return None

    @property
    def covers_grid_mode_read(self) -> bool:
        """Defer routine relay requests during Live Power or with a usable sample."""
        return self.live_power_active or self.grid_mode_snapshot is not None

    async def async_wait_for_sample(self) -> bool:
        """Wait for a usable relay or the end of the bounded shared read."""
        task = self._sample_task
        ready = self._sample_relay_ready
        if task is None or task.done() or ready is None:
            return False
        await ready.wait()
        return True

    def subscribe_modes(self, write_state: Callable[[], None]) -> Callable[[], None]:
        """Publish Battery Mode and Grid Mode alongside the power entities."""
        self._mode_listeners.add(write_state)
        return lambda: self._mode_listeners.discard(write_state)

    @property
    def charger_serials(self) -> tuple[str, ...]:
        """Return the chargers with a loaded charging power entity."""
        return tuple(self._charger_listeners)

    def subscribe_charger(
        self, serial: str, write_state: Callable[[], None]
    ) -> Callable[[], None]:
        """Publish MQTT charger readings only to their existing sensors."""
        self._charger_listeners[serial] = write_state

        def remove() -> None:
            if self._charger_listeners.get(serial) is write_state:
                self._charger_listeners.pop(serial)
                self._clear_charger_sample(serial)
                self._expire_live_charger(serial)

        return remove

    def charger_reading(
        self, serial: str, *, idle_reported_at_ts: object = None
    ) -> tuple[str, LiveChargerPower] | None:
        """Return a current charger measurement and its own display source."""
        if (reading := self._live_chargers.get(serial)) is not None:
            return "live_status", reading
        if (reading := self._charger_samples.get(serial)) is not None:
            if (
                isinstance(idle_reported_at_ts, (int, float))
                and idle_reported_at_ts > reading.received_at.timestamp()
            ):
                return None
            return "mqtt_sample", reading
        return None

    def receive_live_charger(self, reading: LiveChargerPower) -> None:
        """Keep charger freshness separate from the faster site meter updates."""
        serial = reading.serial
        if not self.live_power_active or serial not in self._charger_listeners:
            return
        if (expiry := self._charger_expiry.get(serial)) is not None:
            expiry.cancel()
        self._live_chargers[serial] = reading
        self._charger_expiry[serial] = asyncio.get_running_loop().call_later(
            self._live_power_freshness_s or _LIVE_CHARGER_FRESHNESS_S,
            self._expire_live_charger,
            serial,
        )
        self._publish_chargers((serial,))

    def _expire_live_charger(self, serial: str) -> None:
        if (expiry := self._charger_expiry.pop(serial, None)) is not None:
            expiry.cancel()
        if self._live_chargers.pop(serial, None) is not None:
            self._publish_chargers((serial,))

    def _publish_chargers(self, serials: Iterable[str]) -> None:
        for serial in serials:
            if (write := self._charger_listeners.get(serial)) is not None:
                if self._unloading_platforms:
                    self._deferred_fallback = True
                else:
                    write()

    def invalidate_grid_relay(self) -> None:
        """Prefer a completed dedicated relay read over earlier meter frames."""

        def without_relay(frame: LiveStatusFrame | None) -> LiveStatusFrame | None:
            if frame is not None and frame.grid_relay is not None:
                return replace(frame, grid_relay=None)
            return frame

        self._sample = without_relay(self._sample)
        self._snapshot = without_relay(self._snapshot)
        self._pending_frame = without_relay(self._pending_frame)
        self._publish_modes()

    @property
    def sensor_entity_ids(self) -> dict[str, str]:
        """Return the current sensor entity IDs for the dashboard card."""
        return {
            LIVE_STATUS_FIELDS[key]: listener.entity_id()
            for key, listener in self._listeners.items()
            if listener.entity_id is not None
            and LIVE_STATUS_FIELDS[key] in self._required_fields
        }

    def subscribe_session(self, write_state: Callable[[], None]) -> Callable[[], None]:
        """Notify the switch when the live session or its sensors change."""
        self._session_listeners.add(write_state)
        return lambda: self._session_listeners.discard(write_state)

    def notify_session(self) -> None:
        """Publish switch status without requesting a fresh poll."""
        self._notified_source = self.source
        for write_state in self._session_listeners:
            write_state()

    def subscribe(
        self,
        key: str,
        write_state: Callable[[], None],
        read_polled: Callable[[], PollingComparison | None],
        *,
        entity_id: Callable[[], str] | None = None,
    ) -> Callable[[], None]:
        """Listen only while the existing entity is available for publication."""
        # Let a newly enabled sensor establish its polling and restore baseline
        # before the next coherent local publication.
        if self.has_local_power and LIVE_STATUS_FIELDS[key] in self._required_fields:
            self.clear_local_power()
        listener = LiveStatusSensorListener(write_state, read_polled, entity_id)
        self._listeners[key] = listener
        self.notify_session()
        self.prime_sampling()

        def remove() -> None:
            if self._listeners.get(key) is not listener:
                return
            del self._listeners[key]
            self._clear_sample()
            if self._task is not None and self._status in {"capturing", "displaying"}:
                if not self._task.cancelling():
                    self._task.cancel()
                self._end_session(
                    "entity_removed", defer_fallback=self._unloading_platforms
                )
            self.notify_session()

        return remove

    @contextmanager
    def defer_removal_fallback(self) -> Iterator[None]:
        """Let Core finish platform removal before publishing to survivors."""
        self._unloading_platforms = True
        try:
            yield
        except BaseException:
            if self._deferred_fallback:
                self._publish()
                self._unloading_platforms = False
                self._publish_meters()
                self._publish_chargers(self._charger_listeners)
            raise
        finally:
            self._unloading_platforms = False
            self._deferred_fallback = False

    def polled_state(self, key: str) -> State | None:
        """Read the existing polled estimate while HA publishes live states."""
        listener = self._listeners.get(key)
        if listener is None:
            return None
        comparison = listener.read_polled()
        return comparison.state if comparison is not None else None

    def has_capture_evidence(self, serial: str) -> bool:
        """Check the two directions that still need live evidence on a pilot site."""
        return (
            serial == self._capture_gateway
            and self._observed_battery_charge
            and self._observed_grid_import
        )

    def _invalidate_overlays(self, serial: str | None, reason: str) -> None:
        """Remove incompatible frames together before notifying listeners."""
        end_session = (
            self._session_gateway is not None and self._session_gateway != serial
        )
        # Ending the old stream publishes both fallbacks after its snapshot is gone.
        publish = not (end_session and self._snapshot is not None)
        # Meter discovery changes only the power frame on the same gateway.
        if (
            reason == "gateway_changed"
            and self.local_relay is not None
            and self.local_relay.serial != serial
        ):
            self.clear_local_relay(publish=publish)
        if self._local_gateway is not None and self._local_gateway != serial:
            self.clear_local_power(publish=publish)
        if end_session:
            assert self._task is not None
            if not self._task.cancelling():
                self._task.cancel()
            self._end_session(reason)

    def schedule_route_check(
        self, deadline: float | None, read_route: Callable[[], str | None]
    ) -> None:
        """Bound the session independently of MQTT frame freshness."""
        if self._route_check is not None:
            if self._route_check.when() == deadline:
                return
            self._route_check.cancel()
            self._route_check = None
        if deadline is None:
            return

        def recheck() -> None:
            self._route_check = None
            # Re-read cached evidence without priming scheduled sampling.
            self._invalidate_overlays(read_route(), "gateway_changed")

        self._route_check = asyncio.get_running_loop().call_at(deadline, recheck)

    def sync_gateway(self, read_gateway: Callable[[], str | None]) -> None:
        """Discard readings from a gateway that is no longer selected."""
        self.backup.sync_identity(read_gateway)
        if (
            self.local_relay
            or self.gateway_health.equipment.gateway
            or self.scheduler_status.sample
            or self.gateway_health.firmware
            or self.gateway_health.sample
            or self.local_inverters
            or self._local_gateway
            or self._sample_gateway
            or self._session_gateway
            or self._capture_gateway
        ):
            serial = read_gateway()
            if self.gateway_health.equipment.gateway != serial:
                self.gateway_health.equipment.clear()
            if (
                self.scheduler_status.sample
                and self.scheduler_status.sample.serial != serial
            ):
                self.scheduler_status.clear()
            if (
                self.gateway_health.sample
                and self.gateway_health.sample.serial != serial
            ):
                self.gateway_health.publish(None)
            if (
                self.gateway_health.firmware
                and self.gateway_health.firmware.serial != serial
            ):
                self.gateway_health.publish_firmware(None)
            if self.local_inverters and self.local_inverters.gateway != serial:
                self.set_local_inverters(None)
            if self._sample_gateway is not None and self._sample_gateway != serial:
                self._clear_sample()
            self._invalidate_overlays(serial, "gateway_changed")
            if self._capture_gateway is not None and self._capture_gateway != serial:
                self._capture_gateway = None
                self._observed_battery_charge = False
                self._observed_grid_import = False
        self.prime_sampling()

    def start_sampling(
        self,
        hass: HomeAssistant,
        gateway_serial: Callable[[], str | None],
        read_sample: Callable[
            [str, Callable[[LivePowerReading], None]],
            Awaitable[LiveStatusFrame | LivePowerSample | None],
        ],
        *,
        interval: timedelta | None,
    ) -> None:
        """Schedule one bounded read at the active polling interval."""
        loop = asyncio.get_running_loop()
        interval_s = interval.total_seconds() if interval is not None else 0.0
        last_tick_at = 0.0
        sampled_at = 0.0

        def schedule_expiry() -> None:
            if self._sample_expiry is not None:
                self._sample_expiry.cancel()
            self._sample_expiry = loop.call_at(
                sampled_at + interval_s * _MQTT_SAMPLE_MAX_AGE_INTERVALS,
                self._clear_site_sample,
            )

        def schedule_charger_expiry(serial: str, received_at: float) -> None:
            if (expiry := self._charger_sample_expiries.get(serial)) is not None:
                expiry[1].cancel()
            self._charger_sample_expiries[serial] = (
                received_at,
                loop.call_at(
                    received_at + interval_s * _MQTT_SAMPLE_MAX_AGE_INTERVALS,
                    self._clear_charger_sample,
                    serial,
                ),
            )

        def schedule_next() -> None:
            if self._sample_timer is not None:
                self._sample_timer.cancel()
            self._sample_timer = loop.call_at(
                max(last_tick_at + interval_s, self._auto_retry_at), tick
            )

        async def sample(serial: str, ready: asyncio.Event) -> None:
            nonlocal sampled_at
            seen_chargers: set[str] = set()
            fields = self._required_fields
            published_site: LiveStatusFrame | None = None

            def current() -> bool:
                return (
                    self._sample_tick is tick
                    and self.sensors_ready
                    and fields == self._required_fields
                    and not self._unloading_platforms
                    and serial == gateway_serial()
                )

            def publish(reading: LivePowerReading) -> None:
                nonlocal sampled_at, published_site
                if not current():
                    return
                if isinstance(reading, LiveStatusFrame):
                    if published_site is not None:
                        return
                    published_site = reading
                    sampled_at = loop.time()
                    self._sample_gateway = serial
                    self._sample = reading
                    schedule_expiry()
                    self._publish_mqtt_change()
                    if self.grid_mode_snapshot is not None:
                        ready.set()
                elif (
                    reading.serial in self._charger_listeners
                    and reading.serial not in seen_chargers
                ):
                    age = max(
                        0.0,
                        (
                            datetime.now(timezone.utc) - reading.received_at
                        ).total_seconds(),
                    )
                    if age >= interval_s * _MQTT_SAMPLE_MAX_AGE_INTERVALS:
                        return
                    seen_chargers.add(reading.serial)
                    if reading is self._charger_samples.get(reading.serial):
                        return
                    self._sample_gateway = serial
                    self._charger_samples[reading.serial] = reading
                    schedule_charger_expiry(reading.serial, loop.time() - age)
                    self._publish_chargers((reading.serial,))

            try:
                result = await read_sample(serial, publish)
            except (aiohttp.ClientError, OSError, Unauthorized, ValueError) as err:
                if (delay := live_status_retry_delay(err)) is not None:
                    self._auto_retry_at = max(self._auto_retry_at, loop.time() + delay)
                _LOGGER.debug("Live Power sample failed with %s", type(err).__name__)
            else:
                if isinstance(result, LivePowerSample):
                    if result.site is not None:
                        publish(result.site)
                    for reading in result.chargers:
                        publish(reading)
                elif result is not None:
                    publish(result)
                if current():
                    for missed in self._charger_samples.keys() - seen_chargers:
                        self._clear_charger_sample(missed)

        def tick() -> None:
            nonlocal last_tick_at
            self._sample_timer = None
            if (
                interval_s <= 0
                or self._unloading_platforms
                or not self.sensors_ready
                or (serial := gateway_serial()) is None
            ):
                return
            last_tick_at = loop.time()
            schedule_next()
            if (
                self.auto_live_power_backoff
                or (self._task is not None and not self._task.done())
                or (self._sample_task is not None and not self._sample_task.done())
            ):
                return
            ready = asyncio.Event()
            self._sample_relay_ready = ready
            self._sample_task = hass.async_create_background_task(
                sample(serial, ready), "Enphase Live Power sample", eager_start=False
            )
            self._sample_task.add_done_callback(lambda _task: ready.set())

        def set_interval(new_interval: timedelta) -> None:
            nonlocal interval_s
            interval_s = new_interval.total_seconds()
            if self._sample_timer is None:
                self.prime_sampling()
            else:
                schedule_next()
            if self._sample_expiry is not None:
                schedule_expiry()
            for serial, (received_at, _) in self._charger_sample_expiries.items():
                schedule_charger_expiry(serial, received_at)

        self._sample_tick = tick
        self._sample_set_interval = set_interval
        self.prime_sampling()

    def update_sampling_interval(self, interval: timedelta) -> None:
        """Reschedule enabled MQTT reads when the coordinator changes cadence."""
        if self._sample_set_interval is not None:
            self._sample_set_interval(interval)

    def prime_sampling(self) -> None:
        """Start the first read when sensors and the gateway have been discovered."""
        if self._sample_tick is not None and self._sample_timer is None:
            self._sample_tick()

    def _clear_sample(self) -> None:
        self._sample_gateway = None
        for serial in tuple(self._charger_samples):
            self._clear_charger_sample(serial)
        self._clear_site_sample()

    def _clear_charger_sample(self, serial: str) -> None:
        if (expiry := self._charger_sample_expiries.pop(serial, None)) is not None:
            expiry[1].cancel()
        if self._charger_samples.pop(serial, None) is not None:
            self._publish_chargers((serial,))

    def _clear_site_sample(self) -> None:
        if self._sample_expiry is not None:
            self._sample_expiry.cancel()
            self._sample_expiry = None
        if self._sample is not None:
            self._sample = None
            if self._snapshot is None:
                if self._unloading_platforms:
                    self._deferred_fallback = True
                else:
                    self._publish_mqtt_change()

    async def async_stop_sampling(self) -> None:
        """Cancel future reads and await any in-flight read during unload."""
        self._sample_tick = None
        self._sample_set_interval = None
        if self._sample_timer is not None:
            self._sample_timer.cancel()
            self._sample_timer = None
        self._clear_sample()
        if (task := self._sample_task) is not None and not task.done():
            if not task.cancelling():
                task.cancel()
            await asyncio.wait((task,))
        self._sample_task = None
        self._sample_relay_ready = None

    async def observe_live_power(
        self, serial: str, receive: Callable[[LiveStatusObservation], None]
    ) -> None:
        """Observe one existing operational session without owning its socket."""
        if (
            not self.live_power_active
            or self._session_gateway != serial
            or self._task is None
        ):
            return
        await observe_frames(self._task, self._frame_observers, receive)

    def start_live_power(
        self,
        hass: HomeAssistant,
        stream: Callable[
            [
                str,
                Callable[[LiveStatusObservation], None],
                Callable[[], None],
                Callable[[float], None],
            ],
            Awaitable[None],
        ],
        serial: str,
        *,
        freshness_s: float | None = None,
    ) -> bool:
        """Open an on-demand Live Power session for the site's existing sensors."""
        if self.live_power_active:
            return True
        if not self.sensors_ready or (self._task is not None and not self._task.done()):
            return False
        loop = asyncio.get_running_loop()

        def set_deadline(deadline: float) -> None:
            if not self.live_power_active:
                return
            self._live_power_ends_at = datetime.now(timezone.utc) + timedelta(
                seconds=deadline - loop.time()
            )
            self.notify_session()

        async def capture(
            serial: str,
            receive: Callable[[LiveStatusObservation], None],
            stream_ended: Callable[[], None],
        ) -> None:
            await stream(serial, receive, stream_ended, set_deadline)

        self._set_live_power_active(True)
        self._live_power_freshness_s = freshness_s
        self._expiry = loop.call_later(
            _LIVE_POWER_START_TIMEOUT_S, self._expire_display
        )
        self.start(hass, capture, serial, display=True)
        self.notify_session()
        return True

    def start(
        self,
        hass: HomeAssistant,
        capture: Callable[
            [str, Callable[[LiveStatusObservation], None], Callable[[], None]],
            Awaitable[None],
        ],
        serial: str,
        *,
        display: bool,
    ) -> dict[str, object]:
        """Start one capture or display session if the required entities are loaded."""
        if self._task is not None and not self._task.done():
            return self.report("already_running")
        if not self.sensors_ready:
            return self.report("entities_unavailable")
        loop = asyncio.get_running_loop()
        self._session += 1
        session = self._session
        self._session_gateway = serial
        self._frames.clear()
        self._rejections.clear()
        self._received = 0
        self._rejected = 0
        self._status = "displaying" if display else "capturing"
        if not display and self._capture_gateway != serial:
            self._capture_gateway = serial
            self._observed_battery_charge = False
            self._observed_grid_import = False

        accepting_frames = True

        def receive(frame: LiveStatusObservation) -> None:
            if not accepting_frames or session != self._session:
                return
            for observe in tuple(self._frame_observers):
                observe(frame)
            if isinstance(frame, LiveStatusFrameRejection):
                self._rejected += 1
                self._rejections.append(frame)
                return
            self._received += 1
            self._frames.append(frame)
            if display:
                self._queue_frame(loop, frame)
            else:
                self._observed_battery_charge |= (
                    frame.battery_w is not None and frame.battery_w < 0
                )
                self._observed_grid_import |= (
                    frame.grid_w is not None and frame.grid_w > 0
                )

        def stream_ended() -> None:
            nonlocal accepting_frames
            accepting_frames = False
            if session == self._session:
                if self.live_power_active:
                    self._end_session(
                        "finished" if self._received else "no_complete_frames"
                    )
                else:
                    self._clear_snapshot()

        async def run() -> None:
            status = "stream_unavailable"
            try:
                if (sample := self._sample_task) is not None and not sample.done():
                    if not sample.cancelling():
                        sample.cancel()
                    await asyncio.wait((sample,))
                await capture(serial, receive, stream_ended)
            except asyncio.CancelledError:
                status = "interrupted"
                raise
            except (aiohttp.ClientError, OSError, Unauthorized, ValueError) as err:
                if (delay := live_status_retry_delay(err)) is not None:
                    self._auto_retry_at = max(self._auto_retry_at, loop.time() + delay)
                _LOGGER.debug(
                    "Live Status trial stream ended with %s", type(err).__name__
                )
            else:
                status = "finished" if self._received else "no_complete_frames"
            finally:
                if session == self._session:
                    self._end_session(status)

        self._task = hass.async_create_background_task(
            run(), "Enphase Live Status trial", eager_start=False
        )
        return self.report()

    async def async_wait_for_route_cleanup(self) -> None:
        """Wait for an invalidated stream without stopping a current session."""
        if self._status == "gateway_changed":
            await self.async_stop()

    async def async_stop(self) -> None:
        """Restore polling immediately and wait for MQTT cleanup."""
        task = self._task
        if task is None or task.done():
            return
        if self._status in {"capturing", "displaying"}:
            if not task.cancelling():
                task.cancel()
            self._end_session("stopped")
        # Several callers can wait for the same cleanup. Cancelling a waiter
        # must not interrupt the stream's own WebSocket teardown.
        await asyncio.wait((task,))
        if not task.cancelled():
            task.result()

    def report(
        self, status: str | None = None, *, include_polling: bool = False
    ) -> dict[str, object]:
        """Return the in-memory outcome and recent complete decoded frames."""
        report: dict[str, object] = {
            "status": self._status if status is None else status,
            "source": self.source,
            "complete_frames": self._received,
            "rejected_frame_count": self._rejected,
            "frame_rejections": [rejection.as_dict() for rejection in self._rejections],
            "observed_battery_charge": self._observed_battery_charge,
            "observed_grid_import": self._observed_grid_import,
            "frames": [frame.as_dict() for frame in self._frames],
        }
        if include_polling:
            polling = {}
            for key, listener in self._listeners.items():
                comparison = listener.read_polled()
                if comparison is None:
                    continue
                state = comparison.state
                polling[key] = {
                    "state": state.state,
                    "unit": state.attributes.get("unit_of_measurement"),
                    "comparison_updated_at_utc": state.last_updated.isoformat(),
                    "sampled_at_utc": state.attributes.get("sampled_at_utc"),
                    "freshness_reference_utc": state.attributes.get(
                        "freshness_reference_utc"
                    ),
                    "window_seconds": state.attributes.get("last_window_seconds"),
                    "method": state.attributes.get("method"),
                }
                if key == "battery_overall_charge":
                    polling[key].update(
                        battery_poll_received_at_utc=(
                            comparison.battery_received_at.isoformat()
                            if comparison.battery_received_at is not None
                            else None
                        ),
                        charge_aggregation=comparison.charge_aggregation,
                    )
            report["polling"] = polling
            report["polling_state_source"] = (
                "polling_cache" if self.snapshot is not None else "home_assistant"
            )
        return report

    def _end_session(self, status: str, *, defer_fallback: bool = False) -> None:
        self._session += 1
        self._frame_observers.clear()
        self._session_gateway = None
        if self._route_check is not None:
            self._route_check.cancel()
            self._route_check = None
        self._status = status
        live_power = self.live_power_active
        source = self.source
        self._set_live_power_active(False)
        self._live_power_freshness_s = None
        self._live_power_ends_at = None
        for serial in tuple(self._live_chargers):
            self._expire_live_charger(serial)
        self._clear_snapshot(defer_fallback=defer_fallback)
        if live_power and (defer_fallback or source == self.source):
            self.notify_session()

    @property
    def session_health(self) -> dict[str, object]:
        """Expose only bounded session metadata, never frames or identifiers."""
        return {
            "status": self._status,
            "source": self.source,
            "complete_mqtt_frames": self._received,
            "rejected_mqtt_frames": self._rejected,
        }

    def _expire_display(self) -> None:
        if self.live_power_active:
            # MQTT can be silent while the same gateway delivers current power.
            # Drop expired MQTT data and recheck at local expiry. The transport
            # still owns the session deadline and explicit stop.
            if (
                self.has_local_power
                and self._local_gateway == self._session_gateway
                and self._local_expiry is not None
                and self._local_expiry.when() > asyncio.get_running_loop().time()
            ):
                self._clear_snapshot()
                self._expiry = asyncio.get_running_loop().call_at(
                    self._local_expiry.when(), self._expire_display
                )
                return
            if self._task is not None and not self._task.cancelling():
                self._task.cancel()
            self._end_session("stale")
        else:
            self._clear_snapshot()

    def _queue_frame(
        self, loop: asyncio.AbstractEventLoop, frame: LiveStatusFrame
    ) -> None:
        now = loop.time()
        if self._expiry is not None:
            self._expiry.cancel()
        freshness = self._live_power_freshness_s or LIVE_STATUS_FRESHNESS_S
        self._expiry = loop.call_at(now + freshness, self._expire_display)
        self._pending_frame = frame
        if self._display_update is None:
            if self._snapshot is None or now >= self._next_display_update:
                self._publish_pending(loop)
            else:
                self._display_update = loop.call_at(
                    self._next_display_update, self._publish_pending, loop
                )

    def _publish_pending(self, loop: asyncio.AbstractEventLoop) -> None:
        self._display_update = None
        now = loop.time()
        assert self._expiry is not None
        if now >= self._expiry.when():
            self._expire_display()
            return
        self._snapshot = self._pending_frame
        self._pending_frame = None
        self._next_display_update = now + _DISPLAY_UPDATE_INTERVAL_S
        self._publish_mqtt_change()

    def _publish_charge(self) -> None:
        if charge := self._listeners.get("battery_overall_charge"):
            charge.write_state()

    def _publish_mqtt_change(self) -> None:
        if self.source == "local_gateway":
            # Overall charge may still display PowerMatch from a fresh MQTT sample.
            self._publish_charge()
            self._publish_modes()
        else:
            self._publish()

    def _clear_snapshot(self, *, defer_fallback: bool = False) -> None:
        if self._display_update is not None:
            self._display_update.cancel()
            self._display_update = None
        self._pending_frame = None
        if self._expiry is not None:
            self._expiry.cancel()
            self._expiry = None
        if self._snapshot is not None:
            self._snapshot = None
            if defer_fallback:
                self._deferred_fallback = True
            else:
                self._publish()

    def _publish(self, *, include_modes: bool = True) -> None:
        for listener in self._listeners.values():
            listener.write_state()
        if include_modes:
            self._publish_modes()
        if self.source != self._notified_source:
            self.notify_session()

    def _publish_modes(self) -> None:
        for write_state in tuple(self._mode_listeners):
            try:
                write_state()
            except ValueError:
                # An invalid entity state must not invalidate a good device reading.
                _LOGGER.warning("A mode entity rejected its state update")
