# -*- coding: utf-8 -*-
"""The ledger's local outbox and flush (`ledger.py` / `ledgerdb.flush`; spec `docs/design/ledger.md` §6). Fake DB exit; connects to no database.

Each case names "which production change turns it red" (Break: ...). Expected values written by hand.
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
from model_accounts import ledger as L  # noqa: E402
from model_accounts import ledgerdb as D  # noqa: E402

T0 = 1_900_000_000.0
SECRET = "sk-ant-api03-" + "-".join(["Sx9_" * 7] * 4)     # 28 chars per segment: only the `sk-` rule recognizes it (the long-run rule does not)


@pytest.fixture(autouse=True)
def _pg_slots(monkeypatch):
    fakehost.provide(monkeypatch, pgcli=ledgerkit.fake_pg_module(), sqltext=ledgerkit.fake_sqltext())


def _lim(i, **kw):
    return L.limit_rec("claude:claude", state=L.ST_RATE_LIMITED, at=T0 + i, until=T0 + 3600, until_source="banner",
                       caller="t", **kw)


def _dir():
    return os.environ[L.ENV_DIR]


def _lines(name):
    return L.read_lines(os.path.join(_dir(), name))


# ───────────────────────── record constructors ─────────────────────────
# Break: vocabulary / shape checks loosened (state values written to the ledger diverge per machine and the read flip cannot recognize them), unreadable quota without a reason (would be read as 0).
def test_builders_refuse_values_outside_the_vocabulary():
    bad = [lambda: L.limit_rec("claude:claude", state="limited", at=T0, caller="t"),
           lambda: L.limit_rec("claude:claude", state=L.ST_RATE_LIMITED, at=T0, until=T0 + 1, caller="t"),
           lambda: L.limit_rec("claude", state=L.ST_RATE_LIMITED, at=T0, caller="t"),
           lambda: L.limit_rec("claude:claude", state=L.ST_RATE_LIMITED, at=0, caller="t"),
           lambda: L.limit_rec("claude:claude", state=L.ST_RATE_LIMITED, at=T0, caller=""),
           lambda: L.clear_rec("claude:claude", at=T0, evidence="vibes", caller="t"),
           lambda: L.quota_rec("claude:claude", window="7d", source="C2", at=T0, used_pct=None, caller="t"),
           lambda: L.quota_rec("claude:claude", window="7d", source="C9", at=T0, used_pct=1.0, caller="t")]
    for make in bad:
        with pytest.raises(ValueError):
            make()


# Break: the fingerprint column accepts a raw credential (only a hex prefix of a sha256 is accepted, cut to 8 chars).
def test_fingerprint_column_only_takes_a_hex_digest():
    assert L.fp8("ABCDEF0123456789") == "abcdef01"
    with pytest.raises(ValueError):
        L.fp8(SECRET)


# Break: redaction misses a credential shape / redacts only note and not raw / detail (iron rule 9).
def test_every_string_value_is_scrubbed_before_it_hits_disk():
    jwt = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJl"
    recs = [_lim(0, note="banner said " + SECRET),
            L.quota_rec("codex:codex", window="5h", source="X1", at=T0, used_pct=1.0, caller="t",
                        raw={"echo": "Bearer " + "t" * 30, "nested": [jwt]}),
            L.event_rec("auth_alert.sent", at=T0, caller="t", detail={"title": "key AIza" + "k" * 35})]
    assert L.record(recs) == 3
    blob = "\n".join(_lines(L.OUTBOX))
    for s in (SECRET, jwt, "t" * 30, "AIza" + "k" * 35):
        assert s not in blob
    assert blob.count(L.SCRUBBED) == 4


# ───────────────────────── persistence ─────────────────────────
# Break: recording raises on the hot path / floods stderr every time (rule 1: say it once).
def test_record_never_raises_and_warns_once(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(L, "_warned", set())          # "say it once" is tracked per process: do not inherit earlier cases in the same worker
    f = tmp_path / "file"
    f.write_text("x")
    monkeypatch.setenv(L.ENV_DIR, str(f / "sub"))
    assert L.record([_lim(0)]) == 0
    assert L.record([_lim(1)]) == 0
    assert L.shadow(lambda: [L.limit_rec("bad", state="x", at=T0, caller="t")]) == 0
    err = capsys.readouterr().err
    assert err.count("ledger shadow write not persisted") == 2          # one persistence failure + one construction failure (once per reason)


# Break: still appending when the queue is full (unbounded) / status does not report full.
def test_a_full_outbox_stops_growing_and_says_so(monkeypatch):
    monkeypatch.setattr(L, "OUTBOX_MAX_BYTES", 3000)
    n = sum(L.record([_lim(i)]) for i in range(10))
    assert 0 < n < 10
    st = L.status()
    assert st["full"] is True and st["outbox"]["records"] == n
    D.flush(ledgerkit.RecordingCli())                     # sent away = no longer full
    assert L.status()["full"] is False and L.record([_lim(99)]) == 1


# ───────────────────────── flush ─────────────────────────
# Break: with the ledger not created, records treated as bad and dropped / sent; the batch lost when unreachable.
def test_flush_keeps_everything_when_the_ledger_is_missing_or_unreachable():
    L.record([_lim(i) for i in range(3)])
    res = D.flush(ledgerkit.RecordingCli(version=None))
    assert (res["ok"], res["kind"], res["left"], res["sent"]) == (False, D.NOT_INITIALIZED, 3, 0)
    cli = ledgerkit.RecordingCli(plan=[ledgerkit.Unreachable("ssh: connect timed out")])
    res = D.flush(cli)
    assert (res["ok"], res["kind"], res["left"], res["sent"], res["rejected"]) == (False, "unreachable", 3, 0, 0)
    assert len(_lines(L.INFLIGHT)) == 3 and not _lines(L.REJECTED)
    L.record([_lim(9)])                                   # observations arriving while flush is failing go into outbox, not mixed with inflight
    ok = ledgerkit.RecordingCli()
    res = D.flush(ok)                                     # one flush drains everything: the previous batch first, then the new arrivals (review #13)
    assert (res["ok"], res["sent"], res["left"], res["rounds"]) == (True, 4, 0, 2)
    assert not _lines(L.INFLIGHT) and not _lines(L.OUTBOX)


# Break: one bad record in a chunk blocks the whole chunk forever (never sent) / the bad record silently dropped / good records rejected along with it.
def test_flush_isolates_bad_records_into_rejected():
    L.record([_lim(i) for i in range(4)])
    poison = [r["uid"] for r in ledgerkit.outbox_records()][2]
    with open(os.path.join(_dir(), L.OUTBOX), "a", encoding="utf-8") as fh:
        fh.write('{"kind": "limit", "uid": "half-writ\n')

    def sql(stmts):
        if any(poison in s for s in stmts):
            raise ledgerkit.SqlError("psql:<stdin>:9: ERROR:  22001: value too long for type character varying(200)")
    cli = ledgerkit.RecordingCli(plan=[sql] * 10)
    res = D.flush(cli)
    assert (res["ok"], res["kind"], res["sent"], res["rejected"], res["left"]) == (False, "rejected", 3, 2, 0)
    rej = _lines(L.REJECTED)
    assert len(rej) == 2 and any(poison in ln for ln in rej)
    assert L.status()["rejected"]["records"] == 1 and L.status()["rejected"]["unreadable"] == 1


# Break: on DB-level errors (disk full / permissions / read-only / missing table, SQLSTATE not 22 / 23) one-by-one resend fails for all and the whole queue of good records goes to rejected, never resent after the DB is fixed (found in review).
def test_database_wide_errors_keep_the_whole_batch(monkeypatch):
    L.record([_lim(i) for i in range(3)])
    full = ledgerkit.SqlError("ERROR:  53100: could not extend file: No space left on device")
    res = D.flush(ledgerkit.RecordingCli(plan=[full] * 5))
    assert (res["ok"], res["kind"], res["sent"], res["rejected"], res["left"]) == (False, "sql", 0, 0, 3)
    assert not _lines(L.REJECTED)
    assert D.sqlstate_in(str(full)) == "53100"


# Break: no way to send records in rejected back (even after the DB is fixed they can only be moved by hand).
def test_rejected_records_can_be_requeued():
    """Also: unparseable lines are moved aside for the record, and status no longer keeps returning rc 1 because of them (review round 2)."""
    os.makedirs(_dir(), exist_ok=True)
    with open(os.path.join(_dir(), L.REJECTED), "w", encoding="utf-8") as fh:
        fh.write(L.encode(_lim(0)) + "half-line\n")
    assert D.requeue_rejected() == {"moved": 1, "archived": 1}
    assert len(ledgerkit.outbox_records()) == 1 and _lines(L.REJECTED) == [] and _lines(L.UNREADABLE) == ["half-line"]
    st = L.status()
    assert (st["rejected"]["records"], st["rejected"]["unreadable"]) == (0, 0)


# Break: an error mid-write (disk full) leaves a partial line / a previous process killed mid-write leaves a partial line, and the next good record gets glued onto it and voided too (review round 2).
def test_a_torn_append_never_eats_the_next_record(monkeypatch):
    L.record([_lim(0)])
    with open(os.path.join(_dir(), L.OUTBOX), "a", encoding="utf-8") as fh:
        fh.write('{"kind": "limit", "uid": "killed-mid-wri')              # previous process killed mid-write
    real = os.write
    calls = []

    def flaky(fd, b):
        calls.append(1)
        if len(calls) == 1:
            real(fd, bytes(b[:10]))
            raise OSError(28, "No space left on device")
        return real(fd, b)
    monkeypatch.setattr(os, "write", flaky)
    assert L.record([_lim(1)]) == 0                                    # disk full: this one was not recorded
    assert L.record([_lim(2)]) == 1
    monkeypatch.setattr(os, "write", real)
    good, bad = L.parse_lines(_lines(L.OUTBOX))
    assert [r["at"] for r in good] == [T0, T0 + 2] and len(bad) == 1


# Break: two interleaved flushes (scheduled job + manual) where the later one deletes the earlier one's inflight batch (found in review) -- only one process may run a whole flush.
def test_a_second_flush_while_one_is_running_does_nothing():
    import fcntl
    L.record([_lim(0)])
    with open(os.path.join(_dir(), D.FLUSH_LOCK), "a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        cli = ledgerkit.RecordingCli()
        res = D.flush(cli)
    assert (res["ok"], res["kind"], res["sent"]) == (True, "busy", 0) and cli.scripts == []
    assert len(ledgerkit.outbox_records()) == 1


# Break: an empty inflight (left by a kill mid-append / disk full) makes every later flush "ok, sent 0" while outbox only grows (found in review).
def test_an_empty_inflight_does_not_block_later_flushes():
    L.record([_lim(0), _lim(1)])
    open(os.path.join(_dir(), L.INFLIGHT), "w").close()
    res = D.flush(ledgerkit.RecordingCli())
    assert (res["sent"], res["left"]) == (2, 0) and not os.path.exists(os.path.join(_dir(), L.INFLIGHT))


# Break: a short `os.write` treated as complete (a partial line corrupts the next good record); splitting lines with splitlines (U+2028 inside a JSON line splits one record in two).
def test_short_writes_and_unicode_line_separators(monkeypatch):
    real = os.write
    monkeypatch.setattr(os, "write", lambda fd, b: real(fd, bytes(b[:7])))
    ev = L.event_rec("auth_alert.sent", at=T0, caller="t", detail={"title": "banner\u2028line two\u2029para"})
    assert L.record([ev, _lim(1)]) == 2
    monkeypatch.setattr(os, "write", real)
    recs = ledgerkit.outbox_records()
    assert len(recs) == 2 and "\u2028" in recs[0]["detail"]["title"]
    good, bad = L.parse_lines(_lines(L.OUTBOX))
    assert (len(good), bad) == (2, [])


# Break: a transient SQL error (deadlock / lock timeout) treated as a bad record and moved to rejected (it should just be resent as is).
def test_transient_sql_errors_are_retried_later_not_rejected():
    L.record([_lim(i) for i in range(2)])
    cli = ledgerkit.RecordingCli(plan=[ledgerkit.TransientSqlError("ERROR:  40P01: deadlock detected")])
    res = D.flush(cli)
    assert (res["sent"], res["rejected"], res["left"]) == (0, 0, 2)


# Break: chunking broken (one script with all records / the last chunk not sent).
def test_flush_sends_in_chunks(monkeypatch):
    monkeypatch.setattr(D, "CHUNK", 2)
    L.record([_lim(i) for i in range(5)])
    cli = ledgerkit.RecordingCli()
    assert D.flush(cli)["sent"] == 5
    assert len(cli.scripts) == 3


# Break: advisory locks within a chunk not taken sorted by (account, scope) -- two machines flushing overlapping keys at once would deadlock.
def test_advisory_locks_are_taken_in_key_order():
    recs = [L.limit_rec("codex:codex_b", state=L.ST_RATE_LIMITED, at=T0, caller="t"),
            L.quota_rec("codex:codex", window="5h", source="X1", at=T0, used_pct=1.0, caller="t"),
            L.clear_rec("claude:claude", at=T0, evidence="probe", caller="t"),
            L.limit_rec("agy:google", state=L.ST_EXHAUSTED, at=T0, caller="t")]
    L.record(recs)
    cli = ledgerkit.RecordingCli()
    D.flush(cli)
    locks = [s for s in cli.scripts[0] if "pg_advisory_xact_lock" in s]
    known = ("agy:google|all", "claude:claude|all", "codex:codex_b|all")
    keys = [next(k for k in known if k in s) for s in locks]
    assert keys == ["agy:google|all", "claude:claude|all", "codex:codex_b|all"]


# Break: status cannot show what is queued / the last flush result (iron rule 7: a flush that keeps failing must be visible).
def test_status_reports_backlog_and_last_flush():
    L.record([_lim(0)])
    D.flush(ledgerkit.RecordingCli(version=None))
    st = L.status()
    assert st["inflight"]["records"] == 1 and st["last_flush"]["kind"] == D.NOT_INITIALIZED
    assert json.dumps(st)
