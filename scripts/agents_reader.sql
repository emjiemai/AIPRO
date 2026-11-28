-- Other agents' read-only door into AIPRO's shared records (aipro_outbox) — NOT CONNECTED until those agents exist
-- and AIPRO_SHARED_RECORDS_ENABLED=true on aipro-api.
--
-- Run ONCE on aipro-db (Render → aipro-db → Connect → External Database URL) as its owner user:
--     psql "<aipro-db External Database URL>"
--     \i scripts/agents_reader.sql
--     \password aipro_agents_reader        -- letters and digits only
-- The agent then calls: SELECT * FROM aipro_shared.records('stock', now() - interval '1 day');
-- Channels: stock, miya, profit, cash. Read-only: nothing an agent does can change AIPRO.

CREATE SCHEMA IF NOT EXISTS aipro_shared;
REVOKE ALL ON SCHEMA aipro_shared FROM PUBLIC;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aipro_agents_reader') THEN
        CREATE ROLE aipro_agents_reader LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT CONNECTION LIMIT 4;
    END IF;
END $$;
ALTER ROLE aipro_agents_reader SET default_transaction_read_only = on;
ALTER ROLE aipro_agents_reader SET statement_timeout = '20s';
ALTER ROLE aipro_agents_reader SET search_path = aipro_shared;
GRANT USAGE ON SCHEMA aipro_shared TO aipro_agents_reader;

CREATE OR REPLACE FUNCTION aipro_shared.records(p_channel text, p_since timestamptz)
RETURNS TABLE (id bigint, created_at timestamptz, channel text, kind text, payload jsonb)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT o.id, o.created_at, o.channel, o.kind, o.payload FROM aipro_outbox o
    WHERE o.channel = p_channel AND o.created_at >= p_since ORDER BY o.id
$$;

REVOKE ALL ON FUNCTION aipro_shared.records(text, timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION aipro_shared.records(text, timestamptz) TO aipro_agents_reader;
