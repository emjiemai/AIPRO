"""AIPRO as an AI agent — people write in their own words, like with HARI (no command needed):

    «Fenix 8 дан қанча қолди?»                 → item_status
    «010-02810-10 дан 30 та олсак бўладими?»   → check_items (a full analysis + workbook + ✅ / ❌ for the Director)
    «нималар тугаяпти?»                         → shortages
    «Garmin Distribution учун буюртма тайёрла» → supplier_plan (AIPRO makes the order itself from stock and sales)
    «тасдиқлайман» / «рад эт»                   → the latest analysis (Director only)
    «нега 25 та?»                               → explain_last;  «FCA нима?» → ask (approved knowledge)

How a message becomes an action (``route``): the AI reads it with the list of actions THIS person may use and
answers {action, args} as JSON; without AI (no key, limit, provider down) a keyword reading is used. Whatever the AI
proposes, AIPRO checks the right again and the engine computes every number — the AI never writes a figure itself
except in ``ask`` / ``explain_last``, where an answer with a number that isn't in its facts is not sent.
What leaves for the AI: the message, item codes / names, decisions, reason texts — never customer references,
people, cash balances or files.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any

from aipro import llm
from aipro.config import DIRECTOR_ROLE
from aipro.db import log_action
from aipro.log import setup_logging
from aipro.telegram import TelegramBot, escape

log = setup_logging("aipro-agent")

# action → (who: "user" = may upload / "director", what it does — for the AI's catalogue)
ACTIONS: dict[str, tuple[str, str]] = {
    "help": ("user", "explain what AIPRO can do"),
    "item_status": ("user", "stock, sales rate, days of cover, inbound and firm orders of items; args: items (list "
                            "of SAP codes or product names as written)"),
    "check_items": ("user", "analyse whether to buy these items now; args: items (list of {item, qty or null}), "
                            "supplier (name or code as written, or null)"),
    "shortages": ("user", "items that run out before a new order could arrive; args: supplier (or null)"),
    "supplier_plan": ("user", "AIPRO prepares a whole purchase proposal for one supplier from stock and sales; "
                              "args: supplier (name or code as written)"),
    "start_upload": ("user", "the person wants to send a supplier's Excel order file"),
    "cancel": ("user", "stop the current conversation"),
    "explain_last": ("user", "a question about the latest analysis (why a decision / quantity); args: question"),
    "ask": ("user", "a general procurement question (Incoterms, terms, how AIPRO decides); args: question"),
    "approve_last": ("director", "approve the latest analysis waiting for approval"),
    "reject_last": ("director", "reject the latest analysis waiting for approval"),
    "results": ("director", "business results and KPIs"),
    "proposals": ("director", "AIPRO's proposed rule changes"),
    "rules": ("director", "get the rules file to edit"),
    "knowledge": ("director", "list approved knowledge documents"),
}

ROUTER = """You read ONE message an EMJIEM employee typed to AIPRO, the company's procurement assistant (Telegram).
Choose the ONE action that fits from the list, with its args, and answer ONLY with JSON:
{"action": "<name>", "args": {...}}
Rules: use only listed actions; copy item codes, product names and supplier names exactly as the person wrote them
(never invent or translate them); a quantity is a number the person wrote, otherwise null; if the message is a
greeting or unclear, use "help". Messages may be in Uzbek (Cyrillic or Latin), Russian or English.
ACTIONS:
%s"""

ANSWER = """You are AIPRO, EMJIEM's procurement assistant. Answer the director's or employee's question in Uzbek
Cyrillic, politely («сиз»), in at most 6 short sentences, using ONLY the facts given. Do not add any number that is
not in the facts. Do not recommend buying anything beyond the decisions in the facts. If the facts don't answer the
question, say so and suggest what to ask instead."""

HELP = ("🤖 <b>AIPRO — харид ёрдамчиси</b>\nОддий сўз билан ёзинг, масалан:\n"
        "• «Fenix 8 дан қанча қолди?»\n• «010-02810-10 дан 30 та олсак бўладими?»\n• «нималар тугаяпти?»\n"
        "• «Garmin Distribution учун буюртма тайёрла»\n• «нега 25 та?» — охирги таҳлил бўйича\n"
        "• Етказиб берувчи буюртмаси — Excel файлни юборинг\n"
        "Директор: «тасдиқлайман», «рад эт», «натижалар», «таклифлар», «қоидалар».")


# ------------------------------------------------------------------------------------------------ routing (pure)

def allowed_actions(role: str) -> list[str]:
    return [a for a, (who, _d) in ACTIONS.items() if who == "user" or role == DIRECTOR_ROLE]


def catalogue(names: list[str]) -> str:
    return "\n".join(f"- {n}: {ACTIONS[n][1]}" for n in names)


_CODE = re.compile(r"(?<![\w-])([A-Za-z0-9][A-Za-z0-9\-./]{2,}[0-9][A-Za-z0-9\-./]*|[0-9]{2,}[A-Za-z0-9\-./]*)(?![\w-])")
_QTY = re.compile(r"(\d+)\s*(?:та|дона|шт|ta|dona|pcs)\b", re.IGNORECASE)


def _has(text: str, *stems: str) -> bool:
    """``text`` is already lower-case with «ё» → «е»; the stems get the same."""
    return any(s.lower().replace("ё", "е") in text for s in stems)


def fallback_route(text: str, role: str) -> tuple[str, dict[str, Any]]:
    """A keyword reading when the AI can't be asked. Pure."""
    t = text.lower().replace("ё", "е")
    director = role == DIRECTOR_ROLE
    if director and _has(t, "тасдиқла", "tasdiqla", "утверж", "approve"):
        return "approve_last", {}
    if director and _has(t, "рад эт", "rad et", "отклон", "reject"):
        return "reject_last", {}
    if director and _has(t, "натижа", "natija", "kpi", "результат"):
        return "results", {}
    if director and _has(t, "таклиф", "taklif", "предложени"):
        return "proposals", {}
    if director and _has(t, "қоида", "qoida", "правил"):
        return "rules", {}
    if _has(t, "бекор", "bekor", "отмен", "cancel"):
        return "cancel", {}
    if _has(t, "нега", "nega", "почему", "why", "сабаб"):
        return "explain_last", {"question": text}
    plan = re.search(r"(.+?)\s+(?:учун|uchun|для)\s+(?:буюртма|buyurtma|заказ)", text, re.IGNORECASE)
    if plan and _has(t, "тайёрла", "tayyorla", "тузиб", "подготов", "сделай"):
        return "supplier_plan", {"supplier": plan.group(1).strip()}
    if _has(t, "тугаяпти", "тугайди", "тақчил", "етишмай", "tugayapti", "tanqis", "заканчива", "дефицит", "run out"):
        return "shortages", {"supplier": None}
    if _has(t, "excel", "файл", "fayl", "буюртма юбор"):
        return "start_upload", {}
    codes = [c for c in _CODE.findall(text) if not c.isdigit() or len(c) > 4]
    if codes:
        qty = _QTY.search(text)
        if qty or _has(t, "олсак", "олиш", "olsak", "olish", "купить", "заказать", "керакми"):
            n = float(qty.group(1)) if qty else None
            return "check_items", {"items": [{"item": c, "qty": n} for c in codes], "supplier": None}
        return "item_status", {"items": codes}
    left = re.search(r"^(.+?)\s*(?:\bдан|\bdan|\bнинг|\bning)?\s+(?:қанча|qancha|сколько|нечта)\b.*(?:қолди|qoldi|остал|бор|bor)",
                     text, re.IGNORECASE)
    if left and left.group(1).strip():  # «ДЕМО соат A1 дан қанча қолди?» — a name, no code
        return "item_status", {"items": [left.group(1).strip()]}
    return "help", {}


def clean_args(action: str, args: Any, message: str) -> dict[str, Any]:
    """Only the shapes each action takes; names must appear in the message (never invented by the AI). Pure."""
    args = args if isinstance(args, dict) else {}
    low = message.lower()

    def written(v: Any) -> str | None:
        s = str(v or "").strip()
        return s if s and s.lower() in low else None

    out: dict[str, Any] = {}
    if action in ("item_status",):
        out["items"] = [w for w in (written(x) for x in (args.get("items") or [])[:10]) if w]
    elif action == "check_items":
        items = []
        for x in (args.get("items") or [])[:20]:
            x = x if isinstance(x, dict) else {"item": x}
            name = written(x.get("item"))
            qty = x.get("qty")
            try:
                qty = float(qty) if qty not in (None, "") else None
            except (TypeError, ValueError):
                qty = None
            if name and (qty is None or (qty > 0 and f"{qty:g}" in re.sub(r"[ ,]", "", message))):
                items.append({"item": name, "qty": qty})
        out["items"], out["supplier"] = items, written(args.get("supplier"))
    elif action in ("shortages", "supplier_plan"):
        out["supplier"] = written(args.get("supplier"))
    elif action in ("explain_last", "ask"):
        out["question"] = message
    return out


async def route(message: str, role: str) -> tuple[str, dict[str, Any], str]:
    """(action, args, «ai» / «keywords»)."""
    names = allowed_actions(role)
    try:
        data, _model = await llm.complete(ROUTER % catalogue(names), f"MESSAGE:\n<<<\n{message[:1500]}\n>>>",
                                          as_json=True, max_tokens=300)
        action = data.get("action")
        if action in names:
            return action, clean_args(action, data.get("args"), message), "ai"
    except llm.LLMUnavailable:
        pass
    action, args = fallback_route(message, role)
    if action not in names:
        action, args = "help", {}
    return action, args, "keywords"


# ------------------------------------------------------------------------------------------------ items (pure)

def find_items(query: str, snap: Any) -> tuple[list[str], list[str]]:
    """(matched codes, candidates when ambiguous): SAP code (any case / spaces), an exact unique name, else a unique
    product whose name has every word of the query. Pure."""
    from aipro.mapping import name_key, norm_code

    q = query.strip()
    by_code = {norm_code(c): c for c in snap.items}
    if norm_code(q) in by_code:
        return [by_code[norm_code(q)]], []
    if name_key(q) in snap.names:
        return [snap.names[name_key(q)]], []
    words = [w for w in re.split(r"\s+", q.lower()) if len(w) > 1]
    hits = [c for c, i in snap.items.items() if words and all(w in i.name.lower() for w in words)]
    if len(hits) == 1:
        return hits, []
    return [], sorted(hits)[:8]


def status_text(code: str, snap: Any, pol: Any) -> str:
    from aipro import demand, engine

    item = snap.items[code]
    abc = item.abc or demand.abc_classes(snap.items).get(code, "C")
    p = engine.plan_item(item, snap, pol, abc)
    inbound = sorted((l.due, l.qty) for l in snap.po_lines if l.item_code == code and l.qty > 0 and l.due)
    whs = "; ".join(f"{w}: {q:g}" for w, q in sorted(item.by_whs.items()) if q) or "—"
    parts = [f"<b>{escape(code)}</b> {escape(item.name[:60])}",
             f"омборда {item.on_hand:g} ({escape(whs)})" + (f", носоз {item.faulty:g}" if item.faulty else ""),
             f"йўлда {p.I:g}" + (f" (биринчиси {inbound[0][0]:%d.%m})" if inbound else ""),
             f"мижоз буюртмаси {p.F:g}", f"кунига ~{p.rate:.2f} сотилади",
             f"қопланиш {p.days_cover:.0f} кун" if p.days_cover is not None else "сотув йўқ"]
    if p.shortage_date:
        parts.append(f"⚠️ {p.shortage_date:%d.%m} дан ~{p.shortfall_before_arrival:.0f} дона етмайди")
    if p.raw_need > 0:
        parts.append(f"ҳозир буюртма қилинса, эҳтиёж ~{p.raw_need:.0f} дона ({p.arrival:%d.%m} гача келади)")
    return " · ".join(parts)


def supplier_lines(snap: Any, pol: Any, card: str) -> list[Any]:
    """AIPRO's own order for one supplier: its items that need buying, at the MOQ / pack-rounded need. Pure."""
    from aipro import demand, engine
    from aipro.models import OrderLine

    computed = demand.abc_classes(snap.items)
    abc = {c: i.abc or computed.get(c, "C") for c, i in snap.items.items()}
    plans = engine.additional_items(snap, pol, abc, [card], set(), engine.BASE)
    lines = []
    for n, p in enumerate(plans, start=2):
        qty = engine.suggested_qty(p)
        if qty > 0:
            lines.append(OrderLine(n, str(n - 1), p.item_code, name=snap.items[p.item_code].name, qty=qty,
                                   currency="USD"))
    return lines


# ------------------------------------------------------------------------------------------------ data

_CACHE: dict[str, Any] = {}


async def snapshot_now(run_id: uuid.UUID | None) -> tuple[Any, Any]:
    """The snapshot (kept 5 minutes — a conversation asks several things) and the policy."""
    from aipro import policy, snapshot

    if _CACHE.get("at", 0) < time.monotonic() - 300:
        _CACHE.update(snap=await snapshot.load(run_id, with_cash=False), at=time.monotonic())
    return _CACHE["snap"], await policy.load()


async def resolve_supplier(text: str | None) -> tuple[str, str] | None:
    from aipro import mgmg

    if not text:
        return None
    found = await mgmg.suppliers_named(text)
    if len(found) == 1:
        return found[0]
    exact = [f for f in found if f[0].lower() == text.lower() or f[1].lower() == text.lower()]
    if exact:
        return exact[0]
    if not found and re.fullmatch(r"[A-Za-z0-9_-]+", text):
        return text, text  # a CardCode written as is
    return None


async def create_run(chat: int, role: str, lines: list[Any], supplier: str, codes: list[str], label: str) -> str:
    """An analysis run made by AIPRO itself (no file): analysed and delivered like an uploaded order."""
    from aipro import store
    from aipro.db import fetch_one

    row = await fetch_one(
        """INSERT INTO aipro_runs (uploader_telegram_id, uploader_role, step, file_name, supplier, supplier_codes)
           VALUES (%s, %s, 'analyse', %s, %s, %s) RETURNING id""", (chat, role, label, supplier, codes))
    rid = str(row["id"])
    await store.update(rid, lines=store.lines_to_json(lines), totals={"has_currency": True, "made_by": label})
    return rid


# ------------------------------------------------------------------------------------------------ actions

async def _say(chat: int, text: str, keyboard: dict | None = None) -> None:
    async with TelegramBot() as bot:
        await bot.send_message(text, chat_id=str(chat), reply_markup=keyboard)


async def _latest(chat: int, role: str, status: tuple[str, ...]) -> dict[str, Any] | None:
    from aipro.db import fetch_one

    if role == DIRECTOR_ROLE:
        return await fetch_one("SELECT * FROM aipro_runs WHERE status = ANY(%s) ORDER BY coalesce(analysed_at, "
                               "created_at) DESC LIMIT 1", (list(status),))
    return await fetch_one("SELECT * FROM aipro_runs WHERE status = ANY(%s) AND uploader_telegram_id = %s "
                           "ORDER BY coalesce(analysed_at, created_at) DESC LIMIT 1", (list(status), chat))


def run_facts(run: dict[str, Any]) -> dict[str, Any]:
    """What the AI may see of a stored run: no customer refs, cash or people. Pure."""
    from aipro import engine

    rows = []
    for r in (run.get("results") or [])[:40]:
        rows.append({"item": r.get("item_code"), "name": (r.get("item_name") or "")[:60], "decision": r.get("decision"),
                     "requested": r.get("requested_units"), "recommended": r.get("qty"),
                     "reasons": [engine.REASONS.get(x, x) for x in (r.get("reasons") or [])[:4]],
                     "evidence": {k: v for k, v in (r.get("evidence") or {}).items()
                                  if k in ("F", "U", "SS", "S", "I", "need", "lead_days", "rate_per_day")}})
    return {"supplier": run.get("supplier"), "company": run.get("company"), "lines": rows}


async def _answer(question: str, facts: dict[str, Any]) -> str | None:
    from aipro import ai

    given = json.dumps(facts, ensure_ascii=False, default=str)
    try:
        text, _m = await llm.complete(ANSWER, f"FACTS:\n{given}\n\nQUESTION:\n{question[:800]}", as_json=False,
                                      max_tokens=500, temperature=0.3)
    except llm.LLMUnavailable:
        return None
    return text if text and ai.numbers_ok(text, given + question) else None


async def act(action: str, args: dict[str, Any], employee: dict[str, Any], message: dict[str, Any],
              run_id: uuid.UUID) -> str:
    from aipro import commands, flow, knowledge

    chat, role = int(employee["telegram_user_id"]), employee.get("role") or ""
    if action == "help":
        await _say(chat, HELP)
        return "agent_help"
    if action in ("start_upload", "cancel"):
        return await flow.handle_message(employee, {"text": "/xarid" if action == "start_upload" else "/bekor"},
                                         run_id) or "agent_nothing_to_cancel"
    if action in ("results", "proposals", "rules", "knowledge"):
        cmd = {"results": "/natija", "proposals": "/taklif", "rules": "/qoida", "knowledge": "/bilim"}[action]
        return await commands.handle_message(employee, {"text": cmd}, run_id) or "agent_command"
    if action in ("approve_last", "reject_last"):
        run = await _latest(chat, role, ("analysed",))
        if run is None:
            await _say(chat, "Тасдиқ кутаётган таҳлил йўқ.")
            return "agent_no_run"
        fake = {"id": "", "from": {"id": chat}, "message": {}}
        verb = "a" if action == "approve_last" else "r"
        await _say(chat, f"{'⏳ Тасдиқланмоқда' if verb == 'a' else 'Рад этилмоқда'}: "
                         f"{escape(run.get('supplier') or 'AIPRO таҳлили')} ({run['analysed_at']:%d.%m %H:%M})")
        return await flow.handle_callback("aip", f"{verb}:{run['id']}", fake, run_id) or "agent_decided"

    if action in ("ask",):
        passages = await knowledge.search(args.get("question") or "")
        facts = {"knowledge": [{"title": p["title"], "passage": p["passage"]} for p in passages]}
        text = await _answer(args.get("question") or "", facts) if passages else None
        if text is None:
            text = ("Тасдиқланган ҳужжатлардан жавоб топилмади." if not passages else
                    f"📚 {escape(passages[0]['title'])}: {escape(re.sub(r'<[^>]+>', '', passages[0]['passage']))}")
        await _say(chat, escape(text) if not text.startswith(("📚", "Тасдиқ")) else text)
        return "agent_ask"
    if action == "explain_last":
        run = await _latest(chat, role, ("analysed", "approved", "rejected"))
        if run is None or not run.get("results"):
            await _say(chat, "Ҳали таҳлил йўқ. Буюртма файлини юборинг ёки «нималар тугаяпти?» деб сўранг.")
            return "agent_no_run"
        facts = run_facts(run)
        text = await _answer(args.get("question") or "", facts)
        if text is None:
            text = "\n".join(f"• {r['item']}: {r['decision']} {r['recommended'] if r['recommended'] is not None else ''}"
                             f" — {'; '.join(r['reasons'][:2])}" for r in facts["lines"][:15])
        await _say(chat, escape(text))
        return "agent_explain"

    snap, pol = await snapshot_now(run_id)
    if action == "item_status":
        out = []
        for q in args.get("items") or []:
            codes, maybe = find_items(q, snap)
            if codes:
                out.append(status_text(codes[0], snap, pol))
            elif maybe:
                out.append(f"«{escape(q)}» — қайси бири? " + ", ".join(escape(c) for c in maybe))
            else:
                out.append(f"«{escape(q)}» SAP'да топилмади.")
        await _say(chat, "\n".join(out) or "Қайси товар? Кодини ёки номини ёзинг.")
        return "agent_item_status"
    if action == "shortages":
        from aipro import watch

        sup = await resolve_supplier(args.get("supplier"))
        rows = watch.digest_rows(snap, pol, top=40)
        if sup:
            rows = [p for p in rows if sup[0] in snap.items[p.item_code].suppliers]
        if not rows:
            await _say(chat, "✅ Яқин орада тугайдиган товар кўринмаяпти.")
            return "agent_shortages"
        text = watch.digest_text(rows[:15], snap)
        await _say(chat, text + "\nБуюртма тайёрлайми? «<етказиб берувчи> учун буюртма тайёрла» деб ёзинг.")
        return "agent_shortages"
    if action == "supplier_plan":
        sup = await resolve_supplier(args.get("supplier"))
        if sup is None:
            await _say(chat, "Қайси етказиб берувчи? Номини SAP'даги каби ёзинг.")
            return "agent_need_supplier"
        lines = supplier_lines(snap, pol, sup[0])
        if not lines:
            await _say(chat, f"{escape(sup[1])}: ҳозир буюртма керак бўлган товар йўқ.")
            return "agent_plan_empty"
        rid = await create_run(chat, role, lines, sup[1], [sup[0]], "AIPRO таклифи")
        await _say(chat, f"⏳ {escape(sup[1])} учун {len(lines)} та товардан буюртма тайёрлаяпман — таҳлил ва Excel келади.")
        flow._background(None, flow.analyse_and_deliver, rid, run_id)  # noqa: SLF001
        return "agent_supplier_plan"
    if action == "check_items":
        from aipro import engine
        from aipro.models import OrderLine

        lines, notes = [], []
        for n, x in enumerate(args.get("items") or [], start=2):
            codes, maybe = find_items(x["item"], snap)
            if not codes:
                notes.append(f"«{escape(x['item'])}» " + ("— қайси бири? " + ", ".join(maybe) if maybe else "топилмади"))
                continue
            qty = x.get("qty")
            if qty is None:
                p = engine.plan_item(snap.items[codes[0]], snap, pol, snap.items[codes[0]].abc or "C")
                moq, pack = pol.rules(codes[0], sorted(snap.items[codes[0]].suppliers))
                qty = engine.round_order(p.raw_need, moq, pack)
                if qty <= 0:
                    notes.append(status_text(codes[0], snap, pol) + " — ҳозир олиш керак эмас.")
                    continue
            lines.append(OrderLine(n, str(n - 1), codes[0], name=snap.items[codes[0]].name, qty=qty, currency="USD"))
        if notes:
            await _say(chat, "\n".join(notes))
        if not lines:
            return "agent_check_nothing"
        sup = await resolve_supplier(args.get("supplier"))
        rid = await create_run(chat, role, lines, sup[1] if sup else "", [sup[0]] if sup else [], "AIPRO суҳбат")
        await _say(chat, f"⏳ {len(lines)} та товарни текширяпман — таҳлил ва Excel келади.")
        flow._background(None, flow.analyse_and_deliver, rid, run_id)  # noqa: SLF001
        return "agent_check_items"
    await _say(chat, HELP)
    return "agent_help"


async def handle(employee: dict[str, Any], message: dict[str, Any], run_id: uuid.UUID) -> str:
    """Any message nothing else took: understood and acted on."""
    text = (message.get("text") or "").strip()
    if not text:
        await _say(int(employee["telegram_user_id"]), HELP)
        return "agent_help"
    action, args, how = await route(text, employee.get("role") or "")
    try:
        outcome = await act(action, args, employee, message, run_id)
    except Exception as exc:  # noqa: BLE001 — the person is told; the log keeps the type only
        log.error("Agent action {} failed: {}", action, type(exc).__name__)
        await _say(int(employee["telegram_user_id"]), "❗ Ҳозир бажариб бўлмади — бироздан кейин қайта ёзинг.")
        outcome = "agent_failed"
    await log_action(agent="aipro", action=f"agent_{action}", target_system="telegram", status="success",
                     run_id=run_id, mode="notify", payload={"routed_by": how, "outcome": outcome})
    return outcome
