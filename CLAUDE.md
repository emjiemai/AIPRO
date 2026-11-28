# CLAUDE.md — AIPRO

EMJIEM's procurement agent as its own service (README.md first, then docs/spec.md).

## Rules
- **Never orders or pays.** The approval is recorded only; SAP writes (draft POs) wait for the owner's decision #5.
- **No AI calculates a figure.** Every quantity and amount comes from `aipro/engine.py` & co.
- **Read-only into mgmg-db:** only through `aipro_feed` functions (`scripts/mgmg_reader.sql`). A new read = a new
  function there + `mgmg.py` + a check in `scripts/selfcheck.py`. Never a table grant, never a write.
- **AIPRO's own bot only** (`AIPRO_TELEGRAM_BOT_TOKEN`) — never a token of mgmg-agents' bots.
- **Who:** the Director (`operatsion_direktor`) always; others only in `AIPRO_UPLOAD_ROLES`; `it` never (IT sees no
  company figures). Cash figures: the Director + `AIPRO_CASH_ROLES`.
- **Every text a person sees is Uzbek Cyrillic**, polite «сиз». Code, docs, commits: English.
- **Logs keep counts and error types only** — never figures, names or file contents.
- Before switching on: the owner's decision #4 (the exception to «never advise what to buy»).

## Working
- Commit only if `python scripts/selfcheck.py` ends «All checks passed.» and `python -m pyflakes aipro scripts` is
  clean. Add checks for every change; update README.md (with a §6 change-log line) and docs/spec.md.
- Windows: psycopg async needs `asyncio.WindowsSelectorEventLoopPolicy()` when run locally.
