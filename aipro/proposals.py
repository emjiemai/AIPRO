"""AIPRO proposes policy changes with evidence; only the Director's ✅ makes one a new policy version (spec: «AIPRO may
propose changes with evidence; it must not change policy itself»). The previous version stays — the rollback.

Where proposals come from:
  * learning.py — a forecast method that beat the current one in the backtest, for one segment;
  * ``lead_time_proposals`` — a supplier whose open purchase orders show a lead time far from the policy's;
  * ``unit_proposals`` — supplier codes that keep coming back UNKNOWN_SKU / UNKNOWN_UNIT in uploads, with the SAP item
    a unique name match points to (the map row is proposed, never written by itself).
One open proposal per policy path; a newer one for the same path supersedes it.
"""

from __future__ import annotations

import copy
import json
import statistics
from typing import Any

from aipro.log import setup_logging

log = setup_logging("aipro-proposals")
KIND_UZ = {"forecast_method": "Прогноз усули", "lead_time": "Етказиб бериш муддати", "sku_map": "Код мослиги",
           "one_off": "Бир марталик сотув"}


# ------------------------------------------------------------------------------------------------ pure

def set_path(body: dict[str, Any], path: str, value: Any) -> dict[str, Any]:
    """A copy of the stored policy with ``path`` («key» or «key.sub») set — the rest untouched."""
    out = copy.deepcopy(body)
    key, _, sub = path.partition(".")
    if sub:
        inner = dict(out.get(key) or {})
        inner[sub] = value
        out[key] = inner
    else:
        out[key] = value
    return out


def lead_time_proposals(po_lines: list, pol: Any, min_lines: int = 3) -> list[tuple[str, Any, dict[str, Any]]]:
    """Suppliers whose open POs (order date → due date, ≥ ``min_lines``) show a median lead time at least 7 days and a
    quarter away from what policy uses for them."""
    gaps: dict[str, list[int]] = {}
    for l in po_lines:
        if l.card_code and l.due and l.doc_date and l.due > l.doc_date:
            gaps.setdefault(l.card_code, []).append((l.due - l.doc_date).days)
    table = pol.get("lead_days_by_supplier")
    out = []
    for card, days in sorted(gaps.items()):
        if len(days) < min_lines:
            continue
        median = int(statistics.median(days))
        current = int(table.get(card, pol.get("default_lead_days")))
        if abs(median - current) >= max(7, 0.25 * current):
            out.append((f"lead_days_by_supplier.{card}", median,
                        {"supplier": card, "observed_median_days": median, "policy_days": current,
                         "po_lines": len(days)}))
    return out


def unit_proposals(results: list[dict[str, Any]], names: dict[str, str], supplier: str,
                   min_seen: int = 2) -> list[tuple[str, Any, dict[str, Any]]]:
    """Supplier codes held as UNKNOWN_SKU in stored results at least ``min_seen`` times whose file name matches one
    SAP item exactly: propose that map row (supplier code → item, factor 1)."""
    from aipro.mapping import name_key, norm_code

    seen: dict[str, dict[str, Any]] = {}
    for r in results:
        line = r.get("line") or {}
        if r.get("reason") != "UNKNOWN_SKU" or not line.get("code"):
            continue
        code = norm_code(str(line["code"]))
        s = seen.setdefault(code, {"n": 0, "name": line.get("name") or ""})
        s["n"] += 1
    out = []
    for code, s in sorted(seen.items()):
        item = names.get(name_key(s["name"])) if s["name"] else None
        if s["n"] >= min_seen and item:
            out.append((f"sku_map.{supplier or '*'}|{code}", {"item_code": item, "unit_factor": 1},
                        {"supplier": supplier or "*", "supplier_code": code, "file_name": s["name"], "seen": s["n"]}))
    return out


def describe(row: dict[str, Any]) -> str:
    ev = row.get("evidence") or {}
    if isinstance(ev, str):
        ev = json.loads(ev)
    value = row.get("value")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            pass
    kind = row.get("kind")
    if kind == "forecast_method":
        return (f"«{ev.get('segment')}» гуруҳи учун прогноз усули: {value} — хато {ev.get('wape_new'):.0%} "
                f"(ҳозиргиси {ev.get('wape_current'):.0%}), {ev.get('windows')} та синов ойнаси")
    if kind == "lead_time":
        return (f"{ev.get('supplier')}: етказиб бериш {ev.get('policy_days')} эмас, {value} кун "
                f"({ev.get('po_lines')} та очиқ буюртма бўйича)")
    if kind == "sku_map":
        return (f"{ev.get('supplier')} коди {ev.get('supplier_code')} → SAP {value.get('item_code')} "
                f"(«{ev.get('file_name')}», {ev.get('seen')} марта топилмаган)")
    if kind == "one_off":
        return (f"{value.get('item')}: {value.get('day')} куни битта ҳужжатда {value.get('qty'):g} дона — 90 кунлик "
                f"сотувнинг {ev.get('share'):.0%}. Бир марталик лойиҳа бўлса, доимий талабдан чиқарилади")
    return f"{row.get('path')} = {value}"


# ------------------------------------------------------------------------------------------------ database

async def propose(kind: str, path: str, value: Any, evidence: dict[str, Any]) -> int | None:
    """Opens a proposal (or refreshes the open one with the same value; a different value supersedes it)."""
    from aipro.db import execute, fetch_one

    blob = json.dumps(value, ensure_ascii=False, default=str)
    ev = json.dumps(evidence, ensure_ascii=False, default=str)
    old = await fetch_one("SELECT id, value FROM aipro_proposals WHERE path = %s AND status = 'proposed'", (path,))
    if old is not None:
        if json.dumps(old["value"], sort_keys=True, default=str) == json.dumps(value, sort_keys=True, default=str):
            await execute("UPDATE aipro_proposals SET evidence = %s::jsonb WHERE id = %s", (ev, old["id"]))
            return int(old["id"])
        await execute("UPDATE aipro_proposals SET status = 'superseded' WHERE id = %s", (old["id"],))
    row = await fetch_one(
        "INSERT INTO aipro_proposals (kind, path, value, evidence) VALUES (%s, %s, %s::jsonb, %s::jsonb) RETURNING id",
        (kind, path, blob, ev))
    return int(row["id"]) if row else None


async def open_list() -> list[dict[str, Any]]:
    from aipro.db import fetch_all

    return await fetch_all("SELECT * FROM aipro_proposals WHERE status = 'proposed' ORDER BY created_at")


async def decide(pid: int, accept: bool, who: int) -> tuple[str, int | None]:
    """✅ → a new policy version with the change (or the map row); ❌ → rejected. Returns (status, policy version)."""
    from aipro import policy
    from aipro.db import execute, fetch_one, transaction

    row = await fetch_one("SELECT * FROM aipro_proposals WHERE id = %s", (pid,))
    if row is None or row["status"] != "proposed":
        return (row["status"] if row else "missing"), None
    if not accept:
        await execute("UPDATE aipro_proposals SET status = 'rejected', decided_at = now(), decided_by = %s WHERE id = %s",
                      (who, pid))
        return "rejected", None
    value = row["value"] if not isinstance(row["value"], str) else json.loads(row["value"])
    version = None
    if row["kind"] == "sku_map":
        supplier, _, code = row["path"].removeprefix("sku_map.").partition("|")
        async with transaction() as cur:
            await cur.execute(
                """INSERT INTO aipro_sku_map (supplier, supplier_code, item_code, unit_factor, set_by)
                   VALUES (%s, %s, %s, %s, %s) ON CONFLICT (supplier, supplier_code) DO UPDATE
                   SET item_code = EXCLUDED.item_code, unit_factor = EXCLUDED.unit_factor, set_by = EXCLUDED.set_by""",
                (supplier, code, value["item_code"], value.get("unit_factor", 1), f"telegram:{who}"))
    else:
        _v, body = await policy.stored()
        version = await policy.save(set_path(body, row["path"], value), set_by=f"telegram:{who}",
                                    note=f"proposal {pid}: {row['kind']}")
    await execute("""UPDATE aipro_proposals SET status = 'accepted', decided_at = now(), decided_by = %s,
                     policy_version = %s WHERE id = %s""", (who, version, pid))
    return "accepted", version


async def one_offs(lines: list[dict[str, Any]], headers: list[dict[str, Any]], snap: Any, pol: Any) -> int:
    """Very big single sales → proposals (never left out by themselves; a rejected one is not asked again)."""
    from aipro.db import fetch_all
    from aipro.snapshot import one_off_candidates

    asked = {r["path"] for r in await fetch_all("SELECT path FROM aipro_proposals WHERE kind = 'one_off'")}
    made = 0
    for key, c in one_off_candidates(lines, headers, snap.items, float(pol.get("one_off_share")),
                                     float(pol.get("one_off_min_qty"))):
        path = f"one_off_sales.{key}"
        if path in asked or key in (pol.get("one_off_sales") or {}):
            continue
        made += bool(await propose("one_off", path, {k: c[k] for k in ("item", "day", "qty")}, {"share": c["share"]}))
    return made


async def weekly(snap: Any, pol: Any) -> int:
    """Lead-time and code-map proposals from the latest data (Sundays, with the backtest)."""
    from aipro.db import fetch_all

    made = 0
    for path, value, ev in lead_time_proposals(snap.po_lines, pol):
        made += bool(await propose("lead_time", path, value, ev))
    runs = await fetch_all("""SELECT supplier_codes, results FROM aipro_runs WHERE results IS NOT NULL
                              AND created_at > now() - interval '90 days'""")
    by_supplier: dict[str, list[dict[str, Any]]] = {}
    for r in runs:
        res = r["results"] if not isinstance(r["results"], str) else json.loads(r["results"])
        sup = (r["supplier_codes"] or ["*"])[0]
        by_supplier.setdefault(sup, []).extend(res or [])
    for sup, res in by_supplier.items():
        for path, value, ev in unit_proposals(res, snap.names, sup):
            made += bool(await propose("sku_map", path, value, ev))
    return made
