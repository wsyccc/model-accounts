# -*- coding: utf-8 -*-
"""The ledger's DDL and write statements (`ledgerdb`) -- the shapes that can be locked without a DB (real SQL semantics are locked in `tests/test_ledger_pg.py`, which needs PG).

Each case names "which production change turns it red" (Break: ...). Expected values written by hand.
"""
from __future__ import annotations

import os
import sys

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(_REPO, "src"), os.path.join(_REPO, "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import fakehost  # noqa: E402
import ledgerkit  # noqa: E402
from model_accounts import ledger as L  # noqa: E402
from model_accounts import ledgerdb as D  # noqa: E402

T0 = 1_900_000_000.0


@pytest.fixture(autouse=True)
def _pg_slots(monkeypatch):
    fakehost.provide(monkeypatch, pgcli=ledgerkit.fake_pg_module(), sqltext=ledgerkit.fake_sqltext())


# Break: DDL not idempotent (re-running db init errors / deletes data), a table missing, tables the board reads not granted to harness_ro, too much granted (usage / event / observation log).
def test_init_sql_is_idempotent_and_grants_only_the_board_tables():
    sql = D.init_sql(machine="m")
    creates = [s for s in sql if s.startswith("CREATE TABLE")]
    assert len(creates) == 8 and all("IF NOT EXISTS" in s for s in creates)
    assert not any(s.lstrip().upper().startswith(("DROP", "TRUNCATE", "DELETE", "ALTER")) for s in sql)
    (grant,) = [s for s in sql if "GRANT SELECT" in s]
    for t in ("model_accounts.limit_state", "model_accounts.quota_reading", "model_accounts.credit",
              "model_accounts.collector"):
        assert t in grant
    for t in ("model_accounts.usage", "model_accounts.event", "model_accounts.limit_obs"):
        assert t not in grant
    versions = [s for s in sql if s.startswith("INSERT INTO model_accounts.schema_version")]
    assert len(versions) == 2 and all("ON CONFLICT (version) DO NOTHING" in s for s in versions)
    assert "VALUES (1," in versions[0] and "VALUES (2," in versions[1]


# Break: limit / clear no longer "lock the key -> append observation -> prune -> recompute" (no lock = two machines flushing at once overwrite each other;
# no recompute = the board row never moves); uids colliding for a clear with several scopes (the second scope swallowed by ON CONFLICT).
def test_limit_and_clear_statements_lock_append_prune_recompute_per_scope():
    lim = dict(L.limit_rec("claude:claude", state=L.ST_RATE_LIMITED, at=T0, caller="t"), uid="u1")
    sql = D.statements(lim)
    assert [s.split()[0] for s in sql] == ["SELECT", "INSERT", "DELETE", "WITH"]
    assert "pg_advisory_xact_lock" in sql[0] and "ON CONFLICT (uid) DO NOTHING" in sql[1]
    clr = dict(L.clear_rec("agy:google", at=T0, evidence="catalog", scopes=("host:a", "host:b"), caller="t"), uid="c1")
    sql = D.statements(clr)
    assert len(sql) == 8
    assert "c1:host:a" in sql[1] and "c1:host:b" in sql[5]


# Break: readings changed to "later arrival overwrites earlier" (old readings wipe out new ones); usage / event replays recorded twice.
def test_quota_takes_the_newest_and_uid_rows_insert_once():
    q = D.statements(dict(L.quota_rec("codex:codex", window="5h", source="X1", at=T0, used_pct=3.0, caller="t"), uid="q"))
    assert q[0].rstrip().endswith("WHERE EXCLUDED.captured_at > t.captured_at;")
    u = D.statements(dict(L.usage_rec("claude-api:claude", uid="x", at=T0, caller="t", doc={}), uid="x"))
    e = D.statements(dict(L.event_rec("auth_alert.sent", at=T0, caller="t"), uid="e"))
    assert "ON CONFLICT (uid) DO NOTHING" in u[0] and "ON CONFLICT DO NOTHING" in e[0]
    with pytest.raises(ValueError):
        D.statements({"kind": "mystery", "uid": "z"})


# Break: db status rules judge "not created / missing tables / wrong privileges" as fine (only discovered after rollout when the board cannot read / a daily role reads what it should not).
def test_db_status_problems():
    good = {"schema_owner": "harness_token", "version": 2, "ro_usage": True, "tables": {t: True for t in D.TABLES},
            "ro_select": {t: t in D.RO_TABLES for t in D.TABLES}}
    assert D.db_status_problems(good) == []
    assert D.db_status_problems(dict(good, version=1)) == [
        "ledger is schema v1, this release needs v2 -- re-run `model-accounts ledger db init --execute` (adds tables only, idempotent)"]
    assert "admin.sql" in D.db_status_problems(dict(good, schema_owner=None))[0]
    assert len(D.db_status_problems(dict(good, tables=dict(good["tables"], **{D.T_OBS: False})))) == 1
    leaky = dict(good, ro_select=dict(good["ro_select"], **{D.T_USAGE: True}))
    assert D.db_status_problems(leaky) == ["harness_ro can read model_accounts.usage (should not be granted)"]
    assert D.db_status_problems(dict(good, ro_usage=False)) == ["harness_ro lacks USAGE on schema model_accounts -- re-run deploy/ledger/admin.sql"]
    assert D.db_status_problems(dict(good, ro_usage=None)) == ["role harness_ro does not exist (the board cannot read the ledger)"]
