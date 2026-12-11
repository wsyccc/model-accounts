-- model_accounts NAS ledger: the part run once by the **DB admin** (step 2 of the account-pool migration; spec docs/design/ledger.md §2).
-- Agents do not run this file: the owner runs it once as admin of the NAS PG (harness@10.0.0.5:5433)
--    (the same kind of step as deploy/claude-token/admin.sql, which created harness_secret in 2026-10).
--
-- Does three things (all idempotent; re-running neither errors nor loses data):
--   1. create schema model_accounts, owner = harness_token (the role created in 2026-10, already in ~/.pgpass on every machine; this file creates no roles);
--   2. revoke all privileges on the schema from PUBLIC;
--   3. grant harness_ro USAGE on this schema (the board reads limit_state / quota_reading; SELECT on tables is granted by db init as owner).
-- Tables are not created here: run `model-accounts ledger db init --execute` as harness_token (creates tables + grants harness_ro read + writes the schema version).
--
-- Usage in docs/design/ledger.md §2 (run this file with psql on the NAS; ON_ERROR_STOP is on, so any failing statement stops the whole run).
-- Rollback (only when the ledger is definitely not wanted): DROP SCHEMA model_accounts CASCADE;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'harness_token') THEN
        RAISE EXCEPTION 'role harness_token does not exist: create it first via deploy/claude-token/admin.sql (dev-harness repo)';
    END IF;
END
$$;

CREATE SCHEMA IF NOT EXISTS model_accounts AUTHORIZATION harness_token;
-- even if it already exists (e.g. created by hand earlier), fix the owner: db init creates tables and grants harness_ro as owner
ALTER SCHEMA model_accounts OWNER TO harness_token;
REVOKE ALL ON SCHEMA model_accounts FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'harness_ro') THEN
        GRANT USAGE ON SCHEMA model_accounts TO harness_ro;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'harness_rw') THEN
        REVOKE ALL ON SCHEMA model_accounts FROM harness_rw;
    END IF;
END
$$;
