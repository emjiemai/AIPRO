# 38 — AIPRO, the procurement agent (2026-11-24)

**Why:** EMJIEM's build specification «AIPRO AI Procurement Agent» (`D:\MGM\_TEXNIK_TOPSHIRIQ\AIPRO_AI_Procurement_Agent_Build_Specification_EN.docx`,
references checked 06.11.2026): recommend what to buy, what to avoid, how much, from whom and when — from demand,
stock, incoming supply, customer orders, profitability, logistics and cash — with evidence, a calculated quantity and
a short reason on every line. Garmin, Tanita, Primus, parts, detergents and LONDRY supplies. It works around the
clock as its own always-on service `aipro-api` with its own Telegram bot and database (since 2026-11-28, the
owner: «make it separate»; before that it lived inside mgmg-api). SAP data and who is who are read from mgmg-db
read-only (`aipro_reader`, `scripts/mgmg_reader.sql`).

**Scope built (the spec's stages 1–2):** read-only analysis of an uploaded order and the approval recorded.
**Not built yet (stage 3, by the spec only after acceptance):** draft purchase orders in SAP, learning / backtesting
of forecast models, the knowledge base of procurement SOPs. Nothing is ever ordered or paid by AIPRO.

**Switch:** `AIPRO_ENABLED` (false). Off = `/xarid` isn't taken, the loop does nothing; the tables exist (schema).

**Before switching on — the owner's decisions** (`docs/plans/2026-11-09-new-specs-plan.md`): **#4** AIPRO is
purchase advice, so it needs the owner's explicit exception to «never advise what to buy» (27.10, said about the
Garmin stock list) and who may see it — the build defaults to the Director only. **#5** SAP writes (draft POs) stay
out until the gateway has a write path. **#1** personal data: AIPRO sends nothing to any AI (no model is called at
all in this build), so it does not touch that rule; customer references on order lines stay in our database.

## The flow (AIPRO's own bot, Uzbek Cyrillic)

`/xarid` (`/харид`, `/aipro`) → «send the Excel order» → the file is checked and read → **supplier** (buttons: the SAP
suppliers that delivered or have on order the most of these items; or typed, matched by name; or «unknown» — then no
additional suggestions) → **company** (Garmin / Primus / Londry) → **target date** (skipped when every line has one;
+30/45/60/90 days, typed, or the normal lead time) → **currency** (only when prices have none) → «⏳» → the workbook +
a short summary. `/bekor` cancels. One conversation per person; a new `/xarid` cancels the unfinished one.

**Who:** the Director always; other roles only in `AIPRO_UPLOAD_ROLES` (comma-separated slugs, default empty; «it» is
never accepted — IT sees no company figures). **Cash figures** (1C cash, reserve, payment schedule, deposits,
supplier invoices) only for the Director and `AIPRO_CASH_ROLES` (default `moliya`) — for others they are not written
into the file at all (the spec: hiding a sheet is not enough).

**Approval:** only the Director sees ✅ Тасдиқлаш / ❌ Рад этиш. ✅ first runs the analysis again on fresh data (the
spec: refresh before approval); if any decision or quantity moved, the new workbook comes back «қарорлар ўзгарди» and
nothing is approved. Otherwise `aipro_approvals` keeps exactly what was approved — item, quantity, unit price,
supplier, terms, maximum spend; one per run (primary key — a retried tap can't approve twice). Re-uploading an
approved file is refused; an analysed one is superseded by the new run. `store.approval_covers` is the check a
future draft PO must pass: another item, a larger quantity, a higher price or other terms need a new approval.

## Around the clock (`watch.py`, from `aipro/app.py`'s loop, every 10 minutes)

* Open analyses (waiting for the Director, ≤ 14 days, then «expired») are run again when SAP has pushed newer stock /
  PO / SO data than they saw (every 30 min in practice) — one snapshot per round for all. Moved decisions → the
  uploader and the Director get the new workbook, titled «🔄 … N та қарор ўзгарди».
* `AIPRO_DIGEST_ENABLED` (false): 08:30 the Director gets the items that will run out before a new order could
  arrive (to the Director only — the Garmin manager's «never advise what to buy» stands).
* 03:00 snapshots no live run needs (older than 120 days) are pruned.

## Data — one authoritative source per field (`snapshot.py`)

| Field | Source | Rule |
| --- | --- | --- |
| Stock per warehouse | SAP OITW (`stock_items` push) | faulty / брак / носоз / quarantine warehouses kept apart, never stock |
| Item master | SAP OITM (`products`) | group, committed, on order, AvgPrice, LastPurPrc, purchasable / frozen; non-stock items left out |
| Sales | SAP invoices − credit notes (`item_sales_90d`; weekly shape from `sales_lines`) | Billz cheques reach SAP as invoices (checked daily, spec 17) — never added on top; a line pushed twice counts once |
| Firm demand F | SAP open SO lines (`so_open_lines`, OpenQty) | overdue / undated = today |
| Inbound I | SAP open PO lines (`po_open`, OpenQty) | partial receipts already off; undated or > 14 days overdue = uncertain, left out |
| In-stock days | `stock_history` | days with usable stock; before history began = in stock (lower rate, the safe side) |
| Suppliers, last receipt | `po_open` + `stock_moves` receipts | |
| Supplier invoices due | SAP `ap_open` | USD, overdue = today |
| Cash | 1C class-5000 balances (`onec.cash`, 40 s) | so'm; unreadable = «cash not verified» (or HOLD with `cash_required`) |
| Customer debt | SAP open invoices (`ar_open`, AR-aging push) | per currency, never summed across; firm orders from customers overdue > `ar_overdue_days` → CUSTOMER_OVERDUE (flag only); never cash |
| Overdue supplier invoices | SAP `ap_open` past `DocDueDate` | Cash_Risk |
| Warehouse ledger (off) | OMAI's weekly ageing (`omai_reader.sql`, `OMAI_READER_URL`) | own expired / damaged / quarantined units off S (OMAI_UNUSABLE); OMAI's aged / dead value |
| Customer deposits | `aipro_deposits` (finance enters, verified + cleared) | never inferred from SAP or expected receipts |

Freshness (policy `max_age_hours`): critical sources (SAP stock, PO, SO, sales, products) stale or cut at the gateway's
limit → every line HOLD (STALE_DATA). The used part of the snapshot is stored (`aipro_snapshots`, ~1 KB per item):
the same snapshot + policy version + code version give the same fingerprint (`engine.fingerprint`).

## The calculation (`engine.py`, `demand.py`, `costing.py` — pure, no AI)

Over lead time + review interval (horizon): **need = F + U + SS − S − I**, checked day by day.

* **Lead time:** policy per supplier, else the median (ShipDate − DocDate) of the item's (then the supplier's) open
  POs, else `default_lead_days` (45). Arrival = the target date if it is not before today + lead time.
* **Demand rate:** 90-day net quantity ÷ days in stock (never ÷ 90 when it was out of stock); fewer than 14 known days
  → the floor, labelled; season index by group and month (policy); σ from weekly sales (else Poisson); ABC by value
  over all items, XYZ by variation, intermittent flagged.
* **U** = forecast over the horizon − F (firm orders consume the forecast, never both).
* **S** = usable stock − stock reserved for SO lines due **after** the horizon (committed stock inside F stays in S:
  a reservation is deducted once).
* **SS** = z(service level by ABC; critical items 0.99) × σ × √lead; critical spares at least `critical_min_stock`.
* **Timing:** the need is the largest gap on any day from the order's arrival to the horizon end — a receipt after a
  customer's date can't cover it. A shortage before an order could arrive is reported (SHORTAGE_BEFORE_ARRIVAL:
  expedite, transfer or customer date).
* **Rounding:** pack and MOQ only when need > 0; a rounding past `max_coverage_days` is flagged; the need itself past
  it is capped. Shelf life (policy) caps the quantity (FEFO). Phase-out items: firm orders only.
* **Existing assets first** (step 6, 28.11): stock per warehouse (`Item.by_whs`); `warehouse_transfers` — a warehouse
  whose firm orders due before the new order's arrival exceed its own stock is covered from warehouses with stock
  beyond their own such orders; `expedite_lines` — open POs due after the first shortage day (ask for earlier
  delivery); `substitutes` — policy-approved alternatives with stock beyond their firm orders and
  `substitute_keep_days` of their own sales. Suggestions only (TRANSFER_POSSIBLE / EXPEDITE_PO /
  SUBSTITUTE_AVAILABLE); the need is unchanged.
* **Several lines of one item** share its need in order (SHARED_NEED). Exact duplicate rows → HOLD.
* **Decisions:** BUY = the request equals the need; ADJUST = recalculated quantity; WAIT = covered by stock or inbound
  (0 + review date); DO NOT ORDER = no demand, excess stock (> 365 days' cover), policy / SAP block, margin below
  `min_margin_pct` without firm orders (0 + reason); HOLD = unknown / ambiguous SKU, unknown unit, bad quantity,
  duplicate, stale data, missing cost or FX rate, unverified deposit, cash (blank).
* **Cost:** net price (discount applied — it never changes the quantity) × FX (policy, USD per unit) ÷ unit factor;
  landed = + freight / insurance / duty / handling % (policy, by supplier); VAT (12 %) cash timing only. Margin from
  SAP's 90-day sales value ÷ quantity.
* **Cash by date:** advance at order, balance at arrival + net days (terms parsed: «30% advance, 70% net 30»,
  «100% предоплата»; else policy default 100 % advance), freight/duty/VAT at arrival, plus SAP supplier invoices due —
  against 1C cash − reserve. Breach → the basket is cut, lowest priority first (no firm orders, class C, lowest margin);
  firm customer quantities are kept; still short → «financing decision needed».
* **Scenarios** (Cash_Risk): base · lower demand (−20 %) · disruption (+30 days lead, +10 % FX, supplier credit
  withdrawn).
* **Confidence** falls with name-matched SKUs, short history, intermittent demand, default lead time, SAP price,
  default landed costs, stale secondary sources, unverified cash.

## Learning, proposals, rules, results (28.11)

* **Learning** (`learning.py`, every morning 06:00 and Sunday 07:00 from the watch loop; `AIPRO_LEARNING_ENABLED`):
  own daily sales copy from SAP's sales lines (`aipro_sales_daily`), the day's 28-day forecasts (`aipro_forecasts`),
  rolling-origin backtests by segment (`aipro_backtests`: current, ma28, ses, croston-SBA; train 90 / test 28 / step
  7; test windows > 20 % out of stock skipped). `pick`: a method beating current by `backtest_min_gain` on ≥
  `backtest_min_points` windows becomes a proposal — never applied by itself. Policy `forecast_methods` by segment is
  used once an item has 56 days of AIPRO's own history (else METHOD_FALLBACK). Confidence −0.1 (segment WAPE > 60 %)
  or −0.2 (> 100 %).
* **Proposals** (`proposals.py`, `/taklif`): forecast method (backtest), supplier lead time (≥ 3 open POs, median ≥ 7
  days and 25 % off policy), code map (an unknown supplier code seen twice whose file name matches one SAP item).
  One open proposal per policy path; ✅ = a new policy version (or the map row), ❌ = rejected.
* **Rules** (`rules.py`, `/qoida`): the effective rules as a workbook; sent back → checked (unknown keys, numbers,
  service levels, duplicate deposits, macros refused) → the diff → ✅ saves a new policy version + replaces the code
  map and deposits in one transaction. Based on an older version → refused.
* **Results** (`measures.py`, `/natija`, `AIPRO_MEASURES_WEEKLY`): the spec's measures; a figure without data is N/A
  with the reason (cash forecast error needs 1C).

## Built, not connected (28.11)

* **Draft PO** (`draft_po.py`; `AIPRO_DRAFT_PO_ENABLED` + Service Layer settings; owner's decision #5): from a
  recorded approval only; fresh re-check, `store.approval_covers` (else «new approval needed»); one `Drafts` /
  oPurchaseOrders per approval (`aipro_po_drafts`, run id key, Comments «AIPRO run <id>»); a retry looks the run's
  draft up in SAP first. Meanwhile ✅ sends `AIPRO_PO_….xlsx` to enter by hand.
* **1C** (`onec.position`; not connected by the owner): cash + receivables (40xx), advances paid (43xx), payables
  (60xx), advances received (63xx) — Cash_Risk, director / cash roles; the account groups to be verified on the real
  chart when connected.
* **Knowledge base** (`knowledge.py`, `/bilim`): versioned by title, owner, effective / expiry dates, draft → ✅ by
  the Director; only approved documents in force are searched; used only by the AI explanation.
* **AI explanation** (`ai.py`; `AIPRO_AI_ENABLED`, `OPENROUTER_API_KEY`, `AIPRO_AI_MODEL`; owner's decision #1): facts
  without customer refs, cash or people + up to 3 knowledge passages; an answer with a number not in the facts is
  dropped; appended to the summary only.

## Data files, suppliers, pipeline, shared records (28.11)

* `/manba` (`sources.py`): quotes / freight / fx / pipeline recognised by column names; draft → ✅ → `aipro_quotes`,
  `aipro_freight`, `aipro_fx`, `aipro_pipeline` (pipeline replaced as a whole). Quotes resolved to SAP items by SAP
  code or `aipro_sku_map`; used only while valid (`valid_until`, else `quote_max_age_days` after upload).
* `engine.with_fx`: fresh rates (≤ `fx_max_age_days`) replace policy rates, named in the assumptions; the snapshot
  keeps them (reproducible).
* `engine.alternatives` / ALT_SUPPLIER: another supplier's offer ≥ `alt_supplier_min_saving` cheaper landed, or
  arriving before a shortage the chosen supplier can't cover; MOQ fit shown; never put into the order.
* `excel_out.logistics_rows`: freight options for the supplier (and «*») — arrival vs the earliest firm customer date.
* Scenario «pipeline»: CRM quantity × probability added to the forecast, in the scenario table only.
* `shared.py` (`AIPRO_SHARED_RECORDS_ENABLED`, off): stock (shortages), miya (transfer / expedite tasks), profit
  (margins), cash (approved payment schedule) → `aipro_outbox`; read via `aipro_shared.records(channel, since)`.

## Analogues and SWOT (28.11)

* `engine.analogue_rate`: policy `analogues` {new: {code, factor}} — only while the item's own history is short or
  empty; ANALOGUE_USED, confidence −0.15. New Garmin models replacing old ones: `phase_out_items` (old: firm orders
  only) + `substitutes` (offer the old stock) + `analogues` (the new one's demand from the old).
* `engine.swot` → Cash_Risk: S (avoided buying, WAIT lines), W (single-supplier items), O (other offers, transfers /
  substitutes), T (season ending below `season_end_index` in the next 3 months, product replacement, the low-demand
  and disruption scenarios' effect) — each with its evidence.

## Corrections and gaps closed (30.11, aipro-1.1.0)

* **Variability:** `snapshot.weekly_sales` counts only complete weeks the feed reaches; `weekly_from_daily` takes over at
  4 weeks of AIPRO's own copy. Fewer than 4 weeks = unknown (Poisson), never zeros.
* **Credit:** `engine.credit_limit` / `_payments` — deferred balances inside the approved credit, the rest on arrival.
* **One-off sales:** `snapshot.one_off_candidates` → /taklif → `apply_one_offs` (90 days).
* **Promotions:** `apply_promotions` (past), `plan_item` (planned × uplift); ONLY with daily sales, else PROMO_IN_HISTORY.
* **Warehouses:** `warehouse_transfers` = max(firm orders, the warehouse's share of the forecast) until the arrival.
* **Delivery:** `excel_out.stage_days` + transit + delay by mode; nothing entered = «номаълум (фақат йўл)».
* **Whole order:** `engine.supplier_mix` — every combination of up to 8 suppliers; lateness first, then landed cost.
* **Drift:** `learning.drift_check` daily → an early backtest.

## The workbook (`excel_out.py`)

Summary · Order_Review (every uploaded line: SKU, requested / recommended, decision, dates, supplier, prices, landed
cost, total, margin, reason code + text, evidence F/U/SS/S/I…, confidence) · Additional_Items (the supplier's other
items short — never put into the order) · Stock_Demand · Cash_Risk · Sources_Exceptions (sources and their age, HOLD
reasons, assumptions, policy values used, snapshot / policy / code versions, fingerprint, approval history).
Frozen headers, filters, colour legend, explicit currency (USD = SAP's local currency) and dates; `common.excel.as_text`
(no formula from a product name).

## Reading the file (`excel_in.py`, `mapping.py`)

Only `.xlsx` (zip without `vbaProject.bin`); `.xlsm/.xlsb/.xls` refused; ≤ 5 MB, ≤ 2000 rows; `data_only` (no formula
evaluated). Headers by name on the first 30 rows of the first 5 sheets (EN / RU / UZ synonyms) — code and quantity
columns required, else refused. Totals rows skipped. Mapping: `aipro_sku_map` (supplier + code → SAP code + unit
factor), then the SAP code (any case), then an exact unique item name; otherwise HOLD. A unit other than pieces needs
its factor in the map.

## Demo (3.12)

`scripts/demo_bot.py` runs the unchanged AIPRO (server, engine, agent, autopilot) on a local Postgres with
`aipro/demo.py` standing in for the `aipro.mgmg` reads: a made-up world marked ДЕМО/DEMO, built so one sample order
gets all five decisions plus a transfer, an earlier-delivery ask, SWOT and an overdue customer. A separate demo bot is
read by polling; the real bot and any bot with a webhook are refused. Nothing of the real service imports it.

## Tables

`aipro_policy` (versioned JSON; `policy.DEFAULTS` fill gaps; unknown keys refused) · `aipro_sku_map` ·
`aipro_deposits` · `aipro_snapshots` · `aipro_runs` · `aipro_approvals`. None is open on `/db` or copied to IT's
local database (company figures). Policy, SKU map and deposits are filled by SQL for now (on the Director's /
finance's word) — a screen for them is the next step.

## Logs

Counts only (`aipro_file_read` rows, `aipro_analysed` lines / additional / holds, `aipro_recheck`, `aipro_digest`,
`aipro_approved` lines) — never figures, items or names.

## Needed from EMJIEM

Supplier lead times, MOQ and pack sizes (`lead_days_by_supplier`, `order_rules`, `supplier_rules`); freight / duty %
(`landed_cost_pct_by_supplier`); the service levels, cash reserve, critical spares, shelf lives, season indexes; the
SKU map for supplier codes; finance's verified deposits. Until then the conservative defaults apply and are listed on
Sources_Exceptions as assumptions.

## Tests

`scripts/selfcheck.py` `test_aipro` (91 checks, offline; `test_service` adds 21 for the service): the spec's worked example (F 10 + U 30 + SS 5 − S 12 − I 8 =
25 → ADJUST 50 → 25) and the eight acceptance tests — 1 counted once (sales lines, PO lines, receipts), 2 no overlap /
one reservation / late inbound, 3 discount / aged stock / MOQ / cash, 4 HOLD cases, 5 expiry / critical spare / season /
FX / delayed PO / credit withdrawn, 6 reproducible + workbook totals, 7 approvals, 8 macros / roles / formulas / cash
privacy — plus reading, mapping, policy, steps and the watch.
