"""The Director's commands in AIPRO's bot (they work while AIPRO is switched off too — none of them advises a purchase):

  /natija   business results (measures.py): a short text + a workbook with the backtest
  /taklif   AIPRO's open policy proposals, each with ✅ Қабул / ❌ Рад (proposals.py)
  /qoida    the rules as a workbook to edit and send back (rules.py)

Buttons: ``aiq:<action>:<arg>``. Only the active Director (mgmg-db) may press them.
"""

from __future__ import annotations

import uuid
from typing import Any

from aipro import mgmg
from aipro.config import DIRECTOR_ROLE
from aipro.db import log_action
from aipro.log import setup_logging
from aipro.telegram import TelegramBot, escape

log = setup_logging("aipro-commands")
PREFIX = "aiq"
ONLY_DIRECTOR = "Бу буйруқ фақат директор учун."


def _cmd(message: dict[str, Any]) -> tuple[str, str]:
    text = (message.get("text") or message.get("caption") or "").strip()
    if not text.startswith("/"):
        return "", text
    head, _, rest = text.partition(" ")
    return head.lower().split("@")[0], rest.strip()


async def _say(chat: int, text: str, keyboard: dict[str, Any] | None = None) -> None:
    async with TelegramBot() as bot:
        await bot.send_message(text, chat_id=str(chat), reply_markup=keyboard)


async def _natija(chat: int, run_id: uuid.UUID) -> None:
    from aipro import measures

    try:
        summary, content = await measures.report(run_id)
        async with TelegramBot() as bot:
            await bot.send_file(content, "AIPRO_natija.xlsx", str(chat))
            await bot.send_message(summary, chat_id=str(chat))
        await log_action(agent="aipro", action="aipro_measures", target_system="telegram", status="success",
                         run_id=run_id, mode="notify")
    except Exception as exc:  # noqa: BLE001
        log.error("Measures failed: {}", type(exc).__name__)
        await _say(chat, "❗ Натижаларни ҳисоблаб бўлмади — бироздан кейин қайта уриниб кўринг.")


async def _draft_po(run_id: str, who: int, run_uuid: uuid.UUID) -> None:
    from aipro import draft_po

    try:
        text = await draft_po.make(run_id, who, run_uuid)
    except draft_po.DraftError as exc:
        text = f"❗ {exc.text}"
    except Exception as exc:  # noqa: BLE001
        log.error("Draft PO failed: {}", type(exc).__name__)
        text = "❗ PO лойиҳасини яратиб бўлмади."
    await _say(who, escape(text))


async def _bilim(chat: int, message: dict[str, Any]) -> str:
    """/bilim alone: the approved documents; with a document: add it as a draft for review."""
    from aipro import knowledge

    doc = message.get("document")
    if not doc:
        rows = await knowledge.listing()
        await _say(chat, ("📚 <b>Билимлар базаси</b> (тасдиқланган, амалдаги)\n" + "\n".join(
            f"• {escape(r['title'])} — {r['kind']}, v{r['version']}, {escape(r['owner'])}" for r in rows))
            if rows else "📚 Билимлар базаси бўш. Ҳужжатни изоҳ билан юборинг:\n"
                         "/bilim Номи | тури | эгаси | амал қилиш санаси | тугаш санаси")
        return "aipro_knowledge_listed"
    try:
        fields = knowledge.parse_caption(message.get("caption") or "")
        async with TelegramBot() as bot:
            content = await bot.download_file(doc.get("file_id", ""), max_bytes=5_000_000)
        text = knowledge.extract(content, doc.get("file_name") or "")
    except knowledge.KnowledgeError as exc:
        await _say(chat, f"❗ {escape(str(exc))}")
        return "aipro_knowledge_refused"
    row = await knowledge.add(fields, text, doc.get("file_name") or "", chat)
    keyboard = {"inline_keyboard": [[{"text": "✅ Тасдиқлаш", "callback_data": f"{PREFIX}:ky:{row['id']}"},
                                     {"text": "❌ Рад", "callback_data": f"{PREFIX}:kn:{row['id']}"}]]}
    await _say(chat, f"📚 «{escape(fields['title'])}» v{row['version']} ({fields['kind']}, {escape(fields['owner'])}): "
                     f"{len(text):,} белги ўқилди.\nБошланиши: {escape(text[:300])}…\nБазага қўшилсинми?", keyboard)
    return "aipro_knowledge_draft"


def sources_caption(message: dict[str, Any]) -> bool:
    from aipro.sources import is_source_caption

    return is_source_caption(message.get("caption") or "")


def proposal_keyboard(pid: int) -> dict[str, Any]:
    return {"inline_keyboard": [[{"text": "✅ Қабул", "callback_data": f"{PREFIX}:y:{pid}"},
                                 {"text": "❌ Рад", "callback_data": f"{PREFIX}:n:{pid}"}]]}


async def _taklif(chat: int) -> str:
    from aipro import proposals

    rows = await proposals.open_list()
    if not rows:
        await _say(chat, "Ҳозир AIPRO таклифи йўқ.")
        return "aipro_no_proposals"
    for r in rows[:20]:
        kind = proposals.KIND_UZ.get(r["kind"], r["kind"])
        await _say(chat, f"💡 <b>{escape(kind)}</b>\n{escape(proposals.describe(r))}\n"
                         "Қабул қилинса — сиёсатнинг янги версияси (олдингиси сақланади).", proposal_keyboard(r["id"]))
    return "aipro_proposals_listed"


async def handle_message(employee: dict[str, Any], message: dict[str, Any], run_id: uuid.UUID) -> str | None:
    """The Director's commands and the rules workbook sent back; None for anything else."""
    from aipro import flow, rules

    cmd, _rest = _cmd(message)
    chat = int(employee["telegram_user_id"])
    is_director = employee.get("role") == DIRECTOR_ROLE
    if cmd == "/bilim" and is_director:
        return await _bilim(chat, message)
    if cmd in ("/natija", "/taklif", "/qoida", "/bilim"):
        if not is_director:
            await _say(chat, ONLY_DIRECTOR)
            return "aipro_command_refused"
        if cmd == "/natija":
            await _say(chat, "⏳ Натижалар ҳисобланмоқда…")
            flow._background(None, _natija, chat, run_id)  # noqa: SLF001
            return "aipro_measures_started"
        if cmd == "/taklif":
            return await _taklif(chat)
        return await rules.send(chat, run_id)
    if message.get("document") and sources_caption(message):
        from aipro import sources
        from aipro.flow import may_upload

        if not (is_director or may_upload(employee)):
            await _say(chat, "Маълумот файлини фақат директор ва рухсат берилганлар юборади.")
            return "aipro_command_refused"
        return await sources.take(chat, message["document"], run_id)
    if is_director and message.get("document") and rules.is_rules_file(message["document"]):
        return await rules.take(chat, message["document"], run_id)
    return None


async def handle_callback(prefix: str, rest: str, callback: dict[str, Any], run_id: uuid.UUID) -> str | None:
    if prefix != PREFIX:
        return None
    from aipro import proposals, rules

    clicker = (callback.get("from") or {}).get("id")
    who = await mgmg.person(int(clicker)) if clicker else None
    director = who is not None and who.get("status") == "active" and who.get("role") == DIRECTOR_ROLE
    action, _, arg = rest.partition(":")
    permitted = director
    if not director and action in ("sy", "sn") and who is not None and who.get("status") == "active":
        from aipro import admin
        from aipro.flow import may_upload

        permitted = may_upload({**who, "access": await admin.access_of(int(clicker))})  # their own data file only
    async with TelegramBot() as bot:
        if not permitted:
            await bot.answer_callback(callback.get("id", ""), ONLY_DIRECTOR)
            return "aipro_unauthorized"
        message = callback.get("message") or {}
        chat, mid = str((message.get("chat") or {}).get("id")), message.get("message_id")
        if action in ("y", "n") and arg.isdigit():
            status, version = await proposals.decide(int(arg), action == "y", int(clicker))
            note = {"accepted": "✅ Қабул қилинди" + (f" — сиёсат v{version}" if version else ""),
                    "rejected": "❌ Рад этилди"}.get(status, "Бу таклиф ёпилган")
            await bot.answer_callback(callback.get("id", ""), note)
            await bot.edit_message(chat, mid, escape(message.get("text") or "") + f"\n{note}",
                                   reply_markup={"inline_keyboard": []})
            await log_action(agent="aipro", action=f"aipro_proposal_{status}", target_system="postgres",
                             status="success", run_id=run_id, mode="write")
            return f"aipro_proposal_{status}"
        if action in ("ry", "rn"):
            return await rules.decide(arg, action == "ry", int(clicker), callback, bot, run_id)
        if action in ("sy", "sn"):
            from aipro import sources

            status = await sources.decide(arg, action == "sy", int(clicker), director)
            note = {"saved": "✅ Сақланди", "cancelled": "❌ Бекор қилинди",
                    "not_yours": "Бу файлни бошқа одам юборган"}.get(status, "Ёпилган")
            if status in ("not_yours", "missing"):
                await bot.answer_callback(callback.get("id", ""), note)
                return f"aipro_source_{status}"
            await bot.answer_callback(callback.get("id", ""), note)
            await bot.edit_message(chat, mid, escape(message.get("text") or "") + f"\n{note}",
                                   reply_markup={"inline_keyboard": []})
            return f"aipro_source_{status}"
        if action in ("ky", "kn"):
            from aipro import knowledge

            status = await knowledge.decide(arg, action == "ky", int(clicker))
            note = {"approved": "✅ Билимлар базасига қўшилди", "rejected": "❌ Қўшилмади"}.get(status, "Ёпилган")
            await bot.answer_callback(callback.get("id", ""), note)
            await bot.edit_message(chat, mid, escape(message.get("text") or "") + f"\n{note}",
                                   reply_markup={"inline_keyboard": []})
            return f"aipro_knowledge_{status}"
        if action == "po":
            await bot.answer_callback(callback.get("id", ""), "⏳ Янги маълумот билан текширилмоқда…")
            from aipro import flow

            flow._background(None, _draft_po, arg, int(clicker), run_id)  # noqa: SLF001
            return "aipro_draft_po_started"
        await bot.answer_callback(callback.get("id", ""), "Номаълум амал")
        return "aipro_unknown"
