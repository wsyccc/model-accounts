# -*- coding: utf-8 -*-
"""model_accounts.ledgerdb -- tables, write/merge rules, flush and read-only views for the NAS ledger (PG schema `model_accounts`).

Spec: `docs/design/ledger.md` §4 / §5 (dev-harness design `docs/design/model-accounts.md` §3.2 / §9.3 / §13.5).

## Connecting
Via host slots `pgcli` / `sqltext` (dev-harness: `datastore.pgcli.PgCli` -- psql subprocess, all values passed over stdin as dollar-quoted literals, password only in `~/.pgpass`,
MacBook goes through `ssh server-remote psql` automatically); identity = `harness_token` (`tokenstore.cli_for`, the same role as the credential table; it owns the schema).
The schema itself is created once by the owner as DB admin via `deploy/ledger/admin.sql`; tables are created by `init_sql()` (`model-accounts ledger db init --execute`).

## Write rules: observations are append-only; current state is recomputed from "all observations" (independent of flush order across machines -- locked by `tests/test_ledger_pg.py`)
- `limit_obs` (append-only, unique uid => replays are not double-counted): each limit / clear observation stored verbatim (who, which machine, when it was seen).
- `limit_state` (one row per account x scope, what the board reads) = recomputed from **all** observations for that account x scope (`recompute_sql`, in the same transaction,
  after taking a transaction-level advisory lock on the key => two machines flushing the same key concurrently cannot overwrite each other):
  · limits before the most recent positive evidence (clear) are void ("clear only on newer positive evidence");
  · of the rest, only those with the newest credential fingerprint (plus those without one) count -- a credential change voids old state (Gideon's approach);
  · among those, the one with the latest "until" wins (unknown = infinitely late): an old message cannot shorten what someone just recorded;
  · nothing left -> state `none` (this account is not blocked on this scope).
  Why not "merge one row in place": if two limits are merged first and the clear arrives later, you can no longer tell which limit preceded the clear (counterexample worked by hand: in-order and reverse-order
  give different results, `docs/design/ledger.md` §5). The observation log makes the result a function of "the set of observations" only.
- The log is pruned by `OBS_KEEP_DAYS`: only observations older than the key's most recent clear are deleted (the recompute ignores them anyway, so the result is unchanged;
  do NOT prune by "until is long past" -- deleting the newest-fingerprint row would reactivate an old fingerprint's open-ended limit; found as a counterexample in review).
- `quota_reading` (one row per account x window x source): only newer readings are accepted (max, order-independent). `usage` / `event`: recorded once per uid.
- Step 3 (schema v2, additive only): `credit` (one row per account x lot, only the report with a newer `reported_at` is accepted), `collector` (one row per collector:
  "last run" accepts only newer, "last success" takes the max -- each order-independent). A v1 database still accepts the five v1 record kinds;
  new record kinds the DB cannot accept go to `held.jsonl` (the rest is still sent, reported as `schema_outdated`; run `db init --execute` to add the tables first); after the DB upgrade the next flush moves them back into the queue. Never dropped.
"""
from __future__ import annotations

import json
import os
import re
import time
from typing import Dict, List, Optional, Tuple

from model_accounts import host as _host
from model_accounts import ledger as L

#: NAS PG client and SQL literal escaping (injected by the host; the host is not touched at import time).
P = _host.Lazy("pgcli")
Q = _host.Lazy("sqltext")

S = L.SCHEMA
T_VERSION = S + ".schema_version"
T_LIMIT = S + ".limit_state"
T_OBS = S + ".limit_obs"
T_QUOTA = S + ".quota_reading"
T_USAGE = S + ".usage"
T_EVENT = S + ".event"
T_CREDIT = S + ".credit"
T_COLLECTOR = S + ".collector"
TABLES = (T_VERSION, T_OBS, T_LIMIT, T_QUOTA, T_USAGE, T_EVENT, T_CREDIT, T_COLLECTOR)
#: Tables `harness_ro` may read (design §3.2 "then grant harness_ro read on (1)(2)(3) so the board can show them" + §3.2 (7) "credit has no secrets, the board can read it"
#: + §13.5 (8) collector status; (1) the `account` registry table is not built yet -- the account list still lives in code constants, `apikeys.KEYS` / `codexauto.parse_accounts`).
RO_TABLES = (T_VERSION, T_LIMIT, T_QUOTA, T_CREDIT, T_COLLECTOR)
#: Step 3 creates nothing new beyond schema-level objects; v1 -> v2 is just two new tables + a version row (`init_sql` is idempotent; re-running it upgrades).
SCHEMA_NOTES = {1: "step 2: limit_obs / limit_state / quota_reading / usage / event",
                2: "step 3: credit / collector"}
#: "Ledger in the DB is too old": this batch has new record kinds the DB cannot accept (`ledger.KIND_MIN_VERSION`).
SCHEMA_OUTDATED = "schema_outdated"
RO_ROLE = "harness_ro"
#: State when no effective limit remains after recompute (not in `ledger.STATES`: it is not "unusable").
PLACEHOLDER_STATE = "none"
#: Days of observation log to keep (only prunes old observations that no longer affect "blocked right now", see the module header).
OBS_KEEP_DAYS = 30
#: Namespace for transaction-level advisory locks (first int of `pg_advisory_xact_lock(int, int)`; 'MA' = 0x4D41), so it does not collide with other advisory locks in the DB.
LOCK_NAMESPACE = 19777
#: Max records sent per script (per transaction).
CHUNK = 200
#: "Ledger not created": no `schema_version` table in the DB (owner has not run admin.sql / db init yet).
NOT_INITIALIZED = "not_initialized"


def _ts(v) -> str:
    """epoch seconds -> SQL (`to_timestamp(...)`); None -> NULL."""
    return "NULL" if v is None else "to_timestamp(%s::double precision)" % Q.lit(repr(float(v)))


def init_sql(*, machine: str) -> List[str]:
    """DDL (run as `harness_token`; the schema is created by the admin beforehand). Idempotent: re-running neither errors nor loses data."""
    return [
        "CREATE TABLE IF NOT EXISTS %s (\n"
        "    version     integer PRIMARY KEY,\n"
        "    applied_at  timestamptz NOT NULL DEFAULT now(),\n"
        "    applied_by  text NOT NULL DEFAULT '',\n"
        "    note        text NOT NULL DEFAULT ''\n"
        ");" % T_VERSION,
        "CREATE TABLE IF NOT EXISTS %s (\n"
        "    uid            text PRIMARY KEY,\n"
        "    account        text NOT NULL,\n"
        "    scope          text NOT NULL,\n"
        "    kind           text NOT NULL CHECK (kind IN ('limit', 'clear')),\n"
        "    state          text NOT NULL DEFAULT '',\n"
        "    until_at       timestamptz,\n"
        "    until_source   text NOT NULL DEFAULT '',\n"
        "    fingerprint    text NOT NULL DEFAULT '',\n"
        "    evidence       text NOT NULL DEFAULT '',\n"
        "    observed_at    timestamptz NOT NULL,\n"
        "    note           text NOT NULL DEFAULT '',\n"
        "    project        text NOT NULL DEFAULT '',\n"
        "    host           text NOT NULL DEFAULT '',\n"
        "    caller         text NOT NULL DEFAULT '',\n"
        "    recorded_at    timestamptz NOT NULL DEFAULT now(),\n"
        "    CONSTRAINT limit_obs_note_len CHECK (char_length(note) <= %d)\n"
        ");" % (T_OBS, L.NOTE_MAX),
        "CREATE INDEX IF NOT EXISTS limit_obs_key ON %s (account, scope, observed_at);" % T_OBS,
        "CREATE TABLE IF NOT EXISTS %s (\n"
        "    account        text NOT NULL,\n"
        "    scope          text NOT NULL,\n"
        "    state          text NOT NULL,\n"
        "    until_at       timestamptz,\n"
        "    until_source   text NOT NULL DEFAULT '',\n"
        "    fingerprint    text NOT NULL DEFAULT '',\n"
        "    observed_at    timestamptz NOT NULL,\n"
        "    note           text NOT NULL DEFAULT '',\n"
        "    project        text NOT NULL DEFAULT '',\n"
        "    host           text NOT NULL DEFAULT '',\n"
        "    caller         text NOT NULL DEFAULT '',\n"
        "    cleared_at     timestamptz,\n"
        "    cleared_by     text NOT NULL DEFAULT '',\n"
        "    clear_evidence text NOT NULL DEFAULT '',\n"
        "    live_obs       integer NOT NULL DEFAULT 0,\n"
        "    updated_at     timestamptz NOT NULL DEFAULT now(),\n"
        "    PRIMARY KEY (account, scope)\n"
        ");" % T_LIMIT,
        "CREATE TABLE IF NOT EXISTS %s (\n"
        "    account      text NOT NULL,\n"
        "    window_name  text NOT NULL,\n"
        "    source       text NOT NULL,\n"
        "    used_pct     double precision,\n"
        "    null_reason  text NOT NULL DEFAULT '',\n"
        "    resets_at    timestamptz,\n"
        "    captured_at  timestamptz NOT NULL,\n"
        "    host         text NOT NULL DEFAULT '',\n"
        "    project      text NOT NULL DEFAULT '',\n"
        "    caller       text NOT NULL DEFAULT '',\n"
        "    identity     text NOT NULL DEFAULT '',\n"
        "    raw          jsonb NOT NULL DEFAULT '{}'::jsonb,\n"
        "    updated_at   timestamptz NOT NULL DEFAULT now(),\n"
        "    PRIMARY KEY (account, window_name, source),\n"
        "    CONSTRAINT quota_reading_value_or_reason CHECK (used_pct IS NOT NULL OR null_reason <> '')\n"
        ");" % T_QUOTA,
        "CREATE TABLE IF NOT EXISTS %s (\n"
        "    id           bigserial PRIMARY KEY,\n"
        "    uid          text NOT NULL UNIQUE,\n"
        "    at           timestamptz NOT NULL,\n"
        "    account      text NOT NULL,\n"
        "    project      text NOT NULL DEFAULT '',\n"
        "    host         text NOT NULL DEFAULT '',\n"
        "    caller       text NOT NULL DEFAULT '',\n"
        "    doc          jsonb NOT NULL DEFAULT '{}'::jsonb,\n"
        "    recorded_at  timestamptz NOT NULL DEFAULT now()\n"
        ");" % T_USAGE,
        "CREATE INDEX IF NOT EXISTS usage_account_at ON %s (account, at);" % T_USAGE,
        "CREATE TABLE IF NOT EXISTS %s (\n"
        "    id           bigserial PRIMARY KEY,\n"
        "    uid          text NOT NULL UNIQUE,\n"
        "    at           timestamptz NOT NULL,\n"
        "    name         text NOT NULL,\n"
        "    account      text NOT NULL DEFAULT '',\n"
        "    project      text NOT NULL DEFAULT '',\n"
        "    host         text NOT NULL DEFAULT '',\n"
        "    caller       text NOT NULL DEFAULT '',\n"
        "    claim_key    text UNIQUE,\n"
        "    detail       jsonb NOT NULL DEFAULT '{}'::jsonb,\n"
        "    recorded_at  timestamptz NOT NULL DEFAULT now()\n"
        ");" % T_EVENT,
        "CREATE INDEX IF NOT EXISTS event_name_at ON %s (name, at);" % T_EVENT,
        "CREATE TABLE IF NOT EXISTS %s (\n"
        "    account      text NOT NULL,\n"
        "    lot          text NOT NULL,\n"
        "    credit_kind  text NOT NULL,\n"
        "    source       text NOT NULL,\n"
        "    status       text NOT NULL,\n"
        "    amount       double precision,\n"
        "    balance      double precision,\n"
        "    currency     text NOT NULL DEFAULT 'USD',\n"
        "    starts_at    timestamptz,\n"
        "    expires_at   timestamptz,\n"
        "    cycle_day    integer,\n"
        "    reported_at  timestamptz NOT NULL,\n"
        "    note         text NOT NULL DEFAULT '',\n"
        "    detail       jsonb NOT NULL DEFAULT '{}'::jsonb,\n"
        "    project      text NOT NULL DEFAULT '',\n"
        "    host         text NOT NULL DEFAULT '',\n"
        "    caller       text NOT NULL DEFAULT '',\n"
        "    updated_at   timestamptz NOT NULL DEFAULT now(),\n"
        "    PRIMARY KEY (account, lot)\n"
        ");" % T_CREDIT,
        "CREATE TABLE IF NOT EXISTS %s (\n"
        "    name         text PRIMARY KEY,\n"
        "    last_run_at  timestamptz NOT NULL,\n"
        "    ok           boolean NOT NULL,\n"
        "    error        text NOT NULL DEFAULT '',\n"
        "    last_ok_at   timestamptz,\n"
        "    detail       jsonb NOT NULL DEFAULT '{}'::jsonb,\n"
        "    host         text NOT NULL DEFAULT '',\n"
        "    project      text NOT NULL DEFAULT '',\n"
        "    updated_at   timestamptz NOT NULL DEFAULT now()\n"
        ");" % T_COLLECTOR,
    ] + ["REVOKE ALL ON %s FROM PUBLIC;" % t for t in TABLES] + [
        "DO $grant$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %s) THEN GRANT SELECT ON %s TO %s; END IF; "
        "END $grant$;" % (Q.lit(RO_ROLE), ", ".join(RO_TABLES), RO_ROLE),
    ] + ["INSERT INTO %s (version, applied_by, note) VALUES (%d, %s, %s) ON CONFLICT (version) DO NOTHING;"
         % (T_VERSION, v, Q.lit(machine), Q.lit(SCHEMA_NOTES[v])) for v in range(1, L.SCHEMA_VERSION + 1)]


# ───────────────────────── each record kind -> SQL (pure functions) ─────────────────────────
_OBS_COLS = ("uid", "account", "scope", "kind", "state", "until_at", "until_source", "fingerprint", "evidence",
             "observed_at", "note", "project", "host", "caller")
_STATE_COLS = ("account", "scope", "state", "until_at", "until_source", "fingerprint", "observed_at", "note", "project",
               "host", "caller", "cleared_at", "cleared_by", "clear_evidence", "live_obs")


def _who(rec: dict) -> List[str]:
    return [Q.lit(str(rec.get("project") or "")), Q.lit(str(rec.get("host") or "")), Q.lit(str(rec.get("caller") or ""))]


def lock_sql(account: str, scope: str) -> str:
    """Transaction-level advisory lock for this account x scope (released automatically on commit / rollback): "append observation + recompute" is serialized per key."""
    return "SELECT pg_advisory_xact_lock(%d, hashtext(%s));" % (LOCK_NAMESPACE, Q.lit("%s|%s" % (account, scope)))


def obs_sql(rec: dict, scope: str) -> str:
    """One limit / clear observation -> one `limit_obs` row (unique uid: replays are not double-counted; clear writes one row per scope, uid includes the scope)."""
    is_clear = rec["kind"] == "clear"
    uid = "%s:%s" % (rec["uid"], scope) if is_clear else rec["uid"]
    vals = [Q.lit(uid), Q.lit(rec["account"]), Q.lit(scope), Q.lit(rec["kind"]),
            Q.lit("" if is_clear else rec["state"]), "NULL" if is_clear else _ts(rec.get("until")),
            Q.lit("" if is_clear else (rec.get("until_source") or "")), Q.lit("" if is_clear else (rec.get("fp") or "")),
            Q.lit((rec.get("evidence") or "") if is_clear else ""), _ts(rec["at"]),
            Q.lit("" if is_clear else str(rec.get("note") or "")[:L.NOTE_MAX])] + _who(rec)
    return "INSERT INTO %s (%s) VALUES (%s) ON CONFLICT (uid) DO NOTHING;" % (T_OBS, ", ".join(_OBS_COLS), ", ".join(vals))


def prune_sql(account: str, scope: str) -> str:
    """Prune old observations of this key that precede the **most recent clear** (the recompute ignores them, so the result is unchanged), and only those older than `OBS_KEEP_DAYS` days (kept for audit)."""
    a, s = Q.lit(account), Q.lit(scope)
    return ("DELETE FROM %(o)s WHERE account = %(a)s AND scope = %(s)s\n"
            "  AND observed_at < now() - interval '%(d)d days'\n"
            "  AND observed_at < COALESCE((SELECT max(observed_at) FROM %(o)s WHERE account = %(a)s AND scope = %(s)s\n"
            "                              AND kind = 'clear'), '-infinity'::timestamptz);"
            % {"o": T_OBS, "a": a, "s": s, "d": OBS_KEEP_DAYS})


def recompute_sql(account: str, scope: str) -> str:
    """Recompute this key's `limit_state` row from **all** its observations (rules in the module header; the result is a function of the observation set only)."""
    a, s = Q.lit(account), Q.lit(scope)
    return ("WITH lc AS (SELECT observed_at AS at, evidence, project, host, caller FROM %(o)s\n"
            "            WHERE account = %(a)s AND scope = %(s)s AND kind = 'clear'\n"
            "            ORDER BY observed_at DESC, uid DESC LIMIT 1),\n"
            "live AS (SELECT * FROM %(o)s WHERE account = %(a)s AND scope = %(s)s AND kind = 'limit'\n"
            "           AND observed_at > COALESCE((SELECT at FROM lc), '-infinity'::timestamptz)),\n"
            "fp AS (SELECT fingerprint FROM live WHERE fingerprint <> '' ORDER BY observed_at DESC, uid DESC LIMIT 1),\n"
            "cand AS (SELECT * FROM live WHERE fingerprint = '' OR NOT EXISTS (SELECT 1 FROM fp)\n"
            "           OR fingerprint = (SELECT fingerprint FROM fp)),\n"
            "pick AS (SELECT * FROM cand ORDER BY COALESCE(until_at, 'infinity'::timestamptz) DESC, observed_at DESC,\n"
            "           uid DESC LIMIT 1),\n"
            "agg AS (SELECT max(observed_at) AS seen, count(*) AS n FROM cand)\n"
            "INSERT INTO %(t)s AS t (%(cols)s, updated_at)\n"
            "SELECT %(a)s, %(s)s, COALESCE(p.state, %(none)s), p.until_at, COALESCE(p.until_source, ''),\n"
            "       COALESCE((SELECT fingerprint FROM fp), ''), COALESCE(g.seen, c.at, now()), COALESCE(p.note, ''),\n"
            "       COALESCE(p.project, c.project, ''), COALESCE(p.host, c.host, ''), COALESCE(p.caller, c.caller, ''),\n"
            "       c.at, COALESCE(c.project || '@' || c.host || '/' || c.caller, ''), COALESCE(c.evidence, ''),\n"
            "       COALESCE(g.n, 0)::integer, now()\n"
            "FROM (SELECT 1) one LEFT JOIN pick p ON true LEFT JOIN lc c ON true LEFT JOIN agg g ON true\n"
            "ON CONFLICT (account, scope) DO UPDATE SET %(sets)s, updated_at = now();"
            % {"o": T_OBS, "t": T_LIMIT, "a": a, "s": s, "none": Q.lit(PLACEHOLDER_STATE),
               "cols": ", ".join(_STATE_COLS),
               "sets": ", ".join("%s = EXCLUDED.%s" % (c, c) for c in _STATE_COLS[2:])})


def limit_statements(rec: dict) -> List[str]:
    """limit / clear record -> for each scope: lock -> append observation -> prune -> recompute."""
    scopes = sorted(rec["scopes"]) if rec["kind"] == "clear" else [rec["scope"]]   # take locks in order even within one record
    out: List[str] = []
    for scope in scopes:
        out += [lock_sql(rec["account"], scope), obs_sql(rec, scope), prune_sql(rec["account"], scope),
                recompute_sql(rec["account"], scope)]
    return out


def quota_sql(rec: dict) -> str:
    pct = "NULL" if rec.get("used_pct") is None else "%s::double precision" % Q.lit(repr(float(rec["used_pct"])))
    vals = [Q.lit(rec["account"]), Q.lit(rec["window"]), Q.lit(rec["source"]), pct, Q.lit(rec.get("null_reason") or ""),
            _ts(rec.get("resets_at")), _ts(rec["at"]), Q.lit(str(rec.get("host") or "")),
            Q.lit(str(rec.get("project") or "")), Q.lit(str(rec.get("caller") or "")),
            Q.lit(str(rec.get("identity") or "")), "%s::jsonb" % Q.lit(json.dumps(rec.get("raw") or {}, ensure_ascii=False))]
    cols = ("account", "window_name", "source", "used_pct", "null_reason", "resets_at", "captured_at", "host", "project",
            "caller", "identity", "raw")
    sets = ", ".join("%s = EXCLUDED.%s" % (c, c) for c in cols[3:])
    return ("INSERT INTO %s AS t (%s) VALUES (%s)\n"
            "ON CONFLICT (account, window_name, source) DO UPDATE SET %s, updated_at = now()\n"
            "WHERE EXCLUDED.captured_at > t.captured_at;" % (T_QUOTA, ", ".join(cols), ", ".join(vals), sets))


def usage_sql(rec: dict) -> str:
    return ("INSERT INTO %s (uid, at, account, project, host, caller, doc) VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb)\n"
            "ON CONFLICT (uid) DO NOTHING;"
            % (T_USAGE, Q.lit(rec["uid"]), _ts(rec["at"]), Q.lit(rec["account"]), *_who(rec),
               Q.lit(json.dumps(rec.get("doc") or {}, ensure_ascii=False))))


def event_sql(rec: dict) -> str:
    return ("INSERT INTO %s (uid, at, name, account, project, host, caller, detail) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb)\nON CONFLICT DO NOTHING;"
            % (T_EVENT, Q.lit(rec["uid"]), _ts(rec["at"]), Q.lit(rec["name"]), Q.lit(rec.get("account") or ""),
               *_who(rec), Q.lit(json.dumps(rec.get("detail") or {}, ensure_ascii=False))))


def _num_sql(v) -> str:
    return "NULL" if v is None else "%s::double precision" % Q.lit(repr(float(v)))


_CREDIT_COLS = ("account", "lot", "credit_kind", "source", "status", "amount", "balance", "currency", "starts_at",
                "expires_at", "cycle_day", "reported_at", "note", "detail", "project", "host", "caller")


def credit_sql(rec: dict) -> str:
    """One report of a credit -> its `credit` row; only reports with a **newer** `reported_at` are accepted (independent of flush order across machines)."""
    cd = rec.get("cycle_day")
    vals = [Q.lit(rec["account"]), Q.lit(rec["lot"]), Q.lit(rec["credit_kind"]), Q.lit(rec["source"]),
            Q.lit(rec["status"]), _num_sql(rec.get("amount")), _num_sql(rec.get("balance")),
            Q.lit(str(rec.get("currency") or "USD")), _ts(rec.get("starts_at")), _ts(rec.get("expires_at")),
            "NULL" if cd is None else "%d" % int(cd), _ts(rec["at"]), Q.lit(str(rec.get("note") or "")[:L.NOTE_MAX]),
            "%s::jsonb" % Q.lit(json.dumps(rec.get("detail") or {}, ensure_ascii=False))] + _who(rec)
    sets = ", ".join("%s = EXCLUDED.%s" % (c, c) for c in _CREDIT_COLS[2:])
    return ("INSERT INTO %s AS t (%s) VALUES (%s)\n"
            "ON CONFLICT (account, lot) DO UPDATE SET %s, updated_at = now()\n"
            "WHERE EXCLUDED.reported_at > t.reported_at;" % (T_CREDIT, ", ".join(_CREDIT_COLS), ", ".join(vals), sets))


def collector_sql(rec: dict) -> str:
    """One collector tick -> its `collector` row: "last run" ok / error / detail accept only newer; "last success" takes the max."""
    ok_at = _ts(rec["at"]) if rec.get("ok") else "NULL"
    vals = [Q.lit(rec["name"]), _ts(rec["at"]), "true" if rec.get("ok") else "false", Q.lit(str(rec.get("error") or "")),
            ok_at, "%s::jsonb" % Q.lit(json.dumps(rec.get("detail") or {}, ensure_ascii=False)),
            Q.lit(str(rec.get("host") or "")), Q.lit(str(rec.get("project") or ""))]
    return ("INSERT INTO %(t)s AS t (name, last_run_at, ok, error, last_ok_at, detail, host, project) VALUES (%(v)s)\n"
            "ON CONFLICT (name) DO UPDATE SET\n"
            "  last_ok_at = GREATEST(t.last_ok_at, EXCLUDED.last_ok_at),\n"
            "  last_run_at = GREATEST(t.last_run_at, EXCLUDED.last_run_at),\n"
            "  ok = CASE WHEN EXCLUDED.last_run_at > t.last_run_at THEN EXCLUDED.ok ELSE t.ok END,\n"
            "  error = CASE WHEN EXCLUDED.last_run_at > t.last_run_at THEN EXCLUDED.error ELSE t.error END,\n"
            "  detail = CASE WHEN EXCLUDED.last_run_at > t.last_run_at THEN EXCLUDED.detail ELSE t.detail END,\n"
            "  host = CASE WHEN EXCLUDED.last_run_at > t.last_run_at THEN EXCLUDED.host ELSE t.host END,\n"
            "  project = CASE WHEN EXCLUDED.last_run_at > t.last_run_at THEN EXCLUDED.project ELSE t.project END,\n"
            "  updated_at = now();" % {"t": T_COLLECTOR, "v": ", ".join(vals)})


def statements(rec: dict) -> List[str]:
    """One record -> the SQL to run. Bad record -> `ValueError` / `KeyError` (flush moves it to rejected)."""
    k = rec.get("kind")
    if k in ("limit", "clear"):
        return limit_statements(rec)
    if k == "quota":
        return [quota_sql(rec)]
    if k == "usage":
        return [usage_sql(rec)]
    if k == "event":
        return [event_sql(rec)]
    if k == "credit":
        return [credit_sql(rec)]
    if k == "collector":
        return [collector_sql(rec)]
    raise ValueError("unknown record kind %r" % (k,))


def needs_version(recs) -> int:
    """Minimum DB schema version this batch needs (`ledger.KIND_MIN_VERSION`; unknown kinds count as 1 and are left to `statements` to reject)."""
    return max([L.KIND_MIN_VERSION.get(str(r.get("kind")), 1) for r in recs] or [1])


# ───────────────────────── is the ledger created ─────────────────────────
def schema_version(cli) -> Optional[int]:
    """Schema version of the ledger in the DB; not created (no `schema_version` table / no rows) -> None. Unreachable -> the host pgcli exception propagates.
    Two separate queries: PG resolves table names at parse time, so `CASE WHEN to_regclass(...) ... ELSE (SELECT ... FROM that_table)` errors as a whole when the table is missing."""
    rows = cli.query([], "SELECT json_build_object('has', to_regclass(%s) IS NOT NULL)" % Q.lit(T_VERSION))
    if not (rows and rows[0].get("has") is True):
        return None
    rows = cli.query([], "SELECT json_build_object('v', (SELECT max(version) FROM %s))" % T_VERSION)
    v = rows[0].get("v") if rows else None
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def db_status(cli) -> dict:
    """Whether the schema exists, who owns it, which tables exist, the version, whether `harness_ro` can read what it should (read-only)."""
    parts = ["'schema_owner', (SELECT r.rolname FROM pg_namespace n JOIN pg_roles r ON r.oid = n.nspowner "
             "WHERE n.nspname = %s)" % Q.lit(S)]
    parts += ["'ro_usage', CASE WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %(r)s) AND EXISTS "
              "(SELECT 1 FROM pg_namespace WHERE nspname = %(s)s) THEN has_schema_privilege(%(r)s, %(s)s, 'USAGE') END"
              % {"r": Q.lit(RO_ROLE), "s": Q.lit(S)}]
    parts += ["%s, to_regclass(%s) IS NOT NULL" % (Q.lit("has:" + t), Q.lit(t)) for t in TABLES]
    parts += ["%s, CASE WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %s) AND to_regclass(%s) IS NOT NULL "
              "THEN has_table_privilege(%s, %s, 'SELECT') END" % (Q.lit("ro:" + t), Q.lit(RO_ROLE), Q.lit(t),
                                                                Q.lit(RO_ROLE), Q.lit(t))
              for t in TABLES]
    rows = cli.query([], "SELECT json_build_object(%s)" % ", ".join(parts))
    raw = rows[0] if rows else {}
    out = {"schema": S, "schema_owner": raw.get("schema_owner"), "ro_usage": raw.get("ro_usage"),
           "tables": {t: bool(raw.get("has:" + t)) for t in TABLES},
           "ro_select": {t: raw.get("ro:" + t) for t in TABLES}}
    out["version"] = schema_version(cli) if out["tables"][T_VERSION] else None
    return out


def db_status_problems(st: dict) -> List[str]:
    """Pure check: created or not, permissions right or not -> list of problems (empty = good)."""
    probs = []
    if not st.get("schema_owner"):
        probs.append("schema %s does not exist -- the owner must first run deploy/ledger/admin.sql as DB admin" % S)
        return probs
    missing = [t for t, ok in (st.get("tables") or {}).items() if not ok]
    if missing:
        probs.append("tables not created: %s -- run `model-accounts ledger db init --execute`" % ", ".join(missing))
    if st.get("version") is None and not missing:
        probs.append("schema_version table has no rows -- re-run `model-accounts ledger db init --execute`")
    elif isinstance(st.get("version"), int) and st["version"] < L.SCHEMA_VERSION:
        probs.append("ledger is schema v%d, this release needs v%d -- re-run `model-accounts ledger db init --execute` (adds tables only, idempotent)"
                     % (st["version"], L.SCHEMA_VERSION))
    if st.get("ro_usage") is None:
        probs.append("role %s does not exist (the board cannot read the ledger)" % RO_ROLE)
    elif st.get("ro_usage") is False:
        probs.append("%s lacks USAGE on schema %s -- re-run deploy/ledger/admin.sql" % (RO_ROLE, S))
    for t, ok in (st.get("ro_select") or {}).items():
        if t in RO_TABLES and ok is False:
            probs.append("%s cannot read %s (the board needs it) -- re-run db init" % (RO_ROLE, t))
        if t not in RO_TABLES and ok is True:
            probs.append("%s can read %s (should not be granted)" % (RO_ROLE, t))
    return probs


# ───────────────────────── flush: local outbox -> NAS ─────────────────────────
#: Max rounds per flush (each round = move the current outbox to inflight and send it); a busy machine keeps producing observations while sending, so it must be bounded.
MAX_ROUNDS = 20
#: The DB rejected it and it is definitely **this record's** fault -- SQLSTATE 22 (data exception: too long / bad format), 23 (integrity constraint). Everything else (disk full 53, permission 42501,
#: read-only 25006, missing table 42P01, unrecognized code ...) is DB-level / environmental: keep the whole batch for next time, never move it to rejected (found in review).
DATA_SQLSTATE_CLASSES = ("22", "23")
_SQLSTATE_RE = re.compile(r"ERROR:\s+([0-9A-Z]{5}):")
FLUSH_LOCK = "flush.lock"


def sqlstate_in(text: str) -> str:
    """SQLSTATE in the raw error (psql `VERBOSITY verbose` prints `ERROR:  22001: ...`); unrecognized -> `""`."""
    m = _SQLSTATE_RE.search(text or "")
    return m.group(1) if m else ""


def _bad_record(e: Exception) -> bool:
    """Whether this record was rejected through **its own** fault (-> rejected); when undecidable, assume not (keep the whole batch, never drop good records)."""
    if isinstance(e, (ValueError, KeyError, TypeError)):       # building our own SQL already failed: bad record
        return True
    if _kind(e) != "sql":
        return False
    code = getattr(e, "sqlstate", "") or sqlstate_in("%s %s" % (e, getattr(e, "detail", "")))
    return code[:2] in DATA_SQLSTATE_CLASSES


def _rotate(d: str) -> List[str]:
    """Send the unfinished previous batch (inflight) first; if none (or only an empty file), move the whole outbox to inflight (only renames under the lock, no DB). -> inflight lines."""
    with L.lock(d, timeout=30.0):
        inflight, outbox = os.path.join(d, L.INFLIGHT), os.path.join(d, L.OUTBOX)
        if os.path.exists(inflight) and not L.read_lines(inflight):
            os.unlink(inflight)          # an empty inflight (left by a process killed mid-append / disk full) must not block every future flush
        if not os.path.exists(inflight) and os.path.exists(outbox):
            os.replace(outbox, inflight)
            try:
                os.unlink(os.path.join(d, L.FULL_MARK))
            except FileNotFoundError:
                pass
        return L.read_lines(inflight)


def _settle(d: str, keep: List[str], rejected: List[str]) -> None:
    """Finish this batch: unsent lines are written back to inflight (atomically), rejected ones appended to rejected; if everything went out, delete inflight."""
    from model_accounts._internal import atomicio  # noqa: PLC0415
    with L.lock(d, timeout=30.0):
        if rejected:
            L.write_all(os.path.join(d, L.REJECTED), "".join(ln + "\n" for ln in rejected))
        inflight = os.path.join(d, L.INFLIGHT)
        if keep:
            atomicio.write_text_atomic(inflight, "\n".join(keep) + "\n", mode=0o600)
        elif os.path.exists(inflight):
            os.unlink(inflight)


def _write_last(d: str, res: dict) -> None:
    from model_accounts._internal import atomicio  # noqa: PLC0415
    try:
        atomicio.write_text_atomic(os.path.join(d, L.LAST_FLUSH), json.dumps(res, ensure_ascii=False, indent=1) + "\n",
                                   mode=0o600)
    except OSError:
        pass


def _lock_order(rec: dict):
    """Within a chunk, sort by (account, scope) before sending: advisory locks are always taken in the same order => two machines flushing overlapping keys cannot deadlock."""
    scope = min(rec.get("scopes") or [""]) if rec.get("kind") == "clear" else rec.get("scope") or ""
    return (0 if rec.get("kind") in ("limit", "clear") else 1, str(rec.get("account") or ""), scope)


def _send(cli, recs: List[dict]) -> None:
    stmts = [s for r in sorted(recs, key=_lock_order) for s in statements(r)]
    if stmts:
        cli.run_script(stmts)


def _kind(e: Exception) -> str:
    if isinstance(e, ImportError):          # host did not inject pgcli (`host.HostMissing`)
        return "host_missing"
    try:
        if isinstance(e, P.UnknownOutcome):
            return "unknown_outcome"
        if isinstance(e, P.Unreachable):
            return "unreachable"
    except Exception:  # noqa: BLE001
        pass
    return "sql"


def _flush_lock(d: str):
    """Only one process may run a whole flush (rename -> send -> write back): two interleaved flushes would delete each other's inflight batch (found in review). Not acquired -> None."""
    import fcntl  # noqa: PLC0415
    os.makedirs(d, mode=0o700, exist_ok=True)
    fh = open(os.path.join(d, FLUSH_LOCK), "a+", encoding="utf-8")  # atomicio: ok (flock anchor, not read as data)
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def flush(cli, *, d: Optional[str] = None, now: Optional[float] = None) -> dict:
    """Send the local outbox to the NAS -> result dict (`ok` / `sent` / `rejected` / `left` / `error` / `kind` / `rounds`).

    · only one flush per machine at a time (`_flush_lock`; someone else sending -> `kind=busy`, not a failure);
    · one round = move the current outbox to inflight and send it; if it went out cleanly, do another round (newly arrived), at most `MAX_ROUNDS`;
    · ledger not created -> send nothing (`kind=not_initialized`); never treat the records as bad and drop them;
    · unreachable / timeout (unknown outcome) / transient SQL error / SQL error not recognized as a data error -> stop, keep the rest for next time (all writes are idempotent);
    · a data error in a chunk (SQLSTATE 22 / 23) -> resend one by one to find the offending records, move them to `rejected.jsonl`, send the rest."""
    d = d or L.outbox_dir()
    now = time.time() if now is None else now
    res: Dict[str, object] = {"at": now, "ok": True, "sent": 0, "rejected": 0, "left": 0, "error": "", "kind": "",
                              "rounds": 0}
    fl = _flush_lock(d)
    if fl is None:
        res.update(kind="busy", error="another flush on this machine is sending (this one does nothing)", left=_queued(d))
        return res
    try:
        released = _release_held(cli, d)
        if released:
            res["released"] = released
        for _round in range(MAX_ROUNDS):
            lines = _rotate(d)
            if not lines:
                break
            res["rounds"] = int(res["rounds"]) + 1
            if not _send_batch(cli, d, lines, res):
                break
        # "left" = everything on this machine not yet in the NAS (the unfinished batch + whatever arrived while sending), not just this batch
        res["left"] = _queued(d)
        _write_last(d, res)
        return res
    finally:
        fl.close()


def _queued(d: str) -> int:
    """Number of records on this machine not yet in the NAS (unfinished batch + queued + waiting for a DB upgrade)."""
    return sum(len(L.parse_lines(L.read_lines(os.path.join(d, n)))[0]) for n in (L.INFLIGHT, L.OUTBOX, L.HELD))


def _hold(d: str, lines: List[str]) -> None:
    """Move the lines the DB cannot accept into `held.jsonl` (append, under the lock)."""
    with L.lock(d, timeout=30.0):
        L.write_all(os.path.join(d, L.HELD), "".join(ln + "\n" for ln in lines))


def _release_held(cli, d: str) -> int:
    """Once the DB can accept every record in `held.jsonl` -> move the whole file back into the outbox -> number moved. DB still old / version unreadable -> no-op."""
    path = os.path.join(d, L.HELD)
    if not os.path.exists(path):
        return 0
    try:
        ver = schema_version(cli)
    except Exception:  # noqa: BLE001 -- version unreadable: keep them; this flush will report unreachable itself
        return 0
    with L.lock(d, timeout=30.0):
        lines = L.read_lines(path)
        recs, _bad = L.parse_lines(lines)
        if ver is None or ver < needs_version(recs):
            return 0
        if lines:
            L.write_all(os.path.join(d, L.OUTBOX), "".join(ln + "\n" for ln in lines))
        os.unlink(path)
    return len(lines)


def _send_batch(cli, d: str, lines: List[str], res: Dict[str, object]) -> bool:
    """Send one batch (inflight lines) -> whether it went out cleanly (no = this flush stops here). Results accumulate into `res`."""
    def _fail(e: Exception, kind: str = "") -> None:
        res.update(ok=False, kind=kind or _kind(e), error=_short(e))

    try:
        ver = schema_version(cli)
    except Exception as e:  # noqa: BLE001 -- unreachable / host did not inject pgcli: touch nothing
        _fail(e)
        res["left"] = len(lines)
        return False
    if ver is None:
        res.update(ok=False, left=len(lines), kind=NOT_INITIALIZED,
                   error="ledger not created yet: owner runs deploy/ledger/admin.sql -> `model-accounts ledger db init --execute`")
        return False
    recs, rejected = _pair(lines)
    held = [ln for r, ln in recs if L.KIND_MIN_VERSION.get(str(r.get("kind")), 1) > ver]
    if held:
        _hold(d, held)
        recs = [(r, ln) for r, ln in recs if L.KIND_MIN_VERSION.get(str(r.get("kind")), 1) <= ver]
        res.update(ok=False, kind=SCHEMA_OUTDATED, held=int(res.get("held") or 0) + len(held),
                   error="ledger is schema v%d; %d records of new kinds (credit / collector) parked in %s: "
                         "run `model-accounts ledger db init --execute` to add the tables (idempotent); the next flush moves them back and sends them" % (ver, len(held), L.HELD))
    if rejected:
        res.update(ok=False, kind="rejected", error="unparseable lines (truncated / not a ledger record)")
    pending: List[Tuple[dict, str]] = list(recs)
    sent, stop = 0, False
    while pending and not stop:
        chunk, pending = pending[:CHUNK], pending[CHUNK:]
        try:
            _send(cli, [r for r, _ln in chunk])
            sent += len(chunk)
            continue
        except Exception as e:  # noqa: BLE001
            if not _bad_record(e):      # unreachable / timeout / transient / DB-level error: keep the whole batch for next time (writes are idempotent)
                _fail(e)
                pending = chunk + pending
                break
        for i, (r, ln) in enumerate(chunk):     # data error in this chunk: send one by one to find which (the transaction rolled back the whole chunk, so resending is safe)
            try:
                _send(cli, [r])
                sent += 1
            except Exception as e:  # noqa: BLE001
                if not _bad_record(e):
                    _fail(e)
                    pending = chunk[i:] + pending
                    stop = True
                    break
                rejected.append(ln)
                _fail(e, "rejected")
    keep = [ln for _r, ln in pending]
    _settle(d, keep, rejected)
    res.update(sent=int(res["sent"]) + sent, rejected=int(res["rejected"]) + len(rejected), left=len(keep))
    return not keep


def requeue_rejected(d: Optional[str] = None) -> dict:
    """Dispose of `rejected.jsonl`: parseable records go back into the outbox (resent after the DB / record is fixed); unparseable lines (truncated / not a ledger record,
    cannot be sent or fixed) go to `unreadable.jsonl` for the record. -> {moved, archived}. Afterwards `ledger status` no longer returns rc 1 because of them."""
    d = d or L.outbox_dir()
    with L.lock(d, timeout=30.0):
        lines = L.read_lines(os.path.join(d, L.REJECTED))
        good, bad = _pair(lines)
        if good:
            L.write_all(os.path.join(d, L.OUTBOX), "".join(ln + "\n" for _r, ln in good))
        if bad:
            L.write_all(os.path.join(d, L.UNREADABLE), "".join(ln + "\n" for ln in bad))
        if os.path.exists(os.path.join(d, L.REJECTED)):
            os.unlink(os.path.join(d, L.REJECTED))
    return {"moved": len(good), "archived": len(bad)}


def _pair(lines: List[str]) -> Tuple[List[Tuple[dict, str]], List[str]]:
    """-> ([(record, raw line)], unparseable raw lines)."""
    good, bad = [], []
    for ln in lines:
        recs, _bad = L.parse_lines([ln])
        if recs:
            good.append((recs[0], ln))
        else:
            bad.append(ln)
    return good, bad


def _short(e: Exception) -> str:
    return L.scrub("%s: %s" % (type(e).__name__, str(e).strip().splitlines()[0] if str(e).strip() else ""))[:300]


# ───────────────────────── read-only views ─────────────────────────
def show(cli, *, account: str = "") -> dict:
    """Each account's limit rows (with "still blocking now?") and readings in the ledger (read-only; empty `account` = all)."""
    where = "WHERE account = %s" % Q.lit(account) if account else ""
    lim = cli.query([], "SELECT json_build_object('account', account, 'scope', scope, 'state', state, "
                        "'until_at', until_at, 'until_source', until_source, 'fingerprint', fingerprint, "
                        "'observed_at', observed_at, 'cleared_at', cleared_at, 'clear_evidence', clear_evidence, "
                        "'host', host, 'project', project, 'caller', caller, 'note', note, "
                        "'live_obs', live_obs, 'active', state <> %s AND (until_at IS NULL OR until_at > now())) "
                        "FROM %s %s ORDER BY account, scope" % (Q.lit(PLACEHOLDER_STATE), T_LIMIT, where))
    quo = cli.query([], "SELECT json_build_object('account', account, 'window', window_name, 'source', source, "
                        "'used_pct', used_pct, 'null_reason', null_reason, 'resets_at', resets_at, "
                        "'captured_at', captured_at, 'host', host, 'identity', identity) "
                        "FROM %s %s ORDER BY account, window_name, source" % (T_QUOTA, where))
    return {"limits": lim, "quota": quo}


def rows_text(res: dict) -> str:
    """`show` result -> human-readable lines (no credentials to print: the tables only hold the first 8 chars of fingerprints)."""
    out = ["limit_state (%d rows; active = still blocking now)" % len(res.get("limits") or [])]
    for r in res.get("limits") or []:
        out.append("  %-22s %-14s %-16s %s until %s (%s) seen at %s @%s%s" % (
            r.get("account"), r.get("scope"), r.get("state"), "●" if r.get("active") else "○",
            r.get("until_at") or "?", r.get("until_source") or "-", r.get("observed_at"), r.get("host"),
            "; last cleared %s (%s)" % (r.get("cleared_at"), r.get("clear_evidence")) if r.get("cleared_at") else ""))
    out.append("quota_reading (%d rows)" % len(res.get("quota") or []))
    for r in res.get("quota") or []:
        val = ("%.2f%%" % r["used_pct"]) if isinstance(r.get("used_pct"), (int, float)) else "unreadable: %s" % r.get("null_reason")
        out.append("  %-22s %-10s %-3s %s resets %s read at %s @%s" % (r.get("account"), r.get("window"), r.get("source"), val,
                                                            r.get("resets_at") or "?", r.get("captured_at"), r.get("host")))
    return "\n".join(out)


# ───────────────────────── reads for the board / account picking (read-only; step 3) ─────────────────────────
#: Returned as epoch seconds (the board and the rules compute in epoch; never parse PG timestamp literals in Python).
def _ep(col: str) -> str:
    return "extract(epoch FROM %s)" % col


def read_credits(cli, *, account: str = "") -> List[dict]:
    """Every lot in the `credit` table (all times are epoch seconds). DB too old (no credit table) -> empty list, no raise (caller treats it as "no credit data")."""
    if not _has_table(cli, T_CREDIT):
        return []
    where = "WHERE account = %s" % Q.lit(account) if account else ""
    return cli.query([], "SELECT json_build_object('account', account, 'lot', lot, 'credit_kind', credit_kind, "
                         "'source', source, 'status', status, 'amount', amount, 'balance', balance, 'currency', currency, "
                         "'starts_at', %s, 'expires_at', %s, 'cycle_day', cycle_day, 'reported_at', %s, 'note', note, "
                         "'detail', detail, 'host', host, 'project', project) FROM %s %s ORDER BY account, lot"
                         % (_ep("starts_at"), _ep("expires_at"), _ep("reported_at"), T_CREDIT, where))


def read_usage_spend(cli, *, accounts: List[str], since: float) -> List[dict]:
    """Every entry in the paid-leg `usage` for these keys since `since` (time + cost; unknown cost recorded as null). Used to estimate credit balance / daily average."""
    if not accounts:
        return []
    acc = ", ".join(Q.lit(a) for a in accounts)
    return cli.query([], "SELECT json_build_object('account', account, 'at', %s, 'cost_usd', "
                         "CASE WHEN jsonb_typeof(doc->'cost_usd') = 'number' THEN (doc->>'cost_usd')::double precision END) "
                         "FROM %s WHERE account IN (%s) AND at >= %s ORDER BY at"
                         % (_ep("at"), T_USAGE, acc, _ts(since)))


def read_board(cli) -> dict:
    """All raw rows the board needs (read-only, all times epoch seconds): readings, collectors, limit state, credit. Rules live in `quotaboard`; this only fetches."""
    quota = cli.query([], "SELECT json_build_object('account', account, 'window', window_name, 'source', source, "
                          "'used_pct', used_pct, 'null_reason', null_reason, 'resets_at', %s, 'captured_at', %s, "
                          "'host', host, 'project', project, 'caller', caller, 'identity', identity, 'raw', raw) "
                          "FROM %s ORDER BY account, window_name, source" % (_ep("resets_at"), _ep("captured_at"), T_QUOTA))
    limits = cli.query([], "SELECT json_build_object('account', account, 'scope', scope, 'state', state, "
                           "'until_at', %s, 'until_source', until_source, 'observed_at', %s, 'host', host, 'note', note, "
                           "'caller', caller) "
                           "FROM %s WHERE state <> %s ORDER BY account, scope"
                           % (_ep("until_at"), _ep("observed_at"), T_LIMIT, Q.lit(PLACEHOLDER_STATE)))
    collectors = []
    if _has_table(cli, T_COLLECTOR):
        collectors = cli.query([], "SELECT json_build_object('name', name, 'last_run_at', %s, 'ok', ok, 'error', error, "
                                   "'last_ok_at', %s, 'host', host, 'detail', detail) FROM %s ORDER BY name"
                                   % (_ep("last_run_at"), _ep("last_ok_at"), T_COLLECTOR))
    return {"quota": quota, "limits": limits, "collectors": collectors, "credits": read_credits(cli)}


def _has_table(cli, table: str) -> bool:
    rows = cli.query([], "SELECT json_build_object('has', to_regclass(%s) IS NOT NULL)" % Q.lit(table))
    return bool(rows and rows[0].get("has") is True)


def read_events(cli, *, names: List[str], since: float) -> List[dict]:
    """Every ledger `event` of these names since `since` (epoch seconds): how many times vouchers were redeemed, whether some work is pending."""
    if not names:
        return []
    return cli.query([], "SELECT json_build_object('name', name, 'at', %s, 'account', account, 'host', host, "
                         "'detail', detail) FROM %s WHERE name IN (%s) AND at >= %s ORDER BY at"
                         % (_ep("at"), T_EVENT, ", ".join(Q.lit(n) for n in names), _ts(since)))


def claim(cli, rec: dict, key: str) -> bool:
    """Write an event with a claim key into the ledger `event` right now -> whether **I** got the claim (not written = someone claimed it first -> False).
    Unreachable -> the host pgcli exception propagates (caller treats it as "not claimed" and never does the thing without a claim)."""
    if not str(key or "").strip():
        raise ValueError("claim key must not be empty")
    rec = dict(rec)
    rec.setdefault("uid", __import__("secrets").token_hex(12))
    ins = ("INSERT INTO %s (uid, at, name, account, project, host, caller, claim_key, detail) "
           "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb) ON CONFLICT DO NOTHING;"
           % (T_EVENT, Q.lit(rec["uid"]), _ts(rec["at"]), Q.lit(rec["name"]), Q.lit(rec.get("account") or ""),
              *_who(rec), Q.lit(key), Q.lit(json.dumps(rec.get("detail") or {}, ensure_ascii=False))))
    rows = cli.query([ins], "SELECT json_build_object('mine', EXISTS (SELECT 1 FROM %s WHERE claim_key = %s AND uid = %s))"
                     % (T_EVENT, Q.lit(key), Q.lit(rec["uid"])))
    return bool(rows and rows[0].get("mine") is True)


def read_claim(cli, key: str) -> Optional[dict]:
    """Who holds the claim key now: `{uid, at, host, name, detail}` (unclaimed -> None). Used by the "claimed but not finished" resume check (`collect`)."""
    rows = cli.query([], "SELECT json_build_object('uid', uid, 'at', %s, 'host', host, 'name', name, 'detail', detail) "
                         "FROM %s WHERE claim_key = %s" % (_ep("at"), T_EVENT, Q.lit(key)))
    return rows[0] if rows else None

