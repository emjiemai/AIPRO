-- AIPRO's own database (aipro-db). Applied by aipro-api on every start (aipro/db.py apply_schema): idempotent.
-- SAP data and people are NOT here — they are read from mgmg-db as aipro_reader (scripts/mgmg_reader.sql).
-- Company figures: nothing here is shown to IT; logs (aipro_actions) keep counts and types only.

-- Policy: one JSON document per version; the newest wins; the agent only reads it (policy.py DEFAULTS fill gaps).
CREATE TABLE IF NOT EXISTS aipro_policy (
    version     INTEGER      PRIMARY KEY,
    body        JSONB        NOT NULL,
    set_by      TEXT         NOT NULL,
    note        TEXT,
    created_at  TIMESTAMPTZ  NOT NULL DEFAULT now()
);
-- Approved supplier code → SAP item code (and supplier units → SAP units). supplier = SAP CardCode, or '*' for any.
CREATE TABLE IF NOT EXISTS aipro_sku_map (
    supplier       TEXT         NOT NULL,
    supplier_code  TEXT         NOT NULL,  -- upper case, no spaces (mapping.norm_code)
    item_code      TEXT         NOT NULL,
    unit_factor    NUMERIC      NOT NULL DEFAULT 1 CHECK (unit_factor > 0),
    set_by         TEXT,
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (supplier, supplier_code)
);
-- Customer deposits finance has verified as cleared, by the customer / project reference written on the order line.
-- Until a line's reference is here, a project line is HOLD (spec: never treat expected receipts as cleared cash).
CREATE TABLE IF NOT EXISTS aipro_deposits (
    ref          TEXT         PRIMARY KEY,
    amount_usd   NUMERIC      NOT NULL CHECK (amount_usd > 0),
    cleared_on   DATE         NOT NULL,
    verified_by  TEXT         NOT NULL,
    note         TEXT,
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT now()
);
-- The frozen inputs of a run (only the items and lines it used), so the same snapshot + policy + code reproduce it.
CREATE TABLE IF NOT EXISTS aipro_snapshots (
    id          TEXT         PRIMARY KEY,
    taken_at    TIMESTAMPTZ  NOT NULL,
    body        JSONB        NOT NULL,
    created_at  TIMESTAMPTZ  NOT NULL DEFAULT now()
);
-- One uploaded order: the conversation (collecting), the analysis, the decision.
CREATE TABLE IF NOT EXISTS aipro_runs (
    id                    UUID         PRIMARY KEY DEFAULT gen_random_uuid(),
    uploader_telegram_id  BIGINT       NOT NULL,
    uploader_role         TEXT,
    status                TEXT         NOT NULL DEFAULT 'collecting'
                              CHECK (status IN ('collecting', 'analysed', 'approved', 'rejected', 'superseded',
                                                'cancelled', 'failed', 'expired')),
    step                  TEXT,        -- while collecting: file / supplier / company / date / currency
    choices               JSONB,       -- the supplier buttons offered ([[CardCode, name], …]), by index
    file_hash             TEXT,
    file_name             TEXT,
    supplier              TEXT,
    supplier_codes        TEXT[]       NOT NULL DEFAULT '{}',
    company               TEXT,
    target_date           DATE,
    currency              TEXT,
    lines                 JSONB,       -- the parsed order rows, as written
    mappings              JSONB,       -- row → SAP item code, factor, how
    results               JSONB,       -- engine.as_record per line
    totals                JSONB,
    snapshot_id           TEXT,        -- aipro_snapshots.id (no FK: old snapshots of closed runs are pruned)
    policy_version        INTEGER,
    code_version          TEXT,
    fingerprint           TEXT,
    error                 TEXT,
    created_at            TIMESTAMPTZ  NOT NULL DEFAULT now(),
    analysed_at           TIMESTAMPTZ,
    last_checked_at       TIMESTAMPTZ,
    decided_at            TIMESTAMPTZ,
    decided_by            BIGINT
);
CREATE INDEX IF NOT EXISTS idx_aipro_runs_uploader ON aipro_runs (uploader_telegram_id, status);
-- The same file for the same supplier is one live run: a re-upload or a retry never makes a second one (test 7).
CREATE UNIQUE INDEX IF NOT EXISTS uq_aipro_runs_live_file ON aipro_runs (file_hash, coalesce(supplier, ''))
    WHERE status IN ('analysed', 'approved') AND file_hash IS NOT NULL;
-- The approval: exactly what was approved. One per run (a retried tap can't approve twice); a change to price,
-- quantity or terms needs a new run and a new approval.
CREATE TABLE IF NOT EXISTS aipro_approvals (
    run_id         UUID         PRIMARY KEY REFERENCES aipro_runs(id),
    approved_by    BIGINT       NOT NULL,
    approved_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
    fingerprint    TEXT         NOT NULL,
    lines          JSONB        NOT NULL,  -- [{item_code, qty, unit_price_usd, supplier, payment_terms, incoterm}]
    max_spend_usd  NUMERIC      NOT NULL,
    status         TEXT         NOT NULL DEFAULT 'valid' CHECK (status IN ('valid', 'void')),
    void_reason    TEXT
);

-- What AIPRO did (counts and error types only — never figures, names or file contents).
CREATE TABLE IF NOT EXISTS aipro_actions (
    id             BIGSERIAL    PRIMARY KEY,
    occurred_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
    agent          TEXT         NOT NULL,
    run_id         TEXT,
    action         TEXT         NOT NULL,
    target_system  TEXT         NOT NULL,
    target_ref     TEXT,
    mode           TEXT         NOT NULL DEFAULT 'read',
    status         TEXT         NOT NULL,
    error_message  TEXT,
    payload        JSONB        NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_aipro_actions_action ON aipro_actions (action, occurred_at);

-- Learning (learning.py): AIPRO's own daily sales copy, the forecasts it made, backtest results.
CREATE TABLE IF NOT EXISTS aipro_sales_daily (
    day         DATE         NOT NULL,
    item_code   TEXT         NOT NULL,
    qty         NUMERIC      NOT NULL,  -- net: invoices − credit notes
    updated_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (day, item_code)
);
CREATE TABLE IF NOT EXISTS aipro_forecasts (
    made_on       DATE     NOT NULL,
    item_code     TEXT     NOT NULL,
    method        TEXT     NOT NULL,
    horizon_days  INTEGER  NOT NULL,
    rate          NUMERIC  NOT NULL,
    forecast_qty  NUMERIC  NOT NULL,
    segment       TEXT,
    PRIMARY KEY (made_on, item_code, method, horizon_days)
);
CREATE TABLE IF NOT EXISTS aipro_backtests (
    run_on   DATE     NOT NULL,
    method   TEXT     NOT NULL,
    segment  TEXT     NOT NULL,
    n        INTEGER  NOT NULL,
    wape     NUMERIC,
    bias     NUMERIC,
    mae      NUMERIC,
    PRIMARY KEY (run_on, method, segment)
);

-- Proposals (proposals.py): AIPRO may propose a policy change with evidence; only the Director's ✅ makes it a new
-- policy version (the spec: «AIPRO may propose changes with evidence; it must not change policy itself»).
CREATE TABLE IF NOT EXISTS aipro_proposals (
    id              BIGSERIAL    PRIMARY KEY,
    kind            TEXT         NOT NULL,  -- forecast_method / lead_time / sku_map / …
    path            TEXT         NOT NULL,  -- the policy key (dot path) it would set
    value           JSONB        NOT NULL,
    evidence        JSONB        NOT NULL DEFAULT '{}',
    status          TEXT         NOT NULL DEFAULT 'proposed'
                        CHECK (status IN ('proposed', 'accepted', 'rejected', 'superseded')),
    created_at      TIMESTAMPTZ  NOT NULL DEFAULT now(),
    decided_at      TIMESTAMPTZ,
    decided_by      BIGINT,
    policy_version  INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_aipro_proposals_open ON aipro_proposals (path) WHERE status = 'proposed';

-- A rules workbook sent back to /qoida, checked and waiting for the Director's ✅ (rules.py). Nothing changes before.
CREATE TABLE IF NOT EXISTS aipro_rule_drafts (
    id              UUID         PRIMARY KEY DEFAULT gen_random_uuid(),
    base_version    INTEGER      NOT NULL,
    body            JSONB        NOT NULL,
    sku_map         JSONB        NOT NULL,
    deposits        JSONB        NOT NULL,
    created_by      BIGINT       NOT NULL,
    created_at      TIMESTAMPTZ  NOT NULL DEFAULT now(),
    status          TEXT         NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'saved', 'cancelled')),
    policy_version  INTEGER
);

-- Draft POs in SAP (draft_po.py, not connected): one per approval; a retry finds the draft already in SAP first.
CREATE TABLE IF NOT EXISTS aipro_po_drafts (
    run_id         UUID         PRIMARY KEY REFERENCES aipro_runs(id),
    status         TEXT         NOT NULL CHECK (status IN ('creating', 'created', 'failed')),
    sap_doc_entry  INTEGER,
    payload        JSONB        NOT NULL,
    error          TEXT,
    created_by     BIGINT,
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT now()
);

-- The versioned knowledge base (knowledge.py): documents reviewed by the Director before use; never policy.
CREATE TABLE IF NOT EXISTS aipro_knowledge (
    id              UUID         PRIMARY KEY DEFAULT gen_random_uuid(),
    title           TEXT         NOT NULL,
    kind            TEXT         NOT NULL,
    owner           TEXT         NOT NULL,
    effective_from  DATE,
    expires_on      DATE,
    version         INTEGER      NOT NULL,
    status          TEXT         NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'approved', 'rejected', 'retired')),
    text            TEXT         NOT NULL,
    file_name       TEXT,
    sha             TEXT,
    created_by      BIGINT,
    created_at      TIMESTAMPTZ  NOT NULL DEFAULT now(),
    reviewer        BIGINT,
    reviewed_at     TIMESTAMPTZ,
    UNIQUE (title, version)
);
CREATE INDEX IF NOT EXISTS idx_aipro_knowledge_text ON aipro_knowledge USING gin (to_tsvector('simple', text));

-- Data from approved files (sources.py, /manba): checked, shown, saved on the Director's ✅.
CREATE TABLE IF NOT EXISTS aipro_source_drafts (
    id          UUID         PRIMARY KEY DEFAULT gen_random_uuid(),
    kind        TEXT         NOT NULL CHECK (kind IN ('quotes', 'freight', 'fx', 'pipeline')),
    rows        JSONB        NOT NULL,
    created_by  BIGINT       NOT NULL,
    created_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
    status      TEXT         NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'saved', 'cancelled'))
);
CREATE TABLE IF NOT EXISTS aipro_quotes (
    id           BIGSERIAL    PRIMARY KEY,
    supplier     TEXT         NOT NULL,
    code         TEXT         NOT NULL,
    price        NUMERIC      NOT NULL,
    currency     TEXT         NOT NULL,
    moq          NUMERIC,
    pack         NUMERIC,
    lead_days    NUMERIC,
    valid_until  DATE,
    incoterm     TEXT,
    terms        TEXT,
    uploaded_by  TEXT,
    uploaded_at  TIMESTAMPTZ  NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS aipro_freight (
    id            BIGSERIAL    PRIMARY KEY,
    supplier      TEXT         NOT NULL DEFAULT '*',
    mode          TEXT         NOT NULL,
    route         TEXT,
    pct           NUMERIC,
    per_unit      NUMERIC,
    transit_days  INTEGER      NOT NULL,
    valid_until   DATE,
    uploaded_by   TEXT,
    uploaded_at   TIMESTAMPTZ  NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS aipro_fx (
    currency     TEXT         NOT NULL,
    usd_rate     NUMERIC      NOT NULL CHECK (usd_rate > 0),
    rate_date    DATE         NOT NULL,
    uploaded_by  TEXT,
    uploaded_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (currency, rate_date)
);
CREATE TABLE IF NOT EXISTS aipro_pipeline (
    id             BIGSERIAL    PRIMARY KEY,
    customer       TEXT,
    code           TEXT         NOT NULL,
    qty            NUMERIC      NOT NULL,
    probability    NUMERIC      NOT NULL CHECK (probability > 0 AND probability <= 1),
    expected_date  DATE,
    uploaded_by    TEXT,
    uploaded_at    TIMESTAMPTZ  NOT NULL DEFAULT now()
);

-- Shared records for other agents (shared.py, not connected): facts only, read through scripts/agents_reader.sql.
CREATE TABLE IF NOT EXISTS aipro_outbox (
    id          BIGSERIAL    PRIMARY KEY,
    created_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
    channel     TEXT         NOT NULL CHECK (channel IN ('stock', 'miya', 'profit', 'cash')),
    kind        TEXT         NOT NULL,
    payload     JSONB        NOT NULL,
    dedupe_key  TEXT         NOT NULL UNIQUE
);

-- Technical admin (admin.py, 30.11.2026): switches set from the bot (override Render's settings) and the access given
-- to or taken from one person. No figures here.
CREATE TABLE IF NOT EXISTS aipro_switches (
    key     TEXT         PRIMARY KEY,
    value   BOOLEAN      NOT NULL,
    set_by  BIGINT       NOT NULL,
    set_at  TIMESTAMPTZ  NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS aipro_access (
    telegram_user_id  BIGINT       PRIMARY KEY,
    status            TEXT         NOT NULL CHECK (status IN ('granted', 'blocked')),
    set_by            BIGINT       NOT NULL,
    set_at            TIMESTAMPTZ  NOT NULL DEFAULT now()
);

-- Promotions (/manba, 30.11.2026): past days are left out of the base demand, planned ones raise the forecast.
ALTER TABLE aipro_source_drafts DROP CONSTRAINT IF EXISTS aipro_source_drafts_kind_check;
ALTER TABLE aipro_source_drafts ADD CONSTRAINT aipro_source_drafts_kind_check
    CHECK (kind IN ('quotes', 'freight', 'fx', 'pipeline', 'promotions'));
CREATE TABLE IF NOT EXISTS aipro_promotions (
    id           BIGSERIAL    PRIMARY KEY,
    code         TEXT         NOT NULL,
    start_on     DATE         NOT NULL,
    end_on       DATE         NOT NULL CHECK (end_on >= start_on),
    uplift       NUMERIC      NOT NULL DEFAULT 1,
    uploaded_by  TEXT,
    uploaded_at  TIMESTAMPTZ  NOT NULL DEFAULT now()
);
