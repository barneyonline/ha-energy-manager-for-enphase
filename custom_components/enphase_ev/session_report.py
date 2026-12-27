"""On-demand reports over complete, start-date attributed Enphase sessions."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, replace
from datetime import date, datetime, tzinfo
from decimal import Decimal
from typing import Any

from homeassistant.generated.currencies import ACTIVE_CURRENCIES, HISTORIC_CURRENCIES

from .scalar_helpers import coerce_binary_bool
from .session_history_pages import SessionHistoryPages, parse_session_timestamp

PAGE_SIZE = 50
MAX_PAGES = 40


@dataclass(frozen=True, slots=True)
class ReportPeriod:
    """Inclusive calendar range in the site's reported timezone."""

    start: date
    end: date
    zone: tzinfo


@dataclass(frozen=True, slots=True)
class HistoryPage:
    """Identify a single charger-scoped POST and validate provider echoes."""

    first: str
    last: str
    zone: str | None
    offset: int = 0
    limit: int = PAGE_SIZE

    def matches(self, data: dict[str, Any]) -> bool:
        expected = {
            "offset": self.offset,
            "limit": self.limit,
            "startDate": self.first,
            "endDate": self.last,
            "timezone": self.zone,
        }
        return all(
            type(data.get(k, v)) is type(v) and data.get(k, v) == v
            for k, v in expected.items()
        )


def _amount(value: Any, *, signed: bool = False) -> float | None:
    if (
        isinstance(value, str)
        and len(value) <= 64
        and re.fullmatch(
            r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,2})?",
            value.strip(),
        )
    ):
        value = float(value)
    if type(value) in (float, int) and abs(value) < 1e15 and (signed or value >= 0):
        return float(value)
    return None


def _total(rows: list[dict[str, Any]], key: str) -> float | None:
    if any(row[key] is None for row in rows):
        return None
    return float(sum(Decimal(str(row[key])) for row in rows))


def _instant(value: Any) -> datetime:
    """Reject ambiguous wall times even if the daily reader can estimate them."""
    if isinstance(value, str) and not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:(?:Z|\+00:00)(?:\[UTC\])?|[+-](?:[01]\d|2[0-3]):[0-5]\d)",
        value,
    ):
        raise ValueError
    parsed = parse_session_timestamp(value)
    if parsed is None or isinstance(value, bool):
        raise ValueError
    return parsed


def _session(
    row: dict[str, Any], zone: tzinfo, requested_at: datetime
) -> tuple[date, dict[str, Any]]:
    identity = row.get("sessionId")
    if type(identity) not in (str, int) or not re.fullmatch(
        r"[A-Za-z0-9_-]{1,128}", str(identity)
    ):
        raise ValueError
    start = _instant(row.get("startTime"))
    end = _instant(row["endTime"]) if row.get("endTime") is not None else None
    if (end or start).timestamp() > requested_at.timestamp():
        raise ValueError
    seconds = _amount(row.get("activeChargeTime"))
    duration = int(seconds) if seconds is not None and seconds.is_integer() else None
    if end is not None:
        elapsed = end.timestamp() - start.timestamp()
        if elapsed < 0:
            raise ValueError
        if duration is not None and duration > math.ceil(elapsed):
            duration = None
    currency = row.get("currency")
    status = row.get("sessionCostState")
    raw_calculated = row.get("costCalculated")
    calculated = coerce_binary_bool(raw_calculated)
    auth = row.get("authType")
    local_start = start.astimezone(zone)
    # Include the offset in equality checks across the two folds of the same hour.
    return local_start.date(), {
        "session_id": str(identity),
        "start": local_start.isoformat(),
        "end": end.astimezone(zone).isoformat() if end else None,
        "energy_kwh": _amount(row.get("aggEnergyValue")),
        "active_seconds": duration if duration is not None and duration >= 0 else None,
        "cost": _amount(row.get("sessionCost"), signed=True),
        "currency": (
            currency
            if isinstance(currency, str)
            and currency not in ("XXX", "XTS")
            and (currency in ACTIVE_CURRENCIES or currency in HISTORIC_CURRENCIES)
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
                "estimated",
                "ESTIMATED",
            )
            else None
        ),
        "cost_calculated": calculated,
        "authentication_type": (
            auth
            if auth in ("RFID", "APP", "PLUG_AND_CHARGE", "AUTO", "REMOTE", "MANUAL")
            else None
        ),
        "cost_final": (calculated is True or status == "COST_CALCULATED")
        and (calculated is True or raw_calculated is None)
        and status in (None, "COST_CALCULATED"),
    }


def _api_date(day: date) -> str:
    return f"{day.day:02}-{day.month:02}-{day.year:04}"


class SessionReport:
    """Validate echoed request metadata and deduplicate before aggregation."""

    def __init__(self, period: ReportPeriod) -> None:
        self.period = period
        self.period_ended = period.end < datetime.now(period.zone).date()
        self.request = HistoryPage(
            _api_date(period.start),
            _api_date(period.end),
            str(period.zone),
        )
        self.pages = SessionHistoryPages()
        self.rows: dict[str, tuple[date, dict[str, Any]]] = {}

    def add(self, payload: dict[str, Any], started: datetime) -> bool:
        self.period_ended &= (
            self.period.end < started.astimezone(self.period.zone).date()
        )
        more = self.pages.add(payload)
        data = payload["data"]
        rows = data["result"]
        if (
            "hasMore" not in data
            or len(rows) > self.request.limit
            or not self.request.matches(data)
        ):
            raise ValueError
        before = len(self.rows)
        for raw in rows:
            day, session = _session(raw, self.period.zone, started)
            record = (day, session)
            if self.rows.setdefault(session["session_id"], record) != record:
                raise ValueError
        if self.request.offset and (not rows or len(self.rows) == before):
            raise ValueError
        self.request = replace(self.request, offset=self.request.offset + len(rows))
        return more

    def result(self) -> dict[str, Any]:
        self.pages.finish()
        rows = [
            row
            for day, row in self.rows.values()
            if self.period.start <= day <= self.period.end
        ]
        missing = sum(row["cost"] is None or not row["cost_final"] for row in rows)
        currencies = {row["currency"] for row in rows}
        currency = next(iter(currencies)) if len(currencies) == 1 else None
        closed = self.period_ended and all(row["end"] is not None for row in rows)
        cost_complete = closed and currency is not None and missing == 0
        return {
            "sessions": rows,
            "summary": {
                "start_date": self.period.start.isoformat(),
                "end_date": self.period.end.isoformat(),
                "timezone": str(self.period.zone),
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
                "total_cost": _total(rows, "cost") if cost_complete else None,
                "currency": currency,
                "cost_complete": cost_complete,
                "missing_or_unconfirmed_costs": missing,
                "mixed_currencies": len(currencies - {None}) > 1,
            },
        }
