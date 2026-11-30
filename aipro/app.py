"""aipro-api — AIPRO's own service: its Telegram bot's webhook, the 10-minute watch, /health.

    POST /telegram/webhook/{secret}   Telegram → AIPRO's bot (answered 200 at once; the work runs after)
    GET  /health                      Render's health check

At startup: the schema is applied, the bot's webhook and command list are set (when the public address, token and
secret are there), and the watch loop starts. Who may use the bot comes from mgmg-db (OPS Manager Bot's
registrations, read-only): the Director always, other roles only in AIPRO_UPLOAD_ROLES.
"""

from __future__ import annotations

import asyncio
import hmac
import uuid
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from aipro import admin, commands, db, flow, mgmg, watch
from aipro.config import settings
from aipro.log import setup_logging
from aipro.telegram import TelegramBot
from aipro.timeutil import now_local

log = setup_logging("aipro-api")
_TASKS: set[asyncio.Task] = set()
_SETUP: dict[str, str] = {"webhook": "not tried"}  # what Telegram said to setWebhook (its text carries no secret)

NOT_EMPLOYEE = "Бу бот ЭМЖИЕМ ходимлари учун. Аввал OPS Manager Bot орқали рўйхатдан ўтинг."
NOT_ALLOWED = "AIPRO фақат директор ва рухсат берилган ходимлар учун."
SWITCHED_OFF = ("AIPRO ҳозир ўчирилган (AIPRO_ENABLED). Директор буйруқлари ишлайди: /natija, /taklif, /qoida, "
                "/bilim.")
NOT_CONNECTED = ("⚠️ AIPRO ҳали SAP маълумотига уланмаган (MGMG_READER_URL ўрнатилмаган ёки ишламаяпти) — "
                 "шунинг учун сизни ҳам, товарларни ҳам кўра олмайди. IT га айтинг.")
FAILED = "❗ Хатолик юз берди — бироздан кейин қайта ёзинг."
HELP = ("📦 <b>AIPRO — харид буюртмаси таҳлили</b>\n/xarid — етказиб берувчининг буюртмасини (Excel) юбориш\n"
        "/bekor — бекор қилиш\nМаълумот файли (таклиф, фрахт, курс, CRM): .xlsx ни /manba изоҳи билан юборинг\n"
        "Директор: /natija — натижалар, /taklif — AIPRO таклифлари, /qoida — қоидалар, /bilim — билимлар")


def _keep(coro: Any) -> None:
    task = asyncio.create_task(coro)
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)


async def _say(chat: int, text: str) -> None:
    async with TelegramBot() as bot:
        await bot.send_message(text, chat_id=str(chat))


def gate(person: dict[str, Any] | None) -> str | None:
    """Why this person can't use AIPRO (the text to send), or None when they can. Pure."""
    if person is None or person.get("status") != "active":
        return NOT_EMPLOYEE
    if not flow.may_upload(person):
        return NOT_ALLOWED
    if not settings.aipro_enabled:
        return SWITCHED_OFF
    return None


async def handle_update(update: dict[str, Any]) -> str:
    """One Telegram update; never raises."""
    run_id = uuid.uuid4()
    try:
        await admin.ensure_loaded()
    except Exception as exc:  # noqa: BLE001 — own database down: what needs it fails below and says so
        log.warning("Switches not read: {}", type(exc).__name__)
    try:
        callback = update.get("callback_query")
        if callback:
            prefix, _, rest = str(callback.get("data") or "").partition(":")
            if prefix == admin.PREFIX:
                return await admin.handle_callback(rest, callback, run_id)
            if prefix == commands.PREFIX:
                return await commands.handle_callback(prefix, rest, callback, run_id) or "ignored"
            return await flow.handle_callback(prefix, rest, callback, run_id) or "ignored"
        message = update.get("message") or {}
        if (message.get("chat") or {}).get("type") != "private" or not (message.get("from") or {}).get("id"):
            return "ignored"
        chat = int(message["from"]["id"])
        done = await admin.handle_message(chat, message, run_id)  # works before mgmg-db is connected
        if done is not None:
            return done
        try:
            person = await mgmg.person(chat)
        except Exception as exc:  # noqa: BLE001 — never silent: the person is told why
            log.error("mgmg-db not readable: {}", type(exc).__name__)
            await _say(chat, admin.HELP if admin.is_admin(chat) else NOT_CONNECTED)
            return "not_connected"
        if person is not None:
            person = {**person, "access": await admin.access_of(chat)}
        if person is not None and person.get("status") == "active":
            employee = {"telegram_user_id": chat, "role": person["role"], "status": person["status"],
                        "access": person.get("access")}
            done = await commands.handle_message(employee, message, run_id)  # the Director's, also while off
            if done is not None:
                return done
        refusal = gate(person)
        if refusal:
            await _say(chat, admin.HELP if admin.is_admin(chat) else refusal)
            return "refused"
        employee = {"telegram_user_id": chat, "role": person["role"], "status": person["status"],
                    "access": person.get("access")}
        outcome = await flow.handle_message(employee, message, run_id)
        if outcome is None:
            from aipro import agent

            return await agent.handle(employee, message, run_id)  # own words → an action (AI, else keywords)
        return outcome
    except Exception as exc:  # noqa: BLE001 — Telegram gets its 200 anyway; the log keeps the type only
        log.error("Update failed: {}", type(exc).__name__)
        chat_id = ((update.get("message") or {}).get("from") or {}).get("id") or (
            (update.get("callback_query") or {}).get("from") or {}).get("id")
        if chat_id:
            try:
                await _say(int(chat_id), FAILED)
            except Exception:  # noqa: BLE001
                pass
        return "failed"


async def _watch_loop() -> None:
    while True:
        await asyncio.sleep(600)
        await _ensure_webhook()
        try:
            await admin.ensure_loaded()  # not read → no round: a switch set to off must never be ignored
            await watch.tick(now_local())
        except Exception as exc:  # noqa: BLE001 — a missed round is retried in 10 minutes
            log.error("Watch failed: {}", type(exc).__name__)


async def _setup() -> None:
    for attempt in range(5):
        try:
            await db.apply_schema()
            break
        except Exception as exc:  # noqa: BLE001
            log.error("Schema apply failed (try {}): {}", attempt + 1, type(exc).__name__)
            await asyncio.sleep(10 * (attempt + 1))
    await _ensure_webhook()


async def _ensure_webhook() -> None:
    """Sets AIPRO's webhook; checked again every 10 minutes, so a refused or removed one doesn't stay unnoticed. An
    address that belongs to someone else is never taken over (that bot is used by another service)."""
    secret = settings.webhook_token
    if settings.base_url and secret and settings.aipro_telegram_bot_token.get_secret_value():
        try:
            async with TelegramBot() as bot:
                url = f"{settings.base_url}/telegram/webhook/{secret}"
                current = str((await bot.webhook_info()).get("url") or "")
                if current and not current.startswith(settings.base_url + "/"):
                    _SETUP["webhook"] = "another service's webhook is on this bot"
                    log.error("This bot has another service's webhook")
                    return
                if current == url and _SETUP["webhook"] == "ok":
                    return
                await bot.set_webhook(url, secret)
                await bot.set_commands()
            _SETUP["webhook"] = "ok"
            log.info("Telegram webhook set")
        except Exception as exc:  # noqa: BLE001
            _SETUP["webhook"] = str(exc)[:160] if type(exc).__name__ == "TelegramError" else type(exc).__name__
            log.error("Telegram webhook not set: {}", type(exc).__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):  # noqa: ANN201
    _keep(_setup())
    loop = asyncio.create_task(_watch_loop())
    yield
    loop.cancel()
    await mgmg.close_pool()
    await db.close_pool()


app = FastAPI(title="aipro-api", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/health")
async def health() -> dict[str, Any]:
    ok = True
    try:
        await db.fetch_one("SELECT 1 AS x")
    except Exception:  # noqa: BLE001
        ok = False
    return {"status": "ok", "database": ok, "enabled": settings.aipro_enabled}


@app.get("/health/check")
async def health_check() -> dict[str, Any]:
    """What is set up and what isn't — yes / no only, never a secret or a figure (to find why the bot is quiet)."""
    import os

    out: dict[str, Any] = {
        "commit": (os.environ.get("RENDER_GIT_COMMIT") or "")[:7], "enabled": settings.aipro_enabled,
        "bot_token_set": bool(settings.aipro_telegram_bot_token.get_secret_value()),
        "webhook_secret_set": bool(settings.aipro_webhook_secret.get_secret_value()),
        "public_url_known": bool(settings.base_url), "ai_key_set": bool(settings.openrouter_api_key.get_secret_value()),
        "mgmg_reader_set": bool(settings.mgmg_reader_url.get_secret_value()), "autopilot": settings.aipro_autopilot,
    }
    try:
        await db.fetch_one("SELECT 1 AS x")
        out["database"] = "ok"
    except Exception as exc:  # noqa: BLE001
        out["database"] = f"error: {type(exc).__name__}"
    try:
        out["director_found"] = bool(await mgmg.directors())
        push = await mgmg.latest_push()
        out["sap_last_push"] = push.isoformat() if push else None
        out["mgmg_reader"] = "ok"
    except Exception as exc:  # noqa: BLE001
        out["mgmg_reader"] = f"error: {type(exc).__name__}"
        out["mgmg_reader_why"] = await mgmg.probe()
    try:
        async with TelegramBot() as bot:
            info = await bot.webhook_info()
            me = await bot.me()
        expected = f"{settings.base_url}/telegram/webhook/{settings.webhook_token}"
        out["telegram"] = {"bot": me.get("username"), "bot_id": me.get("id"), "set_webhook": _SETUP["webhook"],
                           "webhook_ok": info.get("url") == expected, "webhook_set": bool(info.get("url")),
                           "pending_updates": info.get("pending_update_count"),
                           "last_error": info.get("last_error_message")}
    except Exception as exc:  # noqa: BLE001
        out["telegram"] = f"error: {type(exc).__name__}"
    return out


@app.post("/telegram/webhook/{secret}")
async def telegram_webhook(secret: str, request: Request) -> JSONResponse:
    expected = settings.webhook_token
    header = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not expected or not hmac.compare_digest(secret, expected) or not hmac.compare_digest(header, expected):
        return JSONResponse({"ok": False}, status_code=404)
    try:
        update = await request.json()
    except ValueError:
        return JSONResponse({"ok": True})
    _keep(handle_update(update))
    return JSONResponse({"ok": True})
