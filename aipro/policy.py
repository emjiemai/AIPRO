"""AIPRO policy — every threshold the decisions use, editable and versioned (spec: «All thresholds … must be editable
approved policy. AIPRO may propose changes with evidence; it must not change policy itself»).

The stored policy is one JSON document per version in ``aipro_policy`` (the newest active row wins). Whatever it
leaves out falls back to ``DEFAULTS`` below — conservative values, listed on the workbook's Sources_Exceptions sheet as
assumptions until EMJIEM sets its own. Only the Director (or IT on his written word) adds a version; the agent only
reads.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

# Service level → z (one-sided normal quantile), the few levels policy may use.
Z_FOR_SERVICE = {0.80: 0.842, 0.85: 1.036, 0.90: 1.282, 0.95: 1.645, 0.97: 1.881, 0.98: 2.054, 0.99: 2.326,
                 0.995: 2.576}

DEFAULTS: dict[str, Any] = {
    # Service targets by ABC class; critical items (spares a service obligation needs) get their own.
    "service_level": {"A": 0.97, "B": 0.95, "C": 0.90},
    "critical_service_level": 0.99,
    "critical_items": [],  # SAP item codes
    "critical_groups": [],  # SAP item group names
    "critical_min_stock": 1,  # a critical spare keeps at least this many even with no recent sales
    # Timing.
    "review_days": 14,  # how often the item is reviewed (horizon = lead time + this)
    "default_lead_days": 45,  # when neither the supplier's open POs nor policy say otherwise
    "lead_days_by_supplier": {},  # CardCode → days
    "overdue_po_grace_days": 14,  # an open PO line this many days past its date no longer counts as inbound
    # Data freshness (hours). A stale critical source → HOLD.
    "max_age_hours": {"sap_stock": 6, "sap_po": 6, "sap_so": 6, "sap_sales": 30, "sap_products": 30,
                      "stock_history": 50, "cash": 48, "sap_ar": 30, "omai_ageing": 192},
    "critical_sources": ["sap_stock", "sap_po", "sap_so", "sap_sales", "sap_products"],
    "min_history_days": 14,  # fewer in-stock days → the rate is labelled low-confidence
    # Coverage limits.
    "max_coverage_days": 180,
    "excess_coverage_days": 365,  # stock beyond this with no firm orders → DO NOT ORDER (excess)
    "aged_days": 180,  # stock whose last receipt is older → «aged» value
    "dead_days": 365,  # no sales in 90 days and last receipt older than this → «dead»
    "shelf_life_days": {},  # item code or group → days (detergents, chemicals: FEFO, coverage capped)
    "expiry_margin_days": 30,
    # Lifecycle: phase-out items are never re-ordered beyond firm customer orders.
    "phase_out_items": [],
    "blocked_items": [],
    # Season: group (or "*") → {"1".."12": factor}.
    "season_index": {},
    # Order rules by item code: {"moq": n, "pack": n}; by supplier CardCode the same.
    "order_rules": {},
    "supplier_rules": {},
    # Money. Rates are USD per one unit of the currency (SAP's local currency is USD).
    "fx_usd": {"USD": 1.0, "UZS": 1 / 12800, "EUR": 1.08, "CNY": 0.138, "RUB": 0.0105},
    "landed_cost_pct": {"freight": 0.0, "insurance": 0.0, "duty": 0.0, "handling": 0.0},  # of the net price
    "landed_cost_pct_by_supplier": {},
    "vat_pct": 0.12,  # import VAT, recoverable: cash timing only, never cost
    "min_margin_pct": 0.0,  # below this (and no firm orders) → DO NOT ORDER
    "default_payment_terms": "100% advance",
    "cash_reserve_uzs": 0,
    "cash_required": False,  # True: an unreadable 1C cash position → HOLD for the whole basket
    "supplier_credit_usd": {},  # CardCode → approved unused credit
    # Customer debt: a firm order from a customer with debt overdue more than this many days is flagged (the order
    # still counts — whether to ship on credit is not AIPRO's call); customer debt is never counted as cash.
    "ar_overdue_days": 30,
    # Customer advances: a line with a customer / project reference needs a verified, cleared deposit.
    "project_advance_required": True,
    "project_advance_pct": 0.3,
    # Scenarios (Cash_Risk sheet).
    "scenario_low_demand_pct": 0.2,
    "scenario_delay_days": 30,
    "scenario_fx_shock_pct": 0.1,
    # Substitutes (spec step 6): item code → approved alternative item codes; an alternative is offered only from
    # its stock beyond its own firm orders and this many days of its own sales.
    "substitutes": {},
    "substitute_keep_days": 30,
    # Learning: the forecast method per segment (X / Y / Z / intermittent) — set only by approving a backtest
    # proposal; empty = the current method everywhere. A method is proposed only when it beats the current one by
    # backtest_min_gain (relative error) on at least backtest_min_points test windows.
    "forecast_methods": {},
    "backtest_min_gain": 0.05,
    "backtest_min_points": 20,
    # Data files (/manba): exchange rates older than this are not used (policy fx_usd instead); quotes and freight
    # without a «valid until» are used this many days after upload; another supplier's offer is shown when its
    # landed cost is at least this much lower (or it arrives before a shortage the chosen one can't cover).
    "fx_max_age_days": 7,
    "quote_max_age_days": 30,
    "alt_supplier_min_saving": 0.05,
    # New products with little history (spec: «use approved analogues … and lower confidence»): item code →
    # {"code": the analogue's SAP code, "factor": its demand × this}. Used only while the item's own history is short.
    "analogues": {},
    # SWOT: a season index below this over the next three months is «season ending».
    "season_end_index": 0.8,
    # Supplier credit: deferred payments fit inside supplier_credit_usd (above); what is over it is due on arrival.
    # True: a supplier without an approved credit has none. False: its terms are taken as written.
    "credit_must_be_approved": False,
    # One-off project sales: one document line this big a share of 90 days (and at least this many pieces) is proposed
    # for exclusion; only accepted ones (one_off_sales, by the Director's ✅) are left out of the rate.
    "one_off_share": 0.5,
    "one_off_min_qty": 5,
    "one_off_sales": {},
    # Delivery before and after transport, days by supplier CardCode or "*": {"production", "booking", "customs",
    # "local"}; and the delay to allow per transport mode as a share of the transit. Unknown stays unknown.
    "stage_days": {},
    "transit_delay_pct": {},
    # The whole order over suppliers: fixed cost of one more order and smallest order, USD by CardCode.
    "order_fixed_cost_usd": {},
    "supplier_min_order_usd": {},
    # Backtest early when the last 28 days' error is this many times the tested one.
    "drift_ratio": 1.3,
    # Additional items: at most this many suggested.
    "max_additional_items": 50,
}


@dataclass
class Policy:
    version: int
    values: dict[str, Any]
    defaults_used: list[str] = field(default_factory=list)  # top-level keys taken from DEFAULTS

    def get(self, key: str) -> Any:
        return self.values[key]

    def service_level(self, abc: str, critical: bool) -> float:
        return float(self.values["critical_service_level"] if critical else self.values["service_level"].get(abc, 0.9))

    def z(self, abc: str, critical: bool) -> float:
        level = self.service_level(abc, critical)
        nearest = min(Z_FOR_SERVICE, key=lambda k: abs(k - level))
        return Z_FOR_SERVICE[nearest]

    def is_critical(self, code: str, group: str) -> bool:
        return code in self.values["critical_items"] or (bool(group) and group in self.values["critical_groups"])

    def lead_days(self, card_codes: list[str]) -> tuple[int, str] | None:
        table = self.values["lead_days_by_supplier"]
        for code in card_codes:
            if code in table:
                return int(table[code]), "policy_supplier"
        return None

    def rules(self, code: str, card_codes: list[str]) -> tuple[float, float]:
        """(MOQ, pack size) — the item's own rule first, then the supplier's; 0 / 1 when none."""
        rule = self.values["order_rules"].get(code)
        if rule is None:
            rule = next((self.values["supplier_rules"][c] for c in card_codes if c in self.values["supplier_rules"]), {})
        return float(rule.get("moq") or 0), max(float(rule.get("pack") or 1), 1.0)

    def landed_pct(self, card_codes: list[str]) -> dict[str, float]:
        by_supplier = self.values["landed_cost_pct_by_supplier"]
        for code in card_codes:
            if code in by_supplier:
                return {**self.values["landed_cost_pct"], **by_supplier[code]}
        return dict(self.values["landed_cost_pct"])

    def season(self, group: str, month: int) -> float:
        table = self.values["season_index"]
        by_group = table.get(group) or table.get("*") or {}
        return float(by_group.get(str(month), by_group.get(month, 1.0)))

    def shelf_life(self, code: str, group: str) -> int | None:
        table = self.values["shelf_life_days"]
        value = table.get(code, table.get(group)) if group else table.get(code)
        return int(value) if value else None

    def fx(self, currency: str, shock: float = 0.0) -> float | None:
        """USD per unit. A shock makes third currencies (EUR, CNY…) dearer against USD; the so'm side of a shock
        (cash worth fewer dollars) is applied to the cash position in ``costing``."""
        cur = (currency or "USD").upper()
        rate = self.values["fx_usd"].get(cur)
        if rate is None:
            return None
        return float(rate) * (1 + shock) if cur not in ("USD", "UZS") else float(rate)


async def stored() -> tuple[int, dict[str, Any]]:
    """The newest stored policy document as written (version 0 and {} when none) — the base of a new version."""
    import json

    from aipro.db import fetch_one

    row = await fetch_one("SELECT version, body FROM aipro_policy ORDER BY version DESC LIMIT 1")
    if row is None:
        return 0, {}
    body = row["body"] if isinstance(row["body"], dict) else json.loads(row["body"] or "{}")
    return int(row["version"]), body


def build(stored: dict[str, Any] | None, version: int = 0) -> Policy:
    """A Policy from a stored JSON document, every missing key from DEFAULTS; unknown keys are refused."""
    stored = stored or {}
    unknown = sorted(set(stored) - set(DEFAULTS))
    if unknown:
        raise ValueError(f"unknown policy keys: {', '.join(unknown)}")
    values = copy.deepcopy(DEFAULTS)
    used = [k for k in DEFAULTS if k not in stored]
    for key, value in stored.items():
        if isinstance(DEFAULTS[key], dict) and isinstance(value, dict) and key in ("max_age_hours", "service_level",
                                                                                    "landed_cost_pct", "fx_usd"):
            values[key] = {**DEFAULTS[key], **value}
        else:
            values[key] = value
    for level in list(values["service_level"].values()) + [values["critical_service_level"]]:
        if not 0.5 <= float(level) < 1:
            raise ValueError("service levels must be between 0.5 and 1")
    return Policy(version=version, values=values, defaults_used=used)


async def load() -> Policy:
    """The newest stored policy (version 0 = defaults only)."""
    from aipro.db import fetch_one

    row = await fetch_one("SELECT version, body FROM aipro_policy ORDER BY version DESC LIMIT 1")
    if row is None:
        return build(None, 0)
    return build(row["body"] or {}, int(row["version"]))


async def save(body: dict[str, Any], set_by: str, note: str = "") -> int:
    """A new policy version (validated first). Returns the version number."""
    import json

    from aipro.db import fetch_one

    build(body)  # raises on unknown keys / bad levels
    row = await fetch_one(
        """INSERT INTO aipro_policy (version, body, set_by, note)
           VALUES ((SELECT coalesce(max(version), 0) + 1 FROM aipro_policy), %s::jsonb, %s, %s)
           RETURNING version""",
        (json.dumps(body, ensure_ascii=False), set_by, note),
    )
    return int(row["version"]) if row else 0
