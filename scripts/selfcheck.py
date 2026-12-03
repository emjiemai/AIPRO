"""AIPRO's offline checks — no database, no network, no credentials. Must end «All checks passed.»

    python scripts/selfcheck.py

The engine, reading and approval checks (the spec's worked example and its eight acceptance tests) came over from
mgmg-agents' selfcheck ``test_aipro`` (2026-11-24); the rest cover the standalone service (2026-11-28).
"""

from __future__ import annotations

import os
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
for key in ("DATABASE_URL", "MGMG_READER_URL", "OMAI_READER_URL", "OPENROUTER_API_KEY", "SAP_SL_PASSWORD", "AIPRO_TELEGRAM_BOT_TOKEN", "ONEC_LOGIN", "ONEC_PASSWORD"):
    os.environ[key] = ""  # never a real database, bot or 1C from a check
os.environ["AIPRO_WEBHOOK_SECRET"] = "test-secret"

FAILURES: list[str] = []


def check(label: str, actual: object, expected: object) -> None:
    if actual == expected:
        print(f"  ok   {label}")
    else:
        print(f"  FAIL {label}: got {actual!r}, want {expected!r}")
        FAILURES.append(label)


def check_true(label: str, condition: bool) -> None:
    check(label, bool(condition), True)


def test_aipro() -> None:
    """2026-11-24: AIPRO, the procurement agent (spec 38) — the reading, the rules and the spec's eight acceptance
    tests, offline."""
    print("AIPRO — procurement agent")
    import asyncio
    import io
    import uuid
    import zipfile
    from datetime import datetime, timedelta, timezone

    from openpyxl import Workbook, load_workbook

    from aipro.config import settings
    from aipro import costing, engine, excel_in, excel_out, flow, mapping, snapshot, store, watch
    from aipro import policy as pol
    from aipro.models import (
        ADJUST, BUY, DO_NOT_ORDER, HOLD, WAIT, Item, Mapping, OpenLine, OrderLine, Snapshot, SourceInfo)

    today = date(2026, 11, 24)
    now = datetime(2026, 11, 24, 9, tzinfo=timezone.utc)
    rate = 40 / 59  # 45 days' lead + 14 days' review → a forecast of 40 over the horizon

    def item(code="X", **kw):
        base = dict(name=f"Item {code}", on_hand=12, sold_90d=rate * 90, sales_value_90d=rate * 90 * 300,
                    in_stock_days_90d=90, weekly_sales=[5] * 12, last_price=150, suppliers={"S1"})
        base.update(kw)
        return Item(code, **base)

    def snap(items, po=(), so=(), cash=None, sources_at=now, **kw):
        srcs = {n: SourceInfo(n, sources_at) for n in ("sap_stock", "sap_po", "sap_so", "sap_sales", "sap_products")}
        return Snapshot("s", now, today, {i.code: i for i in items}, list(po), list(so), srcs, cash_uzs=cash, **kw)

    def po(code="X", qty=8.0, days=20, entry=1):
        return OpenLine(entry, 0, code, qty, today + timedelta(days=days), "S1", doc_date=today - timedelta(days=25))

    def so(code="X", qty=10.0, days=10, entry=2):
        return OpenLine(entry, 0, code, qty, today + timedelta(days=days), "C1")

    def policy(**kw):
        base = {"critical_items": ["X"], "critical_min_stock": 5, "critical_service_level": 0.8}
        base.update(kw)
        return pol.build(base)

    def run(lines, s, p, maps=None, **kw):
        maps = maps or {l.row_no: Mapping(l.code, how="item_code") for l in lines}
        return engine.analyse(lines, maps, s, p, supplier="S1", supplier_codes=["S1"], **kw)

    def line(row=2, code="X", qty=50, **kw):
        base = dict(price=150, currency="USD")
        base.update(kw)
        return OrderLine(row, str(row), code, qty=qty, **base)

    # ---- the spec's worked example: F 10 + U 30 + SS 5 − S 12 − I 8 = 25 → a request for 50 becomes ADJUST 25
    s = snap([item()], po=[po()], so=[so()])
    a = run([line()], s, policy())
    r = a.results[0]
    check("spec example: F, U, SS, S, I", [r.evidence[k] for k in ("F", "U", "SS", "S", "I", "need")],
          [10.0, 30.0, 5.0, 12.0, 8.0, 25.0])
    check("spec example: 50 asked → ADJUST 25", (r.decision, r.qty, r.reason), (ADJUST, 25.0, "NEED_LOWER"))
    check("lead time from the supplier's open POs (25 days ago → due in 20)", (r.evidence["lead_days"],
                                                                                r.evidence["lead_source"]),
          (45, "open_po_history"))
    check("asked exactly the need → BUY", run([line(qty=25)], s, policy()).results[0].decision, BUY)
    check("asked less → ADJUST up", (lambda x: (x.decision, x.qty, x.reason))(run([line(qty=10)], s, policy()).results[0]),
          (ADJUST, 25.0, "NEED_HIGHER"))

    # ---- acceptance 1: one sale / one PO counts once; partial receipts reduce the remaining inbound
    sales_line = {"ObjType": "13", "DocEntry": 7, "LineNum": 0, "ItemCode": "X", "Quantity": 3, "DocDate": "2026-11-20"}
    reach = {"DocEntry": 99, "LineNum": 0, "ItemCode": "W", "Quantity": 1, "DocDate": "2026-10-10"}  # a 6-week feed
    weekly = snapshot.weekly_sales([sales_line, dict(sales_line), reach], [], today)
    check("1: a sales line pushed twice counts once", sum(weekly["X"]), 3.0)
    credit = {"ObjType": "14", "DocEntry": 8, "LineNum": 0, "ItemCode": "X", "Quantity": 1, "DocDate": "2026-11-21"}
    check("1: a credit note nets the week", sum(snapshot.weekly_sales([sales_line, credit, reach], [], today)["X"]), 2.0)
    po_rows = [{"DocEntry": 5, "LineNum": 0, "ItemCode": "X", "Quantity": 10, "OpenQty": 4, "ShipDate": "2026-12-10",
                "CardCode": "S1"}]
    lines_once = snapshot.open_lines(po_rows + po_rows)
    check("1: a PO line pushed twice counts once, by its OpenQty (6 of 10 already received)",
          (len(lines_once), lines_once[0].qty), (1, 4.0))
    check("1: a closed PO line is not inbound", snapshot.open_lines([dict(po_rows[0], LineStatus="C")]), [])
    received = snap([item(on_hand=18)], po=[po(qty=2)], so=[so()])  # 6 of the PO's 8 arrived: stock +6, open 2
    p_before = engine.plan_item(item(), snap([item()], po=[po()], so=[so()]), policy(), "A")
    p_after = engine.plan_item(received.items["X"], received, policy(), "A")
    check("1: a receipt moves units from I to S — the need is unchanged",
          (round(p_before.raw_need, 6), round(p_after.raw_need, 6)), (25.0, 25.0))
    items_b = snapshot.build_items(
        [{"ItemCode": "X", "ItemName": "X", "OnHand": 99}], [{"ItemCode": "X", "WhsCode": "01", "OnHand": 5},
                                                             {"ItemCode": "X", "WhsCode": "06", "OnHand": 3}],
        [{"ItemCode": "X", "WhsCode": "01", "Quantity": 9, "LineTotal": 900}],
        [{"WhsCode": "01", "WhsName": "Garmin Abay"}, {"WhsCode": "06", "WhsName": "Garmin faulty"}],
        stock_days={"": 30, "X": 60}, weekly={}, po=[], receipts=[("X", "S9", date(2026, 1, 5))])
    x = items_b["X"]
    check("1: stock from the warehouses (faulty kept apart, OITM total not added)", (x.on_hand, x.faulty), (5.0, 3.0))
    check("1: sales only from SAP (Billz reaches SAP as invoices)", (x.sold_90d, x.sales_value_90d), (9.0, 900.0))
    check("in-stock days and suppliers from history and receipts", (x.in_stock_days_90d, x.suppliers, x.last_receipt),
          (60, {"S9"}, date(2026, 1, 5)))
    hist = [(today - timedelta(days=d), "X", 1.0 if d % 2 else 0.0) for d in range(1, 31)]
    days = snapshot.in_stock_days(hist, set(), today)
    check("stock-out days are not demand: 15 of 30 known days in stock + 60 unknown", (days["X"], days[""]), (75, 60))
    check("under 7 known days → no stock history", snapshot.in_stock_days(hist[:3], set(), today), None)

    # ---- acceptance 2: forecast and firm orders never overlap; reservations once; late inbound can't cover
    p_big = engine.plan_item(item(), snap([item()], so=[so(qty=50)]), policy(), "A")
    check("2: firm orders consume the forecast (F 50 ≥ forecast 40 → U 0)", (p_big.F, round(p_big.U, 6)), (50.0, 0.0))
    committed = item(committed=10)
    p_c = engine.plan_item(committed, snap([committed], so=[so()]), policy(), "A")
    check("2: stock committed to an order inside F stays in S (never deducted twice)", p_c.S, 12.0)
    p_far = engine.plan_item(committed, snap([committed], so=[so(), so(qty=5, days=200, entry=3)]), policy(), "A")
    check("2: stock reserved for an order after the horizon leaves S", (p_far.S, p_far.reserved_beyond), (7.0, 5.0))
    late = item(on_hand=0, sold_90d=0, sales_value_90d=0, weekly_sales=[])
    s_late = snap([late], po=[po(qty=10, days=30)], so=[so(qty=10, days=5)])
    p_late = engine.plan_item(late, s_late, pol.build({}), "C")
    check("2: a receipt on day 30 can't cover a customer's day 5 — shortage flagged on day 5",
          (p_late.shortage_date, p_late.shortfall_before_arrival, "SHORTAGE_BEFORE_ARRIVAL" in p_late.notes),
          (today + timedelta(days=5), 10.0, True))
    far_po = OpenLine(1, 0, "X", 8, today + timedelta(days=120), "S1")  # no order date: lead time from policy (45)
    p_after_h = engine.plan_item(item(), snap([item()], po=[far_po], so=[so()]), policy(), "A")
    check("2: a PO due after the horizon is not inbound", (p_after_h.I, p_after_h.uncertain_inbound), (0.0, 8.0))

    # ---- acceptance 3: discounts, aged stock and MOQ can't make an unjustified purchase
    disc = run([line(discount=50)], s, policy()).results[0]
    check("3: a 50 % discount doesn't change the quantity", (disc.decision, disc.qty), (ADJUST, 25.0))
    check("3: …only the price", disc.unit_price_usd, 75.0)
    aged = item("Y", on_hand=400, sold_90d=0, sales_value_90d=0, weekly_sales=[], last_receipt=date(2024, 1, 1))
    r_aged = run([line(code="Y", qty=100, discount=60)], snap([aged]), policy()).results[0]
    check("3: aged stock, no demand, a discount → DO NOT ORDER 0", (r_aged.decision, r_aged.qty, r_aged.reason),
          (DO_NOT_ORDER, 0.0, "NO_DEMAND"))
    covered = item(on_hand=200)
    r_moq = run([line(qty=100)], snap([covered], so=[so()]), policy(order_rules={"X": {"moq": 100, "pack": 10}})).results[0]
    check("3: no need → the MOQ creates no order", (r_moq.decision, r_moq.qty), (WAIT, 0.0))
    r_round = run([line(qty=25)], s, policy(order_rules={"X": {"moq": 40, "pack": 10}})).results[0]
    check("3: need 25, MOQ 40, pack 10 → 40, flagged", (r_round.decision, r_round.qty, "MOQ_ROUNDED" in r_round.reasons),
          (ADJUST, 40.0, True))
    check("round_order", [engine.round_order(x, 12, 5) for x in (0, 1, 13, 21)], [0.0, 15.0, 15.0, 25.0])
    s_cash = snap([item()], po=[po()], so=[so()], cash=12800 * 2000)  # $2,000 of cash; the basket is $3,750 + VAT
    a_cash = run([line()], s_cash, policy())
    check("3: over the cash → cut (the firm part kept)", (a_cash.results[0].decision, a_cash.results[0].reason,
                                                          a_cash.cash_cut_usd > 0), (ADJUST, "CASH_LIMIT", True))
    check("3: after the cut the basket fits the dated cash",
          costing.worst_gap(a_cash.payments, [], a_cash.cash_available_usd, today + timedelta(days=90))[0], 0.0)

    # ---- acceptance 4: unknown SKU, stale critical data, missing cost, unverified deposit → HOLD (never invented)
    r_unknown = run([line(code="NOPE")], s, policy(), maps={2: Mapping(None, problem="UNKNOWN_SKU")}).results[0]
    check("4: unknown SKU → HOLD, quantity blank", (r_unknown.decision, r_unknown.qty, r_unknown.reason),
          (HOLD, None, "UNKNOWN_SKU"))
    stale = snap([item()], po=[po()], so=[so()], sources_at=now - timedelta(hours=10))
    r_stale = run([line()], stale, policy()).results[0]
    check("4: stale SAP stock (10 h > 6 h) → HOLD", (r_stale.decision, r_stale.reason), (HOLD, "STALE_DATA"))
    no_price = item(last_price=None)
    r_cost = run([line(price=None)], snap([no_price], po=[po()], so=[so()]), policy()).results[0]
    check("4: no price in the file nor in SAP → HOLD", (r_cost.decision, r_cost.reason), (HOLD, "MISSING_COST"))
    r_fx = run([line(currency="KZT")], s, policy()).results[0]
    check("4: a currency without a rate → HOLD", r_fx.reason, "MISSING_FX")
    r_dep = run([line(ref="Hilton")], s, policy()).results[0]
    check("4: a project line without a verified deposit → HOLD", (r_dep.decision, r_dep.reason),
          (HOLD, "DEPOSIT_UNVERIFIED"))
    s_dep = snap([item()], po=[po()], so=[so()], deposits={"Hilton": 5000.0})
    check("4: the verified deposit releases it", run([line(ref="Hilton")], s_dep, policy()).results[0].decision, ADJUST)
    s_nocash = snap([item()], po=[po()], so=[so()])
    check("4: cash required and unreadable → HOLD", run([line()], s_nocash, policy(cash_required=True)).results[0].reason,
          "CASH_UNKNOWN")

    # ---- acceptance 5: expiry, critical spares, season, FX shock, delayed supply, credit withdrawal
    r_life = run([line()], s, policy(shelf_life_days={"X": 40}, expiry_margin_days=10)).results[0]
    check("5: shelf life caps the quantity (FEFO)", (r_life.qty < 25, "EXPIRY_CAP" in r_life.reasons), (True, True))
    spare = item("P", on_hand=0, sold_90d=0, sales_value_90d=0, weekly_sales=[])
    r_spare = run([line(code="P", qty=1)], snap([spare]), policy(critical_items=["P"], critical_min_stock=1)).results[0]
    check("5: a critical spare with no recent sales is still kept (BUY 1)", (r_spare.decision, r_spare.qty), (BUY, 1.0))
    r_nospare = run([line(code="P", qty=1)], snap([spare]), policy(critical_items=[])).results[0]
    check("5: the same item, not critical → DO NOT ORDER", r_nospare.decision, DO_NOT_ORDER)
    r_season = run([line()], s, policy(season_index={"*": {str(m): 0.5 for m in range(1, 13)}})).results[0]
    check("5: a seasonal decline lowers the quantity", r_season.qty < 25, True)
    eur = run([line(currency="EUR", price=100)], s, policy())
    scen = {x["scenario"]: x for x in eur.scenarios}
    check("5: an FX shock makes the EUR basket dearer", scen["disruption"]["recommended_spend_usd"] >
          scen["base"]["recommended_spend_usd"], True)
    overdue = snap([item()], po=[OpenLine(1, 0, "X", 8, today - timedelta(days=40), "S1")], so=[so()])
    r_over = run([line()], overdue, policy()).results[0]
    check("5: a PO 40 days late is not counted as inbound → more to buy", (r_over.qty, "OVERDUE_PO" in r_over.reasons),
          (33.0, True))
    s_credit = snap([item()], po=[po()], so=[so()], cash=12800 * 4300)
    a_credit = run([line(payment_terms="net 60")], s_credit, policy(vat_pct=0))
    scen = {x["scenario"]: x for x in a_credit.scenarios}
    check("5: on credit it fits; supplier credit withdrawn (pay upfront) → cut", (scen["base"]["cash_cut_usd"],
                                                                                 scen["disruption"]["cash_cut_usd"] > 0),
          (0.0, True))
    check("payment terms read", [costing.parse_terms(t) for t in ("30% advance, 70% net 30", "100% предоплата", "",
                                                                    "advance 40% / balance 60%")],
          [[costing.Term(0.3, "order"), costing.Term(0.7, "arrival", 30)], [costing.Term(1.0, "order")], None,
           [costing.Term(0.4, "order"), costing.Term(0.6, "arrival", 0)]])

    # ---- acceptance 6: same snapshot + version → same result; the workbook's totals = the engine's
    a1, a2 = run([line(), line(row=3, qty=5)], s, policy()), run([line(), line(row=3, qty=5)], s, policy())
    check("6: same inputs → same fingerprint", engine.fingerprint(a1), engine.fingerprint(a2))
    body = snapshot.to_body(s, {"X"})
    thawed = snapshot.from_body(body, "s")
    check("6: the stored snapshot reproduces the decisions", engine.fingerprint(run([line(), line(row=3, qty=5)],
                                                                                    thawed, policy())),
          engine.fingerprint(a1))
    check("6: snapshot id is the body's hash", snapshot.body_id(body), snapshot.body_id(snapshot.to_body(thawed, {"X"})))
    check("shared need: a second line of the same item gets only what is left", (a1.results[0].qty, a1.results[1].decision,
                                                                                 "SHARED_NEED" in a1.results[1].reasons),
          (25.0, WAIT, True))
    wb_bytes = excel_out.write(a1, s, policy(), show_cash=True)
    wb = load_workbook(io.BytesIO(wb_bytes))
    check("6: the six contract sheets", wb.sheetnames, ["Summary", "Order_Review", "Additional_Items", "Stock_Demand",
                                                        "Cash_Risk", "Sources_Exceptions"])
    ws = wb["Order_Review"]
    rows_ = list(ws.iter_rows(min_row=2, max_row=3, values_only=True))
    check("6: BUY/ADJUST show the quantity, WAIT shows 0", (rows_[0][8], rows_[1][8]), (25, 0))
    total_cell = ws.cell(row=4, column=19).value
    check("6: the workbook total = the engine's", (total_cell, round(engine.totals(a1.results)["recommended_spend_usd"], 2)),
          (3750.0, 3750.0))
    check("frozen header and filter", (ws.freeze_panes, bool(ws.auto_filter.ref)), ("A2", True))
    a_hold = run([line(code="NOPE")], s, policy(), maps={2: Mapping(None, problem="UNKNOWN_SKU")})
    ws_h = load_workbook(io.BytesIO(excel_out.write(a_hold, s, policy(), show_cash=True)))["Order_Review"]
    check("HOLD's quantity stays blank in the workbook", ws_h.cell(row=2, column=9).value, None)

    # ---- acceptance 7: no second approval; a changed price / quantity / terms needs a new one
    approved = store.approval_lines(a1)
    check("7: the approval is exactly the purchase lines", [(x["item_code"], x["qty"]) for x in approved], [("X", 25.0)])
    check("7: the same purchase is covered", store.approval_covers(approved, approved)[0], True)
    for label, change in (("quantity", {"qty": 30}), ("price", {"unit_price_usd": 160}),
                          ("terms", {"payment_terms": "100% advance"}), ("item", {"item_code": "Z"})):
        check(f"7: a changed {label} needs a new approval",
              store.approval_covers(approved, [dict(approved[0], **change)])[0], False)
    calls: list = []

    async def conflict(sql, params=None):
        calls.append(sql)
        return None  # ON CONFLICT DO NOTHING: the run already had its approval

    real_fetch = store.fetch_one
    store.fetch_one = conflict
    try:
        check("7: a retried tap doesn't approve twice", asyncio.run(store.record_approval(str(uuid.uuid4()), 1, a1)),
              False)
    finally:
        store.fetch_one = real_fetch
    check("7: the approval insert is ON CONFLICT DO NOTHING", "ON CONFLICT (run_id) DO NOTHING" in calls[0], True)
    moved = engine.decisions_changed([{"row_no": 2, "decision": ADJUST, "qty": 25.0}], run([line()], overdue, policy()))
    check("a decision that moved on fresh data is found (re-approval needed)", moved, [(2, ADJUST, ADJUST, 25.0, 33.0)])

    # ---- acceptance 8: macros and unsafe files refused, permissions, no formulas, no cash for others
    def zipped(names):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for n in names:
                z.writestr(n, "x")
        return buf.getvalue()

    for name, content, code in (("o.xlsm", b"", "MACRO_FILE"), ("o.xls", b"", "OLD_FORMAT"), ("o.pdf", b"", "NOT_XLSX"),
                                ("o.xlsx", b"not a zip", "NOT_XLSX"),
                                ("o.xlsx", zipped(["[Content_Types].xml", "xl/vbaProject.bin"]), "MACRO_FILE")):
        try:
            excel_in.check_file(content, name)
            got = "accepted"
        except excel_in.OrderFileError as exc:
            got = exc.code
        check(f"8: {name} refused ({code})", got, code)
    saved = (settings.aipro_upload_roles, settings.aipro_cash_roles, settings.aipro_enabled)
    try:
        settings.aipro_upload_roles, settings.aipro_cash_roles = "garmin_manager,it", "moliya"
        check("8: who may upload", [flow.may_upload({"role": r}) for r in ("operatsion_direktor", "garmin_manager", "it", "ombor")],
              [True, True, False, False])
        check("8: who sees cash", [flow.sees_cash(r) for r in ("operatsion_direktor", "moliya", "garmin_manager")],
              [True, True, False])
        settings.aipro_enabled = False
        check("off: /xarid is not taken", asyncio.run(flow.handle_message(
            {"role": "operatsion_direktor", "telegram_user_id": 1}, {"text": "/xarid"}, uuid.uuid4())), None)
    finally:
        settings.aipro_upload_roles, settings.aipro_cash_roles, settings.aipro_enabled = saved
    evil = item("E", name="=HYPERLINK(\"http://x\",\"y\")")
    a_evil = run([line(code="E")], snap([evil]), policy())
    wb_e = load_workbook(io.BytesIO(excel_out.write(a_evil, snap([evil]), policy(), show_cash=False)))
    cell = wb_e["Order_Review"].cell(row=2, column=5)
    check("8: a product named «=…» stays text", (cell.value.startswith("="), cell.data_type), (True, "s"))
    text_nocash = " ".join(str(c) for row in wb_e["Cash_Risk"].iter_rows(values_only=True) for c in row if c)
    check("8: no cash figures for a recipient without cash rights",
          ("1С пул" in text_nocash, "фақат директор ва молия" in text_nocash), (False, True))

    # ---- reading the uploaded file
    wbo = Workbook()
    ws = wbo.active
    ws.append(["Заказ поставщику"])
    ws.append([])
    ws.append(["№", "Артикул", "Наименование", "Кол-во", "Ед. изм.", "Цена", "Валюта", "Срок поставки", "Скидка"])
    ws.append([1, "010-02810-10", "Fenix 8", "1 200", "шт", "450,50", "$", "15.01.2027", 5])
    ws.append([2, "", "Без кода", 3, "шт", 10, "USD", None, None])
    ws.append([3, "AB-1", "Bad qty", "много", "шт", 10, "USD", None, None])
    ws.append([None, None, "Итого", 1203])
    buf = io.BytesIO()
    wbo.save(buf)
    parsed = excel_in.parse(buf.getvalue(), "Заказ.xlsx")
    first = parsed.lines[0]
    check("headers found by name below a title (Russian)", (parsed.header_row, sorted(parsed.columns)),
          (3, ["code", "currency", "discount", "line_id", "name", "price", "qty", "required_date", "unit"]))
    check("values as written", (first.code, first.qty, first.price, first.currency, first.required_date, first.discount),
          ("010-02810-10", 1200.0, 450.5, "USD", date(2027, 1, 15), 5.0))
    check("totals row skipped; no code / bad quantity flagged", [(l.row_no, l.problems) for l in parsed.lines],
          [(4, []), (5, ["UNKNOWN_SKU"]), (6, ["BAD_QTY"])])
    ws2 = Workbook()
    ws2.active.append(["Name", "Price"])
    ws2.active.append(["x", 1])
    b2 = io.BytesIO()
    ws2.save(b2)
    try:
        excel_in.parse(b2.getvalue(), "x.xlsx")
        got = "parsed"
    except excel_in.OrderFileError as exc:
        got = exc.code
    check("no code / quantity column → refused, never guessed", got, "NO_HEADER")
    check("numbers as written", [excel_in.parse_number(v) for v in ("1 200", "1,5", "1,200", "1.200,50", "x", None)],
          [1200.0, 1.5, 1200.0, 1200.5, None, None])

    # ---- mapping: never a guess
    items_m = {"ABC-1": item("ABC-1", name="Garmin Fenix 8 Pro"), "ABC-2": item("ABC-2", name="Garmin Venu"),
               "ABC-3": item("ABC-3", name="Garmin Venu")}
    names = mapping.name_index(items_m)
    m = lambda **kw: mapping.map_line(OrderLine(2, "1", kw.pop("code", "zz"), **kw), items_m,  # noqa: E731
                                      {("S1", "SUP-9"): ("ABC-1", 6)}, names, ["S1"])
    check("SAP code, any case", (m(code="abc-1").item_code, m(code="abc-1").how), ("ABC-1", "item_code"))
    check("approved map with its unit factor", (m(code="sup-9", unit="box").item_code, m(code="sup-9").factor),
          ("ABC-1", 6.0))
    check("an exact unique name", m(code="?", name="Garmin Fenix 8 PRO").how, "name")
    check("two items with that name → ambiguous", m(code="?", name="Garmin Venu").problem, "AMBIGUOUS_SKU")
    check("a box without a factor → unknown unit", m(code="ABC-1", unit="box").problem, "UNKNOWN_UNIT")
    check("nothing matches → unknown", m(code="??").problem, "UNKNOWN_SKU")

    # ---- policy, flow, watch helpers
    try:
        pol.build({"service_levle": {}})
        got = "accepted"
    except ValueError:
        got = "refused"
    check("an unknown policy key is refused", got, "refused")
    check("a partial policy keeps the other defaults", pol.build({"service_level": {"A": 0.99}}).service_level("B", False),
          0.95)
    lines_j = [{"required_date": "2027-01-01", "price": 10}]
    check("steps: dated lines and a currency column skip their questions",
          (flow.next_step(None, lines_j, True), flow.next_step("company", lines_j, True),
           flow.next_step("company", [{"required_date": None, "price": 1}], False)),
          ("supplier", "analyse", "date"))
    check("typed dates", (flow.parse_typed_date("15.01.2027", today), flow.parse_typed_date("01.01.2020", today),
                          flow.parse_typed_date("5.1", today)), (date(2027, 1, 15), None, date(2027, 1, 5)))
    text = flow.summary_text(a1, show_cash=True)
    check("summary: counts and amounts, Uzbek Cyrillic", ("ўзгартириш 1" in text and "$3,750" in text and
                                                          "тасдиқ кутилмоқда" in text), True)
    check("summary without cash rights says nothing of cash", "💵" in flow.summary_text(a_cash, show_cash=False), False)
    t0 = now - timedelta(hours=1)
    check("watch: only runs that haven't seen the newest push",
          [r["id"] for r in watch.due_runs([{"id": 1, "last_checked_at": t0}, {"id": 2, "last_checked_at": now},
                                            {"id": 3, "last_checked_at": None}], now)], [1, 3])
    lines_rt = store.lines_from_json(store.lines_to_json(parsed.lines))
    check("order lines survive the database round trip", lines_rt[0].required_date, date(2027, 1, 15))
    check("REASONS cover every code the engine emits", all(
        c in engine.REASONS for c in ("OK_AS_REQUESTED", "NEED_LOWER", "COVERED_BY_STOCK", "CASH_LIMIT",
                                      "SHORTAGE_BEFORE_ARRIVAL", "MISSING_FX")), True)



def test_service() -> None:
    """2026-11-28: AIPRO as its own service — mgmg-db reading, 1C cash, who may use the bot, the webhook."""
    print("AIPRO — standalone service")
    import asyncio
    import json

    import httpx

    from aipro import app as api, mgmg, onec, snapshot, telegram
    from aipro.config import settings

    receipts = [{"item_code": "A", "card_code": "S1", "card_name": "Garmin Ltd"},
                {"item_code": "B", "card_code": "S1", "card_name": "Garmin Ltd"},
                {"item_code": "A", "card_code": "S2", "card_name": "Other Co"},
                {"item_code": "Z", "card_code": "S3", "card_name": "Unrelated"}]
    po = [{"ItemCode": "B", "CardCode": "S2", "CardName": "Other Co"}, {"ItemCode": "C", "CardCode": "S4"}]
    check("suppliers ranked by how many of the items they deliver or have on order",
          mgmg.rank_suppliers(["A", "B"], receipts, po), [("S1", "Garmin Ltd", 2), ("S2", "Other Co", 2)])
    check("no items → no suppliers", mgmg.rank_suppliers([], receipts, po), [])
    check("typed supplier name, any case, once per supplier", mgmg.match_suppliers("garmin", receipts),
          [("S1", "Garmin Ltd")])
    check("an empty typed name matches nothing", mgmg.match_suppliers("  ", receipts), [])
    try:
        asyncio.run(mgmg.sap_latest("customers"))
        got = "read"
    except ValueError:
        got = "refused"
    check("only AIPRO's SAP kinds can be asked for", got, "refused")

    check("a capped push is not complete", (snapshot.push_capped("products", {"rows_received": 20}),
                                            snapshot.push_capped("products", {"rows_received": 20, "complete": True}),
                                            snapshot.push_capped("stock_items", {"rows_received": 5000})),
          (True, False, False))

    chart = [{"Ref_Key": "k1", "Code": "5010"}, {"Ref_Key": "k2", "Code": "5110.1"},
             {"Ref_Key": "k3", "Code": "4010"}, {"Ref_Key": "k4", "Code": "5210", "DeletionMark": True}]
    accounts = onec.money_accounts(chart)
    check("1C money accounts: class 5000, deleted ones out", sorted(accounts.values()), ["5010", "5110.1"])
    rows = [{"Account_Key": "k1", "СуммаBalance": 100.0}, {"Account_Key": "k2", "СуммаBalance": 900.0},
            {"Account_Key": "k3", "СуммаBalance": 5000.0}]
    check("1C cash = cash desks + bank, other accounts out", onec.total_balance(rows, accounts), 1000.0)
    try:
        onec.total_balance([{"Account_Key": "k1"}], accounts)
        got = "summed"
    except onec.OneCError:
        got = "refused"
    check("no balance field → no cash figure (never a guess)", got, "refused")

    def odata(request: httpx.Request) -> httpx.Response:
        if request.method != "GET":
            return httpx.Response(405)
        if "ChartOfAccounts" in request.url.path:
            return httpx.Response(200, text=json.dumps({"value": chart}))
        return httpx.Response(200, text=json.dumps({"value": rows}))

    saved = (settings.onec_odata_url, settings.onec_login, settings.onec_password)
    try:
        from pydantic import SecretStr

        settings.onec_odata_url, settings.onec_login, settings.onec_password = "https://1c.test/odata/", "u", SecretStr("p")
        from datetime import datetime

        check("1C cash read end to end (GET only)",
              asyncio.run(onec.cash_total(datetime(2026, 11, 28, 9), transport=httpx.MockTransport(odata))), 1000.0)
    finally:
        settings.onec_odata_url, settings.onec_login, settings.onec_password = saved

    saved_bot = (settings.aipro_enabled, settings.aipro_upload_roles)
    try:
        settings.aipro_enabled, settings.aipro_upload_roles = True, "moliya"
        check("who may use the bot", [api.gate(p) for p in (
            None, {"role": "operatsion_direktor", "status": "revoked"}, {"role": "operatsion_direktor", "status": "active"},
            {"role": "moliya", "status": "active"}, {"role": "it", "status": "active"})],
              [api.NOT_EMPLOYEE, api.NOT_EMPLOYEE, None, None, api.NOT_ALLOWED])
        settings.aipro_enabled = False
        check("switched off: the Director is told so", api.gate({"role": "operatsion_direktor", "status": "active"}),
              api.SWITCHED_OFF)
    finally:
        settings.aipro_enabled, settings.aipro_upload_roles = saved_bot
    check("group messages are ignored", asyncio.run(api.handle_update(
        {"message": {"chat": {"type": "group"}, "from": {"id": 1}, "text": "/xarid"}})), "ignored")

    from fastapi.testclient import TestClient

    client = TestClient(api.app)  # no `with`: the startup (database, webhook) doesn't run
    check("webhook: a wrong secret is refused", client.post("/telegram/webhook/nope", json={}).status_code, 404)
    check("webhook: the right path without Telegram's header is refused",
          client.post(f"/telegram/webhook/{settings.webhook_token}", json={}).status_code, 404)
    check("webhook: Telegram's call is taken", client.post(
        f"/telegram/webhook/{settings.webhook_token}", json={"update_id": 1},
        headers={"X-Telegram-Bot-Api-Secret-Token": settings.webhook_token}).status_code, 200)
    import base64
    import re as _re

    from pydantic import SecretStr as _Secret

    kept = settings.aipro_webhook_secret
    try:
        bad = 0
        for i in range(50):  # what Render's generateValue makes: base64 of 32 bytes, always with «=»
            settings.aipro_webhook_secret = _Secret(base64.b64encode(os.urandom(32)).decode())
            bad += not _re.fullmatch(r"[A-Za-z0-9_-]{1,256}", settings.webhook_token)
        check("webhook: Telegram accepts the secret made from any Render-generated value", bad, 0)
    finally:
        settings.aipro_webhook_secret = kept
    check("mgmg-db refusals are named without the address", [mgmg.refusal(u, m) for u, m in (
        ("x", ""), ("postgresql://a", 'FATAL: password authentication failed for user "aipro_reader"'),
        ("postgresql://a", "could not translate host name: Name or service not known"),
        ("postgresql://a", "connection timeout expired"))],
        ["not a postgresql:// address", "login or password refused", "host not found", "timed out"])

    calls: list = []

    class HookBot:
        url = "https://someone-else.example/hook"
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        async def webhook_info(self): return {"url": self.url}
        async def set_webhook(self, u, s): calls.append(u)
        async def set_commands(self): pass

    keep = (api.TelegramBot, settings.public_url, settings.aipro_telegram_bot_token)
    try:
        api.TelegramBot, settings.public_url = HookBot, "https://aipro.test"
        settings.aipro_telegram_bot_token = _Secret("t")
        asyncio.run(api._ensure_webhook())
        check("webhook: another service's bot is never taken over", calls, [])
        HookBot.url = ""
        asyncio.run(api._ensure_webhook())
        check("webhook: a missing one is set", calls, [f"https://aipro.test/telegram/webhook/{settings.webhook_token}"])
    finally:
        api.TelegramBot, settings.public_url, settings.aipro_telegram_bot_token = keep

    long = "\n".join(["x" * 100] * 100)
    parts = telegram.split_message(long)
    check("long messages are split at line breaks under the limit", (len(parts) > 1, all(len(p) <= 4000 for p in parts),
                                                                      "\n".join(parts) == long), (True, True, True))
    check("HTML is escaped", telegram.escape("<b>&"), "&lt;b&gt;&amp;")

    from aipro import db

    schema = db.SCHEMA.read_text(encoding="utf-8")
    check("own tables only — nothing of mgmg's", [t for t in ("aipro_policy", "aipro_sku_map", "aipro_deposits",
                                                              "aipro_snapshots", "aipro_runs", "aipro_approvals",
                                                              "aipro_actions") if f"TABLE IF NOT EXISTS {t} " not in schema],
          [])
    feed = (Path(__file__).resolve().parent / "mgmg_reader.sql").read_text(encoding="utf-8")
    check_true("every mgmg-db read goes through an aipro_feed function the reader may call",
               all(f"aipro_feed.{fn}" in feed for fn in ("sap_latest(text)", "sap_latest_push()", "push_audit()",
                                                       "stock_history(date, date)", "stock_history_last()",
                                                       "receipts()", "people()")))
    check_true("the SAP kinds AIPRO asks for are the ones the reader allows",
               all(f"'{t}'" in feed.split("aipro_feed.sap_latest(p_tool text)")[1].split("$$;")[0] for t in mgmg.TOOLS))


def test_existing_assets() -> None:
    """2026-11-28: spec step 6 «Use existing assets» — transfers between warehouses, earlier delivery of open POs,
    approved substitutes; suggestions only, the need itself unchanged."""
    print("AIPRO — existing assets before buying")
    import io
    from datetime import datetime, timedelta, timezone

    from openpyxl import load_workbook

    from aipro import engine, excel_out, snapshot
    from aipro import policy as pol
    from aipro.models import Item, Mapping, OpenLine, OrderLine, Snapshot, SourceInfo

    today = date(2026, 11, 28)
    now = datetime(2026, 11, 28, 9, tzinfo=timezone.utc)
    x = Item("X", name="Fenix", on_hand=10, by_whs={"01": 2, "05": 8}, sold_90d=0, weekly_sales=[])
    so = [OpenLine(1, 0, "X", 6, today + timedelta(days=5), "C1", whs="01"),
          OpenLine(2, 0, "X", 1, today + timedelta(days=5), "C2", whs="05")]
    moves = engine.warehouse_transfers(x, so, today + timedelta(days=45), today)
    check("a warehouse short of its firm orders gets stock from one with spare", moves,
          [{"from": "05", "to": "01", "qty": 4.0}])
    check("firm orders due after the arrival don't call for a transfer",
          engine.warehouse_transfers(x, so, today + timedelta(days=3), today), [])
    check("no warehouse has spare → no transfer", engine.warehouse_transfers(
        Item("X", on_hand=2, by_whs={"01": 2}), so[:1], today + timedelta(days=45), today), [])
    po = [OpenLine(9, 0, "X", 5, today + timedelta(days=20), "S1"), OpenLine(8, 0, "X", 3, today + timedelta(days=2), "S1")]
    check("open POs due after the first shortage day are named for earlier delivery",
          [e["doc_entry"] for e in engine.expedite_lines(po, today + timedelta(days=5))], [9])

    srcs = {n: SourceInfo(n, now) for n in ("sap_stock", "sap_po", "sap_so", "sap_sales", "sap_products")}
    y = Item("Y", name="Fenix alt", on_hand=30, sold_90d=0, weekly_sales=[])
    short = Item("X", name="Fenix", on_hand=1, by_whs={"01": 1}, sold_90d=90, sales_value_90d=9000,
                 in_stock_days_90d=90, weekly_sales=[7] * 12, last_price=100, suppliers={"S1"})
    snap = Snapshot("s", now, today, {"X": short, "Y": y}, [], [OpenLine(3, 0, "X", 4, today + timedelta(days=3), "C1",
                                                                         whs="01")], srcs, whs_names={"01": "Abay"})
    p = pol.build({"substitutes": {"X": ["Y", "NOPE"]}, "substitute_keep_days": 30})
    plan = engine.plan_item(short, snap, p, "A")
    check("an approved substitute with spare stock is offered", [(s["code"], s["spare"]) for s in plan.substitutes],
          [("Y", 30.0)])
    no_subs = engine.plan_item(short, snap, pol.build({}), "A")
    check("…and offering it doesn't change the need", round(plan.raw_need, 6), round(no_subs.raw_need, 6))
    a = engine.analyse([OrderLine(2, "1", "X", qty=50, price=100, currency="USD")], {2: Mapping("X", how="item_code")},
                       snap, p, supplier="S1", supplier_codes=["S1"])
    check_true("the line carries the substitute reason", "SUBSTITUTE_AVAILABLE" in a.results[0].reasons)
    wb = load_workbook(io.BytesIO(excel_out.write(a, snap, p, show_cash=False)))
    heads = [c.value for c in wb["Stock_Demand"][1]]
    row = [c.value for c in wb["Stock_Demand"][2]]
    check("Stock_Demand shows stock per warehouse and the substitute",
          (row[heads.index("Омборлар бўйича (яроқли)")], row[heads.index("Ўрнини босувчи")].startswith("Y ")),
          ("01 (Abay): 1", True))
    summary = " ".join(str(c.value) for r in wb["Summary"].iter_rows() for c in r if c.value)
    check_true("the Summary lists what to do before buying", "Харид қилишдан олдин" in summary)
    body = snapshot.to_body(snap, {"X"})
    check("per-warehouse stock survives the stored snapshot", snapshot.from_body(body, "s").items["X"].by_whs, {"01": 1})


def test_debt_and_omai() -> None:
    """2026-11-28: customer debt and overdue supplier invoices from SAP (spec «AR AP and credit»); OMAI's ageing
    facts (off until OMAI_READER_URL is set)."""
    print("AIPRO — customer debt, OMAI ageing")
    import asyncio
    import io
    from datetime import datetime, timedelta, timezone

    from openpyxl import load_workbook

    from aipro import engine, excel_out, omai, snapshot
    from aipro import policy as pol
    from aipro.models import Item, Mapping, OpenLine, OrderLine, Snapshot, SourceInfo

    today = date(2026, 11, 28)
    now = datetime(2026, 11, 28, 9, tzinfo=timezone.utc)
    debt = snapshot.customer_debt([
        {"card_code": "C1", "card_name": "Hilton", "currency": "UZS", "days_overdue": 45, "balance": 1000},
        {"card_code": "C1", "card_name": "Hilton", "currency": "USD", "days_overdue": 0, "balance": 50},
        {"card_code": "C2", "card_name": "Paid", "currency": "UZS", "days_overdue": 10, "balance": 0}])
    check("customer debt: per currency, never added across, the longest overdue kept",
          debt, {"C1": {"name": "Hilton", "max_days": 45, "overdue": {"UZS": 1000.0}, "total": {"UZS": 1000.0,
                                                                                                "USD": 50.0}}})
    check("overdue supplier invoices", snapshot.ap_overdue(
        [{"DocTotal": 100, "PaidToDate": 20, "DocDueDate": "2026-11-01"},
         {"DocTotal": 100, "PaidToDate": 0, "DocDueDate": "2026-12-30"}], today), 80.0)

    srcs = {n: SourceInfo(n, now) for n in ("sap_stock", "sap_po", "sap_so", "sap_sales", "sap_products")}
    x = Item("X", name="Fenix", on_hand=20, sold_90d=90, sales_value_90d=9000, in_stock_days_90d=90,
             weekly_sales=[7] * 12, last_price=100, suppliers={"S1"})
    so = [OpenLine(1, 0, "X", 5, today + timedelta(days=10), "C1")]
    snap = Snapshot("s", now, today, {"X": x}, [], so, srcs, ar=debt)
    line = OrderLine(2, "1", "X", qty=50, price=100, currency="USD")
    a = engine.analyse([line], {2: Mapping("X", how="item_code")}, snap, pol.build({}))
    r = a.results[0]
    check("a firm order from a customer overdue 45 days (> 30) is flagged, the order still counts",
          ("CUSTOMER_OVERDUE" in r.reasons, r.evidence.get("overdue_customers"), r.plan.F), (True, ["C1"], 5.0))
    calm = engine.analyse([line], {2: Mapping("X", how="item_code")}, snap, pol.build({"ar_overdue_days": 60}))
    check("…not past the policy's days → no flag", "CUSTOMER_OVERDUE" in calm.results[0].reasons, False)
    check("customer debt never changes the quantity", (r.decision, r.qty), (calm.results[0].decision,
                                                                            calm.results[0].qty))
    wb = load_workbook(io.BytesIO(excel_out.write(a, snap, pol.build({}), show_cash=True)))
    cash_text = " ".join(str(c.value) for row in wb["Cash_Risk"].iter_rows() for c in row if c.value)
    check_true("Cash_Risk lists the customer's debt for the director", "C1 Hilton" in cash_text and "1,000.00 UZS"
               in cash_text)
    wb2 = load_workbook(io.BytesIO(excel_out.write(a, snap, pol.build({}), show_cash=False)))
    no_cash = " ".join(str(c.value) for row in wb2["Cash_Risk"].iter_rows() for c in row if c.value)
    check("…and not for a recipient without cash rights", "Hilton" in no_cash, False)
    body = snapshot.to_body(snap, {"X"})
    check("the debt of the run's customers is kept in the stored snapshot",
          snapshot.from_body(body, "s").ar.get("C1", {}).get("max_days"), 45)

    rows = [{"sku": "X", "qty": 4, "cond": "expired", "flags": ["expired"], "value": 400, "ownership": "own"},
            {"sku": "X", "qty": 3, "cond": "saleable", "flags": ["dead"], "value": 300, "ownership": "own"},
            {"sku": "X", "qty": 9, "cond": "damaged", "flags": ["damaged"], "value": 0, "ownership": "customer"}]
    by = snapshot.omai_by_item(rows)
    check("OMAI: own expired / damaged units are unusable, customer-owned goods never ours",
          (by["X"]["unusable"], by["X"]["aged"], by["X"]["dead"]), (4.0, 300.0, 300.0))
    y = Item("X", name="Fenix", on_hand=20, sold_90d=90, sales_value_90d=9000, in_stock_days_90d=90,
             weekly_sales=[7] * 12, last_price=100, suppliers={"S1"})
    snapshot.apply_omai({"X": y}, by)
    s2 = Snapshot("s", now, today, {"X": y}, [], so, srcs)
    p_omai = engine.plan_item(y, s2, pol.build({}), "A")
    p_sap = engine.plan_item(x, snap, pol.build({}), "A")
    check("OMAI's unusable units come off the usable stock", (p_sap.S - p_omai.S, "OMAI_UNUSABLE" in p_omai.notes),
          (4.0, True))
    snapshot.apply_omai({"X": y}, {"X": {"unusable": 999, "aged": 0, "dead": 0, "flags": []}})
    check("…never more than SAP's usable stock", y.omai_unusable, 20)
    from aipro.config import settings

    check("OMAI not connected → nothing read", (settings.omai_reader_url.get_secret_value(),
                                                asyncio.run(omai.ageing())), ("", ([], None)))
    sql = (Path(__file__).resolve().parent / "omai_reader.sql").read_text(encoding="utf-8")
    check_true("the OMAI reader may only call latest_ageing, read-only",
               "GRANT EXECUTE ON FUNCTION aipro_feed.latest_ageing() TO aipro_omai_reader" in sql
               and "default_transaction_read_only = on" in sql)


def test_learning() -> None:
    """2026-11-28: learning — AIPRO's own sales copy, the forecast methods, rolling-origin backtests without future
    data, method choice only when clearly better, confidence from backtest quality."""
    print("AIPRO — learning")
    from datetime import datetime, timedelta, timezone

    from aipro import demand, engine, learning, snapshot
    from aipro import policy as pol
    from aipro.models import Item, Snapshot, SourceInfo

    lines = [{"ObjType": "13", "DocEntry": 1, "LineNum": 0, "ItemCode": "X", "Quantity": 3, "DocDate": "2026-11-20"},
             {"ObjType": "13", "DocEntry": 1, "LineNum": 0, "ItemCode": "X", "Quantity": 3, "DocDate": "2026-11-20"},
             {"ObjType": "14", "DocEntry": 2, "LineNum": 0, "ItemCode": "X", "Quantity": 1, "DocDate": "2026-11-20"},
             {"ObjType": "13", "DocEntry": 3, "LineNum": 0, "ItemCode": "Y", "Quantity": 2}]
    check("daily sales copy: a line pushed twice once, credit notes off, the header's date when the line has none",
          learning.daily_totals(lines, [{"ObjType": "13", "DocEntry": 3, "DocDate": "2026-11-21"}]),
          {(date(2026, 11, 20), "X"): 2.0, (date(2026, 11, 21), "Y"): 2.0})
    flat = [2.0] * 120
    check("every method on a steady 2 a day", [round(learning.series_rate(flat, None, m), 3) for m in learning.METHODS],
          [2.0, 2.0, 2.0, 1.9])
    half = [4.0, 0.0] * 30
    mask = [True, False] * 30
    check("days out of stock are left out (not zero demand)", learning.series_rate(half, mask, "current"), 4.0)
    check("an item never in stock has no rate", learning.series_rate([0.0] * 30, [False] * 30, "ma28"), 0.0)
    jump = {"J": ([0.0] * 90 + [10.0] * 28, None)}
    bt = learning.backtest(jump)
    check("no future in the training: a jump after the origin is a full miss for every method",
          [bt[(m, "all")]["wape"] for m in learning.METHODS], [1.0, 1.0, 1.0, 1.0])
    out = {"O": ([1.0] * 118, [True] * 90 + [False] * 28)}
    check("a test window mostly out of stock is skipped", ("current", "all") in learning.backtest(out), False)
    results = {("current", "X"): {"n": 30, "wape": 0.5}, ("ses", "X"): {"n": 30, "wape": 0.40},
               ("ma28", "X"): {"n": 30, "wape": 0.49}, ("current", "Z"): {"n": 30, "wape": 0.5},
               ("ses", "Z"): {"n": 5, "wape": 0.1}, ("current", "Y"): {"n": 30, "wape": 0.5},
               ("ma28", "Y"): {"n": 30, "wape": 0.48}}
    check("a method is proposed only when clearly better on enough windows", learning.pick(results, 0.05, 20),
          {"X": {"method": "ses", "wape": 0.40, "current_wape": 0.5, "n": 30}})

    item = Item("X", on_hand=10, sold_90d=90, in_stock_days_90d=90, weekly_sales=[7] * 12, daily_sales=[1.0] * 28 + [3.0] * 32)
    r = demand.daily_rate(item, pol.build({"forecast_methods": {"X": "ma28"}}))
    check("the approved method is used for its segment", (round(r.rate, 3), "METHOD:ma28" in r.notes), (3.0, True))
    short = Item("X", on_hand=10, sold_90d=90, in_stock_days_90d=90, weekly_sales=[7] * 12, daily_sales=[1.0] * 20)
    check("…but not before 8 weeks of AIPRO's own history", "METHOD_FALLBACK" in demand.daily_rate(
        short, pol.build({"forecast_methods": {"X": "ma28"}})).notes, True)
    check("without an approved method nothing changes", demand.daily_rate(item, pol.build({})).rate, 1.0)

    today = date(2026, 11, 28)
    now = datetime(2026, 11, 28, 9, tzinfo=timezone.utc)
    srcs = {n: SourceInfo(n, now) for n in ("sap_stock", "sap_po", "sap_so", "sap_sales", "sap_products")}
    x = Item("X", on_hand=5, sold_90d=90, sales_value_90d=9000, in_stock_days_90d=90, weekly_sales=[7] * 12)
    good = engine.plan_item(x, Snapshot("s", now, today, {"X": x}, [], [], srcs, backtest={"X": 0.3}), pol.build({}), "A")
    bad = engine.plan_item(x, Snapshot("s", now, today, {"X": x}, [], [], srcs, backtest={"X": 1.2}), pol.build({}), "A")
    check("confidence follows the segment's backtest error", (engine._confidence(good, None, None, [], True),
                                                              engine._confidence(bad, None, None, [], True)), (0.9, 0.7))
    items = {"X": Item("X")}
    rows = [{"day": today - timedelta(days=10), "item_code": "X", "qty": 2}, {"day": today - timedelta(days=1),
                                                                              "item_code": "X", "qty": 5}]
    snapshot.attach_daily(items, rows, [(today - timedelta(days=1), "X", 3.0)], today)
    check("AIPRO's copy starts the day it began (earlier days aren't zero sales)",
          (len(items["X"].daily_sales), items["X"].daily_sales[0], items["X"].daily_sales[-1],
           items["X"].daily_instock[-1], items["X"].daily_instock[0]), (10, 2.0, 5.0, True, False))


def test_proposals_rules_measures() -> None:
    """2026-11-28: AIPRO's proposals (with evidence, the Director decides), the rules workbook (/qoida) and the
    business results (/natija)."""
    print("AIPRO — proposals, rules, results")
    import asyncio
    import io
    import zipfile
    from datetime import datetime, timedelta, timezone

    from openpyxl import load_workbook

    from aipro import commands, measures, proposals, rules
    from aipro import policy as pol
    from aipro.mapping import name_index
    from aipro.models import Item, OpenLine, Snapshot, SourceInfo

    check("a proposal changes one key and keeps the rest",
          proposals.set_path({"a": 1, "lead_days_by_supplier": {"V1": 10}}, "lead_days_by_supplier.V2", 30),
          {"a": 1, "lead_days_by_supplier": {"V1": 10, "V2": 30}})
    today = date(2026, 11, 28)
    po = [OpenLine(i, 0, "X", 1, today + timedelta(days=50), "V9", doc_date=today - timedelta(days=20))
          for i in range(3)]
    check("a supplier's open POs far from the policy's lead time → a proposal",
          [(p_, v) for p_, v, _e in proposals.lead_time_proposals(po, pol.build({}))],
          [("lead_days_by_supplier.V9", 70)])
    check("…two lines are not enough evidence", proposals.lead_time_proposals(po[:2], pol.build({})), [])
    items = {"X1": Item("X1", name="Garmin Fenix 8"), "X2": Item("X2", name="Garmin Venu")}
    res = [{"reason": "UNKNOWN_SKU", "line": {"code": "ab 1", "name": "Garmin Fenix 8"}}] * 2
    check("an unknown supplier code seen twice with a unique name → a code-map proposal",
          [(p_, v["item_code"]) for p_, v, _e in proposals.unit_proposals(res, name_index(items), "S1")],
          [("sku_map.S1|AB1", "X1")])
    check("the proposal reads plainly", proposals.describe(
        {"kind": "forecast_method", "value": "ses", "evidence": {"segment": "X", "wape_new": 0.4, "wape_current": 0.5,
                                                                 "windows": 30}}).startswith("«X» гуруҳи"), True)

    p0 = pol.build({"lead_days_by_supplier": {"V1": 30}, "substitutes": {"X": ["Y"]}, "critical_items": ["P"],
                    "season_index": {"*": {"12": 1.4}}, "order_rules": {"X": {"moq": 10, "pack": 5}},
                    "landed_cost_pct_by_supplier": {"V1": {"freight": 0.05}}, "review_days": 21})
    sku = [{"supplier": "S1", "supplier_code": "AB1", "item_code": "X", "unit_factor": 6.0}]
    dep = [{"ref": "Hilton", "amount_usd": 5000.0, "cleared_on": "2026-11-01", "verified_by": "moliya", "note": ""}]
    content = rules.write(3, p0.values, sku, [dict(dep[0], cleared_on=date(2026, 11, 1))])
    base, body, sku2, dep2 = rules.read(content)
    back = pol.build(body).values
    check("rules workbook round trip: version, policy, code map, deposits",
          (base, back["lead_days_by_supplier"], back["substitutes"], back["critical_items"], back["season_index"],
           back["order_rules"], back["landed_cost_pct_by_supplier"]["V1"]["freight"], back["review_days"], sku2, dep2),
          (3, {"V1": 30}, {"X": ["Y"]}, ["P"], {"*": {"12": 1.4}}, {"X": {"moq": 10.0, "pack": 5.0}}, 0.05, 21, sku,
           dep))
    check("…unchanged file → nothing changes", rules.diff(p0.values, body, sku, sku2, dep, dep2),
          ["Сиёсат: 0 та калит ўзгаради", "Код мослиги: +0, −0, ўзгарган 0", "Мижоз аванслари: +0, −0, ўзгарган 0"])
    wb = load_workbook(io.BytesIO(content))
    wb["Созламалар"].append(["no_such_key", "1"])
    bad = io.BytesIO()
    wb.save(bad)
    for label, blob in (("an unknown key", bad.getvalue()), ("not a workbook", b"zz")):
        try:
            rules.read(blob)
            got = "accepted"
        except rules.RulesFileError:
            got = "refused"
        check(f"rules file with {label} is refused", got, "refused")
    wb = load_workbook(io.BytesIO(content))
    wb["Мижоз_аванслари"].append(["Hilton", 10, "2026-11-02", "moliya"])
    dup = io.BytesIO()
    wb.save(dup)
    try:
        rules.read(dup.getvalue())
        got = "accepted"
    except rules.RulesFileError as exc:
        got = "икки марта" in str(exc)
    check("one deposit written twice is refused (never allocated twice)", got, True)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "x")
        z.writestr("xl/vbaProject.bin", "x")
    try:
        rules.read(buf.getvalue())
        got = "accepted"
    except rules.RulesFileError:
        got = "refused"
    check("a rules file with macros is refused", got, "refused")
    changed = dict(body, review_days=30)
    check("the change is shown before saving", rules.diff(p0.values, changed, sku, sku2[:0], dep, dep2)[:2],
          ["Сиёсат: 1 та калит ўзгаради (review_days)", "Код мослиги: +0, −1, ўзгарган 0"])
    check_true("only AIPRO_qoida_*.xlsx files are taken as rules", rules.is_rules_file({"file_name": "AIPRO_qoida_v3.xlsx"})
               and not rules.is_rules_file({"file_name": "order.xlsx"}))

    now = datetime(2026, 11, 28, 9, tzinfo=timezone.utc)
    srcs = {n: SourceInfo(n, now) for n in ("sap_stock",)}
    snap = Snapshot("s", now, today, {
        "A": Item("A", on_hand=10, avg_price=10, sold_90d=90, sales_value_90d=1350, in_stock_days_90d=90,
                  weekly_sales=[7] * 12, last_price=12, last_price_date=today),
        "B": Item("B", on_hand=0, sold_90d=9, sales_value_90d=90, in_stock_days_90d=90, weekly_sales=[1] * 12)},
        [], [], srcs)
    rows = measures.compute(
        snap, pol.build({}), forecasts=[{"item_code": "A", "forecast_qty": 30}], actual={"A": 25.0},
        backtest={("current", "all"): 0.4, ("ma28", "all"): 0.5},
        history30=[(today - timedelta(days=1), "A", 5.0), (today - timedelta(days=1), "B", 0.0)],
        approvals=[{"approved_at": datetime(2026, 11, 1), "supplier_codes": ["V1"],
                    "lines": [{"item_code": "A", "unit_price_usd": 10, "eta": "2026-11-20"}]}],
        receipts=[{"item_code": "A", "card_code": "V1", "last": date(2026, 11, 18)}],
        runs=[{"status": "approved", "created_at": now, "analysed_at": now + timedelta(minutes=2)},
              {"status": "rejected", "created_at": now, "analysed_at": None}], cash_connected=False)
    got = {k: v for k, v, _n in rows}
    check("results: forecast error and bias, in-stock share, out of stock now",
          (got["Прогноз хатоси (WAPE, 28 кун)"], got["Прогноз силжиши (bias)"],
           got["Омборда бор кунлар улуши (сотиладиган товарлар, 30 кун)"], got["Ҳозир тугаган сотиладиган товарлар"]),
          ("20%", "+20%", "50%", "1 / 2"))
    check("results: landed-cost variance, on time, overrides, analysis time, cash N/A without 1C",
          (got["Landed нарх фарқи (SAP охирги харид − тасдиқланган)"], got["Етказиб берувчилар ўз вақтида"],
           got["Директор рад этган таҳлиллар"], got["Таҳлил вақти (медиана, дақиқа)"], got["Пул прогнози хатоси"]),
          ("+20.0%", "100%", "1 / 2", "2.0", "N/A"))
    wb = load_workbook(io.BytesIO(measures.workbook(rows, [])))
    check("results workbook", wb.sheetnames, ["Natija", "Backtest"])

    said: list = []

    async def fake_say(chat, text, keyboard=None):
        said.append(text)

    real = commands._say
    commands._say = fake_say
    try:
        out = asyncio.run(commands.handle_message({"telegram_user_id": 5, "role": "moliya"}, {"text": "/natija"},
                                                  __import__("uuid").uuid4()))
        check("only the Director may ask for results / proposals / rules", (out, said[-1]),
              ("aipro_command_refused", commands.ONLY_DIRECTOR))
        check("other text isn't a command", asyncio.run(commands.handle_message(
            {"telegram_user_id": 5, "role": "operatsion_direktor"}, {"text": "salom"}, __import__("uuid").uuid4())),
              None)
    finally:
        commands._say = real


def test_not_connected() -> None:
    """2026-11-28: built but NOT connected until the owner allows — draft POs in SAP (#5), 1C debts and advances,
    the AI explanation (#1); the knowledge base (stored, reviewed, used only for explanations)."""
    print("AIPRO — draft PO, 1C balances, knowledge, AI (off)")
    import asyncio
    import io
    import json
    import uuid
    import zipfile

    import httpx
    from openpyxl import load_workbook
    from pydantic import SecretStr

    from aipro import ai, draft_po, knowledge, onec
    from aipro.config import settings
    from aipro.models import Analysis, LineResult, OrderLine

    lines = [{"item_code": "X", "qty": 25.0, "unit_price_usd": 150.0, "supplier": "S1", "payment_terms": "net 30",
              "incoterm": "FCA"}]
    body = draft_po.payload("run-1", "V100", lines, date(2027, 1, 15))
    check("draft PO body: a DRAFT purchase order tagged with the run, the approved lines only",
          (body["DocObjectCode"], body["CardCode"], body["Comments"], body["DocDueDate"],
           body["DocumentLines"][0]["Quantity"], body["DocumentLines"][0]["UnitPrice"]),
          ("oPurchaseOrders", "V100", "AIPRO run run-1", "2027-01-15", 25.0, 150.0))
    try:
        draft_po.payload("run-1", "", lines, None)
        got = "made"
    except draft_po.DraftError:
        got = "refused"
    check("no SAP supplier code → no draft", got, "refused")
    ws = load_workbook(io.BytesIO(draft_po.po_file({"id": "r", "supplier_codes": ["V100"], "supplier": "Garmin"},
                                                   lines)))["PO"]
    check("the PO file to enter by hand", (ws["B1"].value, ws["A6"].value, ws["B6"].value, ws["D6"].value),
          ("V100", "X", 25, 3750))
    check("SAP drafts are off by default", draft_po.enabled(), False)
    try:
        asyncio.run(draft_po.make("r", 1, uuid.uuid4()))
        got = "made"
    except draft_po.DraftError as exc:
        got = "№5" in exc.text
    check("…and asking anyway says it isn't connected", got, True)

    posts: list = []
    existing: list = []

    def sap(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/Login"):
            return httpx.Response(200, json={"SessionId": "s"})
        if request.method == "GET":
            return httpx.Response(200, json={"value": existing})
        posts.append(json.loads(request.content))
        return httpx.Response(201, json={"DocEntry": 77})

    saved = (settings.sap_sl_url, settings.sap_sl_company, settings.sap_sl_user, settings.sap_sl_password)
    try:
        settings.sap_sl_url, settings.sap_sl_company, settings.sap_sl_user = "https://sap.test/b1s/v1", "MGM", "u"
        settings.sap_sl_password = SecretStr("p")
        t = httpx.MockTransport(sap)
        check("a draft is posted once", (asyncio.run(draft_po.create_in_sap("run-1", body, transport=t)), len(posts)),
              (77, 1))
        existing.append({"DocEntry": 77})
        check("a retry finds this run's draft in SAP and posts nothing (no duplicate)",
              (asyncio.run(draft_po.create_in_sap("run-1", body, transport=t)), len(posts)), (77, 1))
    finally:
        settings.sap_sl_url, settings.sap_sl_company, settings.sap_sl_user, settings.sap_sl_password = saved

    chart = [{"Ref_Key": "a", "Code": "4010"}, {"Ref_Key": "b", "Code": "6010"}, {"Ref_Key": "c", "Code": "6310"},
             {"Ref_Key": "d", "Code": "5010"}]
    rows = [{"Account_Key": "a", "СуммаBalance": 900.0}, {"Account_Key": "b", "СуммаBalance": -400.0},
            {"Account_Key": "c", "СуммаBalance": -100.0}, {"Account_Key": "d", "СуммаBalance": 50.0}]
    check("1C receivables / payables / advances by account group (not connected)",
          onec.group_balances(rows, onec.all_accounts(chart)),
          {"receivables": 900.0, "advances_paid": 0.0, "payables": 400.0, "advances_received": 100.0})

    f = knowledge.parse_caption("/bilim Incoterms 2020 | incoterms | Молия | 01.12.2026 | 31.12.2030")
    check("knowledge caption read", (f["title"], f["kind"], f["owner"], f["effective_from"], f["expires_on"]),
          ("Incoterms 2020", "incoterms", "Молия", date(2026, 12, 1), date(2030, 12, 31)))
    for caption in ("/bilim Only title", "/bilim T | poem | X", "/bilim T | sop | X | someday"):
        try:
            knowledge.parse_caption(caption)
            got = "accepted"
        except knowledge.KnowledgeError:
            got = "refused"
        check(f"bad caption refused: {caption}", got, "refused")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", "<w:document><w:p><w:t>FCA named place</w:t></w:p><w:p><w:t>Риск</w:t></w:p>"
                                        "</w:document>")
    check("text from a .docx", knowledge.extract(buf.getvalue(), "rules.docx"), "FCA named place\nРиск")
    check("text from a .txt", knowledge.extract("Қоида 1".encode(), "a.txt"), "Қоида 1")
    for name, content in (("a.exe", b"x"), ("a.txt", b"   ")):
        try:
            knowledge.extract(content, name)
            got = "read"
        except knowledge.KnowledgeError:
            got = "refused"
        check(f"knowledge file refused: {name}", got, "refused")
    docs = [{"status": "approved", "effective_from": date(2026, 1, 1), "expires_on": None, "t": 1},
            {"status": "approved", "effective_from": date(2027, 1, 1), "expires_on": None, "t": 2},
            {"status": "approved", "effective_from": None, "expires_on": date(2026, 11, 1), "t": 3},
            {"status": "draft", "effective_from": None, "expires_on": None, "t": 4}]
    check("only approved documents in force are used", [d["t"] for d in knowledge.current(docs, date(2026, 11, 28))],
          [1])

    line = OrderLine(2, "1", "X", qty=50, ref="Hilton")
    res = LineResult(line, "ADJUST", 25.0, 50.0, item_code="X", item_name="Fenix", reasons=["NEED_LOWER"],
                     line_total_usd=3750.0, landed_unit_usd=150.0)
    a = Analysis("k", "s", 0, "c", date(2026, 11, 28), "S1", [], "GARMIN", None, [res], [], [], None, False, 0.0, [],
                 [], [])
    sent = json.dumps(ai.facts(a), ensure_ascii=False)
    check("what the AI would get has no customer / project reference", ("Hilton" in sent, "Fenix" in sent),
          (False, True))
    check("an explanation with only given numbers passes, an invented number fails",
          (ai.numbers_ok("25 дона, 3,750 USD", sent), ai.numbers_ok("40 дона", sent)), (True, False))
    check("the AI is off by default: nothing sent", (ai.enabled(), asyncio.run(ai.explain(a))), (False, None))

    def model(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": answer}}]})

    saved_ai = (settings.aipro_ai_enabled, settings.openrouter_api_key, settings.aipro_ai_model)
    real_search = knowledge.search
    try:
        settings.aipro_ai_enabled, settings.openrouter_api_key, settings.aipro_ai_model = True, SecretStr("k"), "m"

        async def no_docs(q, limit=3):
            return []

        knowledge.search = no_docs
        answer = "Эҳтиёж 25 дона, шунинг учун 50 эмас."
        check("when switched on, a grounded explanation is used",
              asyncio.run(ai.explain(a, transport=httpx.MockTransport(model))), answer)
        answer = "Эҳтиёж 31 дона."
        check("…an invented figure is dropped", asyncio.run(ai.explain(a, transport=httpx.MockTransport(model))), None)
    finally:
        settings.aipro_ai_enabled, settings.openrouter_api_key, settings.aipro_ai_model = saved_ai
        knowledge.search = real_search


def test_files_suppliers_shared() -> None:
    """2026-11-28: data from approved files (/manba: quotes, freight, rates, CRM pipeline), other suppliers' offers,
    the pipeline scenario, shared records for other agents (off)."""
    print("AIPRO — data files, supplier comparison, pipeline, shared records")
    import asyncio
    import io
    from datetime import datetime, timedelta, timezone

    from openpyxl import Workbook

    from aipro import engine, excel_out, shared, sources
    from aipro import policy as pol
    from aipro.models import Item, Mapping, OpenLine, OrderLine, Snapshot, SourceInfo

    def book(rows):
        wb = Workbook()
        for r in rows:
            wb.active.append(r)
        b = io.BytesIO()
        wb.save(b)
        return b.getvalue()

    kind, rows, warn = sources.read(book([["Supplier", "Code", "Price", "Currency", "MOQ", "Lead time", "Valid until"],
                                          ["V200", "x 1", "140", "$", 10, 20, "31.12.2026"],
                                          ["V200", "", "1", "USD", None, None, None]]), "q.xlsx")
    check("quotes file recognised; a row without a code skipped with a warning",
          (kind, rows[0]["code"], rows[0]["price"], rows[0]["currency"], rows[0]["lead_days"], rows[0]["valid_until"],
           len(warn)), ("quotes", "X1", 140.0, "USD", 20.0, "2026-12-31", 1))
    kind, rows, _w = sources.read(book([["Mode", "Route", "Freight %", "Transit days"], ["авиа", "Дубай", 8, 5],
                                        ["sea", "Шанхай", 0.03, 45]]), "f.xlsx")
    check("freight file: modes and % read", (kind, [(r["mode"], r["pct"], r["transit_days"]) for r in rows]),
          ("freight", [("air", 0.08, 5), ("sea", 0.03, 45)]))
    kind, rows, _w = sources.read(book([["Currency", "Rate", "Date"], ["EUR", 1.1, "27.11.2026"],
                                        ["UZS", 12900, "27.11.2026"]]), "fx.xlsx")
    check("rates file: so'm given per dollar is turned into USD per so'm",
          (kind, rows[0]["usd_rate"], round(rows[1]["usd_rate"] * 12900, 6)), ("fx", 1.1, 1.0))
    kind, rows, _w = sources.read(book([["Customer", "Code", "Qty", "Probability", "Expected date"],
                                        ["Hilton", "X1", 10, 60, "15.12.2026"]]), "crm.xlsx")
    check("CRM file: probability as a share", (kind, rows[0]["probability"]), ("pipeline", 0.6))
    try:
        sources.read(book([["Name", "Price"], ["x", 1]]), "x.xlsx")
        got = "read"
    except sources.SourceFileError:
        got = "refused"
    check("unknown columns → refused, never guessed", got, "refused")
    today = date(2026, 11, 28)
    check("only valid quotes are used", [r["n"] for r in sources.usable([
        {"n": 1, "valid_until": "2026-12-01"}, {"n": 2, "valid_until": "2026-11-01"},
        {"n": 3, "valid_until": None, "uploaded_on": "2026-11-20"}, {"n": 4, "valid_until": None,
                                                                    "uploaded_on": "2026-09-01"}], today, 30)], [1, 3])

    now = datetime(2026, 11, 28, 9, tzinfo=timezone.utc)
    srcs = {n: SourceInfo(n, now) for n in ("sap_stock", "sap_po", "sap_so", "sap_sales", "sap_products")}
    x = Item("X1", name="Fenix", on_hand=2, sold_90d=90, sales_value_90d=18000, in_stock_days_90d=90,
             weekly_sales=[7] * 12, last_price=150, suppliers={"V100"})
    so = [OpenLine(1, 0, "X1", 3, today + timedelta(days=10), "C1")]
    quotes = [{"supplier": "V200", "item_code": "X1", "price": 120.0, "currency": "EUR", "moq": None, "lead_days": 20},
              {"supplier": "V100", "item_code": "X1", "price": 50.0, "currency": "USD", "moq": None, "lead_days": 5},
              {"supplier": "V300", "item_code": "X1", "price": 149.0, "currency": "USD", "moq": None, "lead_days": 90}]
    snap = Snapshot("s", now, today, {"X1": x}, [], so, srcs, quotes=quotes, fx_rates={"EUR": [1.1, "2026-11-27"]},
                    freight=[{"supplier": "*", "mode": "air", "route": "", "pct": 0.08, "per_unit": None,
                              "transit_days": 5, "valid_until": None},
                             {"supplier": "*", "mode": "sea", "route": "", "pct": 0.03, "per_unit": None,
                              "transit_days": 45, "valid_until": None}],
                    pipeline=[{"customer": "Hilton", "item_code": "X1", "qty": 100, "probability": 0.5,
                               "expected_date": None}])
    line = OrderLine(2, "1", "X1", qty=50, price=150, currency="USD")
    a = engine.analyse([line], {2: Mapping("X1", how="item_code")}, snap, pol.build({}), supplier="V100",
                       supplier_codes=["V100"])
    r = a.results[0]
    check("another supplier's clearly cheaper offer is shown (the rates file's EUR rate used); the chosen supplier's "
          "own and a barely cheaper one are not", ("ALT_SUPPLIER" in r.reasons, r.evidence.get("alternatives")),
          (True, ["V200: $132, 20 кун"]))
    check_true("the rates file is named in the assumptions", any("FX from the approved rates file" in x_
                                                                 for x_ in a.assumptions))
    base = next(s_ for s_ in a.scenarios if s_["scenario"] == "base")
    pipe = next(s_ for s_ in a.scenarios if s_["scenario"] == "pipeline")
    check("the CRM pipeline is a separate scenario: more there, the decision itself unchanged",
          (pipe["recommended_units"] > base["recommended_units"], r.qty == base["recommended_units"]), (True, True))
    log_rows = excel_out.logistics_rows(a, snap, pol.build({}))
    check("logistics options against the customer's date", [(x_[1], x_[7]) for x_ in log_rows],
          [("air", f"{today + timedelta(days=10):%d.%m.%Y} гача"), ("sea", "кечикади")])

    recs = shared.records(a, "run-1", approved=False)
    check("shared records: shortages to STOCK, margins to PROFIT", sorted({c for c, _k, _p, _d in recs}),
          ["profit", "stock"])
    check("…the approved cash schedule only after approval", [c for c, *_ in shared.records(a, "run-1", approved=True)],
          ["cash"])
    check("shared records are off by default: nothing written", asyncio.run(shared.publish(a, "run-1")), 0)
    sql = (Path(__file__).resolve().parent / "agents_reader.sql").read_text(encoding="utf-8")
    check_true("other agents may only call aipro_shared.records, read-only",
               "GRANT EXECUTE ON FUNCTION aipro_shared.records(text, timestamptz) TO aipro_agents_reader" in sql
               and "default_transaction_read_only = on" in sql)


def test_analogues_swot() -> None:
    """2026-11-28: new products from an approved analogue (lower confidence); the evidence-linked SWOT."""
    print("AIPRO — analogues, SWOT")
    import io
    from datetime import datetime, timezone

    from openpyxl import load_workbook

    from aipro import engine, excel_out
    from aipro import policy as pol
    from aipro.models import Item, Mapping, OrderLine, Snapshot, SourceInfo

    today = date(2026, 11, 28)
    now = datetime(2026, 11, 28, 9, tzinfo=timezone.utc)
    srcs = {n: SourceInfo(n, now) for n in ("sap_stock", "sap_po", "sap_so", "sap_sales", "sap_products")}
    new = Item("NEW", name="Fenix 9", on_hand=0, sold_90d=0, weekly_sales=[], suppliers={"V1"}, group="Watch")
    old = Item("OLD", name="Fenix 8", on_hand=5, sold_90d=90, sales_value_90d=9000, in_stock_days_90d=90,
               weekly_sales=[7] * 12, suppliers={"V1"}, group="Watch")
    snap = Snapshot("s", now, today, {"NEW": new, "OLD": old}, [], [], srcs)
    p = pol.build({"analogues": {"NEW": {"code": "OLD", "factor": 0.5}}})
    plan = engine.plan_item(new, snap, p, "A")
    check("a new item without history takes its approved analogue's rate × factor, flagged",
          (round(plan.rate, 4), "ANALOGUE_USED" in plan.notes), (0.5, True))
    check("…without an analogue it has no demand", engine.plan_item(new, snap, pol.build({}), "A").rate, 0.0)
    check("…and its confidence is lower", engine._confidence(plan, None, None, [], True) <
          engine._confidence(engine.plan_item(old, snap, p, "A"), None, None, [], True), True)
    check("an item with its own history ignores the analogue rule",
          "ANALOGUE_USED" in engine.plan_item(old, snap, pol.build({"analogues": {"OLD": {"code": "NEW"}}}), "A").notes,
          False)
    season = {"Watch": {str(m): (0.5 if m in (12, 1, 2) else 1.0) for m in range(1, 13)}}
    p2 = pol.build({"season_index": season, "phase_out_items": ["OLD"]})
    a = engine.analyse([OrderLine(2, "1", "OLD", qty=50, price=100, currency="USD")], {2: Mapping("OLD", how="item_code")},
                       snap, p2, supplier="V1", supplier_codes=["V1"])
    points = engine.swot(a, snap, p2)
    kinds = {(k, w) for k, w, _e in points}
    check_true("SWOT: single supplier, season ending, product replacement — each with evidence",
               ("W", "Етказиб берувчига боғлиқлик: товарнинг бошқа манбаи йўқ") in kinds
               and ("T", "Мавсум тугаяпти — кейинги 3 ой талаб пасаяди") in kinds
               and ("T", "Товар алмашмоқда (янги модель) — эски захира қолиши мумкин") in kinds
               and all(e for _k, _w, e in points))
    text = " ".join(str(c.value) for row in load_workbook(io.BytesIO(excel_out.write(a, snap, p2, show_cash=False)))[
        "Cash_Risk"].iter_rows() for c in row if c.value)
    check_true("the SWOT is on Cash_Risk", "SWOT (ҳар бири далил билан)" in text)


def test_agent() -> None:
    """2026-11-28: AIPRO as an AI agent like HARI — own words → an action (AI, else keywords), the AI never invents a
    name or a number, never silent when mgmg-db isn't connected; the autopilot's daily supplier proposals."""
    print("AIPRO — AI agent, autopilot")
    import asyncio
    import uuid
    from datetime import datetime, timedelta, timezone

    from aipro import agent, autopilot, llm
    from aipro import app as api
    from aipro import policy as pol
    from aipro.config import DIRECTOR_ROLE
    from aipro.mapping import name_index
    from aipro.models import Item, OpenLine, Snapshot, SourceInfo

    d, u = DIRECTOR_ROLE, "moliya"
    cases = [("Fenix 8 дан қанча қолди? 010-02810-10", u, "item_status"),
             ("010-02810-10 дан 30 та олсак бўладими", u, "check_items"),
             ("нималар тугаяпти?", u, "shortages"),
             ("Garmin Distribution учун буюртма тайёрла", u, "supplier_plan"),
             ("тасдиқлайман", d, "approve_last"), ("тасдиқлайман", u, "help"),
             ("рад этинг", d, "reject_last"), ("натижалар", d, "results"), ("нега 25 та?", u, "explain_last"),
             ("бекор", u, "cancel"), ("салом", u, "help")]
    check("without AI the keywords still understand the common requests",
          [agent.fallback_route(t, r)[0] for t, r, _a in cases], [a for _t, _r, a in cases])
    check("…with the quantity and the supplier as written",
          (agent.fallback_route("010-02810-10 дан 30 та олсак", u)[1]["items"],
           agent.fallback_route("Garmin Distribution учун буюртма тайёрла", u)[1]["supplier"]),
          ([{"item": "010-02810-10", "qty": 30.0}], "Garmin Distribution"))
    check("a name with no code: «… дан қанча қолди?» → that item's status (a written code still wins)",
          (agent.fallback_route("Fenix 8 Pro дан қанча қолди?", u),
           agent.fallback_route("Fenix 8 дан қанча қолди? 010-02810-10", u)[1]),
          (("item_status", {"items": ["Fenix 8 Pro"]}), {"items": ["010-02810-10"]}))
    check("only the Director's actions for the Director", ("approve_last" in agent.allowed_actions(d),
                                                         "approve_last" in agent.allowed_actions(u)), (True, False))
    msg = "Fenix 8 дан 30 та олсак, Garmin Distribution дан"
    check("the AI's names and quantities are kept only when the person wrote them",
          agent.clean_args("check_items", {"items": [{"item": "Fenix 8", "qty": 30}, {"item": "Venu 3", "qty": 5},
                                                     {"item": "Fenix 8", "qty": 300}],
                                           "supplier": "Garmin Distribution"}, msg),
          {"items": [{"item": "Fenix 8", "qty": 30.0}], "supplier": "Garmin Distribution"})

    async def fake(system, user, *, as_json, **kw):
        return {"action": "supplier_plan", "args": {"supplier": "Asia Watches"}}, "m"

    real = llm.complete
    llm.complete = fake
    try:
        check("the AI's reading is used when it is allowed and its names are in the message",
              asyncio.run(agent.route("Asia Watches га буюртма керакми", u)), ("supplier_plan",
                                                                               {"supplier": "Asia Watches"}, "ai"))

        async def fake_bad(system, user, *, as_json, **kw):
            return {"action": "approve_last", "args": {}}, "m"

        llm.complete = fake_bad
        check("an action the person may not use is never taken (keywords instead)",
              asyncio.run(agent.route("тасдиқлайман", u))[0], "help")
    finally:
        llm.complete = real
    check("no key → keywords, nothing sent", (llm.available(), asyncio.run(agent.route("нималар тугаяпти", u))[2]),
          (False, "keywords"))

    today = date(2026, 11, 28)
    now = datetime(2026, 11, 28, 9, tzinfo=timezone.utc)
    srcs = {n: SourceInfo(n, now) for n in ("sap_stock", "sap_po", "sap_so", "sap_sales", "sap_products")}

    def it(code, name, on_hand, sold, sups):
        return Item(code, name=name, on_hand=on_hand, sold_90d=sold, sales_value_90d=sold * 100, in_stock_days_90d=90,
                    weekly_sales=[sold / 13] * 12, last_price=100, suppliers=set(sups))

    items = {"A": it("A", "Garmin Fenix 8 Pro", 1, 90, {"V1"}), "B": it("B", "Garmin Venu 3", 2, 60, {"V1", "V2"}),
             "C": it("C", "Garmin Instinct", 500, 9, {"V2"}), "D": it("D", "Tanita scale", 0, 30, {"V2"}),
             "E": it("E", "Garmin Venu 3S", 9, 9, {"V2"})}
    snap = Snapshot("s", now, today, items, [], [OpenLine(1, 0, "A", 2, today + timedelta(days=3), "C1")], srcs,
                    suppliers={"V1": "Garmin Distribution", "V2": "Asia Watches"})
    snap.names = name_index(items)
    check("items by code, by unique name, by words; several → asked which",
          (agent.find_items("a", snap), agent.find_items("garmin fenix 8 pro", snap), agent.find_items("instinct", snap),
           agent.find_items("venu", snap), agent.find_items("nokia", snap)),
          ((["A"], []), (["A"], []), (["C"], []), ([], ["B", "E"]), ([], [])))
    check_true("item status in plain words", "омборда 1" in agent.status_text("A", snap, pol.build({})))
    needs = autopilot.supplier_needs(snap, pol.build({}))
    check("autopilot: needy items grouped by supplier (each item once), soonest shortage first; covered items out",
          [(g["card"], g["items"]) for g in needs], [("V2", ["D"]), ("V1", ["A", "B"])])
    check("…its order lines at the rounded need", [(l.code, l.qty > 0) for l in
                                                   autopilot.lines_for(snap, pol.build({}), ["A", "D"], "V1")],
          [("A", True), ("D", True)])
    check("blocked and phase-out items are never proposed",
          [g["items"] for g in autopilot.supplier_needs(snap, pol.build({"blocked_items": ["A"],
                                                                         "phase_out_items": ["D"]}))],
          [["B"]])

    said: list = []

    async def fake_say(chat, text):
        said.append(text)

    real_say = api._say
    api._say = fake_say
    try:
        out = asyncio.run(api.handle_update({"message": {"chat": {"type": "private", "id": 7}, "from": {"id": 7},
                                                         "text": "салом"}}))
        check("mgmg-db not connected → the person is told, never silence", (out, said[-1]), ("not_connected",
                                                                                           api.NOT_CONNECTED))
    finally:
        api._say = real_say
    _ = uuid


def test_admin() -> None:
    """2026-11-30: the technical admin — by Telegram ID, no company figures, can't open access for themself."""
    print("AIPRO — technical admin")
    import asyncio
    import uuid

    from aipro import admin, flow
    from aipro import app as api
    from aipro.config import DIRECTOR_ROLE, settings

    keep = (settings.aipro_admin_ids, settings.aipro_upload_roles, settings.aipro_enabled)
    real_say = (admin._say, admin._panel, api._say)
    said: list = []
    panels: list = []

    async def say(chat, text):
        said.append(text)

    async def panel(chat):
        panels.append(chat)

    admin._say, admin._panel, api._say = say, panel, say
    try:
        settings.aipro_admin_ids = " 555, x, 777 "
        check("admins are the Telegram IDs in Render", (admin.is_admin(555), admin.is_admin(777), admin.is_admin(1)),
              (True, True, False))
        active = {"status": "active", "role": "moliya"}
        check_true("a registered employee can be given access", admin.grant_refusal(9001, 555, active) is None)
        check("never: oneself, another admin, IT, the Director, unknown or removed people",
              [admin.grant_refusal(t, 555, p) is not None for t, p in (
                  (555, active), (777, active), (9002, {"status": "active", "role": "it"}),
                  (9003, {"status": "active", "role": DIRECTOR_ROLE}), (9004, None),
                  (9005, {"status": "revoked", "role": "moliya"}))], [True] * 6)
        settings.aipro_upload_roles = "garmin_manager,it"
        check("who may see answers: granted yes, taken away no (even with the role), IT never (even granted)",
              [flow.may_upload(p) for p in (
                  {"role": "ombor", "access": "granted"}, {"role": "ombor"}, {"role": "garmin_manager"},
                  {"role": "garmin_manager", "access": "blocked"}, {"role": "it", "access": "granted"}, {"role": "it"},
                  {"role": DIRECTOR_ROLE, "access": "blocked"})], [True, False, True, False, False, False, True])

        def send(uid, text):
            return asyncio.run(api.handle_update({"message": {"chat": {"type": "private", "id": uid},
                                                              "from": {"id": uid}, "text": text}}))

        check("/id answers anyone with their own number, before anything is connected",
              (send(42, "/id"), said[-1]), ("id", "Сизнинг Telegram рақамингиз: <code>42</code>"))
        check("/admin works for an admin before mgmg-db is connected", (send(555, "/admin"), panels), ("admin_panel", [555]))
        check("…and is refused to anyone else", (send(42, "/admin"), len(panels)), ("admin_refused", 1))
        check("an admin isn't let into the analysis by being an admin", send(555, "/xarid"), "not_connected")
        check("a grant without a readable staff list changes nothing", (send(555, "/ruxsat 900100"), said[-1]),
              ("admin_grant", admin.NO_DIRECTOR))
        check("a bad number is asked again", send(555, "/ruxsat abc"), "admin_bad_id")
        text = admin.panel_text({"commit": "abc", "database": "ok", "mgmg_reader": "error: X",
                                 "mgmg_reader_why": "login or password refused", "telegram": {"webhook_ok": True},
                                 "ai_key_set": False}, [{"action": "aipro_analysed", "n": 2}])
        check_true("the panel says what is connected and counts errors, nothing else",
                   "login or password refused" in text and "aipro_analysed — 2" in text and "$" not in text)

        acks: list = []

        class AckBot:
            async def __aenter__(self): return self
            async def __aexit__(self, *a): pass
            async def answer_callback(self, cid, text): acks.append(text)

        real_bot, admin.TelegramBot = admin.TelegramBot, AckBot
        try:
            before = settings.aipro_enabled
            out = asyncio.run(api.handle_update({"callback_query": {"id": "q", "data": "aia:s:enabled:1",
                                                                    "from": {"id": 42}, "message": {}}}))
            check("a stranger's press on the admin's button changes nothing", (out, settings.aipro_enabled),
                  ("admin_unauthorized", before))
        finally:
            admin.TelegramBot = real_bot
        _ = uuid
    finally:
        settings.aipro_admin_ids, settings.aipro_upload_roles, settings.aipro_enabled = keep
        admin._say, admin._panel, api._say = real_say


def test_gaps() -> None:
    """2026-11-30: the short sales feed is never read as zero weeks; supplier credit, one-off sales, promotions,
    delivery stages, per-warehouse forecast, whole-order split, drift, /manba for allowed roles."""
    print("AIPRO — variability, credit, one-offs, promotions, delivery, split, drift")
    import io
    from datetime import datetime, timedelta, timezone

    from openpyxl import Workbook

    from aipro import demand, engine, excel_out, learning, snapshot, sources
    from aipro import policy as pol
    from aipro.models import Item, LineResult, Mapping, OpenLine, OrderLine, Snapshot, SourceInfo

    today = date(2026, 11, 30)
    now = datetime(2026, 11, 30, 9, tzinfo=timezone.utc)
    srcs = {n: SourceInfo(n, now) for n in ("sap_stock", "sap_po", "sap_so", "sap_sales", "sap_products")}

    def feed(days, qty=2):
        return [{"ObjType": "13", "DocEntry": d, "LineNum": 0, "ItemCode": "X", "Quantity": qty,
                 "DocDate": str(today - timedelta(days=d))} for d in range(0, days)]

    w14 = snapshot.weekly_sales(feed(15), [], today)
    check("SAP's 14-day feed gives 2 weeks, not 6 with four invented zeros", w14["X"], [14.0, 14.0])
    r14 = demand.daily_rate(Item("X", sold_90d=180, in_stock_days_90d=90, weekly_sales=w14["X"]), pol.build({}))
    check("…so a steady item is not called intermittent and its variability is not inflated",
          (r14.intermittent, round(r14.sigma, 2)), (False, 1.41))
    w43 = snapshot.weekly_sales(feed(43), [], today)
    check("a long feed gives its real weeks; an item without sales in them is zeros", (w43["X"], w43[""]),
          ([14.0] * 6, [0.0] * 6))
    own = Item("X", daily_sales=[2.0] * 62)
    snapshot.weekly_from_daily({"X": own})
    check("AIPRO's own history gives the weeks once it has four", (len(own.weekly_sales), set(own.weekly_sales)),
          (8, {14.0}))
    young = Item("Y", daily_sales=[2.0] * 20, weekly_sales=[1.0])
    snapshot.weekly_from_daily({"Y": young})
    check("…not before", young.weekly_sales, [1.0])

    # ---- one-off sales
    items = {"X": Item("X", sold_90d=100, in_stock_days_90d=90, daily_sales=[0.0] * 80 + [60.0] + [1.0] * 9)}
    big = [{"ObjType": "13", "DocEntry": 5, "LineNum": 1, "ItemCode": "X", "Quantity": 60, "DocDate": "2026-11-20"},
           {"ObjType": "13", "DocEntry": 6, "LineNum": 0, "ItemCode": "X", "Quantity": 4, "DocDate": "2026-11-21"},
           {"ObjType": "14", "DocEntry": 7, "LineNum": 0, "ItemCode": "X", "Quantity": 70, "DocDate": "2026-11-21"}]
    found = snapshot.one_off_candidates(big + big, [], items, 0.5, 5)
    check("one very big sale is a candidate, once; small sales and returns are not", [k for k, _c in found], ["5-1"])
    check("a candidate alone changes nothing", demand.daily_rate(items["X"], pol.build({})).rate, 100 / 90)
    snapshot.apply_one_offs(items, {"5-1": {"item": "X", "day": "2026-11-20", "qty": 60}}, today)
    r1 = demand.daily_rate(items["X"], pol.build({}))
    check("an accepted one leaves the recurring demand (and the daily history)",
          (round(r1.rate, 4), "ONE_OFF_EXCLUDED" in r1.notes, items["X"].daily_sales[80]), (round(40 / 90, 4), True, 0.0))
    old = {"X": Item("X", sold_90d=100)}
    snapshot.apply_one_offs(old, {"1-1": {"item": "X", "day": "2026-06-01", "qty": 60}}, today)
    check("…and is forgotten after 90 days", old["X"].one_off_90d, 0.0)

    # ---- promotions
    promo = [{"item_code": "X", "start": "2026-11-20", "end": "2026-11-21", "uplift": 1.0}]
    it = {"X": Item("X", sold_90d=100, in_stock_days_90d=90, daily_sales=[1.0] * 80 + [10.0, 10.0] + [1.0] * 8)}
    snapshot.apply_promotions(it, promo, today)
    r2 = demand.daily_rate(it["X"], pol.build({}))
    check("promotion days and their sales are left out of the base demand",
          (it["X"].promo_sold, it["X"].promo_days, round(r2.rate, 4)), (20.0, 2, round(80 / 88, 4)))
    bare = {"X": Item("X", sold_90d=100, in_stock_days_90d=90)}
    snapshot.apply_promotions(bare, promo, today)
    check("without daily sales it is only flagged, never guessed",
          (demand.daily_rate(bare["X"], pol.build({})).rate, bare["X"].promo_uncovered), (100 / 90, True))
    x = Item("X", on_hand=0, sold_90d=90, in_stock_days_90d=90, sales_value_90d=9000, weekly_sales=[7] * 6, last_price=10)
    plain = engine.plan_item(x, Snapshot("s", now, today, {"X": x}, [], [], srcs), pol.build({}), "A")
    planned = engine.plan_item(x, Snapshot("s", now, today, {"X": x}, [], [], srcs, promotions=[
        {"item_code": "X", "start": "2026-12-01", "end": "2026-12-10", "uplift": 2.0}]), pol.build({}), "A")
    check("a planned promotion raises the forecast by its own factor on its own days only",
          (round(planned.U - plain.U, 6), "PROMO_PLANNED" in planned.notes), (10.0, True))

    # ---- per-warehouse forecast
    wh = Item("X", on_hand=100, by_whs={"01": 10, "05": 90}, sold_by_whs={"01": 80, "05": 20, "99": 5})
    moves = engine.warehouse_transfers(wh, [], today + timedelta(days=45), today, rate=1.0)
    check("a shop that will sell out before the order arrives gets whole pieces from the one with spare; an old or "
          "faulty warehouse gets nothing", moves, [{"from": "05", "to": "01", "qty": 24.0}])
    check("firm orders at the giving warehouse stay there", engine.warehouse_transfers(
        wh, [OpenLine(1, 0, "X", 85, today + timedelta(days=3), "C", whs="05")], today + timedelta(days=45), today, 1.0),
        [{"from": "05", "to": "01", "qty": 5.0}])

    # ---- supplier credit
    def pay(policy, codes=("V1",)):
        r = LineResult(OrderLine(2, "1", "X", qty=10, payment_terms="net 60"), "BUY", 10.0, 10.0, item_code="X",
                       unit_price_usd=100.0, landed_unit_usd=100.0, eta=today + timedelta(days=30))
        return [((p.day - today).days, round(p.usd, 2)) for p in engine._payments([r], pol.build(dict(
            {"vat_pct": 0}, **policy)), engine.BASE, today, list(codes))]

    check("credit: terms as written; inside the limit; what is over it is due on arrival; none approved → all on arrival",
          [pay({}), pay({"supplier_credit_usd": {"V1": 5000}}), pay({"supplier_credit_usd": {"V1": 300}}),
           pay({"credit_must_be_approved": True})],
          [[(90, 1000.0)], [(90, 1000.0)], [(90, 300.0), (30, 700.0)], [(30, 1000.0)]])
    check("overdue bills per supplier", snapshot.ap_overdue_by(
        [{"CardCode": "V1", "DocTotal": 100, "PaidToDate": 40, "DocDueDate": "2026-11-01"},
         {"CardCode": "V2", "DocTotal": 100, "PaidToDate": 0, "DocDueDate": "2026-12-20"}], today), {"V1": 60.0})

    # ---- whole order over suppliers
    def result(row, code, qty, price):
        return LineResult(OrderLine(row, str(row), code, qty=qty), "BUY", qty, qty, item_code=code, unit_price_usd=price,
                          landed_unit_usd=price, eta=today + timedelta(days=45))

    res = [result(2, "A", 10, 100.0), result(3, "B", 10, 100.0)]
    quotes = [{"supplier": "V2", "item_code": "A", "price": 80.0, "currency": "USD", "moq": None, "lead_days": 40},
              {"supplier": "V3", "item_code": "B", "price": 95.0, "currency": "USD", "moq": 50, "lead_days": 40}]
    snap = Snapshot("s", now, today, {}, [], [], srcs, quotes=quotes)
    mix = engine.supplier_mix(res, snap, pol.build({}), ["V1"])
    check("the split takes the cheaper offer and skips one whose MOQ isn't reached",
          (mix["split"], mix["cost_usd"], mix["base_cost_usd"]), ({"V1": ["B"], "V2": ["A"]}, 1800.0, 2000.0))
    check("…not when one more order costs more than it saves", engine.supplier_mix(
        res, snap, pol.build({"order_fixed_cost_usd": {"V2": 250}}), ["V1"]), {})
    check("…nor below the supplier's smallest order", engine.supplier_mix(
        res, snap, pol.build({"supplier_min_order_usd": {"V2": 900}}), ["V1"]), {})
    check("no offers → no split", engine.supplier_mix(res, Snapshot("s", now, today, {}, [], [], srcs), pol.build({}),
                                                     ["V1"]), {})

    # ---- delivery stages
    so = [OpenLine(1, 0, "X", 3, today + timedelta(days=20), "C1")]
    sn = Snapshot("s", now, today, {"X": x}, [], so, srcs, freight=[
        {"supplier": "*", "mode": "air", "route": "", "pct": 0.1, "per_unit": None, "transit_days": 5, "valid_until": None}])
    a = engine.analyse([OrderLine(2, "1", "X", qty=50, price=10, currency="USD")], {2: Mapping("X", how="item_code")}, sn,
                       pol.build({}), supplier="V1", supplier_codes=["V1"])
    bare_row = excel_out.logistics_rows(a, sn, pol.build({}))[0]
    full_row = excel_out.logistics_rows(a, sn, pol.build({"stage_days": {"*": {"production": 10, "customs": 4}},
                                                          "transit_delay_pct": {"air": 0.5}}))[0]
    check("delivery: without stages only transit is claimed and it says so", (bare_row[4], bare_row[9]),
          (today + timedelta(days=5), "номаълум (фақат йўл)"))
    check("…with stages and a delay it may be late for the customer", (full_row[4], full_row[7], full_row[8]),
          (today + timedelta(days=19), "кечикиши мумкин", today + timedelta(days=22)))

    # ---- drift, promotions file
    check("drift: clearly worse than tested → test again; as tested, or too few → no",
          (learning.drifted([(20.0, 10.0)] * 20, 0.5, 1.3, 20), learning.drifted([(14.0, 10.0)] * 20, 0.5, 1.3, 20),
           learning.drifted([(20.0, 10.0)] * 5, 0.5, 1.3, 20)), (True, False, False))
    wb = Workbook()
    for row in (["Code", "Start", "End", "Uplift"], ["x 1", "01.12.2026", "10.12.2026", 1.5],
                ["Y", "10.12.2026", "01.12.2026", 2]):
        wb.active.append(row)
    b = io.BytesIO()
    wb.save(b)
    kind, rows, warn = sources.read(b.getvalue(), "p.xlsx")
    check("promotions file read; an end before its start is refused", (kind, rows, len(warn)), (
        "promotions", [{"code": "X1", "start": "2026-12-01", "end": "2026-12-10", "uplift": 1.5}], 1))


def test_demo() -> None:
    """2026-12-03: the boss demo (scripts/demo_bot.py) — a made-up world, marked ДЕМО, that never reaches the real
    service; its sample order reads as an order."""
    print("AIPRO — demo data")
    import asyncio
    from datetime import date

    from aipro import demo, excel_in

    world = demo.Data(date(2026, 12, 3))
    names = [p["ItemName"] for p in world.kinds["products"]]
    check("every demo product, supplier and customer is marked ДЕМО/DEMO",
          all("ДЕМО" in n for n in names) and all("DEMO" in v for v in {**demo.SUPPLIERS, **demo.CUSTOMERS}.values()),
          True)
    check("the same world every run of a day", demo.Data(date(2026, 12, 3)).kinds["item_sales_90d"],
          world.kinds["item_sales_90d"])
    check("90 days of history for each item", len(world.history), 90 * len(demo.ITEMS))
    parsed = excel_in.parse(asyncio.run(demo.order_file()), "AIPRO_DEMO_buyurtma.xlsx")
    check("the sample order reads as six lines (W99-NEW is the unknown code)",
          [ln.code for ln in parsed.lines], ["W01", "W02", "W03", "W04", "W05", "W99-NEW"])
    import re

    users = [f.name for f in (Path(__file__).resolve().parent.parent / "aipro").glob("*.py") if f.name != "demo.py"
             and re.search(r"\bimport\b[^\n]*\bdemo\b|aipro\.demo", f.read_text(encoding="utf-8"))]
    check("the real service never imports the demo", users, [])


def main() -> int:
    test_aipro()
    test_service()
    test_existing_assets()
    test_debt_and_omai()
    test_learning()
    test_proposals_rules_measures()
    test_not_connected()
    test_files_suppliers_shared()
    test_analogues_swot()
    test_agent()
    test_admin()
    test_gaps()
    test_demo()
    if FAILURES:
        print(f"\n{len(FAILURES)} check(s) FAILED:")
        for label in FAILURES:
            print(f"  - {label}")
        return 1
    print("\nAll checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
