"""FastAPI receiver for the Telegram bots and SAP gateway pushes.

Runs as the ``api`` service in docker-compose (``mgmg-api`` on Render), behind
a reverse proxy.

Endpoints:
    GET  /health                                      liveness + dependency check
    POST /webhooks/telegram/admin/{secret}            Admin Bot (employee access decisions)
    POST /webhooks/telegram/ops/{secret}              OPS Manager Bot (task routing)
    POST /webhooks/sap-push/{secret}                  AR-aging snapshot pushed from the SAP gateway's machine
    POST /webhooks/sap-gateway-push/{tool}/{secret}   every other SAP gateway tool's raw snapshot
    POST /webhooks/sap-data/{dataset}/{secret}        a complete gateway tool's rows (docs/sap-gateway-tools.md)
    POST /webhooks/garmin-lead/{secret}               a lead from the Garmin AI bot (integrations/garmin/leads.py)
    GET  /db, /db/{table}                             read-only database viewer (db_viewer.py)
    GET  /f, /f/{place}, POST /f                      client complaints page behind the QR code (feedback_page.py)
    GET  /r, /r/garmin, /r/go/{branch}                Google review pages, their own QR codes (review_page.py)
    GET  /pulse, /pulse/api/*                         PULSE, the Boss's live dashboard (pulse_page.py)
    GET  /backup/{secret}                             backup status for the office script's -Check
    POST /backup/{secret}                             make an encrypted backup, answer its manifest (integrations/backup/)
    GET  /backup/{secret}/{file_id}                   fetch that encrypted file, once

Security:
    * Every webhook path carries a shared secret compared in constant time.
    * The two Telegram routes each check a DIFFERENT secret and each always
      construct ``TelegramBot`` with that specific bot's own token. Telegram
      can only edit a message using the same bot token that sent it, so
      mixing bots on one route would silently break message edits.

Run locally:
    uvicorn integrations.api.app:app --reload --port 8000
"""

from __future__ import annotations

import asyncio
import secrets
import traceback
import uuid
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask

from integrations.ai.openrouter_client import describe_openrouter_key
from integrations.api import db_viewer, feedback_page, pulse_page, review_page
from integrations.backup import dump as backup_dump
from integrations.common.config import settings
from integrations.common.db import close_pool, fetch_one, log_action
from integrations.common.logging_setup import setup_logging
from integrations.garmin import leads as garmin_leads
from integrations.org_bot import admin as org_admin
from integrations.org_bot import ops_manager as org_ops_manager
from integrations.org_bot import report_calendar
from integrations.pulse import data as pulse_data
from integrations.sap import push_handler as sap_push_handler
from integrations.telegram.bot import ack_soon

AGENT = "api"
log = setup_logging(AGENT)

app = FastAPI(
    title="MGMG Command Center — webhook receiver",
    description="Receives Telegram bot updates and SAP gateway pushes.",
    version="1.0.0",
    docs_url=None,  # no public API docs on an internet-facing service
    redoc_url=None,
)
app.include_router(db_viewer.router)
app.include_router(feedback_page.router)
app.include_router(review_page.router)
app.include_router(pulse_page.router)
app.add_middleware(GZipMiddleware, minimum_size=1024)  # PULSE's chart library and data: ~4× smaller (2026-10-23)


@app.on_event("shutdown")
async def _shutdown() -> None:
    """Close the PostgreSQL pool and the kept-alive Telegram connections when the service stops."""
    from integrations.telegram.bot import close_shared_clients

    await close_shared_clients()
    await close_pool()


async def _log_ai_config() -> None:
    """Log the models and the OpenRouter key/balance this process actually loaded."""
    try:
        log.info(
            "AI config loaded: OPS Manager Bot model={} fallback={} | OPENROUTER_MODEL={}",
            settings.ops_manager_bot_model,
            settings.ops_manager_bot_fallback_models,
            settings.openrouter_model,
        )
        log.info("{}", await describe_openrouter_key())
    except Exception as exc:  # noqa: BLE001 — a diagnostic must never take the service down
        log.error("AI config check failed: {}", exc)


async def _complaint_status_loop() -> None:
    """Every 5 minutes: open complaint tickets an hour old get "ҳал бўлдими?" (feedback.ask_status)."""
    from integrations.org_bot import feedback

    while True:
        await asyncio.sleep(300)
        try:
            asked = await feedback.ask_status()
            if asked:
                log.info("Asked about {} open complaint ticket(s)", asked)
        except Exception as exc:  # noqa: BLE001 — a missed round is retried in 5 minutes
            log.error("Complaint status check failed: {}", type(exc).__name__)


async def _aipro_loop() -> None:
    """Every 10 minutes: AIPRO's open analyses re-checked when SAP pushed newer data, the 08:30 digest, the nightly
    snapshot prune (integrations/procurement/watch.py, 2026-11-24). Nothing while AIPRO_ENABLED is off."""
    from integrations.common.timeutil import now_local
    from integrations.procurement import watch

    while True:
        await asyncio.sleep(600)
        try:
            await watch.tick(now_local())
        except Exception as exc:  # noqa: BLE001 — a missed round is retried in 10 minutes
            log.error("AIPRO loop failed: {}", type(exc).__name__)


async def _report_close_loop() -> None:
    """Every 5 minutes: from 22:00, close the day's unanswered report asks — minus KPI points, once (report_close.py);
    15:00–15:25 the lead tracker's questions (lead_tracker.tick); every 3 hours the lead index's crawl; 09:00 the discrepancy report."""
    from integrations.org_bot import report_close

    try:  # once, at the first start after 2026-10-22: red cells on Garmin сотув days off
        await report_close.clear_days_off_once()
    except Exception as exc:  # noqa: BLE001 — tried again at the next start
        log.error("Day-off cleanup failed: {}", type(exc).__name__)
    while True:
        await asyncio.sleep(300)
        try:
            await report_close.close_day()
        except Exception as exc:  # noqa: BLE001 — a missed round is retried in 5 minutes
            log.error("Report close failed: {}", type(exc).__name__)
        try:
            await _morning_notes_left()
        except Exception as exc:  # noqa: BLE001 — tried again in 5 minutes
            log.error("Morning notes flush failed: {}", type(exc).__name__)
        try:  # 07:30: the duties register from its sheet, everyone's work profile (duties.py, 02.11), once a day
            from integrations.common.timeutil import now_local
            from integrations.org_bot import duties

            await duties.tick(now_local())
        except Exception as exc:  # noqa: BLE001 — the next round tries again
            log.error("Duties sync failed: {}", type(exc).__name__)
        try:  # 08:45 / 17:30 / 22:00: the daily tasks from the register (duty_tasks.py, 02.11) — when it's on
            from integrations.common.timeutil import now_local
            from integrations.org_bot import duty_tasks

            await duty_tasks.tick(now_local())
        except Exception as exc:  # noqa: BLE001 — the next round tries again
            log.error("Daily duty tasks failed: {}", type(exc).__name__)
        try:  # hourly: SAP invoice lines kept for plan vs fact; Fridays 16:30 the review (plan_facts.py, duty_review.py)
            from integrations.common.timeutil import now_local
            from integrations.org_bot import duty_review, plan_facts

            if _hourly("sales_facts"):
                await plan_facts.collect(force=True)
            await duty_review.tick(now_local())
        except Exception as exc:  # noqa: BLE001 — the next round tries again
            log.error("Plan facts / weekly review failed: {}", type(exc).__name__)
        try:  # 09:00: SAP ↔ 1C ↔ Billz discrepancy report to accounting (reconcile/run.py, 02.11), once a day
            from integrations.common.timeutil import now_local
            from integrations.reconcile import run as reconcile

            await reconcile.tick(now_local())
        except Exception as exc:  # noqa: BLE001 — the next round (until 09:30) tries again
            log.error("Discrepancy report failed: {}", type(exc).__name__)
        try:  # every 3 hours in the day: our own lead search index collects news / Telegram (crawler.py, 30.10)
            from integrations.common.timeutil import now_local
            from integrations.search import crawler

            await crawler.tick(now_local())
        except Exception as exc:  # noqa: BLE001 — the next round tries again
            log.error("Lead index crawl failed: {}", type(exc).__name__)
        try:  # 08:00 / 16:00 / 17:00: the scheduled jobs (scheduler.py, 11.11 — were Render cron services)
            from integrations.api import scheduler
            from integrations.common.timeutil import now_local

            await scheduler.tick(now_local())
        except Exception as exc:  # noqa: BLE001 — the next round (inside the window) tries again
            log.error("Scheduled jobs failed to start: {}", type(exc).__name__)
        try:  # 15:00: the B2B lead tracker's follow-up (lead_tracker.py, 2026-10-28) — when it's on
            from integrations.org_bot import lead_tracker

            await lead_tracker.tick(uuid.uuid4())
        except Exception as exc:  # noqa: BLE001 — the next round (until 15:25) tries again
            log.error("Lead follow-up failed: {}", type(exc).__name__)


_LAST_RUN: dict[str, float] = {}


def _hourly(name: str) -> bool:
    """True at most once an hour per name (this process)."""
    import time

    if time.monotonic() - _LAST_RUN.get(name, -3600.0) < 3600:
        return False
    _LAST_RUN[name] = time.monotonic()
    return True


async def _morning_notes_left() -> None:
    """The 08:00 job's notes still unsent half an hour on (the job died): sent from here (morning_notes.py, 2026-10-24).
    The report sheet's changes the admin didn't close with ✅ Тайёр reach the Director at 22:00 the same way."""
    from integrations.common.timeutil import now_local
    from integrations.org_bot import morning_notes, report_sheet

    now = now_local()
    if now.hour in morning_notes.FLUSH_HOURS:
        await morning_notes.send_day(now.date(), uuid.uuid4(), older_than_minutes=morning_notes.FLUSH_AFTER_MINUTES)
    if now.hour >= 22:
        await report_sheet.tell_director(uuid.uuid4())


async def _set_menus() -> None:
    """The bots' ☰ command menus (menus.py), once per start."""
    from integrations.telegram import menus

    try:
        await menus.sync_all()
    except Exception as exc:  # noqa: BLE001 — a menu is a nicety, never a reason to fail
        log.error("Command menus not set: {}", type(exc).__name__)


@app.on_event("startup")
async def _startup() -> None:
    """Run the AI config check in the background so startup isn't delayed; start the complaint check."""
    app.state.ai_config_check = asyncio.create_task(_log_ai_config())
    app.state.complaint_loop = asyncio.create_task(_complaint_status_loop())
    app.state.aipro_loop = asyncio.create_task(_aipro_loop())
    app.state.report_close_loop = asyncio.create_task(_report_close_loop())
    app.state.menus = asyncio.create_task(_set_menus())
    # PULSE ready before the Boss / the Garmin manager opens it: everyone, and the Garmin manager's team.
    app.state.pulse_warm = asyncio.create_task(pulse_data.keep_warm([None, report_calendar.TEAM_OF["garmin_manager"]]))
    app.state.reopen_fix = asyncio.create_task(_reopen_fix())
    app.state.proof_files = asyncio.create_task(_proof_files_backfill())


async def _proof_files_backfill() -> None:
    """Once (2026-11-18): waiting task proofs whose files can now be read go through the AI checker again."""
    from integrations.org_bot import ai_checker

    try:
        counts = await ai_checker.proof_files_backfill()
        if counts is not None:
            log.info("Proof files backfill: {}", counts)
    except Exception as exc:  # noqa: BLE001 — never stops the service
        log.error("Proof files backfill failed: {}", type(exc).__name__)


async def _reopen_fix() -> None:
    """One-time (2026-11-14): the 11 copies closed by the removed shared-task rule are reopened (runs once)."""
    from integrations.org_bot import reopen_fix

    try:
        log.info("Reopen fix: {}", await reopen_fix.reopen())
    except Exception as exc:  # noqa: BLE001 — a repair must never stop the service
        log.error("Reopen fix failed: {}", type(exc).__name__)


@app.get("/health")
async def health() -> dict[str, Any]:
    """Liveness probe that also verifies the database connection.

    Returns:
        ``{"status": "ok"|"degraded", "database": bool, "writes_enabled": bool}``.
    """
    database_ok = True
    try:
        await fetch_one("SELECT 1 AS ok")
    except Exception as exc:  # noqa: BLE001 — health must never raise
        log.error("Health check: database unreachable: {}", exc)
        database_ok = False

    return {
        "status": "ok" if database_ok else "degraded",
        "database": database_ok,
        "writes_enabled": settings.agent_writes_enabled,
        "dry_run": settings.dry_run,
    }


# ------------------------------------------------------------------ Telegram


@app.post("/webhooks/telegram/admin/{secret}")
async def admin_bot_webhook(secret: str, request: Request) -> dict[str, str]:
    """Receive an Admin Bot update (access Accept/Reject, employee list/remove).

    Register this URL once with:
        https://api.telegram.org/bot<ADMIN_BOT_TOKEN>/setWebhook?url=https://<host>/webhooks/telegram/admin/<secret>

    Args:
        secret: Shared secret from the URL path, checked against
            ``ADMIN_BOT_WEBHOOK_SECRET`` (each route checks its own secret,
            see the module Security note).
        request: The incoming request.

    Returns:
        ``{"status": ...}`` describing what was done.
    """
    if not _secret_ok(secret, settings.admin_bot_webhook_secret.get_secret_value(), "ADMIN_BOT_WEBHOOK_SECRET"):
        return {"status": "unauthorized"}

    if settings.bots_frozen:
        return {"status": "frozen"}

    update = await request.json()
    run_id = uuid.uuid4()

    try:
        callback = update.get("callback_query")
        if callback:
            ack_soon(settings.admin_bot_telegram_bot_token.get_secret_value(), callback.get("id", ""),
                     data=str(callback.get("data") or ""))
            outcome = await org_admin.handle_admin_callback(callback, run_id)
            return {"status": outcome}

        message = update.get("message")
        if message:
            outcome = await org_admin.handle_admin_message(message, run_id)
            return {"status": outcome}
    except Exception as exc:  # noqa: BLE001 — see _update_failed: a 5xx makes Telegram replay the press
        return _update_failed("Admin", exc)

    return {"status": "ignored"}


@app.post("/webhooks/telegram/ops/{secret}")
async def ops_manager_bot_webhook(secret: str, request: Request, background: BackgroundTasks) -> dict[str, str]:
    """Receive an OPS Manager Bot update (a Director task, a role pick, Mark Done).

    Register this URL once with:
        https://api.telegram.org/bot<OPS_MANAGER_BOT_TOKEN>/setWebhook?url=https://<host>/webhooks/telegram/ops/<secret>

    A Director's free-text task is classified and dispatched via
    ``background`` rather than inline (see ``ops_manager.py``'s module
    docstring): a slow AI call must not risk a Telegram-side retry re-running
    classification and double-dispatching the task.

    Args:
        secret: Shared secret from the URL path, checked against
            ``OPS_MANAGER_BOT_WEBHOOK_SECRET``.
        request: The incoming request.
        background: FastAPI background queue.

    Returns:
        ``{"status": ...}`` describing what was done.
    """
    if not _secret_ok(
        secret, settings.ops_manager_bot_webhook_secret.get_secret_value(), "OPS_MANAGER_BOT_WEBHOOK_SECRET"
    ):
        return {"status": "unauthorized"}

    if settings.bots_frozen:
        return {"status": "frozen"}

    update = await request.json()
    if update.get("callback_query"):
        query = update["callback_query"]
        ack_soon(settings.ops_manager_bot_telegram_bot_token.get_secret_value(), query.get("id", ""),
                 data=str(query.get("data") or ""))
    try:
        outcome = await org_ops_manager.handle_update(update, uuid.uuid4(), background)
    except Exception as exc:  # noqa: BLE001 — see _update_failed: a 5xx makes Telegram replay the press
        return _update_failed("OPS Manager", exc)
    return {"status": outcome}


# ----------------------------------------------------------------------- SAP


@app.post("/webhooks/sap-push/{secret}")
async def sap_push_webhook(secret: str, request: Request) -> dict[str, Any]:
    """Receive an AR-aging snapshot pushed from the SAP gateway's own machine.

    The gateway is deliberately loopback-only and stays that way — this is
    the other half of that design: instead of us reaching in, a plain
    PowerShell script on that machine pushes here on a schedule (see
    ``scripts/sap-gateway-push/``). Unlike the Telegram webhooks, there's no
    external retry behavior to accommodate (nothing re-sends this on a
    non-2xx reply), so this runs the write inline rather than via
    ``BackgroundTasks``.

    Register the pushing script with this URL:
        https://<host>/webhooks/sap-push/<SAP_PUSH_WEBHOOK_SECRET>

    Args:
        secret: Shared secret from the URL path, checked against
            ``SAP_PUSH_WEBHOOK_SECRET`` (not any other route's secret).
        request: The incoming request — body is ``{"invoices": [...]}``.

    Returns:
        ``{"ok": bool, "written": int, "skipped": int}`` on success, or
        ``{"ok": False, "error": "unauthorized"}`` if the secret is wrong.
    """
    if not _secret_ok(secret, settings.sap_push_webhook_secret.get_secret_value(), "SAP_PUSH_WEBHOOK_SECRET"):
        return {"ok": False, "error": "unauthorized"}

    payload = await request.json()
    return await sap_push_handler.handle_ar_aging_push(payload, uuid.uuid4())


@app.post("/webhooks/sap-gateway-push/{tool}/{secret}")
async def sap_gateway_push_webhook(tool: str, secret: str, request: Request) -> dict[str, Any]:
    """Receive a raw snapshot from one of the SAP gateway's other tools.

    Covers everything except get_invoices, which has its own dedicated
    route/table above (``sap_push_webhook``) with real aging-bucket logic.
    These six (orders/products/customers/warehouses/inventory/payments) are
    stored as raw JSON — see ``push_handler.handle_gateway_push`` for why.

    Register the pushing script with URLs shaped like:
        https://<host>/webhooks/sap-gateway-push/inventory/<SAP_PUSH_WEBHOOK_SECRET>
        https://<host>/webhooks/sap-gateway-push/customers/<SAP_PUSH_WEBHOOK_SECRET>
        (etc. — one URL per tool, same secret for all of them)

    Args:
        tool: One of ``push_handler.VALID_TOOLS`` — which gateway tool this
            batch came from.
        secret: Shared secret from the URL path, checked against the same
            ``SAP_PUSH_WEBHOOK_SECRET`` as the AR-aging route.
        request: The incoming request — body is ``{"rows": [...]}``.

    Returns:
        ``{"ok": bool, "written": int}`` on success, or
        ``{"ok": False, "error": "..."}`` on a wrong secret or unknown tool.
    """
    if not _secret_ok(secret, settings.sap_push_webhook_secret.get_secret_value(), "SAP_PUSH_WEBHOOK_SECRET"):
        return {"ok": False, "error": "unauthorized"}

    payload = await request.json()
    return await sap_push_handler.handle_gateway_push(tool, payload, uuid.uuid4())


@app.post("/webhooks/sap-data/{dataset}/{secret}")
async def sap_data_webhook(dataset: str, secret: str, request: Request) -> dict[str, Any]:
    """Receive every row of one kind from a complete gateway tool (2026-10-03).

    The push script (``scripts/sap-gateway-push/``) sends one POST per kind —
    open invoices, sales lines, stock value… (``push_handler.FULL_DATASETS``,
    the tools in ``docs/sap-gateway-tools.md``) — with no row cap; each
    replaces today's rows of that kind. Same secret as the other SAP routes.

    Returns:
        ``{"ok": bool, "written": int, "skipped": int}``, or
        ``{"ok": False, "error": "..."}`` on a wrong secret, unknown kind or bad body.
    """
    if not _secret_ok(secret, settings.sap_push_webhook_secret.get_secret_value(), "SAP_PUSH_WEBHOOK_SECRET"):
        return {"ok": False, "error": "unauthorized"}
    try:
        payload = await request.json()
    except ValueError:
        return {"ok": False, "error": "body is not JSON"}
    if not isinstance(payload, dict):
        return {"ok": False, "error": "body must be {\"rows\": [...]}"}
    return await sap_push_handler.handle_full_push(dataset, payload, uuid.uuid4())


@app.post("/webhooks/garmin-lead/{secret}")
async def garmin_lead_webhook(secret: str, request: Request, background: BackgroundTasks) -> JSONResponse:
    """Store a lead (or a later phone number) sent by the Garmin AI bot.

    Unlike the SAP routes, failures answer with an HTTP error status: the bot
    retries on 5xx and network errors, and gives up on 4xx (a wrong secret or
    a malformed lead won't get better by retrying).
    """
    if not _secret_ok(secret, settings.garmin_leads_secret.get_secret_value(), "GARMIN_LEADS_SECRET"):
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    try:
        payload = await request.json()
    except ValueError:
        return JSONResponse({"ok": False, "error": "body is not JSON"}, status_code=400)
    event, error = garmin_leads.clean(payload)
    if error:
        log.warning("Garmin lead rejected: {}", error)
        return JSONResponse({"ok": False, "error": error}, status_code=422)
    try:
        result = await garmin_leads.save(event)
    except Exception as exc:  # noqa: BLE001 — a 5xx makes the bot retry later
        log.error("Could not store a Garmin lead: {}", exc)
        return JSONResponse({"ok": False, "error": "storage failed"}, status_code=503)
    row = result.pop("row", None)
    if row is not None:  # new, or a phone added: one message to the Garmin lead group (lead_groups.py, 2026-10-26)
        from integrations.org_bot import lead_groups

        text = lead_groups.garmin_text(row, phone_only=event["event"] == "phone")
        background.add_task(lead_groups.send, "garmin", [text])
    return JSONResponse(result)


# -------------------------------------------------------------------- helpers


def _update_failed(bot: str, exc: Exception) -> dict[str, str]:
    """A Telegram update's handler raised: log where, answer 200 anyway (2026-10-15).

    Telegram re-sends an update that got a 5xx, again and again — a re-run
    button flips a toggle back or does its work twice (15.10: every /xodimlar
    SAP / 1C / Billz toggle flipped back and forth). The person presses again.
    The log keeps the error's type and our line, never its text — a database
    error's DETAIL carries the row (names, settings).
    """
    ours = [f for f in traceback.extract_tb(exc.__traceback__) if "/integrations/" in f.filename.replace("\\", "/")]
    where = f"{Path(ours[-1].filename).name}:{ours[-1].lineno} {ours[-1].name}" if ours else "?"
    log.error("{} bot update failed: {} at {}", bot, type(exc).__name__, where)
    return {"status": "error"}


# ------------------------------------------------------------------ backups


def _backup_gate(secret: str) -> JSONResponse | None:
    """404 when backups aren't set up or the secret is wrong — the route looks like it doesn't exist."""
    if not backup_dump.configured():
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    if not _secret_ok(secret, settings.backup_secret.get_secret_value(), "BACKUP_SECRET"):
        log.warning("Backup asked for with a wrong secret")
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    return None


@app.get("/backup/{secret}", include_in_schema=False)
async def backup_status(secret: str) -> JSONResponse:
    """What is set and installed — for ``pull-backup.ps1 -Check``; makes nothing."""
    return _backup_gate(secret) or JSONResponse(backup_dump.status())


@app.post("/backup/{secret}", include_in_schema=False)
async def backup_make(secret: str) -> JSONResponse:
    """Make an encrypted backup now; answers its manifest (with the file id to fetch it by)."""
    refused = _backup_gate(secret)
    if refused is not None:
        return refused
    run_id = uuid.uuid4()
    try:
        backup = await backup_dump.make()
    except backup_dump.TooSoon:
        return JSONResponse({"ok": False, "error": "a backup was made a few minutes ago — try again later"},
                            status_code=429)
    except Exception as exc:  # noqa: BLE001 — the reason goes back to the script and the audit log
        reason = str(exc)[:200]
        log.error("Backup failed: {}", reason)
        await log_action(agent=backup_dump.AGENT, action="backup_made", target_system="postgres", status="failure",
                         run_id=run_id, mode="read", error_message=reason)
        return JSONResponse({"ok": False, "error": reason}, status_code=500)
    log.info("Backup made: {} bytes, {} tables, {} s", backup.size, len(backup.tables), backup.seconds)
    await log_action(agent=backup_dump.AGENT, action="backup_made", target_system="postgres", status="success",
                     run_id=run_id, mode="read",
                     payload={"bytes": backup.size, "tables": len(backup.tables), "seconds": backup.seconds})
    return JSONResponse({"ok": True, **backup.manifest()})


@app.get("/backup/{secret}/{file_id}", include_in_schema=False)
async def backup_fetch(secret: str, file_id: str) -> Any:
    """The encrypted file, once: it is deleted from the server after it has been sent."""
    refused = _backup_gate(secret)
    if refused is not None:
        return refused
    backup = backup_dump.take(file_id)
    if backup is None:
        return JSONResponse({"ok": False, "error": "no such backup (fetched already, or older than an hour)"},
                            status_code=404)

    async def done() -> None:
        backup_dump.forget(file_id)
        await log_action(agent=backup_dump.AGENT, action="backup_fetched", target_system="postgres",
                         status="success", mode="read", payload={"bytes": backup.size})

    name = backup.manifest()["name"]
    return FileResponse(backup.path, media_type="application/octet-stream", filename=name,
                        headers={"X-Backup-Sha256": backup.sha256}, background=BackgroundTask(done))


def _secret_ok(provided: str, expected: str, setting_name: str) -> bool:
    """Compare webhook secrets in constant time.

    Args:
        provided: Secret from the request path.
        expected: Configured secret.
        setting_name: Env var name to name in the log if unconfigured — each
            webhook route checks a different secret.

    Returns:
        True only when both are non-empty and equal. An unset secret always
        fails — an open webhook endpoint is never the safe default.
    """
    if not expected or expected.startswith("["):
        log.error("{} is not configured — rejecting all webhook calls", setting_name)
        return False
    return secrets.compare_digest(provided, expected)
