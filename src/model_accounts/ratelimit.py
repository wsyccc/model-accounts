# -*- coding: utf-8 -*-
"""accounts.ratelimit -- the **single source of truth** for "did this claude call fail because of a
**real rate limit**, or a transient overload?".

## Why a separate module (iron rule 5)
The criteria used to live only in `claude_skill/pod_watcher/pod_watcher.py` (the `_is_rate_limited` family).
On 2026-08-08, when "auto-switch account on rate limit" was extended to other claude call sites (backend-review,
pr-qa's qa_*, doctor agent_runner, findings re-attach), all of those call sites **needed to ask the same question**, and they:
  · should not import a pm2-resident daemon module (pod_watcher drags in a pile of watcher dependencies);
  · even less should each copy the regex -- this repo already got burned once: `_RATE_LIMIT_RE` did not recognize 529,
    so `API Error: 529 Overloaded` was treated as "a real failed round", hit 5 rounds in a row and falsely handed the PR to a human.
So the criteria live here, and pod_watcher now **delegates** (its `_is_rate_limited` etc. still exist, behavior unchanged).

## The three criteria (do not mix them up)
| Function | Question | Action |
|---|---|---|
| `is_rate_limited(out)` | Does the tail contain a usage-limit banner / 429? | Wait until reset **or switch account** |
| `is_transient_overload(out)` | Is it an upstream blip like 529/503? | Wait a few minutes, **do not switch** |
| `should_failover(out)` | Is it worth **switching accounts** for? | = real rate limit (switching helps) |

Note: `should_failover` is deliberately = `is_rate_limited` and does **not** include transient overload: switching accounts
  loses the session context (sessions are stored per config dir, `--resume` cannot cross dirs), and losing context
  over a 5-minute blip is a bad trade.

## Why only the tail
A real rate limit = the process is interrupted by the banner, so the banner is always at the **end of the output**; but the
body of a failure report fed into the prompt may quote the rate-limit text verbatim (pitfall D). Looking only at the last
`TAIL_CHARS` characters distinguishes the two and is robust for single-line JSON output too.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone

__all__ = ["RATE_LIMIT_MARKERS", "RATE_LIMIT_RE", "TAIL_CHARS", "RATE_LIMIT_BANNER_RE",
           "has_rate_limit_marker", "is_rate_limit_banner", "is_rate_limited",
           "MODEL_QUOTA_RE", "model_quota_family",
           "is_transient_overload", "should_failover", "exit_failed", "limited_exit",
           "AUTH_FAILURE_RE", "is_auth_failure", "AUTH_FIX_HINT",
           "CLOUDFLARE_RE", "CLOUDFLARE_WEAK_RE", "CLOUDFLARE_TAG", "is_cloudflare_block",
           "QUOTA_WORDS_RE", "OVERLOAD_WORDS_RE", "BARE_429_RE",
           "is_driver_rate_limited_or_overloaded",
           "driver_matching_lines", "main",
           "MIN_WAIT_SEC", "MAX_WAIT_SEC", "DEFAULT_WAIT_SEC", "BUFFER_SEC",
           "ELAPSED_BACKOFF_SEC", "BACKOFF_KEY", "elapsed_backoff_sec",
           "backoff_count", "next_wait_sec",
           "RESET_RE", "MONTHS", "WEEKDAYS", "local_tz", "banner_tz", "parse_reset_instant"]

#: A substring hit counts as rate-limited (OR-ed with the regex: either one hitting means true).
RATE_LIMIT_MARKERS = ("session limit", "usage limit", "hit your limit",
                      "rate limit", "rate_limit", "too many requests")
#: On a real rate limit, claude -p prints a banner roughly like "You've hit your {session|usage|weekly|rate|message} limit … resets …"
#: or an HTTP 429. The tail and full-text variants share this one regex.
RATE_LIMIT_RE = re.compile(
    r"you'?ve\s+hit\s+your\s+(?:session|usage|weekly|rate|message)\s+limit"
    r"|too\s+many\s+requests"
    r"|rate[\s_]?limit"
    r"|\b429\b"
    r"|resets?\b.{0,40}\blimit\b"
    r"|\blimit\b.{0,40}\bresets?\b",
    re.IGNORECASE | re.DOTALL,
)
#: Size of the tail window (see the module docstring, "Why only the tail").
TAIL_CHARS = 2000

#: **Narrow banner variant**: matches only the **sentence shape** of a rate-limit banner, and deliberately does **not**
#: include bare `429` / `rate_limit` / `overloaded` -- those words show up all the time in agent-written report prose,
#: code symbol names and error-code tables.
#: Purpose: find the "this run was interrupted by a rate limit" sentence **anywhere in a whole agent output / log** (as opposed
#: to deciding "was this call interrupted by a rate limit", which is what the tail variant `is_rate_limited` is for).
#: Originally `pod_watcher._RATE_LIMIT_BANNER_RE`, moved here on 2026-08-11 -- attributing pod launch logs
#: (`podwatcher.emptysession.rate_limit_banner`) needs the **same** criterion; do not copy a second one.
#:
#: Note: why the two criteria above cannot be used (**measured on 273 real pod logs on the mac**, 2026-08-11):
#:     probe.is_rate_limited            18 lines hit / only 8 are real banners → **10 false positives (56%)**
#:     ratelimit.has_rate_limit_marker  16 lines hit / the same 8 real banners → **8 false positives (50%)**
#:     this regex                        8 lines hit / all 8 are real banners  → **0 false positives**
#:   False positives look like: `… 422/429 + copy in three languages`, `reuse the existing claim_link/turnstile/rate-limit pattern`,
#:   `pre-push-check ✅ rc=0` (hit by `reached your` / `429` and the like) -- a wrong attribution tells the owner
#:   "this pod hit a rate limit" when it actually died for some other reason.
#:
#: Note (2026-11-19, a real incident): between `your` and `limit` the regex used to hard-code `\w+` (exactly one word) --
#:   so `You've hit your 5-hour limit` (hyphenated; `\w` does not match `-`) and `You've hit your limit · resets 6am` (no word
#:   in between), both **real banners**, were missed, while the broad `RATE_LIMIT_RE` caught them via its `limit…resets` window ⇒
#:   one log line said "died on rate_limit (You've hit your 5-hour limit …)", and the next line from `apileg.is_subscription_limit`
#:   said "no `You've hit your … limit` sentence, not a subscription quota". Now 0-2 (optionally hyphenated) words are allowed in
#:   between, and both straight and curly apostrophes are accepted.
RATE_LIMIT_BANNER_RE = re.compile(
    r"(?:you['’]?ve\s+hit\s+your\s+(?:[\w-]+\s+){0,2}limit)"
    r"|(?:(?:session|usage|weekly|message)\s+limit\b[^\n]*\bresets?\b)",
    re.IGNORECASE,
)


def is_rate_limit_banner(text: str | None) -> bool:
    """Does this text contain a **rate-limit banner sentence** (narrow criterion; see the measurements on `RATE_LIMIT_BANNER_RE`)."""
    return bool(text) and bool(RATE_LIMIT_BANNER_RE.search(text))


def has_rate_limit_marker(text: str | None) -> bool:
    """Full-text variant: True if a rate-limit banner / 429 appears **anywhere** in the text.

    Only for cases where the rate-limit marker is not expected at the tail of the output (e.g. the environment-failure
    marker in the first_line of a pr-qa report). To decide "was this call interrupted by a rate limit", use the tail
    variant `is_rate_limited`.
    """
    if not text:
        return False
    low = text.lower()
    return any(m in low for m in RATE_LIMIT_MARKERS) or bool(RATE_LIMIT_RE.search(text))


def is_rate_limited(output: str | None) -> bool:
    """Tail variant: look for a rate-limit banner / 429 only in the **last TAIL_CHARS characters** of the output (see the module docstring, "Why only the tail")."""
    if not output:
        return False
    return has_rate_limit_marker(output[-TAIL_CHARS:])


#: **A single model's own quota** is exhausted (a different thing from the account-level 5-hour / weekly quota above;
#: added 2026-11-10 when trying out Fable).
#: The wording is taken from the literal strings in the Claude Code 2.1.322 binary (extracted with `strings` on 2026-11-10; ⛔ do
#: not edit from memory):
#:   · the limit type `seven_day_overage_included` is literally named `Fable limit` (there are also `Opus limit` / `Sonnet limit`) → banner
#:     `You've hit your Fable limit · resets <time>`;
#:   · the variant without a reset time: `You've reached your Fable limit. Switch to another model to continue.`;
#:   · the included weekly usage is used up and paid credits kick in: `Fable limit reached · continuing on <model> uses usage credits …`,
#:     `You've used your included Fable usage for this week.`, `<model> requires usage credits.` / `now uses usage credits`.
#: The older 2026-09-04 wording is covered as well. Whichever of groups 1-4 matches = the name of that model family.
#: ⚠ Tail only (same as `is_rate_limited`: a real banner is always at the end of the output; a quote in the body does not count).
MODEL_QUOTA_RE = re.compile(
    r"(?:hit|reached)\s+your\s+(Fable|Opus|Sonnet|Haiku|Mythos)\s+limit"
    r"|\b(Fable|Opus|Sonnet|Haiku|Mythos)\s+limit\s+reached"
    r"|used\s+your\s+included\s+(Fable|Opus|Sonnet|Haiku|Mythos)\s+usage"
    r"|\b(Fable|Opus|Sonnet|Haiku|Mythos)(?:\s[^\u00b7\n]{1,40})?\s+(?:requires|now\s+uses)\s+usage\s+credits",
    re.IGNORECASE,
)


def model_quota_family(output: str | None) -> str:
    """Does the output tail say "**one model's own** quota is used up"? → that family (lowercase `fable` / `opus` …); otherwise "".

    Division of labour with `is_rate_limited`: that one asks "did the account hit a rate limit" (action = switch account / wait);
    this one asks "is only this one model unavailable" (action = switch to another model on the same account,
    `modeltiers.quotacool`). `You've hit your Fable limit · resets …` matches both -- callers should **ask this one first**:
    switching models lets the review continue right away, while switching accounts / waiting out the weekly quota may take days."""
    if not output:
        return ""
    m = MODEL_QUOTA_RE.search(output[-TAIL_CHARS:])
    if not m:
        return ""
    return next(g for g in m.groups() if g).lower()


def is_transient_overload(output: str | None) -> bool:
    """Upstream **transient overload** (529/503/Overloaded) -- a different thing from a usage rate limit, handled differently.

    Reuses the single source of truth `prqa.failclass.is_transient_model_error` (injected through the `model_accounts.host`
    slot `transient_model_error`; do not copy another word list here, iron rule 5).
    It already excludes quota-type errors -- retrying the same account does not help with a quota, so those still take the
    rate-limit path.
    If the criterion cannot be loaded → returns False (treat as-is: no exemption, no change to existing behavior).
    """
    if not output:
        return False
    if is_cloudflare_block(output):
        return True                    # Cloudflare block page = transient (retry the same account later); no host slot needed (the pool's own criterion, `CLOUDFLARE_RE`)
    try:
        from model_accounts import host as _host  # noqa: PLC0415 -- dev-harness injects prqa.failclass.is_transient_model_error
        is_transient_model_error = _host.get("transient_model_error")
    except Exception:  # noqa: BLE001 -- criterion cannot be loaded → treat as-is (no exemption)
        return False
    # Tail only: the upstream banner is always at the end of the output (same discipline as is_rate_limited, so quotes in the body do not count).
    return is_transient_model_error(output[-TAIL_CHARS:])


def exit_failed(rc, is_error=False) -> bool:
    """Does this claude call **count as a failed exit** (pure function).

    · non-zero `rc` → failed; `rc is None` (caller did not pass it / could not get it) → **treated as failed** (= the behavior
      before rc was considered);
    · `rc == 0` but the result JSON reports `is_error=true` → also failed (real-world samples: rate-limited / not-logged-in runs
      with `--output-format json` all report `subtype=success` + `is_error=true`, and rc happened to be 1; an rc 0 + is_error
      combination can easily appear after a CLI upgrade, so we cannot rely on rc alone).
    """
    if rc is None:
        return True
    try:
        if int(rc) != 0:
            return True
    except (TypeError, ValueError):
        return True
    return bool(is_error)


def limited_exit(output, rc=None, is_error=False) -> bool:
    """"This exit was interrupted by a **usage rate limit**" -- the **one shared** criterion for the watcher and the supervisor
    wrapper (`account-failover pod-retry`).

    = `exit_failed(rc, is_error)` **and** a rate-limit banner in the output tail (`should_failover`).
    Note: why ask about the exit code first (this fixed a divergence): the watcher always required `rc != 0`, while the wrapper
      only looked at the tail text ⇒ when claude **finished normally** and its last sentence happened to repeat the rate-limit
      wording, the wrapper would **switch accounts + re-run** work that was already done. Both now ask the same question.
      `rc=None` (old call sites do not pass it) → fall back to text only (the previous behavior).
    """
    return exit_failed(rc, is_error) and should_failover(output)


# ═══════════════════════════════════════════════════════════════════════════
# "Does the output of a driver / writer subprocess contain rate-limit **or overload** words?" -- the **single criterion**
# on the pr-qa shell side (2026-09-05, review findings F-C-2 / F-G-10)
#
# ## What this fixes
# This question used to be copied **four times** in shell (`qa_oneshot.sh` / `qa_drive_hermes.sh` / `qa_drive_playwright.sh`
# / `qa_fixture.sh`) plus once in Python (`prqa.failclass.QUOTA_MODEL_RE`), and the five copies **all differed**:
# `extra usage` / `insufficient_quota` / `over capacity` were only in two or three of them. And the `qa_oneshot.sh` copy
# directly decides "stamp `[prqa:rate-limited]` or not" ⇒ whether `rerunclass` classifies it as `environment` ⇒
# **auto re-queue vs. DM a human**. Same rate limit: the hermes direct-drive leg echoes `extra usage` → oneshot's word list
# misses it → no stamp → handed to a human; the playwright leg → matches `quota` → re-queued. Same problem, opposite outcome
# depending on the leg.
#
# ## Criterion = the **union** of the five, plus one banner -- ⛔ but **not** `has_rate_limit_marker`
#   `QUOTA_WORDS_RE` (quota type: `rate.?limit|quota|insufficient_quota|too many requests|extra usage`)
#   ∪ `OVERLOAD_WORDS_RE` (overload type: `overloaded|over capacity`)
#   ∪ `BARE_429_RE` (`\b429\b`)
#   ∪ `is_rate_limit_banner` (the **narrow** banner sentence, 0 false positives on 273 real logs)
#
# ⛔⛔ **The first version OR-ed in `has_rate_limit_marker`, which was wrong** (2026-09-05 review finding MF-1, four measured cases):
#   it brings `RATE_LIMIT_MARKERS` (`session limit` / `usage limit` / `hit your limit` …) and the bidirectional
#   `limit…resets` window of `RATE_LIMIT_RE` -- **none of the five old word lists contained these**, and they show up all the
#   time in QA output for a payments product. Four measured cases where the old lists said False and the first version said True:
#       `Daily transfer limit: $5,000. Resets at midnight UTC.`
#       `spending limit resets tomorrow`
#       `hit your limit of 3 attempts on OTP page`
#       `Your session limit for this merchant is 10`
#   The consequence is not "more sensitive" but **wrong**: stamp `[prqa:rate-limited]` → `rerunclass` says environment → bogus
#   re-queue; the `qa_drive_hermes.sh` leg is worse -- it throws away a **possibly successful** Hermes result as rate-limited and
#   falls through to Playwright. This module's own docstring notes the broad list has **50% false positives** on real logs, so
#   only the narrow banner can be used here.
#
# Note: the only **deliberate widening** = the narrow banner: `You've hit your usage limit · resets 4pm` is what the Claude
#   fallback leg (`claude_stderr` of `qa_oneshot`) really prints, and none of the four old greps recognized it (measured False).
#
# Note: bare `429` is **deliberately narrowed to `\b429\b`** (not a miss; it fixes a bug in the old lists): the old grep used a
#   bare `429`, so `elapsed 14295ms` (substring `429`) was classified as rate-limited. With word boundaries it is False -- this is
#   the **only** place where the new criterion is narrower than the old lists; it is listed here so nobody "adds it back" later.
#
# ⛔ This and `should_failover` are **two different questions**: that one asks "is it worth switching accounts" (deliberately
#    excludes overloaded -- a 529 hits every account alike); this one asks "does this driver leg's output still count" (an
#    overloaded run does not count either). Do not stuff overload words into `RATE_LIMIT_RE`.
# ⛔ `QUOTA_WORDS_RE` deliberately **excludes bare `429`**: the semantics of `prqa.failclass.is_quota_limited` /
#    `is_transient_model_error` depend on it (the `rerunclass` docstring explains why), and they import this exact regex.
#
# Shell may only call the CLI: `python3 -m accounts.ratelimit match --stdin|--file <log> [--print N] [--last]`
# (exit 0 = hit, 1 = no hit); the regression lock `tests/test_ratelimit_shell_parity.py` forbids a literal `rate.?limit` regex
# from reappearing in `hermes/scripts/*.sh`.
# ═══════════════════════════════════════════════════════════════════════════

#: Quota-type words (retrying the same account **does not help**). Formerly `prqa.failclass.QUOTA_MODEL_RE`, moved here on
#: 2026-09-05; failclass now imports this name. ⛔ No bare `429` (see above).
QUOTA_WORDS_RE = re.compile(
    r"rate.?limit|quota|insufficient_quota|too many requests|extra usage", re.I)
#: Overload-type words (retrying the same account may work, but **this leg's output does not count**). Driver criterion only;
#: ⛔ never part of the account-switch criterion.
OVERLOAD_WORDS_RE = re.compile(r"overloaded|over capacity", re.I)
#: HTTP 429 **with word boundaries** (the old grep's bare `429` classified `elapsed 14295ms` as rate-limited; see the note above).
BARE_429_RE = re.compile(r"\b429\b")


def is_driver_rate_limited_or_overloaded(text: str | None) -> bool:
    """Does a driver / writer subprocess's output contain rate-limit **or overload** words (full text, four branches; see the
    comment block above).

    The **only** criterion for the pr-qa shell side (via the `match` verb); for pod account switching use `should_failover`.
    ⛔ **Do not add `has_rate_limit_marker` / `RATE_LIMIT_RE` back** (MF-1: they have 50% false positives on payments-product QA
      text, and the downstream effect of this criterion is "throw this round's result away and re-queue"). For banners, use the
      narrow one.
    """
    if not text:
        return False
    return (bool(QUOTA_WORDS_RE.search(text))
            or bool(OVERLOAD_WORDS_RE.search(text))
            or bool(BARE_429_RE.search(text))
            or is_rate_limit_banner(text))


def driver_matching_lines(text: str | None, *, limit: int = 5, last: bool = False) -> list[str]:
    """The **lines** that match `is_driver_rate_limited_or_overloaded` (for the shell to echo to stderr).

    Up to `limit` lines; `last=True` takes the last `limit` (like the old `grep | tail -N`), otherwise the first (`grep | head -N`).
    """
    if not text:
        return []
    hits = [ln for ln in text.splitlines() if is_driver_rate_limited_or_overloaded(ln)]
    if limit <= 0:
        return hits
    return hits[-limit:] if last else hits[:limit]


def main(argv=None) -> int:
    """`python3 -m accounts.ratelimit match (--stdin | --file <log>) [--print N] [--last] [--tail]`

    exit 0 = rate-limit / overload words found; 1 = not found (including an unreadable file -- stderr says so, never silent);
    2 = usage error.
    `--print N`: print the matching lines to stdout (with `>&2` in shell this equals the old `grep … | head -N >&2`); `--last`
    takes the last N lines.
    `--tail`: look only at the last `TAIL_CHARS` characters of the output (full text by default -- same scope as the
    replaced `grep`).
    """
    import argparse
    import sys
    ap = argparse.ArgumentParser(prog="accounts.ratelimit")
    sub = ap.add_subparsers(dest="verb")
    m = sub.add_parser("match", help="check text for rate-limit / overload words (exit 0 = hit, 1 = no hit)")
    src = m.add_mutually_exclusive_group(required=True)
    src.add_argument("--stdin", action="store_true", help="read text from stdin")
    src.add_argument("--file", help="read text from a file (unreadable → no hit + one line on stderr)")
    m.add_argument("--print", dest="print_n", type=int, default=0, metavar="N",
                   help="print the first N matching lines to stdout (0 = print nothing)")
    m.add_argument("--last", action="store_true", help="--print takes the last N lines instead of the first N")
    m.add_argument("--tail", action="store_true", help="look only at the last TAIL_CHARS characters")
    a = ap.parse_args(argv)
    if a.verb != "match":
        ap.print_usage(sys.stderr)
        return 2
    if a.stdin:
        text = sys.stdin.read()
    else:
        try:
            with open(a.file, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError as e:
            sys.stderr.write("accounts.ratelimit match: cannot read %s (%s) → treating as no hit\n" % (a.file, e))
            return 1
    if a.tail:
        text = text[-TAIL_CHARS:]
    for ln in driver_matching_lines(text, limit=a.print_n, last=a.last) if a.print_n else []:
        sys.stdout.write(ln + "\n")
    return 0 if is_driver_rate_limited_or_overloaded(text) else 1


#: "This account's **credentials** are bad" (not quota, not overload) -- verbatim text seen on real machines (2026-10-05):
#:   `Not logged in · Please run /login` (process env lacks USER, so the keychain entry cannot be found),
#:   `Failed to authenticate. API Error: 401 … OAuth access token is invalid` (`.oauth-token` invalid).
#:   `Failed to authenticate. API Error: 401 Invalid bearer token` (the real text when the poison value
#:   `accounts.token.FAIL_CLOSED_TOKEN` is injected, measured; the structured signal `api_error_status == 401` is recognized
#:   separately by `podwatcher.agentresult.classify`).
#: ⛔ Bare `401` is not matched: quoting an HTTP 401 error in the body (common in bug-fixing sessions) does not mean this
#:   process failed to authenticate; on a real auth failure these English sentences are always at the end of the output, in the
#:   same tail window as the rate-limit banner.
AUTH_FAILURE_RE = re.compile(
    r"not\s+logged\s+in"
    r"|please\s+run\s+/login"
    r"|oauth\s+(?:access\s+)?token\s+(?:is\s+invalid|has\s+expired|expired)"
    r"|failed\s+to\s+authenticate"
    r"|invalid\s+api\s+key"
    r"|invalid\s+bearer\s+token"
    r"|\"type\"\s*:\s*\"authentication_error\"",
    re.IGNORECASE,
)
#: Cloudflare block page ("Attention Required! | Cloudflare" / cf-ray / "Just a moment..." …): the claude CLI wraps it as an
#: HTTP 403 "Failed to authenticate", which `AUTH_FAILURE_RE` would misread as bad credentials → cool down a good account +
#: alert the owner to log in again. It is actually **transient** (a different egress / retrying later fixes it). The criterion
#: was copied verbatim from Gideon's `dev/quota.py::CLOUDFLARE_RE` (dev-harness design model-accounts.md §6.2, "Cloudflare 403
#: block page: Gideon recognized it, dev-harness did not → merged into the pool"; pitfall card
#: docs/pitfalls/failover/cloudflare-403-is-not-auth-failure.md).
#: Split into two tiers (pool v0.5.0 review): **wording of the block page itself** (strong) counts on its own; **header /
#: parameter names** like `cf-ray` / `cf-chl` (weak) also show up in normal HTTP output (a real 401's response headers carry
#: cf-ray) ⇒ the weak ones only count together with a 403. ⛔ Do not let one response header turn a real auth failure / real
#: rate limit into "transient".
CLOUDFLARE_RE = re.compile(
    r"attention\s+required!?\s*\|\s*cloudflare"
    r"|just\s+a\s+moment\.\.\."
    r"|sorry,\s+you\s+have\s+been\s+blocked"
    r"|cloudflare\s+ray\s+id"
    r"|cloudflare\s+temporary\s+block",
    re.IGNORECASE,
)
CLOUDFLARE_WEAK_RE = re.compile(r"\bcf-ray\b|cf-chl|cf_chl", re.IGNORECASE)
_HTTP_403_RE = re.compile(r"(?<![0-9A-Za-z_-])403(?![0-9A-Za-z_-])")   # ⛔ do not match a 403 embedded in a hex id / cf-ray
#: Marker written into detail when something is classified as a Cloudflare block (prepended when the raw text has no
#: recognizable wording, so downstream can grep it; `CLOUDFLARE_RE` recognizes it too).
CLOUDFLARE_TAG = "Cloudflare temporary block"


def is_cloudflare_block(output: str | None, *, status=None) -> bool:
    """Tail variant: is the last `TAIL_CHARS` characters of the output a Cloudflare block (pure function): block-page wording
    (`CLOUDFLARE_RE`), or `cf-ray` and the like (`CLOUDFLARE_WEAK_RE`) **and** a 403 (if `status` is given, only it counts;
    otherwise look for a standalone 403 in the tail)."""
    if not output:
        return False
    tail = output[-TAIL_CHARS:]
    if CLOUDFLARE_RE.search(tail):
        return True
    if not CLOUDFLARE_WEAK_RE.search(tail):
        return False
    if status is not None:
        return status == 403          # caller gave the real status code: trust only it (a 401 with a cf-ray header is still an auth failure)
    return bool(_HTTP_403_RE.search(tail))


#: The **exact** fix shown to the owner on an auth failure (the SECRETS.md §5.6 procedure, one shared text). `{config_dir}` is
#: filled in by the caller.
#: Since 2026-10-12 automation uses only setup-tokens, stored centrally on the NAS ⇒ the fix is "pull / re-mint and write back to
#: the NAS"; ⛔ it no longer says "run /login once" (that would lead automation back to login). Command: `bin/account-token`
#: (manual: docs/design/claude-auth-token.md).
#: The fix is written as one complete pasteable line (`cd <repo root> && …`, naming the machine; criterion
#: `accounts.authalert.paste_line`) ⇒ it needs the local host name / fleet list at call time, so `AUTH_FIX_HINT` is generated
#: lazily by a module-level `__getattr__` (callers keep using `RL.AUTH_FIX_HINT.format(config_dir=…)`).


def auth_fix_hint() -> str:
    """Generator for `AUTH_FIX_HINT` (keeps a single `{config_dir}` format slot; never raises)."""
    try:
        from model_accounts import authalert as _AA  # noqa: PLC0415
        pull = _AA.paste_line("bin/account-token pull")
        mint = _AA.paste_line("bin/account-token mint <account>", on="mac")
    except Exception:  # noqa: BLE001
        pull, mint = ("`bin/account-token pull` (in the local agent-dev-harness repo root)",
                      "`bin/account-token mint <account>` (on the mac)")
    esc = lambda t: t.replace("{", "{{").replace("}", "}}")  # noqa: E731
    return ("This account's setup-token (`{config_dir}/.oauth-token`) is missing or invalid. "
            "1) If the NAS has a newer one, pull it: " + esc(pull) + "; "
            "2) if it is still invalid (browser authorization; the new token is written back to the NAS and every machine pulls it): "
            + esc(mint) + ". "
            "⛔ Do not switch to /login -- automation uses setup-tokens only")


def __getattr__(name):
    if name == "AUTH_FIX_HINT":
        return auth_fix_hint()
    raise AttributeError("module %r has no attribute %r" % (__name__, name))


def is_auth_failure(output: str | None) -> bool:
    """Tail variant: do the **last TAIL_CHARS characters** of the output contain auth-failure wording (pure function; word list
    `AUTH_FAILURE_RE`).

    Note: why a separate class: "Not logged in" used to be treated as an ordinary rc=1 failure → no account switch, no pause,
      a blind retry every 8 minutes that burned all 5 self-heal attempts, and the final alert never mentioned authentication.
    """
    if not output:
        return False
    if is_cloudflare_block(output):
        return False                   # the CLI wraps a Cloudflare block page as "Failed to authenticate": credentials are fine (`CLOUDFLARE_RE`)
    return bool(AUTH_FAILURE_RE.search(output[-TAIL_CHARS:]))


def should_failover(output: str | None) -> bool:
    """Is this failure **worth switching accounts** for.

    Note: = real rate limit, **excluding** transient overload (see the module docstring): a 529 hits every account alike, and
      switching loses the session context. Writing it as `is_rate_limited(x) and not is_transient_overload(x)` is wrong -- when a
      real rate-limit banner also contains wording like "try again later", the overload branch would grab it and we would not
      switch. So this asks **only** about the rate limit.
    """
    return is_rate_limited(output)


# ═══════════════════════════════════════════════════════════════════════════
# "What wall-clock time does the banner mean?" -- the **single source of truth** for parsing the reset instant (2026-08-21)
#
# ## What this fixes (the time zone, not the hour)
# The banner prints only a wall-clock time (`resets 4pm`), with **no date and possibly no time zone**. The old implementation
# interpreted a zone-less time as **UTC** -- but claude prints the banner **on this machine** in **local time**. So on a machine
# in PDT (-7):
#
#     hit the limit at 17:54 local · banner `resets 4pm` (= 16:00 local, an hour ago; the limit should already be lifted)
#     old implementation → 2026-08-22 16:00Z = 15 hours ahead → clamped by `MAX_WAIT_SEC` to a wasted **6-hour** wait
#
# The direction of the error also **drifts with local time**: the same banner parsed in the local morning lands in the past
# (correct), in the evening it lands in the future. That is exactly how the full test suite suddenly went red on 2026-08-21
# (the fixtures in `tests/test_watcher_ratelimit_wiring.py` used a zone-less banner).
#
# ## Criteria (two of them; do not add a third)
#   1. **The banner's own time zone wins** (`resets 1pm (UTC)` / `resets 7pm (America/Los_Angeles)` -- both occur in real
#      samples);
#   2. none / unrecognized → **the machine's local time zone** (`local_tz()`). ⛔ **Never UTC.**
#
# ## Samples (mac ~/.claude/projects + ~/.pm2/logs + ~/Library/Logs, measured 2026-08-21)
#   · ≈ 700 lines with a zone, **all** `(America/Los_Angeles)`, == the zone `/etc/localtime` points to
#     → the banner prints local time; newer Claude Code versions simply print the zone name as well;
#   · the zone-less form `You've hit your session limit · resets 3:45pm` appears in **Anthropic's official docs**
#     (text captured in a session) -- the older / documented form, also a local wall-clock time;
#   · the **weekly quota** banner also carries a **date** (added 2026-08-21, see the next section).
#
# ═══════════════════════════════════════════════════════════════════════════
# **Date forms** of the weekly-quota banner (2026-08-21)
#
# ## What this fixes
# The session-quota banner prints only a wall-clock time (`resets 4pm`), but the **weekly quota** banner also prints a date:
#
#     You've hit your weekly limit · resets Aug 11 at 6am (America/Los_Angeles)   ← the most common
#     You've hit your weekly limit · resets Aug 11, 1pm (UTC)                   ← comma-separated
#     You've hit your weekly limit · resets Mon 12:00am                          ← weekday, no zone
#
# The old `RESET_RE` required a **digit right after** `resets` ⇒ none of the three matched ⇒ fell back to
# `DEFAULT_WAIT_SEC` (30 min), and the `None` branch of `next_wait_sec` **deliberately leaves the backoff counter alone**
# ⇒ a weekly quota that may take days to reset was **retried every 30 minutes**, one to two hundred times.
#
# ## Samples (mac `~/.pm2/logs` + `~/Library/Logs`, counts measured 2026-08-21)
#     195  weekly · resets Aug 11 at 6am (America/Los_Angeles)
#     113  weekly · resets Aug 4 at 6am (America/Los_Angeles)
#      32  weekly · resets Aug 11, 1pm (UTC)
#      18  weekly · resets Jul 28 at 6am (America/Los_Angeles)
#      14  weekly · resets Aug 16 at 4pm (America/Los_Angeles)
#       7  weekly · resets Aug 18 at 6am (America/Los_Angeles)
#       6  weekly · resets Mon 12:00am
#   ≈385 lines (matches the "about 350" estimate). There are another 152 lines of `weekly · resets 6am (America/Los_Angeles)`
#   -- **no date**; the old implementation already handled those, so do not count them as part of this fix.
#
# ## Criteria (one rule per form; do not mix them)
#   1. **month + day** (`Aug 11`): the banner **does not print a year** → candidates = the same month/day in
#      `{this year - 1, this year, this year + 1}`, pick the one **closest to now**. That solves year boundaries: a 12/31
#      banner read on 1/1 → picks **last year's** (lands in the past → takes the "already passed" branch); a 1/2 banner read
#      on 12/31 → picks **next year's**.
#   2. **weekday** (`Mon`): candidates = that day this week and 7 days before it; again pick the closest.
#   3. **time only** (the old form): **one** candidate = **today** in the source zone. ⛔ Do not add yesterday / tomorrow
#      candidates -- that would overturn design decision B from 2026-08-12 (see the note on `parse_reset_instant` below).
#
# ## ⛔ The 6-hour cap **stays** (this is a judgement call; the answer is recorded here, do not change it back)
# A weekly quota may take days, and `next_wait_sec` still clamps the wait into `[now+5min, now+6h]` ⇒ even with correct
# parsing we **probe every 6 hours**. Why not lift the cap:
#   · the cap exists because "the banner is unreliable" (original author's note: observed: window reset ~hourly while the
#     banner still said 4pm). **Lifting it = betting the banner is right**; losing that bet means a pod sleeps for days unnoticed;
#   · the cost of clamping is **bounded and small**: one fast-failing call, 12 over 3 days; the cost of not clamping is **unbounded**;
#   · the win here does not need the cap lifted: **30 min → 6 h = 11/12 fewer retries** (from 144 down to 12 over 3 days).
# The only real loss: when a weekly quota is lifted **early** we may sleep up to 6 extra hours -- exactly the trade
# `MAX_WAIT_SEC` already accepted (it is the ceiling meant to avoid "losing a whole day").
# ═══════════════════════════════════════════════════════════════════════════

#: Month name → month number. Uses the first 3 letters, so `Aug` / `August` / `Aug.` all work.
MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
          "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
#: Weekday name → `datetime.weekday()` number (Monday = 0).
WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}

#: The shape of "when does it reset" in the banner. **Single source of truth** -- `pod_watcher._parse_rate_limit_reset`
#: delegates to this module; do not copy it at call sites (this repo already got burned once: `_RATE_LIMIT_RE` missed 529).
#: The date part is **optional**: present = weekly-quota form (`Aug 11 at 6am` / `Aug 11, 1pm` / `Mon 12:00am`),
#: absent = the old time-only form (`4pm` / `3:45pm`). ⛔ The date part must come **right after `resets`**; do not let it
#: float around the sentence -- `resets at 4pm` deliberately still does not parse (see the regression lock).
RESET_RE = re.compile(
    r"resets?\s+"
    r"(?:"
    r"(?:(?P<mon>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(?P<day>\d{1,2})"
    r"|(?P<wd>mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?)"
    r"(?:\s*,)?\s*(?:at\s+)?"
    r")?"
    r"(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ampm>am|pm)?\s*(?:\((?P<tz>[^)]+)\))?",
    re.IGNORECASE)


def local_tz():
    """The machine's time zone (tzinfo). **This is how a zone-less banner is interpreted -- not UTC.**

    Prefers an **IANA name** (`TZ` env var → `/etc/localtime` symlink) so the hour around a DST boundary is computed
    correctly (a fixed-offset tzinfo converts "today 16:00" using the offset **right now**, which is off by one hour on one
    day each spring and fall). Only if neither is available fall back to "the current offset"
    (`datetime.now().astimezone().tzinfo`).

    ⚠ Reading `TZ` first is deliberate: tests can switch zones with `monkeypatch.setenv("TZ", ...)` without touching
    **process-global** state like `time.tzset()` (which would leak into other tests in the same suite).
    """
    name = (os.environ.get("TZ") or "").strip().lstrip(":")
    if not name:
        try:
            p = os.path.realpath("/etc/localtime")
        except OSError:
            p = ""
        if "/zoneinfo/" in p:
            name = p.split("/zoneinfo/", 1)[1]
    if name:
        try:
            from zoneinfo import ZoneInfo  # noqa: PLC0415
            return ZoneInfo(name)
        except Exception:  # noqa: BLE001 -- unknown name → fall back to the current offset below
            pass
    return datetime.now().astimezone().tzinfo or timezone.utc


def banner_tz(tzname):
    """Zone name in the banner's parentheses → tzinfo; empty / unrecognized → `None` (caller falls back to the local zone)."""
    name = (tzname or "").strip()
    if not name:
        return None
    try:
        from zoneinfo import ZoneInfo  # noqa: PLC0415
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001
        return None


def _reset_candidates(ref, m, hour, minute):
    """The banner's date / weekday / bare time → **list of candidate instants** (all in `ref`'s zone). Pure function.

    One rule per form (see the comment "Criteria (one rule per form; do not mix them)" above):
      · month + day → three year candidates (year boundaries are resolved by "pick the closest");
      · weekday → that day this week and 7 days before it (a week further either way can never be closer, so not listed);
      · bare time → **exactly one** candidate = today. ⛔ Do not add yesterday / tomorrow; that would overturn decision B.
    Bad values (`resets 99pm` / `Feb 30`) → that candidate is dropped; none left = unparseable.
    """
    def at(year, month, day):
        return ref.replace(year=year, month=month, day=day,
                           hour=hour, minute=minute, second=0, microsecond=0)

    mon = (m.group("mon") or "").lower()[:3]
    wd = (m.group("wd") or "").lower()[:3]
    out = []
    if mon:
        month, day = MONTHS[mon], int(m.group("day") or 0)
        for year in (ref.year - 1, ref.year, ref.year + 1):
            try:
                out.append(at(year, month, day))
            except ValueError:      # Feb 30 / Feb 29 in a non-leap year / bad time -- drop only this candidate
                continue
    elif wd:
        try:
            base = at(ref.year, ref.month, ref.day)
        except ValueError:
            return []
        base += timedelta(days=(WEEKDAYS[wd] - ref.weekday()) % 7)
        out = [base, base - timedelta(days=7)]
    else:
        try:
            out = [at(ref.year, ref.month, ref.day)]
        except ValueError:
            return []
    return out


def parse_reset_instant(text, *, now=None, tz=None):
    """banner → the reset instant it states (UTC); unrecognized → `None`. **Pure function.**

    · Time-zone criteria: see "Criteria (two of them)" above; `tz` exists only so tests can inject "the local zone"
      (defaults to `local_tz()`).
    · Date criteria (the weekly `Aug 11 at 6am` / `Mon 12:00am`): see `_reset_candidates`.
    · `now` exists only for test injection and **must be an aware datetime** (naive raises immediately rather than silently
      being off by a whole time zone).
    · Note: **an instant that has already passed is not rolled forward to the next period** (design decision B): returning a
      **past instant** is intentional; the caller (`next_wait_sec`) reads it as "the limit was lifted long ago, I just parsed
      it late" → retry at the 5-minute floor + backoff. ⛔ Do not add the roll-forward back "so the result is always in the
      future": that creates a cliff (wait 5 minutes at 20:59, 6 hours at 21:00). **Same for date / weekday forms**: pick the
      candidate **closest to now**, which may be in the past.
    """
    if not text:
        return None
    m = RESET_RE.search(text)
    if not m:
        return None
    hour, minute = int(m.group("h")), int(m.group("m") or 0)
    ampm = (m.group("ampm") or "").lower()
    if ampm == "pm" and hour != 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    if now is not None and now.tzinfo is None:
        raise ValueError("parse_reset_instant(now=) must be an aware datetime (a naive one would silently be off by a time zone)")
    zone = banner_tz(m.group("tz")) or (tz if tz is not None else local_tz())
    try:
        ref = now.astimezone(zone) if now is not None else datetime.now(zone)
        cands = _reset_candidates(ref, m, hour, minute)
    except Exception:  # noqa: BLE001 -- zone / date cannot be computed → treat as unparseable (never guess)
        return None
    if not cands:
        return None
    return min(cands, key=lambda d: abs((d - ref).total_seconds())).astimezone(timezone.utc)


# ═══════════════════════════════════════════════════════════════════════════
# "Hit a rate limit -- when do we try again?" -- the **single source of truth** for the wait duration (design decision B,
# 2026-08-12)
#
# ## What this fixes (a measured cliff; do not change it back)
# Old implementation: the banner says "resets 4pm", the parsed **today 4pm has already passed** → `target += 1 day` rolls to
# tomorrow → clamped by `min(target, now+6h)` to **a full 6 hours**. Measured: parsed at 20:59 PDT → wait 5 minutes; parsed at
# 21:00 PDT → wait **6.00 hours**. It triggers more often than it seems -- the banner is produced when the subprocess **starts**
# but parsed only after it returns, and `_run_pod_resume` times out at 1800 s, `_respond` at 2400 s, so any reset on the hour
# falling into that window triggers it.
#
# ## Decision = B
# Parsed instant **already passed** → **do not roll to tomorrow**; treat it as "the limit was lifted long ago, I just parsed it
# late" → retry at the **5-minute floor**. If it really has not recovered, we only waste one call and get a fresh banner to
# compute from (**self-correcting**).
# But **back off** to avoid frantic retries: 5 min → 15 → 45 → 135 …, **still capped at `MAX_WAIT_SEC` (6 h)**.
#
# ⛔ **Do not remove the 6 h cap**: it has a reason -- the author knew the banner is unreliable ("observed: window reset
#    ~hourly while the banner still said 4pm"); 6 h is the safety net against "losing a whole day", and the backoff uses it as
#    its ceiling.
# ═══════════════════════════════════════════════════════════════════════════

#: Minimum wait (never busy-retry).
MIN_WAIT_SEC = 300
#: Maximum wait (= the backoff ceiling; see "Do not remove the 6 h cap" above).
MAX_WAIT_SEC = 21600
#: Fallback when the banner has **no time at all** (the old implementation's 30 min, unchanged).
DEFAULT_WAIT_SEC = 1800
#: Extra wait after the parsed reset instant (clock skew + server-side settlement delay).
BUFFER_SEC = 120

#: How long to wait (seconds) the n-th consecutive time "the reset instant already passed". **The last step = `MAX_WAIT_SEC`**;
#: anything beyond uses the last step.
ELAPSED_BACKOFF_SEC = (300, 900, 2700, 8100, MAX_WAIT_SEC)
#: Key name of the backoff counter in pod/watch state (**single source of truth**; do not hand-write the literal at call sites).
BACKOFF_KEY = "rate_limit_backoff"


def elapsed_backoff_sec(n) -> int:
    """The `n`-th consecutive time "the banner's instant has long passed" → seconds to wait this time (capped at `MAX_WAIT_SEC`).

    `n` = **how many times it has already happened** (0 = first time); bad / negative values count as 0 (fail-safe to the
    shortest step: one extra try costs one call, one try too few costs a wasted 6-hour wait).
    """
    if not isinstance(n, int) or isinstance(n, bool) or n < 0:
        n = 0
    return ELAPSED_BACKOFF_SEC[min(n, len(ELAPSED_BACKOFF_SEC) - 1)]


def backoff_count(st) -> int:
    """Read the backoff counter from state (**read-only**; missing key / bad value → 0). Persisting it is the caller's job, see `BACKOFF_KEY`."""
    if not isinstance(st, dict):
        return 0
    n = st.get(BACKOFF_KEY)
    if not isinstance(n, int) or isinstance(n, bool) or n < 0:
        return 0
    return n


def next_wait_sec(parsed_ahead_sec, backoff_n=0):
    """→ `(seconds to wait this time, backoff counter to use next time)`. **Pure function; this module's only wait-duration criterion.**

    · `parsed_ahead_sec` = (reset instant parsed from the banner − now) in seconds; `None` = the banner has no time.
    · Three branches, **each fixing one problem**:
      1. `None` (unparseable) → the old fallback `DEFAULT_WAIT_SEC`, **backoff counter left untouched**
         (this has nothing to do with "reset instant already passed", so neither increment nor reset it);
      2. `<= 0` (**already passed**) → walk the backoff ladder, counter +1 -- this is decision B itself;
      3. `> 0` (the banner points to the future = the banner is trustworthy this time) → wait for it + `BUFFER_SEC`,
         **counter reset to 0** (= the first branch of "reset after one success"; the second is at the caller: reset once a
         round really succeeds).
    · 1 and 3 are both clamped into `[MIN_WAIT_SEC, MAX_WAIT_SEC]` (identical to before the change).
    """
    n = backoff_n if (isinstance(backoff_n, int) and not isinstance(backoff_n, bool)
                      and backoff_n >= 0) else 0
    if parsed_ahead_sec is None:
        return _clamp(DEFAULT_WAIT_SEC), n
    try:
        ahead = float(parsed_ahead_sec)
    except (TypeError, ValueError):
        return _clamp(DEFAULT_WAIT_SEC), n
    if ahead != ahead or ahead in (float("inf"), float("-inf")):   # NaN / ±inf → treat as unparseable
        return _clamp(DEFAULT_WAIT_SEC), n
    if ahead <= 0:
        return elapsed_backoff_sec(n), n + 1
    return _clamp(ahead + BUFFER_SEC), 0


def _clamp(sec) -> int:
    return int(max(MIN_WAIT_SEC, min(float(sec), MAX_WAIT_SEC)))


if __name__ == "__main__":
    import sys
    sys.exit(main())
