"""Demand: the daily rate, its variability, ABC / XYZ — pure.

Rules from the spec («Demand inventory and quantity logic»):
  * out-of-stock days are not zero demand — the 90-day quantity is divided by the days the item was actually in a
    usable warehouse (``stock_history``), never by 90 when it was missing part of the time;
  * returns are already netted (SAP invoices − credit notes); a negative net is 0;
  * one-off projects are not recurring demand — a firm customer order is ``F`` (``engine``), never part of the rate;
  * ABC by value, XYZ by variability, intermittent items flagged.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass

from aipro.models import Item
from aipro.policy import Policy


@dataclass
class Rate:
    rate: float  # units / day, before season
    sigma: float  # daily standard deviation
    history_days: int | None
    xyz: str
    intermittent: bool
    notes: list[str]


def abc_classes(items: dict[str, Item]) -> dict[str, str]:
    """A = the items making the first 80 % of 90-day sales value, B the next 15 %, C the rest (and no sales)."""
    values = {code: max(i.sales_value_90d or (i.sold_90d * (i.avg_price or 0)), 0.0) for code, i in items.items()}
    total = sum(values.values())
    out: dict[str, str] = {}
    running = 0.0
    for code, value in sorted(values.items(), key=lambda kv: (-kv[1], kv[0])):
        if total <= 0 or value <= 0:
            out[code] = "C"
            continue
        share_before = running / total
        out[code] = "A" if share_before < 0.80 else "B" if share_before < 0.95 else "C"
        running += value
    return out


def xyz_class(weekly: list[float]) -> tuple[str, float | None, bool]:
    """(X/Y/Z, coefficient of variation, intermittent). Fewer than four weeks → Z, unknown."""
    if len(weekly) < 4:
        return "Z", None, False
    mean = statistics.fmean(weekly)
    zero_share = sum(1 for w in weekly if w <= 0) / len(weekly)
    if mean <= 0:
        return "Z", None, True
    cv = statistics.pstdev(weekly) / mean
    cls = "X" if cv < 0.5 else "Y" if cv < 1.0 else "Z"
    return cls, cv, zero_share >= 0.5


def daily_rate(item: Item, policy: Policy) -> Rate:
    notes: list[str] = []
    sold = max(item.sold_90d - item.one_off_90d - item.promo_sold, 0.0)
    if item.one_off_90d > 0:
        notes.append("ONE_OFF_EXCLUDED")
    if item.promo_days:
        notes.append("PROMO_EXCLUDED")
    elif item.promo_uncovered:
        notes.append("PROMO_IN_HISTORY")
    days = item.in_stock_days_90d
    if days is None:
        days_used = max(90 - item.promo_days, 1)
        notes.append("NO_STOCK_HISTORY")
    else:
        floor = int(policy.get("min_history_days"))
        if days < floor:
            notes.append("SHORT_HISTORY")
        days_used = max(days - item.promo_days, floor, 1)
    rate = sold / days_used if sold > 0 else 0.0
    xyz, _cv, intermittent = xyz_class(item.weekly_sales)
    if intermittent:
        notes.append("INTERMITTENT")
    method = (policy.get("forecast_methods") or {}).get("intermittent" if intermittent else xyz)
    if method and method != "current":
        if len(item.daily_sales) >= 56:
            from aipro.learning import series_rate

            rate = series_rate(item.daily_sales, item.daily_instock or None, method, int(policy.get("min_history_days")))
            notes.append(f"METHOD:{method}")
        else:
            notes.append("METHOD_FALLBACK")  # the approved method needs 8 weeks of AIPRO's own history
    if len(item.weekly_sales) >= 4 and statistics.fmean(item.weekly_sales) > 0:
        sigma = statistics.pstdev(item.weekly_sales) / math.sqrt(7)
    else:
        sigma = math.sqrt(rate)  # Poisson when the weekly series is too short
    return Rate(rate=rate, sigma=sigma, history_days=days, xyz=xyz, intermittent=intermittent, notes=notes)
