"""Short-lived gateway observations for one ordinary System Profile write."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
import logging
from typing import TYPE_CHECKING

import aiohttp
from homeassistant.util import dt as dt_util

from .api_client.errors import Unauthorized
from .api_models import LiveStatusFrame, LiveStatusObservation

if TYPE_CHECKING:
    from .coordinator import EnphaseCoordinator

_LOGGER = logging.getLogger(__name__)
_MAX_GAP = timedelta(seconds=5)
_REQUIRED_FRAMES = 3


class GatewayProfileTransition:
    """Require one continuous stream and a matching post-write Profile response."""

    def __init__(
        self,
        coord: EnphaseCoordinator,
        serial: str,
        target: str,
        reserve: int,
        confirm: Callable[[], None],
    ) -> None:
        self.coord = coord
        self.serial = serial
        self.target = target
        self.reserve = reserve
        self.confirm = confirm
        self.ready = asyncio.Event()
        self.previous_received_at: datetime | None = None
        self.baseline: str | None = None
        self.dispatched = False
        self.match_time: datetime | None = None
        self.count = 0
        self.task = asyncio.create_task(self._capture())
        coord.track_entry_background_task(self.task)

    async def _capture(self) -> None:
        try:
            live = self.coord.live_status_runtime
            if live is not None and live.live_power_active:
                await live.observe_live_power(self.serial, self.receive)
            else:
                await self.coord.client.capture_live_status(
                    self.serial, self.receive, self.ready.set, profile_observation=True
                )
        except (aiohttp.ClientError, OSError, Unauthorized, ValueError) as err:
            _LOGGER.debug(
                "Profile gateway observation ended with %s", type(err).__name__
            )
        finally:
            self.baseline = None
            self.ready.set()

    def stop(self) -> None:
        self.baseline = None
        if not self.task.cancelling():
            self.task.cancel()

    def dispatch(self, previous: dict[str, object]) -> None:
        # A retried PUT needs its own pre-write evidence.
        queued = previous.get("requestedConfigMqtt")
        if (
            self.dispatched
            or self.baseline in (None, self.target)
            or (isinstance(queued, dict) and queued.get("profile") == self.target)
        ):
            self.stop()
        self.dispatched = True

    def observe_profile(self, data: dict[str, object]) -> None:
        """A queued request is evidence of intent only, never of application."""
        queued = data.get("requestedConfigMqtt")
        matches = (
            data.get("isBatteryChangePending", True) is True
            and data.get("siteProfileStatus", "BATTERY_CHANGE_PENDING")
            == "BATTERY_CHANGE_PENDING"
            and data.get("systemTask", False) is False
            and data.get("drEventActive", False) is False
            and isinstance(queued, dict)
            and queued.get("profile") == self.target
            and not isinstance(queued.get("batteryBackupPercentage"), bool)
            and queued.get("batteryBackupPercentage", self.reserve) == self.reserve
        )
        self.match_time = dt_util.utcnow() if matches else None
        self.count = 0

    def receive(self, frame: LiveStatusObservation) -> None:
        """Count only distinct, timely frames received after the matching read."""
        mode = (
            frame.gateway_battery_mode if isinstance(frame, LiveStatusFrame) else None
        )
        received = frame.received_at
        previous = self.previous_received_at
        self.previous_received_at = received
        if not timedelta(0) <= dt_util.utcnow() - received <= _MAX_GAP or (
            previous is not None and not timedelta(0) < received - previous <= _MAX_GAP
        ):
            self.stop()
            return
        if not self.dispatched:
            self.baseline = mode
            self.ready.set()
            return
        if (
            not self.baseline
            or self.match_time is None
            or received <= self.match_time
            or mode != self.target
        ):
            self.count = 0
            return
        self.count += 1
        if self.count == _REQUIRED_FRAMES:
            self.stop()
            if self.coord.inventory_view.verified_primary_gateway_identity(
                use_phase_map=False
            ) == (self.serial, False):
                self.confirm()
