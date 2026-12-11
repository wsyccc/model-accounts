# -*- coding: utf-8 -*-
"""Regression locks for automatic account switching on rate limits (2026-08-08).

## What it fixes
Each of three machines has two accounts (`claude` / `claude_all`). But `accounts.balance` picks an account **only when a
new session is created** (its own docstring says "an existing session is resumed as-is, the account is fixed, never
re-picked"). So when a run hit a rate limit halfway through, both watchers simply **waited**:

    p1 PR#1323 rate-limited, waiting until 2026-08-06T05:02:00+00:00 before responding (round not counted)

while the other account was often completely fresh -- hours wasted. Now: **rate limit → probe the other account → switch
if it has quota**.

## Three load-bearing invariants (each locked below)
1. **Switch only on a real rate limit, not on transient overload** -- overload waits only 5 minutes, while switching loses
   the session context; losing context over a blip is a bad trade.
2. **A switch must clear session_id** -- sessions are stored per config dir and `--resume` cannot cross dirs. Not clearing =
   the new account resumes with the old dir's session id, which is guaranteed to fail, and the failure looks like "yet
   another exit≠0", very hard to trace.
3. **Ping-pong prevention** -- the account we switch to may also be rate-limited; accounts tried are recorded per
   rate-limit event, and once all are tried we just wait.
"""
from __future__ import annotations

import os
import sys

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_REPO, "src"))

from model_accounts import failover as F  # noqa: E402
from model_accounts import ratelimit as _RLIB  # noqa: E402  single source of truth for BACKOFF_KEY (do not hand-write the literal in asserts)

_RL = "Claude usage limit reached. Your limit will reset at 5:02am (UTC)."
_OVERLOAD = "API Error: 529 overloaded_error"


# ── usable(): what counts as "this account is still usable" ──────────────────
@pytest.mark.parametrize("d,want", [
    ({"ok": True, "reason": "usable (session=10% week=20%)", "session_pct": 10, "week_pct": 20}, True),
    # Note: the measured shape when claude_all hits its weekly quota
    ({"ok": None, "reason": "current week(all) 100% > 90%", "session_pct": 0, "week_pct": 100}, False),
    ({"ok": False, "reason": "rate-limited"}, False),
    ({"ok": None, "reason": "rate limit reached"}, False),
    # Note: semantics tightened 2026-08-11: usage not parseable = **cannot tell**, no longer "usable" (see the quota_state group below)
    ({"ok": None, "reason": "usable (session=None% week=None%)", "session_pct": None, "week_pct": None}, False),
    (None, False),
])
def test_usable_judgement(d, want):
    assert F.usable(d) is want


# ── 4. three probe states: has quota / no quota / **cannot tell** (design decision 2026-08-11) ──
#
#   Origin (seen on a real machine, the same shape ≥3 times in one night; log lines translated):
#     19:22:25 p4 rate-limited @working self-heal → switched claude_all → claude (claude still has quota (usable (session=None% week=None%)))
#     19:22:25 p4 working self-heal resume hit rate limit / overload, pausing then retrying   ← rate-limited again **in the same second**
#   Both percentages are None = no quota data was obtained at all, yet it concluded "still has quota" → switch-spinning + DM spam.
#   The root cause was reproduced on a mac: `/usage` for the `~/.claude` config dir **returns only the cost footer** (no panel),
#   and with `reply_probe=False` step 1's `reply_out='ok'` is hard-coded -- both evidence sources are empty.
@pytest.mark.parametrize("d,want", [
    # positive evidence → available
    ({"usable": True, "reason": "usable (session=0% week=23%)", "session_pct": 0, "week_pct": 23,
      "reply_probe": False}, F.QUOTA_AVAILABLE),
    ({"ok": True, "reason": "usable"}, F.QUOTA_AVAILABLE),                     # an injected probe says ok outright
    ({"usable": True, "reason": "usable (session=None% week=None%)", "session_pct": None,
      "week_pct": None, "reply_probe": True}, F.QUOTA_AVAILABLE),              # the reply probe really ran and answered
    # negative evidence → exhausted
    ({"usable": False, "reason": "current week(all) 100% > 90%", "session_pct": 0, "week_pct": 100},
     F.QUOTA_EXHAUSTED),
    ({"usable": False, "reason": "rate limit hit"}, F.QUOTA_EXHAUSTED),
    ({"usable": False, "reason": "current session 96% > 95%", "session_pct": 96}, F.QUOTA_EXHAUSTED),
    ({"ok": False, "reason": ""}, F.QUOTA_EXHAUSTED),
    # Load-bearing: zero evidence → unknown (**never** available)
    ({"usable": True, "reason": "usable (session=None% week=None%)", "session_pct": None,
      "week_pct": None, "reply_probe": False}, F.QUOTA_UNKNOWN),
    # A probe that **did not run** (timeout / claude not found) also means "no idea", not "no quota" -- judging it exhausted
    # would leave a machine with a broken claude install **never** able to switch, with logs that read like a real quota
    # exhaustion.
    ({"usable": False, "reason": "probe call failed rc=124", "session_pct": None, "week_pct": None},
     F.QUOTA_UNKNOWN),
    (None, F.QUOTA_UNKNOWN),
    ("not a dict", F.QUOTA_UNKNOWN),
])
def test_quota_state_three_way(d, want):
    assert F.quota_state(d) == want


#: Sample probe result where "both evidence sources are empty". **The reason must match the real producer verbatim** (the next
#: lock checks it) -- once a hand-written sample drifts, this whole group is testing a shape that does not exist in reality.
_BLIND = {"usable": True, "reason": "quota unreadable (session / weekly quota both unknown)",
          "session_pct": None, "week_pct": None, "week_models": {}, "reply_probe": False}


def test_blind_sample_is_exactly_what_the_real_producer_emits():
    """Note: drift lock: the reason of the hand-written `_BLIND` above must == the real output of `probe.decide` on the same input.

    Before 2026-08-16 it was `usable (session=None% week=None%)` -- which reads like "probed, has headroom" when actually
    "not a single headroom number was read". Changing the sample but not the producer (or vice versa) must go red at once."""
    from model_accounts import probe as P
    real = P.decide(reply_out="ok", reply_rc=0,
                    usage_out="Total cost: $0.0000\nUsage: 0 input, 0 output\n")
    assert _BLIND["reason"] == real["reason"] == P.NO_USAGE_REASON, (real, _BLIND)


def test_blind_probe_is_still_not_evidence_of_headroom(monkeypatch):
    """Load-bearing (the criterion side of item 4, **not weakened by the 2026-08-12 "try once" rule**): a probe returning
    `None%` must still **not** be judged "still has quota" -- it is `unknown`, not `available`.

    Mutation-tested: change the final `return QUOTA_UNKNOWN` of `quota_state` to `QUOTA_AVAILABLE` → this goes red
    (and `test_available_beats_blind` below goes red too: blind-try and real-switch wording would merge)."""
    assert F.quota_state(_BLIND) == F.QUOTA_UNKNOWN
    assert F.usable(_BLIND) is False


def test_unknown_buys_exactly_one_blind_try(monkeypatch):
    """Load-bearing (2026-08-12): `unknown` → **may be tried once** (previously = never switch; three pods idled for 70 minutes).

    The audit trail must still be distinguishable from "probed, definitely no quota", and carry the probe's own words."""
    _accounts(monkeypatch, ["claude_all", "claude"])
    r = F.pick_failover({"account": "claude_all"}, probe_fn=lambda a: _BLIND)
    assert r["switched"] is True and r["account"] == "claude", r
    assert r["blind"] is True, "a blind try must identify itself, or one successful blind try hides 'the probe is blind' forever"
    assert "quota cannot be determined" in r["reason"], "'cannot tell' must be worded differently from 'probed, no quota'"
    assert _BLIND["reason"] in r["reason"], "the audit trail must carry the probe's own words (or we can't tell which leg is blind)"


def test_blind_try_happens_at_most_once_per_event(monkeypatch):
    """Load-bearing (the **bound** in item 2, preventing a regression to switch-spinning): within one rate-limit event each
    account is tried only once.

    The second time (hitting the limit again as the new account) must fall back to "wait per the banner", and the wording must
    name it as **blind-tried**.
    Note: mutation-tested: remove the two bookkeeping lines `tried[cur]=now` / `tried.setdefault(account, now)` in
      `apply_switch` → this goes red (the second time switches back = spinning)."""
    _accounts(monkeypatch, ["claude_all", "claude"])
    st = {"account": "claude_all", "session_id": "sid"}
    r1 = F.pick_failover(st, probe_fn=lambda a: _BLIND)
    assert r1["switched"] and r1["blind"]
    F.apply_switch(st, r1["account"], blind=r1["blind"], home="/h")
    assert set(st["account_tried"]) == {"claude_all", "claude"}, st
    assert set(st[F.BLIND_TRIED_KEY]) == {"claude"}, "the blind-try ledger records only the account blind-tried"

    r2 = F.pick_failover(st, probe_fn=lambda a: _BLIND)   # the new account is rate-limited too
    assert r2["switched"] is False and r2["account"] is None, "a second blind try within the same event = spinning"
    assert "have not reset yet" in r2["reason"] and "blind-tried once, still rate-limited" in r2["reason"], r2["reason"]


def test_exhausted_never_gets_a_blind_try(monkeypatch):
    """Load-bearing (a hard rule): **probed, definitely no quota** never takes part in blind tries -- a known fact; trying is pure waste."""
    _accounts(monkeypatch, ["claude_all", "claude"])
    r = F.pick_failover({"account": "claude_all"},
                        probe_fn=lambda a: {"usable": False, "reason": "current week(all) 100% > 90%",
                                            "session_pct": 0, "week_pct": 100})
    assert r["switched"] is False and r["blind"] is False, r
    assert "probe found no quota" in r["reason"], "four-way audit: this must say 'probed, no quota', not be mixed up with 'cannot tell'"


def test_available_beats_blind(monkeypatch):
    """Priority (load-bearing): an account with positive evidence always beats a blind try; never let an unknown account push out a good one."""
    _accounts(monkeypatch, ["claude_all", "claude", "claude_spare"])
    real = {"usable": True, "reason": "usable (session=0% week=23%)", "session_pct": 0,
            "week_pct": 23, "reply_probe": False}
    r = F.pick_failover({"account": "claude_all"},
                        probe_fn=lambda a: _BLIND if a == "claude" else real)
    assert r["account"] == "claude_spare" and r["blind"] is False, r
    assert "probe found quota" in r["reason"], r["reason"]


def test_real_headroom_still_switches(monkeypatch):
    """Load-bearing, reverse direction (no collateral damage): usage really read and under the limit → switch as usual.
    The item-4 fix **must not** degrade into "cannot tell, so never switch" -- that would idle even when spare quota exists."""
    _accounts(monkeypatch, ["claude_all", "claude"])
    real = {"usable": True, "reason": "usable (session=0% week=23%)",
            "session_pct": 0, "week_pct": 23, "reply_probe": False}
    r = F.pick_failover({"account": "claude_all"}, probe_fn=lambda a: real)
    assert r["switched"] and r["account"] == "claude"


def test_default_probe_really_asks_the_account_we_run_as(monkeypatch, tmp_path):
    """Load-bearing (2026-08-12, learned from a disproven fix): the switch probe **must** use `reply_probe=True`.

    Why not the zero-token `/usage` path: with a token injected, `/usage` **does not render the panel** → on machines with
    `.oauth-token` it is structurally always "cannot tell" → never switches (the 70-minute idle incident); while "probe the
    panel without injecting the token" reads **a different identity's** quota (evidence: same config dir, with the token it
    returns `hit your session limit`, without it `OK`) -- switching on that = confidently making the wrong decision.
    ⛔ Mutation-tested: change `reply_probe` in `default_probe` back to False → this goes red."""
    from model_accounts import balance as B
    seen = {}

    def _fake_probe_account(account, **kw):
        seen.update(kw); seen["account"] = account
        return {"usable": True, "reason": "usable (session=None% week=None%)",
                "session_pct": None, "week_pct": None, "reply_probe": kw.get("reply_probe")}

    monkeypatch.setattr(B, "probe_account", _fake_probe_account)
    monkeypatch.delenv("ACCOUNT_FAILOVER", raising=False)   # conftest seals it to 0; this test needs it on to get there
    v = F.default_probe("claude_all", env={}, home=str(tmp_path))
    assert seen["reply_probe"] is True, f"the probe must really send a message (same auth path): {seen}"
    # Note: really sent + this account answered = positive evidence → available (exactly the third positive evidence in quota_state)
    assert F.quota_state(v) == F.QUOTA_AVAILABLE, v


def test_real_probe_account_reports_whether_step1_actually_ran(monkeypatch, tmp_path):
    """Load-bearing (review finding R1 MF3): `reply_probe` is one of the three positive pieces of evidence for `quota_state`
    to judge available, but its **only producer** is `balance.probe_account` -- the pure function only ever saw hand-written
    fake dicts, with **zero contract locks** against the producer. Measured: changing `reply_probe=bool(reply_probe)` in
    `probe_account` to `reply_probe=True` left all 253 test files **green**, while `pick_failover` reproduced the incident
    line verbatim: "claude still has quota (usable (session=None% week=None%))".

    This test goes through the **real** `probe_account` with a real stub, reproducing the real-mac shape: `/usage` returns
    only the cost footer (no panel).
    Note: since 2026-10-27 the legacy path runs only with "fallback valve open + this account has no setup-token" -- this
      test builds exactly that; accounts with a token use the quota headers, and their "zero evidence → cannot tell" is
      locked in `tests/test_account_quota_probe.py`."""
    from model_accounts import balance as B
    FOOTER = ("Total cost:            $0.0000\n"
              "Total duration (API):  0s\n"
              "Usage:                 0 input, 0 output, 0 cache read, 0 cache write\n")
    calls = []

    def _fake_run(account, args, **kw):
        calls.append(list(args))
        return (FOOTER, 0)
    monkeypatch.setattr(B, "_run_claude", _fake_run)
    monkeypatch.setenv("HARNESS_CLAUDE_LOGIN_FALLBACK", "on")
    (tmp_path / ".claude").mkdir()        # a config dir without a setup-token (probed only with the fallback valve open)
    # honor_reserve=False: this locks the final shape of `decide`; the reserve line registered for claude would first turn
    # "weekly quota unreadable" into cannot-tell (`tests/test_reserve.py`)
    v = B.probe_account("claude", reply_probe=False, session_max=90, week_max=90,
                        model="opus[1m]", timeout=5, home=str(tmp_path), usage_cache=None, ttl=0, now=0,
                        honor_reserve=False)
    assert calls == [["/usage"]], "with reply_probe=False step 1 never ran (which is exactly why it cannot count as evidence)"
    assert v["reply_probe"] is False, "if it did not run, it must honestly say so"
    assert (v["session_pct"], v["week_pct"]) == (None, None)
    assert v["usable"] is True, "premise unchanged: decide still ends with usable=True on this input (it doesn't know step 1 was fake)"
    assert F.quota_state(v) == F.QUOTA_UNKNOWN, "real producer → real criterion: must be 'cannot tell', not 'has quota'"


def test_real_probe_account_marks_the_reply_leg_when_it_did_run(monkeypatch):
    """Note: symmetric lock: when the reply probe **really ran** (the rate-limit short-circuit path) it must honestly be True --
    otherwise an always-False implementation would pass the previous test too, needlessly downgrading "usable per the reply
    probe" to "cannot tell"."""
    from model_accounts import balance as B
    monkeypatch.setattr(B, "_run_claude",
                        lambda a, args, **kw: ("You've hit your session limit", 0))
    v = B.probe_account("claude", reply_probe=True, session_max=90, week_max=90,
                        model="opus[1m]", timeout=5, home="/h", usage_cache=None, ttl=0, now=0)
    assert v["reply_probe"] is True and v["usable"] is False
    assert F.quota_state(v) == F.QUOTA_EXHAUSTED


# ── 5. wording must match the **evidence strength** (2026-08-16; the root cause of the whole thing) ──
#
#   A real log line from a pod at 20:26 (translated verbatim):
#     p1 rate-limited @resume → **switched claude_all → claude** (probe found quota: claude still has quota (usable (session=None% week=None%)))
#   `quota_state` judging available was **not** wrong in itself (the reply probe really ran and the account really answered =
#   positive evidence); what was wrong was **calling "can reply right now" "has quota"**. Shortly after, that pod's
#   design-review subagent hit the weekly quota cap.
#   ⇒ Switch anyway (better than nothing), but logs / DMs must not claim more than the evidence.
_FOOTER = ("Total cost:            $0.0000\n"
           "Total duration (API):  0s\n"
           "Usage:                 0 input, 0 output, 0 cache read, 0 cache write\n")
_PANEL = ("Current session: 1% used · resets Aug 16 at 8:59pm\n"
          "Current week (all models): 57% used · resets Aug 18 at 5:59am\n")


def _real_decision(usage_out):
    """Build the probe result via the **real** `probe.decide` (a hand-written fake dict fools the criterion, not the producer)."""
    from model_accounts import probe as P
    v = P.decide(reply_out="OK", reply_rc=0, usage_out=usage_out)
    v["reply_probe"] = True                 # the reply probe really ran (= what `probe_account` honestly reports)
    return v


def test_reply_only_evidence_is_never_called_headroom(monkeypatch):
    """Load-bearing: only "can reply" was observed (not a single headroom number read) → must **not** say "probe found quota".

    ⛔ Mutation-tested: change the available branch of `pick_failover` back to a hard-coded
      `"probe found quota: %s still has quota (%s)"` (or make `evidence` always return `EV_USAGE`) → this goes red."""
    _accounts(monkeypatch, ["claude_all", "claude"])
    r = F.pick_failover({"account": "claude_all"}, probe_fn=lambda a: _real_decision(_FOOTER))
    assert r["switched"] is True and r["account"] == "claude", r
    assert r["evidence"] == F.EV_REPLY and r["label"] == F.LABEL_WEAK, r
    assert "probe found quota" not in r["reason"], (
        "saying 'has quota' with zero headroom evidence = printing can't-tell as all-clear: %s" % r["reason"])
    assert "only confirmed" in r["reason"] and "quota unreadable" in r["reason"], r["reason"]
    assert F.WEEK_UNKNOWN_NOTE in r["reason"], "must point out: switching cannot fix the weekly quota"


def test_panel_evidence_still_says_headroom_and_shows_both_axes(monkeypatch):
    """Reverse direction (no collateral damage): when the panel is **really read**, still say "probe found quota", and report
    the two axes separately."""
    _accounts(monkeypatch, ["claude_all", "claude"])
    r = F.pick_failover({"account": "claude_all"}, probe_fn=lambda a: _real_decision(_PANEL))
    assert r["evidence"] == F.EV_USAGE and r["label"] == F.LABEL_SWITCH, r
    assert "probe found quota" in r["reason"], r["reason"]
    assert "session quota=1% used" in r["reason"] and "weekly quota(all models)=57% used" in r["reason"], r["reason"]


def test_switch_reason_never_lets_one_axis_stand_in_for_the_other(monkeypatch):
    """Load-bearing (requirement 3): reading the session quota does **not** mean the weekly quota is known -- the axes must
    never stand in for each other.

    ⛔ Mutation-tested: make `describe_axes` fill the weekly slot with `axes["session"]` (or min the two axes into one
      headroom number before printing) → this goes red. Switching fixes the session quota, not the weekly quota; one merged
      number cannot express that difference."""
    _accounts(monkeypatch, ["claude_all", "claude"])
    r = F.pick_failover({"account": "claude_all"},
                        probe_fn=lambda a: _real_decision("Current session: 12% used\n"))
    from model_accounts import probe as P
    assert "session quota=12% used" in r["reason"], r["reason"]
    assert "weekly quota(all models)=%s" % P.UNKNOWN in r["reason"], r["reason"]
    assert r["reason"].count("12%") == 1, "the session number was used as the weekly quota: %s" % r["reason"]


# ── pick_failover: picking an account ────────────────────────────────────────
def _accounts(monkeypatch, names):
    from model_accounts import balance as B
    monkeypatch.setattr(B, "logged_in_accounts", lambda order, home=None: list(names))
    monkeypatch.setattr(B, "env_order", lambda: list(names))


def test_switches_to_the_account_that_still_has_room(monkeypatch):
    """Load-bearing: current account rate-limited + the other has quota → switch to it."""
    _accounts(monkeypatch, ["claude_all", "claude"])
    st = {"account": "claude_all", "session_id": "sid-1"}
    probes = {"claude": {"ok": True, "reason": "usable", "session_pct": 5, "week_pct": 5}}
    r = F.pick_failover(st, probe_fn=lambda a: probes[a])
    assert r["switched"] and r["account"] == "claude"


def test_does_not_switch_when_the_other_is_also_exhausted(monkeypatch):
    _accounts(monkeypatch, ["claude_all", "claude"])
    st = {"account": "claude_all"}
    r = F.pick_failover(st, probe_fn=lambda a: {"ok": None, "reason": "current week(all) 100% > 90%",
                                                "week_pct": 100})
    assert not r["switched"] and r["account"] is None


def test_single_account_machine_has_nowhere_to_go(monkeypatch):
    _accounts(monkeypatch, ["claude"])
    r = F.pick_failover({"account": "claude"}, probe_fn=lambda a: {"ok": True})
    assert r["account"] is None and "is logged in on this machine" in r["reason"]


def test_probe_exception_does_not_explode(monkeypatch):
    """Note: a probing exception must never break rate-limit handling (that would turn "wait a bit" into "the whole round failed").

    Note (2026-08-12): a probe **exception** and a probe returning `None%` are both "no idea" (`QUOTA_UNKNOWN`), so it likewise
      gets one **bounded** blind try (still bounded by `account_tried`), rather than being written off on the spot."""
    _accounts(monkeypatch, ["claude_all", "claude"])

    def _boom(_a):
        raise RuntimeError("probe died")

    st = {"account": "claude_all"}
    r = F.pick_failover(st, probe_fn=_boom)          # **no exception raised**
    assert r["switched"] is True and r["blind"] is True and "probe error" in r["reason"], r
    F.apply_switch(st, r["account"], blind=True, home="/h")
    r2 = F.pick_failover(st, probe_fn=_boom)
    assert r2["switched"] is False, "even if the probe keeps crashing, try only once; no spinning"


# ── apply_switch: side effects of a switch ───────────────────────────────────
def test_switch_clears_session_and_moves_config_dir(monkeypatch):
    """Load-bearing: `session_id` must be cleared and `config_dir` must follow.

    Without clearing the session, the new account would `--resume` with **the old config dir's session id** → guaranteed to
    fail, and the failure looks like "yet another exit≠0", treated as a new fault and very hard to trace.
    """
    _accounts(monkeypatch, ["claude_all", "claude"])
    st = {"account": "claude_all", "config_dir": "/h/.claude_all", "session_id": "sid-1"}
    d = F.apply_switch(st, "claude", home="/h")
    assert st["account"] == "claude"
    assert st["config_dir"] == "/h/.claude"
    assert st["session_id"] == "", "session_id was not cleared"
    assert d["dropped_session"] is True


def test_ping_pong_guard(monkeypatch):
    """Load-bearing: both accounts tried → stop switching back and forth, just wait."""
    _accounts(monkeypatch, ["claude_all", "claude"])
    st = {"account": "claude_all", "session_id": "s"}
    F.apply_switch(st, "claude", home="/h")          # records that both claude_all and claude were tried
    # now hit the rate limit again as claude
    r = F.pick_failover(st, probe_fn=lambda a: {"ok": True, "reason": "usable"})
    assert r["account"] is None and "have not reset yet" in r["reason"]


def test_tried_record_expires(monkeypatch):
    """Note: the tried record expires -- otherwise one rate limit's record would block every future switch."""
    _accounts(monkeypatch, ["claude_all", "claude"])
    st = {"account": "claude_all"}
    F.apply_switch(st, "claude", home="/h", now=0)
    r = F.pick_failover(st, probe_fn=lambda a: {"ok": True, "reason": "usable"},
                        now=F.TRIED_TTL_SEC + 10)
    assert r["switched"], "after expiry a switch should be attempted again"


# ── 6. identity = auth credentials, not the config dir (a 2026-09-06 server-side assistant incident) ──
#
#   Incident shape: an assistant (resident under pm2) injected CLAUDE_CODE_OAUTH_TOKEN from its own .env into subprocesses,
#   which is **a third identity** (different from the tokens of both ~/.claude and ~/.claude_all); the process env also had no
#   CLAUDE_CONFIG_DIR → the old current_account looked only at the config dir and inferred `claude`. Consequence:
#   claude, which actually had 76% of its quota left, was excluded from pick_failover's candidates as "the current account";
#   the only candidate claude_all happened to be full → stuck in no-switch; and the rate limit was charged to claude
#   (locked out for TRIED_TTL, 6 h).
#   Name the Break: current_account regresses to "infer only from CLAUDE_CONFIG_DIR" → (a)(b)(c) all go red.
def test_foreign_env_token_without_config_dir_never_masquerades_as_claude(tmp_path, monkeypatch):
    home = str(tmp_path)
    for acc, tok in (("claude", "tok-claude-own"), ("claude_all", "tok-claude-all-own")):
        d = os.path.join(home, "." + acc)
        os.makedirs(d)
        with open(os.path.join(d, ".oauth-token"), "w", encoding="utf-8") as f:
            f.write(tok + "\n")
    monkeypatch.setenv("ACCOUNT_ORDER", "claude_all claude")
    env = {"CLAUDE_CODE_OAUTH_TOKEN": "tok-third-identity-registered-nowhere"}

    # (a) third-party token + CLAUDE_CONFIG_DIR unset → the identity is neither claude nor any registered account
    ident = F.current_account(env, home)
    assert ident != "claude", "a third-party token inferred as claude = the incident recurs exactly"
    assert ident not in ("claude", "claude_all")

    # (b) the candidates must **include** claude (the account with 76% quota in the incident): it is probed and switched to
    probed = []

    def probe_fn(a):
        probed.append(a)
        if a == "claude":
            return {"ok": True, "usable": True, "session_pct": 24, "week_pct": 20,
                    "reason": "usable (session=24% week=20%)"}
        return {"ok": False, "usable": False, "reason": "rate limit hit"}

    st = {}
    d = F.failover_once(st, "You've hit your session limit · resets 4am (UTC)",
                        probe_fn=probe_fn, home=home, env=env)
    assert "claude" in probed, "claude was never probed = still excluded as the current account"
    assert d["state"] == F.DEC_SWITCHED and d["account"] == "claude", d

    # (c) this rate limit is charged to the env identity (the ident from step a), not wrongly to claude
    assert ident in st["account_tried"], "account_tried did not record the env identity = rate limits still charged to the wrong account"


def test_env_token_matching_a_registered_account_still_resolves_to_it(tmp_path, monkeypatch):
    """Reverse direction (no collateral damage): the injected token **is** a registered account's → the identity is that
    account (the normal watcher / pr-qa shape)."""
    home = str(tmp_path)
    for acc, tok in (("claude", "tok-claude-own"), ("claude_all", "tok-claude-all-own")):
        d = os.path.join(home, "." + acc)
        os.makedirs(d)
        with open(os.path.join(d, ".oauth-token"), "w", encoding="utf-8") as f:
            f.write(tok + "\n")
    monkeypatch.setenv("ACCOUNT_ORDER", "claude_all claude")
    assert F.current_account({"CLAUDE_CODE_OAUTH_TOKEN": "tok-claude-all-own"}, home) == "claude_all"
    assert F.current_account({"CLAUDE_CODE_OAUTH_TOKEN": "tok-claude-own",
                              "CLAUDE_CONFIG_DIR": os.path.join(home, ".claude_all")},
                             home) == "claude", "the token identity must win over the config dir (two quota buckets; trust the token)"
