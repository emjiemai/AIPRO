"""The rules as a workbook (spec: «All thresholds, service targets, deposit requirements, credit limits and scenario
assumptions must be editable approved policy»): /qoida sends ``AIPRO_qoida_v<N>.xlsx``; the Director edits it and
sends it back; AIPRO checks it, shows what changes and asks ✅ / ❌. ✅ = a new policy version (the old one stays —
the rollback), the supplier-code map and the verified customer deposits replaced as written. Nothing changes before ✅.

A file made from an older version than the current one is refused (someone else changed the rules meanwhile).
Sheets (Uzbek Cyrillic): Созламалар (every other policy key as JSON), Етказиш_муддати, Буюртма_қоидалари,
Landed_харажат, Муҳим_товарлар, Яроқлилик, Мавсум, Ўрнини_босувчи, Код_мослиги, Мижоз_аванслари.
"""

from __future__ import annotations

import io
import json
import uuid
from datetime import date, datetime
from typing import Any

from aipro.log import setup_logging

log = setup_logging("aipro-rules")
MARK = "AIPRO_RULES"
LANDED = ("freight", "insurance", "duty", "handling")
# Keys with their own sheet; everything else goes on Созламалар as JSON.
TABLE_KEYS = {"lead_days_by_supplier", "order_rules", "supplier_rules", "landed_cost_pct",
              "landed_cost_pct_by_supplier", "critical_items", "critical_groups", "shelf_life_days", "season_index",
              "substitutes"}


class RulesFileError(ValueError):
    """The workbook can't be read as rules (the Uzbek text is for the Director)."""


def file_name(version: int) -> str:
    return f"AIPRO_qoida_v{version}.xlsx"


def is_rules_file(document: dict[str, Any]) -> bool:
    name = str(document.get("file_name") or "")
    return name.lower().startswith("aipro_qoida") and name.lower().endswith(".xlsx")


# ------------------------------------------------------------------------------------------------ pure: write

def write(version: int, values: dict[str, Any], sku_map: list[dict[str, Any]], deposits: list[dict[str, Any]]) -> bytes:
    """The effective rules (stored + defaults) as a workbook."""
    from openpyxl import Workbook
    from openpyxl.styles import Font

    from aipro.excel import as_text
    from aipro.policy import DEFAULTS

    wb = Workbook()
    ws = wb.active
    ws.title = "Созламалар"
    ws.append([MARK, version, "Ўзгартиринг ва файлни ботга қайта юборинг. Қиймат — JSON (сон, true/false, \"матн\", [...])."])
    ws.append(["Калит", "Қиймат", "Асл қиймат (default)"])
    for key in sorted(k for k in DEFAULTS if k not in TABLE_KEYS):
        ws.append([key, json.dumps(values[key], ensure_ascii=False), json.dumps(DEFAULTS[key], ensure_ascii=False)])

    def sheet(title: str, headers: list[str], rows: list[list[Any]]) -> None:
        s = wb.create_sheet(title)
        s.append(headers)
        for r in rows:
            s.append(r)

    sheet("Етказиш_муддати", ["SAP CardCode", "Кун"],
          [[k, v] for k, v in sorted(values["lead_days_by_supplier"].items())])
    sheet("Буюртма_қоидалари", ["Тури (item / supplier)", "Код", "MOQ", "Қадоқ"],
          [["item", k, v.get("moq"), v.get("pack")] for k, v in sorted(values["order_rules"].items())]
          + [["supplier", k, v.get("moq"), v.get("pack")] for k, v in sorted(values["supplier_rules"].items())])
    sheet("Landed_харажат", ["SAP CardCode (* = ҳаммаси)", *LANDED],
          [["*", *(values["landed_cost_pct"].get(x, 0) for x in LANDED)]]
          + [[k, *(v.get(x) for x in LANDED)] for k, v in sorted(values["landed_cost_pct_by_supplier"].items())])
    sheet("Муҳим_товарлар", ["Тури (item / group)", "Код ёки гуруҳ"],
          [["item", c] for c in values["critical_items"]] + [["group", g] for g in values["critical_groups"]])
    sheet("Яроқлилик", ["Товар коди ёки гуруҳ", "Кун"], [[k, v] for k, v in sorted(values["shelf_life_days"].items())])
    sheet("Мавсум", ["Гуруҳ (* = ҳаммаси)", *(str(m) for m in range(1, 13))],
          [[g, *(m.get(str(i), m.get(i)) for i in range(1, 13))] for g, m in sorted(values["season_index"].items())])
    sheet("Ўрнини_босувчи", ["Товар коди", "Ўрнини босувчи код"],
          [[k, alt] for k, alts in sorted(values["substitutes"].items()) for alt in alts])
    sheet("Код_мослиги", ["Етказиб берувчи (CardCode ёки *)", "Етказиб берувчи коди", "SAP товар коди", "Бирлик коэф."],
          [[r["supplier"], r["supplier_code"], r["item_code"], float(r["unit_factor"])] for r in sku_map])
    sheet("Мижоз_аванслари", ["Мижоз / лойиҳа", "USD", "Тушган сана", "Ким текширди", "Изоҳ"],
          [[r["ref"], float(r["amount_usd"]), r["cleared_on"], r["verified_by"], r.get("note") or ""]
           for r in deposits])
    for s in wb.worksheets:
        for c in s[2 if s.title == "Созламалар" else 1]:
            c.font = Font(bold=True)
        s.column_dimensions["A"].width = 30
        s.column_dimensions["B"].width = 30
        s.column_dimensions["C"].width = 30
    buf = io.BytesIO()
    as_text(wb).save(buf)
    return buf.getvalue()


# ------------------------------------------------------------------------------------------------ pure: read

def _rows(ws: Any) -> list[list[Any]]:
    return [list(r) for r in ws.iter_rows(min_row=2, values_only=True) if any(v not in (None, "") for v in r)]


def _num(v: Any, where: str) -> float:
    from aipro.excel_in import parse_number

    n = parse_number(v)
    if n is None:
        raise RulesFileError(f"{where}: сон эмас — «{v}»")
    return n


def _text(v: Any) -> str:
    return "" if v is None else str(v).strip()


def read(content: bytes) -> tuple[int, dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """(base version, stored policy body, code map rows, deposit rows). RulesFileError with the reason otherwise."""
    from openpyxl import load_workbook

    from aipro import excel_in
    from aipro.mapping import norm_code
    from aipro.policy import DEFAULTS

    try:
        excel_in.check_file(content, "rules.xlsx")
        wb = load_workbook(io.BytesIO(content), data_only=True, read_only=True)
    except excel_in.OrderFileError as exc:
        raise RulesFileError(exc.text) from exc
    except Exception as exc:  # noqa: BLE001
        raise RulesFileError("Excel файлни ўқиб бўлмади") from exc
    names = set(wb.sheetnames)
    need = {"Созламалар", "Етказиш_муддати", "Буюртма_қоидалари", "Landed_харажат", "Муҳим_товарлар", "Яроқлилик",
            "Мавсум", "Ўрнини_босувчи", "Код_мослиги", "Мижоз_аванслари"}
    if not need <= names:
        raise RulesFileError("Бу /qoida файли эмас (варақлар етишмайди): " + ", ".join(sorted(need - names)))
    head = next(wb["Созламалар"].iter_rows(min_row=1, max_row=1, values_only=True))
    if head[0] != MARK:
        raise RulesFileError("Бу /qoida файли эмас")
    base = int(head[1] or 0)
    body: dict[str, Any] = {}
    for r in wb["Созламалар"].iter_rows(min_row=3, values_only=True):
        key = _text(r[0])
        if not key:
            continue
        if key not in DEFAULTS or key in TABLE_KEYS:
            raise RulesFileError(f"Созламалар: номаълум калит «{key}»")
        try:
            body[key] = json.loads(str(r[1])) if r[1] not in (None, "") else DEFAULTS[key]
        except ValueError as exc:
            raise RulesFileError(f"Созламалар: «{key}» қиймати JSON эмас") from exc
    body["lead_days_by_supplier"] = {_text(r[0]): int(_num(r[1], f"Етказиш_муддати {r[0]}"))
                                     for r in _rows(wb["Етказиш_муддати"])}
    body["order_rules"], body["supplier_rules"] = {}, {}
    for r in _rows(wb["Буюртма_қоидалари"]):
        kind = _text(r[0]).lower()
        if kind not in ("item", "supplier"):
            raise RulesFileError(f"Буюртма_қоидалари: тури item ёки supplier бўлсин — «{r[0]}»")
        rule = {"moq": _num(r[2] or 0, f"MOQ {r[1]}"), "pack": _num(r[3] or 1, f"қадоқ {r[1]}")}
        body["order_rules" if kind == "item" else "supplier_rules"][_text(r[1])] = rule
    body["landed_cost_pct_by_supplier"] = {}
    for r in _rows(wb["Landed_харажат"]):
        star = _text(r[0]) == "*"
        pct = {x: _num(r[i + 1] or 0, f"Landed {r[0]} {x}") for i, x in enumerate(LANDED)
               if star or r[i + 1] not in (None, "")}  # a supplier's empty cell = the general value
        if star:
            body["landed_cost_pct"] = pct
        else:
            body["landed_cost_pct_by_supplier"][_text(r[0])] = pct
    crit = _rows(wb["Муҳим_товарлар"])
    body["critical_items"] = [_text(r[1]) for r in crit if _text(r[0]).lower() == "item"]
    body["critical_groups"] = [_text(r[1]) for r in crit if _text(r[0]).lower() == "group"]
    body["shelf_life_days"] = {_text(r[0]): int(_num(r[1], f"Яроқлилик {r[0]}")) for r in _rows(wb["Яроқлилик"])}
    body["season_index"] = {_text(r[0]): {str(i): _num(r[i], f"Мавсум {r[0]} {i}") for i in range(1, 13)
                                          if r[i] not in (None, "")} for r in _rows(wb["Мавсум"])}
    subs: dict[str, list[str]] = {}
    for r in _rows(wb["Ўрнини_босувчи"]):
        subs.setdefault(_text(r[0]), []).append(_text(r[1]))
    body["substitutes"] = subs
    sku = [{"supplier": _text(r[0]) or "*", "supplier_code": norm_code(_text(r[1])), "item_code": _text(r[2]),
            "unit_factor": _num(r[3] if r[3] not in (None, "") else 1, f"Код_мослиги {r[1]}")}
           for r in _rows(wb["Код_мослиги"])]
    if any(s["unit_factor"] <= 0 or not s["supplier_code"] or not s["item_code"] for s in sku):
        raise RulesFileError("Код_мослиги: код, SAP коди ва мусбат коэффициент керак")
    deposits = []
    for r in _rows(wb["Мижоз_аванслари"]):
        cleared = r[2].date() if isinstance(r[2], datetime) else r[2] if isinstance(r[2], date) else None
        if cleared is None:
            from aipro.excel_in import parse_date

            cleared = parse_date(_text(r[2]))
        amount = _num(r[1], f"Аванс {r[0]}")
        if not _text(r[0]) or amount <= 0 or cleared is None or not _text(r[3]):
            raise RulesFileError(f"Мижоз_аванслари «{r[0]}»: мижоз, мусбат сумма, тушган сана ва ким текширгани керак")
        deposits.append({"ref": _text(r[0]), "amount_usd": amount, "cleared_on": cleared.isoformat(),
                         "verified_by": _text(r[3]), "note": _text(r[4]) if len(r) > 4 else ""})
    if len({d["ref"] for d in deposits}) != len(deposits):
        raise RulesFileError("Мижоз_аванслари: бир аванс икки марта ёзилган")
    from aipro.policy import build

    try:
        build(body)
    except ValueError as exc:
        raise RulesFileError(f"Сиёсат текширувдан ўтмади: {exc}") from exc
    return base, body, sku, deposits


def diff(old_values: dict[str, Any], new_body: dict[str, Any], old_sku: list[dict[str, Any]],
         new_sku: list[dict[str, Any]], old_dep: list[dict[str, Any]], new_dep: list[dict[str, Any]]) -> list[str]:
    """What the new file changes, in a few Uzbek lines (keys changed, map rows and deposits added / removed)."""
    from aipro.policy import build

    new_values = build(new_body).values

    def canon(v: Any) -> str:  # 10 and 10.0 are the same rule
        def walk(x: Any) -> Any:
            if isinstance(x, bool) or x is None or isinstance(x, str):
                return x
            if isinstance(x, (int, float)):
                return float(x)
            if isinstance(x, dict):
                return {str(k): walk(y) for k, y in x.items()}
            return [walk(y) for y in x]
        return json.dumps(walk(v), sort_keys=True, default=str)

    changed = sorted(k for k in new_values if canon(new_values[k]) != canon(old_values.get(k)))
    out = [f"Сиёсат: {len(changed)} та калит ўзгаради" + (f" ({', '.join(changed[:12])})" if changed else "")]

    def keyed(rows: list[dict[str, Any]], key: Any) -> dict:
        return {key(r): json.dumps(r, sort_keys=True, default=str) for r in rows}

    for label, old, new, key in (
            ("Код мослиги", old_sku, new_sku, lambda r: (r["supplier"], r["supplier_code"])),
            ("Мижоз аванслари", old_dep, new_dep, lambda r: r["ref"])):
        o = keyed([{k: (float(v) if k in ("unit_factor", "amount_usd") else str(v) if k == "cleared_on" else v)
                    for k, v in r.items() if k not in ("set_by", "created_at")} for r in old], key)
        n = keyed(new, key)
        added, removed = len(set(n) - set(o)), len(set(o) - set(n))
        moved = sum(1 for k in set(o) & set(n) if o[k] != n[k])
        out.append(f"{label}: +{added}, −{removed}, ўзгарган {moved}")
    return out


# ------------------------------------------------------------------------------------------------ database / bot

async def _current() -> tuple[int, Any, list[dict[str, Any]], list[dict[str, Any]]]:
    from aipro import policy
    from aipro.db import fetch_all

    pol = await policy.load()
    sku = await fetch_all("SELECT supplier, supplier_code, item_code, unit_factor FROM aipro_sku_map "
                          "ORDER BY supplier, supplier_code")
    dep = await fetch_all("SELECT ref, amount_usd, cleared_on, verified_by, note FROM aipro_deposits ORDER BY ref")
    return pol.version, pol, sku, dep


async def send(chat: int, run_id: uuid.UUID) -> str:
    from aipro.telegram import TelegramBot

    version, pol, sku, dep = await _current()
    async with TelegramBot() as bot:
        await bot.send_file(write(version, pol.values, sku, dep), file_name(version), str(chat))
        await bot.send_message(f"📐 AIPRO қоидалари (v{version}). Ўзгартиринг ва шу файлни қайта юборинг — "
                               "аввал нима ўзгариши кўрсатилади, сиз ✅ босмагунча ҳеч нарса ўзгармайди.", str(chat))
    return "aipro_rules_sent"


async def take(chat: int, document: dict[str, Any], run_id: uuid.UUID) -> str:
    from aipro.db import fetch_one
    from aipro.telegram import TelegramBot, escape

    async with TelegramBot() as bot:
        try:
            content = await bot.download_file(document.get("file_id", ""), max_bytes=5_000_000)
            base, body, sku, dep = read(content)
        except RulesFileError as exc:
            await bot.send_message(f"❗ {escape(str(exc))}", str(chat))
            return "aipro_rules_refused"
        except Exception as exc:  # noqa: BLE001
            log.warning("Rules file not read: {}", type(exc).__name__)
            await bot.send_message("❗ Файлни олиб бўлмади. Қайта юборинг.", str(chat))
            return "aipro_rules_failed"
        version, pol, old_sku, old_dep = await _current()
        if base != version:
            await bot.send_message(f"❗ Бу файл v{base} дан тузилган, ҳозирги қоидалар v{version}. /qoida билан янги "
                                   "файл олинг ва ўзгаришни унга киритинг.", str(chat))
            return "aipro_rules_stale"
        lines = diff(pol.values, body, old_sku, sku, old_dep, dep)
        row = await fetch_one(
            """INSERT INTO aipro_rule_drafts (base_version, body, sku_map, deposits, created_by)
               VALUES (%s, %s::jsonb, %s::jsonb, %s::jsonb, %s) RETURNING id""",
            (base, json.dumps(body, ensure_ascii=False), json.dumps(sku, ensure_ascii=False),
             json.dumps(dep, ensure_ascii=False), chat))
        keyboard = {"inline_keyboard": [[{"text": "✅ Сақлаш", "callback_data": f"aiq:ry:{row['id']}"},
                                         {"text": "❌ Бекор", "callback_data": f"aiq:rn:{row['id']}"}]]}
        await bot.send_message("📐 <b>Янги қоидалар</b>\n" + "\n".join(f"• {escape(l)}" for l in lines)
                               + "\nСақлансинми?", str(chat), reply_markup=keyboard)
    return "aipro_rules_checked"


async def decide(draft_id: str, accept: bool, who: int, callback: dict[str, Any], bot: Any, run_id: uuid.UUID) -> str:
    from aipro import policy
    from aipro.db import fetch_one, log_action, transaction

    try:
        uuid.UUID(draft_id)
    except ValueError:
        return "aipro_unknown"
    draft = await fetch_one("SELECT * FROM aipro_rule_drafts WHERE id = %s", (draft_id,))
    message = callback.get("message") or {}
    chat, mid = str((message.get("chat") or {}).get("id")), message.get("message_id")
    if draft is None or draft["status"] != "pending":
        await bot.answer_callback(callback.get("id", ""), "Бу файл ёпилган")
        return "aipro_rules_closed"
    if not accept:
        await fetch_one("UPDATE aipro_rule_drafts SET status = 'cancelled' WHERE id = %s RETURNING id", (draft_id,))
        await bot.answer_callback(callback.get("id", ""), "❌ Бекор қилинди")
        await bot.edit_message(chat, mid, "📐 Қоидалар ўзгармади.", reply_markup={"inline_keyboard": []})
        return "aipro_rules_cancelled"
    current, _body = await policy.stored()
    if current != draft["base_version"]:
        await bot.answer_callback(callback.get("id", ""), "Қоидалар бу орада ўзгарган — /qoida дан қайта бошланг")
        return "aipro_rules_stale"
    body = draft["body"] if isinstance(draft["body"], dict) else json.loads(draft["body"])
    sku = draft["sku_map"] if isinstance(draft["sku_map"], list) else json.loads(draft["sku_map"])
    dep = draft["deposits"] if isinstance(draft["deposits"], list) else json.loads(draft["deposits"])
    by = f"telegram:{who}"
    async with transaction() as cur:
        await cur.execute(
            """INSERT INTO aipro_policy (version, body, set_by, note)
               VALUES ((SELECT coalesce(max(version), 0) + 1 FROM aipro_policy), %s::jsonb, %s, %s) RETURNING version""",
            (json.dumps(body, ensure_ascii=False), by, f"/qoida file, base v{draft['base_version']}"))
        version = (await cur.fetchone())["version"]
        await cur.execute("DELETE FROM aipro_sku_map")
        await cur.executemany(
            "INSERT INTO aipro_sku_map (supplier, supplier_code, item_code, unit_factor, set_by) VALUES (%s,%s,%s,%s,%s)",
            [(s["supplier"], s["supplier_code"], s["item_code"], s["unit_factor"], by) for s in sku])
        await cur.execute("DELETE FROM aipro_deposits")
        await cur.executemany(
            "INSERT INTO aipro_deposits (ref, amount_usd, cleared_on, verified_by, note) VALUES (%s,%s,%s,%s,%s)",
            [(d["ref"], d["amount_usd"], d["cleared_on"], d["verified_by"], d["note"] or None) for d in dep])
        await cur.execute("UPDATE aipro_rule_drafts SET status = 'saved', policy_version = %s WHERE id = %s",
                          (version, draft_id))
    await bot.answer_callback(callback.get("id", ""), f"✅ Сақланди — v{version}")
    await bot.edit_message(chat, mid, f"📐 Қоидалар сақланди: v{version} (олдингиси v{current} сақланиб қолди).",
                           reply_markup={"inline_keyboard": []})
    await log_action(agent="aipro", action="aipro_rules_saved", target_system="postgres", status="success",
                     run_id=run_id, mode="write", payload={"version": version, "sku_map": len(sku), "deposits": len(dep)})
    return "aipro_rules_saved"
