# -*- coding: utf-8 -*-
"""accounts.failover -- when the current account is rate-limited, **switch to another account that still has quota and
carry on** (2026-08-08).

## What it fixes
Each of three machines has two claude accounts (`claude` / `claude_all`). But `accounts.balance` picks an account **only
when a new session is created** -- its own docstring says "an existing session is resumed as-is, the account is fixed,
never re-picked". So when a run hit a rate limit halfway through, both watchers simply **waited**:

    p1 PR#1323 rate-limited, waiting until 2026-08-06T05:02:00+00:00 before responding (round not counted)

while the other account was often completely fresh -- hours wasted. This module adds the missing step: **rate limit →
probe the other account → switch if it has quota**.

## The cost of switching must be stated (it is not free)
claude stores sessions per **config dir**, and `--resume <session_id>` cannot cross dirs → switching = **the session_id
must be dropped**, and the next round starts a **new session** on the new account. Fortunately both watchers' prompts are
**self-contained per round** (the task / feedback is written out in full), so work continues in a new session, only the
accumulated conversation context is lost. **This cost must be logged honestly**, never dropped silently.

## Ping-pong prevention (worse without it)
The account we switch to may also be rate-limited → switch back → spin. So accounts already tried are recorded **per rate-limit
event** (`account_tried`); once both have been tried we just wait (the original behavior). When the event expires (6 h by
default) the record is cleared, so the next rate limit has candidates again.
Note: changed 2026-11-19 (reported symptom: "the main claude account has quota, why doesn't it switch automatically?"):
  the "do not switch back" criterion changed from "tried during this event" to "**its window has not reset since that
  failure**" -- criterion `held()`, with the reset instant recorded in a second ledger `RESET_KEY` (the instant given by the
  banner / quota headers, `note_reset`). Reset instant passed = the window has reset = probe it again even if it was tried in
  this event; only when the reset instant is **unknown** fall back to the old criterion (time tried + TTL).
  Incident (2026-11-19): claude_all hit its 5h window (resetting at 12:20) while claude had long recovered, yet the pod sat
  waiting until 12:21 because "both claude and claude_all were already tried during this rate-limit event".

## Single source for the criterion
"Does this account still have quota" reuses `accounts.balance.probe_account` (**`reply_probe=True`**: really send one tiny
message over the same auth path as the real work) -- no separate rate-limit detection (iron rule 5).
Note: since 2026-10-27 that "tiny message" = a direct `POST /v1/messages` with the setup-token, **reading remaining quota from
  the response headers** `anthropic-ratelimit-unified-5h/7d-*` (`model_accounts.quotahdr`; manual
  `docs/design/account-quota-probe.md`). The sections below describing "quota unreadable → reply can only tell whether it
  answers" are the situation **before that change**, kept as incident history; accounts with a token now always use the quota
  headers, and only missing headers fall to "cannot tell" (`quota_unknown`). Observed outputs: a rate-limited account returns
`rate limit hit` (the banner comes back immediately); with usage parsed and over the threshold it returns something like
`current week(all) 100% > 90%`; a usable account's reason starts with "usable". **Why not the zero-token `/usage` path: see
the next section.**

## Note: the verdict must be three-state: has quota / no quota / **cannot tell** (2026-08-11)
The probe **failing to tell** used to look exactly like the probe saying "has quota" -- the textbook case of "silence = a
broken guard looks the same as all-clear". The final `return usable=True` in `probe.decide` assumes "step 1 (the reply probe)
already proved the account runs", but on the zero-token path (`reply_probe=False`) step 1 is **hard-coded**
`reply_out='ok', reply_rc=0` -- nothing was probed; when `/usage` also yields no percentage, both evidence sources are empty,
yet it ends with `usable (session=None% week=None%)` -- **zero evidence, yet "usable"**. So this module expresses the probe
result with the three-state `quota_state()`, not a bool.

## Note: the real cause of "cannot tell" + **a disproven fix** (2026-08-12; two experiments' worth -- do not go back)

**Incident**: three Wave-1 pods on one machine all sat at `status=working` / `acct=claude_all` / **`account_tried=[]`**
(= `apply_switch` never ran) for 70 minutes, while the spare account had 89% of its session quota. The log always said
`no switch (quota cannot be determined (claude: usable (session=None% week=None%)))` -- "do not switch when we cannot tell"
had turned into "**never switch**".

**Why it could not tell**: `default_probe` used the zero-token path (`reply_probe=False`), which relied entirely on scraping
percentages from `/usage`; and **with `CLAUDE_CODE_OAUTH_TOKEN` injected, `/usage` does not render the quota panel at all**
(the full output was measured at 6 lines: a trust warning + the `Total cost / duration / Usage` cost footer). For every config
dir with an `.oauth-token` file this path **structurally** never yields a percentage.

**⛔ Disproven fix: "just don't inject the token for read-only probes".** That does show the panel (without injection both
dirs reported `session 12% / week 57%`), but **that is a different account's quota**. The decisive experiment (same
`CLAUDE_CONFIG_DIR=~/.claude_all`, same prompt):

    A. with CLAUDE_CODE_OAUTH_TOKEN (= how the pod really runs) → You've hit your session limit · resets 5pm   ← still rate-limited
    B. without the token (= the "read-only, no injection" probe)  → OK                                          ← usable

⇒ **`.oauth-token` and that config dir's login credentials (`.credentials.json` / keychain) are two different identities with
   two independent quota buckets.** Probing without injection = probing **an account the pod is not even using**; seeing 89%
   there and switching means the real run still uses the rate-limited token → fails immediately → back to switch-spinning,
   and this time **acting on confidently wrong data**.
   (Corroboration: without injection the two config dirs reported **bit-for-bit identical** panels -- because both read the
   same login identity.)
   "Cannot tell" at least takes the conservative branch; **being confidently wrong** is far more dangerous.

**The correct fix**: to judge "does the identity we actually use still have quota", the only way is to **really send one tiny
message over the same auth path** -- `default_probe` now uses **`reply_probe=True`** (step 1 of `probe.decide`, which already
existed), **keeping the token injection**: has quota → instant `OK`; no quota → instant banner (rate limits return
**immediately**, almost free). Cost guard = the shortest prompt + **bounded by `account_tried`** (within one rate-limit event
each account is probed at most once).
⚠ The env is built by `balance.probe_env`, which **always strips an inherited token first** (pr-qa's
`pick_claude_account.sh` exports it) -- otherwise we would again probe this account with another account's credentials.
⚠ **Do not remove token injection from the probe path**: regression lock
`tests/test_account_balance.py::test_probe_env_matches_the_real_run_env` (mutation-tested: remove the injection → the lock
goes red).

## Note: defense in depth: `unknown` **may be tried once** (2026-08-12 design decision; do not go back to "can't tell, so wait")
The probe can still break in other ways (timeout / claude installation broken / output format changes again), and "probe
broken" must not mean "hours of doing nothing" -- the costs are badly asymmetric:
  · cost of not switching = three pods idle for 70 minutes (measured);
  · cost of trying once = one `claude -p` that **exits within seconds** (the rate-limit banner comes back immediately; the
    measured `launch-<ticket>.log` was 64 bytes).
So when there is **no available candidate at all**, `pick_failover` may pick one `unknown` candidate and **blind-try it once**,
bounded by the existing `account_tried` ledger: within one rate-limit event **each account is tried at most once**; still
rate-limited after the try → recorded → wait per the banner.
⛔ `exhausted` (probed, definitely no quota) **never takes part** in blind tries -- that is a known fact, trying is pure waste.
⛔ And never regress to the old switch-spinning: ping-pong prevention does not rely on discipline but on `apply_switch`
   recording into `account_tried` every time (regression lock
   `tests/test_account_failover.py::test_blind_try_happens_at_most_once_per_event`; mutation-tested: remove those two
   recording lines → the lock goes red).
⛔ available always **beats** unknown: accounts with evidence are switched to first; blind tries are only the fallback.
"""
from __future__ import annotations

import hmac
import os
import time

__all__ = ["ACCOUNT_KEYS", "usable", "quota_state", "QUOTA_AVAILABLE", "QUOTA_EXHAUSTED",
           "QUOTA_UNKNOWN", "pick_failover", "apply_switch", "TRIED_TTL_SEC",
           "enabled", "default_probe", "current_account", "switch_env", "failover_once",
           "ENV_TOKEN_ACCOUNT",
           "FailoverDisabled", "DEC_NOT_LIMITED", "DEC_OFF", "DEC_SWITCHED", "DEC_NO_SWITCH",
           "DEC_STATES", "probe_blind", "BLIND_TRIED_KEY", "blind_tried",
           "evidence", "switch_label", "switch_reason", "EV_USAGE", "EV_REPLY", "EV_ASSERTED",
           "EV_NONE", "EV_BASES", "LABEL_SWITCH", "LABEL_WEAK", "LABEL_BLIND",
           "WEEK_UNKNOWN_NOTE", "DEC_API", "LABEL_API", "DEC_AGY", "LABEL_AGY", "after_no_switch",
           "RESET_KEY", "account_resets", "note_reset", "note_probed", "held"]

#: State keys that change together on a switch (config_dir must follow account, or the subprocess uses the wrong config dir).
ACCOUNT_KEYS = ("account", "config_dir", "session_id")
#: Lifetime of "this rate-limit event": after it, the tried record is cleared (otherwise one rate limit's record would block
#: all future switches forever).
TRIED_TTL_SEC = int(os.environ.get("ACCOUNT_FAILOVER_TRIED_TTL", "21600") or 21600)  # 6h
#: Second ledger of "which accounts were switched to as a **blind try**" (audit trail only: keeps "cannot tell → tried once,
#: still rate-limited" distinguishable from "already tried this round").
#: ⛔ Deliberately **not** stored in `account_tried`: that ledger's values must stay numeric timestamps, because
#:    `lib/podwatcher/emptysession.py` and the watcher's self-heal criteria read it (changing the value type = silently
#:    changing someone else's criterion).
BLIND_TRIED_KEY = "account_blind_tried"
#: "When this account was last seen out of quota, when does its window reset" → `{account: epoch seconds}`.
#: The ping-pong criterion (`held`) reads it: reset instant not reached = do not switch to it; reached = the window has reset,
#: probe as usual.
#: ⛔ Likewise **not** stored in `account_tried` (that ledger's values must be "switch time"; `emptysession` uses its max to
#:    decide "just switched").
RESET_KEY = "account_reset_at"


#: The three states of `quota_state`. **Do not add a fourth**, and do not fold unknown into the other two (see module docstring).
QUOTA_AVAILABLE = "available"    # **positive evidence**: really read the usage numbers and under the limit, or the probe said ok
QUOTA_EXHAUSTED = "exhausted"    # **negative evidence**: full / rate-limit words matched / explicitly judged unusable
QUOTA_UNKNOWN = "unknown"        # **no idea**: both evidence sources empty (session=None% week=None%), probe error, probe did not run

#: Wording that counts as negative evidence (covers `balance`'s own over-threshold text like "current week(all) 100% > 90%").
#: Matched case-insensitively.
_LIMIT_WORDS = ("rate limit", "rate-limit", "rate-limited", "exceed", "> 9")
#: Prefix of the "probe **did not run**" reason in `probe.decide` -- it looks like a negative verdict but actually means
#: **no idea** (rc=124 timeout / rc=127 claude not found).
_PROBE_FAILED = "probe call failed"
#: Audit wording for the unknown branch (grepped in watcher logs; **keep tests/test_account_failover.py in sync if changed**).
_UNKNOWN_NOTE = "quota cannot be determined"
#: Audit wording for the **blind-try** branch. Deliberately starts with `_UNKNOWN_NOTE` -- it is also a "probe is blind" case,
#: so `probe_blind()` recognizes it (callers use that to suggest fixing the probe), yet it reads differently from "cannot
#: tell, so waiting".
_BLIND_NOTE = _UNKNOWN_NOTE + "; per the try-once rule, switching over for one round"
#: Audit wording for the switched-off (`ACCOUNT_FAILOVER=0`) branch. **Must be distinguishable from `_UNKNOWN_NOTE`**:
#: "per your switch I did not probe" and "I probed but the probe is blind" are different things; mixing them = once again
#: "broken looks the same as fine".
_OFF_NOTE = "automatic account switching is off (ACCOUNT_FAILOVER=0)"

#: **Decision codes** of `failover_once` / `pick_failover` (closed vocabulary). Callers branch on these, never on regexes over
#: the reason text.
DEC_NOT_LIMITED = "not-rate-limited"   # this failure is not a rate limit at all (529 blip / the run really failed) → caller keeps its behavior
DEC_OFF = "off"                        # master switch is off -- **no account was probed**; this is a switch, not a fault
DEC_SWITCHED = "switched"              # really switched accounts; `env` is usable
DEC_NO_SWITCH = "no-switch"            # rate-limited, but cannot switch (only one account / all tried / none has quota / **cannot tell**)
#: Third tier (2026-10-22): all subscription accounts judged exhausted → **keep the account**; from this run on claude uses the
#: `claude` account's API key (criteria all in `model_accounts.apileg`; `env` drops the OAuth token and injects
#: `ANTHROPIC_API_KEY`). `switched` is True (the caller retries with env as usual).
DEC_API = "api"
#: agy leg (2026-11-30, criteria in `model_accounts.agyleg`; only call sites passing `agy_ok=True` get it): all subscription
#: accounts exhausted, ranked before the API → **keep the account, do not activate the API**; `env` holds only the marker
#: `agyleg.LEG_ENV=agy`; the caller retries with env as usual, and `agyleg.route` reroutes when the process starts.
DEC_AGY = "agy"
DEC_STATES = (DEC_NOT_LIMITED, DEC_OFF, DEC_SWITCHED, DEC_NO_SWITCH, DEC_API, DEC_AGY)


class FailoverDisabled(RuntimeError):
    """Raised by `default_probe` when the master switch is off -- a **dedicated type**, not a plain RuntimeError.

    Note: why it must exist: `pick_failover` handles "could not probe" by recording the candidate as `QUOTA_UNKNOWN` with the
      text "quota cannot be determined (probe error RuntimeError)". So when switching was **deliberately turned off**, logs and
      messages would say "cannot tell" -- word for word the same as "the probe is really blind". The owner would go debug the
      probe when it was actually a switch they had turned off themselves. **Switched off and broken must be distinguishable.**
    """


def probe_blind(reason) -> bool:
    """Does this reason say "the probe is blind" (as opposed to "switched off") -- lets callers decide whether to fix the probe.

    The audit wording exists once (`_UNKNOWN_NOTE` / `_OFF_NOTE`); do not hand-write string comparisons at call sites.
    """
    text = str(reason or "")
    return _UNKNOWN_NOTE in text and _OFF_NOTE not in text


def quota_state(decision) -> str:
    """One probe result → **has quota / no quota / cannot tell** (three states; this module's only quota criterion).

    Input is the return value of `accounts.balance.probe_account` (= `probe.decide` + account/cached/usage_out/reply_probe),
    or a fake probe result injected by the caller. Order = **look for negative evidence first, then positive evidence; neither
    means unknown**:

      1. `ok is False` / any usage axis >= 100 → `exhausted` (`claude_all` hitting its weekly quota was measured as `week_pct=100`);
      2. reason is "probe call failed rc=…" / `quota_unknown is True` (quota headers missing) → `unknown`
         (**did not run / gave no headroom ≠ no quota**; do not use it as negative evidence);
      3. reason matches a rate-limit word / `usable is False` → `exhausted`;
      4. `ok is True` (the caller says outright the account is fine) / usage percentages parsed / `reply_probe is True`
         (the reply probe **really ran** and the account answered) → `available`;
      5. anything else → `unknown`.

    Note: **`usable is True` by itself is not positive evidence**: when both evidence sources are empty, `probe.decide` ends with
      `usable=True, reason="usable (session=None% week=None%)"` -- exactly the "blind verdict" this fixes (see the real-machine
      evidence in the module docstring). Judging available requires **one concrete piece of evidence** from item 4 above.
    """
    if not isinstance(decision, dict):
        return QUOTA_UNKNOWN                       # the probe did not even return a dict = no idea
    if decision.get("ok") is False:
        return QUOTA_EXHAUSTED
    # Note: all three axes count (`week_models` added 2026-08-16): besides `(all models)` the panel has **per-model** weekly
    #   axes (`Current week (Fable): 0%`). Missing them = an exhausted per-model weekly quota is invisible to the criterion,
    #   and the weekly quota is exactly the kind switching cannot fix -- being blind there is the most expensive failure.
    pcts = [v for v in [decision.get("session_pct"), decision.get("week_pct"),
                        *((decision.get("week_models") or {}).values()
                          if isinstance(decision.get("week_models"), dict) else [])]
            if isinstance(v, int) and not isinstance(v, bool)]
    if any(v >= 100 for v in pcts):
        return QUOTA_EXHAUSTED
    reason = str(decision.get("reason") or "")
    if _PROBE_FAILED in reason:
        return QUOTA_UNKNOWN
    if decision.get("quota_unknown") is True:
        # Note: quota headers missing / headers without numbers / neither 200 nor 429 -- **cannot tell**; ⛔ neither usable nor
        #   out of quota. Must come before the two negative-evidence checks below (these results have `usable=False` and would
        #   otherwise be misjudged as exhausted).
        return QUOTA_UNKNOWN
    if any(w in reason.lower() for w in _LIMIT_WORDS):
        return QUOTA_EXHAUSTED
    if decision.get("usable") is False:            # decide said no (over threshold etc.) without matching the words above
        return QUOTA_EXHAUSTED
    if decision.get("ok") is True or pcts or decision.get("reply_probe") is True:
        return QUOTA_AVAILABLE
    return QUOTA_UNKNOWN


# ═══════════════════════════════════════════════════════════════════════════
# Evidence strength: **on what grounds** do we say this account is usable (2026-08-16)
#
# Origin (a real log line from a pod at 20:26, translated verbatim):
#     p1 rate-limited @resume → **switched claude_all → claude** (probe found quota: claude still has quota (usable (session=None% week=None%)))
# Both percentages are None = **not a single headroom number was read**, yet the line reads like "probed, has headroom".
# `quota_state` judging available was not itself wrong (the reply probe really ran and the account really answered = positive
# evidence); what was wrong was **calling "can reply right now" "has quota"** -- the former covers only "this second", the
# latter implies "can keep running for a while". Shortly after, that pod's design-review **subagent** hit the weekly quota
# cap, right after our log had said "has quota".
#
# ⛔ This is the same disease as "printing can't-tell as all-clear". The fix is not a more conservative criterion (that would
#    regress to "never switch") but **wording that matches the evidence strength**: switch as before, but say exactly what we saw.
# ═══════════════════════════════════════════════════════════════════════════

#: Evidence levels (closed vocabulary). Callers pick wording / labels from these; never regex the reason text.
EV_USAGE = "usage-panel"      # usage numbers really read (quota response headers; legacy: the `/usage` panel) -- the **only** evidence that says "how much is left"
EV_REPLY = "reply-only"       # the reply probe really ran and the account answered -- proves only **it can reply right now**; quota unreadable
EV_ASSERTED = "asserted-ok"   # the caller / a stub says ok outright -- likewise no headroom numbers
EV_NONE = "none"              # no evidence at all
EV_BASES = (EV_USAGE, EV_REPLY, EV_ASSERTED, EV_NONE)

#: Labels in switch logs / messages (single source of truth; the watcher and `bin/account-failover` both take them from here).
LABEL_SWITCH = "switch account"
LABEL_WEAK = "switch account (only confirmed it can reply)"    # ← the honest wording when there is only reply evidence
LABEL_BLIND = "blind-try switch"
LABEL_API = "use API key"
LABEL_AGY = "use agy's bundled Claude (free)"

#: The clause that must follow whenever "quota unreadable" -- **the weekly quota is the axis switching cannot fix**; without
#: it the owner cannot decide "do we wait until Monday". ⛔ Do not reduce it to a bare "has quota".
WEEK_UNKNOWN_NOTE = "⚠ this does not mean \"has quota\": weekly quota unknown -- switching fixes the session quota, not the weekly quota"


def evidence(decision) -> dict:
    """One probe result → **what grounds we have**: `{state, basis, session_known, week_known, axes_text}`.

    · `state` = `quota_state` (still one three-state criterion; not re-judged here);
    · `basis` ∈ `EV_BASES`;
    · `session_known` / `week_known` = whether **each of the two axes** got a number (the weekly axis includes per-model axes);
    · `axes_text` = the one-line summary from `probe.describe_axes` (unreadable axes show `unknown`).
    """
    from model_accounts import probe as P  # noqa: PLC0415
    d = decision if isinstance(decision, dict) else {}
    axes = P.axes_of(d)
    session_known = axes["session"] is not None
    week_known = axes["week_all"] is not None or bool(axes["week_models"])
    if session_known or week_known:
        basis = EV_USAGE
    elif d.get("quota_unknown") is True:
        basis = EV_NONE                # the quota request answered but gave no headroom = no evidence that could say "usable"
    elif d.get("reply_probe") is True:
        basis = EV_REPLY
    elif d.get("ok") is True:
        basis = EV_ASSERTED
    else:
        basis = EV_NONE
    return {"state": quota_state(d), "basis": basis, "session_known": session_known,
            "week_known": week_known, "axes_text": P.describe_axes(axes)}


def switch_label(ev, *, blind: bool = False) -> str:
    """What this switch should be called in logs (**evidence strength decides the wording**). Blind > weak evidence > normal."""
    if blind:
        return LABEL_BLIND
    return LABEL_SWITCH if (ev or {}).get("basis") == EV_USAGE else LABEL_WEAK


def switch_reason(account: str, ev: dict, why: str = "") -> str:
    """Why we switch to `account` -- the sentence **matching the evidence strength** (single source of truth; do not hand-write at call sites).

    · panel read     → `probe found quota: <account> usage session quota=1% used · weekly quota(all models)=57% used`
    · reply only     → `only confirmed <account> can reply right now (…); quota unreadable: … ⚠ this does not mean "has quota" …`
    """
    ev = ev or {}
    if ev.get("basis") == EV_USAGE:
        return "probe found quota: %s usage %s" % (account, ev.get("axes_text") or "")
    from model_accounts import probe as P  # noqa: PLC0415
    src = {EV_REPLY: "the reply probe really ran and this account answered",
           EV_ASSERTED: "the caller said this account is usable"}.get(ev.get("basis"), "no evidence at all")
    # Include the probe's own words only when **they say something else** (when it is just `quota unreadable…`, the previous
    # clause already says the same thing).
    tail = ("; probe said: %s" % why) if (why and why != P.NO_USAGE_REASON) else ""
    return "only confirmed %s can reply right now (%s); quota unreadable: %s. %s%s" % (
        account, src, ev.get("axes_text") or "", WEEK_UNKNOWN_NOTE, tail)


def usable(decision: dict | None) -> bool:
    """"Is this account **confirmed** still usable" = `quota_state(...) == QUOTA_AVAILABLE` (one criterion; do not write another).

    Note: semantics tightened on 2026-08-11: previously "usage could not be parsed → usable (fail-open)". That fail-open pointed
      the wrong way -- it did not protect "do not write off the only usable account" (when no account can be picked the caller
      already falls back to "wait per the banner", so no account is ever written off), but rather **"switch even without
      evidence"**, at the cost of losing the session context + still being rate-limited after the switch (see the evidence in
      the module docstring).
    """
    return quota_state(decision) == QUOTA_AVAILABLE


def _ledger(st: dict, key: str, now: float) -> dict:
    """A "this rate-limit event" ledger → {account: ts}; entries expire automatically after TRIED_TTL_SEC."""
    raw = st.get(key) if isinstance(st, dict) else None
    if not isinstance(raw, dict):
        return {}
    return {a: ts for a, ts in raw.items()
            if isinstance(ts, (int, float)) and not isinstance(ts, bool)
            and now - ts < TRIED_TTL_SEC}


def _tried(st: dict, now: float) -> dict:
    """Accounts **already tried** in this rate-limit event → {account: ts} (the **only** ping-pong boundary, and the bound on blind tries)."""
    return _ledger(st, "account_tried", now)


def blind_tried(st: dict, now=None) -> dict:
    """Accounts **blind-tried** in this rate-limit event → {account: ts} (audit only: keeps the four cases distinguishable in logs)."""
    return _ledger(st, BLIND_TRIED_KEY, time.time() if now is None else now)


def _tried_labels(tried: dict, blind: dict) -> str:
    """Per-account labels in the "all tried" sentence -- blind-tried ones must be **called out** (separating the third and fourth cases)."""
    return ", ".join("%s (%s · blind-tried once, still rate-limited)" % (a, _UNKNOWN_NOTE) if a in blind else a
                     for a in sorted(tried))


def _epoch(v):
    """Reset instant → epoch seconds (float); accepts epoch numbers and aware datetimes, anything else is None (⛔ no guessing)."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v) if v > 0 else None
    ts = getattr(v, "timestamp", None)
    if callable(ts) and getattr(v, "tzinfo", None) is not None:
        try:
            return float(ts())
        except (OverflowError, OSError, ValueError):
            return None
    return None


def account_resets(st) -> dict:
    """`RESET_KEY` ledger → `{account: epoch seconds}` (bad values dropped; past instants returned as-is -- "already reset" is itself the fact the criterion needs)."""
    raw = st.get(RESET_KEY) if isinstance(st, dict) else None
    if not isinstance(raw, dict):
        return {}
    return {a: float(t) for a, t in raw.items()
            if isinstance(a, str) and isinstance(t, (int, float)) and not isinstance(t, bool) and t > 0}


def note_reset(st: dict, account: str, reset_at, *, now=None) -> bool:
    """Record "`account` is out of quota now; its window resets at `reset_at`" (**mutates** `st` in place). → whether it was recorded.

    `reset_at` = epoch seconds or an aware datetime (parsed from the banner / the quota headers' `reset_at`).
    Note: no **future** instant available (None / bad value / already passed) → **delete** this account's old record and return
      False: this failure's reset instant is unknown, and ⛔ the previous failure's "reset long ago" record must not vouch for
      it -- that would let an account that just hit a limit be treated as "window already reset" and switched back to at once.
      After deletion, `held` falls back to the old criterion for it (time tried + TTL).
    Also prunes other accounts' records whose **reset is more than `TRIED_TTL_SEC` in the past** (an append-only ledger keeps growing).
    ⛔ Do not prune ones that "just passed": "already passed" is exactly the fact `held` needs (= the window has reset, switching
      back is allowed); prune it and a tried account falls back to "reset unknown → hold for TTL". Pruning by TTL is safe: the
      matching `account_tried` stamp is no later than the record and expires before it."""
    if not isinstance(st, dict) or not isinstance(account, str) or not account:
        return False
    now = time.time() if now is None else now
    book = {a: t for a, t in account_resets(st).items() if t > now - TRIED_TTL_SEC and a != account}
    ra = _epoch(reset_at)
    ok = ra is not None and ra > now
    if ok:
        book[account] = ra
    st[RESET_KEY] = book
    _ledger_banner(account, reset_at, now)
    return ok


def _ledger_banner(account: str, reset_at, now: float) -> None:
    """Also shadow-write this real-run rate-limit hit into the NAS ledger (`ledgermirror.claude_banner`; reset instant unreadable = "until" unknown). ⛔ Never raises."""
    try:
        from model_accounts import ledger as _L  # noqa: PLC0415
        from model_accounts import ledgermirror as _M  # noqa: PLC0415
        _L.shadow(lambda: _M.claude_banner(account, reset_at, now=now, caller="failover.note_reset"))
    except Exception:  # noqa: BLE001
        pass


def note_probed(st: dict, r, *, now=None) -> list:
    """Accounts that `pick_failover` **found out of quota** this time → record the reset instant from the quota headers into
    `RESET_KEY`. → the accounts recorded.

    Only `exhausted` ones with a future `reset_at` are recorded; ones without an instant are skipped (⛔ and not deleted
    either: they were not switched to and are not in `account_tried`, so next time they are probed as usual, at the cost of
    one instant probe)."""
    out = []
    probed = (r or {}).get("probed") if isinstance(r, dict) else None
    if not isinstance(st, dict) or not isinstance(probed, dict):
        return out
    now = time.time() if now is None else now
    book = account_resets(st)
    for a, d in probed.items():
        if not isinstance(d, dict) or d.get("state") != QUOTA_EXHAUSTED:
            continue
        ra = _epoch(d.get("reset_at"))
        if ra is not None and ra > now:
            book[a] = ra
            out.append(a)
    if out:
        st[RESET_KEY] = book
    return out


def held(st: dict, now=None) -> dict:
    """Accounts that **must not be switched to** right now → `{account: release time in epoch seconds}` (the **only**
    ping-pong criterion, as revised).

    Criterion as decided on 2026-11-19: "the other account's window **has not reset since that failure**", ⛔ not "tried
    during this event":
      · `RESET_KEY` has its reset instant and it has not arrived → hold until then;
      · recorded and **already passed** → not held (the window has reset; probe as usual even if tried during this event --
        if the probe says it is still full, it is still full);
      · no reset instant recorded, but tried during this event (`account_tried`, within TTL) → fall back to the old
        criterion: hold until "time tried + `TRIED_TTL_SEC`" (when the reset instant is unknown, prefer fewer switches; this is
        the conservative boundary from before the revision -- ⛔ do not loosen it too, that would be blind-try spinning).
    """
    now = time.time() if now is None else now
    resets = account_resets(st)
    out = {a: t for a, t in resets.items() if t > now}
    for a, ts in _tried(st, now).items():
        if a not in resets:
            out[a] = ts + TRIED_TTL_SEC
    return out


def _held_labels(hold: dict, st: dict, now: float) -> str:
    """Per-account labels in the "window has not reset" sentence: release time (local) + whether held by reset instant or old TTL + blind tries called out."""
    resets = account_resets(st)
    blind = blind_tried(st, now)
    parts = []
    for a in sorted(hold):
        when = time.strftime("%m-%d %H:%M", time.localtime(hold[a]))
        why = ("window resets %s" % when) if a in resets else (
            "reset time unknown; tried during this rate-limit event, no switch before %s" % when)
        if a in blind:
            why += " · %s · blind-tried once, still rate-limited" % _UNKNOWN_NOTE
        parts.append("%s (%s)" % (a, why))
    return ", ".join(parts)


def pick_failover(st: dict, *, probe_fn, order=None, home=None, now=None, allow_blind: bool = True) -> dict:
    """The current account hit a rate limit → pick another account that can still run.

    Returns `{"account", "reason", "switched": bool, "state": <DEC_*>, "blind": bool}`;
    `account=None` when nothing can be picked (the caller goes back to "wait").
    `probe_fn(account) -> decision dict` is injected by the caller (production passes a wrapper of balance.probe_account;
    tests pass a fake) -- this function **never touches subprocesses** and is purely testable.

    Pick priority (**the order is load-bearing**, see "defense in depth" in the module docstring):
      1. `available` (**positive evidence**) -- pick the first one; always preferred;
      2. no available but some `unknown` → **blind-try the first unknown** (`blind=True`), bounded by `held` (accounts whose
         window has not reset / whose reset instant is unknown and were tried during this event are not picked again);
         skipped when `allow_blind=False` (the periodic re-check during a pause accepts only positive evidence,
         `accounts.podfailover.recheck`);
      3. only `exhausted` left → no switch (that is a **known fact**; trying is pure waste).
    Note: the result always includes `probed` (accounts probed this time → `{state, reply, reset_at}`): the caller passes it to
      `note_probed` to record reset instants.
    """
    from model_accounts import balance as B  # lazy import: tests can exercise the pure logic with probe_fn only
    now = time.time() if now is None else now
    home = home or os.path.expanduser("~")
    order = order or B.env_order()
    cur = (st.get("account") or "").strip() or "claude"

    viable = [a for a in B.logged_in_accounts(order, home) if a != cur]
    if not viable:
        return {"account": None, "switched": False, "blind": False, "evidence": None,
                "label": "", "state": DEC_NO_SWITCH, "probed": {},
                "reason": f"only {cur} is logged in on this machine; nowhere to switch"}

    hold = held(st, now)
    fresh = [a for a in viable if a not in hold]
    if not fresh:
        # Note: the fourth case: "window has not reset" (called "already tried this round" before the 2026-11-19 revision).
        #   For each account, state the release time + whether held by reset instant or old TTL; blind-tried accounts must be
        #   **called out**, otherwise they blur into "probed, definitely no quota". **All** held accounts are listed (including
        #   the current one: if it was blind-tried and hit again, "blind-tried once, still rate-limited" lands on it), same as
        #   before the revision.
        return {"account": None, "switched": False, "blind": False, "evidence": None,
                "label": "", "state": DEC_NO_SWITCH, "probed": {},
                "reason": "the other accounts' windows have not reset yet (%s); not switching back and forth, waiting"
                          % _held_labels(hold, st, now)}

    seen = []                   # [(account, state, probe's own words)] -- when nothing can be picked, explain **each** one
    probed = {}                 # {account: {"state", "reply"}} -- lets the third tier (`apileg.engage`) record "who is exhausted until when"
    for a in fresh:
        try:
            d = probe_fn(a)
        except FailoverDisabled:
            # Note: master switch off = **nothing was probed**, not "cannot tell". Short-circuit immediately: probing other
            #   accounts would say the same, and this must never end up in the `_UNKNOWN_NOTE` wording posing as "probe is blind".
            #   ⛔ This must **not** take the blind-try path: switched off means "do not switch", not "don't know".
            return {"account": None, "switched": False, "blind": False, "evidence": None,
                    "label": "", "state": DEC_OFF,
                    "reason": "%s -- no account was probed; this is a switch, not a fault" % _OFF_NOTE}
        except Exception as e:  # noqa: BLE001
            # Note: a probe **exception** = we know nothing about this account -- same class as "probe returned None%"
            #   (`QUOTA_UNKNOWN`), likewise only worth one **bounded** blind try (below), never treated as "usable" and preferred.
            #   Failing to probe does not raise (the caller wraps the whole thing, and it should not blow up anyway).
            seen.append((a, QUOTA_UNKNOWN, "probe error %s" % type(e).__name__))
            probed[a] = {"state": QUOTA_UNKNOWN, "reply": ""}
            continue
        ev = evidence(d)
        state = ev["state"]
        why = str(d.get("reason") or "") if isinstance(d, dict) else "the probe returned no result"
        probed[a] = {"state": state, "reply": str(d.get("reply_tail") or "") if isinstance(d, dict) else "",
                     # reset instant from the quota headers (epoch seconds) -- the third tier prefers it for "exhausted until
                     # when"; banner text is only the fallback
                     "reset_at": d.get("reset_at") if isinstance(d, dict) else None}
        if state == QUOTA_AVAILABLE:
            # Note: wording is decided by **evidence strength** (2026-08-16): if we only saw "can reply", do not say "probe
            #    found quota". Switch anyway (better than nothing), but logs / DMs must not print "can't tell" as "all clear".
            return {"account": a, "switched": True, "blind": False, "state": DEC_SWITCHED,
                    "evidence": ev["basis"], "label": switch_label(ev), "probed": probed,
                    "reason": switch_reason(a, ev, why)}
        seen.append((a, state, why))

    unknowns = [(a, w) for a, s, w in seen if s == QUOTA_UNKNOWN]
    if unknowns and allow_blind:
        # Note (load-bearing, 2026-08-12): **cannot tell ≠ no quota**. Not switching costs tens of minutes of real idle time,
        #   trying once costs one retry that exits within seconds -- with costs this asymmetric, we should try.
        #   The bound does **not rely on discipline**: the caller's subsequent `apply_switch` records it in `account_tried`,
        #   so it will not be picked again in this rate-limit event (the `fresh` step above filters it out).
        a, why = unknowns[0]
        detail = "; ".join("%s: %s" % (x, w or "(none)") for x, w in unknowns)
        return {"account": a, "switched": True, "blind": True, "state": DEC_SWITCHED,
                "evidence": EV_NONE, "label": LABEL_BLIND, "probed": probed,
                "reason": "%s (%s) -- trying once costs one retry that exits within seconds; it is tried only once in this "
                          "rate-limit event"
                          % (_BLIND_NOTE, detail)}
    if unknowns:
        # `allow_blind=False` (periodic re-check during a pause) and no account has positive evidence → no switch, ⛔ no blind try.
        return {"account": None, "switched": False, "blind": False, "evidence": None,
                "label": "", "state": DEC_NO_SWITCH, "probed": probed,
                "reason": "no account has evidence of quota (%s); this pass accepts only positive evidence, no blind try"
                          % "; ".join("%s: %s" % (a, w) for a, _s, w in seen)}
    return {"account": None, "switched": False, "blind": False, "evidence": None,
            "label": "", "state": DEC_NO_SWITCH, "probed": probed,
            "reason": "probe found no quota: the other accounts (%s) are out of quota too" % ", ".join(fresh)}


def apply_switch(st: dict, account: str, *, blind: bool = False,
                 home: str | None = None, now=None, cwd: str | None = None) -> dict:
    """Switch st to `account` (**in place**); returns
    `{"dropped_session", "config_dir", "carried_session", "carry_why", "session_bytes"}`.

    Note: **contract change on 2026-08-12 (design direction: "like Raycast -- save the session first, restore it after the
      switch")**: if the call site passes `cwd` (= the directory this session originally ran in), **first move the transcript
      into the new account's config dir**; if that succeeds, **keep `session_id`** -- the new account's `--resume` picks up
      the full context (controlled experiment: without copying → `No conversation found with session ID`; with copying → it
      can recall a code word that was only said in the **other** config dir).
      The move itself and its three hard constraints (realpath encoding / move the sidecar too / roll back on failure) all
      live in `accounts.carryover`.
    Note: **if the move fails, fall back to the previous behavior**: clear `session_id` + `dropped_session=True`, while **the
      switch itself still succeeds**. Design decision: switching matters more than keeping context -- losing context only
      means re-reading TASK.md, failing to switch stalls the whole pod. So this part **only looks at the `carried` bool**;
      `carryover.carry` guarantees it never raises, and even the import is wrapped in try (missing lib = old behavior, not a
      crashed switch).
    Note: no `cwd` → exactly the old behavior. The one-shot-process half (backend-review / qa_* / agent_runner) has no
      on-disk session and no `--resume` anyway, so this branch is always a no-op for them.
    Note: the old reason for clearing `session_id` still holds; do not remove it: sessions are stored per config dir, and
      carrying the old sid **without moving** the transcript → the new account's resume is guaranteed to fail, and the
      failure looks like "yet another exit≠0", which gets treated as a new fault and is very hard to trace.
    Note: the two `account_tried` bookkeeping lines below are **the only implementation of the bound on blind tries
      (`blind=True`)** -- remove them = accounts we cannot assess get blind-tried again every tick = back to the old
      switch-spinning. Regression lock: `tests/test_account_failover.py::test_blind_try_happens_at_most_once_per_event`.
    Note: `blind` affects only the **audit trail** (the second ledger `BLIND_TRIED_KEY`), not the ping-pong boundary -- the
      boundary is always the single `account_tried` ledger; do not open a second exemption path for blind tries.
    """
    from model_accounts import balance as B
    now = time.time() if now is None else now
    cur = (st.get("account") or "").strip() or "claude"
    tried = _tried(st, now)
    tried[cur] = now                      # record **the account that just hit the limit** as tried, so we don't switch back
    tried.setdefault(account, now)
    st["account_tried"] = tried
    if blind:
        bt = blind_tried(st, now)
        bt[account] = now
        st[BLIND_TRIED_KEY] = bt
    # The account we switch **to**: its old reset record (if any) no longer applies -- it could only be picked because its
    #   window has reset / the probe found quota. Keeping a past instant would be harmless (`note_reset` rewrites it on the
    #   next rate limit); deleting it here just keeps stale entries out of the ledger.
    if isinstance(st.get(RESET_KEY), dict) and account in st[RESET_KEY]:
        st[RESET_KEY] = {a: t for a, t in account_resets(st).items() if a != account}

    sid = str(st.get("session_id") or "")
    # Note: the old config dir must be read **before** `st["config_dir"]` is overwritten (it is where the transcript comes from).
    old_cfg = (st.get("config_dir") or "").strip() or B.config_dir(cur, home)
    st["account"] = account
    st["config_dir"] = B.config_dir(account, home)

    carried, why, size = False, "", 0
    if sid:
        try:
            from model_accounts import carryover as C  # noqa: PLC0415 -- import fails = old behavior; never crash the switch
            r = C.carry(old_config_dir=old_cfg, new_config_dir=st["config_dir"],
                        cwd=cwd or "", session_id=sid)
            carried, why, size = bool(r.get("carried")), str(r.get("why") or ""), int(r.get("bytes") or 0)
        except Exception as e:  # noqa: BLE001
            carried, why = False, "session carry-over unavailable (%s: %s)" % (type(e).__name__, e)
    # Keep the sid only if the move succeeded; otherwise clear it = the previous behavior (see docstring).
    st["session_id"] = sid if carried else ""
    return {"dropped_session": bool(sid) and not carried, "config_dir": st["config_dir"],
            "carried_session": carried, "carry_why": why, "session_bytes": size}


# ═══════════════════════════════════════════════════════════════════════════
# The half used by one-shot processes (call sites without a state.json)
#
# The half above serves the **watcher**: it has on-disk state, so a switch only changes fields and the next tick naturally
# uses the new account. But backend-review / pr-qa's qa_* / doctor agent_runner / findings re-attach are all
# **one-shot processes**: no on-disk state, so switching = changing **the env for the next claude subprocess**.
# Both halves share pick/apply above (one criterion for picking and ping-pong); below only adds "how the env changes".
# ═══════════════════════════════════════════════════════════════════════════

#: "Off" values of the kill switch (production emergency stop + test sealing; `tests/conftest.py` sets it to 0).
_OFF = ("0", "off", "false", "no")


def enabled(env=None) -> bool:
    """Master switch for automatic account switching. `ACCOUNT_FAILOVER=0/off/false/no` → off (on by default).

    When off, every call site returns to its **original behavior** (wait / report the failure as-is), not "silently switched
    but had no effect".
    """
    env = os.environ if env is None else env
    return (env.get("ACCOUNT_FAILOVER") or "").strip().lower() not in _OFF


def default_probe(account: str, *, env=None, home=None):
    """Probe whether an account still has quota. Reuses the accounts.balance criterion; no second copy (iron rule 5).

    Note: **`reply_probe=True` is load-bearing** (2026-08-12; do not change back to False): the zero-token path only looks at
      `/usage`, and **with a token injected `/usage` does not render the panel** → on machines with `.oauth-token` it is
      structurally always "cannot tell" → never switches (the 70-minute idle incident); while "probe without injecting the
      token" reads **a different identity's** quota (see A/B in the module docstring). The only way to judge "does the
      identity we actually use still have quota" is to really send one tiny message over **the same auth path**: has quota →
      instant `OK`; no quota → instant rate-limit banner.
    Note: since 2026-10-27 "really send one tiny message" = a direct `POST /v1/messages` with this account's setup-token
      (`max_tokens=1`, `model_accounts.quotahdr`): **same identity, same quota bucket**, and the response headers
      `anthropic-ratelimit-unified-*` also give session/weekly percent used and reset instants -- "can reply" and "how much is
      left" in one go (so `evidence` can now say `EV_USAGE`). Missing headers = `quota_unknown` = cannot tell (bounded blind
      try, ⛔ not treated as usable). `reply_probe=True` now means "must probe live, no cache".
    Note: cost: one `max_tokens=1` request; **bounded by `account_tried`** -- within one rate-limit event each account is
      probed at most once (`pick_failover` only probes `fresh` candidates). Same probe as `pods/bin/pick-account.sh`.
    Note: with the kill switch off (`enabled()` false) this **raises** instead of returning "unusable": `pick_failover`
      handles "could not probe" by **skipping the candidate, no switch**, so everything returns to the original behavior.
      Tests must keep it off: otherwise every test that fabricates rate-limit output would start real `claude` subprocesses to
      probe real accounts (slow + touches real accounts + **really burns tokens** + results drift with real quota, flaky
      tests). To test switching itself, inject probe_fn explicitly.
    """
    from model_accounts import balance as B  # noqa: PLC0415
    env = os.environ if env is None else env
    if not enabled(env):
        raise FailoverDisabled("automatic account switching is disabled (ACCOUNT_FAILOVER=0)")
    return B.probe_account(account, reply_probe=True,
                           session_max=int(env.get("ACCOUNT_SESSION_MAX_PCT", "90")),
                           week_max=int(env.get("ACCOUNT_WEEK_MAX_PCT", "90")),
                           model=env.get("ACCOUNT_PROBE_MODEL") or B.DEFAULT_PROBE_MODEL,   # a tier name, resolved before starting the process
                           timeout=int(env.get("ACCOUNT_PROBE_TIMEOUT", "60")),
                           home=home or os.path.expanduser("~"),
                           usage_cache=None, ttl=0, now=0)


#: Account name for the config dir the claude CLI uses when `CLAUDE_CONFIG_DIR` is not set.
DEFAULT_ACCOUNT = "claude"

#: The "current identity" when the env-injected `CLAUDE_CODE_OAUTH_TOKEN` matches **no** registered account's token.
#: ⛔ Must not collide with any registered account name -- its whole point is to make `pick_failover` treat **all** registered
#: accounts as candidates.
#: Origin (2026-09-06, a server-side assistant incident): acme_doctor's `_claude_env()` injected the token from its own .env
#: (**a third identity**, different from both `~/.claude` and `~/.claude_all`), and the process env had no
#: `CLAUDE_CONFIG_DIR` → the old `current_account` inferred `claude` → `claude`, which actually had 76% of its quota left, was
#: excluded from the candidates as "the account I'm using", and the only candidate `claude_all` happened to be full → stuck in
#: no-switch; on top of that `account_tried` charged this rate limit to `claude`, locking it out for TRIED_TTL (6 h).
ENV_TOKEN_ACCOUNT = "env-token"


def current_account(env=None, home=None) -> str:
    """Which account this process is actually using -- judged **by auth identity**, not just by config dir.

    Order (**the order is load-bearing**):

    1. `CLAUDE_CODE_OAUTH_TOKEN` explicitly injected in env → **the token is the identity** (claude authenticates with it;
       the config dir only decides where sessions / settings live; `.oauth-token` and the dir's login credentials are two quota
       buckets, see A/B in the module docstring).
       Compare it in **constant time** against each registered account's `balance.read_token()` (⛔ no branch ever prints the
       token value):
       · matches an account → that account (the normal case for the watcher / `pick_claude_account.sh`; same behavior as
         before);
       · matches none → `ENV_TOKEN_ACCOUNT`: a third identity outside the registry, so **all** registered accounts are valid
         switch candidates (see the incident on `ENV_TOKEN_ACCOUNT`).
    2. No token injected → infer from `CLAUDE_CONFIG_DIR` (the previous path; it is correct, leave it alone):
       Note: it must be inferred, not always assumed to be `DEFAULT_ACCOUNT`: a one-shot process may have been started after
         `pick_claude_account.sh` pre-switched it to `claude_all`.
       Note: **with `CLAUDE_CONFIG_DIR` unset it is `claude` (i.e. `~/.claude`), not `ACCOUNT_ORDER[0]`** -- learned the hard
         way: the default order is `claude_all claude`, and taking order[0] as "the current account" turns **the `claude`
         actually in use** into "another account not yet tried", so `pick_failover` picks it as a candidate and switches to
         itself -- a no-op, while the log says "switched".
       Note: from 2026-09-05 (F-G-09) there was a special case "`~/.claude` without an injected token = the `keychain`
         identity"; keychain mode was removed and the special case with it -- accounts sharing a dir resolve to the first in
         `ACCOUNT_ORDER` (`~/.claude` is `claude`).
    """
    from model_accounts import balance as B  # noqa: PLC0415
    env = os.environ if env is None else env
    home = home or os.path.expanduser("~")
    tok = (env.get("CLAUDE_CODE_OAUTH_TOKEN") or "").strip()
    if tok:
        for a in B.env_order():
            at = B.read_token(a, home)
            if at and hmac.compare_digest(tok.encode("utf-8"), at.encode("utf-8")):
                return a
        return ENV_TOKEN_ACCOUNT
    cfg = (env.get("CLAUDE_CONFIG_DIR") or "").strip().rstrip("/")
    if not cfg:
        return DEFAULT_ACCOUNT
    matches = [a for a in B.env_order()
               if os.path.normpath(B.config_dir(a, home)) == os.path.normpath(cfg)]
    if matches:
        return matches[0]
    base = os.path.basename(cfg)
    return base[1:] if base.startswith(".") else cfg


def switch_env(account: str, *, home=None) -> dict:
    """The env overrides for starting a claude subprocess after switching to `account`.

    Note: both keys must change together: `CLAUDE_CONFIG_DIR` decides which config dir is read, and if
      `CLAUDE_CODE_OAUTH_TOKEN` still holds the **old account's** token, the subprocess runs the new config dir with the old
      account's credentials -- showing up as "switched but still rate-limited", very hard to trace. When the new account has
      no token file, **this key must be explicitly set to empty** (the caller pops empty values); never reuse the old value.
    Note: there is **only one way to read the token**, `balance.read_token` (the same one the probe's `balance.probe_env`
      uses) -- the structural guarantee that "the probe and the real work use the same auth path"; do not open the file again here.
    Note (2026-10-12): if the new account **has no usable setup-token → raise `accounts.token.TokenMissing`**;
      ⛔ no longer return an empty token (the old convention "empty = delete the key" = switching to a token-less account
      silently fell back to login). Only with the fallback valve open is the old empty value returned.
      The normal path never raises here: `probe_account` judges accounts without a token as exhausted, so `pick_failover`
      never picks them.
    """
    from model_accounts import balance as B  # noqa: PLC0415
    from model_accounts import token as T  # noqa: PLC0415
    home = home or os.path.expanduser("~")
    v = T.check(account=account, home=home)
    if not v.ok and not T.fallback_on():
        raise T.TokenMissing(v, where="account switch")
    from model_accounts import apileg as _AL  # noqa: PLC0415
    # Note: switching to a subscription account must not carry over the previous API key (measured: `ANTHROPIC_API_KEY`
    #   overrides the OAuth token): delete it too (empty value = delete the key).
    return {"CLAUDE_CONFIG_DIR": B.config_dir(account, home),
            "CLAUDE_CODE_OAUTH_TOKEN": v.token if v.ok else "", **_AL.subscription_unset()}


def apply_env(base: dict, overrides: dict) -> dict:
    """Apply the result of `switch_env` to an env (**empty token = delete the key**, see the switch_env docstring)."""
    out = dict(base)
    for k, v in (overrides or {}).items():
        if v:
            out[k] = v
        else:
            out.pop(k, None)
    return out


def after_no_switch(st: dict, r: dict, output: str = "", *, probe_fn=None, home=None, env=None,
                    where: str = "", reset_at=None, now=None, agy_ok: bool = False) -> dict:
    """The **third tier** after `pick_failover` could not pick an account (2026-10-22; criteria in `model_accounts.apileg`)
    → always returns a dict:

      · `{"kind": "switch", "pick": <new pick_failover result>}` -- an account "already tried in this event" re-checked as
        recovered: it has been released from `account_tried` and picked again; the caller handles it as a **normal switch**
        (`apply_switch` / session carry-over as usual);
      · `{"kind": "api", "env": {...}, "reason", "eta"}` -- all subscription accounts exhausted, use the API: **same account,
        session not moved** (config dir unchanged, `--resume` still works); the caller applies `env` and retries
        **immediately** (⛔ never print env: it contains the key);
      · `{"kind": "agy", "env": {agyleg.LEG_ENV: "agy"}, "reason", "eta"}` -- only when `agy_ok=True` (the caller supports
        the agy leg): all subscription accounts exhausted and the agy leg is available → **API not activated**; the caller
        retries immediately like "use the API" (`agyleg.route` reroutes before the process starts);
      · `{"kind": "wait", "reason"}` -- wait per the banner as before (switch off / not a subscription-quota banner / no key
        available / over the cap …).
    Call only after a **real rate limit** (auth failures / 529 should never get here; `apileg.engage` re-checks the banner
    sentence itself)."""
    from model_accounts import apileg as AL  # noqa: PLC0415
    env = os.environ if env is None else env
    now = time.time() if now is None else now
    cur = (st.get("account") or "").strip() or DEFAULT_ACCOUNT
    try:
        d = AL.engage(cur, banner=output or "", reset_at=reset_at, probed=(r or {}).get("probed") or {},
                      tried=[a for a in _tried(st, now) if a != cur], env=env, now=now, home=home, where=where,
                      probe_fn=probe_fn, prefer_agy=agy_ok)
    except Exception as e:  # noqa: BLE001 -- a crash in the third tier must never break the caller's rate-limit handling (back to "wait per the banner")
        return {"kind": "wait", "reason": "API leg could not decide (%s: %s)" % (type(e).__name__, e)}
    if d.get("ok") and d.get("leg") == "agy":
        return {"kind": "agy", "env": d["env"], "reason": d.get("reason") or "", "eta": d.get("eta"), "episode": ""}
    if d.get("ok"):
        return {"kind": "api", "env": d["env"], "reason": d.get("reason") or "", "eta": d.get("eta"),
                "episode": d.get("episode") or ""}
    back = list(d.get("recovered") or [])
    if back:
        tried = _tried(st, now)
        for a in back:
            tried.pop(a, None)
        st["account_tried"] = tried
        # The re-check probe says it recovered = fresh positive evidence: drop its "window resets at" record too (otherwise
        # `held` would keep holding it by the old instant).
        if isinstance(st.get(RESET_KEY), dict):
            st[RESET_KEY] = {a: t for a, t in account_resets(st).items() if a not in back}
        try:
            r2 = pick_failover(st, probe_fn=probe_fn or default_probe, home=home, now=now)
        except Exception as e:  # noqa: BLE001
            return {"kind": "wait", "reason": "%s; re-picking raised %s" % (d.get("reason"), type(e).__name__)}
        if r2.get("account"):
            return {"kind": "switch", "pick": r2}
        return {"kind": "wait", "reason": "%s; but re-picking found no account (%s)" % (d.get("reason"), r2.get("reason"))}
    return {"kind": "wait", "reason": d.get("reason") or ""}


def failover_once(st: dict, output: str, *, probe_fn=None, home=None, env=None,
                  cwd: str | None = None, agy_ok: bool = False) -> dict:
    """One complete step for a one-shot process: **should this failure trigger a switch, and to which account?** --
    **always returns a dict**.

    ```
    {"switched": bool, "state": <DEC_*>, "account": str|None, "blind": bool,
     "reason": str, "env": dict|None}
    ```
    · `DEC_NOT_LIMITED` -- not a real rate limit (529 blip / the run really failed) → caller keeps its behavior, **nothing to say**;
    · `DEC_OFF` -- master switch off, **no account probed** (a switch, not a fault);
    · `DEC_NO_SWITCH` -- rate-limited but cannot switch (only one account / all tried in this event / probed and all out of quota);
    · `DEC_SWITCHED` -- **`st` updated in place** (tried recorded, account/config_dir changed, session_id cleared);
      the caller applies `env` and retries once. **`blind=True` means "quota cannot be determined, trying once per the rule"**
      -- the retry is identical (so callers need not branch), but it is worth stating in logs so nobody assumes the probe works.

    Note: **contract change on 2026-08-12: no longer returns `None`.**
      The old `if not r.get("account"): return None` **threw the whole `reason` away** -- so the three call sites
      `bin/account-failover`, `pods/bin/backend-review.py` and `claude_skill/doctor/agent_runner.py` **never saw** the "quota
      cannot be determined" audit line: a blind probe (`/usage` returning only the cost footer, both evidence sources empty)
      and "the other account is full too" **looked identical** to them. The lib carefully distinguishes three states only to
      have them collapsed back into a bool at the call site -- the audit trail must travel all the way to where a human sees it.
      Callers branch on `state` (`switched` is still the same bool; old logic just becomes `if not d["switched"]`).

    `st` is held **in-process** by the caller (a plain dict is enough): it carries `account_tried`, so the second and third
    rate limits in the same process do not bounce between the same two accounts (ping-pong prevention).
    """
    from model_accounts import ratelimit as RL  # noqa: PLC0415
    from model_accounts import apileg as _AL  # noqa: PLC0415
    env = os.environ if env is None else env
    if env.get(_AL.MARK_ENV) and _AL.is_api_account_limit(output):
        # Note: the third-tier API leg hit the Anthropic account limit (added after 2026-10-22): the API leg counts as
        #   exhausted too → record it + one DM per episode; ⛔ no account switch (we only reach the API when all subscription
        #   accounts are full), ⛔ no API retry; the caller keeps "report the rate limit as-is / wait".
        _AL.mark_api_limit(output, key_sha=str(env.get(_AL.KEYSHA_ENV) or ""), env=env)
        return {"switched": False, "state": DEC_NO_SWITCH, "account": None, "blind": False, "evidence": None,
                "label": "", "env": None,
                "reason": "API account limit reached (Anthropic-side spend cap / balance / billing): API leg disabled, "
                          "owner notified by DM, no retry"}
    if not RL.should_failover(output):
        return {"switched": False, "state": DEC_NOT_LIMITED, "account": None, "blind": False,
                "evidence": None, "label": "", "reason": "this failure is not a usage rate limit; no switch", "env": None}
    if probe_fn is None and not enabled(env):
        # Note: if the switch is off, say so **here**, rather than relying on `default_probe` raising and being translated
        #   into "cannot tell".
        # Note: short-circuit only when **no probe is injected**: an explicit `probe_fn` = the caller brings its own probe
        #   (tests / special call sites), exactly as before (back then `enabled()` lived only in `default_probe`, which a custom
        #   probe bypasses). The `default_probe` path still raises `FailoverDisabled`, and `pick_failover` recognizes it -- both
        #   paths remain.
        return {"switched": False, "state": DEC_OFF, "account": None, "blind": False,
                "evidence": None, "label": "",
                "reason": "%s -- no account was probed; this is a switch, not a fault" % _OFF_NOTE, "env": None}
    if not st.get("account"):
        st["account"] = current_account(env, home)
    # Note: first record when **the account that just hit the limit** resets (from the banner) -- the ping-pong criterion
    #   `held` uses it to decide when we may switch back (once the window resets; no longer a full 6 h hold for "tried in this
    #   event"). Instant unreadable = delete the old record.
    try:
        note_reset(st, st["account"], RL.parse_reset_instant(output))
    except Exception:  # noqa: BLE001 -- cannot record = fall back to the old criterion (TTL); never break rate-limit handling
        pass
    try:
        r = pick_failover(st, probe_fn=probe_fn or default_probe, home=home)
        note_probed(st, r)
    except Exception as e:  # noqa: BLE001 -- a probing failure must never break the caller's failure handling (back to "report the rate limit as-is")
        return {"switched": False, "state": DEC_NO_SWITCH, "account": None, "blind": False,
                "evidence": None, "label": "",
                "reason": "%s (account picking raised %s: %s)" % (_UNKNOWN_NOTE, type(e).__name__, e),
                "env": None}
    if not r.get("account") and r.get("state") == DEC_NO_SWITCH:
        # Note: third tier (2026-10-22): all subscription accounts exhausted → use the claude account's API key; an account
        #   re-checked as recovered → handle as a normal switch.
        nx = after_no_switch(st, r, output, probe_fn=probe_fn, home=home, env=env, agy_ok=agy_ok)
        if nx["kind"] == "agy":
            return {"switched": True, "state": DEC_AGY, "account": st.get("account"), "blind": False,
                    "evidence": None, "label": LABEL_AGY, "reason": nx["reason"], "env": nx["env"]}
        if nx["kind"] == "api":
            return {"switched": True, "state": DEC_API, "account": st.get("account"), "blind": False,
                    "evidence": None, "label": LABEL_API, "reason": nx["reason"], "env": nx["env"]}
        if nx["kind"] == "switch":
            r = nx["pick"]
        else:
            r = dict(r, reason="%s;%s" % (r.get("reason") or "", nx["reason"]))
    if not r.get("account"):
        return {"switched": False, "state": r.get("state") or DEC_NO_SWITCH, "account": None,
                "blind": False, "evidence": None, "label": "",
                "reason": r.get("reason") or "", "env": None}
    blind = bool(r.get("blind"))
    # Note: compute the new account's env first (raises if the setup-token is missing) and **then** mutate st -- the other
    #   order could leave a half-done state "st switched to the new account, but no env for it". Normally unreachable:
    #   accounts without a token are judged exhausted at the probe step.
    from model_accounts import token as _T  # noqa: PLC0415
    try:
        new_env = switch_env(r["account"], home=home)
    except _T.TokenMissing as e:
        _T.alert_missing(e, where="account switch")
        return {"switched": False, "state": DEC_NO_SWITCH, "account": None, "blind": False,
                "evidence": None, "label": "",
                "reason": "picked %s has no usable setup-token; not switching (%s)" % (r["account"], e.verdict.reason),
                "env": None}
    # `cwd` defaults to None = do not move the session (this half's call sites are **one-shot processes**; `st` has no
    # session_id, so there is nothing to move). The parameter exists so a future one-shot call site with a session does not
    # require another signature change.
    apply_switch(st, r["account"], blind=blind, home=home, cwd=cwd)
    # Note: `label` / `evidence` are carried all the way to the call site (2026-08-16): **wording must match the evidence
    #   strength**, and call sites (bash leg / backend-review / agent_runner) should not guess what this probe saw.
    return {"switched": True, "state": DEC_SWITCHED, "account": r["account"], "blind": blind,
            "evidence": r.get("evidence"), "label": r.get("label") or switch_label(None, blind=blind),
            "reason": r.get("reason") or "", "env": new_env}
