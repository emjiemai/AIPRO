"""AIPRO around the clock (2026-11-24) — called from mgmg-api's own loop (``api/app.py``), every 10 minutes.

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

from integrations.common.config import settings
from integrations.common.db import fetch_one, log_action
from integrations.common.logging_setup import setup_logging
from integrations.org_bot import store as org_store
from integrations.org_bot.roles import DIRECTOR_ROLE
from integrations.procurement import demand, engine, flow, policy, snapshot, store
from integrations.procurement.models import ItemPlan, Snapshot
from integrations.telegram.bot import escape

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
                     f"({p.shortfall_before_arrival:g} дона), йўлда {p.I:g}")
    lines.append("Тўлиқ таҳлил: етказиб берувчининг буюртмасини /xarid билан юборинг.")
    return "\n".join(lines)


async def _latest_push() -> datetime | None:
    row = await fetch_one(
        """SELECT max(captured_at) AS at FROM v_sap_gateway_latest
           WHERE tool IN ('stock_items', 'po_open', 'so_open_lines')""")
    return row["at"] if row else None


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


async def _digest_sent_today() -> bool:
    row = await fetch_one(
        """SELECT 1 AS x FROM agent_actions WHERE agent = %s AND action = 'aipro_digest' AND status = 'success'
           AND (occurred_at AT TIME ZONE 'Asia/Tashkent')::date = (now() AT TIME ZONE 'Asia/Tashkent')::date
           LIMIT 1""", (AGENT,))
    return row is not None


async def digest(run_id: uuid.UUID) -> int:
    snap = await snapshot.load(run_id, with_cash=False)
    rows = digest_rows(snap, await policy.load())
    sent = 0
    if rows:
        for boss in await org_store.active_employees_by_role(DIRECTOR_ROLE):
            await flow._say(boss["telegram_user_id"], digest_text(rows, snap), run_id)  # noqa: SLF001
            sent += 1
    await log_action(agent=AGENT, action="aipro_digest", target_system="telegram", status="success", run_id=run_id,
                     mode="notify", payload={"items": len(rows), "sent": sent})
    return sent


async def tick(now: datetime) -> dict[str, Any]:
    """One round of the loop; never raises."""
    if not settings.aipro_enabled or settings.bots_frozen:
        return {}
    run_id = uuid.uuid4()
    out: dict[str, Any] = {}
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
