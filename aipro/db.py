"""AIPRO's own database (aipro-db): a small async pool, the schema applied at startup, and the action log.

Only AIPRO's tables live here. SAP data and people are read from mgmg-db through ``aipro.mgmg`` (read-only).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from aipro.config import PROJECT_ROOT, settings
from aipro.log import setup_logging

log = setup_logging("db")
SCHEMA = Path(PROJECT_ROOT) / "database" / "schema.sql"

Status = Literal["success", "failure"]
Mode = Literal["read", "write", "notify"]

_pool: AsyncConnectionPool | None = None


async def get_pool() -> AsyncConnectionPool:
    global _pool
    if _pool is None:
        if not settings.database_url:
            raise RuntimeError("DATABASE_URL is not set")
        pool = AsyncConnectionPool(settings.database_url, min_size=1, max_size=5, open=False,
                                   kwargs={"row_factory": dict_row, "autocommit": True})
        await pool.open(wait=True, timeout=30)
        _pool = pool
    return _pool


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


async def apply_schema() -> None:
    """database/schema.sql — idempotent (CREATE … IF NOT EXISTS), safe on every start."""
    pool = await get_pool()
    async with pool.connection() as conn:
        await conn.execute("SET lock_timeout = '15s'")
        await conn.execute(SCHEMA.read_text(encoding="utf-8"))


@asynccontextmanager
async def transaction() -> AsyncIterator[Any]:
    """A cursor inside one transaction: everything in the block commits together or not at all."""
    pool = await get_pool()
    async with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
        yield cur


async def fetch_all(query: str, params: Any = None) -> list[dict[str, Any]]:
    pool = await get_pool()
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(query, params)
        return list(await cur.fetchall()) if cur.description else []


async def fetch_one(query: str, params: Any = None) -> dict[str, Any] | None:
    pool = await get_pool()
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(query, params)
        return await cur.fetchone() if cur.description else None


async def execute(query: str, params: Any = None) -> int:
    pool = await get_pool()
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(query, params)
        return cur.rowcount


async def log_action(*, agent: str, action: str, target_system: str, status: Status,
                     run_id: uuid.UUID | str | None = None, target_ref: str | None = None, mode: Mode = "read",
                     error_message: str | None = None, payload: dict[str, Any] | None = None) -> None:
    """One row in ``aipro_actions`` (counts and types only — never figures, names or file contents). Never raises."""
    try:
        await execute(
            """INSERT INTO aipro_actions (agent, run_id, action, target_system, target_ref, mode, status,
                                          error_message, payload)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)""",
            (agent, str(run_id) if run_id else None, action, target_system, target_ref, mode, status,
             (error_message or "")[:500] or None, json.dumps(payload or {}, ensure_ascii=False, default=str)))
    except Exception as exc:  # noqa: BLE001 — the log must never break the caller
        log.error("Action log write failed ({}): {}", action, type(exc).__name__)
