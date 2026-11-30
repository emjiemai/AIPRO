"""The returned workbook — six sheets, the spec's «Excel contract and continuous learning» — pure (Analysis → bytes).

Sheet names are the contract's own (Summary, Order_Review, Additional_Items, Stock_Demand, Cash_Risk,
Sources_Exceptions); everything inside is Uzbek Cyrillic. Frozen headers, filters, explicit currency (USD = SAP's
local currency) and dates, a colour legend. BUY / ADJUST show their quantity, WAIT / DO NOT ORDER show 0, HOLD stays
blank; undefined ratios are «N/A». Totals come from the same rows the sheets show, so they reconcile.

Only what the recipient may see is written: without ``show_cash`` the Cash_Risk sheet carries no cash, deposit or
supplier-invoice figures at all (spec: «hiding a confidential sheet is insufficient»). Every workbook passes
``common.excel.as_text`` — a product named «=…» never becomes a formula.
"""

from __future__ import annotations

import io
from collections import defaultdict
from datetime import date, datetime
from typing import Any

from aipro.excel import as_text
from aipro import engine
from aipro.models import ADJUST, BUY, DO_NOT_ORDER, HOLD, WAIT, Analysis, ItemPlan, Snapshot
from aipro.policy import Policy

DECISION_UZ = {BUY: "ОЛИШ (BUY)", ADJUST: "ЎЗГАРТИРИШ (ADJUST)", WAIT: "КУТИШ (WAIT)",
               DO_NOT_ORDER: "ОЛМАСЛИК (DO NOT ORDER)", HOLD: "ТЎХТАТИШ (HOLD)"}
FILLS = {BUY: "C6EFCE", ADJUST: "FFEB9C", WAIT: "DDEBF7", DO_NOT_ORDER: "E7E6E6", HOLD: "F8CBAD"}
HEADER_FILL = "1F3864"
PENDING = "Тасдиқ кутилмоқда (Pending approval)"
NA = "N/A"
MONEY = "#,##0.00"
QTY = "#,##0.##"
DATE = "DD.MM.YYYY"


def _styles():
    from openpyxl.styles import Alignment, Font, PatternFill

    return Alignment, Font, PatternFill


def _table(ws, headers: list[str], rows: list[list[Any]], *, start_row: int = 1, widths: list[int] | None = None,
           formats: dict[int, str] | None = None, fill_col: int | None = None, fill_of: list[str] | None = None,
           filters: bool = True) -> int:
    Alignment, Font, PatternFill = _styles()
    for c, h in enumerate(headers, start=1):
        cell = ws.cell(row=start_row, column=c, value=h)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor=HEADER_FILL)
        cell.alignment = Alignment(wrap_text=True, vertical="center")
    for r, row in enumerate(rows, start=start_row + 1):
        for c, value in enumerate(row, start=1):
            cell = ws.cell(row=r, column=c, value=value)
            if formats and c in formats and isinstance(value, (int, float, date)):
                cell.number_format = formats[c]
            if isinstance(value, (date, datetime)) and not (formats and c in formats):
                cell.number_format = DATE
        if fill_col and fill_of:
            color = FILLS.get(fill_of[r - start_row - 1])
            if color:
                ws.cell(row=r, column=fill_col).fill = PatternFill("solid", fgColor=color)
    if widths:
        from openpyxl.utils import get_column_letter

        for c, w in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(c)].width = w
    if start_row == 1:
        ws.freeze_panes = "A2"
        if filters and rows:
            from openpyxl.utils import get_column_letter

            ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{len(rows) + 1}"
    return start_row + len(rows) + 1


def _r(value: float | None, digits: int = 2) -> float | str:
    return NA if value is None else round(float(value), digits)


def _qty_cell(decision: str, qty: float | None) -> float | None:
    if decision in (BUY, ADJUST):
        return round(float(qty or 0), 4)
    if decision in (WAIT, DO_NOT_ORDER):
        return 0
    return None  # HOLD stays blank


def order_rows(a: Analysis) -> list[list[Any]]:
    rows = []
    for r in a.results:
        ln = r.line
        rows.append([
            ln.row_no, ln.line_id, ln.code, r.item_code or "", r.item_name or ln.name, ln.qty, ln.unit or "дона",
            _r(r.requested_units, 4), _qty_cell(r.decision, r.qty), DECISION_UZ[r.decision], r.order_date, r.eta,
            r.review_date, a.supplier, ln.price if ln.price is not None else NA, ln.currency or "USD",
            _r(r.unit_price_usd, 4), _r(r.landed_unit_usd, 4), (round(r.line_total_usd, 2) if r.decision in (BUY, ADJUST)
                                                              and r.line_total_usd is not None else 0 if
                                                              r.decision != HOLD else None),
            NA if r.margin_pct is None else round(r.margin_pct * 100, 1), r.reason,
            "; ".join(engine.REASONS.get(x, x) for x in r.reasons if x), _evidence_text(r.evidence),
            round(r.confidence * 100), ln.ref, ln.incoterm, ln.payment_terms,
        ])
    return rows


def _evidence_text(e: dict[str, Any]) -> str:
    if not e:
        return ""
    keys = ("F", "U", "SS", "S", "I", "need", "allocated_before", "rate_per_day", "lead_days", "lead_source", "moq",
            "pack", "price_source", "map", "abc", "xyz", "method", "stale_sources", "overdue_customers", "alternatives")
    return ", ".join(f"{k}={e[k]}" for k in keys if k in e)


def order_total(a: Analysis) -> float:
    return round(sum(r.line_total_usd or 0 for r in a.results if r.decision in (BUY, ADJUST)), 2)


def _aged(item, snap: Snapshot, policy: Policy) -> tuple[float, float]:
    if item.omai_aged_value is not None:  # OMAI counted the lots: its figures, not the receipt-date estimate
        return item.omai_aged_value, item.omai_dead_value or 0.0
    value = item.on_hand * (item.avg_price or 0)
    if item.last_receipt is None:
        return 0.0, 0.0
    age = (snap.today - item.last_receipt).days
    aged = value if age > int(policy.get("aged_days")) else 0.0
    dead = value if (age > int(policy.get("dead_days")) and item.sold_90d <= 0) else 0.0
    return aged, dead


def stock_rows(a: Analysis, snap: Snapshot, policy: Policy) -> list[list[Any]]:
    plans: dict[str, ItemPlan] = {}
    for r in a.results:
        if r.plan is not None and r.item_code:
            plans.setdefault(r.item_code, r.plan)
    rows = []
    for code, p in sorted(plans.items()):
        item = snap.items[code]
        aged, dead = _aged(item, snap, policy)
        inbound = sorted((l.due, l.qty) for l in snap.po_lines if l.item_code == code and l.qty > 0 and l.due)
        turnover = (p.rate * 365 / p.S) if p.S > 0 and p.rate > 0 else None
        rows.append([
            code, item.name, p.abc, p.xyz, "ҳа" if p.critical else "", _r(item.on_hand), _r(p.reserved_beyond),
            _r(item.faulty), _r(aged), _r(dead), _r(p.F), _r(p.U), _r(p.SS), _r(p.I),
            "; ".join(f"{d:%d.%m.%Y}: {q:g}" for d, q in inbound) or "—", _r(p.uncertain_inbound), p.lead_days,
            p.lead_source, _r(p.rate, 4), _r(p.rate * 7, 2), _r(p.days_cover, 0), _r(turnover, 1),
            p.shortage_date, _r(p.shortfall_before_arrival), _r(p.raw_need), item.last_receipt,
            whs_text(item, snap), moves_text(p, snap), expedite_text(p), subs_text(p),
            _r(item.omai_unusable) if item.omai_aged_value is not None else NA, ", ".join(item.omai_flags) or "—",
            ", ".join(p.notes),
        ])
    return rows


def _whs(code: str, snap: Snapshot) -> str:
    name = snap.whs_names.get(code, "")
    return f"{code} ({name})" if name and name != code else code


def whs_text(item, snap: Snapshot) -> str:
    return "; ".join(f"{_whs(w, snap)}: {q:g}" for w, q in sorted(item.by_whs.items()) if q) or "—"


def moves_text(p: ItemPlan, snap: Snapshot) -> str:
    return "; ".join(f"{m['qty']:g} дона {_whs(m['from'], snap)} → {_whs(m['to'], snap)}" for m in p.transfers) or "—"


def expedite_text(p: ItemPlan) -> str:
    return "; ".join(f"PO {e['doc_entry']} ({e['card_code']}): {e['qty']:g} дона, {e['due']} эмас, "
                     f"{p.shortage_date:%d.%m.%Y} гача" for e in p.expedite) or "—"


def subs_text(p: ItemPlan) -> str:
    return "; ".join(f"{s['code']} {s['name'][:30]}: {s['spare']:g} дона ортиқча" for s in p.substitutes) or "—"


def before_buying(a: Analysis, snap: Snapshot) -> list[tuple[str, str]]:
    """(item, what to do first) — transfers, earlier delivery of open POs, approved substitutes."""
    out, seen = [], set()
    for r in a.results:
        p = r.plan
        if p is None or r.item_code in seen:
            continue
        seen.add(r.item_code)
        for label, text in (("кўчириш", moves_text(p, snap)), ("тезлаштириш", expedite_text(p)),
                            ("ўрнини босувчи", subs_text(p))):
            if text != "—":
                out.append((r.item_code, f"{label}: {text}"))
    return out


def logistics_rows(a: Analysis, snap: Snapshot, policy: Policy) -> list[list[Any]]:
    """Valid freight options for this supplier (and «*»): arrival by mode against the earliest customer date."""
    from datetime import timedelta

    codes = set(a.supplier_codes) | {"*"}
    items = {r.item_code for r in a.results if r.item_code}
    firm = [l.due for l in snap.so_lines if l.item_code in items and l.qty > 0 and l.due]
    deadline = min(firm) if firm else None
    rows = []
    for f in sorted(snap.freight, key=lambda f: (f["transit_days"], f["mode"])):
        if f["supplier"] not in codes:
            continue
        stages, known = stage_days(policy, a.supplier_codes)
        transit = int(f["transit_days"])
        eta = a.today + timedelta(days=stages + transit)
        delay = int(transit * float(policy.get("transit_delay_pct").get(f["mode"]) or 0) + 0.999)
        worst = eta + timedelta(days=delay)
        cost = (f"{f['pct']:.1%}" if f.get("pct") is not None else "") + (
            f" ${f['per_unit']:g}/дона" if f.get("per_unit") is not None else "")
        rows.append([f["supplier"], f["mode"], f.get("route") or "", f["transit_days"], eta, cost.strip(),
                     f.get("valid_until") or "—",
                     "—" if deadline is None else (
                         "кечикади" if eta > deadline else "кечикиши мумкин" if worst > deadline
                         else f"{deadline:%d.%m.%Y} гача"),
                     worst if delay else "—", f"{stages} кун" if known else "номаълум (фақат йўл)"])
    return rows


def stage_days(policy: Policy, codes: list[str]) -> tuple[int, bool]:
    """(days before and after transport — production, booking, customs, local; whether anyone entered them)."""
    table = policy.get("stage_days")
    rule = next((table[c] for c in codes if c in table), table.get("*"))
    if not rule:
        return 0, False
    return int(sum(float(v or 0) for v in rule.values())), True


def _money(by_cur: dict[str, float]) -> str:
    return "; ".join(f"{v:,.2f} {k}" for k, v in sorted(by_cur.items())) or "0"


def debt_rows(a: Analysis, snap: Snapshot, policy: Policy) -> list[list[Any]]:
    """Customers with firm orders for the uploaded items and their SAP debt (each currency apart)."""
    cards = sorted({l.card_code for r in a.results if r.item_code for l in snap.so_lines
                    if l.item_code == r.item_code and l.qty > 0 and l.card_code in snap.ar})
    rows = []
    for c in cards:
        d = snap.ar[c]
        rows.append([f"{c} {d.get('name', '')}".strip(), d.get("max_days", 0), _money(d.get("overdue") or {}),
                     _money(d.get("total") or {})])
    return rows


def write(a: Analysis, snap: Snapshot, policy: Policy, *, show_cash: bool, history: list[str] | None = None,
          file_name: str = "", uploader: str = "") -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    wb = Workbook()
    t = engine.totals(a.results)

    # ---------------------------------------------------------------- Summary
    ws = wb.active
    ws.title = "Summary"
    ws["A1"] = "AIPRO — харид буюртмаси таҳлили"
    ws["A1"].font = Font(bold=True, size=14)
    counts = defaultdict(int)
    for r in a.results:
        counts[r.decision] += 1
    info = [
        ("Тасдиқ ҳолати", PENDING),
        ("Етказиб берувчи", a.supplier or "—"),
        ("SAP коди", ", ".join(a.supplier_codes) or "—"),
        ("Компания", a.company or "—"),
        ("Мўлжалланган етказиш санаси", a.target_date or "—"),
        ("Таҳлил санаси", a.today),
        ("Файл", file_name or "—"),
        ("Юборган", uploader or "—"),
        ("Валюта", "USD (SAP асосий валютаси); файлдаги нархлар ўз валютасида"),
        ("Сўралган: дона / USD", f"{t['requested_units']:,.2f} / {t['requested_spend_usd']:,.2f}"),
        ("Тавсия: дона / USD", f"{t['recommended_units']:,.2f} / {t['recommended_spend_usd']:,.2f}"),
        ("Ортиқча харид олди олинди (USD)", round(t["avoided_usd"], 2)),
        ("Қарорлар", ", ".join(f"{DECISION_UZ[d]}: {counts[d]}" for d in (BUY, ADJUST, WAIT, DO_NOT_ORDER, HOLD))),
        ("Қўшимча тавсия (буюртмага қўшилмаган)", len(a.additional)),
    ]
    for i, (k, v) in enumerate(info, start=3):
        ws.cell(row=i, column=1, value=k).font = Font(bold=True)
        cell = ws.cell(row=i, column=2, value=v)
        if isinstance(v, date):
            cell.number_format = DATE
    row = len(info) + 4
    ws.cell(row=row, column=1, value="Тасдиқ керак бўлганлар").font = Font(bold=True)
    needs = []
    if counts[HOLD]:
        needs.append(f"{counts[HOLD]} та қатор HOLD — етишмаган далил ёки тасдиқ (Sources_Exceptions)")
    if a.cash_breach:
        needs.append("Пул етмайди — молиялаштириш қарори керак")
    if a.cash_available_usd is None:
        needs.append("1С пул қолдиғи ўқилмади — пул текширилмади")
    needs.append("Аниқ товар, миқдор, етказиб берувчи, шартлар ва максимал сумма директор томонидан тасдиқланиши керак")
    for n in needs:
        row += 1
        ws.cell(row=row, column=1, value="•")
        ws.cell(row=row, column=2, value=n)
    row += 2
    ws.cell(row=row, column=1, value="Тақчиллик огоҳлантиришлари").font = Font(bold=True)
    for r in a.results:
        if r.plan and r.plan.shortfall_before_arrival > 0:
            row += 1
            ws.cell(row=row, column=1, value=r.item_code)
            ws.cell(row=row, column=2, value=f"{r.plan.shortage_date:%d.%m.%Y} дан {r.plan.shortfall_before_arrival:g} "
                                             f"дона етмайди, буюртма {r.plan.arrival:%d.%m.%Y} да келади — тезлаштириш, "
                                             "кўчириш ёки мижоз санасини келишиш")
    alts = [(r.item_code, "; ".join(r.evidence.get("alternatives", []))) for r in a.results
            if r.evidence.get("alternatives")]
    if alts:
        row += 2
        ws.cell(row=row, column=1, value="Бошқа етказиб берувчилар (арзонроқ ёки тезроқ)").font = Font(bold=True)
        for code, text in alts:
            row += 1
            ws.cell(row=row, column=1, value=code)
            ws.cell(row=row, column=2, value=text)
    if a.mix:
        row += 2
        ws.cell(row=row, column=1, value="Бутун буюртма бўйича тақсимот (тавсия, қўлланмаган)").font = Font(bold=True)
        row += 1
        base = a.mix.get("base_cost_usd")
        ws.cell(row=row, column=2, value=f"${a.mix['cost_usd']:,.0f}, кечикадиган қатор {a.mix['late']}" + (
            f" (ҳозиргиси ${base:,.0f}, кечикадиган {a.mix['base_late']})" if base is not None else ""))
        for card, codes in sorted(a.mix["split"].items()):
            row += 1
            ws.cell(row=row, column=1, value=f"{card} {snap.suppliers.get(card, '')}".strip())
            ws.cell(row=row, column=2, value=", ".join(codes))
    moves = before_buying(a, snap)
    if moves:
        row += 2
        ws.cell(row=row, column=1, value="Харид қилишдан олдин (мавжуд захира)").font = Font(bold=True)
        for code, text in moves:
            row += 1
            ws.cell(row=row, column=1, value=code)
            ws.cell(row=row, column=2, value=text)
    row += 2
    ws.cell(row=row, column=1, value="Асосий ўзгаришлар").font = Font(bold=True)
    changes = sorted((r for r in a.results if r.decision != BUY and r.requested_units),
                     key=lambda r: -abs(((r.requested_units or 0) - (r.qty or 0)) * (r.landed_unit_usd or 0)))[:10]
    for r in changes:
        row += 1
        ws.cell(row=row, column=1, value=r.item_code or r.line.code)
        ws.cell(row=row, column=2, value=f"{DECISION_UZ[r.decision]}: {r.requested_units:g} → "
                                         f"{'—' if r.qty is None else f'{r.qty:g}'} · {engine.REASONS.get(r.reason, r.reason)}")
    if show_cash:
        row += 2
        ws.cell(row=row, column=1, value="Сана бўйича керакли пул (USD)").font = Font(bold=True)
        by_day: dict[date, float] = defaultdict(float)
        for p in a.payments:
            by_day[p.day] += p.usd
        for d in sorted(by_day):
            row += 1
            ws.cell(row=row, column=1, value=d).number_format = DATE
            ws.cell(row=row, column=2, value=round(by_day[d], 2)).number_format = MONEY
    row += 2
    ws.cell(row=row, column=1, value="Ранглар").font = Font(bold=True)
    for d in (BUY, ADJUST, WAIT, DO_NOT_ORDER, HOLD):
        row += 1
        c = ws.cell(row=row, column=1, value=DECISION_UZ[d])
        c.fill = PatternFill("solid", fgColor=FILLS[d])
        ws.cell(row=row, column=2, value={BUY: "сўралгандек олинади", ADJUST: "миқдор ўзгартирилди",
                                          WAIT: "ҳозир керак эмас (0) — кўриб чиқиш санаси бор",
                                          DO_NOT_ORDER: "олинмайди (0) — сабаби бор",
                                          HOLD: "далил ёки тасдиқ етишмайди — миқдор бўш"}[d])
    ws.column_dimensions["A"].width = 38
    ws.column_dimensions["B"].width = 90

    # ---------------------------------------------------------------- Order_Review
    ws = wb.create_sheet("Order_Review")
    headers = ["Қатор №", "Line ID", "Файлдаги код", "SAP код", "Номи", "Сўралган (файл бирлигида)", "Бирлик",
               "Сўралган (SAP бирлигида)", "Тавсия миқдор", "Қарор", "Буюртма санаси", "Келиш санаси (ETA)",
               "Кўриб чиқиш санаси", "Етказиб берувчи", "Нарх (файлда)", "Валюта", "Нарх USD / бирлик",
               "Landed USD / бирлик", "Жами USD (landed)", "Маржа %", "Сабаб коди", "Сабаб", "Далиллар",
               "Ишонч %", "Мижоз / лойиҳа", "Incoterm", "Тўлов шарти"]
    rows = order_rows(a)
    _table(ws, headers, rows, widths=[7, 9, 16, 16, 34, 10, 8, 10, 10, 22, 11, 11, 11, 18, 10, 7, 11, 11, 13, 8, 20,
                                      45, 60, 8, 16, 10, 18],
           formats={11: DATE, 12: DATE, 13: DATE, 17: MONEY, 18: MONEY, 19: MONEY, 9: QTY, 8: QTY},
           fill_col=10, fill_of=[r.decision for r in a.results])
    total_row = len(rows) + 2
    ws.cell(row=total_row, column=18, value="ЖАМИ").font = Font(bold=True)
    cell = ws.cell(row=total_row, column=19, value=order_total(a))
    cell.font, cell.number_format = Font(bold=True), MONEY

    # ---------------------------------------------------------------- Additional_Items
    ws = wb.create_sheet("Additional_Items")
    rows = []
    for p in a.additional:
        item = snap.items[p.item_code]
        rows.append([p.item_code, item.name, p.abc, _r(p.rate, 4), _r(p.S), _r(p.F), _r(p.I), _r(p.SS),
                     _r(p.raw_need), engine.suggested_qty(p), p.shortage_date, p.arrival,
                     "Етказиб берувчининг бошқа товари: прогноз бўйича тақчиллик (буюртмага қўшилмаган)"])
    _table(ws, ["SAP код", "Номи", "ABC", "Кунлик сотув", "S (қолдиқ)", "F (мижоз)", "I (йўлда)", "SS", "Эҳтиёж",
                "Тавсия (MOQ / қадоқ)", "Тугаш санаси", "Келиш санаси", "Сабаб"], rows,
           widths=[16, 36, 6, 11, 10, 10, 10, 8, 10, 12, 12, 12, 60], formats={11: DATE, 12: DATE})

    # ---------------------------------------------------------------- Stock_Demand
    ws = wb.create_sheet("Stock_Demand")
    _table(ws, ["SAP код", "Номи", "ABC", "XYZ", "Муҳим", "Яроқли қолдиқ", "Кейинги буюртмаларга банд", "Носоз / брак",
                "Эскирган қиймат USD", "Ўлик қиймат USD", "F (мижоз, муддат ичида)", "U (қолган прогноз)",
                "SS (хавфсизлик)", "I (йўлда, муддат ичида)", "Йўлдаги товар саналари", "Ноаниқ йўлдаги",
                "Етказиш кунлари", "Етказиш манбаи", "Кунлик сотув", "Ҳафталик сотув", "Қопланиш кунлари",
                "Айланиш (йилига)", "Тугаш санаси", "Келгунча тақчиллик", "Эҳтиёж", "Охирги кирим",
                "Омборлар бўйича (яроқли)", "Кўчириш таклифи", "Тезлаштириш (очиқ PO)", "Ўрнини босувчи",
                "OMAI: яроқсиз", "OMAI белгилари", "Изоҳлар"],
           stock_rows(a, snap, policy), widths=[16, 34, 5, 5, 7] + [11] * 21 + [30, 36, 36, 30, 11, 24, 40],
           formats={9: MONEY, 10: MONEY, 23: DATE, 26: DATE})

    # ---------------------------------------------------------------- Cash_Risk
    ws = wb.create_sheet("Cash_Risk")
    row = 1
    if show_cash:
        ws.cell(row=1, column=1, value="Пул ҳолати (USD)").font = Font(bold=True)
        cash = [
            ("1С пул қолдиғи (сўм)", NA if snap.cash_uzs is None else round(snap.cash_uzs, 0)),
            ("Захира (сўм, сиёсат)", policy.get("cash_reserve_uzs")),
            ("Ишлатиш мумкин (USD)", _r(a.cash_available_usd)),
            ("Курс", f"1 USD = {1 / float(policy.get('fx_usd').get('UZS')):,.0f} сўм"),
            ("Пул чегараси бузилди", "ҳа" if a.cash_breach else "йўқ"),
            ("Пул учун қисқартирилди (USD)", round(a.cash_cut_usd, 2)),
            ("Етказиб берувчиларга тўланадиган (SAP, муддат ичида, USD)",
             round(sum(x for d, x in snap.ap_due if a.results and d <= max(
                 [r.plan.horizon_end for r in a.results if r.plan] or [a.today])), 2)),
        ]
        for i, (k, v) in enumerate(cash, start=2):
            ws.cell(row=i, column=1, value=k)
            ws.cell(row=i, column=2, value=v)
        row = len(cash) + 4
        ws.cell(row=row, column=1, value="Тўлов жадвали").font = Font(bold=True)
        running = 0.0
        pay_rows = []
        for p in sorted(a.payments, key=lambda p: (p.day, p.line_row or 0, p.what)):
            running += p.usd
            headroom = None if a.cash_available_usd is None else a.cash_available_usd - running - sum(
                x for d, x in snap.ap_due if d <= p.day)
            pay_rows.append([p.day, p.what, p.line_row, round(p.usd, 2), round(running, 2), _r(headroom)])
        row = _table(ws, ["Сана", "Тўлов", "Қатор №", "USD", "Жами (сават)", "Қолган пул (SAP тўловлари билан)"],
                     pay_rows, start_row=row + 1, formats={1: DATE, 4: MONEY, 5: MONEY, 6: MONEY})
        row += 1
        ws.cell(row=row, column=1, value="Етказиб берувчилар: муддати ўтган тўловлар (SAP, USD)").font = Font(bold=True)
        ws.cell(row=row, column=2, value=round(snap.ap_overdue_usd, 2))
        for card in a.supplier_codes:
            if snap.ap_overdue_by.get(card):
                row += 1
                ws.cell(row=row, column=1, value=f"⚠️ Шу етказиб берувчига муддати ўтган қарз ({card}, USD)")
                ws.cell(row=row, column=2, value=snap.ap_overdue_by[card])
        credit = policy.get("supplier_credit_usd")
        if credit:
            row += 1
            ws.cell(row=row, column=1, value="Етказиб берувчи кредити (сиёсат, USD)")
            ws.cell(row=row, column=2, value="; ".join(f"{k}: {v:,.0f}" for k, v in sorted(credit.items())))
        if snap.onec_balances:
            labels = {"receivables": "1С: мижозлар қарзи (сўм)", "advances_received": "1С: олинган аванслар (сўм)",
                      "payables": "1С: етказиб берувчиларга қарз (сўм)",
                      "advances_paid": "1С: берилган аванслар (сўм)"}
            for key, label in labels.items():
                if key in snap.onec_balances:
                    row += 1
                    ws.cell(row=row, column=1, value=label)
                    ws.cell(row=row, column=2, value=round(snap.onec_balances[key], 0))
        debt = debt_rows(a, snap, policy)
        row += 2
        ws.cell(row=row, column=1, value="Мижозлар қарзи (SAP) — буюртмаси бор мижозлар; пул деб ҳисобланмайди"
                ).font = Font(bold=True)
        row = _table(ws, ["Мижоз", "Энг узоқ муддати ўтган (кун)", "Муддати ўтган", "Жами қарз"], debt,
                     start_row=row + 1)
        row += 1
        ws.cell(row=row, column=1, value="Мижоз аванслари (тасдиқланган)").font = Font(bold=True)
        used = sorted({r.line.ref for r in a.results if r.line.ref})
        for ref in used:
            row += 1
            ws.cell(row=row, column=1, value=ref)
            ws.cell(row=row, column=2, value=_r(snap.deposits.get(ref)) if ref in snap.deposits else "тасдиқланмаган")
        row += 2
    else:
        ws.cell(row=1, column=1, value="Пул, аванс ва қарз маълумоти фақат директор ва молия учун — бу нусхада йўқ.")
        row = 3
    logistics = logistics_rows(a, snap, policy)
    if logistics:
        ws.cell(row=row, column=1, value="Логистика танлови (фрахт файли)").font = Font(bold=True)
        row = _table(ws, ["Етказиб берувчи", "Транспорт", "Йўналиш", "Транзит кун", "Келиши мумкин", "Харажат",
                          "Амал қилади", "Мижоз санаси", "Энг кеч", "Ишлаб чиқариш + расмийлаштириш"], logistics,
                     start_row=row + 1, formats={5: DATE, 9: DATE})
        row += 1
    ws.cell(row=row, column=1, value="Сценарийлар").font = Font(bold=True)
    sc_headers = ["Сценарий", "Тавсия дона", "Тавсия USD", "HOLD", "Тақчиллик"] + (
        ["Пул етмайди", "Қисқартирилди USD"] if show_cash else [])
    names = {"base": "асосий", "low_demand": "талаб пасаяди", "disruption": "кечикиш + курс + кредит йўқ",
             "pipeline": "CRM эҳтимолий буюртмалари қўшилса"}
    sc_rows = [[names.get(s["scenario"], s["scenario"]), s["recommended_units"], s["recommended_spend_usd"], s["holds"],
                s["shortages"]] + (["ҳа" if s["cash_breach"] else "йўқ", s["cash_cut_usd"]] if show_cash else [])
               for s in a.scenarios]
    row = _table(ws, sc_headers, sc_rows, start_row=row + 1)
    points = engine.swot(a, snap, policy)
    if points:
        row += 1
        ws.cell(row=row, column=1, value="SWOT (ҳар бири далил билан)").font = Font(bold=True)
        _table(ws, ["", "Нима", "Далил / нимани ўзгартиради"], [list(p) for p in points], start_row=row + 1)
    ws.column_dimensions["A"].width = 48
    for col in "BCDEFG":
        ws.column_dimensions[col].width = 18

    # ---------------------------------------------------------------- Sources_Exceptions
    ws = wb.create_sheet("Sources_Exceptions")
    limits = policy.get("max_age_hours")
    src_rows = []
    for name, s in sorted(snap.sources.items()):
        age = None if s.captured_at is None else round((snap.taken_at - s.captured_at).total_seconds() / 3600, 1)
        ok = age is not None and (limits.get(name) is None or age <= float(limits[name])) and s.complete
        src_rows.append([name, s.captured_at.strftime("%d.%m.%Y %H:%M") if s.captured_at else "йўқ", s.rows,
                         "ҳа" if s.complete else "йўқ", "ҳа" if name in policy.get("critical_sources") else "",
                         NA if age is None else age, limits.get(name, NA),
                         "МАЪЛУМОТ ЙЎҚ" if s.captured_at is None else "ОК" if ok else "ЭСКИРГАН"])
    row = _table(ws, ["Манба", "Олинган вақт", "Қаторлар", "Тўлиқ", "Асосий", "Ёши (соат)", "Максимал ёш (соат)",
                      "Ҳолат"], src_rows, widths=[26, 18, 10, 8, 8, 10, 12, 60, 60])
    sections: list[tuple[str, list[str]]] = [
        ("Хатолар ва HOLD сабаблари", [f"Қатор {r.line.row_no} ({r.line.code}): {r.reason} — "
                                       f"{engine.REASONS.get(r.reason, r.reason)}" for r in a.results
                                       if r.decision == HOLD]),
        ("Истиснолар", a.exceptions),
        ("Фаразлар", a.assumptions),
        ("Ҳисоб параметрлари (сиёсат)", [f"{k} = {policy.get(k)}" for k in (
            "service_level", "critical_service_level", "review_days", "default_lead_days", "overdue_po_grace_days",
            "max_coverage_days", "excess_coverage_days", "landed_cost_pct", "vat_pct", "min_margin_pct",
            "default_payment_terms", "project_advance_required")]),
        ("Версиялар", [f"snapshot = {a.snapshot_id}", f"policy = v{a.policy_version}", f"code = {a.code_version}",
                       f"fingerprint = {engine.fingerprint(a)}"]),
        ("Тасдиқ ва ўзгартириш тарихи", history or [PENDING]),
    ]
    for title, items in sections:
        row += 2
        ws.cell(row=row, column=1, value=title).font = Font(bold=True)
        for text in items or ["—"]:
            row += 1
            ws.cell(row=row, column=1, value=text)

    buf = io.BytesIO()
    as_text(wb).save(buf)
    return buf.getvalue()


def file_name(a: Analysis) -> str:
    supplier = "".join(ch for ch in (a.supplier or "order") if ch.isalnum() or ch in "-_")[:30] or "order"
    return f"AIPRO_{supplier}_{a.today:%Y-%m-%d}.xlsx"
