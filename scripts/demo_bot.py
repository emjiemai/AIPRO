"""AIPRO DEMO on this PC: the real AIPRO server (FastAPI, http://127.0.0.1:8800/health) on a local Postgres database,
with made-up shop data (aipro/demo.py) and a separate DEMO Telegram bot that reads messages by polling (no webhook,
no public address).

    D:\\MGM\\mgmg-agents\\.venv\\Scripts\\python.exe D:\\MGM\\AIPRO\\scripts\\demo_bot.py

It asks for the demo bot's token (from @BotFather, hidden, not saved). It refuses AIPRO's real bot. Ctrl+C stops it.
In the bot: /start sends the sample order and what to try; /demo_morning runs the 08:30 autopilot now.
Local database: the Postgres in D:\\MGM\\localdb (started if it isn't), database «aipro_demo».
"""

from __future__ import annotations

import asyncio
import getpass
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
PG_BIN = Path(r"D:\MGM\mgmg-agents\.venv\Lib\site-packages\pgserver\pginstall\bin")
PG_DATA = Path(r"D:\MGM\localdb\data")
PG_PORT = 54913
DB_NAME = "aipro_demo"
HTTP_PORT = 8800
REAL_BOT = "mgmaiprobot"

WELCOME = ("<b>AIPRO — ДЕМО</b>\nБу ердаги ҳамма товар, етказиб берувчи, мижоз ва сотув ўйлаб топилган — "
           "ҳақиқий маълумот эмас. AIPRO'нинг коди ҳақиқий.\n\nСинаб кўринг:\n"
           "1) /xarid ёзинг, кейин юқоридаги буюртма файлини қайта юборинг\n"
           "2) «нималар тугаяпти?»\n3) «ДЕМО соат A1 дан қанча қолди?»\n"
           "4) «DEMO Chemicals учун буюртма тайёрла»\n5) /demo_morning — эрталабки автопилот ҳозир\n"
           "6) /natija — натижалар, /qoida — қоидалар")


def start_postgres() -> None:
    """The local Postgres, started when it doesn't answer; the demo database created when missing."""
    ready = subprocess.run([str(PG_BIN / "pg_isready.exe"), "-q", "-h", "127.0.0.1", "-p", str(PG_PORT)])
    if ready.returncode != 0:
        print("Starting local Postgres…")
        subprocess.run([str(PG_BIN / "pg_ctl.exe"), "-D", str(PG_DATA), "-o", f"-h 127.0.0.1 -p {PG_PORT}",
                        "-l", str(PG_DATA.parent / "pg_start.log"), "start"], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(40):
            if subprocess.run([str(PG_BIN / "pg_isready.exe"), "-q", "-h", "127.0.0.1", "-p", str(PG_PORT)]).returncode == 0:
                break
            import time
            time.sleep(1.5)
        else:
            raise SystemExit("Local Postgres did not start (see D:\\MGM\\localdb\\pg_start.log).")
    import psycopg

    with psycopg.connect(f"postgresql://postgres@127.0.0.1:{PG_PORT}/postgres", autocommit=True) as conn:
        if not conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (DB_NAME,)).fetchone():
            conn.execute(f"CREATE DATABASE {DB_NAME}")


def configure(token: str) -> None:
    """Settings for the demo, before AIPRO is imported (only this process; the real service is untouched)."""
    os.environ.update({
        "DATABASE_URL": f"postgresql://postgres@127.0.0.1:{PG_PORT}/{DB_NAME}", "MGMG_READER_URL": "",
        "AIPRO_TELEGRAM_BOT_TOKEN": token, "AIPRO_WEBHOOK_SECRET": "", "PUBLIC_URL": "", "RENDER_EXTERNAL_URL": "",
        "AIPRO_ENABLED": "true", "AIPRO_AUTOPILOT": "true", "AIPRO_MEASURES_WEEKLY": "false",
        "AIPRO_LEARNING_ENABLED": "false", "AIPRO_DIGEST_ENABLED": "false", "AIPRO_ADMIN_IDS": "",
        "AIPRO_DRAFT_PO_ENABLED": "false", "AIPRO_SHARED_RECORDS_ENABLED": "false", "OMAI_READER_URL": "",
        "ONEC_ODATA_URL": "", "ONEC_LOGIN": "", "ONEC_PASSWORD": "",
    })


async def handle(update: dict[str, Any]) -> str:
    """The demo's own commands, then AIPRO itself (the same handler the real webhook calls)."""
    from aipro import app, autopilot, demo
    from aipro.telegram import TelegramBot
    from aipro.timeutil import now_local

    message = update.get("message") or {}
    chat = (message.get("from") or {}).get("id") or ((update.get("callback_query") or {}).get("from") or {}).get("id")
    if chat:
        demo.people.touch(int(chat))
    text = (message.get("text") or "").strip().lower().split("@")[0]
    if text in ("/start", "/demo"):
        async with TelegramBot() as bot:
            await bot.send_file(await demo.order_file(), "AIPRO_DEMO_buyurtma.xlsx", str(chat))
            await bot.send_message(WELCOME, chat_id=str(chat))
        return "demo_welcome"
    if text == "/demo_morning":
        from aipro.db import execute

        await execute("UPDATE aipro_runs SET status = 'cancelled' WHERE file_name = %s AND status = 'analysed'",
                      (autopilot.LABEL,))  # so the demo can be shown again
        async with TelegramBot() as bot:
            await bot.send_message("08:30 автопилоти ҳозир ишга туширилди…", chat_id=str(chat))
        out = await autopilot.morning(now_local(), uuid.uuid4())
        return f"demo_morning {out}"
    return await app.handle_update(update)


async def poll(token: str, transport: Any = None, once: bool = False) -> None:
    """Telegram long polling → ``handle``. Refuses AIPRO's real bot or any bot that has a webhook (a server uses it)."""
    import httpx

    async with httpx.AsyncClient(base_url=f"https://api.telegram.org/bot{token}", timeout=70.0,
                                 transport=transport) as tg:
        me = (await tg.post("/getMe")).json()
        if not me.get("ok"):
            raise SystemExit("Telegram refused this token. Copy it again from @BotFather.")
        name = me["result"].get("username", "")
        if name.lower() == REAL_BOT:
            raise SystemExit(f"@{name} is AIPRO's real bot — make a separate demo bot in @BotFather.")
        hook = (await tg.post("/getWebhookInfo")).json().get("result", {}).get("url")
        if hook:
            raise SystemExit(f"@{name} is used by a server (it has a webhook). Use a new bot just for the demo.")
        print(f"Demo bot @{name} is listening. Open it in Telegram and send /start. Ctrl+C stops.")
        offset = None
        tasks: set[asyncio.Task] = set()
        while True:
            body = {"timeout": 0 if once else 50, "allowed_updates": ["message", "callback_query"]}
            if offset is not None:
                body["offset"] = offset
            try:
                got = (await tg.post("/getUpdates", json=body)).json()
            except httpx.HTTPError:
                await asyncio.sleep(3)
                continue
            for update in got.get("result", []):
                offset = update["update_id"] + 1
                task = asyncio.create_task(handle(update))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
            if once:
                await asyncio.gather(*tasks)
                return


async def serve(token: str) -> None:
    """AIPRO's own server on 127.0.0.1 (its startup: schema, the 10-minute loop) and the polling, together."""
    import uvicorn

    from aipro import app, demo
    from aipro.timeutil import today_local

    demo.install(today_local())
    server = uvicorn.Server(uvicorn.Config(app.app, host="127.0.0.1", port=HTTP_PORT, log_level="warning"))
    print(f"AIPRO server: http://127.0.0.1:{HTTP_PORT}/health  (database {DB_NAME} on local Postgres)")
    await asyncio.gather(server.serve(), poll(token))


def main() -> None:
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())  # psycopg async on Windows
    token = os.environ.get("AIPRO_DEMO_BOT_TOKEN") or getpass.getpass("Demo bot token from @BotFather (hidden): ")
    token = token.strip()
    if ":" not in token:
        raise SystemExit("That doesn't look like a bot token (123456789:ABC…).")
    start_postgres()
    configure(token)
    sys.path.insert(0, str(ROOT))
    try:
        asyncio.run(serve(token))
    except KeyboardInterrupt:
        print("Demo stopped.")


if __name__ == "__main__":
    main()
