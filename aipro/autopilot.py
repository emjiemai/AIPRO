"""AIPRO runs by itself (``AIPRO_AUTOPILOT``, on): every working morning (Mon–Sat 08:30) it looks at every item's
stock, sales, inbound and customer orders, finds what has to be bought, groups it by supplier and sends the Director
ready analyses — the same workbook and ✅ / ❌ as an uploaded order. Nobody has to ask.

  * at most ``AIPRO_AUTOPILOT_MAX_SUPPLIERS`` suppliers a day, the one whose first item runs out soonest first;
  * a supplier that already has an open AIPRO proposal from the last 7 days is not proposed again (no spam) — the
    10-minute watch keeps that one current and sends it again only when a decision moves;
  * nothing is ordered or paid: ✅ records the approval and sends the PO file (and the SAP draft, when connected).
The weekly results (Monday) and the learning (every morning, Sunday) run from the same loop (watch.py).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from aipro.log import setup_logging

log = setup_logging("aipro-autopilot")
LABEL = "AIPRO autopilot"


def supplier_needs(snap: Any, pol: Any) -> list[dict[str, Any]]:
    """Suppliers with items to buy now: [{card, name, items, first_shortage}], soonest shortage first. Each item goes
    to the supplier that covers most of the needy items (one proposal per item, never two). Pure."""
    from aipro import demand, engine

    computed = demand.abc_classes(snap.items)
    needy: dict[str, Any] = {}
    for item in snap.items.values():
        if not item.purchasable or item.frozen or not item.suppliers:
            continue
        if item.code in pol.get("blocked_items") or item.code in pol.get("phase_out_items"):
            continue
        if item.sold_90d <= 0 and not any(l.item_code == item.code and l.qty > 0 for l in snap.so_lines):
            continue
        p = engine.plan_item(item, snap, pol, item.abc or computed.get(item.code, "C"))
        if p.raw_need > 1e-9:
            needy[item.code] = p
    count: dict[str, int] = {}
    for code in needy:
        for card in snap.items[code].suppliers:
            count[card] = count.get(card, 0) + 1
    groups: dict[str, list[str]] = {}
    for code in sorted(needy):
        card = max(sorted(snap.items[code].suppliers), key=lambda c: count[c])
        groups.setdefault(card, []).append(code)
    out = []
    for card, codes in groups.items():
        first = min((needy[c].shortage_date or date.max for c in codes), default=date.max)
        out.append({"card": card, "name": snap.suppliers.get(card) or card, "items": codes, "first_shortage": first})
    return sorted(out, key=lambda g: (g["first_shortage"], -len(g["items"]), g["card"]))


def lines_for(snap: Any, pol: Any, codes: list[str], card: str) -> list[Any]:
    """Order lines for these items at their MOQ / pack-rounded need (the SAP last purchase price is used). Pure."""
    from aipro import engine
    from aipro.models import OrderLine

    lines = []
    for n, code in enumerate(codes, start=2):
        item = snap.items[code]
        p = engine.plan_item(item, snap, pol, item.abc or "C")
        moq, pack = pol.rules(code, [card])
        qty = engine.round_order(p.raw_need, moq, pack)
        if qty > 0:
            lines.append(OrderLine(n, str(n - 1), code, name=item.name, qty=qty, currency="USD"))
    return lines


async def _open_cards() -> set[str]:
    from aipro.db import fetch_all

    rows = await fetch_all(
        """SELECT supplier_codes FROM aipro_runs WHERE file_name = %s AND status IN ('collecting', 'analysed')
           AND created_at > now() - interval '7 days'""", (LABEL,))
    return {c for r in rows for c in (r["supplier_codes"] or [])}


async def morning(now: datetime, run_id: uuid.UUID) -> dict[str, Any]:
    from aipro import agent, flow, mgmg, policy, snapshot
    from aipro.config import DIRECTOR_ROLE, settings
    from aipro.telegram import TelegramBot, escape

    directors = await mgmg.directors()
    if not directors:
        return {"skipped": "no director"}
    snap = await snapshot.load(run_id)
    pol = await policy.load()
    busy = await _open_cards()
    todo = [g for g in supplier_needs(snap, pol) if g["card"] not in busy][:settings.aipro_autopilot_max_suppliers]
    if not todo:
        return {"suppliers": 0}
    boss = directors[0]
    async with TelegramBot() as bot:
        await bot.send_message(
            f"🤖 <b>AIPRO</b>: бугун {len(todo)} та етказиб берувчи учун буюртма таклифи тайёрладим — "
            + ", ".join(escape(g["name"][:30]) for g in todo) + ". Ҳар бири Excel ва ✅ / ❌ билан келади.",
            chat_id=str(boss))
    made = 0
    for g in todo:
        lines = lines_for(snap, pol, g["items"][:50], g["card"])
        if not lines:
            continue
        rid = await agent.create_run(boss, DIRECTOR_ROLE, lines, g["name"], [g["card"]], LABEL)
        await flow.analyse_and_deliver(rid, run_id)
        made += 1
    return {"suppliers": made}
