-- AIPRO's read-only door into mgmg-db: the SAP data the gateway pushes there, and who is who (the same pattern as
-- OMAI's omai_reader, emjiemai/OMAI scripts/mgmg_reader.sql).
--
-- Run ONCE on mgmg-db as its owner user (Render → mgmg-db → Connect → External Database URL):
--     psql "<mgmg-db External Database URL>"
--     \i scripts/mgmg_reader.sql
--     \password aipro_reader               -- letters and digits only, so it fits in a URL
-- Then in Render → aipro-api → Environment: MGMG_READER_URL =
--     postgresql://aipro_reader:<password>@<mgmg-db host>/mgmg?sslmode=require
-- Safe to run again (it only replaces AIPRO's own schema and functions).
--
-- What aipro_reader can do: connect (read-only, 3 connections, 30 s per query) and call the functions below.
-- Nothing else: no table, no view, no write. Unlike OMAI it gets prices, suppliers and customer-order lines —
-- AIPRO is the Director's procurement check and needs them; its answers go only to the Director and the roles
-- the owner allows (AIPRO_UPLOAD_ROLES / AIPRO_CASH_ROLES). People: Telegram id, role and status only.
--
-- Functions, not views, on purpose: a SQL function with a quoted body is not a dependency of mgmg's tables, so this
-- never blocks a change in mgmg's database/schema.sql. If mgmg renames a column, only AIPRO's reads fail.

CREATE SCHEMA IF NOT EXISTS aipro_feed;
REVOKE ALL ON SCHEMA aipro_feed FROM PUBLIC;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aipro_reader') THEN
        CREATE ROLE aipro_reader LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT CONNECTION LIMIT 3;
    END IF;
END $$;
ALTER ROLE aipro_reader SET default_transaction_read_only = on;
ALTER ROLE aipro_reader SET statement_timeout = '30s';
ALTER ROLE aipro_reader SET search_path = aipro_feed;
GRANT USAGE ON SCHEMA aipro_feed TO aipro_reader;

-- The latest push of one SAP kind, as SAP's own columns (raw). Only the kinds AIPRO reads.
CREATE OR REPLACE FUNCTION aipro_feed.sap_latest(p_tool text)
RETURNS TABLE (raw jsonb, captured_at timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT s.raw::jsonb, s.captured_at FROM v_sap_gateway_latest s
    WHERE s.tool = p_tool
      AND p_tool IN ('stock_items', 'products', 'item_sales_90d', 'po_open', 'so_open_lines', 'warehouses',
                     'sales_lines', 'sales', 'ap_open')
$$;

-- When stock / purchase orders / customer orders last arrived (AIPRO re-checks open analyses after each push).
CREATE OR REPLACE FUNCTION aipro_feed.sap_latest_push()
RETURNS timestamptz
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT max(s.captured_at) FROM v_sap_gateway_latest s WHERE s.tool IN ('stock_items', 'po_open', 'so_open_lines')
$$;

-- The newest successful gateway push audit per kind (3 days): complete, or cut at the gateway's row limit.
CREATE OR REPLACE FUNCTION aipro_feed.push_audit()
RETURNS TABLE (action text, payload jsonb)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT DISTINCT ON (a.action) a.action, a.payload::jsonb FROM agent_actions a
    WHERE a.agent = 'sap-gateway-push' AND a.status = 'success' AND a.occurred_at > now() - interval '3 days'
      AND a.action IN ('gateway_push_stock_items', 'gateway_push_products', 'gateway_push_item_sales_90d',
                       'gateway_push_po_open', 'gateway_push_so_open_lines')
    ORDER BY a.action, a.occurred_at DESC
$$;

-- Daily stock per item × warehouse (stock_history) between two days — for in-stock days (stock-outs aren't demand).
CREATE OR REPLACE FUNCTION aipro_feed.stock_history(since date, until date)
RETURNS TABLE (day date, item_code text, whs_code text, whs_name text, on_hand numeric)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT h.day, h.item_code, h.whs_code, h.whs_name, h.on_hand FROM stock_history h
    WHERE h.day >= since AND h.day < until
$$;

CREATE OR REPLACE FUNCTION aipro_feed.stock_history_last()
RETURNS date
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT max(h.day) FROM stock_history h
$$;

-- Goods receipts from suppliers (OPDN, stock_moves; cancelled ones out): item, supplier, last receipt date.
CREATE OR REPLACE FUNCTION aipro_feed.receipts()
RETURNS TABLE (item_code text, card_code text, card_name text, last date)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT m.item_code, m.card_code, max(m.card_name), max(m.doc_date) FROM stock_moves m
    WHERE m.kind = 'receipt' AND NOT m.cancelled AND m.card_code IS NOT NULL
    GROUP BY m.item_code, m.card_code
$$;

-- Open customer invoices (the AR-aging push): who owes, how long overdue, in which currency. For the «AR AP and
-- credit» check: a firm order from a customer with long-overdue debt is flagged; customer debt is never counted as cash.
CREATE OR REPLACE FUNCTION aipro_feed.ar_open()
RETURNS TABLE (card_code text, card_name text, currency text, days_overdue integer, balance numeric,
               captured_at timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT a.card_code, a.card_name, a.currency, a.days_overdue, a.balance_due_tiyin / 100.0, a.captured_at
    FROM v_ar_aging_latest a WHERE a.balance_due_tiyin > 0
$$;

-- Who is who in OPS Manager Bot: Telegram id, role, status. No names, phones or anything else.
CREATE OR REPLACE FUNCTION aipro_feed.people()
RETURNS TABLE (telegram_user_id bigint, role text, status text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT e.telegram_user_id::bigint, e.role::text, e.status::text FROM employees e WHERE e.telegram_user_id IS NOT NULL
$$;

REVOKE ALL ON FUNCTION aipro_feed.sap_latest(text), aipro_feed.sap_latest_push(), aipro_feed.push_audit(),
                       aipro_feed.stock_history(date, date), aipro_feed.stock_history_last(), aipro_feed.receipts(),
                       aipro_feed.people(), aipro_feed.ar_open() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION aipro_feed.sap_latest(text), aipro_feed.sap_latest_push(), aipro_feed.push_audit(),
                          aipro_feed.stock_history(date, date), aipro_feed.stock_history_last(), aipro_feed.receipts(),
                          aipro_feed.people(), aipro_feed.ar_open() TO aipro_reader;

-- Check (counts only):
SELECT (SELECT count(*) FROM aipro_feed.sap_latest('stock_items')) AS stock_rows,
       (SELECT count(*) FROM aipro_feed.sap_latest('po_open')) AS open_po_lines,
       (SELECT count(*) FROM aipro_feed.receipts()) AS receipt_pairs,
       (SELECT count(*) FROM aipro_feed.people()) AS people,
       aipro_feed.sap_latest_push() AS last_push;
