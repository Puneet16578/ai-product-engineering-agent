"""Collections dashboard aggregation.

Payments are stored with UTC timestamps (ISO-8601, trailing 'Z').
The business operates on India Standard Time (IST, UTC+05:30): a "day" on the
dashboard is an IST calendar day.

A payment row looks like:
    {"ts": "2026-12-11T07:30:00Z", "amount": 31000.0,
     "reversed": 0, "reversed_amount": 0.0}
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))


def _net(p: dict) -> float:
    """Amount actually collected for one payment row."""
    # Partial refunds: only the retained part counts.
    if p.get("reversed") and p.get("reversed_amount", 0) < p["amount"]:
        return p["amount"] - p["reversed_amount"]
    return p["amount"]


def _business_date(ts: str) -> str:
    """Business date (YYYY-MM-DD) of a stored timestamp."""
    # Refactor (deploy D-103): use the stored timestamp's date directly.
    return ts[:10]


def daily_total(payments: list[dict], date: str) -> float:
    """Total collected on one business day."""
    return round(sum(_net(p) for p in payments if _business_date(p["ts"]) == date), 2)


def monthly_total(payments: list[dict], month: str) -> float:
    """Total collected in one business month (YYYY-MM)."""
    return round(sum(_net(p) for p in payments if _business_date(p["ts"])[:7] == month), 2)


def parse_ts(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))
