# -*- coding: utf-8 -*-
"""Ledger schema v2 (step 3): the `credit` / `collector` record kinds, their SQL, what flush does while the DB is still v1, `credit set` end to end
(`ledger.py` / `ledgerdb.py` / `poolcli.py`; spec `docs/design/ledger.md` §4, `docs/design/legs.md` §7). Fake DB exit.
Expected values written by hand. Each case names "which production change turns it red" (Break: ...).
"""
from __future__ import annotations

import json
import os
import sys

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(_REPO, "src"), os.path.join(_REPO, "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import fakehost  # noqa: E402
import ledgerkit  # noqa: E402
from model_accounts import cli  # noqa: E402
from model_accounts import credit as C  # noqa: E402
from model_accounts import ledger as L  # noqa: E402
from model_accounts import ledgerdb as D  # noqa: E402

T0 = 1_900_000_000.0
SECRET = "sk-proj-" + "Ab3" * 12


@pytest.fixture(autouse=True)
def _pg_slots(monkeypatch):
    fakehost.provide(monkeypatch, pgcli=ledgerkit.fake_pg_module(), sqltext=ledgerkit.fake_sqltext())


def _credit(**kw):
    base = dict(lot="gift-20300320", kind="gift", source="manual", at=T0, caller="t", amount=100.0, balance=40.0,
                expires_at=T0 + 3 * 86400)
    base.update(kw)
    return L.credit_rec("codex-api:codex_a", **base)


# Break: credit records accept a kind outside the vocabulary / negative balance / a cycle day after the 28th (not every month has it) / a key in the note not redacted.
def test_credit_record_is_validated_and_scrubbed():
    r = _credit(note="console said key " + SECRET)
    assert (r["kind"], r["credit_kind"], r["status"], r["currency"]) == ("credit", "gift", "active", "USD")
    assert SECRET not in L.encode(r)
    for bad in (dict(kind="free"), dict(balance=-1.0), dict(cycle_day=30), dict(source="guess"), dict(lot="a b"),
                dict(currency="usd")):
        with pytest.raises(ValueError):
            _credit(**bad)
    assert _credit(currency="credits", kind="gift")["currency"] == "credits"


# Break: a failed collector without the raw error (HA would only see "down", not why) / name not `<machine>:<what>`.
def test_collector_record_requires_an_error_when_not_ok():
    r = L.collector_rec("server:codex-read", at=T0, ok=True, caller="t")
    assert (r["kind"], r["ok"], r["error"]) == ("collector", True, "")
    with pytest.raises(ValueError):
        L.collector_rec("server:codex-read", at=T0, ok=False, caller="t")
    with pytest.raises(ValueError):
        L.collector_rec("codex-read", at=T0, ok=True, caller="t")


# Break: an older report of the same credit arriving later overwrites a newer one (result depends on flush order) / the collector's "last success" wiped by one failure.
def test_credit_and_collector_sql_are_order_independent():
    (sql,) = D.statements(dict(_credit(), uid="u1", project="p", host="h"))
    assert "ON CONFLICT (account, lot) DO UPDATE" in sql and "WHERE EXCLUDED.reported_at > t.reported_at" in sql
    (sql,) = D.statements(dict(L.collector_rec("server:agy-usage", at=T0, ok=False, error="exit 2", caller="t"),
                               uid="u2", host="h", project="p"))
    assert "last_ok_at = GREATEST(t.last_ok_at, EXCLUDED.last_ok_at)" in sql
    assert "ok = CASE WHEN EXCLUDED.last_run_at > t.last_run_at THEN EXCLUDED.ok ELSE t.ok END" in sql
    assert sql.count("NULL") == 1 and "false, " in sql              # failed: the only NULL is the last_ok_at cell
    (ok_sql,) = D.statements(dict(L.collector_rec("server:agy-usage", at=T0, ok=True, caller="t"), uid="u3"))
    assert "NULL" not in ok_sql and "true, " in ok_sql


# Break: sending credit records while the DB is still v1 (42P01 -> the whole batch stuck forever) / dropping them as bad records / v1 records held back too /
# the held records not returned to the queue after the DB upgrade.
def test_flush_holds_v2_records_on_a_v1_ledger_but_not_v1_records():
    L.record([_credit(), L.limit_rec("claude:claude", state=L.ST_RATE_LIMITED, at=T0 + 1, caller="t")])
    cli1 = ledgerkit.RecordingCli(version=1)
    res = D.flush(cli1)
    assert (res["ok"], res["kind"], res["sent"], res["rejected"], res["held"], res["left"]) == (
        False, D.SCHEMA_OUTDATED, 1, 0, 1, 1)
    assert "db init --execute" in res["error"]
    sent = "\n".join(s for script in cli1.scripts for s in script)
    assert "model_accounts.limit_obs" in sent and "model_accounts.credit " not in sent
    assert L.status()["held"]["records"] == 1
    res = D.flush(ledgerkit.RecordingCli(version=1))                      # DB still old: held records untouched, not reported as sent twice
    assert (res["held"] if "held" in res else 0, res["left"]) == (0, 1)
    cli2 = ledgerkit.RecordingCli(version=2)
    res = D.flush(cli2)
    assert (res["ok"], res["released"], res["sent"], res["left"]) == (True, 1, 1, 0)
    assert any("model_accounts.credit " in s for script in cli2.scripts for s in script)
    assert L.status()["held"]["records"] == 0


# Break: `credit set` not sent to the NAS immediately / local mirror not refreshed (picking would only see it after the next flush) / rc 0 when it cannot be sent.
def test_credit_set_sends_now_and_refreshes_the_mirror(monkeypatch, capsys):
    shared = ledgerkit.RecordingCli(version=2)
    fakehost.provide(monkeypatch, pgcli=ledgerkit.fake_pg_module(lambda **kw: shared))
    rc = cli.main(["credit", "set", "codex-api:codex_a", "--balance", "37.5", "--kind", "gift", "--amount", "50",
                   "--expires", "2030-03-20"])
    assert rc == 0, capsys.readouterr().err
    sent = [s for script in shared.scripts for s in script if "model_accounts.credit" in s]
    assert len(sent) == 1 and "gift-20300320" in sent[0]
    assert "37.5" in capsys.readouterr().out
    mirror = json.load(open(C.mirror_path(), encoding="utf-8"))
    assert mirror["version"] == 1 and mirror["lots"] == []          # the fake DB reads back empty: the mirror is still refreshed (with this run's time)
    down = ledgerkit.RecordingCli(version=2, plan=[ledgerkit.Unreachable("ssh: timed out")])
    fakehost.provide(monkeypatch, pgcli=ledgerkit.fake_pg_module(lambda **kw: down))
    rc = cli.main(["credit", "set", "codex-api:codex_a", "--balance", "1", "--kind", "purchased"])
    assert rc == 1 and "the next flush will resend" in capsys.readouterr().err
    assert any(r["kind"] == "credit" for r in L.parse_lines(L.read_lines(os.path.join(os.environ[L.ENV_DIR],
                                                                                         L.INFLIGHT)))[0])
    assert cli.main(["credit", "set", "nope:x", "--balance", "1", "--kind", "gift"]) == 2


# Break: while another flush is sending (busy, which also counts as ok) `credit set` reports "sent to the NAS" although these records are still local.
def test_credit_set_does_not_claim_success_while_another_flush_holds_the_lock(monkeypatch, capsys):
    shared = ledgerkit.RecordingCli(version=2)
    fakehost.provide(monkeypatch, pgcli=ledgerkit.fake_pg_module(lambda **kw: shared))
    monkeypatch.setattr(D, "_flush_lock", lambda d: None)                 # someone else holds the flush lock
    rc = cli.main(["credit", "set", "codex-api:codex_a", "--balance", "5", "--kind", "gift"])
    assert rc == 1 and "not yet sent to the NAS" in capsys.readouterr().err
    assert [r["kind"] for r in ledgerkit.outbox_records()] == ["credit"]


# Break: `credit list --json` outputs `Infinity` (not valid JSON; the exporter crashes reading it).
def test_credit_list_json_is_valid(monkeypatch, capsys):
    shared = ledgerkit.RecordingCli(version=2)
    fakehost.provide(monkeypatch, pgcli=ledgerkit.fake_pg_module(lambda **kw: shared))
    assert cli.main(["credit", "list", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert [k["account"] for k in doc["keys"]] == ["claude-api:claude", "codex-api:codex_a", "agy-api:gemini"]
    assert all("sort" not in k for k in doc["keys"])

