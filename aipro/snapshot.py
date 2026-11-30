"""The analysis snapshot: every input one run reads, read once and frozen (spec «Save a timestamped analysis
snapshot … Record source IDs, transformations, policy and model versions for every run»).

Authoritative source per field (spec «Data rules that prevent wrong orders»):
  stock per warehouse   SAP OITW (push ``stock_items``), faulty / brak / quarantine warehouses kept apart
  item master           SAP OITM (``products``): group, committed, on order, prices, purchasable / frozen
  sales                 SAP invoices − credit notes (``item_sales_90d``; weekly shape from ``sales_lines``).
                        Billz cheques reach SAP as A/R invoices (checked daily by billz-sap-check), so Billz is never
                        added on top — one sale counts once
  firm demand           SAP open sales-order lines (``so_open_lines``, OpenQty)
  inbound               SAP open purchase-order lines (``po_open``, OpenQty — receipts already taken off)
  in-stock days         ``stock_history`` (the daily stock picture)
  suppliers, receipts   SAP open POs + ``stock_moves`` receipts (2 years)
  supplier invoices     SAP ``ap_open`` (due date, open balance, USD)
  cash                  1C class-5000 balances (``onec.cash``), so'm
  customer deposits     ``aipro_deposits`` — entered and verified by finance, never inferred

Pure transforms (``build_items``, ``open_lines``, ``in_stock_days``, ``weekly_sales``, ``to_body`` / ``from_body``)
are tested offline; ``load`` reads the database.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import uuid
from datetime import date, datetime, timedelta
from typing import Any

from aipro.log import setup_logging
from aipro.timeutil import parse_sap_date
from aipro import demand
from aipro.models import Item, OpenLine, Snapshot, SourceInfo

log = setup_logging("aipro")

FAULTY = re.compile(r"(faulty|брак|brak|nosoz|носоз|defect|карантин|quarantine|karantin|бузуқ)", re.IGNORECASE)
DUMMY = re.compile(r"^\s*dummy|^\d{3}-M\d", re.IGNORECASE)

# Snapshot source name → the SAP push kind it comes from.
SAP_KINDS = {"sap_stock": "stock_items", "sap_products": "products", "sap_sales": "item_sales_90d",
             "sap_po": "po_open", "sap_so": "so_open_lines"}


def _num(v: Any) -> float:
    try:
        return float(v) if v not in (None, "") else 0.0
    except (TypeError, ValueError):
        return 0.0


def _day(v: Any) -> date | None:
    if v in (None, ""):
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return parse_sap_date(str(v))


def _int(v: Any) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


# ------------------------------------------------------------------------------------------------ pure transforms

def open_lines(rows: list[dict[str, Any]]) -> list[OpenLine]:
    """Open PO / SO lines; one per (DocEntry, LineNum) — a row pushed twice counts once. OpenQty, never Quantity."""
    seen: dict[tuple[int, int], OpenLine] = {}
    for r in rows:
        code = str(r.get("ItemCode") or "").strip()
        if not code or str(r.get("LineStatus") or "O") not in ("O", ""):
            continue
        qty = _num(r.get("OpenQty") if r.get("OpenQty") not in (None, "") else r.get("Quantity"))
        key = (_int(r.get("DocEntry")), _int(r.get("LineNum")))
        seen[key] = OpenLine(
            doc_entry=key[0], line_num=key[1], item_code=code, qty=qty,
            due=_day(r.get("ShipDate")) or _day(r.get("DocDueDate")), card_code=str(r.get("CardCode") or ""),
            card_name=str(r.get("CardName") or ""), doc_date=_day(r.get("DocDate")), whs=str(r.get("WhsCode") or ""),
            price=_num(r.get("Price")) or None, currency=str(r.get("Currency") or r.get("DocCur") or ""),
        )
    return [seen[k] for k in sorted(seen)]


def in_stock_days(history: list[tuple[date, str, float]], faulty_whs: set[str], today: date,
                  window: int = 90) -> dict[str, int] | None:
    """Days of the last ``window`` each item had usable stock (``history`` already holds usable warehouses only).

    Days before the history begins are counted as in stock — that gives a lower rate, the conservative side. An item
    with no row in the known days had stock on none of them (``stock_history`` keeps non-zero rows). Under 7 known
    days → None (no stock history: the rate divides by the whole window and says so)."""
    start = today - timedelta(days=window)
    first = min((d for d, _c, _q in history), default=None)
    if first is None:
        return None
    known_from = max(first, start)
    known_days = (today - known_from).days
    if known_days < 7:
        return None
    unknown = window - known_days
    totals: dict[tuple[str, date], float] = {}
    for day, code, qty in history:
        if known_from <= day < today:
            totals[(code, day)] = totals.get((code, day), 0.0) + qty
    out: dict[str, int] = {"": unknown}  # "" = an item with no row at all
    for (code, _day), qty in totals.items():
        if qty > 0:
            out[code] = out.get(code, unknown) + 1
    return out


def weekly_sales(lines: list[dict[str, Any]], headers: list[dict[str, Any]], today: date,
                 weeks: int = 6) -> dict[str, list[float]]:
    """Net quantity per item per COMPLETE week the feed covers (oldest first; today left out), credit notes negative,
    a line pushed twice once. The feed is short (SAP pushes ~14 days): weeks it doesn't reach are unknown, never zero —
    counting them as zero made every item look intermittent and inflated safety stock (found 30.11.2026). Key "" =
    the zeros of an item without sales in those weeks."""
    when = {(str(h.get("ObjType") or "13"), _int(h.get("DocEntry"))): _day(h.get("DocDate")) for h in headers}
    seen: set[tuple[str, int, int]] = set()
    days = [d for d in (_day(r.get("DocDate")) or when.get((str(r.get("ObjType") or "13"), _int(r.get("DocEntry"))))
                        for r in lines) if d is not None and d < today]
    weeks = min(weeks, (today - min(days)).days // 7) if days else 0
    out: dict[str, list[float]] = {"": [0.0] * weeks}
    for r in lines:
        obj, entry, num = str(r.get("ObjType") or "13"), _int(r.get("DocEntry")), _int(r.get("LineNum"))
        if (obj, entry, num) in seen:
            continue
        seen.add((obj, entry, num))
        code = str(r.get("ItemCode") or "").strip()
        day = _day(r.get("DocDate")) or when.get((obj, entry))
        if not code or day is None:
            continue
        age = (today - day).days - 1  # yesterday = 0: today isn't over
        if age < 0 or age >= weeks * 7:
            continue
        idx = weeks - 1 - age // 7
        qty = _num(r.get("Quantity")) * (-1 if obj == "14" else 1)
        out.setdefault(code, [0.0] * weeks)[idx] += qty
    return {k: [max(v, 0.0) for v in vals] for k, vals in out.items()}


def build_items(products: list[dict[str, Any]], stock: list[dict[str, Any]], sales90: list[dict[str, Any]],
                warehouses: list[dict[str, Any]], *, stock_days: dict[str, int] | None,
                weekly: dict[str, list[float]], po: list[OpenLine], receipts: list[tuple[str, str, date | None]]
                ) -> dict[str, Item]:
    """SAP rows → Items (usable stock summed over non-faulty warehouses)."""
    whs_names = {str(w.get("WhsCode")): str(w.get("WhsName") or "") for w in warehouses}
    items: dict[str, Item] = {}
    for p in products:
        code = str(p.get("ItemCode") or "").strip()
        if not code or DUMMY.search(code) or DUMMY.search(str(p.get("ItemName") or "")):
            continue
        if str(p.get("InvntItem") or "Y") == "N":
            continue  # services and non-stock items are never purchased through AIPRO
        items[code] = Item(
            code=code, name=str(p.get("ItemName") or ""), group=str(p.get("ItmsGrpNam") or p.get("ItmsGrpCod") or ""),
            committed=_num(p.get("IsCommited")), on_order=_num(p.get("OnOrder")),
            avg_price=_num(p.get("AvgPrice")) or None, last_price=_num(p.get("LastPurPrc")) or None,
            last_price_date=_day(p.get("LastPurDat")), min_level=_num(p.get("MinLevel")),
            max_level=_num(p.get("MaxLevel")), purchasable=str(p.get("PrchseItem") or "Y") != "N",
            frozen=str(p.get("frozenFor") or "N") == "Y",
        )
    for s in stock:
        code = str(s.get("ItemCode") or "").strip()
        item = items.get(code)
        if item is None:
            continue
        whs = str(s.get("WhsCode") or "")
        name = str(s.get("WhsName") or whs_names.get(whs, ""))
        qty = _num(s.get("OnHand"))
        if FAULTY.search(name) or FAULTY.search(whs):
            item.faulty += qty
        else:
            item.on_hand += qty
            if whs:
                item.by_whs[whs] = item.by_whs.get(whs, 0.0) + qty
        if not item.avg_price and _num(s.get("AvgPrice")):
            item.avg_price = _num(s.get("AvgPrice"))
    for s in sales90:
        item = items.get(str(s.get("ItemCode") or "").strip())
        if item is not None:
            item.sold_90d += _num(s.get("Quantity"))
            whs = str(s.get("WhsCode") or "")
            if whs:
                item.sold_by_whs[whs] = item.sold_by_whs.get(whs, 0.0) + _num(s.get("Quantity"))
            item.sales_value_90d += _num(s.get("LineTotal"))
    for code, item in items.items():
        item.in_stock_days_90d = None if stock_days is None else stock_days.get(code, stock_days[""])
        item.weekly_sales = list(weekly.get(code, weekly.get("", [])))
        item.sales_value_90d = max(item.sales_value_90d, 0.0)
    for line in po:
        if line.item_code in items and line.card_code:
            items[line.item_code].suppliers.add(line.card_code)
    for code, card, day in receipts:
        item = items.get(code)
        if item is None:
            continue
        if card:
            item.suppliers.add(card)
        if day and (item.last_receipt is None or day > item.last_receipt):
            item.last_receipt = day
    for code, cls in demand.abc_classes(items).items():
        items[code].abc = cls
    return items


def ap_overdue(rows: list[dict[str, Any]], today: date) -> float:
    """Supplier invoices already past their due date (USD). Pure."""
    total = 0.0
    for r in rows:
        balance = _num(r.get("DocTotal")) - _num(r.get("PaidToDate"))
        due = _day(r.get("DocDueDate"))
        if balance > 0 and due is not None and due < today:
            total += balance
    return round(total, 2)


def ap_overdue_by(rows: list[dict[str, Any]], today: date) -> dict[str, float]:
    """The same per supplier (CardCode). Pure."""
    out: dict[str, float] = {}
    for r in rows:
        card, due = str(r.get("CardCode") or ""), _day(r.get("DocDueDate"))
        balance = _num(r.get("DocTotal")) - _num(r.get("PaidToDate"))
        if card and balance > 0 and due is not None and due < today:
            out[card] = round(out.get(card, 0.0) + balance, 2)
    return out


def one_off_candidates(lines: list[dict[str, Any]], headers: list[dict[str, Any]], items: dict[str, Item], share: float,
                       min_qty: float) -> list[tuple[str, dict[str, Any]]]:
    """Single invoice lines so big against the item's 90 days that they look like a project, not recurring demand:
    (key, {item, day, qty, share}). Returns are ignored. Pure."""
    when = {(str(h.get("ObjType") or "13"), _int(h.get("DocEntry"))): _day(h.get("DocDate")) for h in headers}
    out, seen = [], set()
    for r in lines:
        obj, entry, num = str(r.get("ObjType") or "13"), _int(r.get("DocEntry")), _int(r.get("LineNum"))
        code, qty = str(r.get("ItemCode") or "").strip(), _num(r.get("Quantity"))
        item, day = items.get(code), _day(r.get("DocDate")) or when.get((obj, entry))
        if obj != "13" or (entry, num) in seen or item is None or day is None or qty < min_qty or item.sold_90d <= 0:
            continue
        seen.add((entry, num))
        if qty >= share * item.sold_90d:
            out.append((f"{entry}-{num}", {"item": code, "day": day.isoformat(), "qty": qty,
                                           "share": round(qty / item.sold_90d, 2)}))
    return out


def apply_one_offs(items: dict[str, Item], accepted: dict[str, Any], today: date, days: int = 90) -> None:
    """Accepted one-off sales of the last 90 days: off the recurring demand, and off AIPRO's daily copy. Pure."""
    for rule in accepted.values():
        item, day = items.get(str(rule.get("item"))), _day(rule.get("day"))
        if item is None or day is None or not 0 < (today - day).days <= days:
            continue
        qty = max(_num(rule.get("qty")), 0.0)
        item.one_off_90d += qty
        i = len(item.daily_sales) - (today - day).days
        if 0 <= i < len(item.daily_sales):
            item.daily_sales[i] = max(item.daily_sales[i] - qty, 0.0)


def apply_promotions(items: dict[str, Item], promos: list[dict[str, Any]], today: date, days: int = 90) -> None:
    """Past promotion days are left out of the base demand when AIPRO has their daily sales, else only flagged. Pure."""
    by_item: dict[str, set[date]] = {}
    for p in promos:
        start, end = _day(p["start"]), _day(p["end"])
        for k in range((end - start).days + 1):
            by_item.setdefault(p["item_code"], set()).add(start + timedelta(days=k))
    for code, all_days in by_item.items():
        item = items.get(code)
        past = [d for d in all_days if 0 < (today - d).days <= days]
        if item is None or not past:
            continue
        n = len(item.daily_sales)
        if any((today - d).days > n for d in past):
            item.promo_uncovered = True
            continue
        if not item.daily_instock:
            item.daily_instock = [True] * n
        for d in past:
            i = n - (today - d).days
            item.promo_sold += max(item.daily_sales[i], 0.0)
            item.promo_days += 1 if item.daily_instock[i] else 0
            item.daily_instock[i] = False  # not a normal day for the other methods either


def weekly_from_daily(items: dict[str, Item], min_weeks: int = 4, max_weeks: int = 12) -> None:
    """Variability from AIPRO's own daily copy once it holds at least four complete weeks (the feed is too short)."""
    for item in items.values():
        weeks = min(len(item.daily_sales) // 7, max_weeks)
        if weeks >= min_weeks:
            tail = item.daily_sales[-weeks * 7:]
            item.weekly_sales = [max(sum(tail[k * 7:k * 7 + 7]), 0.0) for k in range(weeks)]


def customer_debt(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Open customer invoices → per customer: name, the longest overdue days, overdue and total balance per
    currency (so'm and dollars are never added together). Pure."""
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        card = str(r.get("card_code") or "")
        balance = _num(r.get("balance"))
        if not card or balance <= 0:
            continue
        cur = str(r.get("currency") or "UZS").upper()
        c = out.setdefault(card, {"name": str(r.get("card_name") or ""), "max_days": 0, "overdue": {}, "total": {}})
        days = _int(r.get("days_overdue"))
        c["total"][cur] = round(c["total"].get(cur, 0.0) + balance, 2)
        if days > 0:
            c["overdue"][cur] = round(c["overdue"].get(cur, 0.0) + balance, 2)
            c["max_days"] = max(c["max_days"], days)
    return out


def omai_by_item(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """OMAI's ageing rows (facts per lot / bin) → per SAP item code: own units unusable (expired, damaged,
    quarantine — while SAP may still show them in a usable warehouse), aged value (slow / dead), dead value, flags.
    Customer-owned and consignment goods are never ours to count. Pure."""
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        code = str(r.get("sku") or "").strip()
        if not code or (r.get("ownership") or "own") != "own":
            continue
        flags = set(r.get("flags") or [])
        o = out.setdefault(code, {"unusable": 0.0, "aged": 0.0, "dead": 0.0, "flags": set()})
        qty, value = _num(r.get("qty")), _num(r.get("value"))
        if r.get("cond") in ("expired", "damaged", "quarantine") or "expired" in flags:
            o["unusable"] += qty
        if {"slow", "dead"} & flags:
            o["aged"] += value
        if "dead" in flags:
            o["dead"] += value
        o["flags"] |= flags
    return {k: {**v, "flags": sorted(v["flags"])} for k, v in out.items()}


def ap_due(rows: list[dict[str, Any]], today: date) -> list[tuple[date, float]]:
    """Open supplier invoices: (due date, open USD); overdue ones are due today."""
    out = []
    for r in rows:
        balance = _num(r.get("DocTotal")) - _num(r.get("PaidToDate"))
        if balance <= 0:
            continue
        due = _day(r.get("DocDueDate")) or today
        out.append((max(due, today), balance))
    return sorted(out)


# ------------------------------------------------------------------------------------------------ freeze / thaw

def to_body(snap: Snapshot, codes: set[str] | None = None) -> dict[str, Any]:
    """The snapshot as JSON — only ``codes``' items and lines when given (what the run used), so it stays small."""
    keep = (lambda c: True) if codes is None else (lambda c: c in codes)

    def item(i: Item) -> dict[str, Any]:
        d = dict(i.__dict__)
        d["suppliers"] = sorted(i.suppliers)
        return d

    def line(l: OpenLine) -> dict[str, Any]:
        return dict(l.__dict__)

    return json.loads(json.dumps({
        "taken_at": snap.taken_at, "today": snap.today,
        "items": [item(i) for c, i in sorted(snap.items.items()) if keep(c)],
        "po": [line(l) for l in snap.po_lines if keep(l.item_code)],
        "so": [line(l) for l in snap.so_lines if keep(l.item_code)],
        "sources": [dict(s.__dict__) for s in snap.sources.values()],
        "cash_uzs": snap.cash_uzs, "cash_at": snap.cash_at, "ap_due": snap.ap_due, "deposits": snap.deposits,
        "suppliers": snap.suppliers, "whs_names": snap.whs_names,
        "ar": {c: v for c, v in snap.ar.items() if c in {l.card_code for l in snap.so_lines if keep(l.item_code)}},
        "ap_overdue_usd": snap.ap_overdue_usd, "ap_overdue_by": snap.ap_overdue_by,
        "promotions": [p for p in snap.promotions if keep(p["item_code"])], "backtest": snap.backtest, "onec_balances": snap.onec_balances,
        "fx_rates": snap.fx_rates, "quotes": [q for q in snap.quotes if keep(q["item_code"])],
        "freight": snap.freight, "pipeline": [p for p in snap.pipeline if keep(p["item_code"])],
    }, default=str, sort_keys=True))


def body_id(body: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:20]


def from_body(body: dict[str, Any], snap_id: str) -> Snapshot:
    def d(v: Any) -> date | None:
        return date.fromisoformat(v[:10]) if v else None

    def dt(v: Any) -> datetime | None:
        return datetime.fromisoformat(v) if v else None

    items = {}
    for i in body["items"]:
        i = dict(i)
        i["suppliers"] = set(i.get("suppliers") or [])
        for k in ("last_price_date", "last_receipt"):
            i[k] = d(i.get(k))
        items[i["code"]] = Item(**i)

    def line(x: dict[str, Any]) -> OpenLine:
        x = dict(x)
        x["due"], x["doc_date"] = d(x.get("due")), d(x.get("doc_date"))
        return OpenLine(**x)

    sources = {}
    for s in body["sources"]:
        s = dict(s)
        s["captured_at"] = dt(s.get("captured_at"))
        sources[s["name"]] = SourceInfo(**s)
    return Snapshot(
        id=snap_id, taken_at=dt(body["taken_at"]), today=d(body["today"]), items=items,
        po_lines=[line(x) for x in body["po"]], so_lines=[line(x) for x in body["so"]], sources=sources,
        cash_uzs=body.get("cash_uzs"), cash_at=dt(body.get("cash_at")),
        ap_due=[(d(a), float(b)) for a, b in body.get("ap_due") or []], deposits=body.get("deposits") or {},
        suppliers=body.get("suppliers") or {}, whs_names=body.get("whs_names") or {}, ar=body.get("ar") or {},
        ap_overdue_usd=float(body.get("ap_overdue_usd") or 0.0), ap_overdue_by=body.get("ap_overdue_by") or {},
        promotions=body.get("promotions") or [], backtest=body.get("backtest") or {},
        onec_balances=body.get("onec_balances") or {}, fx_rates=body.get("fx_rates") or {},
        quotes=body.get("quotes") or [], freight=body.get("freight") or [], pipeline=body.get("pipeline") or [],
    )




# Rows per capped gateway tool (mgmg-agents integrations/sap/figures.py PUSH_CAP): a push of that many rows that isn't
# marked complete was probably cut off, so the source is not complete.
PUSH_CAP = {"products": 20, "warehouses": 100, "inventory": 100, "orders": 100}


def push_capped(tool: str, payload: dict[str, Any] | None) -> bool:
    """Whether the latest push (its audit payload) was cut off at the gateway's limit. Pure."""
    if not payload or payload.get("complete"):
        return False
    received = payload.get("rows_received")
    cap = PUSH_CAP.get(tool)
    return bool(cap and received is not None and int(received) >= cap)


# ------------------------------------------------------------------------------------------------ reading
# SAP data and stock history come from mgmg-db (read-only, aipro.mgmg); deposits and the code map from AIPRO's own db.

async def _complete_flags() -> dict[str, bool]:
    from aipro import mgmg

    wanted = set(SAP_KINDS.values())
    return {kind: not push_capped(kind, payload) for kind, payload in await mgmg.push_audit() if kind in wanted}


async def _cash() -> tuple[float | None, datetime | None, dict[str, float]]:
    from aipro import onec
    from aipro.config import settings
    from aipro.timeutil import now_local

    if not settings.onec_configured:
        return None, None, {}
    try:
        at = now_local()
        cash, groups = await asyncio.wait_for(onec.position(at), timeout=40)
        return cash, at, groups
    except Exception as exc:  # noqa: BLE001 — no cash position = «cash not verified», never a crash
        log.warning("AIPRO: 1C cash not read: {}", type(exc).__name__)
        return None, None, {}


def attach_daily(items: dict[str, Item], rows: list[dict[str, Any]], history: list[tuple[date, str, float]],
                 today: date, days: int = 90) -> None:
    """AIPRO's own daily sales (last ``days``, oldest first) and the usable-stock days onto the items. Pure."""
    start = today - timedelta(days=days)
    seen_days = {r["day"] for r in rows}
    if not seen_days:
        return
    first = min(seen_days)
    for r in rows:
        item = items.get(r["item_code"])
        i = (r["day"] - start).days
        if item is not None and 0 <= i < days:
            if not item.daily_sales:
                item.daily_sales = [0.0] * days
            item.daily_sales[i] += float(r["qty"] or 0)
    instock: dict[str, set[date]] = {}
    for day, code, qty in history:
        if qty > 0:
            instock.setdefault(code, set()).add(day)
    for item in items.values():
        if item.daily_sales:
            skip = max((first - start).days, 0)  # days before AIPRO's copy began are not zero sales
            item.daily_sales = item.daily_sales[skip:]
            days_in = instock.get(item.code)
            item.daily_instock = ([start + timedelta(days=skip + i) in days_in for i in range(len(item.daily_sales))]
                                  if days_in is not None and history else [])


async def _backtest() -> dict[str, float]:
    from aipro import learning

    try:
        return await learning.latest_backtest()
    except Exception as exc:  # noqa: BLE001
        log.warning("AIPRO: backtest not read: {}", type(exc).__name__)
        return {}


def apply_omai(items: dict[str, Item], by_item: dict[str, dict[str, Any]]) -> None:
    """OMAI's facts onto the SAP items: unusable units (never more than SAP's usable stock), aged / dead value."""
    for code, o in by_item.items():
        item = items.get(code)
        if item is not None:
            item.omai_unusable = min(o["unusable"], item.on_hand)
            item.omai_aged_value, item.omai_dead_value, item.omai_flags = o["aged"], o["dead"], o["flags"]


async def _omai() -> tuple[list[dict[str, Any]], datetime | None]:
    """OMAI's latest ageing facts, when OMAI_READER_URL is set (off otherwise — nothing read, nothing changed)."""
    from aipro import omai

    try:
        return await omai.ageing()
    except Exception as exc:  # noqa: BLE001 — OMAI unreadable = SAP's figures as they are
        log.warning("AIPRO: OMAI ageing not read: {}", type(exc).__name__)
        return [], None


async def load(run_id: uuid.UUID | None = None, *, with_cash: bool = True) -> Snapshot:
    """Reads everything once. Slow parts (1C) run beside the database reads."""
    from aipro import mgmg
    from aipro.db import fetch_all
    from aipro.mapping import name_index
    from aipro.timeutil import now_local, today_local

    cash_task = asyncio.create_task(_cash()) if with_cash else None
    today = today_local()
    taken = now_local()
    kinds = {name: await mgmg.sap_latest(tool) for name, tool in SAP_KINDS.items()}
    warehouses, _ = await mgmg.sap_latest("warehouses")
    sales_lines, sl_at = await mgmg.sap_latest("sales_lines")
    sales_heads, _ = await mgmg.sap_latest("sales")
    ap_rows, ap_at = await mgmg.sap_latest("ap_open")
    flags = await _complete_flags()

    whs_rows = {str(w.get("WhsCode")): str(w.get("WhsName") or "") for w in warehouses}
    faulty = {c for c, n in whs_rows.items() if FAULTY.search(n) or FAULTY.search(c)}
    hist = await mgmg.stock_history(today - timedelta(days=90), today)
    history = [(h["day"], h["item_code"], float(h["on_hand"] or 0)) for h in hist
               if not (FAULTY.search(h.get("whs_name") or "") or h["whs_code"] in faulty)]
    last_hist = await mgmg.stock_history_last()
    moves = await mgmg.receipts()
    try:
        ar_rows, ar_at = await mgmg.ar_open()
    except Exception as exc:  # noqa: BLE001 — customer debt is secondary: unreadable = not shown, never a failure
        log.warning("AIPRO: customer debt not read: {}", type(exc).__name__)
        ar_rows, ar_at = [], None
    omai_rows, omai_at = await _omai()
    deposits = await fetch_all("SELECT ref, amount_usd FROM aipro_deposits WHERE amount_usd > 0")
    own_daily = await fetch_all("SELECT day, item_code, qty FROM aipro_sales_daily WHERE day >= %s AND day < %s",
                                (today - timedelta(days=90), today))

    po = open_lines(kinds["sap_po"][0])
    so = open_lines(kinds["sap_so"][0])
    items = build_items(
        kinds["sap_products"][0], kinds["sap_stock"][0], kinds["sap_sales"][0], warehouses,
        stock_days=in_stock_days(history, faulty, today), weekly=weekly_sales(sales_lines, sales_heads, today),
        po=po, receipts=[(m["item_code"], m["card_code"] or "", m["last"]) for m in moves],
    )
    attach_daily(items, own_daily, history, today)
    sources = {
        name: SourceInfo(name, at, len(rows), flags.get(SAP_KINDS[name], True), True)
        for name, (rows, at) in kinds.items()
    }
    sources["stock_history"] = SourceInfo("stock_history", datetime.combine(last_hist, datetime.min.time(),
                                                                             tzinfo=taken.tzinfo) + timedelta(hours=23)
                                          if last_hist else None, len(history), True, False)
    sources["sap_sales_lines"] = SourceInfo("sap_sales_lines", sl_at, len(sales_lines), True, False)
    sources["sap_ap"] = SourceInfo("sap_ap", ap_at, len(ap_rows), True, False)
    sources["sap_ar"] = SourceInfo("sap_ar", ar_at, len(ar_rows), True, False)
    if omai_at is not None:
        sources["omai_ageing"] = SourceInfo("omai_ageing", omai_at, len(omai_rows), True, False)
        apply_omai(items, omai_by_item(omai_rows))
    cash_uzs, cash_at, onec_groups = await cash_task if cash_task else (None, None, {})
    sources["cash"] = SourceInfo("cash", cash_at, 1 if cash_uzs is not None else 0, cash_uzs is not None, False)
    suppliers = {l.card_code: l.card_name for l in po if l.card_code}
    for m in moves:
        if m.get("card_code"):
            suppliers.setdefault(m["card_code"], m.get("card_name") or "")
    snap = Snapshot(
        id="", taken_at=taken, today=today, items=items, po_lines=po, so_lines=so, sources=sources,
        cash_uzs=cash_uzs, cash_at=cash_at, ap_due=ap_due(ap_rows, today),
        deposits={d["ref"]: float(d["amount_usd"]) for d in deposits}, suppliers=suppliers, whs_names=whs_rows,
        ar=customer_debt(ar_rows), ap_overdue_usd=ap_overdue(ap_rows, today), backtest=await _backtest(),
        ap_overdue_by=ap_overdue_by(ap_rows, today),
        onec_balances=onec_groups,
    )
    snap.names = name_index(items)
    try:
        from aipro import policy, sources

        pol = await policy.load()
        apply_one_offs(items, pol.get("one_off_sales") or {}, today)
        extra = await sources.load(today, pol, await sku_map(), set(items))
        snap.fx_rates, snap.quotes, snap.freight, snap.pipeline = (extra["fx"], extra["quotes"], extra["freight"],
                                                                   extra["pipeline"])
        snap.promotions = extra["promotions"]
        apply_promotions(items, snap.promotions, today)
        weekly_from_daily(items)
        if snap.fx_rates:
            newest = max(v[1] for v in snap.fx_rates.values())
            snap.sources["fx_file"] = SourceInfo("fx_file", datetime.fromisoformat(newest).replace(tzinfo=taken.tzinfo),
                                                 len(snap.fx_rates), True, False)
    except Exception as exc:  # noqa: BLE001 — file data is optional: without it, policy rates and no comparisons
        log.warning("AIPRO: file data not read: {}", type(exc).__name__)
    return snap


async def sku_map() -> dict[tuple[str, str], tuple[str, float]]:
    from aipro.db import fetch_all

    rows = await fetch_all("SELECT supplier, supplier_code, item_code, unit_factor FROM aipro_sku_map")
    return {(r["supplier"], r["supplier_code"]): (r["item_code"], float(r["unit_factor"])) for r in rows}
