"""1C cash position, read-only (OData GET), for AIPRO's cash check.

Our 1C is «Бухгалтерия для Узбекистана» on Clobus (1C:Fresh). Money sits on the class-5000 accounts of the Uzbek
chart (5010 касса, 5110.x расчётные счета, 52xx валютные…); ``AccountingRegister_Хозрасчетный/Balance`` gives
``СуммаBalance`` in so'm (foreign-currency accounts converted by 1C). Only accounts with postings carry a balance, so
summing them never counts a group account twice. The same reading as mgmg-agents' ``integrations/onec/cash.py``.

GET only by construction: no other HTTP method can be sent through this module.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Any
from urllib.parse import quote

import httpx

from aipro.config import settings

CHART = "ChartOfAccounts_Хозрасчетный"
REGISTER = "AccountingRegister_Хозрасчетный"
MONEY_PREFIXES = ("50", "51", "52", "55", "56", "57")  # НСБУ 21, class 5000


class OneCError(RuntimeError):
    """1C could not be read."""


def money_accounts(chart: list[dict[str, Any]]) -> dict[str, str]:
    """Ref_Key → account code, for the class-5000 accounts. Pure."""
    out = {}
    for row in chart:
        code = str(row.get("Code") or "").strip()
        if code[:2] in MONEY_PREFIXES and not row.get("DeletionMark"):
            out[row.get("Ref_Key")] = code
    return out


def total_balance(rows: list[dict[str, Any]], accounts: dict[str, str]) -> float:
    """The so'm total on the money accounts. OneCError when the balance field isn't there. Pure."""
    field = next((k for r in rows[:20] for k, v in r.items()
                  if k.startswith("Сумма") and k.endswith("Balance") and isinstance(v, (int, float))), None)
    if field is None or not accounts:
        raise OneCError("no money accounts or no balance field in 1C")
    return sum(float(r.get(field) or 0) for r in rows if r.get("Account_Key") in accounts)


async def _get(client: httpx.AsyncClient, resource: str, params: dict[str, str] | None = None) -> Any:
    path = quote(resource, safe="/()=',$:")
    for attempt in range(3):
        response = await client.get(path, params={"$format": "json", **(params or {})})
        if response.status_code in (429, 502, 503, 504) and attempt < 2:
            await asyncio.sleep(2 + attempt * 3)
            continue
        if response.status_code >= 400:
            raise OneCError(f"{resource[:60]}: HTTP {response.status_code}")
        try:
            return json.loads(response.text)
        except ValueError as exc:
            raise OneCError(f"{resource[:60]}: not JSON") from exc
    raise OneCError(f"{resource[:60]}: no answer")


async def cash_total(at: datetime, transport: httpx.AsyncBaseTransport | None = None) -> float:
    """Cash + bank on the money accounts at ``at``, in so'm."""
    if not settings.onec_configured:
        raise OneCError("1C is not configured (ONEC_ODATA_URL / ONEC_LOGIN / ONEC_PASSWORD)")
    async with httpx.AsyncClient(base_url=settings.onec_odata_url.strip().rstrip("/") + "/", timeout=90.0,
                                 auth=(settings.onec_login.strip(), settings.onec_password.get_secret_value()),
                                 transport=transport) as client:
        chart = (await _get(client, CHART, {"$select": "Ref_Key,Code,Description,DeletionMark"})).get("value", [])
        period = at.strftime("%Y-%m-%dT%H:%M:%S")
        rows: list[dict[str, Any]] = []
        for resource in (f"{REGISTER}/Balance(Period=datetime'{period}')", f"{REGISTER}/Balance()"):
            try:
                rows = (await _get(client, resource)).get("value", [])
                break
            except OneCError:
                continue
        return total_balance(rows, money_accounts(chart))
