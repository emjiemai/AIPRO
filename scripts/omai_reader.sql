-- AIPRO's read-only door into OMAI's database: OMAI's weekly ageing facts queued for AIPRO (outbox channel 'aipro').
--
-- NOT CONNECTED until the owner says so. To connect: run ONCE on OMAI's database (Render → omai-db → Connect →
-- External Database URL) as its owner user:
--     psql "<omai-db External Database URL>"
--     \i scripts/omai_reader.sql
--     \password aipro_omai_reader          -- letters and digits only
-- then set OMAI_READER_URL on aipro-api to postgresql://aipro_omai_reader:<password>@<omai-db host>/omai?sslmode=require
--
-- aipro_omai_reader can only call aipro_feed.latest_ageing(): the newest «stock_ageing» message OMAI queued for AIPRO.

CREATE SCHEMA IF NOT EXISTS aipro_feed;
REVOKE ALL ON SCHEMA aipro_feed FROM PUBLIC;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aipro_omai_reader') THEN
        CREATE ROLE aipro_omai_reader LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT CONNECTION LIMIT 2;
    END IF;
END $$;
ALTER ROLE aipro_omai_reader SET default_transaction_read_only = on;
ALTER ROLE aipro_omai_reader SET statement_timeout = '20s';
ALTER ROLE aipro_omai_reader SET search_path = aipro_feed;
GRANT USAGE ON SCHEMA aipro_feed TO aipro_omai_reader;

CREATE OR REPLACE FUNCTION aipro_feed.latest_ageing()
RETURNS TABLE (created_at timestamptz, body jsonb)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT o.created_at::timestamptz, o.body::jsonb FROM outbox o
    WHERE o.channel = 'aipro' AND o.body::jsonb->>'type' = 'stock_ageing'
    ORDER BY o.created_at DESC LIMIT 1
$$;

REVOKE ALL ON FUNCTION aipro_feed.latest_ageing() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION aipro_feed.latest_ageing() TO aipro_omai_reader;

SELECT created_at, jsonb_array_length(body->'rows') AS rows FROM aipro_feed.latest_ageing();
