"""AIPRO's own Telegram bot (Bot API over HTTPS): messages, files, button answers, edits, the webhook.

The token is AIPRO's bot only (``AIPRO_TELEGRAM_BOT_TOKEN``) — never one of mgmg-agents' bots, whose webhooks
belong to mgmg-api.
"""

from __future__ import annotations

import asyncio
import html
import uuid
from typing import Any

import httpx

from aipro.config import settings
from aipro.log import setup_logging

log = setup_logging("telegram")
LIMIT = 4000  # Telegram allows 4096 characters; leave room for the «(1/2)» mark
EDIT_LIMIT = 4000


class TelegramError(RuntimeError):
    """Telegram refused a call."""


def escape(text: str | None) -> str:
    """Untrusted text (names from SAP, file names…) for Telegram's HTML mode; "" for None."""
    return html.escape(str(text), quote=False) if text is not None else ""


def split_message(text: str, limit: int = LIMIT) -> list[str]:
    """Long text in pieces at line breaks (a single over-long line is cut)."""
    if len(text) <= limit:
        return [text]
    chunks, current = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) + 1 > limit:
            chunks.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        chunks.append(current)
    return chunks


class TelegramBot:
    def __init__(self, agent: str = "aipro", run_id: uuid.UUID | None = None, bot_token: str | None = None,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.agent = agent
        self.run_id = run_id
        self._token = bot_token or settings.aipro_telegram_bot_token.get_secret_value()
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> "TelegramBot":
        if not self._token:
            raise TelegramError("AIPRO_TELEGRAM_BOT_TOKEN is not set")
        self._client = httpx.AsyncClient(base_url=f"https://api.telegram.org/bot{self._token}", timeout=60.0,
                                         transport=self._transport)
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._client is not None:
            await self._client.aclose()

    async def _call(self, method: str, payload: dict[str, Any]) -> Any:
        assert self._client is not None
        for attempt in range(3):
            try:
                response = await self._client.post(f"/{method}", json=payload)
            except httpx.TransportError:
                if attempt == 2:
                    raise
                await asyncio.sleep(1 + attempt * 2)
                continue
            body = response.json()
            if body.get("ok"):
                return body.get("result")
            retry = (body.get("parameters") or {}).get("retry_after")
            if response.status_code == 429 and retry and attempt < 2:
                await asyncio.sleep(min(float(retry), 10))
                continue
            raise TelegramError(f"Telegram {method} failed: {body.get('description', response.status_code)}")
        raise TelegramError(f"Telegram {method} failed")

    async def send_message(self, text: str, chat_id: str, *, reply_markup: dict[str, Any] | None = None) -> list[int]:
        chunks = split_message(text)
        ids = []
        for index, chunk in enumerate(chunks, start=1):
            body = chunk if len(chunks) == 1 else f"{chunk}\n\n<i>({index}/{len(chunks)})</i>"
            payload: dict[str, Any] = {"chat_id": chat_id, "text": body, "parse_mode": "HTML",
                                       "disable_web_page_preview": True}
            if reply_markup is not None and index == len(chunks):
                payload["reply_markup"] = reply_markup
            result = await self._call("sendMessage", payload)
            if result:
                ids.append(result["message_id"])
        return ids

    async def send_file(self, content: bytes, filename: str, chat_id: str, caption: str | None = None) -> int | None:
        assert self._client is not None
        data: dict[str, Any] = {"chat_id": chat_id}
        if caption:
            data.update(caption=caption[:1024], parse_mode="HTML")
        response = await self._client.post("/sendDocument", data=data, files={"document": (filename, content)})
        body = response.json()
        if not body.get("ok"):
            raise TelegramError(f"Telegram sendDocument failed: {body.get('description', response.status_code)}")
        return (body.get("result") or {}).get("message_id")

    async def download_file(self, file_id: str, max_bytes: int = 10_000_000) -> bytes:
        assert self._client is not None
        info = await self._call("getFile", {"file_id": file_id}) or {}
        path = info.get("file_path")
        if not path:
            raise TelegramError("Telegram getFile returned no file_path")
        if int(info.get("file_size") or 0) > max_bytes:
            raise TelegramError("file too large")
        response = await self._client.get(f"https://api.telegram.org/file/bot{self._token}/{path}")
        if response.status_code != 200 or len(response.content) > max_bytes:
            raise TelegramError(f"Telegram file download failed: HTTP {response.status_code}")
        return response.content

    async def answer_callback(self, callback_query_id: str, text: str) -> None:
        if not callback_query_id:
            return
        try:
            await self._call("answerCallbackQuery", {"callback_query_id": callback_query_id, "text": text})
        except TelegramError as err:
            log.warning("answerCallbackQuery failed: {}", err)

    async def edit_message(self, chat_id: str, message_id: int | None, text: str,
                           reply_markup: dict[str, Any] | None = None) -> None:
        if not message_id:
            return
        if len(text) > EDIT_LIMIT:
            text = text[:EDIT_LIMIT - 1] + "…"
        payload: dict[str, Any] = {"chat_id": chat_id, "message_id": message_id, "text": text, "parse_mode": "HTML"}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            await self._call("editMessageText", payload)
        except TelegramError as err:
            log.warning("editMessageText failed: {}", err)

    async def set_webhook(self, url: str, secret: str) -> None:
        await self._call("setWebhook", {"url": url, "secret_token": secret,
                                        "allowed_updates": ["message", "callback_query"]})

    async def me(self) -> dict[str, Any]:
        return await self._call("getMe", {}) or {}

    async def webhook_info(self) -> dict[str, Any]:
        return await self._call("getWebhookInfo", {}) or {}

    async def set_commands(self) -> None:
        await self._call("setMyCommands", {"commands": [
            {"command": "xarid", "description": "Харид буюртмасини таҳлил қилиш (Excel)"},
            {"command": "bekor", "description": "Бекор қилиш"},
            {"command": "natija", "description": "Натижалар (директор)"},
            {"command": "taklif", "description": "AIPRO таклифлари (директор)"},
            {"command": "qoida", "description": "Қоидалар (директор)"},
            {"command": "bilim", "description": "Билимлар базаси (директор)"}]})
