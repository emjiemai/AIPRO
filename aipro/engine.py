"""AIPRO's decisions — pure: the same lines + snapshot + policy + code give the same answer (acceptance test 6).

Quantity (spec, over lead time + review interval):  need = F + U + SS − S − I

  F   firm customer quantities (SAP open sales-order lines, OpenQty) due by the horizon end;
  U   forecast left after F consumed it (forecast and firm orders never both count: U = max(0, forecast − F));
  SS  safety stock = z(service target) × daily σ × √lead time (critical spares: at least the policy minimum);
  S   usable stock (faulty / brak / quarantine warehouses out), less only the stock SAP has committed to customer
      orders due AFTER the horizon — committed stock for orders inside F stays in S, so a reservation is never
      deducted twice;
  I   open purchase-order lines (OpenQty: a partial receipt already reduced it, so a PO and its receipt count once)
      dated by the horizon end; undated or long-overdue lines are «uncertain» and left out.

It is checked day by day: the need is the largest gap on any day from the new order's arrival to the horizon end, so
a receipt arriving after a customer's date cannot cover that earlier shortage (acceptance test 2). A shortage before
an order could arrive is reported separately (expedite / transfer / customer-date decision).
"""

from __future__ import annotations

import hashlib
import json
import math
import statistics
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from typing import Any

from aipro import CODE_VERSION, costing, demand
from aipro.models import (
    ADJUST,
    BUY,
    DO_NOT_ORDER,
    HOLD,
    WAIT,
    Analysis,
    Item,
    ItemPlan,
    LineResult,
    Mapping,
    OrderLine,
    Payment,
    Snapshot,
)
from aipro.policy import Policy

# Reason codes → the short Uzbek Cyrillic text the workbook and the bot show.
REASONS: dict[str, str] = {
    "OK_AS_REQUESTED": "Сўралган миқдор эҳтиёжга мос",
    "NEED_HIGHER": "Эҳтиёж сўралгандан кўп",
    "NEED_LOWER": "Эҳтиёж сўралгандан кам",
    "COVERED_BY_STOCK": "Омбордаги қолдиқ етарли",
    "COVERED_BY_INBOUND": "Йўлдаги товар етарли",
    "NO_DEMAND": "Сотув ҳам, мижоз буюртмаси ҳам йўқ",
    "EXCESS_STOCK": "Ортиқча захира",
    "POLICY_BLOCK": "Сиёсат ёки SAP бўйича харид тўхтатилган",
    "PHASE_OUT": "Товар алмашмоқда — фақат мижоз буюртмаси",
    "NEGATIVE_MARGIN": "Фойда белгиланган чегарадан паст",
    "FIRM_ONLY": "Фақат мижоз буюртмаси учун",
    "UNKNOWN_SKU": "SAP товари топилмади",
    "AMBIGUOUS_SKU": "Бир нечта SAP товарига тўғри келади",
    "UNKNOWN_UNIT": "Ўлчов бирлиги номаълум",
    "BAD_QTY": "Миқдор йўқ ёки нотўғри",
    "DUPLICATE_LINE": "Такрорий қатор",
    "STALE_DATA": "Асосий маълумот эскирган",
    "MISSING_COST": "Нарх йўқ",
    "MISSING_FX": "Валюта курси йўқ",
    "DEPOSIT_UNVERIFIED": "Мижоз аванси тасдиқланмаган",
    "CASH_LIMIT": "Пул чегараси — молиялаштириш қарори керак",
    "CASH_UNKNOWN": "Пул қолдиғи ўқилмади",
    "MOQ_ROUNDED": "MOQ / қадоқ бўйича яхлитланди",
    "ROUNDING_OVER_COVER": "Яхлитлаш максимал қопланишдан оширди",
    "COVERAGE_CAP": "Максимал қопланиш бўйича чекланди",
    "EXPIRY_CAP": "Яроқлилик муддати бўйича чекланди",
    "SHORTAGE_BEFORE_ARRIVAL": "Буюртма келгунча товар тугайди — тезлаштириш, кўчириш ёки мижоз санаси",
    "TARGET_BEFORE_LEAD": "Сўралган сана одатий етказиш муддатидан олдин",
    "SHARED_NEED": "Бир товар бир нечта қаторда — эҳтиёж бўлинди",
    "OVERDUE_PO": "Кечикган очиқ буюртма йўлдаги товар деб ҳисобланмади",
    "TRANSFER_POSSIBLE": "Бошқа омбордан кўчириш мумкин (харид қилишдан олдин)",
    "EXPEDITE_PO": "Очиқ буюртмани тезлаштиришни етказиб берувчидан сўраш",
    "SUBSTITUTE_AVAILABLE": "Ўрнини босувчи товар бор (сиёсатда тасдиқланган)",
    "CUSTOMER_OVERDUE": "Мижоз буюртмаси бор, лекин мижознинг муддати ўтган қарзи бор",
    "OMAI_UNUSABLE": "OMAI: омбордаги бир қисми яроқсиз (муддати ўтган / шикастланган) — ҳисобга олинмади",
    "ALT_SUPPLIER": "Бошқа етказиб берувчининг таклифи арзонроқ ёки тезроқ (буюртмага қўшилмаган)",
    "ONE_OFF_EXCLUDED": "Бир марталик лойиҳа сотуви доимий талабга қўшилмади (директор тасдиқлаган)",
    "PROMO_EXCLUDED": "Акция кунларидаги сотув оддий талабга қўшилмади",
    "PROMO_IN_HISTORY": "90 кун ичида акция бўлган, кунлик сотув йўқ — талаб юқори кўриниши мумкин",
    "PROMO_PLANNED": "Режадаги акция прогнозга қўшилди",
    "ANALOGUE_USED": "Янги товар: тасдиқланган ўхшаш товар сотуви асосида (ишонч паст)",
}


@dataclass(frozen=True)
class Scenario:
    name: str = "base"
    demand_factor: float = 1.0
    extra_lead: int = 0
    fx_shock: float = 0.0
    credit_withdrawn: bool = False
    pipeline: bool = False  # CRM deals weighted by probability on top of the forecast (a scenario only)


BASE = Scenario()


def scenarios(policy: Policy) -> list[Scenario]:
    return [
        BASE,
        Scenario("low_demand", demand_factor=1 - float(policy.get("scenario_low_demand_pct"))),
        Scenario("disruption", extra_lead=int(policy.get("scenario_delay_days")),
                 fx_shock=float(policy.get("scenario_fx_shock_pct")), credit_withdrawn=True),
    ]


# ------------------------------------------------------------------------------------------------ the dated plan

def _by_item(snap: Snapshot) -> tuple[dict[str, list], dict[str, list]]:
    """Open PO and SO lines by item, built once per snapshot (planning every item scans them otherwise)."""
    cached = snap.__dict__.get("_by_item")
    if cached is None or cached[0] != (len(snap.po_lines), len(snap.so_lines)):
        po: dict[str, list] = {}
        so: dict[str, list] = {}
        for line in snap.po_lines:
            po.setdefault(line.item_code, []).append(line)
        for line in snap.so_lines:
            so.setdefault(line.item_code, []).append(line)
        cached = ((len(snap.po_lines), len(snap.so_lines)), po, so)
        snap.__dict__["_by_item"] = cached
    return cached[1], cached[2]


def _lead(item: Item, snap: Snapshot, policy: Policy) -> tuple[int, str]:
    codes = sorted(item.suppliers)
    from_policy = policy.lead_days(codes)
    if from_policy:
        return from_policy
    gaps = [(l.due - l.doc_date).days for l in _by_item(snap)[0].get(item.code, [])
            if l.due and l.doc_date and l.due > l.doc_date]
    if not gaps:  # the same suppliers' other open lines
        gaps = [(l.due - l.doc_date).days for l in snap.po_lines
                if l.card_code in item.suppliers and l.due and l.doc_date and l.due > l.doc_date]
    if gaps:
        return int(statistics.median(gaps)), "open_po_history"
    return int(policy.get("default_lead_days")), "policy_default"


def plan_item(item: Item, snap: Snapshot, policy: Policy, abc: str, *, target: date | None = None,
              scenario: Scenario = BASE) -> ItemPlan:
    today = snap.today
    notes: list[str] = []
    lead, lead_source = _lead(item, snap, policy)
    lead += scenario.extra_lead
    arrival = today + timedelta(days=lead)
    if target is not None:
        if target < arrival:
            notes.append("TARGET_BEFORE_LEAD")
        else:
            arrival = target
    horizon_end = arrival + timedelta(days=int(policy.get("review_days")))
    critical = policy.is_critical(item.code, item.group)

    # Firm demand by date (overdue or undated → today).
    firm: dict[date, float] = {}
    F = reserved_beyond = 0.0
    po_of, so_of = _by_item(snap)
    for so in so_of.get(item.code, []):
        if so.qty <= 0:
            continue
        due = max(so.due or today, today)
        if due <= horizon_end:
            F += so.qty
            firm[due] = firm.get(due, 0.0) + so.qty
        else:
            reserved_beyond += so.qty
    S = max(item.on_hand - item.omai_unusable - reserved_beyond, 0.0)
    if item.omai_unusable > 0:
        notes.append("OMAI_UNUSABLE")

    # Inbound by date.
    grace = int(policy.get("overdue_po_grace_days"))
    inbound: dict[date, float] = {}
    I = uncertain = 0.0
    for po in po_of.get(item.code, []):
        if po.qty <= 0:
            continue
        if po.due is None or po.due < today - timedelta(days=grace):
            uncertain += po.qty
            if po.due is not None:
                notes.append("OVERDUE_PO")
            continue
        due = max(po.due + timedelta(days=scenario.extra_lead), today)
        if due > horizon_end:
            uncertain += po.qty
            continue
        I += po.qty
        inbound[due] = inbound.get(due, 0.0) + po.qty

    # Forecast by day, season applied; firm orders consume it.
    r = analogue_rate(item, snap, policy, demand.daily_rate(item, policy))
    notes.extend(r.notes)
    rate = r.rate * scenario.demand_factor
    days = (horizon_end - today).days
    daily = [rate * policy.season(item.group, (today + timedelta(days=d)).month) for d in range(1, days + 1)]
    for p in snap.promotions:  # planned promotions (their own file gives the uplift)
        if p["item_code"] == item.code and float(p.get("uplift") or 1.0) != 1.0:
            start, end = date.fromisoformat(p["start"][:10]), date.fromisoformat(p["end"][:10])
            touched = [d for d in range(1, days + 1) if start <= today + timedelta(days=d) <= end]
            for d in touched:
                daily[d - 1] *= float(p["uplift"])
            if touched:
                notes.append("PROMO_PLANNED")
    forecast = sum(daily)
    if scenario.pipeline:
        from aipro.mapping import norm_code

        code = norm_code(item.code)
        forecast += sum(p["qty"] * p["probability"] for p in snap.pipeline if norm_code(p["item_code"]) == code
                        and (not p.get("expected_date") or date.fromisoformat(p["expected_date"]) <= horizon_end))
    U = max(forecast - F, 0.0)
    share = U / forecast if forecast > 0 else 0.0

    sigma = r.sigma * scenario.demand_factor
    SS = policy.z(abc, critical) * sigma * math.sqrt(max(lead, 1)) if (rate > 0 or critical) else 0.0
    if critical:
        SS = max(SS, float(policy.get("critical_min_stock")))

    # Day by day.
    raw_need = 0.0
    worst_before = 0.0
    shortage_date = None
    cum_dem = sum(q for d, q in firm.items() if d <= today)
    cum_in = sum(q for d, q in inbound.items() if d <= today)
    for step in range(0, days + 1):
        day = today + timedelta(days=step)
        if step:
            cum_dem += firm.get(day, 0.0) + daily[step - 1] * share
            cum_in += inbound.get(day, 0.0)
        if day < arrival:
            projected = S + cum_in - cum_dem
            if projected < -1e-9 and shortage_date is None:
                shortage_date = day
            worst_before = max(worst_before, -projected)
        else:
            raw_need = max(raw_need, cum_dem + SS - S - cum_in)
    if worst_before > 0:
        notes.append("SHORTAGE_BEFORE_ARRIVAL")
    transfers = warehouse_transfers(item, so_of.get(item.code, []), arrival, today, rate)
    expedite = expedite_lines(po_of.get(item.code, []), shortage_date) if shortage_date else []
    subs = substitutes(item, snap, policy) if (worst_before > 0 or raw_need > 0) else []
    notes += (["TRANSFER_POSSIBLE"] if transfers else []) + (["EXPEDITE_PO"] if expedite else []) + (
        ["SUBSTITUTE_AVAILABLE"] if subs else [])

    method = next((n.split(":", 1)[1] for n in notes if n.startswith("METHOD:")), "current")
    return ItemPlan(
        item_code=item.code, today=today, arrival=arrival, horizon_end=horizon_end, lead_days=lead,
        lead_source=lead_source, rate=rate, sigma=sigma, abc=abc, xyz=r.xyz, intermittent=r.intermittent,
        critical=critical, F=F, U=U, SS=SS, S=S, I=I, reserved_beyond=reserved_beyond,
        uncertain_inbound=uncertain, raw_need=max(raw_need, 0.0), shortage_date=shortage_date,
        shortfall_before_arrival=worst_before, days_cover=(S / rate if rate > 0 else None),
        history_days=r.history_days, notes=sorted(set(notes)), transfers=transfers, expedite=expedite,
        substitutes=subs, method=method,
        backtest_wape=snap.backtest.get("intermittent" if r.intermittent else r.xyz),
    )


def analogue_rate(item: Item, snap: Snapshot, policy: Policy, own: demand.Rate) -> demand.Rate:
    """A new item with short or no history takes its approved analogue's rate × factor (and says so). Pure."""
    rule = (policy.get("analogues") or {}).get(item.code)
    short = item.sold_90d <= 0 or {"SHORT_HISTORY", "NO_STOCK_HISTORY"} & set(own.notes)
    if not rule or not short or rule.get("code") not in snap.items or rule.get("code") == item.code:
        return own
    factor = float(rule.get("factor", 1.0))
    ref = demand.daily_rate(snap.items[rule["code"]], policy)
    return demand.Rate(rate=ref.rate * factor, sigma=ref.sigma * factor, history_days=own.history_days, xyz=ref.xyz,
                       intermittent=ref.intermittent, notes=sorted(set(own.notes) | {"ANALOGUE_USED"}))


def swot(a: Analysis, snap: Snapshot, policy: Policy) -> list[tuple[str, str, str]]:
    """Season, supplier concentration, replacement and demand-shock checks, each with its evidence and what it
    changes (spec «Season SWOT and crises … Link each SWOT point to evidence and a quantity, timing or risk change»).
    (S / W / O / T, the point, the evidence). Pure."""
    out: list[tuple[str, str, str]] = []
    t = totals(a.results)
    if t["avoided_usd"] >= 1:
        out.append(("S", "Захира ва йўлдаги товар ортиқча харидни олди", f"${t['avoided_usd']:,.0f} камроқ харид"))
    covered = [r for r in a.results if r.decision == WAIT]
    if covered:
        out.append(("S", "Баъзи товарлар ҳозир керак эмас", f"{len(covered)} та қатор WAIT (қолдиқ / йўлдаги)"))
    items = [snap.items[r.item_code] for r in a.results if r.item_code in snap.items]
    single = sorted({i.code for i in items if len(i.suppliers) <= 1})
    if single:
        out.append(("W", "Етказиб берувчига боғлиқлик: товарнинг бошқа манбаи йўқ",
                    f"{len(single)} та товар ({', '.join(single[:5])}) — битта етказиб берувчи"))
    alts = [r for r in a.results if r.evidence.get("alternatives")]
    if alts:
        out.append(("O", "Бошқа етказиб берувчиларнинг арзон / тез таклифлари", f"{len(alts)} та қаторда"))
    moves = [r for r in a.results if r.plan and (r.plan.transfers or r.plan.substitutes)]
    if moves:
        out.append(("O", "Мавжуд захира: кўчириш ёки ўрнини босувчи", f"{len(moves)} та товар — харид камаяди"))
    limit = float(policy.get("season_end_index"))
    ending = []
    for i in items:
        months = [((a.today.month - 1 + k) % 12) + 1 for k in range(1, 4)]
        idx = sum(policy.season(i.group, m) for m in months) / 3
        if idx < limit:
            ending.append(f"{i.code} ({idx:.2f})")
    if ending:
        out.append(("T", "Мавсум тугаяпти — кейинги 3 ой талаб пасаяди", "; ".join(ending[:5])))
    phase = sorted({r.item_code for r in a.results if r.item_code in policy.get("phase_out_items")})
    if phase:
        out.append(("T", "Товар алмашмоқда (янги модель) — эски захира қолиши мумкин", ", ".join(phase[:5])))
    by = {s["scenario"]: s for s in a.scenarios}
    if "base" in by and "low_demand" in by:
        diff = by["base"]["recommended_spend_usd"] - by["low_demand"]["recommended_spend_usd"]
        if diff >= 1:
            out.append(("T", "Талаб пасайса (сценарий) — харид камаяди", f"${diff:,.0f} кам тавсия"))
    if "base" in by and "disruption" in by and by["disruption"]["shortages"] > by["base"]["shortages"]:
        out.append(("T", "Кечикиш / курс / кредит йўқлиги (сценарий) — тақчиллик ошади",
                    f"{by['base']['shortages']} → {by['disruption']['shortages']} та товар"))
    return out


def warehouse_transfers(item: Item, so_lines: list, arrival: date, today: date, rate: float = 0.0
                        ) -> list[dict[str, Any]]:
    """Warehouses whose own stock can't meet their needs until a new order could arrive, covered from warehouses with
    stock beyond theirs (largest gap first, largest spare first). A warehouse's need = the larger of its firm orders
    and its own share of the forecast (its part of the item's 90-day sales; firm orders consume the forecast). Pure.
    The total need is unchanged — a transfer moves stock, it doesn't add any."""
    stock = {w: q for w, q in item.by_whs.items() if q > 0}
    firm: dict[str, float] = {}
    for so in so_lines:
        if so.qty > 0 and so.whs and max(so.due or today, today) < arrival:
            firm[so.whs] = firm.get(so.whs, 0.0) + so.qty
    sold = {w: q for w, q in item.sold_by_whs.items() if q > 0}
    total = sum(sold.values())
    ahead = rate * max((arrival - today).days, 0)
    need = {w: max(firm.get(w, 0.0), ahead * sold.get(w, 0.0) / total if total > 0 else 0.0)
            for w in set(firm) | set(sold)}
    usable = set(item.by_whs) | set(firm)  # never towards a warehouse that only appears in old sales (faulty, closed)
    short = {w: q - stock.get(w, 0.0) for w, q in need.items() if w in usable and q - stock.get(w, 0.0) > 1e-9}
    spare = {w: q - need.get(w, 0.0) for w, q in stock.items() if q - need.get(w, 0.0) > 1e-9}
    moves = []
    for to, gap in sorted(short.items(), key=lambda kv: (-kv[1], kv[0])):
        for frm in sorted(spare, key=lambda w: (-spare[w], w)):
            if gap <= 1e-9:
                break
            take = min(gap, spare[frm])
            if firm.get(to, 0.0) <= stock.get(to, 0.0):  # for the forecast only whole pieces move, never a fraction
                take = float(math.floor(take + 1e-9))
            if take <= 1e-9:
                continue
            moves.append({"from": frm, "to": to, "qty": round(take, 4)})
            spare[frm] -= take
            gap -= take
    return moves


def expedite_lines(po_lines: list, shortage_date: date) -> list[dict[str, Any]]:
    """Open PO lines due after the first shortage day: ask the supplier to deliver earlier. Pure."""
    return [{"doc_entry": po.doc_entry, "due": po.due.isoformat(), "qty": po.qty, "card_code": po.card_code}
            for po in sorted(po_lines, key=lambda l: (l.due or date.max, l.doc_entry))
            if po.qty > 0 and po.due is not None and po.due > shortage_date]


def substitutes(item: Item, snap: Snapshot, policy: Policy) -> list[dict[str, Any]]:
    """The policy's approved alternatives with stock beyond their own firm orders and ``substitute_keep_days`` of
    their own sales. Pure."""
    out = []
    keep_days = float(policy.get("substitute_keep_days"))
    _po, so_of = _by_item(snap)
    for code in policy.get("substitutes").get(item.code, []):
        alt = snap.items.get(code)
        if alt is None or alt.code == item.code:
            continue
        firm = sum(l.qty for l in so_of.get(code, []) if l.qty > 0)
        rate = demand.daily_rate(alt, policy).rate
        spare = alt.on_hand - firm - rate * keep_days
        if spare > 1e-9:
            out.append({"code": code, "name": alt.name, "spare": round(spare, 2)})
    return out


# ------------------------------------------------------------------------------------------------ rounding

def round_order(need: float, moq: float, pack: float) -> float:
    """Up to whole packs, at least the MOQ — but never an order when there is no need (acceptance test 3)."""
    if need <= 1e-9:
        return 0.0
    qty = math.ceil(need / pack - 1e-9) * pack
    if moq and qty < moq:
        qty = math.ceil(moq / pack - 1e-9) * pack
    return float(qty)


def floor_pack(qty: float, pack: float) -> float:
    return float(math.floor(qty / pack + 1e-9) * pack) if qty > 0 else 0.0


# ------------------------------------------------------------------------------------------------ one line

def _stale(snap: Snapshot, policy: Policy) -> tuple[list[str], list[str]]:
    """(stale critical sources, stale other sources) against the policy's maximum ages."""
    limits = policy.get("max_age_hours")
    critical = set(policy.get("critical_sources"))
    hard, soft = [], []
    for name, info in snap.sources.items():
        limit = limits.get(name)
        if limit is None:
            continue
        age = None if info.captured_at is None else (snap.taken_at - info.captured_at).total_seconds() / 3600
        if age is None or age > float(limit) or (name in critical and not info.complete):
            (hard if name in critical else soft).append(name)
    for name in critical:
        if name not in snap.sources:
            hard.append(name)
    return sorted(set(hard)), sorted(set(soft))


def _confidence(plan: ItemPlan | None, mapping: Mapping | None, cost: costing.UnitCost | None,
                soft_stale: list[str], cash_known: bool) -> float:
    score = 1.0
    if mapping is not None and mapping.how == "name":
        score -= 0.15
    if plan is not None:
        if "SHORT_HISTORY" in plan.notes:
            score -= 0.25
        if "NO_STOCK_HISTORY" in plan.notes:
            score -= 0.1
        if plan.intermittent:
            score -= 0.1
        if plan.lead_source == "policy_default":
            score -= 0.1
        if "TARGET_BEFORE_LEAD" in plan.notes:
            score -= 0.05
        if "ANALOGUE_USED" in plan.notes:
            score -= 0.15
        if plan.backtest_wape is not None:  # spec: confidence reflects backtest quality, not self-assurance
            score -= 0.2 if plan.backtest_wape > 1.0 else 0.1 if plan.backtest_wape > 0.6 else 0.0
    if cost is not None:
        if cost.source == "sap_last_purchase":
            score -= 0.05
        if cost.landed_defaults:
            score -= 0.05
    score -= 0.1 * min(len(soft_stale), 2)
    if not cash_known:
        score -= 0.05
    return round(max(score, 0.05), 2)


def _hold(line: OrderLine, reason: str, **kw: Any) -> LineResult:
    return LineResult(line=line, decision=HOLD, qty=None, requested_units=kw.pop("requested_units", None),
                      reason=reason, reasons=[reason], **kw)


def decide_line(line: OrderLine, mapping: Mapping, item: Item | None, plan: ItemPlan | None, policy: Policy,
                *, already_allocated: float, hard_stale: list[str], soft_stale: list[str], deposits: dict[str, float],
                cash_known: bool, fx_shock: float = 0.0, duplicate: bool = False) -> LineResult:
    """One uploaded line → its decision. ``already_allocated`` = need given to earlier lines of the same item."""
    if duplicate:
        return _hold(line, "DUPLICATE_LINE")
    if line.problems:
        return _hold(line, line.problems[0], item_code=mapping.item_code, item_name=item.name if item else "")
    if line.qty is None or line.qty <= 0:
        return _hold(line, "BAD_QTY")
    if mapping.item_code is None or item is None or plan is None:
        return _hold(line, mapping.problem or "UNKNOWN_SKU")
    requested = line.qty * mapping.factor
    common = dict(item_code=item.code, item_name=item.name, plan=plan, requested_units=requested)
    if hard_stale:
        r = _hold(line, "STALE_DATA", **common)
        r.evidence["stale_sources"] = hard_stale
        return r
    codes = sorted(item.suppliers)
    cost = costing.unit_cost(line, item, mapping.factor, policy, codes, fx_shock)
    if cost.problem:
        return _hold(line, cost.problem, **common)
    if line.ref and policy.get("project_advance_required") and deposits.get(line.ref.strip(), 0.0) <= 0:
        r = _hold(line, "DEPOSIT_UNVERIFIED", **common)
        r.unit_price_usd, r.landed_unit_usd = cost.price_usd, cost.landed_usd
        return r

    reasons: list[str] = [n for n in plan.notes if n in REASONS]
    moq, pack = policy.rules(item.code, codes)
    firm_short = max(plan.F - plan.S - plan.I, 0.0)
    need = max(plan.raw_need - already_allocated, 0.0)
    if already_allocated > 0:
        reasons.append("SHARED_NEED")
    decision, qty, review = "", 0.0, None

    blocked = (not item.purchasable or item.frozen or item.code in policy.get("blocked_items"))
    phase_out = item.code in policy.get("phase_out_items")
    if blocked:
        decision, main = DO_NOT_ORDER, "POLICY_BLOCK"
    elif need <= 1e-9:
        excess = plan.days_cover is not None and plan.days_cover > float(policy.get("excess_coverage_days"))
        if plan.rate <= 0 and plan.F <= 0 and not plan.critical:
            decision, main = DO_NOT_ORDER, "NO_DEMAND"
        elif excess and plan.F <= 0:
            decision, main = DO_NOT_ORDER, "EXCESS_STOCK"
        else:
            decision, main = WAIT, ("COVERED_BY_INBOUND" if plan.I > 0 and plan.S < plan.F + plan.U + plan.SS
                                    else "COVERED_BY_STOCK")
            review = _review_date(plan, policy)
    else:
        main = ""
        target = need
        if phase_out:
            target = min(target, max(firm_short - already_allocated, 0.0))
            main = "PHASE_OUT"
        qty = round_order(target, moq, pack)
        if qty > target + 1e-9 and target > 0:
            reasons.append("MOQ_ROUNDED")
        # Maximum coverage: what is bought may not take stock past the policy's days (firm orders on top).
        cap = plan.rate * float(policy.get("max_coverage_days")) + plan.F + plan.SS - plan.S - plan.I
        cap = max(cap - already_allocated, 0.0)
        if qty > cap + 1e-9 and plan.rate > 0:
            if target <= cap + 1e-9:
                reasons.append("ROUNDING_OVER_COVER")  # only the rounding goes past: kept, flagged
            else:
                qty = floor_pack(cap, pack)
                reasons.append("COVERAGE_CAP")
        life = policy.shelf_life(item.code, item.group)
        if life:
            usable_days = max(life - int(policy.get("expiry_margin_days")), 0)
            expiry_cap = max(plan.rate * usable_days + plan.F - plan.S - plan.I - already_allocated, 0.0)
            if qty > expiry_cap + 1e-9:
                qty = floor_pack(expiry_cap, pack)
                reasons.append("EXPIRY_CAP")
        if cost.margin_pct is not None and cost.margin_pct < float(policy.get("min_margin_pct")):
            firm_qty = round_order(max(firm_short - already_allocated, 0.0), moq, pack)
            if firm_qty <= 0:
                decision, main, qty = DO_NOT_ORDER, "NEGATIVE_MARGIN", 0.0
            else:
                qty, main = min(qty, firm_qty), "FIRM_ONLY"
                reasons.append("NEGATIVE_MARGIN")
        if not decision:
            if qty <= 0:
                decision = WAIT
                main = main or ("EXPIRY_CAP" if "EXPIRY_CAP" in reasons else "COVERAGE_CAP")
                review = _review_date(plan, policy)
            elif abs(qty - requested) < 1e-9:
                decision, main = BUY, main or "OK_AS_REQUESTED"
            else:
                decision = ADJUST
                main = main or ("NEED_HIGHER" if qty > requested else "NEED_LOWER")

    shown = qty if decision in (BUY, ADJUST) else 0.0
    out = LineResult(
        line=line, decision=decision, qty=shown, reason=main, reasons=[main] + [x for x in reasons if x != main],
        review_date=review, order_date=plan.today if decision in (BUY, ADJUST) else None,
        eta=plan.arrival if decision in (BUY, ADJUST) else None, unit_price_usd=cost.price_usd,
        landed_unit_usd=cost.landed_usd, line_total_usd=(shown * cost.landed_usd if cost.landed_usd else None),
        margin_pct=cost.margin_pct, firm_part=min(shown, max(firm_short - already_allocated, 0.0)), **common,
    )
    out.confidence = _confidence(plan, mapping, cost, soft_stale, cash_known)
    out.evidence = {
        "F": round(plan.F, 2), "U": round(plan.U, 2), "SS": round(plan.SS, 2), "S": round(plan.S, 2),
        "I": round(plan.I, 2), "need": round(plan.raw_need, 2), "allocated_before": round(already_allocated, 2),
        "rate_per_day": round(plan.rate, 4), "lead_days": plan.lead_days, "lead_source": plan.lead_source,
        "moq": moq, "pack": pack, "price_source": cost.source, "map": mapping.how, "unit_factor": mapping.factor,
        "abc": plan.abc, "xyz": plan.xyz, "method": plan.method,
    }
    return out


def _review_date(plan: ItemPlan, policy: Policy) -> date:
    """When to look again: when cover (stock + inbound) runs down to a lead time's worth, else after the review days."""
    review = plan.today + timedelta(days=int(policy.get("review_days")))
    if plan.rate > 0:
        cover_days = (plan.S + plan.I - plan.F - plan.SS) / plan.rate - plan.lead_days
        if cover_days > 0:
            review = min(review, plan.today + timedelta(days=max(int(cover_days), 1)))
        else:
            review = plan.today + timedelta(days=1)
    return review


# ------------------------------------------------------------------------------------------------ the basket

def _priority(r: LineResult) -> tuple:
    """Lower sorts first = cut first: no firm orders, then class C before A, then lowest margin."""
    abc = r.plan.abc if r.plan else "C"
    return (r.firm_part > 0, r.plan.critical if r.plan else False, {"A": 2, "B": 1}.get(abc, 0),
            r.margin_pct if r.margin_pct is not None else 0.0)


def credit_limit(policy: Policy, own_codes: list[str]) -> float | None:
    """The supplier's approved unused credit; None = its terms are taken as written."""
    table = policy.get("supplier_credit_usd")
    for c in own_codes:
        if c in table:
            return max(float(table[c]), 0.0)
    return 0.0 if policy.get("credit_must_be_approved") else None


def _payments(results: list[LineResult], policy: Policy, scenario: Scenario, today: date,
              own_codes: list[str] | None = None) -> list[Payment]:
    left = credit_limit(policy, own_codes or [])
    default = costing.parse_terms(str(policy.get("default_payment_terms"))) or [costing.Term(1.0, "order")]
    out: list[Payment] = []
    for r in results:
        if r.decision not in (BUY, ADJUST) or not r.qty or r.unit_price_usd is None:
            continue
        terms = [costing.Term(1.0, "order")] if scenario.credit_withdrawn else (
            costing.parse_terms(r.line.payment_terms) or default)
        cost = costing.UnitCost(r.unit_price_usd, r.landed_unit_usd, (r.landed_unit_usd or 0) - r.unit_price_usd,
                                "", "", None, None, False)
        eta = r.eta or today
        for p in costing.schedule(r.line.row_no, r.qty, cost, terms, today, eta, float(policy.get("vat_pct"))):
            if left is None or p.what != "balance" or p.day <= eta:
                out.append(p)
                continue
            on_credit = min(p.usd, left)  # deferred only inside the approved credit; the rest is due on arrival
            left -= on_credit
            if on_credit > 1e-9:
                out.append(Payment(p.day, on_credit, p.what, p.line_row))
            if p.usd - on_credit > 1e-9:
                out.append(Payment(eta, p.usd - on_credit, "balance_over_credit", p.line_row))
    return out


def apply_cash_limit(results: list[LineResult], snap: Snapshot, policy: Policy, scenario: Scenario,
                     horizon_end: date, own_codes: list[str] | None = None
                     ) -> tuple[list[Payment], float | None, bool, float]:
    """Cuts the basket until the dated cash fits, firm customer quantities last. Returns
    (payments, available USD, breach left after cuts, USD cut)."""
    available = costing.cash_available_usd(snap.cash_uzs, policy, scenario.fx_shock)
    payments = _payments(results, policy, scenario, snap.today, own_codes)
    if available is None:
        return payments, None, False, 0.0
    gap, _ = costing.worst_gap(payments, snap.ap_due, available, horizon_end)
    cut_usd = 0.0
    for r in sorted((r for r in results if r.decision in (BUY, ADJUST) and r.qty), key=_priority):
        if gap <= 1e-6:
            break
        unit = r.landed_unit_usd or r.unit_price_usd or 0
        if unit <= 0:
            continue
        _moq, pack = policy.rules(r.item_code or "", sorted(snap.items[r.item_code].suppliers) if r.item_code in
                                  snap.items else [])
        keep = max(r.firm_part, 0.0)
        can_cut = (r.qty or 0) - keep
        if can_cut <= 0:
            continue
        units = min(can_cut, math.ceil(gap / (unit * (1 + float(policy.get("vat_pct")))) / pack) * pack)
        new_qty = max((r.qty or 0) - units, keep)
        cut_usd += ((r.qty or 0) - new_qty) * unit
        r.qty = new_qty
        r.line_total_usd = new_qty * unit
        if "CASH_LIMIT" not in r.reasons:
            r.reasons.append("CASH_LIMIT")
        if new_qty <= 0:
            r.decision, r.qty, r.reason, r.order_date, r.eta, r.line_total_usd = HOLD, None, "CASH_LIMIT", None, None, None
        else:
            r.decision, r.reason = ADJUST, "CASH_LIMIT"
        payments = _payments(results, policy, scenario, snap.today, own_codes)
        gap, _ = costing.worst_gap(payments, snap.ap_due, available, horizon_end)
    return payments, available, gap > 1e-6, cut_usd


def find_duplicates(lines: list[OrderLine]) -> set[int]:
    """Rows repeating an earlier row's code, quantity, unit, reference and date exactly (the later ones)."""
    seen: set[tuple] = set()
    dup: set[int] = set()
    for line in lines:
        key = (line.code.strip().upper(), line.qty, line.unit.strip().lower(), line.ref.strip().upper(),
               line.required_date)
        if line.code and key in seen:
            dup.add(line.row_no)
        seen.add(key)
    return dup


def analyse(lines: list[OrderLine], mappings: dict[int, Mapping], snap: Snapshot, policy: Policy, *,
            supplier: str = "", supplier_codes: list[str] | None = None, company: str = "",
            target_date: date | None = None, scenario: Scenario = BASE, with_scenarios: bool = True) -> Analysis:
    supplier_codes = supplier_codes or []
    policy = with_fx(policy, snap)
    computed = demand.abc_classes(snap.items)
    abc = {code: item.abc or computed[code] for code, item in snap.items.items()}
    hard, soft = _stale(snap, policy)
    cash_known = snap.cash_uzs is not None
    duplicates = find_duplicates(lines)
    plans: dict[str, ItemPlan] = {}
    allocated: dict[str, float] = {}
    results: list[LineResult] = []
    for line in lines:
        mapping = mappings.get(line.row_no) or Mapping(None, problem="UNKNOWN_SKU")
        item = snap.items.get(mapping.item_code or "")
        plan = None
        if item is not None:
            if item.code not in plans:
                plans[item.code] = plan_item(item, snap, policy, abc.get(item.code, "C"),
                                             target=line.required_date or target_date, scenario=scenario)
            plan = plans[item.code]
        r = decide_line(line, mapping, item, plan, policy, already_allocated=allocated.get(mapping.item_code or "", 0.0),
                        hard_stale=hard, soft_stale=soft, deposits=snap.deposits, cash_known=cash_known,
                        fx_shock=scenario.fx_shock, duplicate=line.row_no in duplicates)
        if r.item_code and r.decision in (BUY, ADJUST):
            allocated[r.item_code] = allocated.get(r.item_code, 0.0) + (r.qty or 0)
        results.append(r)

    flag_overdue_customers(results, snap, policy)
    flag_alternatives(results, snap, policy, supplier_codes)
    exceptions: list[str] = []
    if hard:
        exceptions.append("STALE_DATA: " + ", ".join(hard))
    if soft:
        exceptions.append("stale (non-critical): " + ", ".join(soft))
    if not cash_known:
        if policy.get("cash_required"):
            for r in results:
                if r.decision in (BUY, ADJUST):
                    r.decision, r.qty, r.reason, r.order_date, r.eta, r.line_total_usd = (
                        HOLD, None, "CASH_UNKNOWN", None, None, None)
                    r.reasons.insert(0, "CASH_UNKNOWN")
        exceptions.append("CASH_UNKNOWN")
    horizon = max([p.horizon_end for p in plans.values()] + [snap.today])
    payments, available, breach, cut = apply_cash_limit(results, snap, policy, scenario, horizon, supplier_codes)
    arrears = {c: snap.ap_overdue_by[c] for c in supplier_codes if snap.ap_overdue_by.get(c)}
    if arrears:
        exceptions.append("SUPPLIER_ARREARS: " + ", ".join(sorted(arrears)))
    if breach:
        exceptions.append("CASH_LIMIT: firm customer quantities alone exceed the cash — financing decision needed")

    additional = additional_items(snap, policy, abc, supplier_codes, set(plans), scenario) if supplier_codes else []
    assumptions = [f"policy default: {k}" for k in policy.defaults_used]
    assumptions.append("customer receipts not counted as cash (conservative)")
    if snap.fx_rates:
        assumptions.append("FX from the approved rates file: " + ", ".join(
            f"{c} {v[0]:g} ({v[1]})" for c, v in sorted(snap.fx_rates.items())))
    assumptions.append("sales = SAP invoices − credit notes (Billz cheques reach SAP as invoices; never added twice)")

    analysis = Analysis(
        run_key="", snapshot_id=snap.id, policy_version=policy.version, code_version=CODE_VERSION, today=snap.today,
        supplier=supplier, supplier_codes=supplier_codes, company=company, target_date=target_date,
        results=results, additional=additional, payments=payments, cash_available_usd=available,
        cash_breach=breach, cash_cut_usd=cut, scenarios=[], exceptions=exceptions, assumptions=assumptions,
    )
    analysis.mix = supplier_mix(results, snap, policy, supplier_codes)
    if with_scenarios and scenario == BASE:
        analysis.scenarios = [scenario_summary(analysis, BASE)] + [
            scenario_summary(analyse(lines, mappings, snap, policy, supplier=supplier, supplier_codes=supplier_codes,
                                     company=company, target_date=target_date, scenario=s, with_scenarios=False), s)
            for s in scenarios(policy)[1:] + ([Scenario("pipeline", pipeline=True)] if snap.pipeline else [])
        ]
    return analysis


def with_fx(policy: Policy, snap: Snapshot) -> Policy:
    """The policy with the approved rates file's fresh rates instead of its own (same version: the snapshot carries
    the rates, so the run stays reproducible)."""
    if not snap.fx_rates:
        return policy
    import copy

    values = copy.deepcopy(policy.values)
    values["fx_usd"] = {**values["fx_usd"], **{c: float(v[0]) for c, v in snap.fx_rates.items()}}
    return Policy(version=policy.version, values=values, defaults_used=policy.defaults_used)


def alternatives(r: LineResult, snap: Snapshot, policy: Policy, own_codes: list[str]) -> list[dict[str, Any]]:
    """Other suppliers' valid offers for a purchase line that are clearly cheaper landed, or arrive before a shortage
    the chosen supplier can't cover (spec «Select a feasible mix»: compare suppliers across the basket). Pure."""
    if r.decision not in (BUY, ADJUST) or not r.item_code or r.landed_unit_usd is None:
        return []
    saving = float(policy.get("alt_supplier_min_saving"))
    out = []
    for q in snap.quotes:
        if q["item_code"] != r.item_code or q["supplier"] in own_codes:
            continue
        fx = policy.fx(q["currency"])
        if fx is None:
            continue
        landed = q["price"] * fx * (1 + sum(policy.landed_pct([q["supplier"]]).values()))
        lead = int(q.get("lead_days") or policy.get("default_lead_days"))
        eta = snap.today + timedelta(days=lead)
        short = r.plan.shortage_date if r.plan else None
        cheaper = landed <= r.landed_unit_usd * (1 - saving)
        faster = bool(short and r.eta and r.eta > short and eta <= short)
        if cheaper or faster:
            out.append({"supplier": q["supplier"], "landed_unit_usd": round(landed, 4), "lead_days": lead,
                        "eta": eta.isoformat(), "valid_until": q.get("valid_until"),
                        "moq_ok": not q.get("moq") or (r.qty or 0) >= float(q["moq"]),
                        "why": "cheaper" if cheaper else "faster"})
    return sorted(out, key=lambda x: (x["landed_unit_usd"], x["lead_days"], x["supplier"]))


def supplier_mix(results: list[LineResult], snap: Snapshot, policy: Policy, own_codes: list[str]) -> dict[str, Any]:
    """The whole order over the suppliers with valid offers: every combination is tried (at most 7 other suppliers);
    each line goes to the offer that arrives before its shortage, then the cheapest landed; MOQ, the supplier's
    smallest order and the fixed cost of one more order count. A suggestion only. {} without a better split. Pure."""
    from itertools import combinations

    lines = [r for r in results if r.decision in (BUY, ADJUST) and r.qty and r.landed_unit_usd is not None]
    if not lines or not snap.quotes or not own_codes:
        return {}
    own = own_codes[0]
    fixed, smallest = policy.get("order_fixed_cost_usd"), policy.get("supplier_min_order_usd")
    offers: list[dict[str, tuple[float, date]]] = []
    for r in lines:
        mine = {own: (r.landed_unit_usd, r.eta or snap.today)}
        for q in snap.quotes:
            rate = policy.fx(q["currency"])
            if q["item_code"] != r.item_code or q["supplier"] in own_codes or rate is None:
                continue
            if q.get("moq") and r.qty < float(q["moq"]):
                continue
            offer = (q["price"] * rate * (1 + sum(policy.landed_pct([q["supplier"]]).values())),
                     snap.today + timedelta(days=int(q.get("lead_days") or policy.get("default_lead_days"))))
            if q["supplier"] not in mine or offer < mine[q["supplier"]]:
                mine[q["supplier"]] = offer
        offers.append(mine)
    count: dict[str, int] = {}
    for mine in offers:
        for c in mine:
            count[c] = count.get(c, 0) + 1
    others = sorted((c for c in count if c != own), key=lambda c: (-count[c], c))[:7]

    def late(r: LineResult, eta: date) -> bool:
        return bool(r.plan and r.plan.shortage_date and eta > r.plan.shortage_date)

    def plan_for(group: tuple[str, ...]) -> tuple[tuple, dict[str, list[str]]] | None:
        split: dict[str, list[str]] = {}
        spend: dict[str, float] = {}
        lates = 0
        for r, mine in zip(lines, offers, strict=True):
            options = sorted((late(r, mine[c][1]), mine[c][0], c) for c in group if c in mine)
            if not options:
                return None
            is_late, price, card = options[0]
            lates += is_late
            split.setdefault(card, []).append(str(r.item_code))
            spend[card] = spend.get(card, 0.0) + price * (r.qty or 0)
        if any(total < float(smallest.get(c) or 0) for c, total in spend.items()):
            return None
        cost = sum(spend.values()) + sum(float(fixed.get(c) or 0) for c in spend)
        return (lates, round(cost, 2), len(spend), tuple(sorted(spend))), split

    base = plan_for((own,))
    best = base
    pool = (own, *others)
    for n in range(1, len(pool) + 1):
        for group in combinations(pool, n):
            found = plan_for(group)
            if found and (best is None or found[0] < best[0]):
                best = found
    if best is None or (base is not None and best[0][:2] == base[0][:2]):
        return {}
    return {"split": best[1], "late": best[0][0], "cost_usd": best[0][1],
            "base_late": base[0][0] if base else None, "base_cost_usd": base[0][1] if base else None}


def flag_alternatives(results: list[LineResult], snap: Snapshot, policy: Policy, own_codes: list[str]) -> None:
    if not snap.quotes:
        return
    for r in results:
        alts = alternatives(r, snap, policy, own_codes)
        if alts:
            if "ALT_SUPPLIER" not in r.reasons:
                r.reasons.append("ALT_SUPPLIER")
            r.evidence["alternatives"] = [f"{a['supplier']}: ${a['landed_unit_usd']:g}, {a['lead_days']} кун"
                                          for a in alts[:3]]


def overdue_customers(item_code: str, snap: Snapshot, policy: Policy) -> list[str]:
    """CardCodes with a firm order for this item and debt overdue past ``ar_overdue_days``. Pure."""
    limit = int(policy.get("ar_overdue_days"))
    _po, so_of = _by_item(snap)
    out = {l.card_code for l in so_of.get(item_code, [])
           if l.qty > 0 and l.card_code and (snap.ar.get(l.card_code) or {}).get("max_days", 0) > limit}
    return sorted(out)


def flag_overdue_customers(results: list[LineResult], snap: Snapshot, policy: Policy) -> None:
    """Marks lines whose firm demand comes from customers with long-overdue debt (spec «AR AP and credit»)."""
    if not snap.ar:
        return
    for r in results:
        if r.item_code and r.plan is not None and r.plan.F > 0:
            late = overdue_customers(r.item_code, snap, policy)
            if late:
                if "CUSTOMER_OVERDUE" not in r.reasons:
                    r.reasons.append("CUSTOMER_OVERDUE")
                r.evidence["overdue_customers"] = late
                r.confidence = round(max(r.confidence - 0.05, 0.05), 2)


def additional_items(snap: Snapshot, policy: Policy, abc: dict[str, str], supplier_codes: list[str],
                     uploaded: set[str], scenario: Scenario) -> list[ItemPlan]:
    """The supplier's other items with a projected shortage — suggested apart, never put into the order."""
    found: list[ItemPlan] = []
    codes = set(supplier_codes)
    for item in snap.items.values():
        if item.code in uploaded or not (item.suppliers & codes) or not item.purchasable or item.frozen:
            continue
        if item.code in policy.get("blocked_items") or item.code in policy.get("phase_out_items"):
            continue
        plan = plan_item(item, snap, policy, abc.get(item.code, "C"), scenario=scenario)
        if plan.raw_need > 1e-9 and (plan.rate > 0 or plan.F > 0):
            moq, pack = policy.rules(item.code, sorted(item.suppliers))
            plan.notes = plan.notes + [f"SUGGEST:{round_order(plan.raw_need, moq, pack):g}"]
            found.append(plan)
    found.sort(key=lambda p: (p.shortage_date or date.max, -p.raw_need, p.item_code))
    return found[: int(policy.get("max_additional_items"))]


def suggested_qty(plan: ItemPlan) -> float:
    for note in plan.notes:
        if note.startswith("SUGGEST:"):
            return float(note.split(":", 1)[1])
    return 0.0


# ------------------------------------------------------------------------------------------------ summaries

def totals(results: list[LineResult]) -> dict[str, float]:
    req_units = sum(r.requested_units or 0 for r in results)
    rec_units = sum(r.qty or 0 for r in results if r.decision in (BUY, ADJUST))
    req_spend = sum((r.requested_units or 0) * (r.landed_unit_usd or 0) for r in results)
    rec_spend = sum(r.line_total_usd or 0 for r in results if r.decision in (BUY, ADJUST))
    avoided = sum(max((r.requested_units or 0) - (r.qty or 0), 0) * (r.landed_unit_usd or 0)
                  for r in results if r.decision in (ADJUST, WAIT, DO_NOT_ORDER))
    return {"requested_units": req_units, "recommended_units": rec_units, "requested_spend_usd": req_spend,
            "recommended_spend_usd": rec_spend, "avoided_usd": avoided}


def scenario_summary(a: Analysis, s: Scenario) -> dict[str, Any]:
    t = totals(a.results)
    return {"scenario": s.name, "recommended_units": t["recommended_units"],
            "recommended_spend_usd": round(t["recommended_spend_usd"], 2), "cash_breach": a.cash_breach,
            "cash_cut_usd": round(a.cash_cut_usd, 2),
            "holds": sum(1 for r in a.results if r.decision == HOLD),
            "shortages": sum(1 for r in a.results if r.plan and r.plan.shortfall_before_arrival > 0)}


def fingerprint(a: Analysis) -> str:
    """A hash of every decision and figure — two runs on the same inputs give the same one (acceptance test 6)."""
    rows = [(r.line.row_no, r.decision, r.qty, r.reason, sorted(r.reasons), r.evidence,
             None if r.line_total_usd is None else round(r.line_total_usd, 6)) for r in a.results]
    extra = [(p.item_code, round(p.raw_need, 6)) for p in a.additional]
    pays = [(p.day.isoformat(), round(p.usd, 6), p.what, p.line_row) for p in a.payments]
    blob = json.dumps([rows, extra, pays, a.mix, a.scenarios, a.snapshot_id, a.policy_version, a.code_version],
                      sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


def decisions_changed(old: list[dict[str, Any]], new: Analysis) -> list[tuple[int, str, str, Any, Any]]:
    """(row, old decision, new decision, old qty, new qty) for every line whose decision or quantity moved."""
    before = {int(o["row_no"]): o for o in old}
    out = []
    for r in new.results:
        o = before.get(r.line.row_no)
        if o is None:
            continue
        if o.get("decision") != r.decision or (o.get("qty") or 0) != (r.qty or 0):
            out.append((r.line.row_no, o.get("decision"), r.decision, o.get("qty"), r.qty))
    return out


def as_record(r: LineResult) -> dict[str, Any]:
    """One line's result as stored in ``aipro_lines`` (JSON-safe)."""
    d = {k: v for k, v in asdict(r).items() if k not in ("plan", "line")}
    d["row_no"] = r.line.row_no
    d["line"] = {k: v for k, v in asdict(r.line).items() if k != "raw"}
    return json.loads(json.dumps(d, default=str))

