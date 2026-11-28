"""OMAI's weekly ageing facts for AIPRO (OMAI queues them for AIPRO every Monday 08:30, emjiemai/OMAI insights.py).

Read-only, as ``aipro_omai_reader`` on OMAI's database (``scripts/omai_reader.sql``, run once there by its owner).
Off until ``OMAI_READER_URL`` is set: nothing is read and SAP's stock is used as it is.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import psycopg
from psycopg.rows import dict_row

from aipro.config import settings


async def ageing() -> tuple[list[dict[str, Any]], datetime | None]:
    """The rows of OMAI's latest «stock_ageing» message to AIPRO, and when it was made; ([], None) when off."""
    url = settings.omai_reader_url.get_secret_value()
    if not url:
        return [], None
    async with await psycopg.AsyncConnection.connect(url, row_factory=dict_row, autocommit=True,
                                                     connect_timeout=15) as conn:
        cur = await conn.execute("SELECT created_at, body FROM aipro_feed.latest_ageing()")
        row = await cur.fetchone()
    if not row:
        return [], None
    body = row["body"] if isinstance(row["body"], dict) else json.loads(row["body"] or "{}")
    return list(body.get("rows") or []), row["created_at"]
