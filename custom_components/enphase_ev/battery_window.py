"""Durable release conditions for a single Home Assistant battery command."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
import math
import time

from homeassistant.core import HomeAssistant

from .const import BatteryOverride, DOMAIN
from .storage import AcknowledgedStore
from .local_gateway import BatteryScheduler

MAX_DURATION_MINUTES = 24 * 60
MODES = {
    "charge_from_grid": BatteryOverride.CHARGE_FROM_GRID,
    "no_discharge": BatteryOverride.NO_DISCHARGE,
    "discharge_to_load": BatteryOverride.DISCHARGE_TO_LOAD,
}


def accepts_target(mode: int) -> bool:
    return mode in (BatteryOverride.CHARGE_FROM_GRID, BatteryOverride.DISCHARGE_TO_LOAD)


def window_store(hass: HomeAssistant, entry_id: str) -> AcknowledgedStore:
    return AcknowledgedStore(
        hass, 1, f"{DOMAIN}.{entry_id}.battery_window", private=True
    )


@dataclass(frozen=True, slots=True)
class BatteryWindow:
    serial: str
    mode: BatteryOverride
    expires: float
    target: int | None

    _deadline: float = field(init=False, compare=False, repr=False)

    def __post_init__(self) -> None:
        # The wall clock survives restarts. A monotonic cap prevents a clock
        # adjustment from extending an override while Home Assistant runs.
        object.__setattr__(
            self, "_deadline", time.monotonic() + (self.expires - time.time())
        )

    @property
    def remaining(self) -> float:
        return min(self.expires - time.time(), self._deadline - time.monotonic())

    def saved(self) -> dict[str, object]:
        return {
            "serial": self.serial,
            "mode": int(self.mode),
            "target": self.target,
            "expires": self.expires,
            "saved_at": time.time(),
        }

    @classmethod
    def restore(cls, data: object) -> BatteryWindow:
        if not isinstance(data, dict) or "target" not in data:
            raise ValueError
        saved_at = data.get("saved_at", 0)
        serial, mode = data.get("serial"), data.get("mode")
        expires, target = data.get("expires"), data["target"]
        if (
            type(saved_at) not in (int, float)
            or not 0 <= saved_at < math.inf
            or not isinstance(serial, str)
            or not serial
            or type(mode) is not int
            or mode not in MODES.values()
            or not isinstance(expires, (int, float))
            or isinstance(expires, bool)
            or not 0 <= expires < math.inf
            or target is not None
            and (
                type(target) is not int
                or not 1 <= target <= 100
                or not accepts_target(mode)
            )
        ):
            raise ValueError
        # A clock rollback must not orphan an otherwise valid command.
        now = time.time()
        return cls(
            serial,
            BatteryOverride(mode),
            (
                now
                if saved_at > now or expires > now + MAX_DURATION_MINUTES * 60
                else expires
            ),
            target,
        )

    @property
    def requires_soc(self) -> bool:
        """Telemetry is a safety requirement independent of user target support."""
        return self.mode != BatteryOverride.NO_DISCHARGE

    def finished(self, reading: BatteryScheduler) -> bool:
        """A missed target sample fails closed. Never discharge past reserve."""
        if self.remaining <= 0:
            return True
        if not self.requires_soc:
            return False
        if reading.soc is None:
            return True
        if self.mode == BatteryOverride.CHARGE_FROM_GRID:
            return reading.soc >= (self.target or 100)
        return (
            reading.reserve is None
            or reading.soc <= max(self.target or 0, reading.reserve)
            or self.target is not None
            and self.target < reading.reserve
        )

    @property
    def attributes(self) -> dict[str, object]:
        return {
            "override_mode": self.mode.name.lower(),
            "override_expires_at": datetime.fromtimestamp(
                self.expires, UTC
            ).isoformat(),
            "override_target_soc": self.target,
            "override_release_pending": self.remaining <= 0,
        }
