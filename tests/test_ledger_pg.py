# -*- coding: utf-8 -*-
"""**Real SQL** for the NAS ledger (local throwaway PG, `tests/pgtmp.py`): admin.sql + db init privileges, merge rules, arrival-order independence, flush end to end.

Runs only with env `MODEL_ACCOUNTS_PG_TESTS=1` and local initdb / pg_ctl / psql (otherwise skipped); spec `docs/design/ledger.md` §5 / §8.
Each case names "which production change turns it red" (Break: ...). All times are hand-written fixed epochs (year 2030, always in the future); expected values written by hand.
"""
from __future__ import annotations

import itertools
import os
import sys

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(_REPO, "src"), os.path.join(_REPO, "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import fakehost  # noqa: E402
import ledgerkit  # noqa: E402
import pgtmp  # noqa: E402
from model_accounts import ledger as L  # noqa: E402
from model_accounts import ledgerdb as D  # noqa: E402

pytestmark = pytest.mark.skipif(not pgtmp.enabled(), reason="real PG tests: set MODEL_ACCOUNTS_PG_TESTS=1 and have initdb/pg_ctl/psql locally")

ADMIN_SQL = os.path.join(_REPO, "deploy", "ledger", "admin.sql")
T0 = 1_900_000_000.0          # 2030-03-17, always in the future
A = "claude:claude_all"


@pytest.fixture(scope="module")
def pg(tmp_path_factory):
    try:
        inst = pgtmp.make(str(tmp_path_factory.mktemp("pg")))
    except LookupError as e:
        pytest.skip(str(e))
    yield inst
    inst.stop()


def _fresh(pg) -> ledgerkit.PsqlCli:
    """Clean ledger: admin drops the schema -> admin runs admin.sql -> harness_token runs db init."""
    pg.psql_as("postgres", pg.db, "DROP SCHEMA IF EXISTS model_accounts CASCADE;")
    with open(ADMIN_SQL, encoding="utf-8") as fh:
        pg.psql_as("postgres", pg.db, fh.read())
    cli = ledgerkit.PsqlCli(pg.bins["psql"], pg.env("harness_token"))
    cli.run_script(D.init_sql(machine="pgtest"))
    return cli


@pytest.fixture
def cli(pg, monkeypatch):
    fakehost.provide(monkeypatch, pgcli=ledgerkit.fake_pg_module(), sqltext=ledgerkit.fake_sqltext())
    return _fresh(pg)


_uid = itertools.count(1)


def _full(rec: dict) -> dict:
    return dict(rec, uid="u%06d" % next(_uid), project="pgtest", host="h1")


def _lim(at, until, *, state=L.ST_RATE_LIMITED, fp="", scope="all", account=A):
    return _full(L.limit_rec(account, state=state, at=at, until=until, until_source="header" if until else "",
                             fp=fp, scope=scope, caller="test"))


def _clr(at, *, account=A, scopes=("all",)):
    return _full(L.clear_rec(account, at=at, evidence="probe", scopes=scopes, caller="test"))


def _apply(cli, *recs):
    for r in recs:
        cli.run_script(D.statements(r))


def _row(cli, account=A, scope="all") -> dict:
    rows = cli.query([], "SELECT json_build_object('state', state, 'until', extract(epoch FROM until_at), "
                         "'seen', extract(epoch FROM observed_at), 'cleared', extract(epoch FROM cleared_at), "
                         "'fp', fingerprint, 'n', live_obs) FROM model_accounts.limit_state "
                         "WHERE account = '%s' AND scope = '%s'" % (account, scope))
    return rows[0] if rows else {}


# Break: admin.sql does not give the schema to harness_token / does not revoke PUBLIC / does not grant harness_ro USAGE, or db init forgets to grant harness_ro read on the board tables,
# or grants usage / event too -- at rollout db init cannot create tables, the board cannot read, a daily role reads what it should not.
def test_admin_sql_and_db_init_give_the_right_roles_the_right_tables(pg, cli):
    st = D.db_status(cli)
    assert D.db_status_problems(st) == []
    assert st["schema_owner"] == "harness_token" and st["version"] == L.SCHEMA_VERSION
    ok = pg.psql_as("harness_ro", pg.db, "SELECT count(*) FROM model_accounts.limit_state;", check=False)
    assert ok.returncode == 0, ok.stderr
    for table in ("usage", "event", "limit_obs"):
        no = pg.psql_as("harness_ro", pg.db, "SELECT count(*) FROM model_accounts.%s;" % table, check=False)
        assert no.returncode != 0 and "permission denied" in no.stderr
    rw = pg.psql_as("harness_rw", pg.db, "SELECT count(*) FROM model_accounts.limit_state;", check=False)
    assert rw.returncode != 0 and "permission denied" in rw.stderr
    # idempotent: both the admin SQL and table creation can be re-run
    with open(ADMIN_SQL, encoding="utf-8") as fh:
        pg.psql_as("postgres", pg.db, fh.read())
    cli.run_script(D.init_sql(machine="pgtest"))
    assert D.db_status_problems(D.db_status(cli)) == []


# Break: "until" shortened by a newer message with an earlier time / an unknown until (infinitely late) overwritten by a concrete time.
def test_the_latest_until_wins_and_unknown_means_indefinite(cli):
    _apply(cli, _lim(T0, T0 + 3600))
    _apply(cli, _lim(T0 + 60, T0 + 1800))
    r = _row(cli)
    assert (r["state"], r["until"], r["seen"]) == ("rate_limited", T0 + 3600, T0 + 60)
    _apply(cli, _lim(T0 + 30, T0 + 7200))
    assert _row(cli)["until"] == T0 + 7200
    _apply(cli, _lim(T0 + 90, None, state=L.ST_AUTH_FAILED))
    r = _row(cli)
    assert (r["state"], r["until"]) == ("auth_failed", None)
    _apply(cli, _lim(T0 + 120, T0 + 99999))
    assert _row(cli)["until"] is None


# Break: the rule "clear only on positive evidence newer than the last sighting" lost -- a late old limit re-blocks an account just cleared; or a new limit period cannot get in.
def test_clear_only_beats_older_observations(cli):
    _apply(cli, _lim(T0, T0 + 3600), _clr(T0 + 10))
    r = _row(cli)
    assert (r["state"], r["cleared"], r["n"]) == ("none", T0 + 10, 0)
    _apply(cli, _lim(T0 + 5, T0 + 7200))                      # older than the clear: does not block
    assert _row(cli)["state"] == "none"
    _apply(cli, _lim(T0 + 20, T0 + 1800))                     # a new period
    r = _row(cli)
    assert (r["state"], r["until"], r["cleared"]) == ("rate_limited", T0 + 1800, T0 + 10)
    _apply(cli, _clr(T0 + 5))                                 # an older clear: no change
    assert _row(cli)["state"] == "rate_limited"


# Break: merging changed back to "merge one row in place" (worked counterexample: two limits merged first, the clear arrives later -> in order +1800, reversed +7200) / result depends on flush order across machines.
def test_result_does_not_depend_on_arrival_order(pg, cli):
    recs = [_lim(T0, T0 + 3600), _clr(T0 + 10), _lim(T0 + 5, T0 + 7200), _lim(T0 + 20, T0 + 1800),
            _lim(T0 + 15, None, fp="aaaa1111"), _lim(T0 + 25, T0 + 900, fp="bbbb2222")]
    seen = set()
    for order in (recs, list(reversed(recs)), recs[2:] + recs[:2], [recs[i] for i in (3, 0, 5, 1, 4, 2)]):
        c = _fresh(pg)
        _apply(c, *order)
        r = _row(c)
        seen.add((r["state"], r["until"], r["seen"], r["cleared"], r["fp"], r["n"]))
    # after the clear (+10): +20 no fingerprint until +1800, +15 fingerprint aaaa until unknown, +25 fingerprint bbbb until +900 -> only the newest fingerprint bbbb (and no-fingerprint) count -> latest +1800
    assert seen == {("rate_limited", T0 + 1800, T0 + 25, T0 + 10, "bbbb2222", 2)}


# Break: after a credential change (new fingerprint) the auth failure on the old token still blocks the new token (Gideon's approach: a change voids it automatically).
def test_a_new_credential_voids_the_old_ones_state(cli):
    _apply(cli, _lim(T0, None, state=L.ST_AUTH_FAILED, fp="aaaa1111"))
    assert _row(cli)["state"] == "auth_failed"
    _apply(cli, _lim(T0 + 60, T0 + 600, fp="bbbb2222"))
    r = _row(cli)
    assert (r["state"], r["until"], r["fp"]) == ("rate_limited", T0 + 600, "bbbb2222")


# Break: scopes bleed into each other (agy not logged in on one machine blocks the whole account / clearing this machine's cell clears the whole account).
def test_scopes_are_independent(cli):
    _apply(cli, _lim(T0, None, state=L.ST_NOT_LOGGED_IN, scope="host:rusty", account=L.AGY_ACCOUNT),
           _lim(T0, T0 + 3600, state=L.ST_EXHAUSTED, account=L.AGY_ACCOUNT),
           _clr(T0 + 10, account=L.AGY_ACCOUNT, scopes=("host:rusty",)))
    assert _row(cli, L.AGY_ACCOUNT, "host:rusty")["state"] == "none"
    assert _row(cli, L.AGY_ACCOUNT, "all")["state"] == "quota_exhausted"


# Break: older readings overwrite newer ones; usage / event replays recorded twice (resending after a flush timeout is routine).
def test_quota_keeps_the_newest_and_uid_rows_are_recorded_once(cli):
    q1 = _full(L.quota_rec(A, window="7d", source="C2", at=T0 + 60, used_pct=42.0, caller="t"))
    q0 = _full(L.quota_rec(A, window="7d", source="C2", at=T0, used_pct=10.0, caller="t"))
    u = _full(L.usage_rec("claude-api:claude", uid="api-1", at=T0, caller="t", doc={"tokens": 5}))
    e = _full(L.event_rec("auth_alert.sent", at=T0, caller="t", detail={"key": "k"}))
    _apply(cli, q1, q0, u, u, e, e)
    rows = cli.query([], "SELECT json_build_object('p', used_pct) FROM model_accounts.quota_reading")
    assert rows == [{"p": 42.0}]
    n = cli.query([], "SELECT json_build_object('u', (SELECT count(*) FROM model_accounts.usage), "
                      "'e', (SELECT count(*) FROM model_accounts.event))")
    assert n == [{"u": 1, "e": 1}]


# Break: flush broken end to end (outbox records do not reach the DB / not deleted after sending / records dropped as bad while the ledger does not exist).
def test_flush_end_to_end_and_not_initialized_keeps_everything(pg, cli, monkeypatch, tmp_path):
    d = str(tmp_path / "q")
    monkeypatch.setenv(L.ENV_DIR, d)
    assert L.record([L.limit_rec(A, state=L.ST_RATE_LIMITED, at=T0, until=T0 + 600, until_source="banner",
                                 caller="t")]) == 1
    pg.psql_as("postgres", pg.db, "DROP SCHEMA model_accounts CASCADE;")
    res = D.flush(cli, d=d)
    assert (res["ok"], res["kind"], res["left"], res["sent"]) == (False, D.NOT_INITIALIZED, 1, 0)
    c2 = _fresh(pg)
    res = D.flush(c2, d=d)
    assert (res["ok"], res["sent"], res["left"], res["rejected"]) == (True, 1, 0, 0)
    assert _row(c2)["until"] == T0 + 600
    assert not os.path.exists(os.path.join(d, L.INFLIGHT))
    shown = D.show(c2, account=A)
    assert [r["active"] for r in shown["limits"]] == [True]


# Break: flush does not recognize the SQLSTATE from the DB -- a real data error (CHECK violation 23514) not picked out individually and blocking the whole batch, or a DB-level error (missing table 42P01)
# treated as bad records, moving good records into rejected (found in review).
def test_flush_rejects_only_data_errors_on_a_real_database(pg, cli, monkeypatch, tmp_path):
    d = str(tmp_path / "q")
    monkeypatch.setenv(L.ENV_DIR, d)
    good = L.quota_rec(A, window="7d", source="C2", at=T0, used_pct=5.0, caller="t")
    bad = dict(good, used_pct=None, null_reason="", window="5h")          # bypass the constructor: violates the table CHECK
    L.append([L.encode(good), L.encode(bad)], d=d)
    res = D.flush(cli, d=d)
    assert (res["sent"], res["rejected"], res["left"], res["kind"]) == (1, 1, 0, "rejected")
    pg.psql_as("harness_token", pg.db, "DROP TABLE model_accounts.limit_obs CASCADE;")
    L.record([_lim(T0, T0 + 60)])
    res = D.flush(cli, d=d)
    assert (res["sent"], res["rejected"], res["left"], res["kind"]) == (0, 0, 1, "sql")
