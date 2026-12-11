# -*- coding: utf-8 -*-
"""Package 35: daily setup-token health check alerts go through Bark (falling back to a Lark DM if the push fails) + recovery notices.

Pool repo (moved 2026-11-30): the sending outlet is host slot `notifier` (tests inject `fakehost.FakeNotifier`); the locks for dev-harness's `barkpush` itself
(reading bark config, pushing on behalf) stay in dev-harness.

Each lock first answers "which production change turns it red" (Break: ...). All outbound sends are injected fake bark / fake send; the real bark-server is never touched.
"""
from __future__ import annotations

import io
import json
import os
import sys

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_LIB = os.path.join(_REPO, "src")
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

from model_accounts import token as T  # noqa: E402
from model_accounts import tokencli as C  # noqa: E402
from model_accounts import tokenhealth as H  # noqa: E402
from model_accounts import tokenstore as S  # noqa: E402
import fakehost  # noqa: E402

TOK_A = "sk-ant-oat01-" + "A" * 40
TOK_B = "sk-ant-oat01-" + "B" * 40


@pytest.fixture(autouse=True)
def _strict(monkeypatch, tmp_path):
    fakehost.provide(monkeypatch, notifier=fakehost.FakeNotifier())
    monkeypatch.setenv(T.ENV_FALLBACK, "off")
    monkeypatch.setenv(T.ENV_ALERT_STATE, str(tmp_path / "alerts.json"))
    monkeypatch.delenv(S.ENV_SWITCH, raising=False)
    monkeypatch.delenv("HARNESS_PROBE_SANDBOX", raising=False)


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


class _Rec:
    def __init__(self, ok=True):
        self.ok, self.calls = ok, []

    def __call__(self, title, body, *, group):
        self.calls.append({"title": title, "body": body, "group": group})
        return {"ok": self.ok} if self.ok else {"ok": False, "reason": "bark-server rejected (test)"}


def _args():
    return type("A", (), {"account": None, "notify": True})()


def _run(verdict, bark, sent):
    return C.run_check(_args(), health=lambda t: {"state": verdict[t], "detail": "401 x", "rc": 1},
                       send=lambda text: sent.append(text), bark=bark)


# ───────────────────────── Pure function: recovery predicate ─────────────────────────
def test_transitions_only_call_it_recovered_when_it_was_really_checked():
    """Break: when the NAS store is unreachable (accounts not checked), a previously bad account is reported as "recovered" -> red; checked and fine but no recovery reported -> red."""
    still, rec = C.check_transitions({"claude": "auth_failed"}, {C.STORE_KEY: "unreachable"}, checked=set())
    assert rec == [] and still == {"claude": "auth_failed", C.STORE_KEY: "unreachable"}
    still, rec = C.check_transitions({"claude": "auth_failed", C.STORE_KEY: "unreachable"}, {},
                                     checked={"claude", "claude_all", C.STORE_KEY})
    assert rec == [C.STORE_KEY, "claude"] and still == {}
    still, rec = C.check_transitions({}, {"claude_all": "unknown"}, checked={"claude", "claude_all"})
    assert rec == [] and still == {"claude_all": "unknown"}


# ───────────────────────── Via Bark, no double sending ─────────────────────────
def test_dead_token_goes_to_bark_with_pasteable_mint_and_the_guide_to_lark(tmp_path, monkeypatch):
    """One Bark message (short alert) + exactly one Lark message (the step-by-step guide, so the owner gets a how-to on Lark).
    Break: Lark repeats the alert body (double send) / no guide / body lacks the account + mint command / contains markdown backticks / quota also reported -> red."""
    _home(tmp_path, monkeypatch, dead=TOK_A, busy=TOK_B)
    bark, sent = _Rec(), []
    rc = _run({TOK_A: H.ST_AUTH, TOK_B: H.ST_QUOTA}, bark, sent)
    assert rc == 1 and len(sent) == 1 and len(bark.calls) == 1
    assert "Step-by-step guide" in sent[0] and "bin/account-token mint dead" in sent[0] and "mint busy" not in sent[0]
    assert "daily health check (ran on" not in sent[0], "the Lark message carries only the guide; the alert body is already in Bark"
    call = bark.calls[0]
    assert "dead" in call["title"] and "busy" not in call["title"]
    body = call["body"]
    assert "bin/account-token mint dead" in body and "mint busy" not in body
    assert "mac terminal (paste and run)" in body          # where to run it
    assert body.lstrip().startswith("【")                # machine name on the first line
    assert "`" not in body and "**" not in body          # plain text: long-press copy must not include backticks
    assert TOK_A not in body and TOK_B not in body


def test_bark_failure_falls_back_to_one_lark_dm(tmp_path, monkeypatch):
    """Break: silent when the Bark push fails (iron rule 8) / the fallback sends two messages -> red."""
    _home(tmp_path, monkeypatch, dead=TOK_A)
    bark, sent = _Rec(ok=False), []
    rc = _run({TOK_A: H.ST_AUTH}, bark, sent)
    assert rc == 1 and len(bark.calls) == 1 and len(sent) == 1
    assert "bin/account-token mint dead" in sent[0] and "Bark push failed" in sent[0]


# ───────────────────────── Recovery notices (automatic recovery goes to the digest; a confirmation is pushed only if the owner replaced the token) ─────────────────────────
def _digest(monkeypatch, ok=True):
    rows = []

    class _N(fakehost.FakeNotifier):
        def digest(self, text, *, event, source, path=None):
            if not ok:
                raise OSError("digest ledger cannot be written (test)")
            row = {"event": event, "text": text, "source": source}
            rows.append(row)
            return row
    fakehost.provide(monkeypatch, notifier=_N())
    return rows


def _swap_token(tmp_path, acct, tok):
    """Simulates the owner replacing the token with `account-token mint` (local file, NAS switch off)."""
    (tmp_path / "home" / ("." + acct) / ".oauth-token").write_text(tok + "\n", encoding="utf-8")


def test_same_token_recovering_goes_to_the_digest_once_not_a_push(tmp_path, monkeypatch):
    """The same token works again (not replaced by the owner) = automatic recovery -> only into the daily digest.
    Break: automatic recovery still pushes Bark / recovery recorded again every day / accounts that were always fine also recorded -> red."""
    _home(tmp_path, monkeypatch, claude=TOK_A, other=TOK_B)
    bark, sent, digest = _Rec(), [], _digest(monkeypatch)
    _run({TOK_A: H.ST_AUTH, TOK_B: H.ST_OK}, bark, sent)
    assert len(bark.calls) == 1
    _run({TOK_A: H.ST_OK, TOK_B: H.ST_OK}, bark, sent)
    assert len(bark.calls) == 1, "automatic recovery must not be pushed"
    assert len(digest) == 1 and digest[0]["event"] == "fault_recovered"
    assert "claude: was auth_failed" in digest[0]["text"] and "other" not in digest[0]["text"]
    _run({TOK_A: H.ST_OK, TOK_B: H.ST_OK}, bark, sent)
    assert len(bark.calls) == 1 and len(digest) == 1
    assert len(sent) == 1 and "Step-by-step guide" in sent[0], "Lark only has the guide from when it broke; automatic recovery is not pushed"


def test_recovery_after_owner_swapped_the_token_is_pushed_as_a_confirmation(tmp_path, monkeypatch):
    """The owner minted a new token per the alert (fingerprint changed) -> push one "recovered" confirmation; not into the digest.
    Break: everything goes to the digest regardless of source (owner gets no confirmation) / the fingerprint ledger records "the latest" instead of "at first failure" -> red."""
    _home(tmp_path, monkeypatch, claude=TOK_A)
    bark, sent, digest = _Rec(), [], _digest(monkeypatch)
    _run({TOK_A: H.ST_AUTH}, bark, sent)
    _run({TOK_A: H.ST_AUTH}, bark, sent)              # still broken the next day (throttled, not pushed again)
    _swap_token(tmp_path, "claude", TOK_B)
    _run({TOK_B: H.ST_OK}, bark, sent)
    rec = bark.calls[-1]
    assert "recovered" in rec["title"] and "claude" in rec["title"]
    assert "recovered after you replaced the token" in rec["body"] and "was auth_failed" in rec["body"]
    assert digest == []


def test_manual_swap_counts_even_if_the_new_token_needed_a_day_to_work(tmp_path, monkeypatch):
    """The new token the owner minted still fails the check that day and only works the next day -- still the owner's action taking effect -> push a confirmation.
    Break: the fingerprint ledger records "the latest" (B) instead of "at first failure" (A) -> the third tick judges it automatic and sends it to the digest, red."""
    _home(tmp_path, monkeypatch, claude=TOK_A)
    bark, sent, digest = _Rec(), [], _digest(monkeypatch)
    _run({TOK_A: H.ST_AUTH}, bark, sent)
    _swap_token(tmp_path, "claude", TOK_B)
    _run({TOK_B: H.ST_AUTH}, bark, sent)
    _run({TOK_B: H.ST_OK}, bark, sent)
    assert digest == [] and "recovered after you replaced the token" in bark.calls[-1]["body"]


def test_quota_counts_as_recovered_not_as_failure(tmp_path, monkeypatch):
    """Break: quota treated as invalid and kept being reported / not counted as recovery -> red (by design, quota does not count as invalid)."""
    _home(tmp_path, monkeypatch, claude=TOK_A)
    bark, sent, digest = _Rec(), [], _digest(monkeypatch)
    _run({TOK_A: H.ST_AUTH}, bark, sent)
    _run({TOK_A: H.ST_QUOTA}, bark, sent)
    assert len(bark.calls) == 1 and len(digest) == 1 and "claude" in digest[0]["text"]


def test_recovery_that_could_not_be_delivered_is_retried_next_check(tmp_path, monkeypatch):
    """Digest cannot be recorded -> fall back to a push; push also fails -> keep it in the ledger and report next time.
    Break: when the recovery cannot be pushed (both Bark and DM fail) it is deleted from the ledger -> never reported again -> red."""
    _home(tmp_path, monkeypatch, claude=TOK_A)
    sent = []
    _run({TOK_A: H.ST_AUTH}, _Rec(), sent)
    _digest(monkeypatch, ok=False)

    def dead_send(text):
        raise OSError("larkx unreachable")
    C.run_check(_args(), health=lambda t: {"state": H.ST_OK, "detail": "", "rc": 0},
                send=dead_send, bark=_Rec(ok=False))
    bark = _Rec()
    _run({TOK_A: H.ST_OK}, bark, sent)
    assert len(bark.calls) == 1 and "recovered" in bark.calls[0]["title"]


def test_without_notify_the_open_ledger_is_untouched(tmp_path, monkeypatch):
    """Break: the owner running the check once by hand without --notify eats the "pending recovery" -> the cron run records no recovery -> red."""
    _home(tmp_path, monkeypatch, claude=TOK_A)
    bark, sent, digest = _Rec(), [], _digest(monkeypatch)
    _run({TOK_A: H.ST_AUTH}, bark, sent)
    quiet = type("A", (), {"account": None, "notify": False})()
    C.run_check(quiet, health=lambda t: {"state": H.ST_OK, "detail": "", "rc": 0}, send=sent.append, bark=bark)
    assert len(bark.calls) == 1 and digest == []
    _run({TOK_A: H.ST_OK}, bark, sent)
    assert len(digest) == 1 and "claude" in digest[0]["text"]


def test_split_check_recovered_only_counts_a_changed_fingerprint_as_manual():
    """Pure predicate. Break: no recorded fingerprint (old ledger) / the NAS store key / unchanged fingerprint also counted as manual -> red."""
    rec = ["a", "b", "c", C.STORE_KEY, "d"]
    prev = {"a": "fp1", "b": "fp1", C.STORE_KEY: "", "d": ""}
    now = {"a": "fp2", "b": "fp1", "c": "fp9", "d": ""}
    assert C.split_check_recovered(rec, prev, now) == (["a"], ["b", "c", C.STORE_KEY, "d"])


