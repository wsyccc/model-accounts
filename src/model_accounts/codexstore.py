# -*- coding: utf-8 -*-
"""accounts.codexstore -- the **single source of truth** for the three codex accounts' ChatGPT logins, in the NAS
PG (package 34).

Design doc: `docs/design/codex-auth-store.md` §3. Reuses everything from the claude side (package 33): the same
schema `harness_secret`, the same dedicated role `harness_token`, the same connection exit
`accounts.tokenstore.cli_for` (psql subprocess, values via stdin), the same redaction / isolation check. No new
role, no new schema (the DB-admin step was done in package 33; this package only creates its table as harness_token).

## Table `harness_secret.codex_auth` (one row per account)
- Credentials: `id_token` / `access_token` / `refresh_token` / `account_id` / `last_refresh` (raw values codex writes to auth.json).
- Derived: `access_fp` / `refresh_fp` (fingerprints), `access_exp` (JWT exp), `email` (from the id_token, guards against logging into the wrong account).
- `rev`: +1 on every write; the refresher uses it for CAS (`WHERE rev = <value read>`).
- `lease_until` / `lease_by`: the **refresh lease** -- only the holder may use the refresh_token. This is the key
  to avoiding mutual kick-outs: two places each refreshing with the same refresh_token = the second gets
  `refresh_token_reused` (and the server may revoke the whole chain); a CAS afterwards cannot recover that, so
  mutual exclusion must happen "before using the refresh_token".
- `refresh_state` in `REFRESH_STATES`, `refresh_detail`, `refresh_at`, `refresh_on`: the refresher's latest result.
- `updated_at` / `updated_on` / `updated_by`(login / refresh / recover)。

## Two kinds of reads
- `fetch_client(cli)`: for client pulls -- **never selects the refresh_token column** (only the refresher reads refresh_token).
- `fetch_full(cli, account)`: refresher only (and only after taking the lease).
"""
from __future__ import annotations

import re
from typing import Dict, Iterable, List, Optional

from model_accounts import host as _host

#: NAS PG client and SQL literal escaping -- injected by the host (dev-harness: `datastore.pgcli` / `datastore.sqltext`,
#: see `lib/accounts/__init__.py`). `Lazy` = fetched on first use, importing this module does not touch the host; not
#: injected -> `model_accounts.host.HostMissing` (ImportError).
P = _host.Lazy("pgcli")
Q = _host.Lazy("sqltext")

from model_accounts import codexauth as A
from model_accounts import token as T
from model_accounts import tokenstore as S

TABLE = S.SCHEMA + ".codex_auth"
REFRESH_STATES = ("unchecked", "ok", "transient", "auth_failed")
#: Lease duration: must exceed the worst-case time of one refresh (app-server start/stop + account/read, several times
#: `codexrefresh.APP_SERVER_TIMEOUT_S`).
LEASE_S = 600

_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]*")
_RT_RE = re.compile(r"\brt\.[A-Za-z0-9_\-.]{16,}")


def scrub(text: str, secrets: Iterable[str] = ()) -> str:
    """Redact (pure): known raw values -> fingerprint; other JWT / `rt.` shapes -> placeholder; then the claude-side
    pass (`sk-ant-...`)."""
    out = S.scrub(text, [s for s in secrets if s])
    out = _JWT_RE.sub("<jwt redacted>", out)
    return _RT_RE.sub("rt.<redacted>", out)


def _wrap(e: Exception, secrets=()) -> S.StoreError:
    kind = ("conflict" if isinstance(e, P.Conflict) else
            "unreachable" if isinstance(e, P.Unreachable) else
            "unknown_outcome" if isinstance(e, P.UnknownOutcome) else "sql")
    return S.StoreError(scrub("%s: %s" % (type(e).__name__, e), secrets), kind)


def init_sql() -> List[str]:
    """Create the table (as harness_token; the schema is created by package 33's admin.sql). Idempotent."""
    states = ", ".join("'%s'" % s for s in REFRESH_STATES)
    return [
        "CREATE TABLE IF NOT EXISTS %s (\n"
        "    account        text PRIMARY KEY,\n"
        "    id_token       text NOT NULL,\n"
        "    access_token   text NOT NULL,\n"
        "    refresh_token  text NOT NULL,\n"
        "    account_id     text NOT NULL,\n"
        "    last_refresh   text NOT NULL DEFAULT '',\n"
        "    access_fp      text NOT NULL,\n"
        "    refresh_fp     text NOT NULL,\n"
        "    access_exp     timestamptz,\n"
        "    email          text NOT NULL DEFAULT '',\n"
        "    rev            bigint NOT NULL DEFAULT 1,\n"
        "    lease_until    timestamptz,\n"
        "    lease_by       text NOT NULL DEFAULT '',\n"
        "    refresh_state  text NOT NULL DEFAULT 'unchecked',\n"
        "    refresh_detail text NOT NULL DEFAULT '',\n"
        "    refresh_at     timestamptz,\n"
        "    refresh_on     text NOT NULL DEFAULT '',\n"
        "    updated_at     timestamptz NOT NULL DEFAULT now(),\n"
        "    updated_on     text NOT NULL,\n"
        "    updated_by     text NOT NULL,\n"
        "    CONSTRAINT codex_auth_refresh_state CHECK (refresh_state IN (%s))\n"
        ");" % (TABLE, states),
        "REVOKE ALL ON %s FROM PUBLIC;" % TABLE,
    ]


_META = ("account", "account_id", "access_fp", "refresh_fp", "access_exp", "email", "rev", "lease_until",
         "lease_by", "refresh_state", "refresh_detail", "refresh_at", "refresh_on", "updated_at", "updated_on",
         "updated_by", "last_refresh")
_CLIENT = _META + ("id_token", "access_token")
_FULL = _CLIENT + ("refresh_token",)


def _obj(cols, prefix: str = "") -> str:
    return "json_build_object(%s)" % ", ".join("'%s', %s%s" % (c, prefix, c) for c in cols)


def _epoch_from_row(row) -> Optional[float]:
    from model_accounts import tokensync as Y  # noqa: PLC0415 -- the single implementation of PG timestamptz text -> epoch
    return Y._epoch(row.get("access_exp"))


def fetch_meta(cli: P.PgCli) -> List[dict]:
    """Metadata of all rows (no tokens at all)."""
    try:
        return cli.query([], "SELECT %s FROM %s ORDER BY account" % (_obj(_META), TABLE))
    except P.DatastoreError as e:
        raise _wrap(e) from None


def fetch_client(cli: P.PgCli) -> List[dict]:
    """Client pull: metadata + id_token + access_token. Never includes refresh_token."""
    try:
        return cli.query([], "SELECT %s FROM %s ORDER BY account" % (_obj(_CLIENT), TABLE))
    except P.DatastoreError as e:
        raise _wrap(e) from None


def fetch_full(cli: P.PgCli, account: str) -> Optional[dict]:
    """Refresher only: all fields of one account (including refresh_token). No such row -> None."""
    try:
        rows = cli.query([], "SELECT %s FROM %s WHERE account = %s" % (_obj(_FULL), TABLE, Q.lit(account)))
    except P.DatastoreError as e:
        raise _wrap(e) from None
    return rows[0] if rows else None


def _derived(f: dict) -> dict:
    exp = A.jwt_exp(f["access_token"])
    return {"access_fp": T.fingerprint(f["access_token"]), "refresh_fp": T.fingerprint(f["refresh_token"]),
            "access_exp_sql": ("to_timestamp(%d)" % int(exp)) if exp else "NULL",
            "email": A.jwt_email(f["id_token"])}


def put_login(cli: P.PgCli, account: str, fields: dict, *, machine: str) -> dict:
    """A fresh owner login -> unconditional insert / overwrite (rev+1, lease cleared, health state reset). Returns the row without tokens."""
    d = _derived(fields)
    secrets = [fields.get(k, "") for k in ("id_token", "access_token", "refresh_token")]
    sql = ("INSERT INTO %(t)s AS t (account, id_token, access_token, refresh_token, account_id, last_refresh,"
           " access_fp, refresh_fp, access_exp, email, updated_on, updated_by)\n"
           "VALUES (%(a)s, %(it)s, %(at)s, %(rt)s, %(aid)s, %(lr)s, %(afp)s, %(rfp)s, %(exp)s, %(em)s, %(m)s, 'login')\n"
           "ON CONFLICT (account) DO UPDATE SET id_token = EXCLUDED.id_token, access_token = EXCLUDED.access_token,\n"
           "  refresh_token = EXCLUDED.refresh_token, account_id = EXCLUDED.account_id,"
           " last_refresh = EXCLUDED.last_refresh, access_fp = EXCLUDED.access_fp, refresh_fp = EXCLUDED.refresh_fp,\n"
           "  access_exp = EXCLUDED.access_exp, email = EXCLUDED.email, rev = t.rev + 1, lease_until = NULL,"
           " lease_by = '', refresh_state = 'unchecked', refresh_detail = '', updated_at = now(),"
           " updated_on = EXCLUDED.updated_on, updated_by = 'login'\n"
           "RETURNING %(ret)s"
           % {"t": TABLE, "a": Q.lit(account), "it": Q.lit(fields["id_token"]), "at": Q.lit(fields["access_token"]),
              "rt": Q.lit(fields["refresh_token"]), "aid": Q.lit(fields["account_id"]),
              "lr": Q.lit(fields.get("last_refresh") or ""), "afp": Q.lit(d["access_fp"]),
              "rfp": Q.lit(d["refresh_fp"]), "exp": d["access_exp_sql"], "em": Q.lit(d["email"]),
              "m": Q.lit(machine), "ret": _obj(_META, "t.")})
    try:
        rows = cli.query([], sql)
    except P.DatastoreError as e:
        raise _wrap(e, secrets) from None
    return rows[0] if rows else {}


def claim_lease(cli: P.PgCli, account: str, rev: int, *, machine: str, lease_s: int = LEASE_S) -> bool:
    """Take the refresh lease: only granted if rev is unchanged and nobody holds an unexpired lease. No lease = do not touch the refresh_token."""
    sql = ("UPDATE %s SET lease_until = now() + make_interval(secs => %d), lease_by = %s\n"
           "WHERE account = %s AND rev = %d AND (lease_until IS NULL OR lease_until < now())\n"
           "RETURNING json_build_object('account', account)"
           % (TABLE, int(lease_s), Q.lit(machine), Q.lit(account), int(rev)))
    try:
        return bool(cli.query([], sql))
    except P.DatastoreError as e:
        raise _wrap(e) from None


def cas_refreshed(cli: P.PgCli, account: str, base_rev: int, fields: dict, *, machine: str,
                  updated_by: str = "refresh") -> Optional[dict]:
    """Write back after a successful refresh (CAS: rev must still be base_rev). rev changed (the owner logged in again
    meanwhile) -> None, the caller discards its copy."""
    d = _derived(fields)
    secrets = [fields.get(k, "") for k in ("id_token", "access_token", "refresh_token")]
    sql = ("UPDATE %(t)s AS t SET id_token = %(it)s, access_token = %(at)s, refresh_token = %(rt)s,"
           " account_id = %(aid)s, last_refresh = %(lr)s, access_fp = %(afp)s, refresh_fp = %(rfp)s,"
           " access_exp = %(exp)s, email = CASE WHEN %(em)s = '' THEN t.email ELSE %(em)s END,"
           " rev = t.rev + 1, lease_until = NULL, lease_by = '', refresh_state = 'ok', refresh_detail = '',"
           " refresh_at = now(), refresh_on = %(m)s, updated_at = now(), updated_on = %(m)s, updated_by = %(by)s\n"
           "WHERE t.account = %(a)s AND t.rev = %(rev)d\nRETURNING %(ret)s"
           % {"t": TABLE, "a": Q.lit(account), "it": Q.lit(fields["id_token"]), "at": Q.lit(fields["access_token"]),
              "rt": Q.lit(fields["refresh_token"]), "aid": Q.lit(fields["account_id"]),
              "lr": Q.lit(fields.get("last_refresh") or ""), "afp": Q.lit(d["access_fp"]),
              "rfp": Q.lit(d["refresh_fp"]), "exp": d["access_exp_sql"], "em": Q.lit(d["email"]),
              "m": Q.lit(machine), "by": Q.lit(updated_by), "rev": int(base_rev), "ret": _obj(_META, "t.")})
    try:
        rows = cli.query([], sql)
    except P.DatastoreError as e:
        raise _wrap(e, secrets) from None
    return rows[0] if rows else None


def record_refresh(cli: P.PgCli, account: str, rev: int, state: str, detail: str, *, machine: str) -> bool:
    """Record a refresh result (the failure states) and release the lease. Only recorded on the same rev (a new login
    meanwhile is not overwritten)."""
    if state not in REFRESH_STATES:
        raise ValueError("refresh state %r is not in %r" % (state, REFRESH_STATES))
    sql = ("UPDATE %s SET refresh_state = %s, refresh_detail = %s, refresh_at = now(), refresh_on = %s,"
           " lease_until = NULL, lease_by = ''\nWHERE account = %s AND rev = %d"
           " RETURNING json_build_object('account', account)"
           % (TABLE, Q.lit(state), Q.lit(scrub(detail)[:500]), Q.lit(machine), Q.lit(account), int(rev)))
    try:
        return bool(cli.query([], sql))
    except P.DatastoreError as e:
        raise _wrap(e) from None


def isolation(cli: P.PgCli) -> Dict[str, dict]:
    return S.isolation(cli, table=TABLE)


def access_exp_epoch(row: dict) -> Optional[float]:
    return _epoch_from_row(row)
