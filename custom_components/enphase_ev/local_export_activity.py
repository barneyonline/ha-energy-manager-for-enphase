"""Display the scheduler's PEL flag independently of export settings and watts."""

from __future__ import annotations


def parse_pel_active(events: object) -> bool | None:
    """Read a single unambiguous PEL flag from the flat scheduler event list."""
    if not isinstance(events, list) or len(events) % 2:
        return None
    active = None
    for index in range(0, len(events), 2):
        name, value = events[index], events[index + 1]
        if not isinstance(name, str) or not name.strip() or not isinstance(value, str):
            return None
        if name != "PEL Active":
            # A lookalike key makes even a canonical pair ambiguous.
            if "".join(name.split()).casefold() == "pelactive":
                return None
            continue
        if active is not None or value not in ("0", "1"):
            return None
        active = value == "1"
    return active


def export_activity_attributes(active: bool | None) -> dict[str, object]:
    """Omit unknown readings. An active flag alone cannot quantify curtailment."""
    return {} if active is None else {"local_pel_active": active}
