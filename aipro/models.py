"""AIPRO's data shapes — plain dataclasses, no I/O."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

# The five decisions (spec "Mandatory decisions for every uploaded line").
BUY = "BUY"
ADJUST = "ADJUST"
WAIT = "WAIT"
DO_NOT_ORDER = "DO NOT ORDER"
HOLD = "HOLD"
DECISIONS = (BUY, ADJUST, WAIT, DO_NOT_ORDER, HOLD)


@dataclass
class OrderLine:
    """One row of the uploaded order, as written. ``qty`` is in the row's own unit."""

    row_no: int
    line_id: str
    code: str
    name: str = ""
    qty: float | None = None
    unit: str = ""
    price: float | None = None
    currency: str = ""
    required_date: date | None = None
    ref: str = ""  # customer / project reference
    incoterm: str = ""
    payment_terms: str = ""
    discount: float | None = None
    raw: dict[str, Any] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)  # reason codes found while reading


@dataclass
class Item:
    """One SAP item, summed over its usable warehouses."""

    code: str
    name: str = ""
    group: str = ""
    on_hand: float = 0.0  # usable warehouses only
    faulty: float = 0.0  # faulty / brak / quarantine warehouses (never counted as stock)
    committed: float = 0.0  # SAP IsCommited (customer orders) — informational, never deducted on its own
    on_order: float = 0.0  # SAP OnOrder — informational; inbound comes from open PO lines
    avg_price: float | None = None  # USD (SAP's local currency)
    last_price: float | None = None  # USD
    last_price_date: date | None = None
    min_level: float = 0.0
    max_level: float = 0.0
    purchasable: bool = True
    frozen: bool = False
    sold_90d: float = 0.0  # invoices − credit notes, 90 days
    sales_value_90d: float = 0.0  # USD
    in_stock_days_90d: int | None = None  # days of the 90 with usable stock; None = no stock history
    weekly_sales: list[float] = field(default_factory=list)  # oldest first, for variability
    last_receipt: date | None = None
    suppliers: set[str] = field(default_factory=set)  # SAP CardCodes that delivered or have it on order
    abc: str = ""  # set from the WHOLE item list when the snapshot is built, so a stored subset keeps it
    by_whs: dict[str, float] = field(default_factory=dict)  # usable stock per warehouse code (faulty ones out)
    # OMAI's warehouse ledger (when connected): own units SAP shows as usable but OMAI found expired / damaged /
    # quarantined — taken off the stock; and OMAI's aged / dead value and flags.
    omai_unusable: float = 0.0
    omai_aged_value: float | None = None
    omai_dead_value: float | None = None
    omai_flags: list[str] = field(default_factory=list)
    # AIPRO's own daily sales copy (last 90 days, oldest first) and the usable-stock days — for the forecast method
    # policy chose by segment (learning.py); empty until AIPRO has collected enough history.
    daily_sales: list[float] = field(default_factory=list)
    daily_instock: list[bool] = field(default_factory=list)
    sold_by_whs: dict[str, float] = field(default_factory=dict)  # 90-day net sales per warehouse (its forecast share)
    one_off_90d: float = 0.0  # units of accepted one-off project sales inside the 90 days (not recurring demand)
    promo_sold: float = 0.0  # units sold on promotion days AIPRO has daily sales for, and how many such days
    promo_days: int = 0
    promo_uncovered: bool = False  # a promotion inside the 90 days without daily sales: flagged, not corrected


@dataclass
class OpenLine:
    """An open purchase-order line (inbound) or customer-order line (firm demand)."""

    doc_entry: int
    line_num: int
    item_code: str
    qty: float  # OpenQty — partial receipts / deliveries already taken off by SAP
    due: date | None  # ShipDate, else the document's due date
    card_code: str = ""
    card_name: str = ""
    doc_date: date | None = None
    whs: str = ""
    price: float | None = None
    currency: str = ""


@dataclass
class SourceInfo:
    name: str
    captured_at: datetime | None
    rows: int = 0
    complete: bool = True
    critical: bool = True


@dataclass
class Snapshot:
    """Everything one analysis reads, frozen: the same snapshot + policy + code give the same answer."""

    id: str
    taken_at: datetime
    today: date
    items: dict[str, Item]
    po_lines: list[OpenLine]
    so_lines: list[OpenLine]
    sources: dict[str, SourceInfo]
    cash_uzs: float | None = None  # 1C class-5000 balances, so'm
    cash_at: datetime | None = None
    ap_due: list[tuple[date, float]] = field(default_factory=list)  # (due, USD) supplier invoices still to pay
    deposits: dict[str, float] = field(default_factory=dict)  # verified, cleared customer deposits by ref (USD)
    names: dict[str, str] = field(default_factory=dict)  # name key → item code (unique names only)
    suppliers: dict[str, str] = field(default_factory=dict)  # CardCode → CardName
    whs_names: dict[str, str] = field(default_factory=dict)  # WhsCode → name
    # Customer debt (SAP open invoices): CardCode → {name, max_days, overdue: {cur: amt}, total: {cur: amt}}.
    ar: dict[str, dict[str, Any]] = field(default_factory=dict)
    ap_overdue_usd: float = 0.0  # supplier invoices already past due (SAP), USD
    backtest: dict[str, float] = field(default_factory=dict)  # segment → WAPE of the method in use (newest backtest)
    onec_balances: dict[str, float] = field(default_factory=dict)  # 1C receivables / payables / advances, so'm
    # From approved files (sources.py): currency → [USD rate, date]; valid supplier quotes (resolved to SAP items);
    # valid freight options; CRM pipeline (a separate weighted scenario only).
    fx_rates: dict[str, list[Any]] = field(default_factory=dict)
    quotes: list[dict[str, Any]] = field(default_factory=list)
    freight: list[dict[str, Any]] = field(default_factory=list)
    pipeline: list[dict[str, Any]] = field(default_factory=list)
    promotions: list[dict[str, Any]] = field(default_factory=list)  # {item_code, start, end, uplift}
    ap_overdue_by: dict[str, float] = field(default_factory=dict)  # CardCode → overdue supplier invoices, USD


@dataclass
class Mapping:
    item_code: str | None
    factor: float = 1.0  # supplier units → SAP units
    how: str = ""  # 'item_code' | 'sku_map' | 'name'
    problem: str = ""  # reason code when not mapped


@dataclass
class ItemPlan:
    """The dated stock picture of one item over lead time + review interval."""

    item_code: str
    today: date
    arrival: date
    horizon_end: date
    lead_days: int
    lead_source: str
    rate: float  # forecast units / day (seasonal factor applied)
    sigma: float  # daily standard deviation
    abc: str
    xyz: str
    intermittent: bool
    critical: bool
    F: float  # firm customer quantities due by the horizon end
    U: float  # forecast left after firm orders consumed it
    SS: float
    S: float  # usable stock, less stock reserved for orders due after the horizon
    I: float  # qualifying inbound by the horizon end
    reserved_beyond: float
    uncertain_inbound: float  # undated, overdue past grace, or after the horizon
    raw_need: float
    shortage_date: date | None  # first day projected stock goes below zero before an order could arrive
    shortfall_before_arrival: float
    days_cover: float | None
    history_days: int | None
    notes: list[str] = field(default_factory=list)
    # Before buying more (spec step 6 «Use existing assets»): suggestions only, never applied by themselves.
    transfers: list[dict[str, Any]] = field(default_factory=list)  # {from, to, qty}: a warehouse short of firm orders
    expedite: list[dict[str, Any]] = field(default_factory=list)  # {doc_entry, due, qty, card_code}: ask the supplier
    substitutes: list[dict[str, Any]] = field(default_factory=list)  # {code, spare}: policy-approved alternatives
    method: str = "current"  # the forecast method used (policy forecast_methods by segment)
    backtest_wape: float | None = None  # that segment's error in the newest backtest (lowers confidence)


@dataclass
class LineResult:
    line: OrderLine
    decision: str
    qty: float | None  # SAP units; None for HOLD
    requested_units: float | None  # the request converted to SAP units
    item_code: str | None = None
    item_name: str = ""
    reason: str = ""  # main reason code
    reasons: list[str] = field(default_factory=list)  # every reason code
    review_date: date | None = None
    order_date: date | None = None
    eta: date | None = None
    unit_price_usd: float | None = None
    landed_unit_usd: float | None = None
    line_total_usd: float | None = None
    margin_pct: float | None = None
    confidence: float = 0.0
    evidence: dict[str, Any] = field(default_factory=dict)
    plan: ItemPlan | None = None
    firm_part: float = 0.0  # units protected for firm customer orders (cash cuts keep these)


@dataclass
class Payment:
    day: date
    usd: float
    what: str  # 'advance' | 'balance' | 'freight' | 'duty' | 'vat' | 'ap'
    line_row: int | None = None


@dataclass
class Analysis:
    run_key: str
    snapshot_id: str
    policy_version: int
    code_version: str
    today: date
    supplier: str
    supplier_codes: list[str]
    company: str
    target_date: date | None
    results: list[LineResult]
    additional: list[ItemPlan]
    payments: list[Payment]
    cash_available_usd: float | None
    cash_breach: bool
    cash_cut_usd: float
    scenarios: list[dict[str, Any]]
    exceptions: list[str]
    assumptions: list[str]
    mix: dict[str, Any] = field(default_factory=dict)  # the best split of the whole order over suppliers (a suggestion)
