"""Business results (spec «Measure business results») — the Director's /natija, and optionally every Monday.

Forecast error and bias against a baseline; in-stock rate and items out of stock; aged and dead stock value; days of
cover; gross margin return on inventory; landed-cost variance; supplier on-time; cash forecast error; override rate;
analysis time. Each figure says where it comes from; a figure without its data is «N/A» with the reason, never a
guess. The guard the spec asks for — «don't reduce stock so far that service worsens» — is the in-stock rate shown
next to days of cover and dead stock.

``compute`` is pure (tested offline); ``report`` reads the data and builds the text and the workbook.
"""

from __future__ import annotations

import io
import statistics
import uuid
from datetime import date, timedelta
from typing import Any

NA = "N/A"


def _pct(v: float | None) -> str:
    return NA if v is None else f"{v:.0%}"


def compute(snap: Any, pol: Any, *, forecasts: list[dict[str, Any]], actual: dict[str, float],
            backtest: dict[tuple[str, str], float], history30: list[tuple[date, str, float]],
            approvals: list[dict[str, Any]], receipts: list[dict[str, Any]],
            runs: list[dict[str, Any]], cash_connected: bool) -> list[tuple[str, str, str]]:
    """(measure, value, source / note) rows."""
    from aipro import demand
    from aipro.excel_out import _aged

    rows: list[tuple[str, str, str]] = []
    # 1. Forecast error and bias (forecasts made 28 days ago vs what sold since), and the backtest baseline.
    pairs = [(float(f["forecast_qty"]), actual.get(f["item_code"], 0.0)) for f in forecasts]
    sold = sum(a for _f, a in pairs)
    if pairs and sold > 0:
        wape = sum(abs(f - a) for f, a in pairs) / sold
        bias = sum(f - a for f, a in pairs) / sold
        rows.append(("Прогноз хатоси (WAPE, 28 кун)", _pct(wape), f"{len(pairs)} товар, 28 кун олдинги прогноз"))
        rows.append(("Прогноз силжиши (bias)", f"{bias:+.0%}", "+ = ортиқча, − = кам прогноз"))
    else:
        rows.append(("Прогноз хатоси (WAPE, 28 кун)", NA, "28 кун олдин ёзилган прогноз ҳали йўқ"))
    base, cur = backtest.get(("ma28", "all")), backtest.get(("current", "all"))
    rows.append(("Бэктест: жорий усул / оддий ўртача (28 кун)", f"{_pct(cur)} / {_pct(base)}",
                 "охирги якшанба синови" if cur is not None else "тарих етарли эмас"))

    # 2. In stock (the service guard).
    selling = {c for c, i in snap.items.items() if i.sold_90d > 0}
    days = {(d, c) for d, c, q in history30 if q > 0 and c in selling}
    known_days = {d for d, _c, _q in history30}
    if selling and known_days:
        rate = len(days) / (len(selling) * len(known_days))
        rows.append(("Омборда бор кунлар улуши (сотиладиган товарлар, 30 кун)", _pct(rate), "stock_history"))
    else:
        rows.append(("Омборда бор кунлар улуши (сотиладиган товарлар, 30 кун)", NA, "омбор тарихи йўқ"))
    out_now = sum(1 for c in selling if snap.items[c].on_hand - snap.items[c].omai_unusable <= 0)
    rows.append(("Ҳозир тугаган сотиладиган товарлар", f"{out_now} / {len(selling)}", "SAP қолдиғи"))

    # 3–5. Aged / dead value, days of cover, GMROI.
    aged = dead = stock_cost = margin = 0.0
    covers = []
    for item in snap.items.values():
        a, d = _aged(item, snap, pol)
        aged, dead = aged + a, dead + d
        cost = item.on_hand * (item.avg_price or 0)
        stock_cost += cost
        margin += item.sales_value_90d - item.sold_90d * (item.avg_price or 0)
        r = demand.daily_rate(item, pol).rate
        if r > 0:
            covers.append(item.on_hand / r)
    rows.append(("Эскирган захира қиймати (USD)", f"{aged:,.0f}", f"{pol.get('aged_days')} кундан эски кирим"))
    rows.append(("Ўлик захира қиймати (USD)", f"{dead:,.0f}", f"{pol.get('dead_days')} кун, 90 кун сотув йўқ"))
    rows.append(("Қопланиш кунлари (медиана)", f"{statistics.median(covers):,.0f}" if covers else NA,
                 "сотиладиган товарлар"))
    rows.append(("GMROI (йиллик)", f"{margin * 365 / 90 / stock_cost:.2f}" if stock_cost > 0 else NA,
                 "90 кун ялпи фойда × 365/90 ÷ захира таннархи"))

    # 6–7. Landed-cost variance and supplier on-time, on approved lines.
    variances, on_time, checked = [], 0, 0
    last_receipt = {(r["item_code"], r["card_code"]): r["last"] for r in receipts if r.get("last")}
    for ap in approvals:
        approved_on = ap["approved_at"].date() if hasattr(ap["approved_at"], "date") else ap["approved_at"]
        for line in ap["lines"]:
            item = snap.items.get(line.get("item_code"))
            price = line.get("unit_price_usd")
            if item and price and item.last_price and item.last_price_date and item.last_price_date >= approved_on:
                variances.append((item.last_price - price) / price)
            for card in ap.get("supplier_codes") or []:
                got = last_receipt.get((line.get("item_code"), card))
                eta = line.get("eta")
                if got and got >= approved_on and eta:
                    checked += 1
                    on_time += got <= date.fromisoformat(str(eta)[:10])
    rows.append(("Landed нарх фарқи (SAP охирги харид − тасдиқланган)",
                 f"{statistics.fmean(variances):+.1%}" if variances else NA,
                 f"{len(variances)} қатор" if variances else "тасдиқланган харид ҳали келмаган"))
    rows.append(("Етказиб берувчилар ўз вақтида", f"{on_time / checked:.0%}" if checked else NA,
                 f"{checked} қатор (кирим ≤ ETA)" if checked else "тасдиқланган харид ҳали келмаган"))

    # 8. Cash forecast error — needs 1C.
    rows.append(("Пул прогнози хатоси", NA, "1С уланмаган" if not cash_connected else "ҳали ўлчанмаган"))

    # 9–10. Overrides and analysis time.
    decided = [r for r in runs if r["status"] in ("approved", "rejected")]
    rejected = sum(1 for r in decided if r["status"] == "rejected")
    rows.append(("Директор рад этган таҳлиллар", f"{rejected} / {len(decided)}" if decided else NA, "90 кун"))
    mins = [(r["analysed_at"] - r["created_at"]).total_seconds() / 60 for r in runs
            if r.get("analysed_at") and r.get("created_at")]
    rows.append(("Таҳлил вақти (медиана, дақиқа)", f"{statistics.median(mins):.1f}" if mins else NA,
                 "файл юборилгандан натижагача"))
    return rows


def text(rows: list[tuple[str, str, str]]) -> str:
    from aipro.telegram import escape

    return "📊 <b>AIPRO натижалари</b>\n" + "\n".join(f"• {escape(k)}: <b>{escape(v)}</b>" for k, v, _n in rows)


def workbook(rows: list[tuple[str, str, str]], backtest_rows: list[dict[str, Any]]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font

    from aipro.excel import as_text

    wb = Workbook()
    ws = wb.active
    ws.title = "Natija"
    ws.append(["Кўрсаткич", "Қиймат", "Манба / изоҳ"])
    for r in rows:
        ws.append(list(r))
    ws2 = wb.create_sheet("Backtest")
    ws2.append(["Сана", "Усул", "Гуруҳ", "Синов ойналари", "WAPE", "Bias", "MAE"])
    for b in backtest_rows:
        ws2.append([b["run_on"], b["method"], b["segment"], b["n"], b["wape"], b["bias"], b["mae"]])
    for sheet in (ws, ws2):
        for c in sheet[1]:
            c.font = Font(bold=True)
        sheet.freeze_panes = "A2"
    ws.column_dimensions["A"].width = 50
    ws.column_dimensions["B"].width = 18
    ws.column_dimensions["C"].width = 50
    buf = io.BytesIO()
    as_text(wb).save(buf)
    return buf.getvalue()


async def report(run_id: uuid.UUID | None) -> tuple[str, bytes]:
    from aipro import mgmg, policy, snapshot
    from aipro.config import settings
    from aipro.db import fetch_all
    from aipro.timeutil import today_local

    today = today_local()
    snap = await snapshot.load(run_id, with_cash=False)
    pol = await policy.load()
    made = await fetch_all("SELECT max(made_on) AS d FROM aipro_forecasts WHERE made_on <= %s",
                           (today - timedelta(days=28),))
    made_on = made[0]["d"] if made and made[0]["d"] else None
    forecasts = (await fetch_all("SELECT item_code, forecast_qty FROM aipro_forecasts WHERE made_on = %s",
                                 (made_on,))) if made_on else []
    actual: dict[str, float] = {}
    if made_on:
        for r in await fetch_all("""SELECT item_code, sum(qty) AS q FROM aipro_sales_daily
                                    WHERE day >= %s AND day < %s GROUP BY item_code""",
                                 (made_on, made_on + timedelta(days=28))):
            actual[r["item_code"]] = float(r["q"] or 0)
    bt_rows = await fetch_all("SELECT * FROM aipro_backtests WHERE run_on = (SELECT max(run_on) FROM aipro_backtests) "
                              "ORDER BY segment, method")
    backtest = {(b["method"], b["segment"]): float(b["wape"]) for b in bt_rows if b["wape"] is not None}
    try:
        hist = [(h["day"], h["item_code"], float(h["on_hand"] or 0))
                for h in await mgmg.stock_history(today - timedelta(days=30), today)]
        receipts = await mgmg.receipts()
    except Exception:  # noqa: BLE001 — shown as N/A
        hist, receipts = [], []
    approvals = await fetch_all(
        """SELECT a.approved_at, a.lines, r.supplier_codes, r.results FROM aipro_approvals a
           JOIN aipro_runs r ON r.id = a.run_id WHERE a.status = 'valid' AND a.approved_at > now() - interval '180 days'""")
    for ap in approvals:  # the ETA of each approved line from the run's results
        eta = {str(x.get("item_code")): x.get("eta") for x in (ap.get("results") or [])}
        ap["lines"] = [dict(l, eta=eta.get(str(l.get("item_code")))) for l in (ap["lines"] or [])]
    runs = await fetch_all("""SELECT status, created_at, analysed_at FROM aipro_runs
                              WHERE created_at > now() - interval '90 days'""")
    rows = compute(snap, pol, forecasts=forecasts, actual=actual, backtest=backtest, history30=hist,
                   approvals=approvals, receipts=receipts, runs=runs, cash_connected=settings.onec_configured)
    return text(rows), workbook(rows, bt_rows)
