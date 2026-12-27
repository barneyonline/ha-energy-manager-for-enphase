"""Fresh battery inventory and local attribution for schedule actions."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import asdict, dataclass
import re
from collections.abc import Mapping, Callable, Awaitable
from contextlib import nullcontext
from weakref import WeakValueDictionary
from typing import TYPE_CHECKING, Any, TypedDict, NotRequired

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util import dt as dt_util

from .battery_schedule_editor import (
    SCHEDULE_TYPE_KEYS,
    BatteryScheduleRecord,
    battery_schedule_inventory,
)
from .const import DOMAIN
from .control_values import (
    schedule_fields,
    schedule_family_enabled,
    schedule_summary_settled,
)
from .runtime_helpers import coerce_optional_int
from .scalar_helpers import coerce_binary_bool
from .storage import AcknowledgedStore

if TYPE_CHECKING:
    from .battery_runtime import BatteryRuntime

SCHEDULE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")
type SchedulePayload = dict[str, Any]


class ScheduleDraft(TypedDict):
    """Validated values supplied by the service caller."""

    schedule_type: str
    start_time: str
    end_time: str
    limit: int
    days: list[int]


class ScheduleWindow(ScheduleDraft):
    """Submitted window used for ownership comparisons."""

    timezone: str
    enabled: bool


class ScheduleFields(TypedDict):
    schedule_id: str
    schedule_type: str
    start_time: str
    end_time: str
    limit: int | None
    days: list[int]
    timezone: str | None
    enabled: bool | None


class ScheduleRow(ScheduleFields):
    status: str | None
    ownership: SchedulePayload | None


class ScheduleFamily(TypedDict):
    enabled: bool | None
    status: str | None
    count: int
    schedules: list[ScheduleRow]


class ScheduleInventory(TypedDict):
    authoritative: bool
    refreshed_at: str
    any_schedule_pending: bool | None
    families: dict[str, ScheduleFamily]
    supports_schedule_refresh: bool
    supports_schedule_create_response: bool
    supports_schedule_ownership: bool
    supports_individual_schedule_toggle: bool
    supports_native_schedule_expiry: bool


class JournalEntry(TypedDict):
    site_id: str
    owner: str | None
    external_id: str | None
    created_at: str
    expected: ScheduleWindow
    schedule_id: NotRequired[str]
    unverified: NotRequired[bool]
    seen: NotRequired[bool]
    modified: NotRequired[bool]
    removed: NotRequired[bool]
    completed: NotRequired[bool]


def schedule_entry_lock(hass: HomeAssistant, entry_id: str) -> asyncio.Lock:
    """Serialize journal transactions across reloads and config entry removal."""
    locks: WeakValueDictionary[str, asyncio.Lock] = hass.data.setdefault(
        f"{DOMAIN}_schedule_entry_locks", WeakValueDictionary()
    )
    lock = locks.get(entry_id) or asyncio.Lock()
    locks[entry_id] = lock
    return lock


def pending_schedule_journals(
    hass: HomeAssistant,
) -> dict[str, dict[str, JournalEntry]]:
    """Retain unacknowledged changes across reloads under the entry lock."""
    journals: dict[str, dict[str, JournalEntry]] = hass.data.setdefault(
        f"{DOMAIN}_pending_schedule_journals", {}
    )
    return journals


def ownership_store(hass: HomeAssistant, entry_id: str) -> AcknowledgedStore:
    return AcknowledgedStore(
        hass, 1, f"{DOMAIN}.schedule_ownership.{entry_id}", private=True
    )


def schedule_data_unavailable() -> HomeAssistantError:
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="battery_settings_updates_unavailable",
    )


def _status(source: SchedulePayload) -> str | None:
    value = source.get("scheduleStatus")
    if value is not None and not isinstance(value, str):
        raise schedule_data_unavailable()
    return (value or "").strip().lower() or None


def _schedule_id(value: object) -> str | None:
    text = str(value).strip()
    return text if type(value) in (int, str) and SCHEDULE_ID.fullmatch(text) else None


def _invalid_flags(item: SchedulePayload, *, allow_null: bool) -> bool:
    """A null readback is unknown. An explicit null echo cannot prove ownership."""
    return any(
        key in item
        and (item[key] is not None or not allow_null)
        and coerce_binary_bool(item[key]) is None
        for key in ("isEnabled", "isDeleted")
    )


def _validate_timezone(item: SchedulePayload) -> None:
    zone = item.get("timezone")
    if zone is not None and (not isinstance(zone, str) or not zone.strip()):
        raise schedule_data_unavailable()


def _window(
    item: SchedulePayload,
    *,
    family: SchedulePayload | None = None,
    report: SchedulePayload | None = None,
) -> SchedulePayload:
    """Normalize present fields without substituting defaults for missing ones."""
    _validate_timezone(item)
    if "days" in item:
        days = item["days"]
        if (
            not isinstance(days, list)
            or not days
            or not all(coerce_optional_int(d) in range(1, 8) for d in days)
        ):
            raise schedule_data_unavailable()
    fields = schedule_fields(item, family=family, report=report)
    if any(k in fields and fields[k] is None for k in ("start_time", "end_time")):
        raise schedule_data_unavailable()
    if item.get("limit") is not None and fields["limit"] not in range(101):
        raise schedule_data_unavailable()
    if "scheduleType" in item:
        fields["schedule_type"] = str(item["scheduleType"]).strip().lower()
    return fields


def _validate_inventory_row(item: SchedulePayload, seen: set[str]) -> str:
    sid = _schedule_id(item["scheduleId"])
    if not sid or sid in seen or _invalid_flags(item, allow_null=True):
        raise schedule_data_unavailable()
    seen.add(sid)
    return sid


def _inventory_fields(
    sid: str,
    key: str,
    item: SchedulePayload,
    family: SchedulePayload,
    payload: SchedulePayload,
) -> ScheduleFields:
    fields = _window(item, family=family, report=payload)
    if (
        fields.get("schedule_type", key) != key
        or not {"days", "start_time", "end_time"} <= fields.keys()
        or fields["start_time"] == fields["end_time"]
    ):
        raise schedule_data_unavailable()
    return ScheduleFields(
        schedule_id=sid,
        schedule_type=key,
        start_time=fields["start_time"],
        end_time=fields["end_time"],
        days=fields["days"],
        limit=fields.get("limit"),
        timezone=fields.get("timezone"),
        enabled=fields.get("enabled"),
    )


def _differs(row: Mapping[str, object], expected: ScheduleWindow) -> bool:
    return any(row.get(k) is not None and row[k] != v for k, v in expected.items())


def _schedule_pending(payload: SchedulePayload) -> bool | None:
    """Any pending family or row overrides an absent or stale summary flag."""
    for key in SCHEDULE_TYPE_KEYS:
        family = payload.get(key)
        if isinstance(family, dict) and (
            _status(family) == "pending"
            or any(_status(item) == "pending" for item in family.get("details", []))
        ):
            return True
    return coerce_binary_bool(payload.get("anySchedulePending"))


def _schedule_inventory_response(
    payload: SchedulePayload, settings: SchedulePayload | None
) -> ScheduleInventory:
    """Project the validated, filtered read without using editor defaults."""
    _validate_timezone(payload)
    authoritative = settings is not None
    settings = settings or {}
    families: dict[str, ScheduleFamily] = {}
    pending = coerce_binary_bool(payload.get("anySchedulePending"))
    for key in SCHEDULE_TYPE_KEYS:
        if not authoritative and key not in payload:
            continue
        family = payload.get(key)
        if not isinstance(family, dict):
            raise schedule_data_unavailable()
        _validate_timezone(family)
        rows: list[ScheduleRow] = []
        status = _status(family)
        for item in family.get("details", []):
            sid = str(item["scheduleId"])
            fields = _inventory_fields(sid, key, item, family, payload)
            entry_status = _status(item)
            rows.append(
                ScheduleRow(
                    **fields,
                    status=entry_status,
                    ownership=None,
                )
            )
        families[key] = ScheduleFamily(
            enabled=schedule_family_enabled(settings, key),
            status=status,
            count=len(rows),
            schedules=rows,
        )
    return ScheduleInventory(
        authoritative=authoritative,
        refreshed_at=dt_util.utcnow().isoformat(),
        any_schedule_pending=pending,
        families=families,
        supports_schedule_refresh=True,
        supports_schedule_create_response=True,
        supports_schedule_ownership=True,
        supports_individual_schedule_toggle=False,
        supports_native_schedule_expiry=False,
    )


@dataclass(frozen=True, slots=True)
class ScheduleReservations:
    """IDs and windows reserved by the last accepted schedule inventory."""

    reported_ids: frozenset[str] = frozenset()
    pending_deletions: tuple[BatteryScheduleRecord, ...] = ()
    live_windows: tuple[BatteryScheduleRecord, ...] = ()
    requires_summary: bool = False

    def reconcile(
        self,
        previous: ScheduleReservations,
        live: tuple[BatteryScheduleRecord, ...],
        *,
        payload: SchedulePayload,
    ) -> ScheduleReservations:
        """Retain each distinct missing window until the cloud settles."""
        pending = coerce_binary_bool(payload.get("anySchedulePending"))
        requires_summary = self.requires_summary or previous.requires_summary
        summary_settled = schedule_summary_settled(payload)
        # Older reports omit the global flag and acknowledge each family
        # separately. Never release a family absent from a partial response.
        settled = {
            key
            for key in SCHEDULE_TYPE_KEYS
            if key in payload
            and (
                summary_settled
                or (
                    pending is None
                    and not requires_summary
                    and _status(payload[key]) == "active"
                )
            )
        }

        def window(
            row: BatteryScheduleRecord,
        ) -> tuple[str, str, str, str, tuple[int, ...]]:
            return (
                row.schedule_type,
                row.schedule_id,
                row.start_time,
                row.end_time,
                tuple(row.days),
            )

        current = {window(row) for row in live}
        missing = {
            window(row): row
            for row in (
                *previous.live_windows,
                *previous.pending_deletions,
                *self.pending_deletions,
            )
            if row.schedule_type not in settled and window(row) not in current
        }
        ids = self.reported_ids.union(row.schedule_id for row in missing.values())
        return ScheduleReservations(
            ids, tuple(missing.values()), live, requires_summary
        )


def schedule_reservations(
    hass: HomeAssistant,
) -> dict[str, dict[str, ScheduleReservations]]:
    """Keep unresolved windows across reloads, scoped by config entry and site."""
    entries: dict[str, dict[str, ScheduleReservations]] = hass.data.setdefault(
        f"{DOMAIN}_schedule_reservations", {}
    )
    return entries


async def async_clear_schedule_entry(hass: HomeAssistant, entry_id: str) -> None:
    """Remove local schedule state after outstanding journal transactions finish."""
    async with schedule_entry_lock(hass, entry_id):
        await ownership_store(hass, entry_id).async_remove()
        pending_schedule_journals(hass).pop(entry_id, None)
        schedule_reservations(hass).pop(entry_id, None)


class BatteryScheduleActions:
    """Serialize service reads and creates, including the local request journal."""

    def __init__(self, runtime: BatteryRuntime) -> None:
        self.runtime = runtime
        self._local_lock = asyncio.Lock()
        self.records: dict[str, JournalEntry] = {}
        self.rows: dict[str, ScheduleRow] = {}
        self._local_reservations = ScheduleReservations()

    @property
    def _config_entry_id(self) -> str | None:
        entry = getattr(self.runtime.coordinator, "config_entry", None)
        return str(entry.entry_id) if entry is not None else None

    @property
    def reservations(self) -> ScheduleReservations:
        coord = self.runtime.coordinator
        entry_id = self._config_entry_id
        if entry_id is None:
            return self._local_reservations
        return (
            schedule_reservations(coord.hass)
            .get(entry_id, {})
            .get(coord.site_id, ScheduleReservations())
        )

    def prepare_inventory(
        self, payload: SchedulePayload, settings: SchedulePayload | None
    ) -> tuple[SchedulePayload, ScheduleReservations, ScheduleInventory | None]:
        """Filter soft deletions once for the editor, control confirmation and actions.

        The caller has validated the original row counts. A pending deletion is
        still work in progress even though the row is no longer editable.
        """
        # A pending deletion may roll back. Its ID cannot identify a new create.
        reported_ids: set[str] = set()
        reserved: list[BatteryScheduleRecord] = []
        live = payload.copy()
        pending = _schedule_pending(payload)
        # Preserve all pending evidence before removing deleted records.
        if pending:
            live["anySchedulePending"] = True
        elif self.reservations.requires_summary:
            # Distinguish a missing acknowledgement from a legacy gateway.
            live.setdefault("anySchedulePending", None)
        for key in SCHEDULE_TYPE_KEYS:
            family = payload.get(key)
            if not family:
                continue
            details = family.get("details", [])
            remaining = []
            for item in details:
                sid = _validate_inventory_row(item, reported_ids)
                if coerce_binary_bool(item.get("isDeleted")) is not True:
                    if isinstance(item["scheduleId"], str):
                        item = dict(item, scheduleId=sid)
                    # The editor and scalar coordinator fields expect numeric limits.
                    if (limit := coerce_optional_int(item.get("limit"))) is not None:
                        item = dict(item, limit=limit)
                    remaining.append(item)
                elif pending is not False:
                    reserved.append(
                        BatteryScheduleRecord(
                            **_inventory_fields(sid, key, item, family, payload),
                            schedule_status="pending",
                        )
                    )
            if details:
                live[key] = dict(family, details=remaining)
            if len(remaining) == len(details):
                continue
            live[key] = dict(family, details=remaining, count=len(remaining))
        reservations = ScheduleReservations(
            frozenset(reported_ids),
            tuple(reserved),
            requires_summary="anySchedulePending" in payload,
        )

        inventory = None
        if settings is not None or self._config_entry_id is not None:
            result = _schedule_inventory_response(live, settings)
            if len(result["families"]) == len(SCHEDULE_TYPE_KEYS):
                inventory = result
        return live, reservations, inventory

    def accept_reservations(
        self, reservations: ScheduleReservations, payload: SchedulePayload
    ) -> None:
        """Release missing windows only for families reporting settlement."""
        coord = self.runtime.coordinator
        accepted = reservations.reconcile(
            self.reservations,
            tuple(battery_schedule_inventory(coord)),
            payload=payload,
        )
        entry_id = self._config_entry_id
        if entry_id is None:
            self._local_reservations = accepted
        else:
            schedule_reservations(coord.hass).setdefault(entry_id, {})[
                coord.site_id
            ] = accepted

    def transaction(self) -> asyncio.Lock:
        """Keep the baseline, write, and reconciliation in one service operation."""
        coord = self.runtime.coordinator
        entry_id = self._config_entry_id
        if entry_id is None:
            return self._local_lock
        return schedule_entry_lock(coord.hass, entry_id)

    async def save(self) -> None:
        try:
            await self.store.async_save(self.records)
        except OSError as err:
            raise schedule_data_unavailable() from err

    def require_active(self) -> None:
        if not self.runtime.coordinator.runtime_active:
            raise schedule_data_unavailable()

    async def _load(self) -> None:
        coord = self.runtime.coordinator
        self.require_active()
        entry_id = self._config_entry_id
        if entry_id is None:
            raise schedule_data_unavailable()
        self.entry_id = entry_id
        self.store = ownership_store(coord.hass, self.entry_id)
        pending = pending_schedule_journals(coord.hass)
        if self.entry_id in pending:
            self.records = pending[self.entry_id]
        else:
            self.records = await self.store.async_load() or {}
        self.require_active()

    async def refresh(self) -> ScheduleInventory:
        async with self.transaction():
            return await self._refresh_locked()

    async def create(
        self,
        draft: ScheduleDraft,
        *,
        owner: str | None,
        external_id: str | None,
        return_response: bool,
        validate: Callable[[], Awaitable[None]],
    ) -> SchedulePayload | None:
        """Keep replay, submission and the resulting attribution in one transaction."""
        tracked = return_response or owner is not None
        async with self.transaction() if tracked else nullcontext():
            if tracked:
                await self._refresh_locked()
            else:
                await self.runtime.async_prepare_schedule_edit()
            window = ScheduleWindow(
                **draft,
                timezone=self.runtime.schedule_creation_timezone(
                    draft["schedule_type"]
                ),
                enabled=True,
            )
            request = None
            if tracked:
                request = self.request(window, owner, external_id)
                if existing := self.replay(request):
                    return existing
            self.runtime.validate_schedule_overlap(
                start_time=window["start_time"],
                end_time=window["end_time"],
                days=window["days"],
            )
            self.require_active()
            await validate()
            await self.runtime.async_create_battery_schedule(
                schedule_type=window["schedule_type"].upper(),
                start_time=window["start_time"],
                end_time=window["end_time"],
                limit=window["limit"],
                days=window["days"],
                timezone=window["timezone"],
                is_enabled=window["enabled"],
                request=request,
            )
            return await request.finish() if request else None

    async def _refresh_locked(self) -> ScheduleInventory:
        await self._load()
        result: ScheduleInventory = await self.runtime.async_schedule_snapshot()
        self.require_active()
        coord = self.runtime.coordinator
        coord.publish_enrichment(dict(coord.data or {}))
        return deepcopy(result)

    async def observe_inventory(
        self, result: ScheduleInventory, reservations: ScheduleReservations
    ) -> None:
        """Compare all observed fields, including windows hidden from the editor."""
        if not result["authoritative"]:
            await self._load()
        deleted = {
            row.schedule_id: asdict(row) for row in reservations.pending_deletions
        }
        coord = self.runtime.coordinator
        self.rows = {
            row["schedule_id"]: row
            for family in result["families"].values()
            for row in family["schedules"]
        }
        # Merge this read before retrying a failed save so later edits survive too.
        changed = self.entry_id in pending_schedule_journals(coord.hass)
        for record in self.records.values():
            if (
                record["site_id"] != coord.site_id
                or not record.get("schedule_id")
                or record.get("unverified")
            ):
                continue
            sid = record["schedule_id"]
            if sid in reservations.reported_ids and not record.get("seen"):
                record["seen"] = True
                changed = True
            row = self.rows.get(sid)
            observed = row or deleted.get(sid)
            if (
                observed
                and not record.get("modified")
                and _differs(observed, record["expected"])
            ):
                record["modified"] = True
                changed = True
            if row is None:
                if (
                    record.get("seen")
                    and result["any_schedule_pending"] is False
                    and not record.get("removed")
                ):
                    record["removed"] = True
                    changed = True
                continue
            if record.get("removed"):
                continue
            row["ownership"] = dict(
                owner=record["owner"],
                external_id=record["external_id"],
                created_at=record["created_at"],
                externally_modified=bool(record.get("modified")),
                ownership_verified=not record.get("modified")
                and all(row.get(k) is not None for k in record["expected"]),
                settings_write_completed=bool(record.get("completed")),
            )
        if changed:
            # Never let an older disk record undo a witnessed external edit.
            await self._save_observations()

    async def _save_observations(self) -> None:
        pending = pending_schedule_journals(self.runtime.coordinator.hass)
        pending[self.entry_id] = self.records
        await self.save()
        pending.pop(self.entry_id)

    def request(
        self, expected: ScheduleWindow, owner: str | None, external_id: str | None
    ) -> ScheduleRequest:
        site = self.runtime.coordinator.site_id
        key = f"{site}:{owner}:{external_id}" if owner else None
        record = JournalEntry(
            site_id=site,
            owner=owner,
            external_id=external_id,
            created_at=dt_util.utcnow().isoformat(),
            expected=expected,
        )
        before = set(self.reservations.reported_ids)
        before.update(
            entry["schedule_id"]
            for entry in self.records.values()
            if entry["site_id"] == site and entry.get("schedule_id")
        )
        return ScheduleRequest(self, key, record, before)

    def replay(self, request: ScheduleRequest) -> SchedulePayload | None:
        existing = self.records.get(request.key or "")
        if existing is None:
            return None
        sid = existing.get("schedule_id")
        if (
            existing["expected"] != request.expected
            or existing.get("modified")
            or existing.get("removed")
            or sid is None
            or sid not in self.rows
            or not existing.get("completed")
            or not (self.rows[sid]["ownership"] or {}).get("ownership_verified")
        ):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="battery_schedule_request_conflict",
            )
        return request.response(sid, "existing")

    async def persist(self, request: ScheduleRequest) -> None:
        """Persist each transition before proceeding to the next cloud write."""
        if request.key:
            self.records[request.key] = request.record.copy()
            await self.save()


class ScheduleRequest:
    """Keep an uncertain POST from being repeated after a timeout or restart."""

    def __init__(
        self,
        actions: BatteryScheduleActions,
        key: str | None,
        record: JournalEntry,
        before: set[str],
    ) -> None:
        self.actions = actions
        self.expected = record["expected"]
        self.key = key
        self.record = record
        self.before = before
        self.sid: str | None = None
        self._id_conflict = False

    async def created(self, result: object) -> None:
        """Capture the server ID before the separate family-settings write."""
        if not isinstance(result, dict):
            return
        nested = result.get("data")
        sources = [result, nested] if isinstance(nested, dict) else [result]
        ids = {
            _schedule_id(source["scheduleId"])
            for source in sources
            if "scheduleId" in source
        }
        valid_ids = {sid for sid in ids if sid is not None}
        if len(valid_ids) != 1 or not valid_ids.isdisjoint(self.before):
            # A conflicting direct ID must never be replaced by a coincidental
            # match from the inventory.
            self._id_conflict = bool(valid_ids)
            return
        sid = valid_ids.pop()
        self.sid = sid
        self.record["schedule_id"] = sid
        try:
            self.record["unverified"] = None in ids or any(
                _invalid_flags(source, allow_null=False)
                or coerce_binary_bool(source.get("isDeleted")) is True
                or any(k in source and source[k] is None for k in ("timezone", "limit"))
                or _differs(_window(source), self.expected)
                for source in sources
            )
        except HomeAssistantError:
            # Preserve identity when Enphase echoes a malformed window.
            self.record["unverified"] = True
        await self.actions.persist(self)

    async def finish(self) -> SchedulePayload:
        if self._id_conflict:
            return self.response(None, "unresolved")
        if self.sid:
            self.record["completed"] = True
            await self.actions.persist(self)
            return self.response(self.sid, "api_response")
        try:
            await self.actions._refresh_locked()
        except HomeAssistantError:
            return self.response(None, "unresolved")
        matches = [
            sid
            for sid, row in self.actions.rows.items()
            if sid not in self.before
            and all(row.get(k) == v for k, v in self.expected.items())
        ]
        if len(matches) == 1:
            return self.response(matches[0], "inventory")
        return self.response(None, "unresolved")

    def response(self, sid: str | None, source: str) -> SchedulePayload:
        row = self.actions.rows.get(sid or "")
        return dict(
            schedule_id=sid,
            schedule_type=self.expected["schedule_type"],
            id_source=source,
            status="pending" if source == "api_response" else (row and row["status"]),
            ownership_verified=bool(
                self.key
                and not self.record.get("unverified")
                and source in ("api_response", "existing")
            ),
        )
