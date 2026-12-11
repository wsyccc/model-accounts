# -*- coding: utf-8 -*-
"""accounts.tokenstore -- **central storage** of claude setup-tokens in NAS PG (phase 1).

Spec: `docs/design/claude-auth-token.md` §3.

## Location and isolation (harness_ro must never be able to read it)
- Table `harness_secret.claude_tokens`, **separate schema `harness_secret`, owned by the dedicated role `harness_token`**;
  the schema has `REVOKE ALL` from PUBLIC => `harness_ro` / `harness_rw` cannot even enter the schema (no USAGE, so any table grants are moot).
  Creating the role / schema needs a DB admin and is done by the owner via `deploy/claude-token/admin.sql` (rollout checklist §7);
  the table itself is created by this module's `init_sql()` as `harness_token` (`bin/account-token store-init --execute`).
- The connection reuses `datastore.pgcli.PgCli` (psql subprocess, all values via dollar-quoted stdin, password only in `~/.pgpass`),
  only switching the user to `HARNESS_TOKEN_PG_USER` (default `harness_token`). mac still goes through `ssh server-remote psql`.
- `isolation(cli)` uses `has_schema_privilege` / `has_table_privilege` to check **live** whether the two everyday roles can get in --
  `bin/account-token status` prints it every time; if they can, it shows ❌ (checked by machine, not by discipline).

## The token is never printed
Every error raised by this module goes through `scrub()` (known raw token values + `sk-ant-...` shapes become fingerprints / placeholders); rows returned to callers
never include the token column except for `fetch(with_token=True)`.
"""
from __future__ import annotations

import os
import re
from typing import Dict, Iterable, List, Mapping, Optional

from model_accounts import host as _host

#: NAS PG client and SQL literal escaping -- injected by the host (dev-harness: `datastore.pgcli` / `datastore.sqltext`, see `lib/accounts/__init__.py`).
#: `Lazy` = fetched when used, importing this module does not touch the host; not injected -> `model_accounts.host.HostMissing` (ImportError).
P = _host.Lazy("pgcli")
Q = _host.Lazy("sqltext")

from model_accounts import token as T

SCHEMA = "harness_secret"
TABLE = SCHEMA + ".claude_tokens"
ENV_USER = "HARNESS_TOKEN_PG_USER"
DEFAULT_USER = "harness_token"
ENV_SWITCH = "HARNESS_CLAUDE_TOKEN_STORE"
#: The two everyday roles (fleet-and-data §4) -- `isolation()` checks that they **cannot get in**.
EVERYDAY_ROLES = ("harness_ro", "harness_rw")
#: Health check result values (same list as the table's CHECK constraint; `accounts.tokenhealth` produces these).
CHECK_STATES = ("unchecked", "ok", "quota", "auth_failed", "unknown")

_SK_RE = re.compile(r"sk-ant-[A-Za-z0-9_\-]{6,}")


def scrub(text: str, tokens: Iterable[str] = ()) -> str:
    """Replace tokens in text (pure function): known raw values -> `<token fingerprint xxxx>`; other `sk-ant-...` shapes -> `sk-ant-<redacted>`."""
    out = str(text or "")
    for t in tokens:
        if t:
            out = out.replace(t, "<token fingerprint %s>" % T.fingerprint(t))
    return _SK_RE.sub("sk-ant-<redacted>", out)


class StoreError(RuntimeError):
    """Error in the NAS storage layer (message redacted). `kind` in unreachable / unknown_outcome / sql / conflict / off."""

    def __init__(self, msg: str, kind: str):
        super().__init__(msg)
        self.kind = kind


def switch_on(env: Optional[Mapping[str, str]] = None, repo: str = "") -> bool:
    """Central storage switch (default off; non-empty process env first, repo-root `.env` as fallback)."""
    env = os.environ if env is None else env
    raw = str(env.get(ENV_SWITCH) or "").strip()
    if not raw and (repo or env is os.environ):
        root = repo or T._repo()   # compute host root first, outside the try: unknown -> HostRootUnset propagates (must not be swallowed as a silent "unreadable = off" below, iron rule 7; pool move 2026-11-30)
        try:
            from model_accounts._internal import envfile  # noqa: PLC0415
            raw = envfile.value(ENV_SWITCH, env={}, repo=root)
        except Exception:  # noqa: BLE001
            raw = ""
    return raw.strip().lower() == "on"


def pg_user(env: Optional[Mapping[str, str]] = None, repo: str = "") -> str:
    """PG role used to connect to the store: non-empty process env first, repo-root `.env` as fallback, neither -> `DEFAULT_USER`."""
    env = os.environ if env is None else env
    raw = str(env.get(ENV_USER) or "").strip()
    if not raw:
        root = repo or T._repo()   # compute host root first, outside the try: unknown -> HostRootUnset propagates (must not be swallowed as a silent "unreadable = off" below, iron rule 7; pool move 2026-11-30)
        try:
            from model_accounts._internal import envfile  # noqa: PLC0415
            raw = envfile.value(ENV_USER, env={}, repo=root)
        except Exception:  # noqa: BLE001
            raw = ""
    return raw or DEFAULT_USER


def cli_for(env: Optional[Mapping[str, str]] = None, *, run=None, machine: Optional[str] = None,
            repo: str = "") -> P.PgCli:
    """DB client: `datastore.pgcli.PgCli` with the user switched to the token-only role."""
    base = dict(os.environ if env is None else env)
    base["HARNESS_PG_USER"] = pg_user(base, repo=repo)
    return P.PgCli(repo=repo or T._repo(), machine=machine, env=base, run=run)


def _wrap(e: Exception, tokens=()) -> StoreError:
    kind = ("conflict" if isinstance(e, P.Conflict) else
            "unreachable" if isinstance(e, P.Unreachable) else
            "unknown_outcome" if isinstance(e, P.UnknownOutcome) else "sql")
    return StoreError(scrub("%s: %s" % (type(e).__name__, e), tokens), kind)


def init_sql() -> List[str]:
    """Table creation statements (run as `harness_token`; the schema is created by the admin first). Idempotent."""
    states = ", ".join("'%s'" % s for s in CHECK_STATES)
    return [
        "CREATE TABLE IF NOT EXISTS %s (\n"
        "    account      text PRIMARY KEY,\n"
        "    token        text NOT NULL,\n"
        "    fingerprint  text NOT NULL,\n"
        "    minted_at    timestamptz NOT NULL DEFAULT now(),\n"
        "    minted_on    text NOT NULL,\n"
        "    rev          bigint NOT NULL DEFAULT 1,\n"
        "    check_state  text NOT NULL DEFAULT 'unchecked',\n"
        "    check_detail text NOT NULL DEFAULT '',\n"
        "    checked_at   timestamptz,\n"
        "    checked_on   text NOT NULL DEFAULT '',\n"
        "    CONSTRAINT claude_tokens_check_state CHECK (check_state IN (%s))\n"
        ");" % (TABLE, states),
        "REVOKE ALL ON %s FROM PUBLIC;" % TABLE,
    ]


_PUBLIC_COLS = ("account", "fingerprint", "minted_at", "minted_on", "rev", "check_state", "check_detail",
                "checked_at", "checked_on")


def fetch(cli: P.PgCli, *, with_token: bool = False) -> List[dict]:
    """All rows (sorted by account). `with_token=False` (default) does not fetch the token column."""
    cols = list(_PUBLIC_COLS) + (["token"] if with_token else [])
    sel = "json_build_object(%s)" % ", ".join("'%s', %s" % (c, c) for c in cols)
    try:
        return cli.query([], "SELECT %s FROM %s ORDER BY account" % (sel, TABLE))
    except P.DatastoreError as e:
        raise _wrap(e) from None


def put(cli: P.PgCli, account: str, token: str, *, machine: str) -> dict:
    """Insert / overwrite an account's token (rev+1, health state reset to unchecked). Returns the row without the token."""
    if not T.shape_ok(token):
        raise StoreError("bad token shape (empty / inner whitespace), refusing to write", "sql")
    fp = T.fingerprint(token)
    sql = ("INSERT INTO %s AS t (account, token, fingerprint, minted_on) VALUES (%s, %s, %s, %s)\n"
           "ON CONFLICT (account) DO UPDATE SET token = EXCLUDED.token, fingerprint = EXCLUDED.fingerprint,\n"
           "  minted_at = now(), minted_on = EXCLUDED.minted_on, rev = t.rev + 1,\n"
           "  check_state = 'unchecked', check_detail = '', checked_at = NULL, checked_on = ''\n"
           "RETURNING json_build_object(%s)"
           % (TABLE, Q.lit(account), Q.lit(token), Q.lit(fp), Q.lit(machine),
              ", ".join("'%s', t.%s" % (c, c) for c in _PUBLIC_COLS)))
    try:
        rows = cli.query([], sql)
    except P.DatastoreError as e:
        raise _wrap(e, [token]) from None
    return rows[0] if rows else {}


def record_check(cli: P.PgCli, account: str, fingerprint: str, state: str, detail: str, *,
                 machine: str) -> bool:
    """Record a health check result -- **only against the same fingerprint** (if the token was replaced during the check, the new one is not overwritten). Returns whether it was recorded."""
    if state not in CHECK_STATES:
        raise ValueError("health state %r not in %r" % (state, CHECK_STATES))
    sql = ("UPDATE %s SET check_state = %s, check_detail = %s, checked_at = now(), checked_on = %s\n"
           "WHERE account = %s AND fingerprint = %s RETURNING json_build_object('account', account)"
           % (TABLE, Q.lit(state), Q.lit(scrub(detail)[:500]), Q.lit(machine), Q.lit(account),
              Q.lit(fingerprint)))
    try:
        return bool(cli.query([], sql))
    except P.DatastoreError as e:
        raise _wrap(e) from None


def isolation(cli: P.PgCli, roles: Iterable[str] = EVERYDAY_ROLES, *, table: str = TABLE) -> Dict[str, dict]:
    """Live check: can the everyday roles enter the schema / read the table. -> {role: {"schema_usage": bool, "table_select": bool}}.
    Role does not exist -> `{"exists": False}` for it. Table not created yet -> table_select is None.
    `table`: which table in the same schema to check (codex's `accounts.codexstore.TABLE` also goes through here, package 34)."""
    roles = list(roles)
    parts = []
    for r in roles:
        parts.append(
            "json_build_object('role', %(r)s, 'exists', EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %(r)s),"
            " 'schema_usage', CASE WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %(r)s)"
            " AND EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = %(s)s)"
            " THEN has_schema_privilege(%(r)s, %(s)s, 'USAGE') END,"
            " 'table_select', CASE WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %(r)s)"
            " AND to_regclass(%(t)s) IS NOT NULL THEN has_table_privilege(%(r)s, %(t)s, 'SELECT') END)"
            % {"r": Q.lit(r), "s": Q.lit(SCHEMA), "t": Q.lit(table)})
    sql = " UNION ALL ".join("SELECT %s" % p for p in parts)
    try:
        rows = cli.query([], sql)
    except P.DatastoreError as e:
        raise _wrap(e) from None
    return {row["role"]: row for row in rows}


def isolation_ok(iso: Mapping[str, Mapping]) -> bool:
    """Pure predicate: every everyday role either does not exist, or cannot enter the schema and cannot read the table (None = table not created, not counted as readable)."""
    for row in iso.values():
        if not row.get("exists"):
            continue
        if row.get("schema_usage") or row.get("table_select"):
            return False
    return True
