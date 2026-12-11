# -*- coding: utf-8 -*-
"""`model-accounts ledger …` (`ledgercli.py`; spec `docs/design/ledger.md` §7): exit-code semantics, DB access through the host, the commands that do not connect.

Each case names "which production change turns it red" (Break: ...). The DB exit is fake (`ledgerkit.RecordingCli`); expected values written by hand.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(_REPO, "src"), os.path.join(_REPO, "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import fakehost  # noqa: E402
import ledgerkit  # noqa: E402
from model_accounts import cli  # noqa: E402
from model_accounts import ledger as L  # noqa: E402
from model_accounts import ledgercli as LC  # noqa: E402

T0 = 1_900_000_000.0


def _queue(n):
    L.record([L.limit_rec("codex:codex", state=L.ST_RATE_LIMITED, at=T0 + i, caller="t") for i in range(n)])


def _host(monkeypatch, cli_obj, *, roaming=False):
    fakehost.provide(monkeypatch, pgcli=ledgerkit.fake_pg_module(lambda **kw: cli_obj),
                     sqltext=ledgerkit.fake_sqltext(), unreachable_is_failure=lambda: not roaming)


# Break: exit-code semantics changed -- an always-on machine unable to reach the NAS returns 0 (the scheduled job thinks it was sent) / a MacBook away from home returns 1 (false alarms every day) /
# ledger not created or records rejected returns 0.
def test_flush_rc_table():
    rc = LC.flush_rc
    assert rc({"ok": True}, unreachable_ok=False) == 0
    assert rc({"ok": False, "kind": "unreachable"}, unreachable_ok=True) == 0
    assert rc({"ok": False, "kind": "unreachable"}, unreachable_ok=False) == 1
    assert rc({"ok": False, "kind": "unknown_outcome"}, unreachable_ok=True) == 0
    assert rc({"ok": False, "kind": "not_initialized"}, unreachable_ok=True) == 1
    assert rc({"ok": False, "kind": "rejected", "rejected": 1}, unreachable_ok=True) == 1
    assert rc({"ok": False, "kind": "unreachable", "rejected": 2}, unreachable_ok=True) == 1


# Break: flush does not use the host-injected DB exit / still rc 1 when the host says "this machine being unreachable is not a failure".
def test_flush_through_the_host_and_roaming_machines(monkeypatch, capsys):
    _queue(2)
    _host(monkeypatch, ledgerkit.RecordingCli())
    assert cli.main(["ledger", "flush", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["sent"] == 2
    _queue(1)
    _host(monkeypatch, ledgerkit.RecordingCli(plan=[ledgerkit.Unreachable("no route")]), roaming=True)
    assert cli.main(["ledger", "flush"]) == 0
    _host(monkeypatch, ledgerkit.RecordingCli(plan=[ledgerkit.Unreachable("no route")]), roaming=False)
    assert cli.main(["ledger", "flush"]) == 1
    _host(monkeypatch, ledgerkit.RecordingCli(version=None), roaming=True)
    assert cli.main(["ledger", "flush"]) == 1
    capsys.readouterr()


# Break: without a host (no pgcli injected) flush dumps a stack trace / returns 0; and commands that do not connect, like status, are blocked by the host too.
def test_without_a_host_db_commands_fail_loudly_and_status_still_works(monkeypatch, capsys):
    _queue(1)
    assert cli.main(["ledger", "flush"]) == 1
    assert "host_missing" in capsys.readouterr().out
    assert cli.main(["ledger", "status", "--json"]) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["inflight"]["records"] + st["outbox"]["records"] == 1


# Break: db init without --execute really creates tables (it should only print); status returns 0 with rejected records.
def test_db_init_dry_run_prints_sql_only(monkeypatch, capsys):
    rec = ledgerkit.RecordingCli()
    _host(monkeypatch, rec)
    assert cli.main(["ledger", "db", "init"]) == 0
    assert "CREATE TABLE IF NOT EXISTS model_accounts.limit_state" in capsys.readouterr().out
    assert rec.scripts == []


def test_status_rc_flags_rejected_records(monkeypatch, capsys):
    """Break: records rejected by the DB / rejected holding only unparseable lines / with --json, `ledger status` still returns 0 (iron rule 7: must speak up)."""
    os.makedirs(L.outbox_dir(), exist_ok=True)
    rej = os.path.join(L.outbox_dir(), L.REJECTED)
    with open(rej, "w", encoding="utf-8") as fh:
        fh.write(L.encode(L.limit_rec("codex:codex", state=L.ST_RATE_LIMITED, at=T0, caller="t")))
    assert cli.main(["ledger", "status"]) == 1
    assert "rejected" in capsys.readouterr().out
    assert cli.main(["ledger", "status", "--json"]) == 1
    with open(rej, "w", encoding="utf-8") as fh:
        fh.write("half-line\n")
    assert cli.main(["ledger", "status", "--json"]) == 1
    capsys.readouterr()


def test_hostless_status_says_what_to_do_instead_of_a_traceback(monkeypatch, capsys):
    """Break: with no host root and no queue directory set, `ledger status` dumps a HostRootUnset stack trace (exactly the situation of this repo's bin/model-accounts)."""
    from model_accounts import host
    monkeypatch.delenv(L.ENV_DIR, raising=False)
    monkeypatch.setattr(host, "_loaders", {})
    assert cli.main(["ledger", "status"]) == 1
    assert "MODEL_ACCOUNTS_LEDGER_DIR" in capsys.readouterr().err


def test_migrate_execute_fails_loudly_when_a_source_could_not_be_read(monkeypatch, capsys):
    """Break: migrate-local --execute with a source not read still returns rc 0 silently (legacy state from that source quietly not collected)."""
    from model_accounts import ledgermigrate as MG
    _host(monkeypatch, ledgerkit.RecordingCli())
    monkeypatch.setattr(MG, "SOURCES", (("agy", lambda now: (_ for _ in ()).throw(RuntimeError("boom"))),))
    assert cli.main(["ledger", "migrate-local", "--execute"]) == 1
    assert "agy" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["ledger"], ["ledger", "db"]])
def test_ledger_without_a_subcommand_is_a_usage_error(argv, capsys):
    """Break: `ledger` / `ledger db` without a subcommand return rc 0 (the caller thinks it worked)."""
    assert cli.main(argv) == 2
    assert "usage" in capsys.readouterr().err.lower()


def test_bin_wrapper_runs_ledger_status_from_the_checkout(tmp_path):
    """Break: `bin/model-accounts ledger status` cannot run from a checkout (without a host it should still show the local queue)."""
    env = dict(os.environ, MODEL_ACCOUNTS_LEDGER_DIR=str(tmp_path / "q"))
    p = subprocess.run([sys.executable, os.path.join(_REPO, "bin", "model-accounts"), "ledger", "status", "--json"],
                       capture_output=True, text=True, timeout=60, env=env, stdin=subprocess.DEVNULL)
    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout)["outbox"]["records"] == 0
