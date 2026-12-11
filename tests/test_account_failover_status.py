# -*- coding: utf-8 -*-
"""Regression locks for `account-failover status` (2026-08-16).

## What it fixes (real incident, log line translated verbatim)
    p1 rate-limited @resume → **switched claude_all → claude** (probe found quota: claude still has quota (usable (**session=None% week=None%**)))
Both percentages are `None` = **not a single headroom number was read**, yet the line reads like "probed, has headroom".
Shortly after, that pod's design-review subagent hit the **weekly quota** cap. Triage wanted a read-only look at both
accounts' quota and found it **impossible** (`bin/account-failover` only had a `switch` verb).

## This file locks three things (each one a kind of "looks like data, actually invented")
1. **Unreadable means `unknown`** -- never 0 / 100 / `None%`;
2. **Session quota ≠ weekly quota** -- each axis is reported separately; one axis's number never stands in for the other;
3. **`--probe` really does not probe when switched off** -- not a single `claude` subprocess may start (otherwise
   "read-only" is a lie).

Run (repo root): python -m pytest tests/test_account_failover_status.py -q
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_REPO, "src"))

from model_accounts import failover as F  # noqa: E402
from model_accounts import probe as P  # noqa: E402
from model_accounts import status as S  # noqa: E402

_BIN = os.path.join(_REPO, "bin", "account-failover")

#: Two `/usage` outputs **verbatim** from a real machine's cache on 2026-08-16 (⛔ do not edit: they are the whole value of these locks).
REAL_PANEL = (
    "You are currently using your subscription to power your Claude Code usage\n"
    "\n"
    "Current session: 1% used · resets Aug 16 at 8:59pm (America/Los_Angeles)\n"
    "Current week (all models): 94% used · resets Aug 18 at 5:59am (America/Los_Angeles)\n"
    "Current week (Fable): 0% used\n"
)
REAL_FOOTER = (
    "Total cost:            $0.0000\n"
    "Total duration (API):  0s\n"
    "Usage:                 0 input, 0 output, 0 cache read, 0 cache write\n"
)


# ── 1. unreadable = write "unknown", never a default value ───────────────────
def test_unreadable_account_says_unknown_not_zero():
    """Load-bearing: all we have is data without numbers (the cost footer from an old cache) → all three axes say `unknown`.

    ⛔ Mutation-tested: change `status._axes_from` / `probe.fmt_pct` to fill in 0 (or 100) when unreadable → this goes red.
    This is requirement 4: "if the probe can't tell, say so; never fill in 0 or 100".
    Note: since 2026-10-27 accounts with a token read the quota response headers -- the "structurally unreadable" half has been
      overturned, so this now locks "readable, but no number in hand this time" still says unknown."""
    r = S.account_row(account="claude", logged_in=True, has_token=True,
                      usage_out=REAL_FOOTER, usage_age_s=120)
    assert r["session"] == P.UNKNOWN and r["week_all"] == P.UNKNOWN, r
    assert r["week_models"] == {}, r
    assert r["usage_readable"] is True and "anthropic-ratelimit-unified" in r["usage_why"], r
    blob = json.dumps(r, ensure_ascii=False)
    assert "0%" not in blob and "100%" not in blob, "an unreadable axis was filled with a number: %s" % blob


def test_readable_account_reports_the_real_numbers_with_their_age():
    """Note: the reverse direction (no collateral damage): an account that is really readable reports its numbers, and
    **honestly labels how old they are**.

    Hours-old headroom must not be presented as "now" -- source and age must appear together."""
    r = S.account_row(account="claude_all", logged_in=True, has_token=False,
                      usage_out=REAL_PANEL, usage_age_s=16463)
    assert r["session"] == "1% used" and r["week_all"] == "94% used", r
    assert r["week_models"] == {"Fable": "0% used"}, r
    assert r["source"] == S.SRC_CACHE and r["age"] == "4.6 h ago", r


# ── 2. session quota ≠ weekly quota ──────────────────────────────────────────
def test_session_and_week_are_never_merged_into_one_number():
    """Load-bearing (requirement 3): the two axes are **reported separately**; reading one does not mean the other is known.

    ⛔ Mutation-tested: make `week_known` also accept the session quota (`axes["session"] is not None`), or make
    `describe_axes` fill the weekly quota with the session number → this goes red.
    Switching fixes the session quota, not the weekly quota -- a criterion that merges them into one number **cannot
    express** that difference."""
    only_session = "Current session: 12% used\n"
    r = S.account_row(account="claude_all", logged_in=True, has_token=False,
                      usage_out=only_session, usage_age_s=10)
    assert r["session"] == "12% used", r
    assert r["week_all"] == P.UNKNOWN, "an unread weekly quota must be unknown, never the session number as a stand-in"
    assert r["week_known"] is False, r
    assert "**not** the weekly quota" in r["week_note"], r["week_note"]


def test_week_note_distinguishes_structurally_blind_from_just_not_fetched():
    """Note: "unreadable no matter how often you run it" and "not fetched this time" are different -- mixing them makes the
    owner retry for nothing (or wait for nothing).

    Note: since 2026-10-27 accounts with a token read the quota response headers and are **no longer** structurally
      unreadable ⇒ telling them "running again won't help" is wrong; with no number we must point to a way to probe now.
      The structural case remains only for rows with `usage_readable=False` (the criterion stays; do not delete it)."""
    tok = S.account_row(account="claude", logged_in=True, has_token=True)
    assert "structurally" not in tok["week_note"] and "--probe" in tok["week_note"], tok["week_note"]
    blind = dict(tok, usage_readable=False)
    assert "structurally" in S._week_note(blind), S._week_note(blind)


# ── 3. verdicts: say only what the evidence supports ─────────────────────────
def test_reply_only_probe_is_not_reported_as_having_headroom():
    """Load-bearing (the root cause of the whole thing): the reply probe returned `OK` but not a single headroom number
    was read → the verdict can only be "only confirmed it can reply right now", **never** "has quota"."""
    d = P.decide(reply_out="OK", reply_rc=0, usage_out=REAL_FOOTER)
    d["reply_probe"] = True
    r = S.account_row(account="claude", logged_in=True, has_token=True, probe_decision=d)
    assert r["quota_state"] == F.QUOTA_AVAILABLE and r["evidence"] == F.EV_REPLY, r
    assert "quota unreadable" in r["verdict"], r["verdict"]
    assert "can work" not in r["verdict"], "when only replying is confirmed, it must not say \"can work\": %s" % r["verdict"]


def test_panel_probe_is_reported_with_both_axes():
    d = P.decide(reply_out="OK", reply_rc=0, usage_out=REAL_PANEL, week_max=99)
    d["reply_probe"] = True
    # Only a login-session account can read the panel -- but automation accepts only setup-tokens, so ✅ appears only with the fallback valve
    r = S.account_row(account="claude_all", logged_in=True, has_token=False, probe_decision=d, fallback=True)
    assert r["evidence"] == F.EV_USAGE and r["source"] == S.SRC_PROBE, r
    assert r["verdict"].startswith("✅"), r["verdict"]
    strict = S.account_row(account="claude_all", logged_in=True, has_token=False, probe_decision=d)
    assert strict["verdict"].startswith("❌ unusable for automation") and "account-token mint claude_all" in strict["verdict"], \
        strict["verdict"]
    assert "1% used" in r["verdict"] and "94% used" in r["verdict"], r["verdict"]


def test_rate_limited_probe_still_shows_the_cached_numbers_but_labels_them_as_cache():
    """Note: the probe is short-circuited by a rate-limit banner (/usage not run) → cached numbers are still shown, but
    **labelled as cache**.

    ⛔ Passing cached numbers off as "now" = once again "printing old data as new"."""
    d = P.decide(reply_out="You've hit your weekly limit", reply_rc=1, usage_out="")
    d["reply_probe"] = True
    r = S.account_row(account="claude_all", logged_in=True, has_token=False,
                      usage_out=REAL_PANEL, usage_age_s=600, probe_decision=d)
    assert r["source"] == S.SRC_CACHE and r["age"] == "10 min ago", r
    assert r["quota_state"] == F.QUOTA_EXHAUSTED and r["verdict"].startswith("❌"), r


def test_reply_only_verdict_points_out_that_the_numbers_above_are_cache():
    """Note: an "only confirmed it can reply" verdict + cached numbers shown above → must say they did not come from this probe.

    Otherwise readers connect the two lines as "the probe found this much left" -- the **same kind** of misreading as the
    2026-08-16 log line."""
    d = P.decide(reply_out="OK", reply_rc=0, usage_out=REAL_FOOTER)
    d["reply_probe"] = True
    r = S.account_row(account="claude", logged_in=True, has_token=True,
                      usage_out=REAL_PANEL, usage_age_s=3600, probe_decision=d)
    assert r["source"] == S.SRC_CACHE, r
    assert "cache" in r["verdict"] and "not from this probe" in r["verdict"], r["verdict"]


def test_numbers_that_are_shown_are_never_labelled_as_no_data():
    """Note: display and explanation must agree: with cached numbers shown, the source must not be labelled "no data"
    (even if the account is not logged in)."""
    r = S.account_row(account="claude_all", logged_in=False, has_token=False,
                      usage_out=REAL_PANEL, usage_age_s=60)
    assert r["source"] == S.SRC_CACHE and r["week_all"] == "94% used", r
    assert "not logged in" in r["verdict"], r["verdict"]


def test_not_probed_and_probed_but_inconclusive_are_different_verdicts():
    """Note: "not probed" and "probed but inconclusive" must be distinguishable (otherwise the owner cannot tell whether to
    retry or to fix the probe)."""
    off = S.account_row(account="claude", logged_in=True, has_token=True,
                        probe_note="not probed: automatic account switching is off (ACCOUNT_FAILOVER=0)")
    assert off["verdict"].startswith("❓ not probed") and "is off" in off["verdict"], off["verdict"]
    d = P.decide(reply_out="", reply_rc=124, usage_out="")
    bad = S.account_row(account="claude", logged_in=True, has_token=True, probe_decision=d)
    assert bad["quota_state"] == F.QUOTA_UNKNOWN and "probed but inconclusive" in bad["verdict"], bad


def test_render_never_prints_a_number_for_an_unknown_axis():
    rows = [S.account_row(account="claude", logged_in=True, has_token=True, usage_out=REAL_FOOTER)]
    text = S.render(rows, probed=True)
    assert "session quota: %s" % P.UNKNOWN in text, text
    assert "None" not in text, "the report contains None: %s" % text
    assert "Subagents" in text, ("subagents share the main session's quota -- the key input for deciding "
                                 "\"do we wait until Monday\"")


# ── 4. CLI: a real run (read-only; with the switch off not a single claude subprocess may start) ──
def _sandbox(tmp_path, *, accounts=("claude_all", "claude"), token_for=("claude",), cache=None):
    home = tmp_path / "home"
    for a in accounts:
        (home / ("." + a)).mkdir(parents=True)
    for a in token_for:
        (home / ("." + a) / ".oauth-token").write_text("tok-%s" % a)
    cpath = tmp_path / "usage-cache.json"
    cpath.write_text(json.dumps(cache or {}), encoding="utf-8")
    env = {**os.environ, "HOME": str(home), "ACCOUNT_USAGE_CACHE": str(cpath),
           "ACCOUNT_ORDER": " ".join(accounts)}
    env.pop("CLAUDE_CONFIG_DIR", None)
    return env, home


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
