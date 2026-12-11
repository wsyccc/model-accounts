# -*- coding: utf-8 -*-
"""ledgerkit -- fixtures for ledger tests (test-only; not a pool interface, production code must never import it).

- `fake_pg_module()`: fake module for the host slot `pgcli` (exception hierarchy mirrors dev-harness `datastore.pgcli`: DatastoreError -> Unreachable /
  UnknownOutcome / SqlError -> TransientSqlError / Conflict); `PgCli` is `RecordingCli` (records only, raises per script).
- `fake_sqltext()`: fake module for the host slot `sqltext`: `lit` uses dollar quoting + a freshly generated tag (same convention as dev-harness `datastore.sqltext.lit`).
- `PsqlCli`: minimal client that runs real psql against a **local throwaway PG** (`tests/pgtmp.py`) (script over stdin, results wrapped in sentinel lines,
  shaped like dev-harness `PgCli.query` / `run_script`) -- unix socket only, never connects to the NAS.
"""
from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import types
from typing import Callable, List, Optional

_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)


class DatastoreError(RuntimeError):
    pass


class Unreachable(DatastoreError):
    pass


class UnknownOutcome(DatastoreError):
    pass


class SqlError(DatastoreError):
    pass


class TransientSqlError(SqlError):
    pass


class Conflict(SqlError):
    pass


def lit(value) -> str:
    if value is None:
        return "NULL"
    s = value if isinstance(value, str) else str(value)
    if "\x00" in s:
        raise ValueError("NUL")
    while True:
        tag = "q" + secrets.token_hex(6)
        if ("$" + tag) not in s:
            return "$%s$%s$%s$" % (tag, s, tag)


def fake_sqltext():
    return types.SimpleNamespace(lit=lit)


class RecordingCli:
    """Fake DB exit: `run_script` / `query` both record what was sent; `plan` is the script -- each `run_script` takes one item:
    None = success; an exception instance = raise it; callable(stmts) = call it (may decide to raise based on content). `version` = what the schema_version query returns."""

    def __init__(self, *, version: Optional[int] = 1, plan: Optional[list] = None):
        self.version = version
        self.plan = list(plan or [])
        self.scripts: List[List[str]] = []
        self.queries: List[str] = []

    def run_script(self, statements, *, transactional: bool = True, timeout=None) -> str:
        stmts = list(statements)
        step = self.plan.pop(0) if self.plan else None
        if isinstance(step, BaseException):
            raise step
        if callable(step):
            step(stmts)
        self.scripts.append(stmts)
        return ""

    def query(self, statements_before, select_json_sql: str, *, transactional: bool = True, timeout=None):
        self.queries.append(select_json_sql)
        # PG's rule: a nonexistent table name **appearing** in a statement errors at parse time (CASE short-circuiting does not help; pitfall card pg-resolves-table-names-at-parse-time)
        if self.version is None and "FROM model_accounts.schema_version" in select_json_sql:
            raise SqlError('ERROR:  42P01: relation "model_accounts.schema_version" does not exist')
        if "to_regclass" in select_json_sql and "'has'" in select_json_sql:
            return [{"has": self.version is not None}]
        if "max(version)" in select_json_sql:
            return [{"v": self.version}]
        return []


def fake_pg_module(cli_factory: Optional[Callable] = None):
    ns = types.SimpleNamespace(DatastoreError=DatastoreError, Unreachable=Unreachable, UnknownOutcome=UnknownOutcome,
                               SqlError=SqlError, TransientSqlError=TransientSqlError, Conflict=Conflict)
    ns.PgCli = cli_factory or (lambda **kw: RecordingCli())
    return ns


def outbox_records(d: Optional[str] = None) -> List[dict]:
    """Records currently in this test's outbox (conftest pins `MODEL_ACCOUNTS_LEDGER_DIR` to this test's temp directory)."""
    d = d or os.environ["MODEL_ACCOUNTS_LEDGER_DIR"]
    p = os.path.join(d, "outbox.jsonl")
    if not os.path.exists(p):
        return []
    with open(p, encoding="utf-8") as fh:
        return [json.loads(ln) for ln in fh if ln.strip()]


class PsqlCli:
    """Real psql (local throwaway PG, unix socket). `env` provides PGHOST / PGPORT / PGUSER / PGDATABASE."""

    def __init__(self, psql: str, env: dict):
        self.psql = psql
        self.env = dict(env)

    def run_script(self, statements, *, transactional: bool = True, timeout=None) -> str:
        body = "\n".join(statements)
        text = ("BEGIN;\n%s\nCOMMIT;\n" % body) if transactional else body + "\n"
        text = "\\set VERBOSITY verbose\n" + text      # error lines carry SQLSTATE (`ERROR:  23514: …`), same setting as dev-harness PgCli
        p = subprocess.run([self.psql, "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1", "-f", "-"], input=text,
                           capture_output=True, text=True, env=self.env, timeout=60)
        if p.returncode == 2:
            raise Unreachable(p.stderr[-500:])
        if p.returncode != 0:
            raise SqlError(p.stderr[-800:])
        return p.stdout

    def query(self, statements_before, select_json_sql: str, *, transactional: bool = True, timeout=None):
        tag = "r" + secrets.token_hex(6)
        stmts = list(statements_before) + [
            "SELECT %s;" % lit(tag + "|B"), select_json_sql.strip().rstrip(";") + ";", "SELECT %s;" % lit(tag + "|E")]
        out = self.run_script(stmts, transactional=transactional).splitlines()
        b, e = out.index(tag + "|B"), out.index(tag + "|E")
        return [json.loads(ln) for ln in out[b + 1:e] if ln.strip()]
