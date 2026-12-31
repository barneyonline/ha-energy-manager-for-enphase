"""Keep completed backup observations separate from monitoring credentials."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from typing import TYPE_CHECKING

from homeassistant.exceptions import UnsupportedStorageVersionError
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .storage import AcknowledgedStore

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)
MAX_INTERVALS = 64


@dataclass(frozen=True, slots=True)
class BackupInterval:
    start: datetime
    end: datetime
    cause: str


def _store(hass: HomeAssistant, entry_id: str) -> AcknowledgedStore:
    return AcknowledgedStore(
        hass, 1, f"{DOMAIN}.backup_history.{entry_id}", private=True
    )


async def clear_backup_store(hass: HomeAssistant, entry_id: str) -> None:
    """Entry removal runs after the monitor has flushed outstanding saves."""
    try:
        await _store(hass, entry_id).async_remove()
    except OSError:
        _LOGGER.warning("Could not remove local backup history")


def _intervals(rows: object) -> tuple[BackupInterval, ...]:
    if not isinstance(rows, list):
        return ()
    now = dt_util.utcnow()
    result: list[BackupInterval] = []
    for row in rows[-MAX_INTERVALS:]:
        try:
            start = datetime.fromisoformat(row["start"])
            end = datetime.fromisoformat(row["end"])
            cause = row["cause"]
        except (TypeError, ValueError, KeyError):
            continue
        if (
            start.utcoffset() != timedelta(0)
            or end.utcoffset() != timedelta(0)
            or not start < end <= now
            or cause not in ("utility_outage", "user_commanded", "unknown")
            or (result and result[-1].end > start)
        ):
            continue
        result.append(BackupInterval(start, end, cause))
    return tuple(result)


class BackupStore:
    """Keep a dormant snapshot while gateway identity is temporarily unknown."""

    def __init__(self, hass: HomeAssistant, entry_id: str, site_id: str) -> None:
        self._hass = hass
        self._store = _store(hass, entry_id)
        self._site_id = site_id
        self._serial: str | None = None
        self._rows: tuple[BackupInterval, ...] = ()
        self._writer: asyncio.Task[None] | None = None
        self._dirty = False
        self._retry_on_close = False

    async def load(self) -> bool:
        """Avoid overwriting unreadable or newer storage."""
        try:
            data = await self._store.async_load()
        except (
            UnsupportedStorageVersionError,
            NotImplementedError,
            OSError,
            ValueError,
            TypeError,
            KeyError,
        ):
            _LOGGER.warning("Could not load local backup history")
            return False
        if isinstance(data, dict):
            serial = data.get("serial")
            if data.get("site") == self._site_id and isinstance(serial, str) and serial:
                self._serial = serial
                self._rows = _intervals(data.get("intervals"))
            else:
                await self._save()
        return True

    def select(self, serial: str) -> tuple[BackupInterval, ...]:
        if self._serial and self._serial != serial:
            self._rows = ()
            self._schedule()
        self._serial = serial
        return self._rows

    def update(self, history: tuple[BackupInterval, ...]) -> None:
        self._rows = history
        self._schedule()

    def _schedule(self) -> None:
        self._dirty = True
        if not self._writer or self._writer.done():
            self._writer = self._hass.async_create_task(
                self._flush(), f"{DOMAIN}_backup_history"
            )

    async def _flush(self) -> None:
        while self._dirty:
            self._dirty = False
            await self._save()

    async def _save(self) -> None:
        self._retry_on_close = False
        try:
            if not self._rows:
                await self._store.async_remove()
                return
            await self._store.async_save(
                {
                    "site": self._site_id,
                    "serial": self._serial,
                    "intervals": [
                        {
                            "start": item.start.isoformat(),
                            "end": item.end.isoformat(),
                            "cause": item.cause,
                        }
                        for item in self._rows
                    ],
                }
            )
        except OSError:
            self._retry_on_close = True
            _LOGGER.warning("Could not persist local backup history")

    async def close(self) -> None:
        if self._writer:
            await asyncio.shield(self._writer)
        if self._retry_on_close:
            # Retry the latest snapshot once, without looping on a full disk.
            await self._save()
