"""Account probe verdicts -- criteria for the **legacy path** (`claude -p` reply + `/usage` panel) (REVIEW_GUIDE iron rule 1).

Note: since 2026-10-27, accounts with a setup-token **do not go through here**: their remaining quota is read from the
  response headers of `POST /v1/messages` (`model_accounts.quotahdr.decide`, same shape as this module's `decide`). This module
  is only used when the fallback valve is open and the account has no token; the display helpers `UNKNOWN` / `describe_axes` /
  `axes_of` / `AUTH_FAILED_REASON` are shared by both paths.

Moves "probe text → rate-limited? / current session% / current week% → usable verdict" out of bash into testable pure
functions: pick-account.sh used to scrape percentages out of the **model's natural-language output** of `claude -p /usage`
with a `sed` regex and compare against thresholds; any drift in wording (phrasing / line breaks / localization) scraped
nothing → a rate-limited account was judged usable and ran out halfway through a task, with no unit tests. Now the verdict
lives here, tests/test_account_probe.py pins several `/usage` outputs, and bash only starts the `claude -p` process and feeds
its stdout in.

Two-step verdict (design decision 2026-06-27):
  Step 1 -- already rate-limited? If the reply probe output matches a rate-limit word / the call exits non-zero → unusable
        (a reliable signal; a rate-limited account was measured to reply "hit your session limit", and while rate-limited
        /usage returns only the cost footer, with neither the panel nor any rate-limit word → a real reply is required).
  Step 2 -- if not rate-limited, look at usage: the parsed /usage panel shows current session% > threshold or
        current week(…)% > threshold → switch early (avoid running out mid-task). No percentage parsed (footer only) →
        step 1 already proved it runs → usable, but the reason must honestly say **`quota unreadable`** (see
        `NO_USAGE_REASON`), never "usable (session=None%)".

Note: the quota has **two axes that cannot stand in for each other** (2026-08-16): the `session quota` restarts on another
  account, while an exhausted `weekly quota` waits for its window to reset -- **switching accounts fixes the former, not the
  latter**. So the parsing layer reports per axis (`parse_usage_axes`, including **per-model** weekly axes), the display layer
  speaks per axis (`describe_axes`), and any unreadable axis is shown as `unknown` (`UNKNOWN`) -- never 0/100 as a stand-in.
"""
from __future__ import annotations

import re

# Default thresholds (pick-account.sh overrides them via env ACCOUNT_SESSION_MAX_PCT / ACCOUNT_WEEK_MAX_PCT and passes CLI flags).
DEFAULT_SESSION_MAX_PCT = 95
DEFAULT_WEEK_MAX_PCT = 97

# Rate-limit signal words (a match in the reply probe means rate-limited). Add new words here only; do not scatter them into bash.
#
# Note: `hit your\s+\w+\s+limit` (a gap found on a real machine, 2026-08-12): one machine's `~/.claude` actually returned
#   **`You've hit your weekly limit · resets Aug 16 at 4pm`** + rc=1, while the old word list only had a hard-coded
#   `hit your limit` (no word allowed in between) → not recognized → fell through to the `reply_rc != 0` branch →
#   `probe call failed rc=1` → `quota_state` said **unknown** (= definitely out of quota, yet treated as "no idea", wasting a
#   blind-try switch). The phrasing is aligned with `accounts.ratelimit.RATE_LIMIT_RE` (which was always right); drift lock:
#   `tests/test_account_probe.py::test_real_banner_samples_agree_with_ratelimit`.
RATE_LIMIT_RE = re.compile(
    r"rate.?limit|rate_limit|usage limit|session limit|hit your(?:\s+\w+)?\s+limit|"
    r"reached your|429|overloaded|too many requests|try again later",
    re.I,
)

_SESSION_RE = re.compile(r"current session:[^0-9]*([0-9]+)\s*%", re.I)
_WEEK_RE = re.compile(r"current week \(all models\):[^0-9]*([0-9]+)\s*%", re.I)
#: **Every** `Current week (…)` axis on the panel. Real samples contain both `(all models)` and **per-model** axes
#: (measured on the mac: `Current week (Fable): 0% used`; older samples: `Current week (Sonnet only)`) --
#: the old implementation only recognized `(all models)`, so **an exhausted per-model weekly quota was invisible to the
#: criterion** (and the weekly quota is exactly the kind that switching accounts cannot fix).
_WEEK_ANY_RE = re.compile(r"current week \(([^)\n]+)\):[^0-9]*([0-9]+)\s*%", re.I)
_WEEK_ALL_LABEL = "all models"

#: The one wording for "we **did not read** this number". ⛔ No display layer may substitute 0 / 100 / `None` for it --
#: "unreadable" and "read a number" must look different (exactly the root cause of the 2026-08-16
#: "probe found quota available (session=None%)" incident).
UNKNOWN = "unknown"

#: ⛔ **Stop trying to "get `/usage` to work"** (2026-08-12; a disproven fix, left here as a signpost):
#: with `CLAUDE_CODE_OAUTH_TOKEN` injected, `/usage` **does not render the quota panel at all** (only the cost footer);
#: and "probe again without injecting the token" **reads a different account's quota** -- `.oauth-token` and that config
#: dir's login credentials are **two identities with two independent quota buckets** (evidence in the `accounts.failover`
#: module docstring). Switching based on it = deciding on **confidently wrong data**, worse than not knowing. The only
#: reliable way to tell "does the identity we actually use still have quota" is to **really send one tiny message over the
#: same auth path** (= step 1 of `decide`, `reply_probe=True`).


def is_rate_limited(text: str | None) -> bool:
    return bool(text) and bool(RATE_LIMIT_RE.search(text))


def parse_usage_axes(text: str | None) -> dict:
    """Extract **every quota axis** from the `/usage` panel (session / week (all models) / week (per model)).

    → `{"session": int|None, "week_all": int|None, "week_models": {label: int}}`, in **percent used**.

    Note: why split by axis (2026-08-16): **switching accounts fixes the session quota, not the weekly quota** --
      the session quota is each account's own short window and restarts on another account; an exhausted weekly quota waits
      for next week's window, and switching only helps if **the other account's weekly quota is not full yet**. Collapsing both
      into one number (the old `headroom` was `100 - max(both axes)`) = the criterion **cannot express** that difference, so a
      switch cannot say whether it will help.
    Note: nothing parsed = `None` / empty dict, **never** 0 or 100 (see the comment on `UNKNOWN`).
    """
    out: dict = {"session": None, "week_all": None, "week_models": {}}
    if not text:
        return out
    s = _SESSION_RE.search(text)
    if s:
        out["session"] = int(s.group(1))
    for m in _WEEK_ANY_RE.finditer(text):
        label, pct = m.group(1).strip(), int(m.group(2))
        if label.lower() == _WEEK_ALL_LABEL:
            out["week_all"] = pct
        else:
            out["week_models"][label] = pct
    return out


def parse_usage(text: str | None) -> tuple[int | None, int | None]:
    """Extract (session_pct, week_pct) from `claude -p /usage` output; None when not found (e.g. a rate-limited account
    returns only the cost footer).

    = the two main axes of `parse_usage_axes` (**no second regex**); for per-model weekly axes use `parse_usage_axes`.
    """
    a = parse_usage_axes(text)
    return (a["session"], a["week_all"])


def axes_of(decision) -> dict:
    """A `decide` / `probe_account` result → an axes dict shaped like `parse_usage_axes` (the display layer's only data source)."""
    d = decision if isinstance(decision, dict) else {}
    wm = d.get("week_models")
    return {"session": _pct_or_none(d.get("session_pct")),
            "week_all": _pct_or_none(d.get("week_pct")),
            "week_models": {k: v for k, v in (wm or {}).items() if _pct_or_none(v) is not None}}


def _pct_or_none(v):
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def fmt_pct(v) -> str:
    """One quota number → display text. **Unreadable means `unknown`**, never 0%/100%/None%."""
    v = _pct_or_none(v)
    return UNKNOWN if v is None else "%d%% used" % v


def describe_axes(axes: dict) -> str:
    """Axes dict → one human-readable line: `session quota=1% used · weekly quota(all models)=94% used · weekly quota(Fable)=0% used`.

    Note: the two axes are **reported separately** (not merged into one headroom number); an unreadable axis shows `unknown`.
    """
    axes = axes or {}
    parts = ["session quota=%s" % fmt_pct(axes.get("session")),
             "weekly quota(all models)=%s" % fmt_pct(axes.get("week_all"))]
    parts += ["weekly quota(%s)=%s" % (k, fmt_pct(v))
              for k, v in sorted((axes.get("week_models") or {}).items())]
    return " · ".join(parts)


def any_known(axes: dict) -> bool:
    """Did this probe **read any quota number at all** (= the one definition of "is there quota evidence" when judging available)."""
    axes = axes or {}
    return (_pct_or_none(axes.get("session")) is not None
            or _pct_or_none(axes.get("week_all")) is not None
            or bool(axes.get("week_models")))


#: The final reason when both evidence sources are empty. **Load-bearing wording (2026-08-16)**:
#: the old text `usable (session=None% week=None%)` read like "probed, has headroom", when in fact "not a single quota number
#: was read" -- that was the verbatim switch log in the incident, and it misled both the owner and triage. The new text says
#: **only what we actually know**.
#: ⛔ Do not change it back to a form with `None%`, and do not say "can reply" here -- `decide` has no idea whether step 1
#:    really ran or was a hard-coded `ok` (the `reply_probe=False` path is hard-coded); that statement belongs to
#:    `failover.evidence`, which knows.
NO_USAGE_REASON = "quota unreadable (session / weekly quota both unknown)"


#: Reason for an auth failure (⛔ must not contain the words "probe call failed" -- `failover.quota_state` treats those as unknown).
AUTH_FAILED_REASON = ("credentials invalid (Not logged in / 401 OAuth token invalid) -- re-mint the setup-token: "
                      "`bin/account-token mint <account>` (written back to the NAS, every machine pulls it; "
                      "docs/design/claude-auth-token.md)")


def is_auth_failure(text: str | None) -> bool:
    """Is the reply probe output an auth failure (delegates to `accounts.ratelimit.is_auth_failure`, single criterion)."""
    from model_accounts import ratelimit as _RL  # noqa: PLC0415  lazy: probe is imported directly by the CLI
    return _RL.is_auth_failure(text)


def decide(*, reply_out: str | None, reply_rc: int, usage_out: str | None,
           session_max: int = DEFAULT_SESSION_MAX_PCT,
           week_max: int = DEFAULT_WEEK_MAX_PCT) -> dict:
    """Two-step verdict → {usable, reason, session_pct, week_pct, week_models}.

    Note: `week_models` = the **per-model** weekly axes on the panel (e.g. `Current week (Fable): 0%`). The old implementation
      only looked at `(all models)`, so an exhausted per-model weekly axis was invisible -- and the weekly quota is exactly
      the kind that switching accounts cannot fix.
    """
    none = {"session_pct": None, "week_pct": None, "week_models": {}}
    if is_rate_limited(reply_out):
        return {**none, "usable": False, "reason": "rate limit hit"}
    if is_auth_failure(reply_out):
        # Note: 401 / Not logged in used to fall into the "probe call failed rc=1" branch below → `quota_state` said unknown
        #   = "probed, no conclusion", and nobody knew to re-mint the token. This is **confirmed** unusable (⛔ not
        #   "cannot tell"), and the fix must be spelled out. The criterion lives only in `accounts.ratelimit.is_auth_failure`.
        return {**none, "usable": False, "auth_failed": True, "reason": AUTH_FAILED_REASON}
    if reply_rc != 0:
        return {**none, "usable": False, "reason": f"probe call failed rc={reply_rc}"}
    axes = parse_usage_axes(usage_out)
    sess, week = axes["session"], axes["week_all"]
    v = {"session_pct": sess, "week_pct": week, "week_models": dict(axes["week_models"])}
    if sess is not None and sess > session_max:
        return {**v, "usable": False, "reason": f"current session {sess}% > {session_max}%"}
    if week is not None and week > week_max:
        return {**v, "usable": False, "reason": f"current week(all) {week}% > {week_max}%"}
    for label, pct in sorted(axes["week_models"].items()):
        if pct > week_max:
            return {**v, "usable": False, "reason": f"current week({label}) {pct}% > {week_max}%"}
    return {**v, "usable": True,
            "reason": f"usable ({describe_axes(axes)})" if any_known(axes) else NO_USAGE_REASON}


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def main(argv=None) -> int:
    """CLI: pick-account.sh writes the reply/usage output to files, then calls this entry point. reason → stderr, exit 0 = usable / 1 = switch."""
    import argparse
    import sys
    ap = argparse.ArgumentParser(description="account probe verdict (usable = exit 0, switch = exit 1; reason on stderr)")
    ap.add_argument("--reply-file", required=True, help="output file of `claude -p 'reply ok'` (rate-limit check)")
    ap.add_argument("--reply-rc", type=int, required=True, help="exit code of the reply probe")
    ap.add_argument("--usage-file", required=True, help="output file of `claude -p /usage` (percentages are parsed from it)")
    ap.add_argument("--session-max", type=int, default=DEFAULT_SESSION_MAX_PCT, help=f"current session usage cap %% (default {DEFAULT_SESSION_MAX_PCT})")
    ap.add_argument("--week-max", type=int, default=DEFAULT_WEEK_MAX_PCT, help=f"current week (all models) usage cap %% (default {DEFAULT_WEEK_MAX_PCT})")
    a = ap.parse_args(argv)
    v = decide(reply_out=_read(a.reply_file), reply_rc=a.reply_rc, usage_out=_read(a.usage_file),
               session_max=a.session_max, week_max=a.week_max)
    sys.stderr.write(v["reason"] + "\n")
    return 0 if v["usable"] else 1


if __name__ == "__main__":
    import sys
    sys.exit(main())
