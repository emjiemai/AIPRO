"""A short explanation in words of an analysis, by a language model — NOT CONNECTED.

Spec: «Use a language model to interpret documents and explain decisions; use validated code for calculations».
Off until the owner allows sending data to an AI (decision #1, the personal-data rule) and the settings are filled:
``AIPRO_AI_ENABLED=true``, ``OPENROUTER_API_KEY``, ``AIPRO_AI_MODEL``. Until then nothing is sent anywhere.

What would be sent: item codes and names, decisions, quantities, reason codes and the totals — never customer or
project references, people, cash balances or file contents — plus up to three passages from approved, current
knowledge documents. The model may only explain: every number in its answer must already be in what it was given,
otherwise the explanation is dropped (``numbers_ok``). It never changes a decision or a figure.
"""

from __future__ import annotations

import json
import re
from typing import Any

import httpx

from aipro.config import settings
from aipro.log import setup_logging

log = setup_logging("aipro-ai")
URL = "https://openrouter.ai/api/v1/chat/completions"
SYSTEM = ("You explain a procurement analysis to a company director. Write 3 to 6 short sentences in Uzbek Cyrillic, "
          "polite «сиз». Explain why the main lines got their decisions, using only the facts given. Do not add any "
          "number that is not in the facts, do not recommend anything beyond the decisions given, do not mention "
          "people. Quote a knowledge passage only if it is relevant, naming its title.")


def enabled() -> bool:
    return bool(settings.aipro_ai_enabled and settings.openrouter_api_key.get_secret_value() and settings.aipro_ai_model)


def facts(a: Any) -> dict[str, Any]:
    """What may leave AIPRO: no customer / project refs, no cash, no people. Pure."""
    from aipro import engine

    t = engine.totals(a.results)
    return {
        "company": a.company, "lines": [
            {"item": r.item_code, "name": r.item_name[:60], "decision": r.decision, "requested": r.requested_units,
             "recommended": r.qty, "reasons": [engine.REASONS.get(x, x) for x in r.reasons[:3]]}
            for r in a.results[:40]],
        "requested_spend_usd": round(t["requested_spend_usd"], 2),
        "recommended_spend_usd": round(t["recommended_spend_usd"], 2), "avoided_usd": round(t["avoided_usd"], 2),
    }


def _numbers(text: str) -> set[str]:
    out = set()
    for n in re.findall(r"\d[\d,]*(?:\.\d+)?", text):
        try:
            out.add(f"{float(n.replace(',', '')):g}")
        except ValueError:
            pass
    return out


def numbers_ok(answer: str, given: str) -> bool:
    """Every number in the answer appears in what was given (dates and counts included). Pure."""
    return _numbers(answer) <= _numbers(given)


async def explain(a: Any, transport: httpx.AsyncBaseTransport | None = None) -> str | None:
    """The explanation, or None (off, failed, or it invented a number)."""
    if not enabled():
        return None
    from aipro import knowledge

    data = facts(a)
    query = " ".join(sorted({x for r in a.results for x in r.reasons[:2]}))[:200]
    try:
        passages = [{"title": k["title"], "passage": k["passage"]} for k in await knowledge.search(query)]
    except Exception:  # noqa: BLE001 — explanations work without the knowledge base
        passages = []
    given = json.dumps({"facts": data, "knowledge": passages}, ensure_ascii=False, default=str)
    try:
        async with httpx.AsyncClient(timeout=60.0, transport=transport) as client:
            r = await client.post(URL, headers={"Authorization": f"Bearer {settings.openrouter_api_key.get_secret_value()}"},
                                  json={"model": settings.aipro_ai_model, "temperature": 0,
                                        "messages": [{"role": "system", "content": SYSTEM},
                                                     {"role": "user", "content": given}]})
        answer = (r.json()["choices"][0]["message"]["content"] or "").strip()
    except Exception as exc:  # noqa: BLE001
        log.warning("AI explanation failed: {}", type(exc).__name__)
        return None
    if not answer or not numbers_ok(answer, given):
        log.warning("AI explanation dropped (a number not in the facts)")
        return None
    return answer[:1500]
