"""AIPRO's read-only door into mgmg-db (SAP data the gateway pushes there, and who is who).

AIPRO logs in as ``aipro_reader`` (``scripts/mgmg_reader.sql``, run once on mgmg-db by its owner): read-only, a few
connections, and it may only call the ``aipro_feed`` functions — no table, no view, no write. If mgmg renames a
column, only these reads fail (and AIPRO says the data couldn't be read); mgmg itself is never blocked.

Why read mgmg-db instead of its own SAP push: the gateway PC already pushes every 30 minutes to mgmg-api; one push,
one copy of SAP, and the same stock history (``stock_history``) the Director's other answers use.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from aipro.config import DIRECTOR_ROLE, settings

# The SAP push kinds AIPRO reads (the same list is allowed inside aipro_feed.sap_latest).
TOOLS = ("stock_items", "products", "item_sales_90d", "po_open", "so_open_lines", "warehouses", "sales_lines",
         "sales", "ap_open")

_pool: AsyncConnectionPool | None = None


async def _get_pool() -> AsyncConnectionPool:
    global _pool
    if _pool is None:
        url = settings.mgmg_reader_url.get_secret_value()
        if not url:
            raise RuntimeError("MGMG_READER_URL is not set")
        if not url.strip().startswith(("postgresql://", "postgres://")):
            raise RuntimeError("MGMG_READER_URL is not a database address")  # at once, not after the pool's wait
        url = url.strip()
        pool = AsyncConnectionPool(url, min_size=0, max_size=2, open=False,
                                   kwargs={"row_factory": dict_row, "autocommit": True})
        await pool.open(wait=False)
        _pool = pool
    return _pool


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


def refusal(url: str, message: str) -> str:
    """Why mgmg-db can't be reached, as a category — never the address, user or password. Pure."""
    if not url.strip().startswith(("postgresql://", "postgres://")):
        return "not a postgresql:// address"
    m = message.lower()
    for words, category in ((("password authentication", "28p01"), "login or password refused"),
                            (("does not exist",), "database or login does not exist"),
                            (("resolve", "name or service", "getaddrinfo", "no such host"), "host not found"),
                            (("ssl", "tls"), "ssl refused"), (("too many connections",), "too many connections"),
                            (("timeout", "timed out"), "timed out"), (("refused",), "connection refused"),
                            (("permission denied",), "permission denied (run mgmg_reader.sql)"),
                            (("invalid", "missing \"=\"", "uri"), "address not valid (special characters in password?)")):
        if any(w in m for w in words):
            return category
    return "other"


async def probe() -> str:
    """One direct connection, not through the pool (the pool only ever says PoolTimeout): «ok» or the category."""
    import psycopg

    url = settings.mgmg_reader_url.get_secret_value()
    if not url:
        return "not set"
    try:
        async with await psycopg.AsyncConnection.connect(url.strip(), connect_timeout=10, autocommit=True) as conn:
            await conn.execute("SELECT aipro_feed.sap_latest_push()")
        return "ok"
    except Exception as exc:  # noqa: BLE001
        return refusal(url, str(exc))


async def _rows(query: str, params: Any = None) -> list[dict[str, Any]]:
    pool = await _get_pool()
    async with pool.connection(timeout=15) as conn, conn.cursor() as cur:
        await cur.execute(query, params)
        return list(await cur.fetchall())


def _json(v: Any) -> Any:
    return v if not isinstance(v, str) else json.loads(v or "{}")


# ------------------------------------------------------------------------------------------------ SAP

async def sap_latest(tool: str) -> tuple[list[dict[str, Any]], datetime | None]:
    """The latest pushed rows of one SAP kind (SAP's own column names) and when they arrived."""
    if tool not in TOOLS:
        raise ValueError(f"not an AIPRO SAP kind: {tool}")
    rows = await _rows("SELECT raw, captured_at FROM aipro_feed.sap_latest(%s)", (tool,))
    return [_json(r["raw"]) for r in rows], max((r["captured_at"] for r in rows), default=None)


async def latest_push() -> datetime | None:
    """When stock / purchase orders / customer orders last arrived (the watch re-checks after each)."""
    rows = await _rows("SELECT aipro_feed.sap_latest_push() AS at")
    return rows[0]["at"] if rows else None


async def push_audit() -> list[tuple[str, dict[str, Any]]]:
    """The newest successful gateway push audit per kind (3 days): (kind, payload) — was it complete or capped."""
    rows = await _rows("SELECT action, payload FROM aipro_feed.push_audit()")
    return [(r["action"].removeprefix("gateway_push_"), _json(r["payload"]) or {}) for r in rows]


async def stock_history(since: date, until: date) -> list[dict[str, Any]]:
    return await _rows("SELECT day, item_code, whs_code, whs_name, on_hand FROM aipro_feed.stock_history(%s, %s)",
                       (since, until))


async def stock_history_last() -> date | None:
    rows = await _rows("SELECT aipro_feed.stock_history_last() AS d")
    return rows[0]["d"] if rows else None


async def receipts() -> list[dict[str, Any]]:
    """Goods receipts from suppliers (2 years, cancelled ones out): item, supplier CardCode / name, last date."""
    return await _rows("SELECT item_code, card_code, card_name, last FROM aipro_feed.receipts()")


async def ar_open() -> tuple[list[dict[str, Any]], datetime | None]:
    """Open customer invoices (SAP, the AR-aging push): customer, currency, days overdue, balance."""
    rows = await _rows("SELECT card_code, card_name, currency, days_overdue, balance, captured_at "
                       "FROM aipro_feed.ar_open()")
    return rows, max((r["captured_at"] for r in rows), default=None)


# ------------------------------------------------------------------------------------------------ suppliers

def rank_suppliers(codes: list[str], receipt_rows: list[dict[str, Any]], po_rows: list[dict[str, Any]],
                   limit: int = 6) -> list[tuple[str, str, int]]:
    """The suppliers that delivered or have on order the most of these items: (CardCode, name, items). Pure."""
    wanted = set(codes)
    names: dict[str, str] = {}
    hits: dict[str, set[str]] = {}
    for r in receipt_rows:
        code, card = r.get("item_code"), r.get("card_code")
        if card and code in wanted:
            hits.setdefault(card, set()).add(code)
            names[card] = names.get(card) or (r.get("card_name") or "")
    for r in po_rows:
        code, card = str(r.get("ItemCode") or ""), str(r.get("CardCode") or "")
        if card and code in wanted:
            hits.setdefault(card, set()).add(code)
            names[card] = names.get(card) or str(r.get("CardName") or "")
    ranked = sorted(hits.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:limit]
    return [(card, names.get(card) or card, len(items)) for card, items in ranked]


def match_suppliers(text: str, receipt_rows: list[dict[str, Any]], limit: int = 8) -> list[tuple[str, str]]:
    """SAP suppliers whose name contains the typed text (case-insensitive). Pure."""
    needle = text.strip().casefold()
    seen: dict[str, str] = {}
    for r in receipt_rows:
        card, name = r.get("card_code"), r.get("card_name") or ""
        if card and needle and needle in name.casefold() and card not in seen:
            seen[card] = name
    return sorted(seen.items(), key=lambda kv: kv[1])[:limit]


async def suppliers_for(codes: list[str], limit: int = 6) -> list[tuple[str, str, int]]:
    if not codes:
        return []
    po_rows, _ = await sap_latest("po_open")
    return rank_suppliers(codes, await receipts(), po_rows, limit)


async def suppliers_named(text: str) -> list[tuple[str, str]]:
    return match_suppliers(text, await receipts())


# ------------------------------------------------------------------------------------------------ people

async def person(telegram_user_id: int) -> dict[str, Any] | None:
    """A registered employee of OPS Manager Bot: telegram_user_id, role, status (nothing else is read)."""
    rows = await _rows("SELECT telegram_user_id, role, status FROM aipro_feed.people() WHERE telegram_user_id = %s",
                       (telegram_user_id,))
    return rows[0] if rows else None


async def directors() -> list[int]:
    rows = await _rows("SELECT telegram_user_id FROM aipro_feed.people() WHERE role = %s AND status = 'active'",
                       (DIRECTOR_ROLE,))
    return [int(r["telegram_user_id"]) for r in rows if r.get("telegram_user_id")]
