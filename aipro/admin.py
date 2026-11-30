"""AIPRO's technical admin (30.11.2026): set by Telegram ID in Render (``AIPRO_ADMIN_IDS``), like HARI's owners.

May: see what is connected and what fails, switch AIPRO / the autopilot / the weekly report, give and take away a
person's access. May NOT (the Director's order of 07.10.2026 «IT sees no company figures»): see stock, prices, debts,
workbooks or results, approve a purchase, change rules. Nothing this module sends to an admin carries a figure.

So that giving access never becomes a way to see figures oneself:
  * never to oneself, to another admin or to the role «it»; only to an active, registered employee;
  * the Director is told of every grant (with ⛔ to undo it) and of every switch-on, in the same transaction — if the
    Director can't be told, nothing is changed. Taking away and switching off always work.
An admin who is also the Director (or a permitted role) by OPS Manager Bot keeps that person's own rights.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from aipro import mgmg
from aipro.config import DIRECTOR_ROLE, settings
from aipro.db import execute, fetch_all, fetch_one, log_action, transaction
from aipro.log import setup_logging
from aipro.telegram import TelegramBot

log = setup_logging("aipro-admin")
PREFIX = "aia"
# key → (Uzbek name, the setting it overrides)
SWITCHES = {"enabled": ("AIPRO (харид маслаҳати)", "aipro_enabled"),
            "autopilot": ("Автопилот (эрталабки таклифлар)", "aipro_autopilot"),
            "weekly": ("Ҳафталик натижалар (душанба)", "aipro_measures_weekly")}
NO_DIRECTOR = "❗ Директорга хабар юбориб бўлмади — ўзгартирилмади. Аввал SAP базаси (MGMG_READER_URL) уланиши керак."
HELP = ("🛠 <b>AIPRO техник админи</b>\n/admin — ҳолат ва ёқиш/ўчириш\n/odamlar — кимда рухсат бор\n"
        "/ruxsat 123456789 — рухсат бериш (директорга хабар боради)\n/ruxsatsiz 123456789 — рухсатни олиш\n"
        "/id — Telegram рақамингиз\nКомпания рақамлари, таҳлиллар ва тасдиқлаш админга очилмайди.")
_loaded = False
_lock = asyncio.Lock()


# ------------------------------------------------------------------------------------------------ pure

def is_admin(telegram_id: int) -> bool:
    return telegram_id in settings.admin_ids


def grant_refusal(target: int, admin_id: int, person: dict[str, Any] | None) -> str | None:
    """Why this person can't be given access, or None. Pure."""
    if target == admin_id:
        return "Ўзингизга рухсат бера олмайсиз."
    if is_admin(target):
        return "Бошқа админга рухсат берилмайди."
    if person is None or person.get("status") != "active":
        return "Бу одам OPS Manager Bot'да рўйхатдан ўтмаган ёки фаол эмас."
    if person.get("role") == "it":
        return "IT'га рухсат берилмайди (директор буйруғи 07.10.2026)."
    if person.get("role") == DIRECTOR_ROLE:
        return "Директорда рухсат доим бор."
    return None


def parse_id(text: str) -> int | None:
    parts = text.split()
    return int(parts[1]) if len(parts) == 2 and parts[1].isdigit() and 5 <= len(parts[1]) <= 15 else None


# ------------------------------------------------------------------------------------------------ switches

async def ensure_loaded() -> None:
    """The switches set from the bot override Render's settings; read once at start (again after a failure)."""
    global _loaded
    if _loaded:
        return
    for r in await fetch_all("SELECT key, value FROM aipro_switches"):
        if r["key"] in SWITCHES:
            setattr(settings, SWITCHES[r["key"]][1], bool(r["value"]))
    _loaded = True


async def _tell_directors(text: str, keyboard: dict[str, Any] | None = None) -> int:
    """How many directors got the message (0 = none could be told)."""
    sent = 0
    try:
        for boss in await mgmg.directors():
            try:
                async with TelegramBot() as bot:
                    await bot.send_message(text, chat_id=str(boss), reply_markup=keyboard)
                sent += 1
            except Exception as exc:  # noqa: BLE001
                log.warning("Director not told: {}", type(exc).__name__)
    except Exception as exc:  # noqa: BLE001
        log.warning("Directors not read: {}", type(exc).__name__)
    return sent


class NotTold(Exception):
    """The Director couldn't be told: the change is rolled back."""


async def set_switch(key: str, on: bool, who: int, run_id: uuid.UUID) -> bool:
    """False = not changed (switching on needs the Director told)."""
    name, field = SWITCHES[key]
    text = f"🛠 AIPRO админи ({who}): <b>{name}</b> — {'ёқилди ✅' if on else 'ўчирилди ⛔'}"
    async with _lock:
        try:
            async with transaction() as cur:
                await cur.execute(
                    """INSERT INTO aipro_switches (key, value, set_by) VALUES (%s, %s, %s)
                       ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, set_by = EXCLUDED.set_by, set_at = now()""",
                    (key, on, who))
                if on and not await _tell_directors(text):
                    raise NotTold
        except NotTold:
            return False
        setattr(settings, field, on)
    if not on:
        await _tell_directors(text)
    await log_action(agent="aipro", action=f"admin_switch_{key}", target_system="postgres", status="success",
                     run_id=run_id, mode="write", payload={"on": on, "by": who})
    return True


# ------------------------------------------------------------------------------------------------ access

async def access_of(telegram_id: int) -> str | None:
    row = await fetch_one("SELECT status FROM aipro_access WHERE telegram_user_id = %s", (telegram_id,))
    return row["status"] if row else None


async def person(telegram_id: int) -> dict[str, Any] | None:
    """mgmg-db's person with AIPRO's own access mark (granted / blocked / none)."""
    p = await mgmg.person(telegram_id)
    return None if p is None else {**p, "access": await access_of(telegram_id)}


async def may_receive(telegram_id: int) -> dict[str, Any] | None:
    """The person if they may still get AIPRO's answers now (access taken away or employee removed → None)."""
    from aipro import flow

    try:
        p = await person(telegram_id)
    except Exception as exc:  # noqa: BLE001 — can't be checked = not sent
        log.warning("Access not checked: {}", type(exc).__name__)
        return None
    return p if p is not None and p.get("status") == "active" and flow.may_upload(p) else None


async def _set_access(target: int, status: str, who: int) -> None:
    await execute(
        """INSERT INTO aipro_access (telegram_user_id, status, set_by) VALUES (%s, %s, %s)
           ON CONFLICT (telegram_user_id) DO UPDATE SET status = EXCLUDED.status, set_by = EXCLUDED.set_by,
           set_at = now()""", (target, status, who))


async def grant(target: int, who: int, run_id: uuid.UUID) -> str:
    try:
        p = await mgmg.person(target)
    except Exception:  # noqa: BLE001
        return NO_DIRECTOR
    refusal = grant_refusal(target, who, p)
    if refusal:
        return f"❗ {refusal}"
    keyboard = {"inline_keyboard": [[{"text": "⛔ Рухсатни олиш", "callback_data": f"{PREFIX}:x:{target}"}]]}
    try:
        async with transaction() as cur:
            await cur.execute(
                """INSERT INTO aipro_access (telegram_user_id, status, set_by) VALUES (%s, 'granted', %s)
                   ON CONFLICT (telegram_user_id) DO UPDATE SET status = 'granted', set_by = EXCLUDED.set_by,
                   set_at = now()""", (target, who))
            if not await _tell_directors(f"🛠 AIPRO админи ({who}) рухсат берди: {target} (роли: {p['role']}). "
                                         "У энди буюртма таҳлилларини кўра олади.", keyboard):
                raise NotTold
    except NotTold:
        return NO_DIRECTOR
    await log_action(agent="aipro", action="admin_grant", target_system="postgres", status="success", run_id=run_id,
                     target_ref=str(target), mode="write", payload={"by": who})
    return f"✅ {target} га рухсат берилди. Директорга хабар юборилди."


async def revoke(target: int, who: int, run_id: uuid.UUID) -> str:
    try:
        p = await mgmg.person(target)
    except Exception:  # noqa: BLE001 — taking away never waits for mgmg-db
        p = None
    if p is not None and p.get("role") == DIRECTOR_ROLE:
        return "❗ Директорнинг рухсати олинмайди."
    await _set_access(target, "blocked", who)
    await execute("UPDATE aipro_runs SET status = 'cancelled' WHERE uploader_telegram_id = %s AND status = 'collecting'",
                  (target,))
    await log_action(agent="aipro", action="admin_revoke", target_system="postgres", status="success", run_id=run_id,
                     target_ref=str(target), mode="write", payload={"by": who})
    return f"⛔ {target} нинг рухсати олинди."


# ------------------------------------------------------------------------------------------------ screens (no figures)

def panel_keyboard() -> dict[str, Any]:
    rows = []
    for key, (name, field) in SWITCHES.items():
        on = bool(getattr(settings, field))
        rows.append([{"text": f"{'⛔ Ўчириш' if on else '✅ Ёқиш'}: {name}",
                      "callback_data": f"{PREFIX}:s:{key}:{0 if on else 1}"}])
    return {"inline_keyboard": rows}


def panel_text(check: dict[str, Any], failures: list[dict[str, Any]]) -> str:
    """Technical state in words: connections and error counts only. Pure."""
    def mark(ok: Any) -> str:
        return "✅" if ok else "❌"

    tg = check.get("telegram")
    reader_ok = check.get("mgmg_reader") == "ok"
    lines = ["🛠 <b>AIPRO ҳолати</b>", f"версия: {check.get('commit') or '—'}",
             f"{mark(check.get('database') == 'ok')} ўз базаси (aipro-db)",
             f"{mark(reader_ok)} SAP базаси (mgmg-db)" + ("" if reader_ok else f" — {check.get('mgmg_reader_why') or '—'}"),
             f"{mark(isinstance(tg, dict) and tg.get('webhook_ok'))} Telegram webhook",
             f"{mark(check.get('ai_key_set'))} AI калити (OPENROUTER_API_KEY)"]
    if reader_ok:
        lines.append(f"{mark(check.get('director_found'))} директор топилди")
        lines.append(f"SAP охирги янгиланиш: {str(check.get('sap_last_push') or '—')[:16].replace('T', ' ')} (UTC)")
    lines += [f"{mark(getattr(settings, f))} {n}" for n, f in SWITCHES.values()]
    if failures:
        lines.append("24 соатдаги хатолар: " + ", ".join(f"{r['action']} — {r['n']}" for r in failures))
    else:
        lines.append("24 соатда хато йўқ")
    return "\n".join(lines)


async def _panel(chat: int) -> None:
    from aipro import app

    check = await app.health_check()
    failures = await fetch_all(
        """SELECT action, count(*) AS n FROM aipro_actions WHERE status = 'failure'
           AND occurred_at > now() - interval '24 hours' GROUP BY action ORDER BY n DESC LIMIT 10""")
    async with TelegramBot() as bot:
        await bot.send_message(panel_text(check, failures), chat_id=str(chat), reply_markup=panel_keyboard())


async def _people() -> str:
    rows = await fetch_all("SELECT telegram_user_id, status, set_at FROM aipro_access ORDER BY set_at DESC LIMIT 50")
    lines = ["👥 <b>AIPRO рухсатлари</b>", "Директор — доим.",
             "Роллар (Render, AIPRO_UPLOAD_ROLES): " + (settings.aipro_upload_roles or "йўқ")]
    lines += [f"{'✅' if r['status'] == 'granted' else '⛔'} {r['telegram_user_id']} ({r['set_at']:%d.%m.%Y})"
              for r in rows] or ["Алоҳида рухсат берилмаган."]
    return "\n".join(lines)


async def _say(chat: int, text: str) -> None:
    async with TelegramBot() as bot:
        await bot.send_message(text, chat_id=str(chat))


async def handle_message(chat: int, message: dict[str, Any], run_id: uuid.UUID) -> str | None:
    """/id for anyone (their own number only); the admin's commands; None for anything else."""
    text = (message.get("text") or "").strip()
    cmd = text.split(maxsplit=1)[0].lower().split("@")[0] if text.startswith("/") else ""
    if cmd == "/id":
        await _say(chat, f"Сизнинг Telegram рақамингиз: <code>{chat}</code>")
        return "id"
    if cmd not in ("/admin", "/odamlar", "/ruxsat", "/ruxsatsiz"):
        return None
    if not is_admin(chat):
        await _say(chat, "Бу буйруқ фақат AIPRO админи учун.")
        return "admin_refused"
    if cmd == "/admin":
        await _panel(chat)
        return "admin_panel"
    if cmd == "/odamlar":
        await _say(chat, await _people())
        return "admin_people"
    target = parse_id(text)
    if target is None:
        await _say(chat, f"Telegram рақами билан ёзинг: {cmd} 123456789 (одам ботга /id деб ёзса, рақамини кўради).")
        return "admin_bad_id"
    await _say(chat, await (grant if cmd == "/ruxsat" else revoke)(target, chat, run_id))
    return "admin_grant" if cmd == "/ruxsat" else "admin_revoke"


async def handle_callback(rest: str, callback: dict[str, Any], run_id: uuid.UUID) -> str:
    clicker = int((callback.get("from") or {}).get("id") or 0)
    parts = rest.split(":")
    message = callback.get("message") or {}
    chat, mid = str((message.get("chat") or {}).get("id")), message.get("message_id")
    async with TelegramBot() as bot:
        if parts[0] == "x" and len(parts) == 2 and parts[1].isdigit():  # the Director's ⛔ under a grant
            p = await mgmg.person(clicker)
            if p is None or p.get("status") != "active" or p.get("role") != DIRECTOR_ROLE:
                await bot.answer_callback(callback.get("id", ""), "Фақат директор")
                return "admin_unauthorized"
            note = await revoke(int(parts[1]), clicker, run_id)
            await bot.answer_callback(callback.get("id", ""), note)
            await bot.edit_message(chat, mid, note, reply_markup={"inline_keyboard": []})
            return "admin_revoked_by_director"
        if not is_admin(clicker):
            await bot.answer_callback(callback.get("id", ""), "Рухсат йўқ")
            return "admin_unauthorized"
        if parts[0] == "s" and len(parts) == 3 and parts[1] in SWITCHES and parts[2] in ("0", "1"):
            done = await set_switch(parts[1], parts[2] == "1", clicker, run_id)
            await bot.answer_callback(callback.get("id", ""), "✅ Бажарилди" if done else "❗ Ўзгартирилмади")
            if not done:
                await bot.send_message(NO_DIRECTOR, chat_id=str(clicker))
                return "admin_switch_refused"
            await bot.edit_message(chat, mid, "🛠 AIPRO:\n" + "\n".join(
                f"{'✅' if getattr(settings, f) else '⛔'} {n}" for n, f in SWITCHES.values()),
                reply_markup=panel_keyboard())
            return "admin_switched"
        await bot.answer_callback(callback.get("id", ""), "Номаълум амал")
        return "admin_unknown"
