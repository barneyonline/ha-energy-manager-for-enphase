"""Entry-bound, authenticated storage for read-only gateway bootstrap."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary

from cryptography.fernet import Fernet, InvalidToken
from homeassistant.exceptions import UnsupportedStorageVersionError
from homeassistant.helpers.storage import Store

from .api_client.local_gateway_surface import OwnerCredential, parse_owner_token
from .storage import AcknowledgedStore
from .const import CONF_COOKIE, CONF_EMAIL, DOMAIN, OPT_LOCAL_GATEWAY_PIN

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from .coordinator import EnphaseCoordinator

_LOGGER = logging.getLogger(__name__)
# Options changes can arrive while an old runtime is finishing an atomic save.
_LOCKS: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def recovery_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, str]]:
    return AcknowledgedStore(
        hass, 1, f"{DOMAIN}.local_recovery.{entry_id}", private=True
    )


async def clear_monitor_cache(hass: HomeAssistant, entry_id: str) -> None:
    """Wait for pending writes before deleting a disabled or removed pairing."""
    await MonitorCache(recovery_store(hass, entry_id)).forget()


def _binding(coord: EnphaseCoordinator, serial: str) -> bytes | None:
    """Bind to the existing cloud session and the exact paired installation."""
    entry = coord.config_entry
    cookie = entry.data.get(CONF_COOKIE) if entry else None
    if not entry or not cookie or not entry.options.get(OPT_LOCAL_GATEWAY_PIN):
        return None
    scope = [
        entry.entry_id,
        str(coord.site_id),
        entry.data.get(CONF_EMAIL),
        cookie,
        entry.options[OPT_LOCAL_GATEWAY_PIN],
        serial,
        sorted(coord.iter_battery_serials()),
        coord.battery_has_enpower,
        coord.battery_has_encharge,
    ]
    return base64.urlsafe_b64encode(hashlib.sha256(json.dumps(scope).encode()).digest())


class MonitorCache:
    """Keep the token outside config entries, diagnostics and command state."""

    def __init__(self, store: Store[dict[str, str]]) -> None:
        self.store = store
        self._lock = _LOCKS.setdefault(store.key, asyncio.Lock())
        self._revocation_key = f"{store.key}.revoked"
        self._saved: bytes | None = None

    async def forget(self) -> None:
        async with self._lock:
            self._saved = None
            self.store.hass.data[self._revocation_key] = True
            try:
                await self.store.async_remove()
            except OSError:
                _LOGGER.warning("Could not remove local monitoring cache")
                try:
                    await self.store.async_save({})
                except OSError:
                    # Keep the revocation across reloads even on read-only storage.
                    _LOGGER.error(
                        "Could not erase cached local credential. Check storage before restarting"
                    )
                    return
            self.store.hass.data.pop(self._revocation_key, None)

    async def remember(self, coord: EnphaseCoordinator, owner: OwnerCredential) -> None:
        key = _binding(coord, owner.serial)
        if not key or not owner.usable:
            return
        view = coord.inventory_view
        if view.verified_primary_gateway_identity(require_single=True) != (
            owner.serial,
            False,
        ) or not view.supports_local_power(
            owner.serial, frozenset({"home_w", "battery_w"})
        ):
            await self.forget()
            return
        signature = hashlib.sha256(key + owner.token.encode()).digest()
        if self._saved == signature:
            return
        payload = json.dumps({"token": owner.token}).encode()
        async with self._lock:
            if key != _binding(coord, owner.serial):
                return
            try:
                await self.store.async_save(
                    {"sealed": Fernet(key).encrypt(payload).decode()}
                )
            except OSError:
                _LOGGER.warning("Could not save local monitoring cache")
            else:
                self._saved = signature
                self.store.hass.data.pop(self._revocation_key, None)

    async def load(self, coord: EnphaseCoordinator) -> OwnerCredential | None:
        if not coord.config_entry or not coord.config_entry.data.get(CONF_COOKIE):
            return None
        serial = coord.inventory_view.monitor_gateway_serial()
        if not serial:
            return None
        key = _binding(coord, serial)
        if not key:
            return None
        async with self._lock:
            if self.store.hass.data.get(self._revocation_key) is True:
                return None
            return await self._load_credential(key, serial)

    async def _load_credential(self, key: bytes, serial: str) -> OwnerCredential | None:
        try:
            saved = await self.store.async_load()
        except (
            UnsupportedStorageVersionError,
            NotImplementedError,
            OSError,
            ValueError,
            TypeError,
            KeyError,
        ):
            return None
        sealed = saved.get("sealed") if isinstance(saved, dict) else None
        if not isinstance(sealed, str):
            return None
        try:
            raw = Fernet(key).decrypt(sealed.encode())
        except InvalidToken:
            return None
        try:
            return parse_owner_token(raw, serial)
        except (ValueError, KeyError, TypeError):
            return None
