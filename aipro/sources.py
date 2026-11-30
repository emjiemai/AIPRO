"""Data AIPRO has no live connection for, from approved files (spec: «Read approved supplier files, email or portal
exports … Use dated exports where approved APIs are unavailable»). The Director (or an upload role) sends an .xlsx
with the caption ``/manba``; AIPRO recognises the kind by its column names, checks it, shows a summary and saves it on
✅. Nothing is used before ✅.

  quotes     supplier offers: supplier (CardCode), code (SAP or supplier code), price, currency, MOQ, pack, lead days,
             valid until, Incoterm, payment terms → other suppliers' cheaper / faster offers next to each line
  freight    route options: supplier (or *), mode (air / road / sea / rail), route, cost % of price or $ per unit,
             transit days, valid until → «Логистика танлови» on Cash_Risk, late against customer dates flagged
  fx         exchange rates: currency, USD per unit, date → used instead of policy rates while fresh
  pipeline   CRM deals not yet orders: customer, code, quantity, probability, expected date → a separate weighted
             scenario only (spec: «Pipeline is a separate weighted scenario»; never added to demand)

Quotes and freight past their «valid until» (or older than policy ``quote_max_age_days`` without one) are never used.
A new pipeline file replaces the old one; quotes, freight and rates add up (newest wins).
"""

from __future__ import annotations

import io
import json
import uuid
from datetime import date, datetime
from typing import Any

KINDS_UZ = {"quotes": "Етказиб берувчи таклифлари", "freight": "Логистика / фрахт", "fx": "Валюта курслари",
            "pipeline": "CRM — эҳтимолий буюртмалар", "promotions": "Акциялар"}
HEADERS: dict[str, tuple[str, ...]] = {
    "supplier": ("supplier", "cardcode", "card code", "vendor", "поставщик", "етказиб берувчи", "yetkazib beruvchi"),
    "code": ("sku", "item code", "code", "артикул", "код", "sap code", "supplier code", "товар коди", "part number"),
    "price": ("price", "unit price", "цена", "нарх", "narx"),
    "currency": ("currency", "валюта", "valyuta", "cur"),
    "moq": ("moq", "min order", "минимальный заказ", "минимал буюртма"),
    "pack": ("pack", "pack size", "упаковка", "қадоқ"),
    "lead_days": ("lead days", "lead time", "lead time days", "срок поставки дней", "етказиш муддати", "кун етказиш"),
    "valid_until": ("valid until", "valid to", "действует до", "амал қилади", "validity"),
    "incoterm": ("incoterm", "incoterms", "базис"),
    "terms": ("payment terms", "terms", "условия оплаты", "тўлов шарти"),
    "mode": ("mode", "transport", "транспорт", "вид транспорта", "транспорт тури"),
    "route": ("route", "маршрут", "йўналиш"),
    "pct": ("freight %", "cost %", "pct", "фрахт %", "харажат %"),
    "per_unit": ("usd per unit", "per unit", "за единицу", "дона учун"),
    "transit_days": ("transit days", "transit", "транзит", "йўлда кун"),
    "rate": ("usd rate", "rate", "курс", "usd per unit rate"),
    "date": ("date", "дата", "сана"),
    "customer": ("customer", "client", "клиент", "заказчик", "мижоз"),
    "qty": ("qty", "quantity", "количество", "миқдор"),
    "probability": ("probability", "вероятность", "эҳтимол", "prob"),
    "start": ("start", "start date", "from", "начало", "бошланиши", "бошланиш санаси"),
    "end": ("end", "end date", "to", "окончание", "конец", "тугаши", "тугаш санаси"),
    "uplift": ("uplift", "factor", "рост", "коэффициент", "ўсиш"),
    "expected_date": ("expected date", "close date", "ожидаемая дата", "кутилган сана"),
}
KIND_COLUMNS = {"promotions": ("code", "start", "end"), "pipeline": ("customer", "code", "qty", "probability"), "fx": ("currency", "rate"),
                "freight": ("mode", "transit_days"), "quotes": ("supplier", "code", "price")}
MODES = {"air": "air", "авиа": "air", "самолёт": "air", "road": "road", "truck": "road", "авто": "road",
         "машина": "road", "sea": "sea", "море": "sea", "денгиз": "sea", "rail": "rail", "жд": "rail",
         "поезд": "rail", "темир йўл": "rail"}


class SourceFileError(ValueError):
    """The text is what the person is told (Uzbek Cyrillic)."""


def is_source_caption(caption: str) -> bool:
    return (caption or "").strip().lower().split("@")[0].startswith("/manba")


def _columns(cells: list[Any]) -> dict[str, int]:
    from aipro.excel_in import norm_header

    found: dict[str, int] = {}
    for i, cell in enumerate(cells):
        h = norm_header(cell)
        for key, names in HEADERS.items():
            if key not in found and h and h in {norm_header(n) for n in names}:
                found[key] = i
    return found


def read(content: bytes, file_name: str) -> tuple[str, list[dict[str, Any]], list[str]]:
    """(kind, rows, warnings) from the first sheet that has one kind's columns. SourceFileError otherwise. Pure."""
    from openpyxl import load_workbook

    from aipro import excel_in
    from aipro.mapping import norm_code

    try:
        excel_in.check_file(content, file_name or "data.xlsx")
        wb = load_workbook(io.BytesIO(content), data_only=True, read_only=True)
    except excel_in.OrderFileError as exc:
        raise SourceFileError(exc.text) from exc
    except Exception as exc:  # noqa: BLE001
        raise SourceFileError("Excel файлни ўқиб бўлмади") from exc
    for ws in wb.worksheets[:5]:
        rows = list(ws.iter_rows(values_only=True))
        for h_idx, header in enumerate(rows[:30]):
            cols = _columns(list(header))
            kind = next((k for k, need in KIND_COLUMNS.items() if all(n in cols for n in need)), None)
            if kind is None:
                continue
            out, warnings = [], []
            for n, raw in enumerate(rows[h_idx + 1:h_idx + 2001], start=h_idx + 2):
                def get(key: str) -> Any:
                    i = cols.get(key)
                    return raw[i] if i is not None and i < len(raw) else None
                if all(v in (None, "") for v in raw):
                    continue
                try:
                    out.append(_row(kind, get, norm_code))
                except SourceFileError as exc:
                    warnings.append(f"{n}-қатор: {exc}")
            if not out:
                raise SourceFileError("Фойдаланса бўладиган қатор топилмади" + (": " + warnings[0] if warnings else ""))
            return kind, out, warnings
    raise SourceFileError("Устунлар танилмади. Таклиф: supplier, code, price; фрахт: mode, transit days; курс: "
                          "currency, rate; CRM: customer, code, qty, probability")


def _date(v: Any) -> date | None:
    from aipro.excel_in import parse_date

    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return parse_date(v) if v not in (None, "") else None


def _num(v: Any, what: str, required: bool = True) -> float | None:
    from aipro.excel_in import parse_number

    n = parse_number(v) if v not in (None, "") else None
    if n is None and required:
        raise SourceFileError(f"{what} сон эмас")
    return n


def _row(kind: str, get: Any, norm_code: Any) -> dict[str, Any]:
    from aipro.excel_in import norm_currency

    if kind == "quotes":
        code = norm_code(str(get("code") or ""))
        if not code or not str(get("supplier") or "").strip():
            raise SourceFileError("етказиб берувчи ва код керак")
        price = _num(get("price"), "нарх")
        if price <= 0:
            raise SourceFileError("нарх мусбат бўлсин")
        return {"supplier": str(get("supplier")).strip(), "code": code, "price": price,
                "currency": norm_currency(get("currency")) or "USD", "moq": _num(get("moq"), "MOQ", False),
                "pack": _num(get("pack"), "қадоқ", False), "lead_days": _num(get("lead_days"), "муддат", False),
                "valid_until": _iso(_date(get("valid_until"))), "incoterm": str(get("incoterm") or "").strip(),
                "terms": str(get("terms") or "").strip()}
    if kind == "freight":
        mode = MODES.get(str(get("mode") or "").strip().lower())
        if mode is None:
            raise SourceFileError("транспорт тури: air / road / sea / rail")
        pct, per_unit = _num(get("pct"), "%", False), _num(get("per_unit"), "$/дона", False)
        if pct is None and per_unit is None:
            raise SourceFileError("харажат % ёки $ / дона керак")
        return {"supplier": str(get("supplier") or "*").strip() or "*", "mode": mode,
                "route": str(get("route") or "").strip(), "pct": pct if pct is None or pct < 1 else pct / 100,
                "per_unit": per_unit, "transit_days": int(_num(get("transit_days"), "транзит кунлари")),
                "valid_until": _iso(_date(get("valid_until")))}
    if kind == "fx":
        cur = norm_currency(get("currency"))
        rate = _num(get("rate"), "курс")
        if not cur or rate <= 0:
            raise SourceFileError("валюта ва мусбат курс керак")
        when = _date(get("date"))
        if when is None:
            raise SourceFileError("курс санаси керак")
        return {"currency": cur, "usd_rate": rate if cur != "UZS" or rate < 1 else 1 / rate, "rate_date": _iso(when)}
    if kind == "promotions":
        code, start, end = norm_code(str(get("code") or "")), _date(get("start")), _date(get("end"))
        uplift = _num(get("uplift"), "ўсиш", False)
        if not code or start is None or end is None or end < start or (end - start).days > 366:
            raise SourceFileError("код, бошланиш ва тугаш санаси керак (тугаш кейин)")
        if uplift is not None and not 0.1 <= uplift <= 20:
            raise SourceFileError("ўсиш 0.1 дан 20 гача коэффициент бўлсин (масалан 1.5)")
        return {"code": code, "start": _iso(start), "end": _iso(end), "uplift": uplift or 1.0}
    prob = _num(get("probability"), "эҳтимол")
    prob = prob / 100 if prob > 1 else prob
    if not 0 < prob <= 1:
        raise SourceFileError("эҳтимол 0–100 % бўлсин")
    qty = _num(get("qty"), "миқдор")
    return {"customer": str(get("customer") or "").strip(), "code": norm_code(str(get("code") or "")),
            "qty": qty, "probability": round(prob, 4), "expected_date": _iso(_date(get("expected_date")))}


def _iso(d: date | None) -> str | None:
    return d.isoformat() if d else None


def usable(rows: list[dict[str, Any]], today: date, max_age_days: int) -> list[dict[str, Any]]:
    """Quotes / freight still valid: «valid until» not passed, or (without one) uploaded within ``max_age_days``."""
    out = []
    for r in rows:
        until = r.get("valid_until")
        until = date.fromisoformat(str(until)[:10]) if until else None
        uploaded = r.get("uploaded_on")
        uploaded = date.fromisoformat(str(uploaded)[:10]) if uploaded else today
        if (until is not None and until >= today) or (until is None and (today - uploaded).days <= max_age_days):
            out.append(r)
    return out


def summary(kind: str, rows: list[dict[str, Any]], warnings: list[str]) -> str:
    from aipro.telegram import escape

    lines = [f"📥 <b>{KINDS_UZ[kind]}</b>: {len(rows)} та қатор"]
    if kind == "quotes":
        lines.append("Етказиб берувчилар: " + escape(", ".join(sorted({r["supplier"] for r in rows}))[:300]))
    if kind == "fx":
        lines.append(escape("; ".join(f"{r['currency']} {r['usd_rate']:g} ({r['rate_date']})" for r in rows[:10])))
    if kind == "pipeline":
        lines.append("Эски CRM рўйхати янгисига алмаштирилади (фақат алоҳида сценарийда ишлатилади).")
    if kind == "promotions":
        lines.append("Эски акция рўйхати янгисига алмаштирилади.")
    if warnings:
        lines.append(f"⚠️ {len(warnings)} та қатор ўтказиб юборилди: " + escape("; ".join(warnings[:5])))
    return "\n".join(lines) + "\nСақлансинми?"


# ------------------------------------------------------------------------------------------------ database / bot

async def take(chat: int, document: dict[str, Any], run_id: uuid.UUID) -> str:
    from aipro.db import fetch_one
    from aipro.telegram import TelegramBot, escape

    async with TelegramBot() as bot:
        try:
            content = await bot.download_file(document.get("file_id", ""), max_bytes=5_000_000)
            kind, rows, warnings = read(content, document.get("file_name") or "")
        except SourceFileError as exc:
            await bot.send_message(f"❗ {escape(str(exc))}", str(chat))
            return "aipro_source_refused"
        except Exception:  # noqa: BLE001
            await bot.send_message("❗ Файлни олиб бўлмади. Қайта юборинг.", str(chat))
            return "aipro_source_failed"
        row = await fetch_one("""INSERT INTO aipro_source_drafts (kind, rows, created_by) VALUES (%s, %s::jsonb, %s)
                                 RETURNING id""", (kind, json.dumps(rows, ensure_ascii=False), chat))
        keyboard = {"inline_keyboard": [[{"text": "✅ Сақлаш", "callback_data": f"aiq:sy:{row['id']}"},
                                         {"text": "❌ Бекор", "callback_data": f"aiq:sn:{row['id']}"}]]}
        await bot.send_message(summary(kind, rows, warnings), str(chat), reply_markup=keyboard)
    return f"aipro_source_{kind}_checked"


async def decide(draft_id: str, accept: bool, who: int, director: bool = True) -> str:
    from aipro.db import fetch_one, transaction

    try:
        uuid.UUID(draft_id)
    except ValueError:
        return "missing"
    d = await fetch_one("SELECT * FROM aipro_source_drafts WHERE id = %s", (draft_id,))
    if d is None or d["status"] != "pending":
        return "closed"
    if not director and int(d["created_by"]) != who:
        return "not_yours"  # an allowed person saves only the file they sent
    rows = d["rows"] if isinstance(d["rows"], list) else json.loads(d["rows"])
    by = f"telegram:{who}"
    async with transaction() as cur:
        if accept and d["kind"] == "quotes":
            await cur.executemany(
                """INSERT INTO aipro_quotes (supplier, code, price, currency, moq, pack, lead_days, valid_until, incoterm,
                                             terms, uploaded_by) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                [(r["supplier"], r["code"], r["price"], r["currency"], r["moq"], r["pack"], r["lead_days"],
                  r["valid_until"], r["incoterm"], r["terms"], by) for r in rows])
        elif accept and d["kind"] == "freight":
            await cur.executemany(
                """INSERT INTO aipro_freight (supplier, mode, route, pct, per_unit, transit_days, valid_until, uploaded_by)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                [(r["supplier"], r["mode"], r["route"], r["pct"], r["per_unit"], r["transit_days"], r["valid_until"], by)
                 for r in rows])
        elif accept and d["kind"] == "fx":
            await cur.executemany(
                """INSERT INTO aipro_fx (currency, usd_rate, rate_date, uploaded_by) VALUES (%s,%s,%s,%s)
                   ON CONFLICT (currency, rate_date) DO UPDATE SET usd_rate = EXCLUDED.usd_rate,
                   uploaded_by = EXCLUDED.uploaded_by""",
                [(r["currency"], r["usd_rate"], r["rate_date"], by) for r in rows])
        elif accept and d["kind"] == "pipeline":
            await cur.execute("DELETE FROM aipro_pipeline")
            await cur.executemany(
                """INSERT INTO aipro_pipeline (customer, code, qty, probability, expected_date, uploaded_by)
                   VALUES (%s,%s,%s,%s,%s,%s)""",
                [(r["customer"], r["code"], r["qty"], r["probability"], r["expected_date"], by) for r in rows])
        elif accept and d["kind"] == "promotions":
            await cur.execute("DELETE FROM aipro_promotions")
            await cur.executemany("INSERT INTO aipro_promotions (code, start_on, end_on, uplift, uploaded_by) "
                                  "VALUES (%s,%s,%s,%s,%s)",
                                  [(r["code"], r["start"], r["end"], r["uplift"], by) for r in rows])
        await cur.execute("UPDATE aipro_source_drafts SET status = %s WHERE id = %s",
                          ("saved" if accept else "cancelled", draft_id))
    return "saved" if accept else "cancelled"


async def load(today: date, pol: Any, sku_map: dict[tuple[str, str], tuple[str, float]],
               item_codes: set[str]) -> dict[str, Any]:
    """What the snapshot takes: fresh rates, valid quotes (resolved to SAP items), valid freight, the pipeline."""
    from datetime import timedelta

    from aipro.db import fetch_all
    from aipro.mapping import norm_code

    fx = {}
    for r in await fetch_all("""SELECT DISTINCT ON (currency) currency, usd_rate, rate_date FROM aipro_fx
                                WHERE rate_date >= %s ORDER BY currency, rate_date DESC""",
                             (today - timedelta(days=int(pol.get("fx_max_age_days"))),)):
        fx[r["currency"]] = [float(r["usd_rate"]), r["rate_date"].isoformat()]
    age = int(pol.get("quote_max_age_days"))
    norm_items = {norm_code(c): c for c in item_codes}
    quotes = []
    for r in usable([dict(q, uploaded_on=q["uploaded_at"].date().isoformat()) for q in await fetch_all(
            "SELECT * FROM aipro_quotes WHERE uploaded_at > now() - interval '400 days'")], today, age):
        code = norm_code(r["code"])
        item = norm_items[code] if code in norm_items else (sku_map.get((r["supplier"], code)) or sku_map.get(("*", code))
                                                or (None, 1.0))[0]
        if item:
            quotes.append({"supplier": r["supplier"], "item_code": item, "price": float(r["price"]),
                           "currency": r["currency"], "moq": r["moq"], "pack": r["pack"], "lead_days": r["lead_days"],
                           "valid_until": r["valid_until"].isoformat() if r["valid_until"] else None,
                           "uploaded_on": r["uploaded_on"]})
    freight = usable([dict(f, uploaded_on=f["uploaded_at"].date().isoformat(),
                           valid_until=f["valid_until"].isoformat() if f["valid_until"] else None,
                           pct=None if f["pct"] is None else float(f["pct"]),
                           per_unit=None if f["per_unit"] is None else float(f["per_unit"]))
                      for f in await fetch_all("SELECT * FROM aipro_freight WHERE uploaded_at > now() - interval '400 days'")],
                     today, age)
    pipeline = [{"customer": p["customer"], "item_code": p["code"], "qty": float(p["qty"]),
                 "probability": float(p["probability"]),
                 "expected_date": p["expected_date"].isoformat() if p["expected_date"] else None}
                for p in await fetch_all("SELECT * FROM aipro_pipeline")]
    by_norm = {norm_code(c): c for c in item_codes}
    promotions = [{"item_code": by_norm[norm_code(p["code"])], "start": p["start_on"].isoformat(),
                   "end": p["end_on"].isoformat(), "uplift": float(p["uplift"])}
                  for p in await fetch_all("SELECT * FROM aipro_promotions") if norm_code(p["code"]) in by_norm]
    return {"fx": fx, "promotions": promotions, "quotes": quotes,
            "freight": [{k: f[k] for k in ("supplier", "mode", "route", "pct", "per_unit", "transit_days",
                                           "valid_until")} for f in freight], "pipeline": pipeline}
