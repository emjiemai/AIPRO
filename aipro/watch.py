"""AIPRO around the clock (2026-11-24) — called from aipro-api's own loop (``app.py``), every 10 minutes.

  * Open analyses (status «analysed», waiting for the Director, at most 14 days old — then «expired») are run again
    whenever SAP has pushed newer stock / purchase-order / customer-order data than they last saw (every 30 minutes
    in practice). One snapshot per round serves every run. A run whose decisions moved goes back to its uploader and
    the Director as a fresh workbook marked «қарорлар ўзгарди»; one that didn't only gets its check time.
  * Snapshots nobody needs any more are pruned at night.
  * With ``AIPRO_DIGEST_ENABLED``: at 08:30 the Director gets one short list of items that will run out before a new
    order could arrive (never to anyone else — the Garmin manager's rule «never advise what to buy» stands).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from aipro import mgmg
from aipro.config import settings
from aipro.db import fetch_one, log_action
from aipro.log import setup_logging
from aipro import demand, engine, flow, policy, snapshot, store
from aipro.models import ItemPlan, Snapshot
from aipro.telegram import escape

AGENT = "aipro"
log = setup_logging(AGENT)
DIGEST_AT = (8, 30)
DIGEST_TOP = 15


def due_runs(runs: list[dict[str, Any]], latest_push: datetime | None) -> list[dict[str, Any]]:
    """The open runs that haven't seen the latest SAP push yet."""
    if latest_push is None:
        return []
    return [r for r in runs if r.get("last_checked_at") is None or r["last_checked_at"] < latest_push]


def digest_rows(snap: Snapshot, pol: policy.Policy, top: int = DIGEST_TOP) -> list[ItemPlan]:
    """Items selling now that run out before an order placed today could arrive, earliest first."""
    computed = demand.abc_classes(snap.items)
    out = []
    for item in snap.items.values():
        if not item.purchasable or item.frozen or item.sold_90d <= 0:
            continue
        plan = engine.plan_item(item, snap, pol, item.abc or computed[item.code])
        if plan.shortfall_before_arrival > 0 and plan.shortage_date is not None:
            out.append(plan)
    out.sort(key=lambda p: (p.shortage_date, -p.shortfall_before_arrival, p.item_code))
    return out[:top]


def digest_text(rows: list[ItemPlan], snap: Snapshot) -> str:
    lines = ["📦 <b>AIPRO: тугаши мумкин бўлган товарлар</b> (янги буюртма келгунча)"]
    for p in rows:
        name = snap.items[p.item_code].name
        lines.append(f"• {escape(p.item_code)} — {escape(name[:50])}: {p.shortage_date:%d.%m} дан етмайди "
                     f"(~{p.shortfall_before_arrival:.0f} дона), йўлда {p.I:.0f}")
    lines.append("Тўлиқ таҳлил: етказиб берувчининг буюртмасини /xarid билан юборинг.")
    return "\n".join(lines)


async def _latest_push() -> datetime | None:
    return await mgmg.latest_push()


async def recheck(run_id: uuid.UUID) -> dict[str, int]:
    runs = await store.open_for_watch()
    due = due_runs(runs, await _latest_push()) if runs else []
    if not due:
        return {"open": len(runs), "checked": 0, "changed": 0}
    snap = await snapshot.load(run_id)
    changed = 0
    for run in due:
        try:
            a, snap, pol = await flow.analyse_run(run, snap, run_id, save=False)
            moved = engine.decisions_changed(run.get("results") or [], a)
            if moved:
                await store.save_snapshot(*run["_snapshot"])
                await flow._save(run, a)  # noqa: SLF001 — the flow's own save
                await flow.deliver(run, a, snap, pol, run_id,
                                   title=f"🔄 AIPRO: янги SAP маълумоти — {len(moved)} та қарор ўзгарди")
                changed += 1
            else:
                await store.update(str(run["id"]), last_checked_at="now")
        except Exception as exc:  # noqa: BLE001 — one run's failure never stops the others
            log.error("AIPRO re-check failed: {}", type(exc).__name__)
    await log_action(agent=AGENT, action="aipro_recheck", target_system="postgres", status="success", run_id=run_id,
                     payload={"open": len(runs), "checked": len(due), "changed": changed})
    return {"open": len(runs), "checked": len(due), "changed": changed}


async def _done_today(action: str) -> bool:
    """Whether ``action`` succeeded since Tashkent midnight (the day computed here, not by the database's zones)."""
    from aipro.timeutil import now_local

    midnight = now_local().replace(hour=0, minute=0, second=0, microsecond=0)
    row = await fetch_one(
        """SELECT 1 AS x FROM aipro_actions WHERE agent = %s AND action = %s AND status = 'success'
           AND occurred_at >= %s LIMIT 1""", (AGENT, action, midnight))
    return row is not None


async def _digest_sent_today() -> bool:
    return await _done_today("aipro_digest")


async def _once(action: str, job: Any, run_id: uuid.UUID) -> Any:
    """``job()`` once a day: recorded on success only, so a failed round is tried again in 10 minutes."""
    if await _done_today(action):
        return None
    try:
        result = await job()
    except Exception as exc:  # noqa: BLE001
        log.error("AIPRO {} failed: {}", action, type(exc).__name__)
        return None
    await log_action(agent=AGENT, action=action, target_system="postgres", status="success", run_id=run_id,
                     mode="write", payload=result if isinstance(result, dict) else {"n": result})
    return result


async def learning_round(now: datetime, run_id: uuid.UUID) -> dict[str, Any]:
    """06:00–09:00 the daily sales copy and forecasts; Sunday 07:00–12:00 the backtest and the proposals; Monday
    09:00–12:00 the results to the Director (with AIPRO_MEASURES_WEEKLY)."""
    from aipro import learning, measures, proposals

    out: dict[str, Any] = {}
    if settings.aipro_learning_enabled and 6 <= now.hour < 9:
        out["daily"] = await _once("aipro_learning_daily", lambda: learning.daily(now, run_id), run_id)
    if settings.aipro_learning_enabled and now.weekday() == 6 and 7 <= now.hour < 12:
        async def weekly() -> dict[str, Any]:
            result = await learning.run_backtest(now.date())
            snap = await snapshot.load(run_id, with_cash=False)
            result["proposals"] = await proposals.weekly(snap, await policy.load())
            return result

        out["weekly"] = await _once("aipro_learning_weekly", weekly, run_id)
    if settings.aipro_measures_weekly and now.weekday() == 0 and 9 <= now.hour < 12:
        async def send() -> int:
            summary, content = await measures.report(run_id)
            sent = 0
            from aipro.telegram import TelegramBot

            async with TelegramBot() as bot:
                for boss in await mgmg.directors():
                    await bot.send_file(content, "AIPRO_natija.xlsx", str(boss))
                    await bot.send_message(summary, chat_id=str(boss))
                    sent += 1
            return sent

        out["measures"] = await _once("aipro_measures_weekly", send, run_id)
    return out


async def digest(run_id: uuid.UUID) -> int:
    snap = await snapshot.load(run_id, with_cash=False)
    rows = digest_rows(snap, await policy.load())
    sent = 0
    if rows:
        for boss in await mgmg.directors():
            await flow._say(boss, digest_text(rows, snap), run_id)  # noqa: SLF001
            sent += 1
    await log_action(agent=AGENT, action="aipro_digest", target_system="telegram", status="success", run_id=run_id,
                     mode="notify", payload={"items": len(rows), "sent": sent})
    return sent


async def tick(now: datetime) -> dict[str, Any]:
    """One round of the loop; never raises."""
    run_id = uuid.uuid4()
    out: dict[str, Any] = {}
    try:
        out.update(await learning_round(now, run_id))
    except Exception as exc:  # noqa: BLE001
        log.error("AIPRO learning round failed: {}", type(exc).__name__)
    if not settings.aipro_enabled:
        return out
    if settings.aipro_autopilot and now.weekday() < 6 and ((now.hour, now.minute) >= (8, 30)) and now.hour < 11:
        from aipro import autopilot

        out["autopilot"] = await _once("aipro_autopilot", lambda: autopilot.morning(now, run_id), run_id)
    try:
        out["recheck"] = await recheck(run_id)
    except Exception as exc:  # noqa: BLE001
        log.error("AIPRO watch failed: {}", type(exc).__name__)
    if settings.aipro_digest_enabled and (now.hour, now.minute) >= DIGEST_AT and now.hour < 12:
        try:
            if not await _digest_sent_today():
                out["digest"] = await digest(run_id)
        except Exception as exc:  # noqa: BLE001
            log.error("AIPRO digest failed: {}", type(exc).__name__)
    if now.hour == 3 and now.minute < 10:
        try:
            out["pruned"] = await store.prune_snapshots()
        except Exception as exc:  # noqa: BLE001
            log.error("AIPRO prune failed: {}", type(exc).__name__)
    return out
