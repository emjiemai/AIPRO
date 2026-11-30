"""Learning that must improve measurable decisions (spec «Learning must improve measurable decisions»).

  * Every day AIPRO keeps its own copy of daily net sales per item (``aipro_sales_daily``, from SAP's sales lines;
    credit notes negative, a line pushed twice counts once) and records the forecast it would use for the next 28
    days (``aipro_forecasts``) — so later it can be compared with what really sold.
  * Every Sunday it **backtests** simple methods on that history with rolling origins (train on the 90 days before
    an origin, test on the 28 after — never a day of the future in the training): the current method (90-day
    in-stock rate), a 28-day moving average, simple exponential smoothing and Croston / SBA for intermittent items.
    Test windows where the item was out of stock more than a fifth of the days are skipped (a stock-out is not low
    demand). Results by segment (X / Y / Z / intermittent) go to ``aipro_backtests``.
  * A method is only proposed for a segment when it beats the current one by ``backtest_min_gain`` on at least
    ``backtest_min_points`` windows; the Director approves the proposal (``proposals.py``) and it becomes policy
    ``forecast_methods`` — a new policy version, so the previous one is the rollback. AIPRO never switches itself.
  * The latest backtest's error per segment lowers the confidence of lines in that segment.

Pure functions (``series_rate``, ``backtest``, ``pick``, ``daily_totals``) are tested offline; the rest reads and writes.
No model library: the methods are a few lines each and their numbers are fully explainable.
"""

from __future__ import annotations

import statistics
import uuid
from datetime import date, datetime, timedelta
from typing import Any

from aipro.log import setup_logging

log = setup_logging("aipro-learning")

METHODS = ("current", "ma28", "ses", "croston")
HORIZON = 28
TRAIN = 90
STEP = 7
SES_ALPHA = 0.1
CROSTON_ALPHA = 0.1
MAX_STOCKOUT_SHARE = 0.2


# ------------------------------------------------------------------------------------------------ pure

def daily_totals(lines: list[dict[str, Any]], headers: list[dict[str, Any]]) -> dict[tuple[date, str], float]:
    """SAP sales lines → net quantity per (day, item); credit notes (ObjType 14) negative; a line pushed twice once."""
    from aipro.snapshot import _day, _int, _num

    when = {(str(h.get("ObjType") or "13"), _int(h.get("DocEntry"))): _day(h.get("DocDate")) for h in headers}
    seen: set[tuple[str, int, int]] = set()
    out: dict[tuple[date, str], float] = {}
    for r in lines:
        key = (str(r.get("ObjType") or "13"), _int(r.get("DocEntry")), _int(r.get("LineNum")))
        if key in seen:
            continue
        seen.add(key)
        code = str(r.get("ItemCode") or "").strip()
        day = _day(r.get("DocDate")) or when.get(key[:2])
        if not code or day is None:
            continue
        qty = _num(r.get("Quantity")) * (-1 if key[0] == "14" else 1)
        out[(day, code)] = out.get((day, code), 0.0) + qty
    return out


def segment(daily: list[float]) -> str:
    """X / Y / Z by weekly variability, or «intermittent» (half the weeks without a sale)."""
    from aipro.demand import xyz_class

    weeks = [sum(daily[i:i + 7]) for i in range(max(len(daily) - 7 * (len(daily) // 7), 0), len(daily), 7)]
    cls, _cv, intermittent = xyz_class([max(w, 0.0) for w in weeks])
    return "intermittent" if intermittent else cls


def series_rate(daily: list[float], instock: list[bool] | None, method: str, floor_days: int = 14) -> float:
    """Units per day from a daily series (oldest first). Days out of stock are left out of every method."""
    pairs = [(max(q, 0.0), True if instock is None else bool(instock[i])) for i, q in enumerate(daily)]
    usable = [q for q, ok in pairs if ok]
    if not usable:
        return 0.0
    if method == "current":
        return sum(usable[-90:]) / max(len(usable[-90:]), floor_days)
    if method == "ma28":
        last = [q for q, ok in pairs[-HORIZON:] if ok]
        return sum(last) / max(len(last), 7)
    if method == "ses":
        level = statistics.fmean(usable[:14])
        for q in usable[14:]:
            level = SES_ALPHA * q + (1 - SES_ALPHA) * level
        return max(level, 0.0)
    if method == "croston":
        size = interval = None
        gap = 1
        for q in usable:
            if q > 0:
                size = q if size is None else CROSTON_ALPHA * q + (1 - CROSTON_ALPHA) * size
                interval = gap if interval is None else CROSTON_ALPHA * gap + (1 - CROSTON_ALPHA) * interval
                gap = 1
            else:
                gap += 1
        if size is None or not interval:
            return 0.0
        return (1 - CROSTON_ALPHA / 2) * size / interval  # SBA bias correction
    raise ValueError(f"unknown method: {method}")


def backtest(series: dict[str, tuple[list[float], list[bool] | None]], *, horizon: int = HORIZON, train: int = TRAIN,
             step: int = STEP) -> dict[tuple[str, str], dict[str, float]]:
    """Rolling-origin test of every method: (method, segment) → {n, wape, bias, mae}. «all» is every segment."""
    errs: dict[tuple[str, str], list[tuple[float, float]]] = {}
    for _code, (daily, instock) in series.items():
        n = len(daily)
        for origin in range(train, n - horizon + 1, step):
            test_mask = instock[origin:origin + horizon] if instock else None
            if test_mask and sum(1 for ok in test_mask if not ok) > MAX_STOCKOUT_SHARE * horizon:
                continue
            actual = sum(max(q, 0.0) for q in daily[origin:origin + horizon])
            hist, mask = daily[origin - train:origin], (instock[origin - train:origin] if instock else None)
            seg = segment(hist)
            for m in METHODS:
                forecast = series_rate(hist, mask, m) * horizon
                for s in (seg, "all"):
                    errs.setdefault((m, s), []).append((forecast, actual))
    out = {}
    for key, pairs in errs.items():
        total = sum(a for _f, a in pairs)
        abs_err = sum(abs(f - a) for f, a in pairs)
        out[key] = {"n": len(pairs), "mae": round(abs_err / len(pairs), 4),
                    "wape": round(abs_err / total, 4) if total > 0 else None,
                    "bias": round(sum(f - a for f, a in pairs) / total, 4) if total > 0 else None}
    return out


def pick(results: dict[tuple[str, str], dict[str, float]], min_gain: float, min_points: int) -> dict[str, dict]:
    """Per segment, the method that beats «current» by ``min_gain`` (relative WAPE) on ≥ ``min_points`` windows:
    {segment: {method, wape, current_wape, n}}. Nothing when no method clearly wins."""
    out = {}
    for seg in sorted({s for _m, s in results if s != "all"}):
        cur = results.get(("current", seg))
        if not cur or cur["wape"] is None or cur["n"] < min_points:
            continue
        best = None
        for m in METHODS[1:]:
            r = results.get((m, seg))
            if r and r["wape"] is not None and r["n"] >= min_points and r["wape"] < cur["wape"] * (1 - min_gain):
                if best is None or r["wape"] < best[1]["wape"]:
                    best = (m, r)
        if best:
            out[seg] = {"method": best[0], "wape": best[1]["wape"], "current_wape": cur["wape"], "n": best[1]["n"]}
    return out


def series_for(rows: list[dict[str, Any]], history: list[tuple[date, str, float]] | None, start: date,
               end: date) -> dict[str, tuple[list[float], list[bool] | None]]:
    """Daily sales rows (day, item_code, qty) + usable-stock history → item → (daily qty, in stock) from start to
    end (exclusive). Without stock history the mask is None (every day counted)."""
    days = (end - start).days
    daily: dict[str, list[float]] = {}
    for r in rows:
        i = (r["day"] - start).days
        if 0 <= i < days:
            daily.setdefault(r["item_code"], [0.0] * days)[i] += float(r["qty"] or 0)
    masks: dict[str, list[bool]] | None = None
    if history:
        masks = {}
        for day, code, qty in history:
            i = (day - start).days
            if 0 <= i < days and qty > 0 and code in daily:
                masks.setdefault(code, [False] * days)[i] = True
    return {c: (v, (masks.get(c, [False] * days) if masks is not None else None)) for c, v in daily.items()}


# ------------------------------------------------------------------------------------------------ database

async def store_daily_sales(lines: list[dict[str, Any]], headers: list[dict[str, Any]]) -> int:
    """The days present in SAP's latest sales push replace AIPRO's copy of those days."""
    from aipro.db import transaction

    totals = daily_totals(lines, headers)
    days = sorted({d for d, _c in totals})
    if not days:
        return 0
    async with transaction() as cur:
        await cur.execute("DELETE FROM aipro_sales_daily WHERE day = ANY(%s)", (days,))
        await cur.executemany("INSERT INTO aipro_sales_daily (day, item_code, qty) VALUES (%s, %s, %s)",
                              [(d, c, q) for (d, c), q in sorted(totals.items())])
    return len(totals)


async def daily_rows(since: date) -> list[dict[str, Any]]:
    from aipro.db import fetch_all

    return await fetch_all("SELECT day, item_code, qty FROM aipro_sales_daily WHERE day >= %s", (since,))


async def record_forecasts(snap: Any, pol: Any, made_on: date) -> int:
    """The forecast AIPRO would use today for every item that sold in 90 days (28 days ahead, production method)."""
    from aipro import demand
    from aipro.db import transaction

    rows = []
    for item in snap.items.values():
        if item.sold_90d <= 0:
            continue
        r = demand.daily_rate(item, pol)
        method = next((n.split(":", 1)[1] for n in r.notes if n.startswith("METHOD:")), "current")
        rows.append((made_on, item.code, method, HORIZON, round(r.rate, 6), round(r.rate * HORIZON, 4),
                     "intermittent" if r.intermittent else r.xyz))
    if not rows:
        return 0
    async with transaction() as cur:
        await cur.executemany(
            """INSERT INTO aipro_forecasts (made_on, item_code, method, horizon_days, rate, forecast_qty, segment)
               VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""", rows)
    return len(rows)


async def latest_backtest() -> dict[str, float]:
    """segment → WAPE of the method in use (current) from the newest backtest — for the confidence score."""
    from aipro.db import fetch_all

    rows = await fetch_all(
        """SELECT segment, wape FROM aipro_backtests
           WHERE run_on = (SELECT max(run_on) FROM aipro_backtests) AND method = 'current' AND wape IS NOT NULL""")
    return {r["segment"]: float(r["wape"]) for r in rows}


async def run_backtest(today: date) -> dict[str, Any]:
    from aipro import mgmg, policy
    from aipro.db import transaction

    start = today - timedelta(days=400)
    rows = await daily_rows(start)
    try:
        hist = [(h["day"], h["item_code"], float(h["on_hand"] or 0)) for h in await mgmg.stock_history(start, today)]
    except Exception as exc:  # noqa: BLE001 — without stock history every day counts (said in the result)
        log.warning("Backtest without stock history: {}", type(exc).__name__)
        hist = None
    results = backtest(series_for(rows, hist, start, today))
    pol = await policy.load()
    candidates = pick(results, float(pol.get("backtest_min_gain")), int(pol.get("backtest_min_points")))
    async with transaction() as cur:
        await cur.execute("DELETE FROM aipro_backtests WHERE run_on = %s", (today,))
        await cur.executemany(
            """INSERT INTO aipro_backtests (run_on, method, segment, n, wape, bias, mae) VALUES (%s, %s, %s, %s, %s,
               %s, %s)""", [(today, m, s, r["n"], r["wape"], r["bias"], r["mae"]) for (m, s), r in results.items()])
    from aipro import proposals

    for seg, c in candidates.items():
        if (pol.get("forecast_methods") or {}).get(seg) != c["method"]:
            await proposals.propose(
                "forecast_method", f"forecast_methods.{seg}", c["method"],
                {"segment": seg, "wape_new": c["wape"], "wape_current": c["current_wape"], "windows": c["n"]})
    return {"windows": max((r["n"] for (m, s), r in results.items() if s == "all"), default=0),
            "candidates": len(candidates)}


def drifted(pairs: list[tuple[float, float]], tested_wape: float | None, ratio: float, min_points: int) -> bool:
    """Whether the forecasts of 28 days ago missed clearly more than the backtest promised. Pure."""
    sold = sum(a for _f, a in pairs)
    if tested_wape is None or tested_wape <= 0 or len(pairs) < min_points or sold <= 0:
        return False
    return sum(abs(f - a) for f, a in pairs) / sold > ratio * tested_wape


async def drift_check(today: date) -> bool:
    """The daily look at the last finished forecasts; True = the backtest should run now, not on Sunday."""
    from aipro import policy
    from aipro.db import fetch_all

    made = (await fetch_all("SELECT max(made_on) AS d FROM aipro_forecasts WHERE made_on <= %s",
                            (today - timedelta(days=HORIZON),)))[0]["d"]
    last = (await fetch_all("SELECT max(run_on) AS d FROM aipro_backtests"))[0]["d"]
    if made is None or last is None or (today - last).days < 3:
        return False
    rows = await fetch_all(
        """SELECT f.forecast_qty, coalesce(sum(s.qty), 0) AS sold FROM aipro_forecasts f
           LEFT JOIN aipro_sales_daily s ON s.item_code = f.item_code AND s.day >= f.made_on AND s.day < f.made_on + 28
           WHERE f.made_on = %s GROUP BY f.item_code, f.method, f.horizon_days, f.forecast_qty""", (made,))
    tested = await fetch_all("""SELECT wape FROM aipro_backtests WHERE run_on = %s AND method = 'current'
                                AND segment = 'all'""", (last,))
    pol = await policy.load()
    return drifted([(float(r["forecast_qty"]), float(r["sold"])) for r in rows],
                   float(tested[0]["wape"]) if tested and tested[0]["wape"] is not None else None,
                   float(pol.get("drift_ratio")), int(pol.get("backtest_min_points")))


async def daily(now: datetime, run_id: uuid.UUID) -> dict[str, Any]:
    """06:00: AIPRO's copy of yesterday's sales, and today's forecasts."""
    from aipro import mgmg, policy, snapshot

    lines, _ = await mgmg.sap_latest("sales_lines")
    heads, _ = await mgmg.sap_latest("sales")
    stored = await store_daily_sales(lines, heads)
    snap = await snapshot.load(run_id, with_cash=False)
    pol = await policy.load()
    recorded = await record_forecasts(snap, pol, now.date())
    from aipro import proposals

    one_offs = await proposals.one_offs(lines, heads, snap, pol)
    out: dict[str, Any] = {"sales_rows": stored, "forecasts": recorded, "one_offs": one_offs}
    if now.weekday() != 6 and await drift_check(now.date()):  # Sunday tests anyway
        out["drift_backtest"] = await run_backtest(now.date())
    return out
