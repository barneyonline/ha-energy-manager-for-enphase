"""On-demand reports over complete, start-date attributed Enphase sessions."""

from __future__ import annotations

import math
import re
from datetime import date, datetime, tzinfo
from decimal import Decimal
from typing import Any

from .session_history_pages import SessionHistoryPages, parse_session_timestamp

PAGE_SIZE = 50
MAX_PAGES = 40


def _amount(value: Any) -> float | None:
    if type(value) in (float, int) and 0 <= value < 1e15 and math.isfinite(value):
        return float(value)
    return None


def _total(rows: list[dict[str, Any]], key: str) -> float | None:
    if any(row[key] is None for row in rows):
        return None
    return float(sum(Decimal(str(row[key])) for row in rows))


def _instant(value: Any) -> datetime:
    """Reject ambiguous wall times even if the daily reader can estimate them."""
    if isinstance(value, str) and not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})(?:\[UTC\])?",
        value,
    ):
        raise ValueError
    parsed = parse_session_timestamp(value)
    if parsed is None or isinstance(value, bool):
        raise ValueError
    return parsed


def _session(row: dict[str, Any], zone: tzinfo) -> dict[str, Any]:
    identity = row.get("sessionId")
    if type(identity) not in (str, int) or not re.fullmatch(
        r"[A-Za-z0-9_-]{1,128}", str(identity)
    ):
        raise ValueError
    start = _instant(row.get("startTime"))
    end = _instant(row["endTime"]) if row.get("endTime") is not None else None
    duration = row.get("activeChargeTime")
    if end is not None:
        elapsed = end.timestamp() - start.timestamp()
        if elapsed < 0:
            raise ValueError
        if type(duration) is int and duration > math.ceil(elapsed):
            duration = None
    currency = row.get("currency")
    status = row.get("sessionCostState")
    calculated = row.get("costCalculated")
    auth = row.get("authType")
    return {
        "session_id": str(identity),
        "start": start.astimezone(zone).isoformat(),
        "end": end.astimezone(zone).isoformat() if end else None,
        "energy_kwh": _amount(row.get("aggEnergyValue")),
        "active_seconds": duration if type(duration) is int and duration >= 0 else None,
        "cost": _amount(row.get("sessionCost")),
        "currency": (
            currency
            if isinstance(currency, str) and re.fullmatch("[A-Z]{3}", currency)
            else None
        ),
        "cost_status": (
            status
            if status
            in (
                "COST_CALCULATED",
                "COST_PENDING",
                "PENDING",
                "NOT_CALCULATED",
                "COST_NOT_CALCULATED",
                "FAILED",
            )
            else None
        ),
        "cost_calculated": calculated if isinstance(calculated, bool) else None,
        "authentication_type": (
            auth
            if auth in ("RFID", "APP", "PLUG_AND_CHARGE", "AUTO", "REMOTE", "MANUAL")
            else None
        ),
        "cost_final": (calculated is True or status == "COST_CALCULATED")
        and (calculated is True or calculated is None)
        and status in (None, "COST_CALCULATED"),
    }


class SessionReport:
    """Validate echoed request metadata and deduplicate before aggregation."""

    def __init__(self, start: date, end: date, zone: tzinfo) -> None:
        self.start = start
        self.end = end
        self.zone = zone
        self.period_ended = end < datetime.now(zone).date()
        self.first = f"{start.day:02}-{start.month:02}-{start.year:04}"
        self.last = f"{end.day:02}-{end.month:02}-{end.year:04}"
        self.pages = SessionHistoryPages()
        self.rows: dict[str, dict[str, Any]] = {}
        self.offset = 0

    def add(self, payload: dict[str, Any]) -> bool:
        more = self.pages.add(payload)
        data = payload["data"]
        rows = data["result"]
        expected = {
            "offset": self.offset,
            "limit": PAGE_SIZE,
            "startDate": self.first,
            "endDate": self.last,
        }
        if (
            "hasMore" not in data
            or len(rows) > PAGE_SIZE
            or any(data.get(k, v) != v for k, v in expected.items())
        ):
            raise ValueError
        before = len(self.rows)
        for raw in rows:
            session = _session(raw, self.zone)
            if self.rows.setdefault(session["session_id"], session) != session:
                raise ValueError
        if self.offset and (not rows or len(self.rows) == before):
            raise ValueError
        self.offset += len(rows)
        return more

    def result(self) -> dict[str, Any]:
        self.pages.finish()
        rows = [
            row
            for row in self.rows.values()
            if self.start.isoformat() <= row["start"][:10] <= self.end.isoformat()
        ]
        missing = sum(row["cost"] is None or not row["cost_final"] for row in rows)
        currencies = {row["currency"] for row in rows}
        currency = next(iter(currencies)) if len(currencies) == 1 else None
        closed = self.period_ended and all(row["end"] is not None for row in rows)
        complete = closed and currency is not None and missing == 0
        return {
            "sessions": rows,
            "summary": {
                "start_date": self.start.isoformat(),
                "end_date": self.end.isoformat(),
                "timezone": str(self.zone),
                "session_count": len(rows),
                "complete": closed
                and all(
                    row["energy_kwh"] is not None and row["active_seconds"] is not None
                    for row in rows
                ),
                "total_energy_kwh": _total(rows, "energy_kwh") if closed else None,
                "total_active_seconds": (
                    sum(row["active_seconds"] for row in rows)
                    if closed and all(row["active_seconds"] is not None for row in rows)
                    else None
                ),
                "total_cost": _total(rows, "cost") if complete else None,
                "currency": currency,
                "cost_complete": complete,
                "missing_or_unconfirmed_costs": missing,
                "mixed_currencies": len(currencies - {None}) > 1,
            },
        }
