# -*- coding: utf-8 -*-
"""codex family picking / reporting + CLI (`src/model_accounts/codexpool.py`, the codex group in `poolcli.py`; design
doc `docs/design/codex.md` §7).

Fake accounts (fixed logged-in state), fake quota readings (injected `snapshot_fn` / `reader`), a fake key (a one-off
fake string, via the injected `key_fetch` / host slot); no codex started, no DB, no network. Expectations are
hand-written. Each test states which production change would turn it red (Break: ...).
"""
from __future__ import annotations

import io
import json
import os
import stat
import sys

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(_REPO, "src"), os.path.join(_REPO, "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import fakehost  # noqa: E402
import ledgerkit  # noqa: E402
from model_accounts import apikeys as K  # noqa: E402
from model_accounts import cli  # noqa: E402
from model_accounts import codexauto as A  # noqa: E402
from model_accounts import codexpool as P  # noqa: E402
from model_accounts import codexquota as CQ  # noqa: E402

NOW = 1_900_000_000.0
FAKE_KEY = "sk-proj-" + "Qz7" * 12         # one-off fake key (nobody's real key)


class _Acct(A.Account):
    def __init__(self, name, home, ok=True):
        super().__init__(name, home)
        self._ok = ok

    @property
    def logged_in(self):
        return self._ok


def _accts(tmp_path, ok=(True, True, True)):
    return [_Acct(n, str(tmp_path / ("." + n)), o) for n, o in zip(("codex", "codex_a", "codex_b"), ok)]


def _avail(headroom, resets=NOW + 3600):
    return {"state": CQ.STATE_AVAILABLE, "headroom": headroom, "max_used_pct": 100 - headroom, "reason": "available",
            "resets_at": resets}


def _exh(resets):
    return {"state": CQ.STATE_EXHAUSTED, "headroom": 0.0, "max_used_pct": 100.0, "reason": "out of quota: secondary 100%",
            "resets_at": resets}


def _snap(rows):
    return lambda live: {n: rows[n] for n, _h in live if n in rows}


NO_MIRROR = {"ok": False, "lots": [], "spends": [], "age_s": None, "why": "test: no mirror copy"}


def _pick(tmp_path, rows, *, health=None, ok=(True, True, True), key="", mirror=NO_MIRROR, key_state=None, **kw):
    kw.setdefault("allow_paid", True)
    return P.pick(caller="test", now=NOW, accounts=_accts(tmp_path, ok), snapshot_fn=_snap(rows),
                  health=health or {"accounts": {}}, key_fetch=lambda row: key, mirror=mirror,
                  key_state={} if key_state is None else key_state, **kw)


# Break: not picking by headroom (least headroom first) / exhausted, cooling-down or credential-less accounts still picked /
# unreadable ones ranked ahead of readable ones.
def test_subscription_order_is_by_headroom_and_skips_what_cannot_run(tmp_path):
    rows = {"codex": _avail(20), "codex_a": _avail(70), "codex_b": _avail(90)}
    c = _pick(tmp_path, rows)
    assert (c.account, c.tier) == ("codex:codex_b", P.TIER_SUB)
    assert c.env == {"CODEX_HOME": str(tmp_path / ".codex_b"), "CODEX_API_KEY": "", "OPENAI_API_KEY": ""}
    c = _pick(tmp_path, rows, health={"accounts": {"codex_b": {"limited_until": NOW + 60}}})
    assert c.name == "codex_a" and "cooling down" in c.skipped["codex_b"]
    c = _pick(tmp_path, dict(rows, codex_a=_exh(NOW + 99)), health={"accounts": {"codex_b": {"limited_until": NOW + 60}}})
    assert c.name == "codex"
    c = _pick(tmp_path, {"codex": {"state": CQ.STATE_UNKNOWN}, "codex_a": _avail(5)}, ok=(True, True, False))
    assert c.name == "codex_a" and "no usable credentials" in c.skipped["codex_b"]
    c = _pick(tmp_path, rows, avoid=("codex:codex_b", "codex_a"))
    assert c.name == "codex" and "avoid" in c.skipped["codex_a"]


# Break: when the whole quota read blows up, treating all as "out of quota" (needless wait) or as "has quota" ranked
# ahead of readable ones.
def test_read_failure_degrades_to_unknown_not_to_full_or_empty(tmp_path):
    def boom(_live):
        raise OSError("app-server failed to start")
    c = P.pick(caller="t", allow_paid=False, now=NOW, accounts=_accts(tmp_path), snapshot_fn=boom,
               health={"accounts": {}}, mirror=NO_MIRROR, key_state={})
    assert c.name == "codex" and c.evidence["state"] == CQ.STATE_UNKNOWN


# Break: not using the key when all subscription accounts are exhausted / the key lands in codex_a's account dir
# (overwriting the subscription login, V6) / the key leaks into public() or env (the non-secret part).
def test_paid_tier_uses_a_dedicated_home_and_keeps_the_key_out_of_public(tmp_path, monkeypatch):
    monkeypatch.setenv(P.API_HOME_ENV, str(tmp_path / "api-home"))
    rows = {n: _exh(NOW + 7200) for n in ("codex", "codex_a", "codex_b")}
    c = _pick(tmp_path, rows, key=FAKE_KEY)
    assert (c.account, c.tier, c.home) == ("codex-api:codex_a", P.TIER_PAID, str(tmp_path / "api-home"))
    assert c.home != str(tmp_path / ".codex_a")
    assert c.full_env()["CODEX_API_KEY"] == FAKE_KEY and c.full_env()["OPENAI_API_KEY"] == ""
    assert FAKE_KEY not in json.dumps(c.public()) and FAKE_KEY not in repr(c)
    assert c.key_sha == K.sha8(FAKE_KEY) and c.key_sha in c.why


# Break: using the key when paid usage is not allowed / the wait time is not the earliest account recovery / no
# reason given for why each account is unusable.
def test_wait_carries_the_earliest_time_and_every_reason(tmp_path):
    rows = {"codex": _exh(NOW + 7200), "codex_a": _exh(NOW + 3600), "codex_b": _exh(NOW + 9000)}
    w = _pick(tmp_path, rows, key=FAKE_KEY, allow_paid=False)
    assert isinstance(w, P.Wait) and w.until == NOW + 3600
    assert set(w.reasons) == {"codex", "codex_a", "codex_b", P.API_ACCOUNT}
    assert w.reasons[P.API_ACCOUNT] == "caller does not allow paid usage"
    w = _pick(tmp_path, rows, key="")                                   # paid allowed but the NAS has no such row
    assert isinstance(w, P.Wait) and "put-key" in w.reasons[P.API_ACCOUNT]
    st = {P.API_ACCOUNT: {"limit_until": NOW + 100, "limit_why": "insufficient_quota"}}
    w = _pick(tmp_path, rows, key=FAKE_KEY, key_state=st)
    assert isinstance(w, P.Wait) and "limit reached" in w.reasons[P.API_ACCOUNT]
    st = {P.API_ACCOUNT: {"bad_sha": K.sha8(FAKE_KEY), "bad_why": "401"}}
    w = _pick(tmp_path, rows, key=FAKE_KEY, key_state=st)
    assert isinstance(w, P.Wait) and "invalid" in w.reasons[P.API_ACCOUNT]
    w = _pick(tmp_path, rows, key=FAKE_KEY, subscription_only=True)    # interactive codex cannot use a key
    assert isinstance(w, P.Wait) and P.API_ACCOUNT not in w.reasons


# Break: granted credit about to expire not ranked ahead of the subscription accounts / blocked by "paid not allowed" /
# "no key at all this time" has no effect.
def test_expiring_gift_credit_goes_first_even_without_paid(tmp_path):
    lot = {"account": P.API_ACCOUNT, "lot": "g", "credit_kind": "gift", "status": "active", "currency": "USD",
           "balance": 40.0, "amount": 50.0, "expires_at": NOW + 2 * 86400, "reported_at": NOW - 3600}
    mirror = {"ok": True, "lots": [lot], "spends": [], "age_s": 30, "why": ""}
    rows = {n: _avail(80) for n in ("codex", "codex_a", "codex_b")}
    c = _pick(tmp_path, rows, key=FAKE_KEY, mirror=mirror, allow_paid=False)
    assert c.tier == P.TIER_PAID and c.promoted is True and "about to expire" in c.why
    assert _pick(tmp_path, rows, key=FAKE_KEY, mirror=mirror, no_keys=True).tier == P.TIER_SUB
    assert _pick(tmp_path, rows, key=FAKE_KEY, mirror=dict(mirror, ok=False)).tier == P.TIER_SUB


# Break: a quota hit does not cool down until the server's reset time (falls back to a fixed 6 hours) / an unreadable
# time does not fall back to the fixed cooldown / success does not clear the cooldown.
def test_report_limited_cools_down_to_the_server_reset(tmp_path):
    accts = _accts(tmp_path)
    resets = NOW + 5000
    reader = lambda home: {"ok": True, "error": "", "result": {"rateLimits": {
        "limitId": "codex", "secondary": {"usedPercent": 100, "windowDurationMins": 10080, "resetsAt": resets}},
        "rateLimitReachedType": "workspace_member_credits_depleted"}}
    got = P.report("codex_a", "limited", text="You've hit your usage limit", now=NOW, reader=reader, accounts=accts)
    assert got["until"] == resets + CQ.RESET_BUFFER_S and got["basis"] == "server reset time"
    assert A.load_health()["accounts"]["codex_a"]["limited_until"] == resets + CQ.RESET_BUFFER_S
    got = P.report("codex:codex", "limited", now=NOW, reader=lambda h: {"ok": False, "error": "x", "result": None},
                   accounts=accts)
    assert got["until"] == NOW + A.DEFAULT_COOLDOWN_SECONDS
    got = P.report("codex", "auth_failed", text="401 Unauthorized", now=NOW, accounts=accts)
    assert got["until"] == NOW + A.DEFAULT_COOLDOWN_SECONDS
    assert P.report("codex_a", "ok", now=NOW, accounts=accts)["action"] == "cleared"
    assert A.load_health()["accounts"]["codex_a"]["limited_until"] == 0
    assert P.report("codex_a", "ok", now=NOW, accounts=accts)["action"] == "none"
    with pytest.raises(ValueError):
        P.report("codex_nope", "ok", now=NOW, accounts=accts)


# Break: key out of money / rejected not recorded (hit again next time) / the key in the raw text reaches the local
# state or the ledger / success does not clear.
def test_report_on_the_key_marks_and_scrubs(tmp_path, monkeypatch):
    monkeypatch.setenv(K.STATE_ENV, str(tmp_path / "keys.json"))
    K.forget()
    got = P.report(P.API_ACCOUNT, "limited", text="Error 429 insufficient_quota for key " + FAKE_KEY, now=NOW,
                   key_fetch=lambda row: FAKE_KEY)
    assert got["action"] == K.ST_ACCOUNT_LIMIT and got["until"] == NOW + K.LIMIT_RECHECK_S
    raw = (tmp_path / "keys.json").read_text()
    assert FAKE_KEY not in raw and K.sha8(FAKE_KEY) in raw
    assert FAKE_KEY not in json.dumps(ledgerkit.outbox_records())
    assert [r["state"] for r in ledgerkit.outbox_records() if r["kind"] == "limit"] == [K.ST_ACCOUNT_LIMIT]
    assert P.report(P.API_ACCOUNT, "ok", now=NOW + 1, key_fetch=lambda row: FAKE_KEY)["action"] == "cleared"
    got = P.report(P.API_ACCOUNT, "auth_failed", text="invalid_api_key", now=NOW + 2, key_fetch=lambda row: FAKE_KEY)
    assert got["action"] == K.ST_KEY_INVALID
    assert "invalid" in K.blocked(P.API_ACCOUNT, key_sha=K.sha8(FAKE_KEY), now=NOW + 3, state=K.load())
    assert K.blocked(P.API_ACCOUNT, key_sha=K.sha8(FAKE_KEY + "x"), now=NOW + 3, state=K.load()) == ""   # replacing the key clears it automatically


# Break: failure classification treats "out of quota" as "bad credentials" (force-refreshing a good account) / the key
# being out of money as some other failure (not marked unusable).
def test_classify_maps_vendor_wording():
    assert P.classify("codex:codex", "ERROR: You've hit your usage limit. Try again later") == "limited"
    assert P.classify("codex:codex", "unexpected status 401 Unauthorized: token expired") == "auth_failed"
    assert P.classify("codex:codex", "maximum context length exceeded") == ""
    assert P.classify(P.API_ACCOUNT, '{"error": {"code": "insufficient_quota"}}') == "limited"
    assert P.classify(P.API_ACCOUNT, "Incorrect API key provided") == "auth_failed"


# ───────────────────────── CLI ─────────────────────────
# Break: `--print-home` prints something else (the glue `CODEX_HOME="$(...)"` would get garbage) / rc 0 when all are
# exhausted (the glue thinks a pick succeeded).
def test_cli_print_home_and_wait_rc(monkeypatch, capsys, tmp_path):
    home = str(tmp_path / ".codex_b")
    monkeypatch.setattr(P, "pick", lambda **kw: P.Choice(account="codex:codex_b", name="codex_b", tier=P.TIER_SUB,
                                                         home=home, why="subscription", env={"CODEX_HOME": home}))
    assert cli.main(["codex", "pick", "--caller", "owner/codex_auto", "--print-home"]) == 0
    assert capsys.readouterr().out == home + "\n"
    monkeypatch.setattr(P, "pick", lambda **kw: P.Wait(until=NOW, reasons={"codex": "out of quota"}))
    assert cli.main(["codex", "pick", "--caller", "x", "--print-home"]) == 75
    out = capsys.readouterr()
    assert out.out == "" and "out of quota" in out.err


# Break: the paid-tier key reaches stdout / the env file is not 0600 / without --env-file the key goes elsewhere.
def test_cli_env_file_carries_the_key_and_stdout_never_does(monkeypatch, capsys, tmp_path):
    ch = P.Choice(account=P.API_ACCOUNT, name="codex_a", tier=P.TIER_PAID, home=str(tmp_path / "h"), why="paid",
                  env={"CODEX_HOME": str(tmp_path / "h"), "OPENAI_API_KEY": ""}, secret_env={"CODEX_API_KEY": FAKE_KEY})
    monkeypatch.setattr(P, "pick", lambda **kw: ch)
    f = tmp_path / "env"
    f.write_text("")
    assert cli.main(["codex", "pick", "--caller", "x", "--env-file", str(f), "--json"]) == 0
    out = capsys.readouterr()
    assert FAKE_KEY not in out.out and FAKE_KEY not in out.err
    assert json.loads(out.out)["tier"] == P.TIER_PAID
    assert ("CODEX_API_KEY=%s\n" % FAKE_KEY) in f.read_text()
    assert stat.S_IMODE(os.stat(f).st_mode) == 0o600
    assert cli.main(["codex", "pick", "--caller", "x"]) == 0
    out = capsys.readouterr()
    assert FAKE_KEY not in out.out + out.err and "ACCOUNT=codex-api:codex_a" in out.out


# Break: put-key prints the key / a short key is written to the NAS too / the exception text on a write failure contains the key.
def test_cli_put_key_only_ever_prints_the_sha(monkeypatch, capsys):
    got = {}

    def put(row, secret):
        got[row] = secret
        return {"rev": 3}
    fakehost.provide(monkeypatch, secret_put=put)
    monkeypatch.setattr(sys, "stdin", io.StringIO(FAKE_KEY + "\n"))
    assert cli.main(["api", "put-key", "codex-api:codex_a"]) == 0
    out = capsys.readouterr()
    assert got == {"openai-api:codex_a": FAKE_KEY}
    assert FAKE_KEY not in out.out + out.err and K.sha8(FAKE_KEY) in out.out and "rev 3" in out.out
    monkeypatch.setattr(sys, "stdin", io.StringIO("short\n"))
    assert cli.main(["api", "put-key", "codex-api:codex_a"]) == 2

    def boom(row, secret):
        raise RuntimeError("psql failed near %s" % secret)
    fakehost.provide(monkeypatch, secret_put=boom)
    monkeypatch.setattr(sys, "stdin", io.StringIO(FAKE_KEY))
    assert cli.main(["api", "put-key", "agy-api:gemini"]) == 1
    out = capsys.readouterr()
    assert FAKE_KEY not in out.out + out.err
    assert cli.main(["api", "put-key", "nope:nope"]) == 2


# Break: avoiding the paid tier (`codex-api:codex_a`) also blocks codex_a's subscription account / the Wait time counts
# avoided accounts / an account cooling down until B with a later server reset C still reports B.
def test_avoid_is_exact_and_wait_takes_each_accounts_real_ready_time(tmp_path):
    rows = {"codex": _exh(NOW + 7200), "codex_a": _avail(50), "codex_b": _exh(NOW + 9000)}
    c = _pick(tmp_path, rows, key=FAKE_KEY, avoid=("codex-api:codex_a",))
    assert c.account == "codex:codex_a"
    rows = {"codex": _exh(NOW + 7200), "codex_a": _exh(NOW + 600), "codex_b": _exh(NOW + 9000)}
    w = _pick(tmp_path, rows, allow_paid=False, avoid=("codex_a",),
              health={"accounts": {"codex": {"limited_until": NOW + 300}}})
    assert isinstance(w, P.Wait) and w.until == NOW + 7200          # codex: cooldown 300 but the server resets only at 7200; codex_a is avoided


# Break: the paid tier ignores credit: keeps using the key after every registered lot hit its margin (overspending real money).
def test_paid_tier_respects_credit_usability(tmp_path):
    lot = {"account": P.API_ACCOUNT, "lot": "p", "credit_kind": "purchased", "status": "active", "currency": "USD",
           "balance": 1.0, "amount": 50.0, "expires_at": NOW + 200 * 86400, "reported_at": NOW - 3600}
    mirror = {"ok": True, "lots": [lot], "spends": [], "age_s": 30, "why": ""}
    rows = {n: _exh(NOW + 7200) for n in ("codex", "codex_a", "codex_b")}
    w = _pick(tmp_path, rows, key=FAKE_KEY, mirror=mirror)
    assert isinstance(w, P.Wait) and "safety margin" in w.reasons[P.API_ACCOUNT]
    assert _pick(tmp_path, rows, key=FAKE_KEY).tier == P.TIER_PAID           # no credit mirror copy: treated as postpaid, used as usual


# Break: an unreadable local key state (truncated / disk damage) is treated as "never blocked" and silently unblocks a blocked key.
def test_unreadable_key_state_blocks_the_key(tmp_path, monkeypatch):
    p = tmp_path / "keys.json"
    p.write_text("{half")
    monkeypatch.setenv(K.STATE_ENV, str(p))
    st = K.load()
    assert K.blocked(P.API_ACCOUNT, now=NOW, state=st) != ""
    rows = {n: _exh(NOW + 7200) for n in ("codex", "codex_a", "codex_b")}
    w = P.pick(caller="t", allow_paid=True, now=NOW, accounts=_accts(tmp_path), snapshot_fn=_snap(rows),
               health={"accounts": {}}, key_fetch=lambda row: FAKE_KEY, mirror=NO_MIRROR)
    assert isinstance(w, P.Wait) and "unreadable" in w.reasons[P.API_ACCOUNT]


# Break: a late failure report marks the owner's freshly swapped-in key as bad (fetching "the current" key at report time).
def test_report_uses_the_key_that_was_actually_used(tmp_path, monkeypatch):
    monkeypatch.setenv(K.STATE_ENV, str(tmp_path / "keys.json"))
    old = K.sha8(FAKE_KEY)
    P.report(P.API_ACCOUNT, "auth_failed", text="invalid_api_key", now=NOW, key_sha=old,
             key_fetch=lambda row: "new-key-" + "n" * 30)
    st = K.load()
    assert "invalid" in K.blocked(P.API_ACCOUNT, key_sha=old, now=NOW, state=st)
    assert K.blocked(P.API_ACCOUNT, key_sha=K.sha8("new-key-" + "n" * 30), now=NOW, state=st) == ""


# Break: a ValueError raised by the host's secret_put (with the key in its text) is printed to stderr as is / the
# installer's --command without the marker is installed anyway (re-running wraps it twice).
def test_cli_put_key_scrubs_host_value_errors_and_installer_needs_the_mark(monkeypatch, capsys):
    def bad(row, secret):
        raise ValueError("rejected value %s" % secret)
    fakehost.provide(monkeypatch, secret_put=bad)
    monkeypatch.setattr(sys, "stdin", io.StringIO(FAKE_KEY))
    assert cli.main(["api", "put-key", "codex-api:codex_a"]) == 2
    out = capsys.readouterr()
    assert FAKE_KEY not in out.out + out.err and K.sha8(FAKE_KEY) in out.err
    assert cli.main(["quota", "statusline-install", "--command", "/x/other-tool", "--config-dir", "/nope"]) == 2

