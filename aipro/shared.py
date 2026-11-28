"""Shared records for EMJIEM's other agents (spec: «Coordinate with MIYA, CASH, PROFIT and STOCK through shared
records») — NOT CONNECTED: ``AIPRO_SHARED_RECORDS_ENABLED`` (false); those agents don't exist yet.

When on, AIPRO writes facts (never orders) to ``aipro_outbox``, one row per fact, deduplicated:
  stock   items that run out before an order could arrive, transfer suggestions          (after each analysis)
  miya    tasks for people: ask the supplier to deliver an open PO earlier, move stock    (after each analysis)
  profit  per line: landed unit cost and expected margin                                  (after each analysis)
  cash    the dated payment schedule of an APPROVED basket                                (after approval only)
Other agents read them through ``scripts/agents_reader.sql`` (read-only, one function); nothing comes back in.
"""

from __future__ import annotations

import json
from typing import Any

from aipro.config import settings
from aipro.models import ADJUST, BUY, Analysis


def records(a: Analysis, run_id: str, approved: bool) -> list[tuple[str, str, dict[str, Any], str]]:
    """(channel, kind, payload, dedupe key) for one analysis — or, when ``approved``, its cash schedule. Pure."""
    out: list[tuple[str, str, dict[str, Any], str]] = []
    if approved:
        pays = [{"day": p.day.isoformat(), "usd": round(p.usd, 2), "what": p.what} for p in a.payments]
        out.append(("cash", "approved_payments", {"run": run_id, "company": a.company, "payments": pays},
                    f"cash:{run_id}"))
        return out
    seen: set[str] = set()
    for r in a.results:
        p = r.plan
        if p is None or not r.item_code or r.item_code in seen:
            continue
        seen.add(r.item_code)
        if p.shortfall_before_arrival > 0 and p.shortage_date:
            out.append(("stock", "shortage", {"item": r.item_code, "from": p.shortage_date.isoformat(),
                                              "units": round(p.shortfall_before_arrival, 2)},
                        f"stock:shortage:{r.item_code}:{p.shortage_date}:{a.run_key[:12]}"))
        for m in p.transfers:
            out.append(("miya", "transfer", {"item": r.item_code, **m}, f"miya:transfer:{r.item_code}:{m['from']}:"
                                                                         f"{m['to']}:{a.run_key[:12]}"))
        for e in p.expedite:
            out.append(("miya", "expedite_po", {"item": r.item_code, **e}, f"miya:expedite:{e['doc_entry']}:"
                                                                            f"{a.run_key[:12]}"))
    for r in a.results:
        if r.decision in (BUY, ADJUST) and r.item_code:
            out.append(("profit", "line_margin", {"run": run_id, "item": r.item_code, "landed_unit_usd":
                                                  r.landed_unit_usd, "margin_pct": r.margin_pct, "qty": r.qty},
                        f"profit:{run_id}:{r.line.row_no}:{a.run_key[:12]}"))
    return out


async def publish(a: Analysis, run_id: str, approved: bool = False) -> int:
    """Writes the records when switched on; 0 otherwise. Never raises into the caller."""
    if not settings.aipro_shared_records_enabled:
        return 0
    from aipro.db import transaction

    rows = records(a, run_id, approved)
    if not rows:
        return 0
    try:
        async with transaction() as cur:
            await cur.executemany(
                """INSERT INTO aipro_outbox (channel, kind, payload, dedupe_key) VALUES (%s, %s, %s::jsonb, %s)
                   ON CONFLICT (dedupe_key) DO NOTHING""",
                [(c, k, json.dumps(p, ensure_ascii=False, default=str), d) for c, k, p, d in rows])
    except Exception:  # noqa: BLE001 — sharing is secondary to the Director's answer
        return 0
    return len(rows)
