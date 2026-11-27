"""AIPRO's records: runs (the conversation, the analysis, the decision), snapshots, approvals.

Approval rules (pure, acceptance test 7): ``approval_lines`` is exactly what an approval covers — item, quantity,
unit price, supplier, terms. ``approval_covers`` says whether a proposed purchase is inside an approval: any other
item, a larger quantity, a higher price or different terms needs a new approval. One approval per run (primary key),
so a retried tap or a re-upload can never approve twice.
"""

from __future__ import annotations

import json
import uuid
from datetime import date
from typing import Any

from integrations.common.db import execute, fetch_all, fetch_one
from integrations.procurement.models import ADJUST, BUY, Analysis, Mapping, OrderLine

LIVE = ("analysed", "approved")


# ------------------------------------------------------------------------------------------------ pure

def approval_lines(a: Analysis) -> list[dict[str, Any]]:
    return [{"row_no": r.line.row_no, "item_code": r.item_code, "qty": r.qty,
             "unit_price_usd": None if r.unit_price_usd is None else round(r.unit_price_usd, 6),
             "supplier": a.supplier, "payment_terms": r.line.payment_terms, "incoterm": r.line.incoterm}
            for r in a.results if r.decision in (BUY, ADJUST) and r.qty]


def max_spend(a: Analysis) -> float:
    return round(sum(r.line_total_usd or 0 for r in a.results if r.decision in (BUY, ADJUST)), 2)


def approval_covers(approved: list[dict[str, Any]], proposed: list[dict[str, Any]]) -> tuple[bool, list[str]]:
    """Whether every proposed purchase line is inside the approval (same item, supplier and terms; quantity and
    price not above). Returns (ok, what differs)."""
    by_item: dict[str, dict[str, Any]] = {}
    for a in approved:
        by_item.setdefault(a["item_code"], dict(a, qty=0.0))
        by_item[a["item_code"]]["qty"] += float(a["qty"] or 0)
    wanted: dict[str, float] = {}
    problems: list[str] = []
    for p in proposed:
        code = p["item_code"]
        ok = by_item.get(code)
        if ok is None:
            problems.append(f"{code}: тасдиқда йўқ")
            continue
        wanted[code] = wanted.get(code, 0.0) + float(p["qty"] or 0)
        if (p.get("unit_price_usd") or 0) > (ok.get("unit_price_usd") or 0) + 1e-6:
            problems.append(f"{code}: нарх ошган")
        for key in ("supplier", "payment_terms", "incoterm"):
            if (p.get(key) or "") != (ok.get(key) or ""):
                problems.append(f"{code}: {key} ўзгарган")
    for code, qty in wanted.items():
        if qty > by_item[code]["qty"] + 1e-9:
            problems.append(f"{code}: миқдор ошган")
    return not problems, problems


def lines_to_json(lines: list[OrderLine]) -> list[dict[str, Any]]:
    out = []
    for l in lines:
        d = dict(l.__dict__)
        d["required_date"] = l.required_date.isoformat() if l.required_date else None
        out.append(d)
    return out


def lines_from_json(rows: list[dict[str, Any]]) -> list[OrderLine]:
    out = []
    for d in rows or []:
        d = dict(d)
        d["required_date"] = date.fromisoformat(d["required_date"]) if d.get("required_date") else None
        out.append(OrderLine(**d))
    return out


def mappings_to_json(m: dict[int, Mapping]) -> dict[str, Any]:
    return {str(k): dict(v.__dict__) for k, v in m.items()}


def mappings_from_json(d: dict[str, Any] | None) -> dict[int, Mapping]:
    return {int(k): Mapping(**v) for k, v in (d or {}).items()}


def _j(value: Any) -> Any:
    return value if not isinstance(value, str) else json.loads(value)


# ------------------------------------------------------------------------------------------------ database

async def start(telegram_id: int, role: str) -> dict[str, Any]:
    """A new conversation; the person's older unfinished one is cancelled."""
    await execute("UPDATE aipro_runs SET status = 'cancelled' WHERE uploader_telegram_id = %s AND status = 'collecting'",
                  (telegram_id,))
    return await fetch_one(
        "INSERT INTO aipro_runs (uploader_telegram_id, uploader_role, step) VALUES (%s, %s, 'file') RETURNING *",
        (telegram_id, role))


async def collecting(telegram_id: int) -> dict[str, Any] | None:
    return await fetch_one(
        """SELECT * FROM aipro_runs WHERE uploader_telegram_id = %s AND status = 'collecting'
             AND created_at > now() - interval '1 day' ORDER BY created_at DESC LIMIT 1""", (telegram_id,))


async def get(run_id: str) -> dict[str, Any] | None:
    try:
        uuid.UUID(str(run_id))
    except ValueError:
        return None
    return await fetch_one("SELECT * FROM aipro_runs WHERE id = %s", (run_id,))


async def update(run_id: str, **fields: Any) -> None:
    allowed = {"status", "step", "file_hash", "file_name", "supplier", "supplier_codes", "company", "target_date",
               "currency", "lines", "mappings", "results", "totals", "snapshot_id", "policy_version",
               "code_version", "fingerprint", "error", "analysed_at", "last_checked_at", "decided_at",
               "decided_by", "choices"}
    bad = set(fields) - allowed
    if bad:
        raise ValueError(f"unknown run fields: {bad}")
    cols, values = [], []
    for key, value in fields.items():
        if key in ("lines", "mappings", "results", "totals", "choices") and value is not None:
            cols.append(f"{key} = %s::jsonb")
            values.append(json.dumps(value, ensure_ascii=False, default=str))
        elif key in ("analysed_at", "last_checked_at", "decided_at") and value == "now":
            cols.append(f"{key} = now()")
        else:
            cols.append(f"{key} = %s")
            values.append(value)
    await execute(f"UPDATE aipro_runs SET {', '.join(cols)} WHERE id = %s", (*values, run_id))  # noqa: S608


async def live_with_file(file_hash: str, exclude: str) -> dict[str, Any] | None:
    return await fetch_one(
        """SELECT * FROM aipro_runs WHERE file_hash = %s AND status IN ('analysed', 'approved') AND id <> %s
           ORDER BY created_at DESC LIMIT 1""", (file_hash, exclude))


async def save_snapshot(snap_id: str, taken_at: Any, body: dict[str, Any]) -> None:
    await execute(
        "INSERT INTO aipro_snapshots (id, taken_at, body) VALUES (%s, %s, %s::jsonb) ON CONFLICT (id) DO NOTHING",
        (snap_id, taken_at, json.dumps(body, ensure_ascii=False)))


async def snapshot_body(snap_id: str) -> dict[str, Any] | None:
    row = await fetch_one("SELECT body FROM aipro_snapshots WHERE id = %s", (snap_id,))
    return _j(row["body"]) if row else None


async def suppliers_for(codes: list[str], limit: int = 6) -> list[tuple[str, str, int]]:
    """The suppliers that delivered or have on order the most of these items: (CardCode, name, items)."""
    if not codes:
        return []
    rows = await fetch_all(
        """WITH hits AS (
               SELECT card_code, max(card_name) AS card_name, item_code FROM stock_moves
               WHERE kind = 'receipt' AND item_code = ANY(%s) AND card_code IS NOT NULL GROUP BY card_code, item_code
               UNION
               SELECT raw->>'CardCode', max(raw->>'CardName'), raw->>'ItemCode' FROM v_sap_gateway_latest
               WHERE tool = 'po_open' AND raw->>'ItemCode' = ANY(%s) GROUP BY raw->>'CardCode', raw->>'ItemCode')
           SELECT card_code, max(card_name) AS card_name, count(DISTINCT item_code) AS n FROM hits
           GROUP BY card_code ORDER BY n DESC, card_code LIMIT %s""", (codes, codes, limit))
    return [(r["card_code"], r["card_name"] or r["card_code"], int(r["n"])) for r in rows]


async def suppliers_named(text: str) -> list[tuple[str, str]]:
    """SAP suppliers whose name contains the typed text (case-insensitive)."""
    rows = await fetch_all(
        """SELECT DISTINCT card_code, card_name FROM stock_moves
           WHERE kind = 'receipt' AND card_code IS NOT NULL AND card_name ILIKE %s LIMIT 8""",
        (f"%{text.strip()}%",))
    return [(r["card_code"], r["card_name"]) for r in rows]


async def record_approval(run_id: str, approver: int, a: Analysis) -> bool:
    """True when this tap made the approval; False when the run already had one (a retry)."""
    row = await fetch_one(
        """INSERT INTO aipro_approvals (run_id, approved_by, fingerprint, lines, max_spend_usd)
           VALUES (%s, %s, %s, %s::jsonb, %s) ON CONFLICT (run_id) DO NOTHING RETURNING run_id""",
        (run_id, approver, a.run_key or "", json.dumps(approval_lines(a), ensure_ascii=False, default=str),
         max_spend(a)))
    if row is None:
        return False
    await execute("UPDATE aipro_runs SET status = 'approved', decided_at = now(), decided_by = %s WHERE id = %s",
                  (approver, run_id))
    return True


async def open_for_watch(max_age_days: int = 14) -> list[dict[str, Any]]:
    await execute(
        f"""UPDATE aipro_runs SET status = 'expired' WHERE status = 'analysed'
            AND analysed_at < now() - interval '{int(max_age_days)} days'""")  # noqa: S608 — an int
    return await fetch_all("SELECT * FROM aipro_runs WHERE status = 'analysed' ORDER BY analysed_at")


async def prune_snapshots(keep_days: int = 120) -> int:
    """Snapshots no live run points at, older than ``keep_days`` (approved runs keep theirs for good)."""
    return await execute(
        f"""DELETE FROM aipro_snapshots s WHERE s.created_at < now() - interval '{int(keep_days)} days'
            AND NOT EXISTS (SELECT 1 FROM aipro_runs r WHERE r.snapshot_id = s.id
                            AND r.status IN ('analysed', 'approved'))""")  # noqa: S608 — an int
