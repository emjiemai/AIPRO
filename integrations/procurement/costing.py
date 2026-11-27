"""Landed cost, margin, payment schedule and the dated cash check — pure.

Spec «Cost cash logistics and crisis checks»:
  * landed cost = net supplier price + freight, insurance, duty, handling (documented % of the price, by supplier or
    default); recoverable VAT is never cost, only cash timing;
  * profitability = expected net selling price (SAP 90-day sales value ÷ quantity, returns netted) against landed cost;
  * cash by date = supplier advance and balance by payment terms, freight / duty / VAT on arrival, plus supplier
    invoices already due — against 1C cash less the approved reserve. Expected customer receipts are never counted as
    cash (conservative). A breach reduces the basket, protecting firm customer quantities first.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

from integrations.procurement.models import Item, OrderLine, Payment
from integrations.procurement.policy import Policy

ADVANCE_WORDS = ("advance", "prepay", "prepaid", "upfront", "предоплат", "аванс", "олдиндан", "oldindan", "avans",
                 "deposit", "tt in advance")
NET_DAYS = re.compile(r"(?:net|нетто|отсрочк\w*|кредит|credit)\D{0,4}(\d{1,3})|(\d{1,3})\s*(?:days?|дн\w*|кун)",
                      re.IGNORECASE)


@dataclass(frozen=True)
class Term:
    share: float
    when: str  # 'order' | 'arrival'
    days: int = 0


def parse_terms(text: str) -> list[Term] | None:
    """«30% advance, 70% net 30» → [30 % at order, 70 % 30 days after arrival]. None = not understood."""
    t = (text or "").lower().strip()
    if not t:
        return None
    net = 0
    m = NET_DAYS.search(t)
    if m:
        net = int(m.group(1) or m.group(2))
    terms: list[Term] = []
    # One share per segment: «30% advance, 70% net 30», «advance 30% / balance 70%», «30% аванс; 70% по прибытии».
    for segment in re.split(r"[,;/+]|\band\b|\bва\b|\bи\b", t):
        found = re.search(r"(\d{1,3}(?:\.\d+)?)\s*%", segment)
        if not found:
            continue
        share = float(found.group(1)) / 100
        when = "order" if any(w in segment for w in ADVANCE_WORDS) else "arrival"
        terms.append(Term(share, when, 0 if when == "order" else net))
    if not terms:
        if any(w in t for w in ADVANCE_WORDS):
            return [Term(1.0, "order")]
        if m:
            return [Term(1.0, "arrival", net)]
        return None
    total = sum(x.share for x in terms)
    if total > 1.0001:
        return None
    if total < 0.9999:
        terms.append(Term(round(1 - total, 6), "arrival", net))
    return terms


def net_price(line: OrderLine) -> float | None:
    if line.price is None or line.price <= 0:
        return None
    price = float(line.price)
    if line.discount:
        d = float(line.discount)
        d = d / 100 if d > 1 else d
        if 0 <= d < 1:
            price *= 1 - d
    return price


@dataclass
class UnitCost:
    price_usd: float | None  # per SAP unit
    landed_usd: float | None
    extras_usd: float  # freight + insurance + duty + handling per unit
    source: str  # 'upload' | 'sap_last_purchase' | ''
    problem: str  # '' | 'MISSING_COST' | 'MISSING_FX'
    sell_usd: float | None
    margin_pct: float | None
    landed_defaults: bool


def unit_cost(line: OrderLine, item: Item | None, factor: float, policy: Policy, card_codes: list[str],
              fx_shock: float = 0.0) -> UnitCost:
    pct = policy.landed_pct(card_codes)
    landed_defaults = all(float(v) == 0 for v in pct.values())
    price = net_price(line)
    source = ""
    if price is not None:
        rate = policy.fx(line.currency or "USD", fx_shock)
        if rate is None:
            return UnitCost(None, None, 0.0, "upload", "MISSING_FX", None, None, landed_defaults)
        price_usd = price * rate / (factor or 1.0)
        source = "upload"
    elif item is not None and item.last_price:
        price_usd = float(item.last_price)
        source = "sap_last_purchase"
    else:
        return UnitCost(None, None, 0.0, "", "MISSING_COST", None, None, landed_defaults)
    extras = price_usd * sum(float(v) for v in pct.values())
    landed = price_usd + extras
    sell = None
    if item is not None and item.sold_90d > 0 and item.sales_value_90d > 0:
        sell = item.sales_value_90d / item.sold_90d
    margin = (sell - landed) / sell if sell else None
    return UnitCost(price_usd, landed, extras, source, "", sell, margin, landed_defaults)


def schedule(row_no: int, qty: float, cost: UnitCost, terms: list[Term], order_day: date, eta: date,
             vat_pct: float) -> list[Payment]:
    """Every payment one line causes, dated."""
    if not qty or cost.price_usd is None:
        return []
    goods = qty * cost.price_usd
    out = [Payment(order_day if t.when == "order" else eta + timedelta(days=t.days), goods * t.share,
                   "advance" if t.when == "order" else "balance", row_no) for t in terms if t.share > 0]
    if cost.extras_usd:
        out.append(Payment(eta, qty * cost.extras_usd, "freight_duty", row_no))
    if vat_pct:
        out.append(Payment(eta, (goods + qty * cost.extras_usd) * vat_pct, "vat", row_no))
    return out


def cash_available_usd(cash_uzs: float | None, policy: Policy, fx_shock: float = 0.0) -> float | None:
    """1C cash less the approved reserve, in USD; a so'm shock makes the same so'm worth fewer dollars."""
    if cash_uzs is None:
        return None
    rate = float(policy.get("fx_usd").get("UZS", 1 / 12800)) / (1 + fx_shock)
    return (cash_uzs - float(policy.get("cash_reserve_uzs") or 0)) * rate


def worst_gap(payments: list[Payment], ap_due: list[tuple[date, float]], available: float,
              until: date) -> tuple[float, date | None]:
    """The largest amount by which dated outgoings (basket + supplier invoices due by then) exceed the cash, and when."""
    events = sorted([(p.day, p.usd) for p in payments] + [(d, a) for d, a in ap_due if d <= until])
    running, worst, when = 0.0, 0.0, None
    for day, amount in events:
        running += amount
        if running - available > worst + 1e-9:
            worst, when = running - available, day
    return worst, when
