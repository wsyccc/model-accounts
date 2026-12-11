# -*- coding: utf-8 -*-
"""Package 36: auth alerts all go through Bark (mac / rusty push via server) + throttling dedup / failure backoff / recovery + pull provenance predicate + push health-checks first.

Locations: `model_accounts/authalert.py`, `model_accounts/{token,codexauth,codexcli,codexrefresh,tokencli,tokensync}.py`.
Each lock first answers "which production change turns it red" (Break: ...). All outbound sends are injected fake bark / fake send / fake run; the host outlet is `fakehost.FakeNotifier`
(fleet repo-root table = `FLEET` below). Pool repo (moved 2026-11-30): the locks for dev-harness's `barkpush` relaying and `alertexits` scanning stay in dev-harness.
"""
from __future__ import annotations

import io
import os
import sys

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_LIB = os.path.join(_REPO, "src")
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

from model_accounts import authalert as AA  # noqa: E402
from model_accounts import codexauth as A  # noqa: E402
from model_accounts import codexcli as CC  # noqa: E402
from model_accounts import codexrefresh as R  # noqa: E402
from model_accounts import token as T  # noqa: E402
from model_accounts import tokencli as C  # noqa: E402
from model_accounts import tokenhealth as H  # noqa: E402
from model_accounts import tokenstore as S  # noqa: E402
from model_accounts import tokensync as Y  # noqa: E402
import fakehost  # noqa: E402

TOK_A = "sk-ant-oat01-" + "A" * 40
TOK_B = "sk-ant-oat01-" + "B" * 40
T0 = 1_800_000_000.0
#: Hand-written fleet roster (the repo roots in the expectations are exactly these literals; never taken from the code under test)
FLEET = {"mac": "/fake/mac/agent-dev-harness", "server": "/fake/server/agent-dev-harness", "rusty": "/fake/rusty/agent-dev-harness"}


@pytest.fixture(autouse=True)
def _iso(monkeypatch, tmp_path):
    monkeypatch.setenv(T.ENV_FALLBACK, "off")
    monkeypatch.setenv(T.ENV_ALERT_STATE, str(tmp_path / "alerts.json"))
    monkeypatch.delenv("HARNESS_PROBE_SANDBOX", raising=False)
    fakehost.provide(monkeypatch, notifier=fakehost.FakeNotifier(fleet=FLEET))


class _Bark:
    def __init__(self, ok=True):
        self.ok, self.calls = ok, []

    def __call__(self, title, body, *, group):
        self.calls.append({"title": title, "body": body, "group": group})
        return {"ok": True} if self.ok else {"ok": False, "reason": "bark-server rejected (test)"}


# ───────────────────────── Fix: one complete line, with cd to the repo root, naming the machine ─────────────────────────
def test_paste_line_carries_the_machines_repo_root_and_the_machine_name():
    """Break: command lacks `cd <that machine's repo root> &&` / does not name the machine / repo root from the wrong machine -> red (hard requirement)."""
    got = AA.paste_line("bin/account-token codex pull --account codex", on="server")
    assert "server terminal" in got and "cd /fake/server/agent-dev-harness && bin/account-token codex pull --account codex" in got
    assert "cd /fake/mac/agent-dev-harness && bin/account-token mint x" in AA.paste_line("bin/account-token mint x", on="mac")


def test_codex_alert_text_puts_login_on_mac_and_pull_on_the_alerting_machine():
    """Break: login written to run on rusty (rusty cannot open a browser) / pull written for another machine / missing cd -> red."""
    e = A.CodexAuthMissing("codex_a", "local copy expired", machine="rusty", where="codex-auth-pull", kind="expired")
    for text in (e.dm_text(), e.render()):
        assert "rusty terminal (paste and run): `cd /fake/rusty/agent-dev-harness && bin/account-token codex pull --account codex_a`" in text
        assert "mac terminal (paste and run): `cd /fake/mac/agent-dev-harness && bin/account-token codex login codex_a`" in text
    dead = A.CodexAuthMissing("codex", "refresh rejected", machine="server", where="codex-auth-refresh", kind="store_dead",
                              store_dead=True)
    assert "codex pull" not in dead.dm_text() and "cd /fake/mac/agent-dev-harness && bin/account-token codex login codex" \
        in dead.dm_text()
    allacct = A.CodexAuthMissing(A.ALL_ACCOUNTS, "unreachable", machine="server", where="codex-auth-refresh",
                                 kind="refresh_unreachable")
    assert "cd /fake/server/agent-dev-harness && bin/account-token codex status" in allacct.dm_text()
    assert "login (all accounts)" not in allacct.dm_text()


# ───────────────────────── codex alerts go through Bark ─────────────────────────
def test_codex_alert_goes_to_bark_as_plain_text_and_not_to_lark():
    """Break: codex alerts still sent directly to Lark (not via Bark) / double send when Bark succeeds / body contains backticks -> red."""
    bark, sent = _Bark(), []
    e = A.CodexAuthMissing("codex_a", "local copy expired", machine="rusty", where="codex-auth-pull", kind="expired")
    assert A.alert(e, bark=bark, send=lambda t: sent.append(t) or True, now=T0, stderr=io.StringIO()) is True
    assert sent == [] and len(bark.calls) == 1
    body = bark.calls[0]["body"]
    assert "codex_a" in bark.calls[0]["title"] and "rusty" in bark.calls[0]["title"]
    assert "`" not in body and "**" not in body and body.lstrip().startswith("【")
    assert "cd /fake/mac/agent-dev-harness && bin/account-token codex login codex_a" in body


def test_bark_failure_falls_back_to_exactly_one_lark_dm():
    """Break: silent when the Bark push fails / the fallback sends two messages -> red."""
    bark, sent = _Bark(ok=False), []
    e = A.CodexAuthMissing("codex", "x", machine="mac", where="codex_auto", kind="missing")
    assert A.alert(e, bark=bark, send=lambda t: sent.append(t) or True, now=T0, stderr=io.StringIO()) is True
    assert len(bark.calls) == 1 and len(sent) == 1 and "Bark push failed" in sent[0]


# ───────────────────────── Throttling / dedup / failure backoff ─────────────────────────
def test_concurrent_alert_for_the_same_key_is_sent_once():
    """Claim under the lock before sending => a second process at the same moment sees the claim and does not send (backend-review's four concurrent runs sent four).
    Break: send first, record later (claim moved after sending) -> the nested one is also sent -> red."""
    inner = []
    e = A.CodexAuthMissing("codex", "x", machine="mac", where="codex_auto", kind="missing")

    def bark(title, body, *, group):
        # while the first one is still "sending", another process alerts on the same key
        inner.append(A.alert(e, bark=_Bark(), now=T0 + 1, stderr=io.StringIO()))
        return {"ok": True}
    assert A.alert(e, bark=bark, now=T0, stderr=io.StringIO()) is True
    assert inner == [False]


def test_failed_send_backs_off_then_retries_and_success_throttles():
    """Break: a failed send recorded as the 6h throttle (swallowed) / no backoff after failure (pays the timeout every time) / no throttle after success -> red."""
    calls = []
    e = A.CodexAuthMissing("codex", "x", machine="mac", where="codex_auto", kind="missing")

    def run(ok, at):
        return A.alert(e, bark=lambda t, b, group: calls.append(at) or {"ok": ok, "reason": "x"},
                       send=lambda t: False, now=at, stderr=io.StringIO())
    assert run(False, T0) is False
    assert run(True, T0 + AA.FAIL_BACKOFF_S - 1) is False
    assert run(True, T0 + AA.FAIL_BACKOFF_S) is True
    assert run(True, T0 + AA.FAIL_BACKOFF_S + 60) is False
    assert calls == [T0, T0 + AA.FAIL_BACKOFF_S]


# ───────────────────────── Recovery ─────────────────────────
def _digest(monkeypatch, ok=True):
    """Capture the entries automatic recovery records into the daily digest (`ok=False` = the digest ledger cannot be written)."""
    rows = []

    class _N(fakehost.FakeNotifier):
        def digest(self, text, *, event, source, path=None):
            if not ok:
                raise OSError("digest ledger cannot be written (test)")
            row = {"event": event, "text": text, "source": source}
            rows.append(row)
            return row
    fakehost.provide(monkeypatch, notifier=_N(fleet=FLEET))
    return rows


def _manual_after(when):
    """Reader for "the owner manually re-authorized at `when`" (the same time for every account)."""
    return lambda tool, account: when


def test_codex_auto_recovery_goes_to_the_digest_once_and_only_for_accounts_that_alerted(monkeypatch):
    """(decided 2026-10-15): automatic recovery is not pushed, only recorded in the daily digest.
    Break: automatic recovery still pushes Bark / recovery recorded twice / accounts that never alerted also recorded / accounts still broken this time recorded as recovered -> red."""
    bark, digest = _Bark(), _digest(monkeypatch)
    e = A.CodexAuthMissing("codex_a", "expired", machine="rusty", where="codex-auth-pull", kind="expired")
    A.alert(e, bark=bark, now=T0, stderr=io.StringIO())
    still_bad = [A.CodexAuthMissing("codex_a", "expired", machine="rusty", where="codex-auth-pull", kind="expired")]
    plan = [{"account": "codex_a", "action": "same"}, {"account": "codex", "action": "same"}]
    assert A.recover(CC.pull_recovered(plan, still_bad, machine="rusty"), machine="rusty", bark=bark) == []
    keys = CC.pull_recovered(plan, [], machine="rusty")
    assert A.recover(keys, machine="rusty", bark=bark) == [A.recover_key("rusty", "codex_a", A.SCOPE_CLIENT)]
    assert len(bark.calls) == 1, "automatic recovery must not be pushed"
    assert len(digest) == 1 and digest[0]["event"] == "fault_recovered" and "codex_a" in digest[0]["text"]
    assert A.recover(keys, machine="rusty", bark=bark) == [] and len(digest) == 1
    # fixed then broken again: the throttle is cleared with the recovery, so it can be reported again immediately
    assert A.alert(e, bark=bark, now=T0 + 60, stderr=io.StringIO()) is True


def test_recovery_after_a_manual_reauth_is_pushed_as_a_confirmation(monkeypatch):
    """The owner manually re-authorized after the alert (login / mint) -> push one "recovered" confirmation; not into the digest.
    Break: everything goes to the digest regardless of source (owner gets no confirmation) / a manual re-authorization before the alert also counts as manual -> red."""
    digest = _digest(monkeypatch)
    e = A.CodexAuthMissing("codex_a", "expired", machine="rusty", where="codex-auth-pull", kind="expired")
    bark = _Bark()
    A.alert(e, bark=bark, now=T0, stderr=io.StringIO())
    keys = [A.recover_key("rusty", "codex_a", A.SCOPE_CLIENT)]
    # manual authorization earlier than the alert (that authorization did not fix this problem) -> still automatic
    assert AA.recover(keys, title="t", machine="rusty", bark=bark, manual_at=_manual_after(T0 - 1)) == keys
    assert len(bark.calls) == 1 and len(digest) == 1
    A.alert(e, bark=bark, now=T0 + 10, stderr=io.StringIO())
    assert AA.recover(keys, title="Codex auth recovered · rusty", machine="rusty", bark=bark,
                      manual_at=_manual_after(T0 + 20)) == keys
    assert len(bark.calls) == 3 and "recovered" in bark.calls[2]["title"]
    assert "manual re-authorization" in bark.calls[2]["body"] and "codex_a" in bark.calls[2]["body"]
    assert len(digest) == 1, "the manual one does not go to the digest"


def test_split_recovered_cannot_judge_means_auto():
    """Undecidable (reader raises / returns None / key has no recognizable account / no alert time) always counts as automatic (into the digest, never lost). Break: undecidable treated as manual -> red."""
    opened = {"codex|m|a|client": {"at": T0}, "claude|m|_store|pull": {"at": T0}, "weird": {"at": T0},
              "claude|m|b|token": {}}

    def boom(tool, account):
        raise OSError("db down")
    assert AA.split_recovered(opened, boom) == {"manual": [], "auto": sorted(opened)}
    assert AA.split_recovered(opened, _manual_after(None)) == {"manual": [], "auto": sorted(opened)}
    got = AA.split_recovered(opened, _manual_after(T0 + 1))
    assert got == {"manual": ["codex|m|a|client"], "auto": ["claude|m|_store|pull", "claude|m|b|token", "weird"]}


def test_recovery_that_fails_to_send_is_kept_for_next_time(monkeypatch):
    """Break: recovery not pushed / removed from the ledger even though the digest could not be recorded (recovery notice lost) -> red."""
    e = A.CodexAuthMissing("codex", "x", machine="server", where="codex-auth-refresh", kind="refresh_transient")
    A.alert(e, bark=_Bark(), now=T0, stderr=io.StringIO())
    keys = R.recovered_keys([{"account": "codex", "action": "fresh"}], machine="server")
    want = [A.recover_key("server", "codex", A.SCOPE_REFRESH)]
    _digest(monkeypatch, ok=False)            # digest cannot be recorded -> fall back to a push; push also fails -> kept
    assert A.recover(keys, machine="server", bark=_Bark(ok=False), send=lambda t: False) == []
    bark = _Bark()
    assert A.recover(keys, machine="server", bark=bark) == want, "when the digest cannot be recorded it must fall back to a push"
    assert len(bark.calls) == 1 and "recovered" in bark.calls[0]["title"]


def test_refresh_recovery_ignores_accounts_that_were_not_really_checked():
    """Break: lease_busy / failed also counted as "fixed" -> red."""
    res = [{"account": "a", "action": "lease_busy"}, {"account": "b", "action": "failed"},
           {"account": "c", "action": "refreshed"}]
    keys = R.recovered_keys(res, machine="server")
    assert A.recover_key("server", "c", A.SCOPE_REFRESH) in keys
    assert not any(A.recover_key("server", x, A.SCOPE_REFRESH) in keys for x in ("a", "b"))


# ───────────────────────── barkpush relaying ─────────────────────────
SERVER = {"name": "server", "ssh": "server-remote", "repo": "/fake/server/agent-dev-harness", "role": "server"}


# ───────────────────────── claude pull: provenance predicate + alert + recovery; push health-checks first ─────────────────────────
def _home(tmp_path, monkeypatch, **tokens):
    home = tmp_path / "home"
    for acct, tok in tokens.items():
        d = home / ("." + acct)
        d.mkdir(parents=True, exist_ok=True)
        if tok is not None:
            (d / ".oauth-token").write_text(tok + "\n", encoding="utf-8")
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ACCOUNT_ORDER", " ".join(tokens))
    return str(home)


class _Store:
    def __init__(self):
        self.rows, self.puts = {}, []

    def set(self, acct, tok, rev):
        import datetime as _dt
        self.rows[acct] = {"account": acct, "token": tok, "fingerprint": T.fingerprint(tok), "rev": rev,
                           "check_state": "ok",
                           "minted_at": _dt.datetime.now(_dt.timezone.utc).isoformat()}   # time this row was written (= mint / put)


def _wire(monkeypatch, store):
    monkeypatch.setattr(S, "switch_on", lambda *a, **k: True)
    monkeypatch.setattr(S, "cli_for", lambda *a, **k: None)
    monkeypatch.setattr(S, "fetch", lambda cli, with_token=False: [dict(r) for r in store.rows.values()])

    def put(cli, acct, tok, *, machine):
        rev = (store.rows.get(acct) or {}).get("rev", 0) + 1
        store.set(acct, tok, rev)
        store.puts.append(acct)
        return {"rev": rev, "fingerprint": T.fingerprint(tok)}
    monkeypatch.setattr(S, "put", put)


def _pull_args(**kw):
    d = {"account": None, "dry_run": False, "notify": True, "verbose": False}
    d.update(kw)
    return type("A", (), d)()


def test_unpushed_local_token_is_kept_alerted_and_store_moves_win(tmp_path, monkeypatch, capsys):
    """Break: after put --no-push, pull overwrites it with the old NAS copy (provenance predicate broken) / local_newer only printed to stdout,
    rc 0, no alert / still clinging to the local copy after another machine updated the NAS -> red."""
    home = _home(tmp_path, monkeypatch, claude=None)
    store = _Store()
    store.set("claude", TOK_A, 3)
    _wire(monkeypatch, store)
    bark = _Bark()
    monkeypatch.setattr(AA, "deliver", lambda title, md, **k: bark(title, md, group="g"))
    assert C._accept("claude", TOK_B, check=False, push=False) == 0           # new local token, not uploaded
    rc = C.cmd_pull(_pull_args())
    tok_file = os.path.join(home, ".claude", ".oauth-token")
    assert rc == 1 and open(tok_file, encoding="utf-8").read().strip() == TOK_B
    assert "not overwriting" in capsys.readouterr().err
    assert len(bark.calls) == 1 and "push claude --execute" in bark.calls[0]["body"]
    store.set("claude", TOK_A, 4)                                              # later another machine minted once (= owner, manually)
    assert C.cmd_pull(_pull_args()) == 0
    assert open(tok_file, encoding="utf-8").read().strip() == TOK_A
    assert len(bark.calls) == 2 and "recovered" in bark.calls[1]["title"]       # the "not uploaded" alert reports recovery (manual -> push a confirmation)
    assert "manual re-authorization" in bark.calls[1]["body"]


def test_cp_p_or_clock_skew_cannot_pin_a_stale_local_token(tmp_path, monkeypatch):
    """A local file without a provenance sidecar (copied with cp -p / written by an old version): the NAS wins no matter how new its mtime is. Break: reverting to mtime comparison -> red."""
    home = _home(tmp_path, monkeypatch, claude=TOK_B)
    os.utime(os.path.join(home, ".claude", ".oauth-token"), (T0 * 2, T0 * 2))   # local clock absurdly fast
    store = _Store()
    store.set("claude", TOK_A, 7)
    _wire(monkeypatch, store)
    assert C.cmd_pull(_pull_args(notify=False)) == 0
    assert open(os.path.join(home, ".claude", ".oauth-token"), encoding="utf-8").read().strip() == TOK_A


def test_push_runs_the_health_check_before_overwriting_the_store(tmp_path, monkeypatch):
    """Break: push --execute overwrites the NAS with a dead local token without a health check -> red; --no-check can still skip it."""
    _home(tmp_path, monkeypatch, claude=TOK_B)
    store = _Store()
    store.set("claude", TOK_A, 3)
    _wire(monkeypatch, store)
    a = type("A", (), {"account": "claude", "execute": True, "no_check": False})()
    assert C.cmd_push(a, health=lambda t: {"state": H.ST_AUTH, "detail": "401"}) == 3 and store.puts == []
    assert C.cmd_push(a, health=lambda t: {"state": H.ST_OK, "detail": "ok"}) == 0 and store.puts == ["claude"]
    a.no_check = True
    assert C.cmd_push(a, health=lambda t: pytest.fail("--no-check should not run the health check")) == 0
