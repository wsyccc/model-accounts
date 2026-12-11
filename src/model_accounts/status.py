# -*- coding: utf-8 -*-
"""accounts.status -- the read-only view of "**what state is each account in right now**" (the command requested on 2026-08-16).

## Why it exists
On the night of the incident, triage wanted a read-only look at both accounts' quota and found it **impossible**:
`bin/account-failover` only had a `switch` verb, which runs only after a rate limit is hit. So the only moment you could see
the quota was exactly when "something has already gone wrong".

## This module's only job: **separate "what we know" from "what we don't"**
⛔ Any number we could not read is written as `probe.UNKNOWN` (`unknown`), **never** 0 / 100 / `None%` --
   that was the root cause of the 2026-08-16 line "probe found quota available (session=None% week=None%)":
   you could not tell "probed, plenty left" from "not a single number was read".

## Three things that must be kept apart (one field each)
1. **Where this account's remaining quota is read from, and whether it is readable** (`usage_readability`) -- accounts
   with an `.oauth-token` read the quota request's response headers (since 2026-10-27); before that they were
   **structurally** unreadable (with a token injected, `/usage` does not render the panel).
   Unreadable must be written as "unreadable, because X", not just "unknown".
2. **When the number is from** (`source`) -- cached quota data may be hours old.
   Hours-old headroom **must not** be presented as "now". So every number carries its source and age.
3. **Session quota vs weekly quota** (each axis reported separately) -- switching accounts fixes the former, not the latter.
   When the criterion cannot express that difference, it must **say so explicitly** (`week_note`).

All IO (reading config dirs / cache / running the real probe) lives in `bin/account-failover status`; this module only takes
data and returns verdicts.
"""
from __future__ import annotations

from model_accounts import failover as F
from model_accounts import probe as P

__all__ = ["AUTH_TOKEN", "AUTH_CONFIG_DIR", "SRC_NONE", "SRC_CACHE", "SRC_PROBE",
           "usage_readability", "account_row", "render", "SUBAGENT_NOTE"]

#: How this account authenticates (determines where the remaining quota is read from; see `usage_readability`).
AUTH_TOKEN = "oauth-token"       # the dir has `.oauth-token` → injected when starting claude
AUTH_CONFIG_DIR = "config-dir"   # no token file → use the config dir's own login credentials

#: Source of the numbers (closed vocabulary). **There is no fourth**: no number, cache, or probed this time.
SRC_NONE = "none"
SRC_CACHE = "cache"
SRC_PROBE = "probe"

#: Whose quota a subagent uses -- the key input for deciding "do we wait until Monday", so it is printed in the report.
SUBAGENT_NOTE = (
    "Subagents (as-review / as-ui etc. started by the Task tool) **have no account of their own**: they run in the main "
    "session's process, with the same CLAUDE_CONFIG_DIR + the same token, and consume **the same** session/weekly quota.\n"
    "  ⇒ switching accounts does cover subagents, but **only takes effect after the next resume**;\n"
    "  ⇒ the two accounts' weekly quotas are two buckets, but **when both are exhausted switching cannot help** -- "
    "only the window reset can.")


def usage_readability(auth: str) -> dict:
    """Is this account's remaining quota readable + **where it is read from** (structural, not incidental).

    · Accounts with `.oauth-token` (the only proper path for automation) → read the response headers
      `anthropic-ratelimit-unified-*` of `POST /v1/messages` (since 2026-10-27; `model_accounts.quotahdr`).
      ⚠ Before that this said "structurally unreadable": with a token injected `/usage` does not render the panel
      (measured on the mac on 2026-08-16: only the cost footer came back).
    · No token, only a login session (used by automation only when the fallback valve is open) → the legacy `/usage` panel.
    """
    if auth == AUTH_TOKEN:
        return {"readable": True,
                "why": "this account uses a setup-token; remaining quota is read from the quota request's response headers "
                       "anthropic-ratelimit-unified-5h/7d-* (with `--probe`, one max_tokens=1 message per account)"}
    return {"readable": True, "why": "this account uses the config dir's own login credentials; /usage renders the quota panel"}


def _axes_from(usage_out, probe_decision, cached_unified=None):
    """Which set of numbers to use -- **whichever actually has numbers wins, labelled honestly with its source**.

    Note: the live probe read no numbers but the cache has some (e.g. the probe could not connect this time) → still show the
      cached numbers, but label the source as `cache (X ago)`. ⛔ Passing cached numbers off as "now" = once again "printing
      old data as new".
    `cached_unified` = the cached subset of quota headers (the newer format); `usage_out` = legacy-format `/usage` text.
    """
    probed = isinstance(probe_decision, dict)
    if probed:
        a = P.axes_of(probe_decision)
        if P.any_known(a):
            return a, SRC_PROBE
    if isinstance(cached_unified, dict) and cached_unified:
        from model_accounts import quotahdr as Q  # noqa: PLC0415
        c = P.axes_of(Q.decide(http_status=200, headers=cached_unified, session_max=100, week_max=100))
        if P.any_known(c):
            return c, SRC_CACHE
    if usage_out:
        c = P.parse_usage_axes(usage_out)
        if P.any_known(c):
            return c, SRC_CACHE
    return (P.axes_of(probe_decision) if probed else P.parse_usage_axes("")), \
           (SRC_PROBE if probed else SRC_NONE)


def _age_text(age_s) -> str:
    if age_s is None:
        return ""
    age_s = max(0, int(age_s))
    if age_s < 90:
        return "%d s ago" % age_s
    if age_s < 5400:
        return "%d min ago" % (age_s // 60)
    return "%.1f h ago" % (age_s / 3600.0)


def account_row(*, account, logged_in, has_token, usage_out=None, usage_age_s=None,
                probe_decision=None, probe_note="", fallback: bool = False, cached_unified=None) -> dict:
    """One account's **read-only** status row (pure function).

    `probe_decision` = this run's live probe result (return value of `balance.probe_account`) or None (not probed).
    `probe_note` = why it was not probed (`--no-probe` / switched off / the probe crashed); **must be distinguishable from
    "probed but inconclusive"**.
    """
    auth = AUTH_TOKEN if has_token else AUTH_CONFIG_DIR
    read = usage_readability(auth)
    axes, source = _axes_from(usage_out, probe_decision, cached_unified)
    ev = F.evidence(probe_decision) if isinstance(probe_decision, dict) else None
    row = {
        "account": account, "logged_in": bool(logged_in), "auth": auth,
        "usage_readable": read["readable"], "usage_why": read["why"],
        "session": P.fmt_pct(axes["session"]),
        "week_all": P.fmt_pct(axes["week_all"]),
        "week_models": {k: P.fmt_pct(v) for k, v in sorted((axes["week_models"] or {}).items())},
        # The source is the source: **do not label numbers already shown as "no data" just because the account is not
        # logged in** (that would be another "display and explanation disagree"). `logged_in` / `verdict` say that themselves.
        "source": source,
        "age": _age_text(usage_age_s) if source == SRC_CACHE else "",
        "quota_state": (ev or {}).get("state") if ev else None,
        "evidence": (ev or {}).get("basis") if ev else None,
        "probe_note": probe_note,
        # Note: whether the weekly axis is **known** depends only on whether a weekly number was really read (a session
        #   number does not count) -- the axes must never stand in for each other; that is the root of "cannot tell
        #   whether switching helps".
        "week_known": axes["week_all"] is not None or bool(axes["week_models"]),
        # Automation uses setup-tokens only; only with the fallback valve open (`fallback=True`) does a login-only account count
        "automation_ok": bool(has_token) or bool(fallback),
    }
    row["verdict"] = _verdict(row, probe_decision)
    row["week_note"] = _week_note(row)
    return row


def _verdict(row, probe_decision) -> str:
    """"Can this account do work right now" -- state **only what the evidence supports**."""
    if not row["logged_in"]:
        return "not logged in (this machine has no such config dir)"
    if not row.get("automation_ok", True):
        # Automation uses setup-tokens only -- an account without a token is **never** picked by automation, even with a healthy login.
        return ("❌ unusable for automation: no setup-token (login session only; login is for interactive use) -- fix: "
                "`bin/account-token pull --account %s`; if the NAS has none either, `bin/account-token mint %s`"
                % (row["account"], row["account"]))
    st, basis = row["quota_state"], row["evidence"]
    from model_accounts import reserve as RV  # noqa: PLC0415
    if RV.is_reserved(probe_decision):
        # Reserve line reached ≠ exhausted (2026-12-05): the account still has quota, it is just kept for the owner's own use
        # and no longer handed to automated tasks
        return "⏸ no longer used for automated tasks: %s" % str((probe_decision or {}).get("reason") or RV.REASON_PREFIX)
    if st == F.QUOTA_EXHAUSTED:
        why = str((probe_decision or {}).get("reason") or "")
        return "❌ cannot work: %s" % (why or "probe found no quota")
    if st == F.QUOTA_UNKNOWN:
        return "❓ probed but inconclusive: %s" % (str((probe_decision or {}).get("reason") or "") or "the probe returned no result")
    if st == F.QUOTA_AVAILABLE and basis == F.EV_USAGE:
        return "✅ can work (quota numbers actually read): %s / %s" % (row["session"], row["week_all"])
    if st == F.QUOTA_AVAILABLE:
        # Note: if **cached** numbers are still shown above, say explicitly that they were not probed this time -- otherwise
        #   readers connect the two lines as "the probe found this much left" (the same misreading as the 2026-08-16 log line).
        stale = " (the numbers above come from the cache, not from this probe)" if row["source"] == SRC_CACHE else ""
        return "⚠️ only confirmed it can reply right now; **quota unreadable** -- no idea how much is left, especially weekly" + stale
    return "❓ not probed: %s" % (row["probe_note"] or "this account was not probed this time")


def _week_note(row) -> str:
    """Is the weekly axis known at all -- **if it cannot be expressed, say so explicitly** (requirement 3 from 2026-08-16).

    "Unreadable" must also distinguish **structurally unreadable** from **not fetched this time**, otherwise the owner may
    think one more run will show it (or, conversely, wait for nothing).
    Note: since 2026-10-27 accounts with a token read the quota response headers and are no longer structurally unreadable --
      no number = not probed / probe inconclusive this time; `account-failover status --probe` will get it. ⛔ Do not tell it
      "running again won't help" (that is now wrong).
    """
    if row["week_known"]:
        return "weekly quota known (%s) -- when it is exhausted switching cannot help; only the window reset can" % row["week_all"]
    why = ("this account's quota is **structurally** unreadable; running again won't help" if not row["usage_readable"]
           else "no number fetched this time (the quota itself is readable: probe now with `account-failover status --probe`)")
    return "weekly quota **unknown** (%s) -- switching fixes the session quota, **not** the weekly quota" % why


def render(rows, *, probed: bool, kill_switch_off: bool = False) -> str:
    """Status rows → a human-readable report (**unreadable means `unknown`**; not a single number may be invented)."""
    out = ["Account quota status (read-only; numbers are percent **used**; unreadable is shown as \"%s\")" % P.UNKNOWN, ""]
    for r in rows:
        out.append("── %s ──" % r["account"])
        out.append("  logged in: %s   auth: %s" % ("yes" if r["logged_in"] else "no", r["auth"]))
        out.append("  quota panel: %s -- %s" % ("readable" if r["usage_readable"] else "**unreadable**", r["usage_why"]))
        src = {SRC_PROBE: "live probe this run", SRC_CACHE: "local quota cache (%s)" % (r["age"] or "age unknown"),
               SRC_NONE: "no data"}[r["source"]]
        out.append("  session quota: %s      weekly quota (all models): %s   [source: %s]"
                   % (r["session"], r["week_all"], src))
        for k, v in (r["week_models"] or {}).items():
            out.append("  weekly quota (%s): %s" % (k, v))
        out.append("  %s" % r["week_note"])
        if r["probe_note"]:
            out.append("  probe: %s" % r["probe_note"])
        out.append("  → %s" % r["verdict"])
        out.append("")
    if kill_switch_off:
        out.append("⚠ ACCOUNT_FAILOVER=0: automatic account switching is **switched off**; rate limits will not trigger a switch "
                   "(this is a switch, not a fault).")
    if not probed:
        out.append("ℹ **No live probe** this run (by default only local facts + cache are read). To read the quota now: "
                   "`account-failover status --probe` (sends one max_tokens=1 message per account and reads the quota from the "
                   "response headers).")
    out.append("")
    out.append(SUBAGENT_NOTE)
    return "\n".join(out)
