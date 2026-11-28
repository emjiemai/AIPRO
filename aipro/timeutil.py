"""Time: stored in UTC, shown and reasoned about in Tashkent time (Asia/Tashkent, UTC+5, no DST)."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

TASHKENT = ZoneInfo("Asia/Tashkent")


def now_local() -> datetime:
    return datetime.now(TASHKENT)


def today_local() -> date:
    return now_local().date()


def parse_sap_date(value: str | None) -> date | None:
    """``"2026-08-18"`` or ``"2026-08-18T00:00:00Z"`` → a date; None when unparseable."""
    if not value:
        return None
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None
