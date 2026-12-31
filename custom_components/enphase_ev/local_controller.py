"""Read-only IQ System Controller and assigned dry-contact diagnostics."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from types import MappingProxyType
from dataclasses import dataclass, field
import time
from typing import Any, TYPE_CHECKING

from .device_types import controller_identity_source
from .parsing_helpers import envoy_serial_claims
from .sensor_snapshot_helpers import controller_last_reported

if TYPE_CHECKING:
    from .coordinator import EnphaseCoordinator

from .battery_runtime_dry_contact import (
    CONTACT_NAME_KEYS,
    TERMINALS,
    terminal_claims,
    ambiguous_device_identity,
    alias_values,
    dry_contact_identity_map,
    dry_contact_match_conflicts,
)
from .runtime_helpers import coerce_optional_text

POLL_SECONDS = 30
MAX_REPORT_AGE = 90
REPORT_CLOCK_TOLERANCE = 5
CONTACTS = "/ivp/ensemble/dry_contacts"
SETTINGS = "/ivp/ss/dry_contact_settings"


@dataclass(frozen=True, slots=True)
class Controller:
    serial: str = field(repr=False)
    reported: int
    connected: bool
    flags: tuple[str, ...]
    details: Mapping[str, str]
    received_mono: float = field(default_factory=time.monotonic, compare=False)

    def reusable(self) -> bool:
        """A recent inventory request can contain an expired device report."""
        return time.monotonic() - self.received_mono < POLL_SECONDS and self.fresh()

    def fresh(self) -> bool:
        return -REPORT_CLOCK_TOLERANCE <= time.time() - self.reported < MAX_REPORT_AGE

    def expires_in(self) -> float:
        return min(2 * POLL_SECONDS, self.reported + MAX_REPORT_AGE - time.time())


def controller_inventory(
    coord: EnphaseCoordinator,
) -> tuple[dict[str, object] | None, bool]:
    """Preserve cloud selection but reject additional physical controller claims."""
    bucket = coord.inventory_view.type_bucket("envoy") or {}
    members = bucket.get("devices")
    if not isinstance(members, list):
        return None, False
    selected = None
    alternate = None
    count = 0
    for member in members:
        if not isinstance(member, dict):
            continue
        source = controller_identity_source(member)
        if source is None:
            continue
        count += 1
        if source == "primary":
            if selected is None:
                selected = dict(member)
        else:
            alternate = dict(member)
    return selected or alternate, count == 1


def controller_report_matches(
    member: dict[str, object], serial: str, reported: int
) -> bool:
    last = controller_last_reported(member)
    return envoy_serial_claims(member) == {serial} and (
        last is None or last.timestamp() <= reported
    )


def controller(payload: Any) -> Controller | None:
    """Accept one identified controller with a bounded device report time."""
    try:
        (group,) = (item for item in payload if item["type"] == "ENPOWER")
        (device,) = group["devices"]
        serial = device["serial_num"]
        reported = device["last_rpt_date"]
        connected = device["communicating"]
        flags = device["device_status"]
    except (TypeError, ValueError, KeyError):
        return None
    if (
        not isinstance(serial, str)
        or not serial.strip()
        or type(reported) is not int
        or not 0 < reported < 10**11
        or not isinstance(connected, bool)
        or not isinstance(flags, list)
        or not all(isinstance(flag, str) and 0 < len(flag) <= 100 for flag in flags)
    ):
        return None
    details = {
        key: value
        for key in ("admin_state_str", "Enpwr_grid_mode", "mains_admin_state")
        if isinstance((value := device.get(key)), str) and 0 < len(value) <= 100
    }
    reading = Controller(
        serial.strip(), reported, connected, tuple(flags), MappingProxyType(details)
    )
    return reading if reading.fresh() else None


def _rows(payload: Any) -> dict[str, dict[str, Any]]:
    if (
        not isinstance(payload, dict)
        or payload.get("err")
        or not isinstance(payload.get("dry_contacts"), list)
    ):
        return {}
    rows = {}
    for row in payload["dry_contacts"]:
        if (
            not isinstance(row, dict)
            or (key := row.get("id")) not in TERMINALS
            or key in rows
        ):
            return {}
        rows[key] = row
    return rows


def contacts(states: object, settings: object) -> dict[str, dict[str, object]]:
    """Keep only assigned terminals. Never infer load state from relay polarity."""
    positions = _rows(states)
    result: dict[str, dict[str, object]] = {}
    for key, config in _rows(settings).items():
        position = positions.get(key, {}).get("status")
        kind = config.get("type")
        if (
            position not in ("open", "closed")
            or not isinstance(kind, str)
            or kind.strip().upper() in ("", "NONE")
        ):
            continue
        data: dict[str, object] = {"terminal": key, "relay_state": position}
        for name in (
            "mode",
            "grid_action",
            "micro_grid_action",
            "gen_action",
            "safe_state_action",
        ):
            value = config.get(name)
            if (
                isinstance(value, str)
                and value.isascii()
                and value.replace("_", "").isalnum()
                and len(value) <= 48
            ):
                data[name] = value
        for name in ("override", "manual_override"):
            flag = config.get(name)
            if isinstance(flag, bool):
                data[name] = flag
                continue
            flag = flag.lower() if isinstance(flag, str) else ""
            if flag in ("true", "false"):
                data[name] = flag == "true"
        for name, limit in (
            ("priority", 4),
            ("soc_low", 100),
            ("soc_high", 100),
            ("essential_start_time", 86400),
            ("essential_end_time", 86400),
        ):
            value = config.get(name)
            if type(value) is int and 0 <= value <= limit:
                data[name] = value
        result[key] = data
    return result


def _local_identity(row: dict[str, object]) -> dict[str, str]:
    """A category shared by all dry contacts cannot identify a physical channel."""
    identity = dry_contact_identity_map(row, coerce_optional_text)
    channel = "".join(c for c in identity.get("channel_type", "") if c.isalnum())
    if channel in {
        "drycontact",
        "drycontacts",
        "drycontactload",
        "drycontactloads",
        "load",
        "loads",
        "relay",
        "loadcontrolrelay",
    }:
        del identity["channel_type"]
    return identity


@dataclass(slots=True, eq=False)
class _Load:
    physical: set[str]
    identity: dict[str, str]
    names: frozenset[str]
    claims: set[str]
    conflicted: bool = False

    @classmethod
    def from_member(cls, member: dict[str, object]) -> _Load:
        wired = terminal_claims(member)
        return cls(
            wired,
            _local_identity(member),
            alias_values(member, (*CONTACT_NAME_KEYS, "load_name")),
            wired.copy(),
        )

    def apply_assignment(
        self, identity: dict[str, str], keys: set[str], names: frozenset[str]
    ) -> None:
        # A controller serial can be shared with a missing sibling.
        # A different load name needs direct wiring or a channel match.
        if (
            self.names
            and any(
                name not in self.names and name.upper() not in keys for name in names
            )
            and not keys.intersection(self.physical)
            and not any(
                identity.get(k) and identity[k] == self.identity.get(k)
                for k in ("channel_type", "contact_id")
            )
        ):
            self.conflicted = True
        if dry_contact_match_conflicts(self.identity, identity):
            self.conflicted = True
        self.claims.update(keys)


def match_terminals(
    members: list[dict[str, object]], settings: list[dict[str, object]]
) -> list[str | None]:
    """Compare every related settings row without the cloud display join's first-match rule."""
    if any(ambiguous_device_identity(member) for member in members) or any(
        row.get("ambiguous_device") or ambiguous_device_identity(row)
        for row in settings
    ):
        return [None] * len(members)
    loads = [_Load.from_member(member) for member in members]
    disputed: set[str] = set()
    assignments: dict[str, dict[str, str]] = {}
    for entry in settings:
        keys = terminal_claims(entry)
        preserved = entry.get("terminal_claims")
        if isinstance(preserved, tuple):
            keys.update(preserved)
        identity = _local_identity(entry)
        names = alias_values(entry, (*CONTACT_NAME_KEYS, "load_name"))
        if isinstance(extra_names := entry.get("name_claims"), tuple):
            names = names.union(extra_names)
        if load_name := coerce_optional_text(entry.get("load_name")):
            identity["name"] = load_name.casefold()
        # A load absent from inventory still has a claim on its terminal.
        for terminal in keys:
            owner = assignments.setdefault(terminal, {})
            for field_name, value in identity.items():
                if field_name == "name" and value.upper() == terminal:
                    continue
                if owner.setdefault(field_name, value) != value:
                    disputed.add(terminal)
        # A serial can rule out a match but cannot identify one load
        # among siblings sharing the controller, even with sparse inventory.
        evidence = [
            {load for load in loads if keys & load.physical},
            *({load for load in loads if name in load.names} for name in names),
            *(
                {load for load in loads if load.identity.get(key) == value}
                for key, value in identity.items()
                if key not in ("name", "serial_number")
            ),
        ]
        candidates = [group for group in evidence if group]
        if not candidates:
            continue
        related = set.intersection(*candidates)
        if not related:
            for load in set.union(*candidates):
                load.conflicted = True
        for load in related:
            load.apply_assignment(identity, keys, names)
    counts = Counter(key for load in loads for key in load.claims)
    return [
        (
            next(
                (
                    key
                    for key in load.claims
                    if counts[key] == 1 and key not in disputed
                ),
                None,
            )
            if len(load.claims) == 1 and not load.conflicted
            else None
        )
        for load in loads
    ]
