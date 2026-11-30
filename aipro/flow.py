"""AIPRO's own bot — /xarid (2026-11-24, spec 38; its own service since 2026-11-28).

  /xarid → «send the Excel order» → the file is checked and read → supplier (buttons: the SAP suppliers of these
  items, or typed) → company (Garmin / Primus / Londry) → target date (unless every line has one) → currency (only
  when prices have none) → «⏳» → the workbook + a short summary. The Director gets it with ✅ Тасдиқлаш / ❌ Рад
  этиш; before an approval is recorded the analysis is run again on fresh data — if a decision moved, the new
  workbook comes back for a fresh look instead (spec: refresh again before PO approval). Nothing is ever ordered or
  paid: the approval is recorded for the next stage (draft PO) only.

Who: the Director always; other roles only when listed in ``AIPRO_UPLOAD_ROLES`` (never «it» — IT sees no company
figures). Cash figures only for the Director and ``AIPRO_CASH_ROLES``. Logs keep counts, never figures or names.
Every text the person sees is Uzbek Cyrillic.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from datetime import date, timedelta
from typing import Any

from aipro import mgmg
from aipro.config import DIRECTOR_ROLE, settings
from aipro.db import log_action
from aipro.log import setup_logging
from aipro.timeutil import today_local
from aipro import engine, excel_in, excel_out, mapping, policy, snapshot, store
from aipro.models import ADJUST, BUY, DO_NOT_ORDER, HOLD, WAIT, Analysis, Snapshot
from aipro.telegram import TelegramBot, escape

AGENT = "aipro"
log = setup_logging(AGENT)

COMMANDS = ("/xarid", "/харид", "/aipro")
CANCEL = ("/bekor", "/бекор", "/cancel")
PREFIX = "aip"
COMPANIES = ("GARMIN", "PRIMUS", "LONDRY")
CURRENCY_CHOICES = ("USD", "UZS", "EUR", "CNY")
DATE_CHOICES = (30, 45, 60, 90)
STEPS = ("supplier", "company", "date", "currency")

_TASKS: set[asyncio.Task] = set()  # background analyses, kept referenced until done


# ------------------------------------------------------------------------------------------------ pure helpers

def roles_from(text: str) -> set[str]:
    return {r.strip() for r in (text or "").split(",") if r.strip()} - {"it"}


def may_upload(employee: dict[str, Any]) -> bool:
    """The Director always; «it» and a person whose access was taken away never; else a granted person or an allowed
    role (``access`` comes from admin.person)."""
    role = employee.get("role") or ""
    if role == DIRECTOR_ROLE:
        return True
    if role == "it" or employee.get("access") == "blocked":
        return False
    return employee.get("access") == "granted" or role in roles_from(settings.aipro_upload_roles)


def sees_cash(role: str) -> bool:
    return role == DIRECTOR_ROLE or role in roles_from(settings.aipro_cash_roles)


def next_step(after: str | None, lines: list[dict[str, Any]], has_currency: bool) -> str:
    """The step after ``after`` (None = the first), skipping the date when every line has one and the currency when
    the file has it (or no prices); 'analyse' when nothing is left."""
    order = list(STEPS)
    start = 0 if after is None else order.index(after) + 1
    for step in order[start:]:
        if step == "date" and lines and all(l.get("required_date") for l in lines):
            continue
        if step == "currency" and (has_currency or not any(l.get("price") is not None for l in lines)):
            continue
        return step
    return "analyse"


def parse_typed_date(text: str, today: date) -> date | None:
    d = excel_in.parse_date(text)
    if d is None:
        m = re.fullmatch(r"\s*(\d{1,2})[./](\d{1,2})\s*", text or "")
        if m:
            try:
                d = date(today.year, int(m[2]), int(m[1]))
                if d < today:
                    d = date(today.year + 1, d.month, d.day)
            except ValueError:
                return None
    return d if d and d >= today else None


def _usd(v: float) -> str:
    return f"${v:,.0f}"


def summary_text(a: Analysis, show_cash: bool, title: str = "AIPRO таҳлили") -> str:
    t = engine.totals(a.results)
    n = {d: sum(1 for r in a.results if r.decision == d) for d in (BUY, ADJUST, WAIT, DO_NOT_ORDER, HOLD)}
    lines = [
        f"{'' if title.startswith('🔄') else '📦 '}<b>{escape(title)}</b> — "
        f"{escape(a.supplier or 'етказиб берувчи кўрсатилмаган')}"
        + (f" ({escape(a.company)})" if a.company else ""),
        f"Қаторлар: {len(a.results)} · олиш {n[BUY]} · ўзгартириш {n[ADJUST]} · кутиш {n[WAIT]} · "
        f"олмаслик {n[DO_NOT_ORDER]} · тўхтатиш {n[HOLD]}",
        f"Сўралган: {_usd(t['requested_spend_usd'])} · Тавсия: <b>{_usd(t['recommended_spend_usd'])}</b>"
        + (f" · ортиқча харид олди олинди: {_usd(t['avoided_usd'])}" if t["avoided_usd"] >= 1 else ""),
    ]
    short = [r for r in a.results if r.plan and r.plan.shortfall_before_arrival > 0]
    if short:
        lines.append(f"⚠️ {len(short)} та товар буюртма келгунча тугайди — тезлаштириш, кўчириш ёки мижоз санаси")
    if n[HOLD]:
        reasons: dict[str, int] = {}
        for r in a.results:
            if r.decision == HOLD:
                reasons[r.reason] = reasons.get(r.reason, 0) + 1
        top = ", ".join(f"{engine.REASONS.get(k, k)} — {v}" for k, v in sorted(reasons.items(),
                                                                                   key=lambda kv: -kv[1])[:3])
        lines.append(f"⏸ Тўхтатилган: {top}")
    if a.additional:
        lines.append(f"➕ Етказиб берувчининг яна {len(a.additional)} та товарида тақчиллик бор (Additional_Items, "
                     "буюртмага қўшилмаган)")
    if show_cash:
        if a.cash_available_usd is None:
            lines.append("💵 1С пул қолдиғи ўқилмади — пул текширилмади")
        elif a.cash_breach:
            lines.append("💵 Пул етмайди — молиялаштириш қарори керак")
        elif a.cash_cut_usd > 0:
            lines.append(f"💵 Пул чегараси учун {_usd(a.cash_cut_usd)} га қисқартирилди")
    lines.append("Тафсилот Excel файлда. Ҳеч нарса буюртма қилинмади ва тўланмади — тасдиқ кутилмоқда.")
    return "\n".join(lines)


def approve_keyboard(run_id: str) -> dict[str, Any]:
    return {"inline_keyboard": [[{"text": "✅ Тасдиқлаш", "callback_data": f"{PREFIX}:a:{run_id}"},
                                 {"text": "❌ Рад этиш", "callback_data": f"{PREFIX}:r:{run_id}"}]]}


def has_purchase(a: Analysis) -> bool:
    return any(r.decision in (BUY, ADJUST) and r.qty for r in a.results)


# ------------------------------------------------------------------------------------------------ telegram

def _bot(run_id: uuid.UUID | None) -> TelegramBot:
    return TelegramBot(agent=AGENT, run_id=run_id)


async def _say(chat: int | str, text: str, run_id: uuid.UUID | None, keyboard: dict[str, Any] | None = None) -> None:
    async with _bot(run_id) as bot:
        await bot.send_message(text, chat_id=str(chat), reply_markup=keyboard)


async def _answer(callback: dict[str, Any], text: str) -> None:
    async with _bot(None) as bot:
        await bot.answer_callback(callback.get("id", ""), text)


async def _edit(callback: dict[str, Any], text: str, run_id: uuid.UUID, keyboard: dict[str, Any] | None = None) -> None:
    message = callback.get("message") or {}
    async with _bot(run_id) as bot:
        await bot.edit_message(
            chat_id=str((message.get("chat") or {}).get("id")), message_id=message.get("message_id"),
            text=text, reply_markup=keyboard or {"inline_keyboard": []})


def _card_text(callback: dict[str, Any]) -> str:
    """The pressed card's text, escaped again (Telegram gives it back as plain text)."""
    return escape((callback.get("message") or {}).get("text") or "AIPRO")


def _background(background: Any, job: Any, *args: Any) -> None:
    """``job(*args)`` after the webhook answered: FastAPI's queue when there is one, else a kept task."""
    if background is not None:
        background.add_task(job, *args)
        return
    task = asyncio.create_task(job(*args))
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)


# ------------------------------------------------------------------------------------------------ the steps

async def _ask(run: dict[str, Any], step: str, run_id: uuid.UUID) -> None:
    chat = run["uploader_telegram_id"]
    rid = str(run["id"])
    if step == "supplier":
        codes = sorted({l.get("code") for l in (run.get("lines") or []) if l.get("code")})
        found = await store.suppliers_for([c.upper() for c in codes] + codes)
        await store.update(rid, step="supplier", choices=[[c, n] for c, n, _k in found])
        rows = [[{"text": f"{n[:40]} ({k})", "callback_data": f"{PREFIX}:s:{rid}:{i}"}] for i, (_c, n, k) in
                enumerate(found)]
        rows.append([{"text": "Номаълум / бошқа", "callback_data": f"{PREFIX}:s:{rid}:x"}])
        await _say(chat, "Етказиб берувчи ким? Тугмани босинг ёки номини ёзинг (SAPдаги каби).", run_id,
                   {"inline_keyboard": rows})
    elif step == "company":
        await store.update(rid, step="company")
        await _say(chat, "Қайси компания учун?", run_id, {"inline_keyboard": [[
            {"text": c.title(), "callback_data": f"{PREFIX}:c:{rid}:{i}"} for i, c in enumerate(COMPANIES)]]})
    elif step == "date":
        await store.update(rid, step="date")
        rows = [[{"text": f"+{d} кун", "callback_data": f"{PREFIX}:d:{rid}:{d}"} for d in DATE_CHOICES],
                [{"text": "Одатий етказиш муддати", "callback_data": f"{PREFIX}:d:{rid}:0"}]]
        await _say(chat, "Товар қачон келиши керак? Тугмани босинг ёки санани ёзинг (масалан 15.01.2027).", run_id,
                   {"inline_keyboard": rows})
    elif step == "currency":
        await store.update(rid, step="currency")
        await _say(chat, "Файлда валюта устуни йўқ — нархлар қайси валютада?", run_id, {"inline_keyboard": [[
            {"text": c, "callback_data": f"{PREFIX}:u:{rid}:{i}"} for i, c in enumerate(CURRENCY_CHOICES)]]})


async def _advance(run_id_str: str, after: str | None, run_id: uuid.UUID, background: Any = None) -> str:
    run = await store.get(run_id_str)
    if run is None or run["status"] != "collecting":
        return "aipro_closed"
    lines = run.get("lines") or []
    has_currency = bool((run.get("totals") or {}).get("has_currency"))
    step = next_step(after, lines, has_currency)
    if step == "analyse":
        await store.update(run_id_str, step="analyse")
        await _say(run["uploader_telegram_id"], "⏳ Таҳлил қилинмоқда: SAP қолдиқлари, йўлдаги товар, мижоз "
                                                "буюртмалари, сотув ва пул. Бир-икки дақиқа.", run_id)
        _background(background, analyse_and_deliver, run_id_str, run_id)
        return "aipro_analysing"
    await _ask(run, step, run_id)
    return f"aipro_ask_{step}"


async def _take_file(employee: dict[str, Any], run: dict[str, Any], document: dict[str, Any],
                     run_id: uuid.UUID, background: Any) -> str:
    chat = employee["telegram_user_id"]
    try:
        async with _bot(run_id) as bot:
            content = await bot.download_file(document.get("file_id", ""), max_bytes=excel_in.MAX_BYTES)
        parsed = excel_in.parse(content, document.get("file_name") or "")
    except excel_in.OrderFileError as exc:
        await _say(chat, f"❗ {exc.text}", run_id)
        await log_action(agent=AGENT, action="aipro_file_refused", target_system="telegram", status="success",
                         run_id=run_id, payload={"code": exc.code})
        return "aipro_file_refused"
    except Exception as exc:  # noqa: BLE001 — a download failure: the person is told, the run waits
        log.warning("AIPRO file not read: {}", type(exc).__name__)
        await _say(chat, "❗ Файлни олиб бўлмади (5 МБ гача .xlsx). Қайта юборинг.", run_id)
        return "aipro_file_failed"
    rid = str(run["id"])
    earlier = await store.live_with_file(parsed.file_hash, rid)
    if earlier is not None and earlier["status"] == "approved":
        await store.update(rid, status="cancelled")
        await _say(chat, f"Бу файл {earlier['decided_at']:%d.%m.%Y} да тасдиқланган — иккинчи марта тасдиқланмайди. "
                         "Ўзгарган буюртма бўлса, янги файл юборинг.", run_id)
        return "aipro_already_approved"
    if earlier is not None:
        await store.update(str(earlier["id"]), status="superseded")
    await store.update(rid, file_hash=parsed.file_hash, file_name=(document.get("file_name") or "")[:120],
                       lines=store.lines_to_json(parsed.lines),
                       totals={"has_currency": parsed.has_currency, "sheet": parsed.sheet,
                               "header_row": parsed.header_row, "columns": parsed.columns})
    note = "\n".join(f"⚠️ {escape(w)}" for w in parsed.warnings)
    await _say(chat, f"✅ Файл ўқилди: {len(parsed.lines)} та қатор («{escape(parsed.sheet)}» варағи)."
                     + (f"\n{note}" if note else ""), run_id)
    await log_action(agent=AGENT, action="aipro_file_read", target_system="telegram", status="success",
                     run_id=run_id, payload={"rows": len(parsed.lines)})
    return await _advance(rid, None, run_id, background)


async def handle_message(employee: dict[str, Any], message: dict[str, Any], run_id: uuid.UUID,
                         background: Any = None) -> str | None:
    """/xarid and the answers to its questions; None for anything else (the message goes its usual way)."""
    if not settings.aipro_enabled or not may_upload(employee):
        return None
    chat = employee["telegram_user_id"]
    text = (message.get("text") or "").strip()
    cmd = text.split(maxsplit=1)[0].lower().split("@")[0] if text.startswith("/") else ""
    if cmd in COMMANDS:
        await store.start(chat, employee.get("role") or "")
        await _say(chat, "📦 <b>AIPRO — харид буюртмаси таҳлили</b>\nБуюртма Excel файлини (.xlsx) юборинг. Камида "
                         "«Артикул / SKU / Код» ва «Количество / Qty / Миқдор» устунлари бўлсин.\nБекор қилиш: /bekor",
                   run_id)
        return "aipro_started"
    run = await store.collecting(chat)
    if run is None:
        return None
    if cmd in CANCEL:
        await store.update(str(run["id"]), status="cancelled")
        await _say(chat, "AIPRO бекор қилинди.", run_id)
        return "aipro_cancelled"
    step = run.get("step")
    if step == "file":
        if message.get("document"):
            return await _take_file(employee, run, message["document"], run_id, background)
        await _say(chat, "Excel файл (.xlsx) кутилмоқда. Бекор қилиш: /bekor", run_id)
        return "aipro_waiting_file"
    if step == "supplier" and text and not cmd:
        found = await store.suppliers_named(text)
        rid = str(run["id"])
        if len(found) == 1:
            await store.update(rid, supplier=found[0][1], supplier_codes=[found[0][0]])
            return await _advance(rid, "supplier", run_id, background)
        if len(found) > 1:
            await store.update(rid, choices=[[c, n] for c, n in found])
            rows = [[{"text": n[:48], "callback_data": f"{PREFIX}:s:{rid}:{i}"}] for i, (_c, n) in enumerate(found)]
            await _say(chat, "Бир нечтаси топилди — қайси бири?", run_id, {"inline_keyboard": rows})
            return "aipro_supplier_choose"
        await store.update(rid, supplier=text[:80], supplier_codes=[])
        await _say(chat, f"«{escape(text[:80])}» SAPда топилмади — номи шундай ёзилади, қўшимча тавсиялар бўлмайди.",
                   run_id)
        return await _advance(rid, "supplier", run_id, background)
    if step == "date" and text and not cmd:
        day = parse_typed_date(text, today_local())
        if day is None:
            await _say(chat, "Сана тушунилмади — масалан 15.01.2027 деб ёзинг (бугундан кейин).", run_id)
            return "aipro_bad_date"
        await store.update(str(run["id"]), target_date=day)
        return await _advance(str(run["id"]), "date", run_id, background)
    if step in STEPS:
        await _say(chat, "Юқоридаги тугмалардан бирини босинг (бекор қилиш: /bekor).", run_id)
        return "aipro_waiting_button"
    return None


async def handle_callback(prefix: str, rest: str, callback: dict[str, Any], run_id: uuid.UUID,
                          background: Any = None) -> str | None:
    if prefix != PREFIX:
        return None
    parts = rest.split(":")
    action, rid = parts[0], parts[1] if len(parts) > 1 else ""
    arg = parts[2] if len(parts) > 2 else ""
    clicker = (callback.get("from") or {}).get("id")
    from aipro import admin

    who = await admin.person(int(clicker)) if clicker else None
    run = await store.get(rid)
    if (who is None or who.get("status") != "active" or not may_upload(who) or run is None
            or not settings.aipro_enabled):
        await _answer(callback, "Рухсат йўқ")
        return "aipro_unauthorized"
    if action in ("a", "r"):
        if who.get("role") != DIRECTOR_ROLE:
            await _answer(callback, "Фақат директор тасдиқлайди")
            return "aipro_unauthorized"
        if run["status"] == "approved":
            await _answer(callback, "Аллақачон тасдиқланган")
            return "aipro_already_approved"
        if run["status"] != "analysed":
            await _answer(callback, "Бу таҳлил ёпилган")
            return "aipro_closed"
        if action == "r":
            await store.update(rid, status="rejected", decided_at="now", decided_by=clicker)
            await _answer(callback, "❌ Рад этилди")
            await _edit(callback, _card_text(callback) + "\n❌ Рад этилди", run_id)
            if run["uploader_telegram_id"] != clicker and await admin.may_receive(int(run["uploader_telegram_id"])):
                await _say(run["uploader_telegram_id"], f"❌ Директор AIPRO таҳлилини рад этди: "
                                                        f"{escape(run.get('supplier') or '')}", run_id)
            await log_action(agent=AGENT, action="aipro_rejected", target_system="postgres", status="success",
                             run_id=run_id, mode="write")
            return "aipro_rejected"
        await _answer(callback, "⏳ Янги маълумот билан қайта текширилмоқда…")
        _background(background, approve, rid, clicker, callback, run_id)
        return "aipro_approving"
    if run["uploader_telegram_id"] != clicker or run["status"] != "collecting":
        await _answer(callback, "Бу савол ёпилган")
        return "aipro_closed"
    if action == "s":
        choices = run.get("choices") or []
        if arg == "x":
            await store.update(rid, supplier="", supplier_codes=[])
        else:
            try:
                code, name = choices[int(arg)]
            except (ValueError, IndexError):
                await _answer(callback, "Номаълум")
                return "aipro_bad_choice"
            await store.update(rid, supplier=name, supplier_codes=[code])
        await _answer(callback, "✅")
        return await _advance(rid, "supplier", run_id, background)
    if action == "c":
        try:
            await store.update(rid, company=COMPANIES[int(arg)])
        except (ValueError, IndexError):
            await _answer(callback, "Номаълум")
            return "aipro_bad_choice"
        await _answer(callback, "✅")
        return await _advance(rid, "company", run_id, background)
    if action == "d":
        days = int(arg) if arg.isdigit() else 0
        await store.update(rid, target_date=(today_local() + timedelta(days=days)) if days else None)
        await _answer(callback, "✅")
        return await _advance(rid, "date", run_id, background)
    if action == "u":
        try:
            await store.update(rid, currency=CURRENCY_CHOICES[int(arg)])
        except (ValueError, IndexError):
            await _answer(callback, "Номаълум")
            return "aipro_bad_choice"
        await _answer(callback, "✅")
        return await _advance(rid, "currency", run_id, background)
    await _answer(callback, "Номаълум амал")
    return "aipro_unknown"


# ------------------------------------------------------------------------------------------------ analysis

async def analyse_run(run: dict[str, Any], snap: Snapshot | None = None, run_id: uuid.UUID | None = None, *,
                      save: bool = True) -> tuple[Analysis, Snapshot, policy.Policy]:
    """The run's lines against a snapshot (read now when not given); the used part of it is stored (``save``), or
    kept on ``run["_snapshot"]`` for ``save_snapshot`` later (the watch stores it only when a decision moved)."""
    snap = snap or await snapshot.load(run_id)
    pol = await policy.load()
    lines = store.lines_from_json(run.get("lines") or [])
    for line in lines:
        if not line.currency and line.price is not None:
            line.currency = run.get("currency") or "USD"
    codes = list(run.get("supplier_codes") or [])
    maps = mapping.map_all(lines, snap.items, await snapshot.sku_map(), snap.names, codes)
    a = engine.analyse(lines, maps, snap, pol, supplier=run.get("supplier") or "", supplier_codes=codes,
                       company=run.get("company") or "", target_date=run.get("target_date"))
    used = {m.item_code for m in maps.values() if m.item_code} | {p.item_code for p in a.additional}
    body = snapshot.to_body(snap, used)
    a.snapshot_id = snapshot.body_id(body)
    run["_snapshot"] = (a.snapshot_id, snap.taken_at, body)
    if save:
        await store.save_snapshot(*run["_snapshot"])
    a.run_key = engine.fingerprint(a)
    run["_mappings"] = maps
    return a, snap, pol


async def _save(run: dict[str, Any], a: Analysis, **extra: Any) -> None:
    await store.update(
        str(run["id"]), results=[engine.as_record(r) for r in a.results], totals={
            **(run.get("totals") or {}), **engine.totals(a.results), "additional": len(a.additional),
            "cash_breach": a.cash_breach}, mappings=store.mappings_to_json(run.get("_mappings") or {}),
        snapshot_id=a.snapshot_id, policy_version=a.policy_version, code_version=a.code_version,
        fingerprint=a.run_key, last_checked_at="now", **extra)


async def deliver(run: dict[str, Any], a: Analysis, snap: Snapshot, pol: policy.Policy, run_id: uuid.UUID | None,
                  title: str = "AIPRO таҳлили") -> None:
    """The workbook + summary to the uploader, and to the Director(s) with the approval buttons."""
    rid = str(run["id"])
    uploader = run["uploader_telegram_id"]
    keyboard = approve_keyboard(rid) if has_purchase(a) else None
    directors = await mgmg.directors()
    from aipro import ai

    note = await ai.explain(a) if ai.enabled() else None  # not connected: None
    name = excel_out.file_name(a)
    from aipro import admin

    current = None if uploader in directors else await admin.may_receive(int(uploader))
    first = [uploader] if uploader in directors or current else []  # access taken away since → nothing more
    async with _bot(run_id) as bot:
        for chat in first + [d for d in directors if d != uploader]:
            is_director = chat in directors
            cash = is_director or sees_cash((current or {}).get("role") or "")
            content = excel_out.write(a, snap, pol, show_cash=cash, file_name=run.get("file_name") or "")
            await bot.send_file(content, name, str(chat))
            text = summary_text(a, cash, title) + (f"\n🧠 {escape(note)}" if note else "")
            await bot.send_message(text, chat_id=str(chat), reply_markup=keyboard if is_director else None)


async def analyse_and_deliver(rid: str, run_id: uuid.UUID) -> None:
    run = await store.get(rid)
    if run is None or run["status"] != "collecting":
        return
    try:
        a, snap, pol = await analyse_run(run, run_id=run_id)
        await _save(run, a, status="analysed", step=None, analysed_at="now")
        await deliver(run, a, snap, pol, run_id)
        from aipro import shared

        await shared.publish(a, rid)
        await log_action(agent=AGENT, action="aipro_analysed", target_system="postgres", status="success",
                         run_id=run_id, mode="write", payload={"lines": len(a.results), "additional": len(a.additional),
                                                               "holds": sum(r.decision == HOLD for r in a.results)})
    except Exception as exc:  # noqa: BLE001 — the person is told; IT sees the error type only
        log.error("AIPRO analysis failed: {}", type(exc).__name__)
        await store.update(rid, status="failed", error=type(exc).__name__)
        await log_action(agent=AGENT, action="aipro_analysed", target_system="postgres", status="failure",
                         run_id=run_id, error_message=type(exc).__name__)
        try:
            await _say(run["uploader_telegram_id"], "❗ Таҳлил қилиб бўлмади — IT га хабар берилди. Бироздан кейин "
                                                    "/xarid билан қайта юборинг.", run_id)
        except Exception:  # noqa: BLE001
            pass


async def _send_po_file(run: dict[str, Any], a: Analysis, approver: int, run_id: uuid.UUID) -> None:
    """The approved lines as a PO file to enter by hand; the SAP draft button only when that is connected."""
    from aipro import draft_po

    try:
        lines = store.approval_lines(a)
        keyboard = ({"inline_keyboard": [[{"text": "📝 SAP'да PO лойиҳаси", "callback_data": f"aiq:po:{run['id']}"}]]}
                    if draft_po.enabled() else None)
        async with _bot(run_id) as bot:
            await bot.send_file(draft_po.po_file(run, lines), f"AIPRO_PO_{excel_out.file_name(a)[6:]}",
                                str(approver))
            await bot.send_message("📝 Тасдиқланган қаторлар — PO учун файл" + (
                "" if keyboard else " (SAP'га ёзиш уланмаган — қўлда киритилади)."), chat_id=str(approver),
                reply_markup=keyboard)
    except Exception as exc:  # noqa: BLE001 — the approval is recorded either way
        log.warning("PO file not sent: {}", type(exc).__name__)


async def approve(rid: str, approver: int, callback: dict[str, Any], run_id: uuid.UUID) -> str:
    """Fresh data first; the same decisions → the approval is recorded; anything moved → a fresh look."""
    run = await store.get(rid)
    if run is None or run["status"] != "analysed":
        return "aipro_closed"
    try:
        a, snap, pol = await analyse_run(run, run_id=run_id)
    except Exception as exc:  # noqa: BLE001
        log.error("AIPRO approval re-check failed: {}", type(exc).__name__)
        await _say(approver, "❗ Янги маълумот олинмади — тасдиқ сақланмади. Бироздан кейин қайта босинг.", run_id)
        return "aipro_recheck_failed"
    moved = engine.decisions_changed(run.get("results") or [], a)
    if moved:
        await _save(run, a)
        await _edit(callback, _card_text(callback) +
                    "\n🔄 Маълумот янгиланди — қуйидаги янги таҳлилни кўринг.", run_id)
        await deliver(run, a, snap, pol, run_id, title=f"AIPRO: {len(moved)} та қарор ўзгарди — қайта кўриб чиқинг")
        return "aipro_changed_before_approval"
    made = await store.record_approval(rid, approver, a)
    if not made:
        return "aipro_already_approved"
    await _save(run, a)
    await _edit(callback, _card_text(callback) +
                f"\n✅ Тасдиқланди: {len(store.approval_lines(a))} та қатор, максимал {_usd(store.max_spend(a))}. "
                "Харид буюртмаси (PO) ҳали яратилмайди.", run_id)
    await _send_po_file(run, a, approver, run_id)
    from aipro import shared

    await shared.publish(a, rid, approved=True)
    from aipro import admin

    if run["uploader_telegram_id"] != approver and await admin.may_receive(int(run["uploader_telegram_id"])):
        await _say(run["uploader_telegram_id"], f"✅ Директор AIPRO таҳлилини тасдиқлади: "
                                                f"{escape(run.get('supplier') or '')}", run_id)
    await log_action(agent=AGENT, action="aipro_approved", target_system="postgres", status="success", run_id=run_id,
                     mode="write", payload={"lines": len(store.approval_lines(a))})
    return "aipro_approved"
