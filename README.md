# AIPRO — EMJIEM's procurement agent

A supplier's order (Excel) goes in; every line comes back **BUY / ADJUST / WAIT / DO NOT ORDER / HOLD** with a
calculated quantity, the reason and the evidence, in a six-sheet workbook. The Director approves or rejects in
Telegram. **Nothing is ever ordered or paid** — the approval is only recorded (draft POs in SAP are stage 3, not
built). No AI model calculates anything: every figure comes from this code.

Built to EMJIEM's «AIPRO AI Procurement Agent Build Specification» — details, rules and acceptance tests in
[`docs/spec.md`](docs/spec.md).

> **Before switching on:** the owner's decision #4 — AIPRO is purchase advice, the one exception to «never advise
> what to buy», and who sees it. Until then `AIPRO_ENABLED=false`.

---

## 1. How it fits

```
 SAP gateway PC ──push every 30 min──▶ mgmg-api ──▶ mgmg-db ◀──read-only (aipro_reader)──┐
                                                                                         │
 Director ◀──▶ AIPRO's own Telegram bot ◀──webhook──▶ aipro-api ──▶ aipro-db (own tables)
                                                         └──▶ 1C OData (cash, GET only — not connected)
```

- **Own service, own bot, own database** (since 2026-11-28; before that it lived inside mgmg-agents' OPS Manager
  Bot). Nothing AIPRO does can stop the company bots.
- **SAP data is read from mgmg-db** through `aipro_feed` functions only (`scripts/mgmg_reader.sql`): stock per
  warehouse, items, 90-day sales, open POs, open customer-order lines, supplier invoices, stock history, receipts.
  The gateway PC keeps pushing to mgmg-api only — one push, one copy of SAP.
- **Who may use it is read from mgmg-db too:** the people registered in OPS Manager Bot (Telegram id, role, status —
  nothing else). The Director always; other roles only in `AIPRO_UPLOAD_ROLES`; never `it`.
- **Cash** would be 1C's class-5000 balance (cash desks + bank), read directly. **Not connected** (the owner,
  2026-11-28): no `ONEC_*` settings, so the cash check is skipped and the workbook says «cash not verified»
  (lines are not held for it — policy `cash_required` is false). Connect later by adding the three settings.

| Code | What |
| --- | --- |
| 2026-12-03 | **Boss demo** (`scripts/demo_bot.py`, `aipro/demo.py`): AIPRO's real code on a made-up world (10 ДЕМО items, 3 suppliers, 90 days of sales, open POs/orders, debts) on the local Postgres, through a separate demo bot by polling; the sample order shows BUY, ADJUST, WAIT, DO NOT ORDER and HOLD, a transfer, SWOT and an overdue customer. Refuses the real bot and any bot with a webhook. The keyword fallback now reads «<name> дан қанча қолди?» without a code as that item's status. |
| `aipro/app.py` | FastAPI: `/telegram/webhook/{secret}`, `/health`; sets the webhook at start; the 10-minute loop |
| `aipro/flow.py` | the `/xarid` conversation, the workbook delivery, ✅ / ❌ |
| `aipro/watch.py` | re-checks open analyses after each SAP push; 08:30 shortage list; nightly prune |
| `aipro/engine.py`, `demand.py`, `costing.py`, `policy.py` | the decisions (pure, tested offline) |
| `aipro/excel_in.py`, `excel_out.py`, `mapping.py` | reading the order, the workbook, supplier code → SAP item |
| `aipro/snapshot.py`, `store.py` | one frozen snapshot per run; runs, approvals |
| `aipro/mgmg.py`, `onec.py`, `telegram.py`, `db.py` | mgmg-db (read-only), 1C, the bot, own database |
| `database/schema.sql` | own tables, applied at every start (idempotent) |
| `scripts/mgmg_reader.sql` | the read-only login on mgmg-db (run once) |

## 2. Using it (Telegram)

**Write in your own words — AIPRO is an AI agent, like HARI.** «Fenix 8 дан қанча қолди?», «010-02810-10 дан 30 та
олсак бўладими?», «нималар тугаяпти?», «Garmin Distribution учун буюртма тайёрла», «нега 25 та?»,
«тасдиқлайман» / «рад эт» (Director). The AI (`OPENROUTER_API_KEY`, the same key as HARI's works) picks the action;
AIPRO's code computes every number; without a key common phrases still work by keywords. **It runs by itself:**
every working morning at 08:30 it finds what must be bought and sends the Director ready proposals per supplier
(Excel + ✅ / ❌), at most 5 a day, never the same supplier twice in a week; Monday 09:00 the results.
If the bot can't reach mgmg-db it says so («SAP маълумотига уланмаган») instead of staying silent.

The upload way still works:

1. Open AIPRO's bot, send `/xarid`.
2. Send the supplier's order as **.xlsx** (≤ 5 MB, no macros). Columns are found by name — at least a code
   («Артикул / SKU / Код») and a quantity («Количество / Qty / Миқдор»); price, currency, date, discount, terms optional.
3. Tap the **supplier** (or type its name), the **company** (Garmin / Primus / Londry), the **date** it must arrive
   (skipped when every line has one) and the **currency** (only when prices have none).
4. «⏳» → the workbook + a short summary. The Director's copy has **✅ Тасдиқлаш / ❌ Рад этиш**. ✅ runs the
   analysis again on fresh data first; if a decision moved, the new workbook comes back instead.
5. `/bekor` cancels.

**Data files** (no live connection exists for them): send an `.xlsx` with the caption `/manba` — AIPRO recognises
the kind by its columns, shows a summary, saves on ✅ (Director or `AIPRO_UPLOAD_ROLES`):

| Kind | Columns (at least) | Used for |
| --- | --- | --- |
| Supplier quotes | supplier (CardCode), code, price (+ currency, MOQ, pack, lead time, valid until, Incoterm, terms) | other suppliers' clearly cheaper / faster offers next to each purchase line (ALT_SUPPLIER), never put into the order |
| Freight | mode (air / road / sea / rail), transit days, freight % or $ per unit (+ supplier, route, valid until) | «Логистика танлови» on Cash_Risk: arrival by mode vs the customer's date |
| Exchange rates | currency, rate, date | instead of policy rates while ≤ `fx_max_age_days` old |
| Promotions | code, start, end (+ uplift, e.g. 1.5) | past days out of the base demand; planned ones raise the forecast |
| CRM pipeline | customer, code, qty, probability (+ expected date) | a separate «pipeline» scenario only — never demand |

**The Director's commands** (they work while AIPRO is switched off too):

| Command | What |
| --- | --- |
| `/natija` | Business results: forecast error and bias, in-stock share, items out of stock, aged / dead value, days of cover, GMROI, landed-cost variance, supplier on-time, overrides, analysis time — text + `AIPRO_natija.xlsx` (with the backtest) |
| `/taklif` | AIPRO's proposals with evidence (forecast method, supplier lead time, supplier-code map) — ✅ makes a new policy version, ❌ rejects |
| `/bilim` | The knowledge base: send a document (.docx / .pdf / .xlsx / .txt) with the caption `/bilim Номи | тури | эгаси | амал қилиш санаси | тугаш санаси` → ✅ approves it (older version of the same title retired); `/bilim` alone lists what is in force. Used only by the AI explanation (not connected) |
| `/qoida` | The rules as `AIPRO_qoida_v<N>.xlsx` (lead times, MOQ / pack, landed %, critical items, shelf life, season, substitutes, code map, verified deposits, every other setting). Edit, send it back, see what changes, ✅ saves a new version (the old one stays). A file from an older version is refused |

Open analyses are checked again after every SAP push (up to 14 days) and come back marked «қарорлар ўзгарди» when a
decision moves.

## 3. Setting it up (once)

1. **A bot:** @BotFather → `/newbot` → keep the token.
2. **Render:** New → **Blueprint** → `emjiemai/AIPRO`. It creates `aipro-db` and `aipro-api` and asks for:
   `AIPRO_TELEGRAM_BOT_TOKEN` (step 1), `MGMG_READER_URL` (step 3 — leave empty for now), `AIPRO_ENABLED` (`false`),
   `AIPRO_UPLOAD_ROLES` (empty), `AIPRO_CASH_ROLES` (`moliya`), `AIPRO_DIGEST_ENABLED` (`false`).
   `AIPRO_WEBHOOK_SECRET` is generated. 1C is not asked for (not connected).
3. **The read-only door on mgmg-db:** Render → mgmg-db → Connect → External Database URL, then
   ```
   psql "<mgmg-db External Database URL>"
   \i scripts/mgmg_reader.sql
   \password aipro_reader
   ```
   The last line of the script prints counts (stock rows, open PO lines, receipts, people) — they should not be 0.
   Set `MGMG_READER_URL` on aipro-api to `postgresql://aipro_reader:<password>@<mgmg-db host>/mgmg?sslmode=require`
   (the host from the same External URL).
4. **Check:** `https://<aipro-api>.onrender.com/health` → `"database": true`. Send the bot anything: the Director
   gets «AIPRO ҳозир ўчирилган» while it is off — that proves the webhook and the reader work.
5. **Switch on** (after decision #4): `AIPRO_ENABLED=true` → Save.
6. **Remove it from mgmg-agents' settings:** `AIPRO_*` in mgmg-shared are no longer read there.

## 4. Settings

| Setting | Default | What |
| --- | --- | --- |
| `AIPRO_ENABLED` | `false` | Off: the bot says so, the loop does nothing |
| `AIPRO_ADMIN_IDS` | empty | Technical admins' Telegram IDs, comma-separated (admin.py) |
| `AIPRO_UPLOAD_ROLES` | empty | Roles besides the Director that may upload (comma-separated mgmg role slugs; `it` never) |
| `AIPRO_CASH_ROLES` | `moliya` | Who besides the Director sees cash figures |
| `AIPRO_DIGEST_ENABLED` | `false` | 08:30 items that run out before a new order could arrive → the Director |
| `OPENROUTER_API_KEY` | not set | The AI that understands what people write (`AIPRO_AI_MODEL` anthropic/claude-sonnet-5.5, `AIPRO_AI_FALLBACK_MODELS`, `AIPRO_AI_DAILY_LIMIT` 500, providers that don't keep prompts). Empty = keywords only |
| `AIPRO_AUTOPILOT` | `true` | 08:30 Mon–Sat: proposals per supplier to the Director (`AIPRO_AUTOPILOT_MAX_SUPPLIERS` 5); needs `AIPRO_ENABLED` |
| `AIPRO_LEARNING_ENABLED` | `true` | 06:00 AIPRO's own daily sales copy + forecasts; Sunday backtest + proposals (also while AIPRO is off) |
| `AIPRO_MEASURES_WEEKLY` | `true` | Monday 09:00 `/natija` to the Director, unasked |
| `MGMG_READER_URL` | — | mgmg-db as `aipro_reader` |
| `OMAI_READER_URL` | not set | OMAI's ageing facts (`scripts/omai_reader.sql`) — **not connected** |
| `AIPRO_DRAFT_PO_ENABLED`, `SAP_SL_URL`, `SAP_SL_COMPANY`, `SAP_SL_USER`, `SAP_SL_PASSWORD` (`SAP_SL_VERIFY_TLS`, `SAP_PO_CURRENCY`) | off / not set | Draft POs in SAP via Service Layer — **not connected** (owner's decision #5). Without them the Director gets the PO file after ✅ |
| `AIPRO_SHARED_RECORDS_ENABLED` | `false` | Facts for MIYA / CASH / PROFIT / STOCK in `aipro_outbox` (read via `scripts/agents_reader.sql`) — **not connected**, those agents don't exist yet |
| `AIPRO_AI_ENABLED` | `true` | With the key: the AI also adds a short explanation under each summary |
| `ONEC_ODATA_URL` / `ONEC_LOGIN` / `ONEC_PASSWORD` | not set | 1C cash — not connected; empty = cash not verified |

Policy values (lead times, MOQ / pack, freight %, service levels, shelf life…), the supplier-code map and verified
customer deposits are rows in aipro-db: `aipro_policy` (one JSON per version, newest wins; `policy.py` DEFAULTS
fill the gaps), `aipro_sku_map`, `aipro_deposits` — edited with `/qoida` (or AIPRO's `/taklif` proposals). Until filled, conservative defaults are used and listed in the
workbook's Sources_Exceptions sheet.

## 5. Changing things safely

```
pip install -r requirements.txt pyflakes
python scripts/selfcheck.py          # offline, no credentials — must end «All checks passed.»
python -m pyflakes aipro scripts
```

Commit only when both pass, then `git push` — Render deploys `main`. Test with a **separate test bot** locally,
never the production token (its webhook belongs to aipro-api).

### Demo on this PC (made-up data)

To show AIPRO without any company data: create a **separate demo bot** in @BotFather (never @mgmaiprobot), then

```
D:\MGM\mgmg-agents\.venv\Scripts\python.exe D:\MGM\AIPRO\scripts\demo_bot.py
```

and paste its token (hidden, not saved). It starts the local Postgres (`D:\MGM\localdb`, database `aipro_demo`),
AIPRO's own server on http://127.0.0.1:8800/health and polls the demo bot (no webhook, no public address). Every
product, supplier, customer and sale comes from `aipro/demo.py` and is marked ДЕМО/DEMO; whoever writes to the demo
bot is its Director. In the bot: /start sends a sample supplier order and what to try; /demo_morning runs the 08:30
autopilot now. It runs only while the window is open; Ctrl+C stops it. The real service never imports `aipro/demo.py`.

## 6. Change log

| Date | Change |
| --- | --- |
| 2026-12-02 | `scripts/connect-mgmg.ps1`: connects AIPRO to mgmg-db in one command — asks for mgmg-db's External URL (hidden, not saved), runs `mgmg_reader.sql`, sets a random password, checks the login, copies MGMG_READER_URL to the clipboard. Tested on a local copy: the login reads only `aipro_feed`, can't write, running twice is safe. |
| 2026-11-30 | **Over-ordering bug fixed (aipro-1.1.0).** SAP pushes ~14 days of sales lines; they were read as 6 weeks with four invented zero weeks, so every item looked intermittent and its safety stock was inflated. Only complete weeks the feed covers count now (AIPRO's own history once it has 4 weeks; else the Poisson assumption). **Spec gaps closed:** supplier credit in the dated cash (`supplier_credit_usd`, `credit_must_be_approved`; over it = due on arrival) and arrears to the order's supplier; one-off sales proposed on /taklif, left out only after ✅ (`one_off_sales`); promotions file (/manba): past days out of the base demand when daily sales exist (else flagged), planned ones raise the forecast; transfers use each warehouse's share of the forecast; delivery = entered stages + transit + delay (`stage_days`, `transit_delay_pct`; unknown says so); the whole order split over suppliers (a suggestion: MOQ, smallest order, fixed order cost); an early backtest when forecasts drift (`drift_ratio`). /manba files are saved by the person who sent them, as documented. Not built: Teams / staff-app upload (Telegram is used). |
| 2026-11-30 | **Technical admin** (`admin.py`): Telegram IDs in `AIPRO_ADMIN_IDS` (anyone sees their own number with /id). /admin state + switches, /odamlar, /ruxsat, /ruxsatsiz. No company figures, no approving; never grants to oneself, another admin or IT; the Director is told of every grant (with a button to undo) and switch-on, else nothing changes. Switches set from the bot override Render. A person whose access was taken away gets nothing more, open analyses included. |
| 2026-11-30 | **Fix: the bot never answered.** Render's generated `AIPRO_WEBHOOK_SECRET` is base64 (always with «=»); Telegram refuses such a secret token, so the webhook was never set. Path and header now use hex made from it (`settings.webhook_token`), tested with Render-like values; the webhook is checked every 10 minutes; another service's bot is never taken over. `/health/check` shows the bot's name, Telegram's answer and why mgmg-db refuses (categories only). |
| 2026-11-28 | **AIPRO is an AI agent that runs by itself** (the owner: «like HARI»). `agent.py`: any message in the person's own words → one allowed action (item status, check items, shortages, a supplier's order made by AIPRO, explain the last analysis, a knowledge question, approve / reject, results, rules…) — chosen by the AI (`llm.py`, HARI's way: OpenRouter, fallbacks, daily limit, no-data-collection providers) or by keywords without a key; names and quantities the AI didn't see in the message are dropped; the engine computes every number. `autopilot.py`: 08:30 Mon–Sat proposals per supplier to the Director. Never silent: no mgmg-db → «SAP маълумотига уланмаган». 220 checks; end to end on local Postgres with a stand-in AI. |
| 2026-11-28 | **Analogues and SWOT.** Policy `analogues` (new item → approved similar item × factor): a new product without its own history takes the analogue's demand, flagged ANALOGUE_USED, confidence −0.15. Cash_Risk gets an evidence-linked SWOT: stock that avoided buying, single-supplier items, other suppliers' offers, transfers / substitutes, season ending (`season_end_index`), product replacement, lower-demand and disruption scenario effects. |
| 2026-11-28 | **Data files, supplier comparison, pipeline, shared records.** `/manba` (`sources.py`): supplier quotes, freight, exchange rates, CRM pipeline from approved files — checked, summarised, saved on ✅; expired quotes never used. Other suppliers' offers clearly cheaper landed (≥ `alt_supplier_min_saving`) or arriving before a shortage are shown per line (ALT_SUPPLIER, Summary section). Freight options vs customer dates on Cash_Risk. The pipeline is its own scenario. Shared records for other agents (`shared.py`, `aipro_outbox`, `agents_reader.sql`) built, off. Whole service checked end to end on local Postgres (incl. a fake SAP: one draft, a second tap finds it). |
| 2026-11-28 | **Built, not connected:** draft POs in SAP (`draft_po.py`: fresh re-check, every line inside the approval, one draft per approval, a retry finds the run's draft in SAP first — never a second; the PO file is sent after every ✅ meanwhile); 1C receivables / payables / advances by account group (`onec.position`, Cash_Risk — when 1C is connected); the knowledge base (`knowledge.py`, `/bilim`, versioned, reviewed, in-force dates; full-text search) and the AI explanation (`ai.py`: no customer refs, cash or people sent; dropped when it uses a number it wasn't given). |
| 2026-11-28 | **Learning, proposals, rules, results** (spec «Learning must improve measurable decisions», «editable approved policy», «Measure business results»). `learning.py`: AIPRO's own daily sales copy (`aipro_sales_daily`) and its forecasts (`aipro_forecasts`) every morning; Sunday rolling-origin backtest (train 90 days, test 28, no future data; windows > 20 % out of stock skipped) of current / 28-day average / exponential smoothing / Croston-SBA by segment (`aipro_backtests`); a method only proposed when ≥ 5 % better on ≥ 20 windows; policy `forecast_methods` uses it after 8 weeks of own history; the backtest error lowers confidence. `proposals.py` + `/taklif`: forecast-method, lead-time and code-map proposals with evidence, ✅ = new policy version. `rules.py` + `/qoida`: the rules as a workbook round trip, diff shown, ✅ saves (stale files refused). `measures.py` + `/natija` (and `AIPRO_MEASURES_WEEKLY`). Checked end to end on local Postgres. |
| 2026-11-28 | **Customer debt and OMAI ageing.** Customer debt from SAP's open invoices (`aipro_feed.ar_open`, run the updated `mgmg_reader.sql` again on mgmg-db): a firm order from a customer overdue more than policy `ar_overdue_days` (30) is flagged CUSTOMER_OVERDUE (the order still counts; debt is never cash); Cash_Risk shows those customers' debt per currency and overdue supplier invoices (director / cash roles only). **OMAI ageing — written, not connected:** with `OMAI_READER_URL` (run `scripts/omai_reader.sql` on OMAI's database first) OMAI's expired / damaged own units come off the usable stock and its aged / dead values replace the estimate. Unset = nothing read. |
| 2026-11-28 | **Existing assets before buying** (spec step 6): stock is kept per warehouse; a warehouse short of its own firm orders before a new order could arrive gets a **transfer** suggestion from a warehouse with spare; open POs due after the first shortage day are named to **ask the supplier for earlier delivery**; policy `substitutes` (item → approved alternatives, `substitute_keep_days`) offers **substitutes** with spare stock. Suggestions only — the need is unchanged. Shown in Stock_Demand (4 new columns) and the Summary («Харид қилишдан олдин»). |
| 2026-11-28 | **1C not connected** (the owner): `ONEC_*` taken out of render.yaml; the cash check is skipped («cash not verified» in the workbook). The 1C code stays for later. |
| 2026-11-28 | **AIPRO is its own service** (the owner): moved out of mgmg-agents (`integrations/procurement/`) into this repo — own Telegram bot, own Render service `aipro-api` and database `aipro-db`; SAP data and people read from mgmg-db as `aipro_reader` (`aipro_feed` functions, read-only, like OMAI's `omai_reader`); 1C cash read directly. Engine, workbook and approval rules unchanged (91 checks carried over, 21 new for the service: reader functions, supplier ranking, 1C cash, who may use the bot, webhook secret). Checked end to end on a local Postgres: the reader can't read or write any mgmg table, a whole `/xarid` conversation to an approval, no second approval. |
| 2026-11-24 | AIPRO stages 1–2 built inside mgmg-agents, switched off (spec 38). |
