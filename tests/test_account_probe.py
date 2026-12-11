"""Unit tests for lib/agentkit/probe.py -- drift guard for the account-switch verdict.

Pins several `claude -p /usage` / reply-probe outputs and locks the two-step verdict:
  - reply matches a rate-limit word → unusable (even if /usage yields nothing; a rate-limited account returns only the footer).
  - reply non-zero → unusable.
  - /usage healthy (session/week within thresholds) → usable.
  - session > threshold / week > threshold → switch.
  - /usage returns only the cost footer (no percentages) but reply ok → usable (exactly the shape measured on a real
    claude_all account).

Run (from the repo root): python -m pytest tests/test_account_probe.py -q  |  python tests/test_account_probe.py
"""
from __future__ import annotations

import os
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_LIB = os.path.join(_REPO_ROOT, "src")
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

from model_accounts import probe  # noqa: E402

# Real sample (the /usage panel shape measured on a MacBook)
USAGE_HEALTHY = (
    "Current session: 16% used · resets Jun 28 at 12:59am (America/Los_Angeles)\n"
    "Current week (all models): 70% used · resets Jun 30 at 5:59am\n"
    "Current week (Sonnet only): 0% used\n"
)
# Measured on a rate-limited account: /usage returns only the cost footer, no panel, no rate-limit words
USAGE_FOOTER = (
    "Total cost:            $0.0000\n"
    "Total duration (API):  0s\n"
    "Usage:                 0 input, 0 output, 0 cache read, 0 cache write\n"
)
REPLY_OK = "ok"
REPLY_LIMITED = "You've hit your session limit · resets 9:40pm (America/Los_Angeles)"


def _check(cond, msg):
    if not cond:
        raise AssertionError(msg)


def test_parse_usage():
    s, w = probe.parse_usage(USAGE_HEALTHY)
    _check((s, w) == (16, 70), f"parse_usage healthy → {(s, w)}")
    _check(probe.parse_usage(USAGE_FOOTER) == (None, None), "footer should yield nothing")
    _check(probe.parse_usage("") == (None, None), "empty text should give (None,None)")


def test_rate_limited():
    _check(probe.is_rate_limited(REPLY_LIMITED), "session limit should count as rate-limited")
    _check(not probe.is_rate_limited(REPLY_OK), "ok should not count as rate-limited")


#: Banner text captured verbatim on real machines (2026-08-12, one from each of two machines; **do not edit** -- they are the whole value of this lock).
REAL_BANNERS = (
    "You've hit your session limit · resets 5pm (America/Los_Angeles)",
    "You've hit your weekly limit · resets Aug 16 at 4pm (America/Los_Angeles)",
)


def test_weekly_limit_banner_is_rate_limited():
    """Load-bearing (a gap found on a real machine): the **weekly** rate-limit banner must be recognized too.

    One machine's `~/.claude` actually returned this line + rc=1; the old word list only had a hard-coded `hit your limit`
    (no word allowed in between) → not recognized → degraded to `probe call failed rc=1` → `quota_state` said **unknown**,
    treating an account **confirmed out of quota** as "no idea", which wasted a blind-try switch (losing session context and
    still rate-limited after switching).
    ⛔ Mutation-tested: change `hit your(?:\\s+\\w+)?\\s+limit` back to `hit your limit` → this goes red."""
    from model_accounts import failover as F
    for b in REAL_BANNERS:
        _check(probe.is_rate_limited(b), f"real banner not recognized as rate-limited: {b!r}")
        v = probe.decide(reply_out=b, reply_rc=1, usage_out=USAGE_FOOTER)
        _check(v["usable"] is False and v["reason"] == "rate limit hit", f"{b!r} → {v}")
        _check(F.quota_state({**v, "reply_probe": True}) == F.QUOTA_EXHAUSTED,
               f"confirmed out of quota must be exhausted (not unknown): {b!r}")


def test_real_banner_samples_agree_with_ratelimit():
    """Note: drift lock: on the same real banner, the **probe word list** and the `accounts.ratelimit` criteria must not
    disagree.

    Each has its reason to exist (the probe's is high-recall and includes overloaded; ratelimit's guards against false
    positives in prose), so they are **not merged**; but on the intersection of real banners they must agree -- this gap was
    exactly them drifting apart there."""
    from model_accounts import ratelimit as RL
    for b in REAL_BANNERS:
        _check(probe.is_rate_limited(b) and RL.is_rate_limited(b) and RL.is_rate_limit_banner(b),
               f"all three criteria must agree on a real banner: {b!r}")


def test_decide_healthy_usable():
    v = probe.decide(reply_out=REPLY_OK, reply_rc=0, usage_out=USAGE_HEALTHY)
    _check(v["usable"] is True, f"a healthy account should be usable: {v}")
    _check(v["session_pct"] == 16 and v["week_pct"] == 70, f"percentages should be parsed: {v}")


def test_decide_rate_limited_unusable():
    v = probe.decide(reply_out=REPLY_LIMITED, reply_rc=0, usage_out=USAGE_FOOTER)
    _check(v["usable"] is False and "rate limit" in v["reason"], f"a rate-limited account should be switched away from: {v}")


def test_decide_reply_failed_unusable():
    v = probe.decide(reply_out="", reply_rc=124, usage_out="")
    _check(v["usable"] is False and "rc=124" in v["reason"], f"a failed probe should mean switch: {v}")


def test_decide_session_over_threshold():
    usage = "Current session: 96% used\nCurrent week (all models): 50% used\n"
    _check(probe.decide(reply_out=REPLY_OK, reply_rc=0, usage_out=usage)["usable"] is False, "session 96>95 should switch")
    usage95 = "Current session: 95% used\nCurrent week (all models): 50% used\n"
    _check(probe.decide(reply_out=REPLY_OK, reply_rc=0, usage_out=usage95)["usable"] is True, "session 95 is not >95, should be usable")


def test_decide_week_over_threshold():
    usage = "Current session: 10% used\nCurrent week (all models): 98% used\n"
    _check(probe.decide(reply_out=REPLY_OK, reply_rc=0, usage_out=usage)["usable"] is False, "week 98>97 should switch")


# ── 2026-08-16: per-axis numbers + "unreadable" must not look like "has headroom" ──
#: Verbatim `/usage` cache from a real mac (claude_all, 2026-08-16). **Do not edit**: the per-model weekly axis was discovered here.
REAL_PANEL_20260816 = (
    "You are currently using your subscription to power your Claude Code usage\n"
    "\n"
    "Current session: 1% used · resets Aug 16 at 8:59pm (America/Los_Angeles)\n"
    "Current week (all models): 94% used · resets Aug 18 at 5:59am (America/Los_Angeles)\n"
    "Current week (Fable): 0% used\n"
)


def test_parse_usage_axes_keeps_the_per_model_week_axis_separate():
    """Load-bearing: **every** weekly axis on the panel must be extracted, and kept **separate** from the session quota.

    The old implementation only recognized `(all models)` → an exhausted **per-model** weekly quota was invisible to the
    criterion, and the weekly quota is exactly the kind switching cannot fix.
    ⛔ Mutation-tested: change the `_WEEK_ANY_RE` finditer back to only taking `(all models)` → this goes red."""
    a = probe.parse_usage_axes(REAL_PANEL_20260816)
    _check(a["session"] == 1, f"session quota should be 1: {a}")
    _check(a["week_all"] == 94, f"weekly quota (all models) should be 94: {a}")
    _check(a["week_models"] == {"Fable": 0}, f"per-model weekly axis should be listed separately: {a}")
    b = probe.parse_usage_axes(USAGE_HEALTHY)
    _check(b["week_models"] == {"Sonnet only": 0}, f"another real sample: {b}")
    _check(probe.parse_usage(REAL_PANEL_20260816) == (1, 94), "the legacy two-main-axes result must not drift")


def test_describe_axes_writes_unknown_never_a_made_up_number():
    """Load-bearing (a 2026-08-16 requirement): an unreadable axis says "unknown", **never** 0%/100%/None%."""
    blind = probe.describe_axes(probe.parse_usage_axes(USAGE_FOOTER))
    _check(probe.UNKNOWN in blind and "None" not in blind, f"footer → {blind}")
    _check("0%" not in blind and "100%" not in blind, f"an unreadable axis was filled with a number: {blind}")
    known = probe.describe_axes(probe.parse_usage_axes(REAL_PANEL_20260816))
    _check("session quota=1% used" in known and "weekly quota(all models)=94% used" in known, known)
    _check("weekly quota(Fable)=0% used" in known, f"the per-model weekly axis must be reported too: {known}")


def test_no_usage_data_reason_does_not_read_like_headroom():
    """Load-bearing (the root cause of the whole thing; the 2026-08-16 20:26 log line, translated verbatim):

        probe found quota: claude still has quota (usable (session=None% week=None%))

    Both percentages are None = not a single headroom number was read, yet the line reads like "probed, has headroom".
    The final reason now says only what we actually know.
    ⛔ Mutation-tested: change `NO_USAGE_REASON` back to `usable (session=None% week=None%)` → this goes red."""
    v = probe.decide(reply_out=REPLY_OK, reply_rc=0, usage_out=USAGE_FOOTER)
    _check(v["reason"] == probe.NO_USAGE_REASON, f"the final reason drifted: {v}")
    _check("None" not in v["reason"], f"the reason must not contain None: {v}")
    _check(not v["reason"].startswith("usable"), f"with zero headroom evidence it must not start with \"usable\": {v}")
    _check(v["usable"] is True, "the verdict itself is unchanged (no negative evidence) -- the wording changed, not the criterion")


def test_per_model_week_over_threshold_is_caught():
    """Load-bearing: a per-model weekly quota over the threshold must also mean unusable -- the old implementation was
    **completely blind** to it (being blind there is the most expensive failure)."""
    usage = ("Current session: 10% used\n"
             "Current week (all models): 50% used\n"
             "Current week (Opus): 96% used\n")
    v = probe.decide(reply_out=REPLY_OK, reply_rc=0, usage_out=usage, week_max=90)
    _check(v["usable"] is False and "Opus" in v["reason"], f"Opus weekly quota 96>90 should be unusable: {v}")
    _check(v["week_models"] == {"Opus": 96}, f"per-model axes must be returned: {v}")


def test_decide_footer_but_reply_ok_usable():
    # If step 1 did not stop it (reply ok, rc 0) but /usage returns only the footer → no % → usable (step 1 proved it runs)
    v = probe.decide(reply_out=REPLY_OK, reply_rc=0, usage_out=USAGE_FOOTER)
    _check(v["usable"] is True, f"footer + reply ok should be usable: {v}")


def test_cli_exit_codes(tmp_path):
    import subprocess
    rf = tmp_path / "r"
    uf = tmp_path / "u"

    def run():
        return subprocess.run([sys.executable, "-m", "model_accounts.probe", "--reply-file", str(rf), "--reply-rc", "0",
                               "--usage-file", str(uf)], env={**os.environ, "PYTHONPATH": _LIB},
                              capture_output=True, text=True)
    # usable sample → exit 0
    rf.write_text(REPLY_OK)
    uf.write_text(USAGE_HEALTHY)
    p = run()
    _check(p.returncode == 0, f"healthy sample: CLI should exit 0, got {p.returncode}: {p.stdout}{p.stderr[-800:]}")
    # rate-limited sample → exit 1
    rf.write_text(REPLY_LIMITED)
    p = run()
    _check(p.returncode == 1, f"rate-limited sample: CLI should exit 1, got {p.returncode}: {p.stdout}{p.stderr[-800:]}")


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n✅ all {len(fns)} account-probe tests passed")
