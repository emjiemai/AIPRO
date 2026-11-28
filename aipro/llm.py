"""The AI client — OpenRouter, the same way HARI does it: one model setting with a fallback chain, a daily call limit,
a circuit breaker, and only providers that neither keep nor train on the prompts.

The model only reads and writes text. It never computes a quantity or an amount (the engine does), never gets a
tool that changes data and never decides who may do what: AIPRO checks every action it proposes again.
No key / over the limit / provider down → ``LLMUnavailable`` and AIPRO keeps working without AI (keyword routing).
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from datetime import date

import httpx

from aipro.config import settings
from aipro.log import setup_logging

log = setup_logging("aipro-llm")
URL = "https://openrouter.ai/api/v1/chat/completions"


class LLMUnavailable(Exception):
    """No key, the daily limit, the circuit breaker, or every model failed."""


@dataclass
class _Budget:
    day: date | None = None
    calls: int = 0
    failures: int = 0
    paused_until: float = 0.0

    def refusal(self) -> str | None:
        today = date.today()
        if self.day != today:
            self.day, self.calls = today, 0
        if self.calls >= settings.aipro_ai_daily_limit:
            return "daily limit reached"
        if time.monotonic() < self.paused_until:
            return "circuit open"
        return None

    def spent(self) -> None:
        self.calls += 1

    def failed(self) -> None:
        self.failures += 1
        if self.failures >= 3:  # three failures in a row → no AI for 10 minutes
            self.paused_until, self.failures = time.monotonic() + 600, 0

    def ok(self) -> None:
        self.failures = 0


budget = _Budget()


def available() -> bool:
    return bool(settings.aipro_ai_enabled and settings.openrouter_api_key.get_secret_value().strip())


def models() -> list[str]:
    extra = [m.strip() for m in settings.aipro_ai_fallback_models.split(",") if m.strip()]
    return [settings.aipro_ai_model, *extra]


async def complete(system: str, user: str, *, as_json: bool, max_tokens: int = 800, temperature: float = 0.1,
                   transport: httpx.AsyncBaseTransport | None = None) -> tuple[str | dict, str]:
    """(text or parsed JSON object, the model that answered)."""
    if not available():
        raise LLMUnavailable("no API key")
    last = "unknown"
    async with httpx.AsyncClient(timeout=settings.aipro_ai_timeout_seconds, transport=transport) as client:
        for model in models()[:3]:
            refusal = budget.refusal()
            if refusal:
                raise LLMUnavailable(refusal)
            budget.spent()
            body = {"model": model, "messages": [{"role": "system", "content": system},
                                                 {"role": "user", "content": user}],
                    "temperature": temperature, "max_tokens": max_tokens,
                    **({"response_format": {"type": "json_object"}} if as_json else {}),
                    **({"provider": {"data_collection": "deny"}} if settings.aipro_ai_deny_data_collection else {})}
            try:
                r = await client.post(URL, json=body, headers={
                    "Authorization": f"Bearer {settings.openrouter_api_key.get_secret_value()}", "X-Title": "AIPRO"})
                if r.status_code != 200:
                    last = f"HTTP {r.status_code}"
                    budget.failed()
                    continue
                content = r.json()["choices"][0]["message"].get("content") or ""
                out = parse_json(content) if as_json else content.strip()
                budget.ok()
                return out, model
            except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
                last = type(exc).__name__
                budget.failed()
            log.warning("AI {} failed: {}", model, last)
    raise LLMUnavailable(last)


def parse_json(content: str) -> dict:
    """Models sometimes wrap JSON in a code fence; take the object either way."""
    text = content.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    if fence:
        text = fence.group(1)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ValueError("no JSON object")
    data = json.loads(text[start:end + 1])
    if not isinstance(data, dict):
        raise ValueError("JSON is not an object")
    return data
