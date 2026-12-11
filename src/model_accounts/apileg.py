# -*- coding: utf-8 -*-
"""model_accounts.apileg —— **tier 3** of account failover: both subscription accounts judged exhausted → use the `claude` account's Anthropic API key.

Manual: `docs/design/account-failover.md` §5.8 (the spec lives only in this module; the manual just points here).

## Requirement
"Whether or not it is coding, whenever claude is used and both accounts' quotas are exhausted, use claude's API key. Note that only the claude account has one;
claude_all has no API key ... switch between the two subscriptions first, and only when both are used up, use this claude API key."

## Three legs; the spec for all of them is here
1. **Record "which subscription account is exhausted until when"** (`mark`; a small local state file `state/claude-api-leg.json`, disposable — losing it = record again on the next rate-limit hit):
   the failover layer (`failover.failover_once` / watcher `limit_pause_updates` / dispatch `failover_switch`) calls, at the moment "switching is impossible",
   `engage(...)`: records as exhausted the account that just hit the banner, accounts the probe found without quota, and accounts tried during this rate-limit event.
2. **Whether a claude child process should use the API at spawn** (`overlay`, called by `podspawn.plan_child_env` at the step that injects the setup-token —
   every helper in the repo that spawns claude goes through it; do not write a copy at each call site): **every subscription account on this host that has a setup-token is recorded as exhausted** → swap in
   the API env (remove `CLAUDE_CODE_OAUTH_TOKEN`, inject `ANTHROPIC_API_KEY`, plus three marker keys). When an account's recheck time arrives → first probe it
   for real with **subscription credentials** using a very short prompt (`failover.default_probe`, the same probe as failover): it answers = recovered → clear the mark, use the subscription this time,
   notify "switched back to subscription"; still exhausted → extend the mark per the banner. ⇒ **The API leg is not sticky**: every spawn re-decides.
3. **Audit trail**: when each API session ends (SessionEnd hook → `bin/claude-api-leg session-end` → `record_session_end`), it records from the transcript
   one row in the NAS ledger `claude-api` (time / call site / model / tokens / host); where `claude -p` JSON is available
   (the single watcher dispatch entry point) it also records a `kind=cost` row (`note_cost`). Entering the API and switching back to subscription both go only into the daily digest (`ENTER_DIGEST_EVENT` / `EXIT_DIGEST_EVENT`);
  only if the digest cannot be written do we fall back to a DM (the "enter" DM is not repeated within `DM_GAP_S`; the "exit" DM only if this period's "enter" was actually DMed).

## Key discipline (the key is fetched only into memory and injected only into that one claude child process's environment)
- Source of truth = the `name='anthropic-api:claude'` row of the NAS `harness_secret.service_keys`; fetched through host slot `secret_fetch`
  (dev-harness = `servicekeys.fetch_secret`, the same `store_cli` / `store_fetch(with_secret=True)`),
  cached **in-process** for `KEY_CACHE_S` seconds; never written to disk, argv, logs, the ledger or DMs; all messages show only the first 8 chars of the key's sha256.
- Cannot fetch (no such row on the NAS / cannot connect) / invalid (401, `mark_key_bad` records it as bad by sha256) → **do not use the API**; the caller pauses as before
  until the subscription recovers, and the operator is notified (`authalert.notify` throttled; never silent).
- **Limits on the Anthropic account side** (by design the spending limit is configured in the Anthropic console — this repo sets **no** spending limit of its own):
  if an API turn returns spend limit / insufficient balance / a billing error (`is_api_account_limit`, marker regex `API_ACCOUNT_LIMIT_RE`, sources documented there)
  → `mark_api_limit`: the API leg also counts as exhausted → no further API requests (no retry storm), the caller pauses until the subscription recovers, and the operator is notified **once**
  (stating that the API account limit was reached). Only after the recovery date given in the error / `API_LIMIT_RECHECK_S` may it try **once** more; a new key or one successful API session
  clears it.
- In subscription mode `ANTHROPIC_API_KEY` and the three marker keys are always stripped (`model_accounts.childenv.should_strip`): measured in `claude -p`,
  `ANTHROPIC_API_KEY` **overrides** `CLAUDE_CODE_OAUTH_TOKEN` (2026-10-22, claude 2.1.306); inheriting it = still billed per token after recovery.

## Switches
`CLAUDE_API_FALLBACK=0/off/false/no` disables this tier (back to "wait when both accounts are exhausted"); it also stays inert when the master switch `ACCOUNT_FAILOVER=0` is off.
Spending limits are not set in this repo (configured in the Anthropic console); cost is only recorded (`note_cost` → NAS ledger `claude-api`).
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from typing import Callable, Dict, Iterable, List, Mapping, Optional

# ───────────────────────── Constants (single source of truth) ─────────────────────────
#: Name of the row in the NAS secret table (entered once by a one-off script; `bin/claude-api-leg put-key` writes this row too).
KEY_ROW = "anthropic-api:claude"
#: Which account the key belongs to (only the `claude` account has a key; `claude_all` does not).
KEY_ACCOUNT = "claude"
#: Auth key injected into the claude child process.
ENV_KEY = "ANTHROPIC_API_KEY"
#: The subscription auth key it overrides (removed in API mode).
ENV_OAUTH = "CLAUDE_CODE_OAUTH_TOKEN"
#: Switch for this tier (on by default).
ENV_SWITCH = "CLAUDE_API_FALLBACK"
#: Override for the local state file location (tests / sandboxes).
ENV_STATE = "HARNESS_CLAUDE_API_LEG_STATE"
#: Marker keys: injected only in API mode; always stripped in subscription mode (`childenv`). SessionEnd accounting uses them to recognize "this session used the API".
MARK_PREFIX = "HARNESS_CLAUDE_API_"
MARK_ENV = MARK_PREFIX + "LEG"          # = id of this exhaustion period
SITE_ENV = MARK_PREFIX + "SITE"         # = call site (`build_child_env(where=…)`)
SINCE_ENV = MARK_PREFIX + "SINCE"       # = spawn time in epoch seconds (on a resumed session only tokens after this count)
KEYSHA_ENV = MARK_PREFIX + "KEYSHA"     # = first 8 chars of this key's sha256 (used to mark it bad on 401; never the key itself)
MARK_KEYS = (MARK_ENV, SITE_ENV, SINCE_ENV, KEYSHA_ENV)
#: Name of the NAS append-only ledger (`datastore.nasledger.REGISTRY`).
LEDGER = "claude-api"

_OFF = ("0", "off", "false", "no")
#: Recheck time: if the banner gives a reset time → that time + buffer, but recheck no later than `RECHECK_MAX_S` (the API is billed per token; do not bet on the banner).
RECHECK_MAX_S = 3600
#: Banner gave no reset time / it could not be parsed → recheck after this long.
RECHECK_UNKNOWN_S = 900
RECHECK_BUFFER_S = 60
#: Minimum interval between two recheck probes of the same account (upper bound when a probe hangs / is inconclusive).
PROBE_GAP_S = 600
#: Fallback DM for "entered API" (sent only when the digest cannot be written): at least this long after the previous "enter" DM ("do not spam within one exhaustion period"). Deliberately equal to
#: `dmaudit.judge.DUP_WINDOW_S`, which the DM audit uses to flag "same thing DMed again within a short time" (parity locked in `tests/test_claude_api_leg.py`): on 2026-11-24 the old 2h on server could not stop
#: "subscription recovers → exhausted again 4-5 hours later", several round trips a day, and the same "switched to API key" DM arrived again 297 minutes later.
DM_GAP_S = 6 * 3600
#: The switch-back-to-subscription notice goes into the daily digest: self-healing succeeded — subscription recovered, switched back automatically, API key no longer used, no human action needed
#: (rule 8; same as `authalert.recover`'s "automatic recovery goes only to the daily digest"). No separate DM; fall back to a DM only if the digest cannot be written
#: (and only if this period's "enter" was actually DMed — if the operator was never told it entered, there is no need to say it came back).
EXIT_DIGEST_EVENT = "fault_recovered"
EXIT_DIGEST_SOURCE = "claude-api"
#: The enter-API notice also goes only into the daily digest (DM audit 2026-12-05): both subscription accounts exhausted → automatically switch to the per-token API key;
#: that is the last rung of failover self-healing succeeding, only the billing state changed — no human decision needed (the spend limit is in the Anthropic console and alerts separately when hit).
#: The level name reuses the host's existing "rate-limited, switched account automatically" level. One row per exhaustion period; fall back to a DM only if the digest cannot be written (`DM_GAP_S` throttle).
ENTER_DIGEST_EVENT = "account_switched"
#: In-process key cache (seconds). Memory only.
KEY_CACHE_S = 600
#: Throttle (seconds) for the key-missing / key-invalid / over-limit alerts.
ALERT_INTERVAL_S = 6 * 3600
#: When the API account limit is hit and the error gives no recovery date, how long until the API may be tried **once** more (seconds). To recover immediately after a top-up / limit raise:
#: `bin/claude-api-leg clear-limit`. Do not lower this to "minutes" — that would hammer an account known to refuse with real requests.
API_LIMIT_RECHECK_S = 6 * 3600
#: Max wait for the state file lock (seconds); timeout = treat this time as "do not use the API" (better to wait for the subscription than write outside the lock).
LOCK_TIMEOUT_S = 10.0
#: Transcript tail size: SessionEnd accounting reads the whole transcript at once; oversized transcripts read only this many tail bytes.
TRANSCRIPT_MAX_BYTES = 64 * 1024 * 1024

#: Decision levels (closed vocabulary).
ON_API = "api"
ON_SUBSCRIPTION = "subscription"


def _err(s: str) -> None:
    try:
        sys.stderr.write(s + "\n")
    except Exception:  # noqa: BLE001
        pass


def sha8(key: str) -> str:
    """key → first 8 chars of its sha256 (the only way "which key" may appear in messages / state)."""
    return hashlib.sha256((key or "").encode("utf-8")).hexdigest()[:8]


def scrub(text, key: str = "") -> str:
    """Replace the raw key with `<api key sha256 xxxxxxxx…>` (same as `servicekeys._scrub`)."""
    out = str(text or "")
    if key:
        out = out.replace(key, "<api key sha256 %s…>" % sha8(key))
    return out


# ───────────────────────── Switches ─────────────────────────
def off_reason(env: Optional[Mapping[str, str]] = None) -> str:
    """Why this tier is off (empty string = on). The switch is read in **two places**: the env passed in and this process's env; off in either = off —
    callers often pass an env they assembled (the failover use case injects the probe and so bypasses `ACCOUNT_FAILOVER=0`), while the test seal / emergency stop live in this process's env."""
    from model_accounts import failover as F  # noqa: PLC0415
    for e in ((os.environ,) if env is None or env is os.environ else (env, os.environ)):
        if not F.enabled(e):
            return "account failover master switch is off (ACCOUNT_FAILOVER=0)"
        if (e.get(ENV_SWITCH) or "").strip().lower() in _OFF:
            return "API leg switch is off (%s=0)" % ENV_SWITCH
    return ""


# ───────────────────────── Pure decisions (mutate the state dict in place) ─────────────────────────
def _sub(st: dict, name: str) -> dict:
    v = st.get(name)
    if not isinstance(v, dict):
        v = {}
        st[name] = v
    return v


#: Where an exhaustion mark came from (`mark(src=…)`, stored in the mark): a real run hit the banner / switched to during this event and hit it again / failover probe found no quota / recheck probe found still no quota.
#: The first two are **facts** (the server really refused real work) and are shadow-written to the NAS ledger; the last two are probe judgements against caller thresholds (`ACCOUNT_*_MAX_PCT`) and do not go to the ledger —
#: the server facts are recorded by the probe itself (`balance._probe_quota` → `ledgermirror.claude_probe`). No source = not written to the ledger (conservative).
MARK_SRC_BANNER = "banner"
MARK_SRC_TRIED = "tried"
MARK_SRC_PROBE = "probe"
MARK_SRC_RECHECK = "recheck"
MARK_SRC_FACTS = (MARK_SRC_BANNER, MARK_SRC_TRIED)


def mark(st: dict, account: str, *, now: float, reset_at: Optional[float] = None, why: str = "", src: str = "") -> dict:
    """Mark `account` as "subscription quota exhausted". Recheck time = reset time + buffer, at most `RECHECK_MAX_S`; no reset time → `RECHECK_UNKNOWN_S`.
    An existing **future** reset time is kept when the new information cannot supply one (the probe returned a banner but no time could be extracted; do not lose the weekly reset date).
    `src`: where this mark came from (`MARK_SRC_*`; it only decides whether it goes into the NAS ledger, local decisions ignore it). Omitted = not in the ledger (conservative; this is not a picking criterion,
    local behaviour is the same either way). Marks written before v0.3.0 lack it: `migrate-local` infers it from the raw `why` text (`legacy_mark_src`)."""
    marks = _sub(st, "marks")
    old = marks.get(account) if isinstance(marks.get(account), dict) else {}
    ra = reset_at if (isinstance(reset_at, (int, float)) and reset_at > now) else None
    if ra is None and isinstance(old.get("reset_at"), (int, float)) and old["reset_at"] > now:
        ra = float(old["reset_at"])
    recheck = min(ra + RECHECK_BUFFER_S, now + RECHECK_MAX_S) if ra else now + RECHECK_UNKNOWN_S
    marks[account] = {"at": now, "reset_at": ra, "recheck_at": recheck, "why": str(why or "")[:200], "src": str(src or "")}
    return marks[account]


#: Marks from before v0.3.0 have no `src`: infer it from the raw `why` text written by `engage` / `recheck` (the Chinese text those call sites wrote back then, kept verbatim as data).
LEGACY_WHY_SRC = {"撞订阅额度 banner": MARK_SRC_BANNER, "本次限流事件里试过、又撞了": MARK_SRC_TRIED,
                  "切号探针探到没额度": MARK_SRC_PROBE, "复查探针:仍没额度": MARK_SRC_RECHECK}


def legacy_mark_src(mark_row: Mapping) -> str:
    """Source of an exhaustion mark: use `src` if present; otherwise infer from the raw `why` (the "recheck inconclusive" text is a prefix match); unrecognized → `""`."""
    src = str((mark_row or {}).get("src") or "")
    if src:
        return src
    why = str((mark_row or {}).get("why") or "")
    if why.startswith("复查探针"):  # legacy pre-v0.3.0 state data: Chinese prefix kept verbatim
        return MARK_SRC_RECHECK
    return LEGACY_WHY_SRC.get(why, "")


def clear(st: dict, account: str) -> bool:
    return _sub(st, "marks").pop(account, None) is not None


def marked(st: dict, accounts: Iterable[str]) -> List[str]:
    m = _sub(st, "marks")
    return [a for a in accounts if isinstance(m.get(a), dict)]


def all_marked(st: dict, accounts: List[str]) -> bool:
    """Every subscription account on this host is recorded as exhausted (= wants the API). No accounts at all → False (no subscription to speak of; that is an auth problem, not a quota problem)."""
    return bool(accounts) and len(marked(st, accounts)) == len(accounts)


def due(st: dict, accounts: Iterable[str], now: float) -> List[str]:
    """Accounts whose recheck time has arrived."""
    m = _sub(st, "marks")
    return [a for a in accounts if isinstance(m.get(a), dict) and float(m[a].get("recheck_at") or 0) <= now]


def eta(st: dict, accounts: Iterable[str]) -> Optional[float]:
    """Earliest known reset time ("when is the subscription expected to recover"); none known → None."""
    m = _sub(st, "marks")
    ts = [float(m[a]["reset_at"]) for a in accounts
          if isinstance(m.get(a), dict) and isinstance(m[a].get("reset_at"), (int, float))]
    return min(ts) if ts else None


def probe_allowed(st: dict, account: str, now: float) -> bool:
    last = _sub(st, "probe").get(account)
    return not isinstance(last, (int, float)) or now - float(last) >= PROBE_GAP_S


def key_is_bad(st: dict, key_sha: str) -> bool:
    return bool(key_sha) and _sub(st, "key").get("bad_sha") == key_sha


# ───────────────────────── Anthropic account limits (added later) ─────────────────────────
#: Marker regex for "this API request was refused by the Anthropic account's spend limit / balance / billing". Three sources — do not add from memory:
#:   ① `credit balance (is) too low` —— **verbatim text inside the local claude 2.1.306 binary**: it uses the regex
#:      `^Your credit balance is too low to access the Anthropic API\. Please go to Plans & Billing to upgrade or purchase
#:      credits\.$` to recognize the API's 400 and shows the user `Credit balance is too low` (this entry matches both spellings);
#:   ② `billing_error` —— official Anthropic error type (HTTP 402, a "billing or payment information" problem); the same binary lists it among
#:      the `api_error` kinds, and its bundled sample payload is `{"type":"billing_error","message":"spend limit reached (…)"}`;
#:   ③ `reached your specified (workspace) API usage limits` —— the public error text of the console spend limit (as posted by SDK users:
#:      `BadRequestError … You have reached your specified API usage limits. You will regain access on <date> at 00:00 UTC.`);
#:      the local binary does **not** contain this sentence; the `regain access on` date is extracted by `limit_until`. `spend limit reached` is the same as sample ②.
#: Do not match a bare `400` (context too long is also 400), nor `rate_limit_error` (that is API rate limiting, which passes after a short wait — not an account limit).
API_ACCOUNT_LIMIT_RE = re.compile(
    r"credit\s+balance\s+(?:is\s+)?too\s+low"
    r"|\bbilling_error\b"
    r"|reached\s+your\s+specified\s+(?:workspace\s+)?api\s+usage\s+limits?"
    r"|spend\s+limit\s+reached",
    re.IGNORECASE,
)
#: Structured signal: `api_error_status` from `claude -p --output-format json` (official billing_error = 402).
API_LIMIT_STATUS = 402
_REGAIN_RE = re.compile(r"regain\s+access\s+on\s+(\d{4}-\d{2}-\d{2})(?:\s+at\s+(\d{1,2}):(\d{2}))?\s*(?:UTC)?", re.I)


def is_api_account_limit(text: str, *, status=None) -> bool:
    """Is this output "the API account limit was reached" (only the last 4000 chars are examined; spec `API_ACCOUNT_LIMIT_RE` / `API_LIMIT_STATUS`)."""
    if status is not None:
        try:
            if int(status) == API_LIMIT_STATUS:
                return True
        except (TypeError, ValueError):
            pass
    return bool(API_ACCOUNT_LIMIT_RE.search((text or "")[-4000:]))


def limit_until(text: str) -> Optional[float]:
    """"regain access on 2026-11-01 at 00:00 UTC" in the error text → epoch; absent → None."""
    m = _REGAIN_RE.search(text or "")
    if not m:
        return None
    try:
        hh, mm = int(m.group(2) or 0), int(m.group(3) or 0)
        return datetime.strptime(m.group(1), "%Y-%m-%d").replace(hour=hh, minute=mm, tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def api_limit_of(st: dict, key_sha: str, now: float) -> Optional[dict]:
    """Is this key currently blocked by the API account limit (→ that record; not blocked / recheck time reached / key changed → None)."""
    rec = st.get("api_limit") if isinstance(st.get("api_limit"), dict) else None
    if not rec or (key_sha and rec.get("key_sha") and rec.get("key_sha") != key_sha):
        return None
    return rec if float(rec.get("retry_at") or 0) > now else None


def note_api_limit(st: dict, *, key_sha: str, why: str, now: float) -> bool:
    """Record / extend the "API account limit" entry (in place). → whether this is **the first time in this period** (whether to notify).
    Same key, not yet cleared by a successful API session ⇒ same period: `first_at` unchanged, no further notification (even if hit again at the recheck time)."""
    rec = st.get("api_limit") if isinstance(st.get("api_limit"), dict) else None
    same = bool(rec) and (not key_sha or not rec.get("key_sha") or rec.get("key_sha") == key_sha)
    until = limit_until(why)
    retry_at = until if (until and until > now) else now + API_LIMIT_RECHECK_S
    if same:
        rec.update(last_at=now, retry_at=retry_at, why=str(why or "")[-300:], hits=int(rec.get("hits") or 1) + 1)
        return False
    st["api_limit"] = {"key_sha": key_sha, "first_at": now, "last_at": now, "retry_at": retry_at,
                       "why": str(why or "")[-300:], "hits": 1}
    return True


def open_episode(st: dict, now: float) -> dict:
    """The exhaustion period (opened when entering the API, closed when recovery is confirmed). Already open → returned as is."""
    ep = st.get("episode") if isinstance(st.get("episode"), dict) else None
    if ep and not ep.get("ended_at"):
        return ep
    ep = {"id": "api-%s" % datetime.fromtimestamp(now, timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
          "since": now, "spawns": 0, "last_spawn_at": None, "ended_at": None, "recovered": ""}
    st["episode"] = ep
    return ep


def close_episode(st: dict, now: float, recovered: str) -> Optional[dict]:
    ep = st.get("episode") if isinstance(st.get("episode"), dict) else None
    if not ep or ep.get("ended_at"):
        return None
    ep["ended_at"] = now
    ep["recovered"] = recovered
    return ep


def claim_dm(st: dict, which: str, now: float, episode_id: str) -> bool:
    """Should we announce "entered API" / fall back to a DM / "switched back to subscription" this time (and claim the slot in place).
    · `enter`: whether this exhaustion period's "enter" has been announced (digest or DM both count) — announced once per period;
    · `enter_dm` (asked only when the digest failed and we fall back to a DM): sent once per period; also not sent within `DM_GAP_S` of the previous "enter" DM
      (recover for a few hours then exhaust again = several round trips a day; no spamming);
    · `exit` (asked only when the daily digest failed and we fall back to a DM): sent only if this period's "enter" was **actually DMed** (if the operator was never DMed about entering, no DM about coming back)."""
    dm = _sub(st, "dm")
    _migrate_dm(dm)
    if which == "enter":
        if dm.get("enter_episode") == episode_id:
            return False
        dm["enter_episode"], dm["enter_at"] = episode_id, now
        return True
    if which == "enter_dm":
        if dm.get("enter_dm_episode") == episode_id:
            return False
        if isinstance(dm.get("enter_dm_at"), (int, float)) and now - float(dm["enter_dm_at"]) < DM_GAP_S:
            return False
        dm["enter_dm_episode"], dm["enter_dm_at"] = episode_id, now
        return True
    if dm.get("enter_dm_episode") != episode_id or dm.get("exit_episode") == episode_id:
        return False
    dm["exit_episode"], dm["exit_at"] = episode_id, now
    return True


#: Shape version of the `dm` section. Before v0.6.1, "enter" had only the DM path: `enter_episode` / `enter_at` meant "actually DMed";
#: since v0.6.1 they record "announced" (digest or DM), and real DMs are recorded separately in `enter_dm_*` (dev-review v0.6.1 #14).
DM_STATE_VERSION = 2


def _migrate_dm(dm: dict) -> None:
    """Old state file (no `v`) → copy `enter_*` to `enter_dm_*` (the pre-upgrade "enter" was a real DM: throttling and the "exit" fallback still honour it). In place."""
    if dm.get("v") == DM_STATE_VERSION:
        return
    if "enter_dm_episode" not in dm and dm.get("enter_episode"):
        dm["enter_dm_episode"] = dm["enter_episode"]
        if isinstance(dm.get("enter_at"), (int, float)):
            dm["enter_dm_at"] = dm["enter_at"]
    dm["v"] = DM_STATE_VERSION


def unclaim_dm(st: dict, which: str, episode_id: str) -> None:
    """DM was not sent → release the slot (send again next time; never swallow into permanent silence)."""
    dm = _sub(st, "dm")
    if dm.get(which + "_episode") == episode_id:
        dm.pop(which + "_episode", None)
        dm.pop(which + "_at", None)


def api_env(key: str, *, episode: str, site: str, now: float) -> Dict[str, str]:
    """Env to override in API mode (**empty value = delete the key**, same convention as `failover.apply_env` / the pod-side glue)."""
    return {ENV_OAUTH: "", ENV_KEY: key, MARK_ENV: episode, SITE_ENV: site or "?", SINCE_ENV: str(int(now)),
            KEYSHA_ENV: sha8(key)}


def subscription_unset() -> Dict[str, str]:
    """Keys to delete when switching back to / staying on the subscription (merged into `switch_env`: switching account = must not carry the previous period's API key)."""
    return {ENV_KEY: "", **{k: "" for k in MARK_KEYS}}


def fmt_local(ts: Optional[float]) -> str:
    if not isinstance(ts, (int, float)):
        return "unknown (banner gave no reset time)"
    return datetime.fromtimestamp(ts).astimezone().strftime("%m-%d %H:%M %Z")


def reset_from_text(text: str, now: float) -> Optional[float]:
    """Banner text → reset time epoch (reuses `ratelimit.parse_reset_instant`; no time zone → local time zone)."""
    if not text:
        return None
    from model_accounts import ratelimit as RL  # noqa: PLC0415
    try:
        dt = RL.parse_reset_instant(text, now=datetime.fromtimestamp(now, timezone.utc))
    except Exception:  # noqa: BLE001
        return None
    return dt.timestamp() if dt is not None else None


def _probe_reset(d: Optional[Mapping], now: float) -> Optional[float]:
    """One probe result → until when this account is exhausted (epoch). `reset_at` from the quota response headers wins (accurate to the second);
    only without it is it extracted from the tail of the probe reply using the banner pattern (legacy `claude -p` path)."""
    d = d if isinstance(d, Mapping) else {}
    ra = d.get("reset_at")
    if isinstance(ra, (int, float)) and not isinstance(ra, bool) and ra > now:
        return float(ra)
    return reset_from_text(str(d.get("reply") or ""), now)


def is_subscription_limit(text: str) -> bool:
    """Is this output a **subscription quota** banner (`You've hit your session/weekly/… limit`) — only then is switching to the API on the table.
    The API's own 429 (`rate_limit_error`) / auth failure / overload are not (narrow spec `ratelimit.is_rate_limit_banner`)."""
    from model_accounts import ratelimit as RL  # noqa: PLC0415
    return RL.is_rate_limit_banner((text or "")[-RL.TAIL_CHARS:])


def is_api_key_failure(text: str) -> bool:
    """`Invalid API key · Fix external API key` (measured claude 2.1.306 text with an invalid key) — broken subscription credentials do not say this."""
    import re  # noqa: PLC0415
    return bool(re.search(r"invalid\s+api\s+key|fix\s+external\s+api\s+key", (text or "")[-4000:], re.I))


# ───────────────────────── Local state (flock-serialized read-modify-write) ─────────────────────────
def state_path(env: Optional[Mapping[str, str]] = None) -> str:
    env = os.environ if env is None else env
    # Location override read from two places (the passed env first, then this process's env): callers often pass their own env, while the test seal / sandbox live in this process's env.
    forced = str(env.get(ENV_STATE) or os.environ.get(ENV_STATE) or "").strip()
    if forced:
        return forced
    from model_accounts import paths as _paths  # noqa: PLC0415
    default = os.path.join(_paths.host_root(env), "state", "claude-api-leg.json")
    try:
        from model_accounts import host as _host  # noqa: PLC0415 —— relocate under the probe sandbox (dev-harness: probesandbox.ledger_path)
        return _host.get("ledger_path")(default)
    except Exception:  # noqa: BLE001
        return default


def _load(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def read(path: Optional[str] = None) -> dict:
    """A quick look only (no lock; for status / a fast "is there any mark")."""
    return _load(path or state_path())


@contextlib.contextmanager
def _locked(path: str, *, blocking: bool = True, suffix: str = ".lock"):
    """yield True = locked; False = not locked (non-blocking / timeout)."""
    fh = None
    got = False
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        fh = open(path + suffix, "a+", encoding="utf-8")  # atomicio: ok (flock anchor, not read as data)
        import fcntl  # noqa: PLC0415
        if blocking:
            from model_accounts._internal import flockwait  # noqa: PLC0415
            flockwait.acquire(fh.fileno(), timeout=LOCK_TIMEOUT_S, lock_path=path + suffix)
            got = True
        else:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                got = True
            except OSError:
                got = False
    except Exception as e:  # noqa: BLE001
        _err("[claude-api] could not acquire state lock (%s: %s)" % (type(e).__name__, e))
        got = False
    try:
        yield got
    finally:
        if fh is not None:
            fh.close()


def update(fn: Callable[[dict], object], *, path: Optional[str] = None,
           mirror: Optional[Callable[[dict, dict, float], object]] = None):
    """Under flock: read → `fn(st)` mutates in place → atomic write-back → return `fn`'s return value. Cannot lock / cannot write → raise `StateBusy`.

    After writing (outside the lock) the before/after of this change + **the timestamp taken inside the lock** are handed to `mirror` to shadow-write into the NAS ledger (default = this module's `_mirror`; `agyleg.update`
    passes its own). The timestamp must be taken inside the lock: taken outside, when two processes change the same state one after another, the ledger order could be the reverse of the local order (an old "clear" overwriting a newer limit, dev-review).
    Shadow writes never raise and never change the return value (`model_accounts.ledger` rule 1)."""
    path = path or state_path()
    with _locked(path) as got:
        if not got:
            raise StateBusy("could not acquire claude-api-leg state lock")
        st = _load(path)
        before = copy.deepcopy(st)
        out = fn(st)
        from model_accounts._internal import atomicio  # noqa: PLC0415
        atomicio.write_json_atomic(path, st)
        ts = time.time()
    try:
        (mirror or _mirror)(before, st, ts)
    except Exception:  # noqa: BLE001
        pass
    return out


def _mirror(before: dict, after: dict, ts: float) -> None:
    """One read-modify-write of this module's state file → ledger (subscription exhausted / recovered, API account limit, bad key; translation in `ledgermirror.apileg_diff`)."""
    from model_accounts import ledger as _L  # noqa: PLC0415
    from model_accounts import ledgermirror as _M  # noqa: PLC0415
    _L.shadow(lambda: _M.apileg_diff(before, after, now=ts, caller="apileg.update"))


class StateBusy(RuntimeError):
    pass


# ───────────────────────── Host capabilities (via model_accounts.host slots) ─────────────────────────
_KEY_CACHE: Dict[str, object] = {}


def fetch_key(*, now: Optional[float] = None, fetch: Optional[Callable[[str], str]] = None) -> str:
    """Plaintext of the NAS row (in-process cache `KEY_CACHE_S`; memory only). No such row → ""; cannot connect → raise (the caller alerts)."""
    now = time.time() if now is None else now
    hit = _KEY_CACHE.get("v")
    if isinstance(hit, tuple) and now - hit[0] < KEY_CACHE_S:
        return hit[1]
    if fetch is None:
        from model_accounts import host as _host  # noqa: PLC0415
        fetch = _host.get("secret_fetch")
    key = str(fetch(KEY_ROW) or "").strip()
    _KEY_CACHE["v"] = (now, key)
    return key


def forget_key() -> None:
    _KEY_CACHE.pop("v", None)


def _machine() -> str:
    try:
        from model_accounts import host as _host  # noqa: PLC0415
        return str(_host.get("notifier").machine_name() or "")
    except Exception:  # noqa: BLE001
        import socket  # noqa: PLC0415
        return socket.gethostname()


def _paste(cmd: str, on: Optional[str] = None) -> str:
    from model_accounts import authalert as AA  # noqa: PLC0415
    return AA.paste_line(cmd, on=on)


def ledger_append(doc: dict, uid: str, *, writer: Optional[Callable[[dict, str], object]] = None) -> bool:
    """One row into the NAS ledger `claude-api` (host slot `api_ledger`; dev-harness = `datastore.nasledger.append`, which falls back to a local outbox when unreachable).
    Never raises; not written → one stderr line + False. The same row is also shadow-written to the pool ledger `usage` (same uid, `ledgermirror.api_usage`)."""
    try:
        from model_accounts import ledger as _L  # noqa: PLC0415
        from model_accounts import ledgermirror as _M  # noqa: PLC0415
        _L.shadow(lambda: _M.api_usage(doc, uid, now=time.time(), caller="apileg.ledger_append"))
    except Exception:  # noqa: BLE001
        pass
    try:
        if writer is None:
            from model_accounts import host as _host  # noqa: PLC0415
            writer = _host.get("api_ledger")
        writer(doc, uid)
        return True
    except Exception as e:  # noqa: BLE001
        _err("[claude-api] ledger write failed (%s: %s)" % (type(e).__name__, e))
        return False


# ───────────────────────── Direct messages ─────────────────────────
def _record_digest(text: str, event: str, what: str, *, digest=None) -> bool:
    """Record one notice in the daily digest → whether it was recorded. Never raises (if not recorded, the caller falls back to a DM). `digest` = sink injected by tests / the caller (`digest(text, event)`)."""
    try:
        if digest is not None:
            return bool(digest(text, event))
        from model_accounts import host as _host  # noqa: PLC0415
        _host.get("notifier").digest(text, event=event, source=EXIT_DIGEST_SOURCE)
        return True
    except Exception as e:  # noqa: BLE001
        _err("[claude-api] %s not recorded in the daily digest (%s: %s); falling back to DM" % (what, type(e).__name__, e))
        return False


def _record_exit_digest(text: str, *, digest=None) -> bool:
    """Record the switch-back-to-subscription notice in the daily digest (`EXIT_DIGEST_EVENT`)."""
    return _record_digest(text, EXIT_DIGEST_EVENT, "switch back to subscription", digest=digest)


def _record_enter_digest(text: str, *, digest=None) -> bool:
    """Record the enter-API notice in the daily digest (`ENTER_DIGEST_EVENT`)."""
    return _record_digest(text, ENTER_DIGEST_EVENT, "switch to API key", digest=digest)


def _deliver(title: str, md: str, *, send=None) -> bool:
    """Sink for both the enter / exit notices = the same as auth alerts (`authalert.deliver`: Bark first, Lark as fallback; the sink stamps the host name on the first line)."""
    from model_accounts import authalert as AA  # noqa: PLC0415
    try:
        res = AA.deliver(title, md) if send is None else send(title, md)
    except Exception as e:  # noqa: BLE001
        _err("[claude-api] DM not sent (%s: %s)" % (type(e).__name__, e))
        return False
    return bool(res.get("ok")) if isinstance(res, dict) else bool(res)


def _alert(kind: str, title: str, md: str, *, notify=None) -> bool:
    """Key unavailable / key invalid / over limit: cannot self-heal; DM throttled per kind (`authalert.notify`, once per key within `ALERT_INTERVAL_S`)."""
    from model_accounts import authalert as AA  # noqa: PLC0415
    try:
        fn = notify or AA.notify
        return bool(fn("claude-api|%s" % kind, title, md, interval=ALERT_INTERVAL_S))
    except Exception as e:  # noqa: BLE001
        _err("[claude-api] alert not sent (%s: %s)" % (type(e).__name__, e))
        return False


def _status_line(st: dict, accounts: List[str]) -> str:
    m = _sub(st, "marks")
    parts = []
    for a in accounts:
        x = m.get(a) if isinstance(m.get(a), dict) else None
        parts.append("%s exhausted (resets %s)" % (a, fmt_local(x.get("reset_at"))) if x else "%s not marked exhausted" % a)
    return " · ".join(parts) or "(no subscription account with a setup-token on this host)"


def enter_text(st: dict, accounts: List[str], *, key_sha: str) -> str:
    return "\n".join([
        "Both claude subscription accounts are exhausted; switched to **the %s account's API key** (sha256 %s…, billed per token)." % (KEY_ACCOUNT, key_sha),
        # This is the billing notice after self-healing **succeeded**; it states what the machine did itself before switching to the API (the DM audit relies on this line to see it was "explained")
        "· Already tried automatically: switching between the two subscription accounts (failover layer); each one hit the rate limit / the probe found no quota — switching to the API is this rung's self-healing, nothing for you to fix",
        "· Subscription accounts: %s" % _status_line(st, accounts),
        "· Subscription expected to recover: **%s** (at that time a subscription-credential probe runs first; if it really recovered it switches back automatically, also recorded in the daily digest)"
        % fmt_local(eta(st, accounts)),
        "· Each API session records one row in the NAS ledger `%s` when it ends; current status: %s" % (LEDGER, _paste("bin/claude-api-leg status")),
        "· The spend limit is whatever you configured in the Anthropic console; when hit you get one DM and it pauses as before (this repo sets no limit of its own)",
        "· To disable this tier (wait as before when both accounts are exhausted): put `%s=0` in the repo-root `.env` on this host" % ENV_SWITCH,
    ])


def exit_text(ep: dict, account: str, why: str) -> str:
    n = int(ep.get("spawns") or 0)
    return "\n".join([
        "claude subscription account **%s** quota recovered (%s); switched back to subscription, the API key is no longer used." % (account, why or "probe answered"),
        "· This API period: %s → %s; %d claude processes were started on the API on this host (details in NAS ledger `%s`)" % (
            fmt_local(ep.get("since")), fmt_local(ep.get("ended_at")), n, LEDGER),
    ])


# ───────────────────────── Entering the API (called by the failover layer when "switching is impossible") ─────────────────────────
def engage(current: str, *, banner: str = "", reset_at: Optional[float] = None,
           probed: Optional[Dict[str, dict]] = None, tried: Iterable[str] = (),
           env: Optional[Mapping[str, str]] = None, now: Optional[float] = None, home: Optional[str] = None,
           where: str = "", accounts: Optional[List[str]] = None, path: Optional[str] = None,
           fetch: Optional[Callable[[str], str]] = None, send=None, notify=None, probe_fn=None,
           prefer_agy: bool = False, agy_usable=None, digest=None) -> dict:
    """Asked by the failover layer after it decides "switching is impossible": **can we switch to the API?** → `{"ok", "env", "reason", "eta", "episode"}`.

    `prefer_agy=True` (the caller wired in the agy leg, `model_accounts.agyleg`): subscriptions all exhausted, recheck found no recovery, agy leg usable → **do not activate the API**;
    return `{"ok": True, "leg": "agy", "env": {agyleg.LEG_ENV: "agy"}}` (the caller retries immediately as with "switch to API"; at spawn
    `agyleg.route` reroutes); even with the API-leg switch off, agy is still considered (only the master switch being off disables everything).
    · `current` just hit the subscription quota banner (at least one of the raw `banner` or `reset_at`; a banner not in the subscription-quota pattern → no API);
    · `probed` = accounts `pick_failover` probed this time → `{account: {"state": quota_state, "reply": tail of probe reply}}`; `exhausted` ones are marked;
    · `tried` = accounts tried during this rate-limit event (tried = switched to and hit again; unmarked ones are marked with "reset time unknown").
    With `ok=True`, `env` holds the keys to override (including the raw key — callers must not print it); with `ok=False` the caller waits per the banner as before,
    unless `recovered` is non-empty (another account recovered on recheck → the failover layer releases it from `account_tried` and picks again)."""
    env = os.environ if env is None else env
    now = time.time() if now is None else now
    why = off_reason(env)
    if why and not _agy_wanted(prefer_agy, env):
        return {"ok": False, "env": None, "reason": why, "eta": None, "episode": ""}
    if is_api_account_limit(banner):
        # The turn that just failed was itself on the API leg and hit the Anthropic account limit: record it (one DM per period); no further API requests.
        mark_api_limit(banner, key_sha=str(env.get(KEYSHA_ENV) or ""), env=env, now=now, path=path, notify=notify)
        return {"ok": False, "env": None, "eta": None, "episode": "", "api_limited": True,
                "reason": "API account limit reached (Anthropic spend limit / balance / billing); API leg disabled, waiting for the subscription to recover as before"}
    if reset_at is None and not is_subscription_limit(banner):
        return {"ok": False, "env": None, "reason": "not a subscription quota exhaustion this time (no `You've hit your … limit` pattern); not using the API",
                "eta": None, "episode": ""}
    ra = reset_at if reset_at is not None else reset_from_text(banner, now)
    if accounts is None:
        accounts = _accounts(home)

    def _note(st):
        mark(st, current, now=now, reset_at=ra, why="hit subscription quota banner", src=MARK_SRC_BANNER)
        for a, d in (probed or {}).items():
            if (d or {}).get("state") == "exhausted":
                mark(st, a, now=now, reset_at=_probe_reset(d, now), why="failover probe found no quota", src=MARK_SRC_PROBE)
        for a in tried:
            if a not in _sub(st, "marks"):
                mark(st, a, now=now, reset_at=None, why="tried during this rate-limit event and hit again", src=MARK_SRC_TRIED)
        return all_marked(st, accounts)

    try:
        everyone = update(_note, path=path)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "env": None, "reason": "API leg state not writable (%s: %s)" % (type(e).__name__, e),
                "eta": None, "episode": ""}
    if not everyone:
        st = read(path)
        left = [a for a in accounts if a not in marked(st, accounts)]
        return {"ok": False, "env": None, "eta": None, "episode": "", "recovered": [],
                "reason": "some subscription accounts are not judged exhausted yet (%s); not using the API" % ", ".join(left)}
    # Other accounts' marks may be well past their recheck time (reset since the last hit): probe with subscription credentials first; if recovered let the failover layer switch there — do not take a needless trip to the API.
    others = [a for a in accounts if a != current]
    back = recheck(others, env=env, now=now, path=path, probe_fn=probe_fn, send=send, digest=digest)
    if back:
        return {"ok": False, "env": None, "eta": None, "episode": "", "recovered": back,
                "reason": "recheck probe: %s recovered → switch back to subscription account, not using the API" % ", ".join(back)}
    agy = _agy_leg(prefer_agy, env, now, agy_usable)
    if agy:
        st = read(path)
        return {"ok": True, "leg": "agy", "env": agy, "eta": eta(st, accounts), "episode": "",
                "reason": "both subscription accounts exhausted (%s) → use the Claude bundled with agy (free quota, ranked before the API key)"
                          % _status_line(st, accounts)}
    if why:
        return {"ok": False, "env": None, "reason": why, "eta": None, "episode": ""}
    return _activate(accounts, env=env, now=now, where=where, path=path, fetch=fetch, send=send, notify=notify,
                     digest=digest)


def _agy_wanted(prefer_agy: bool, env) -> bool:
    """The caller wired in the agy leg, and the agy leg's own switch is on (it is also off when the master switch is off)."""
    if not prefer_agy:
        return False
    from model_accounts import agyleg as _AG  # noqa: PLC0415
    return not _AG.off_reason(env)


def _agy_leg(prefer_agy: bool, env, now: float, agy_usable=None) -> Optional[Dict[str, str]]:
    """After all subscriptions are exhausted, before activating the API: agy leg usable → the marker env for the spawn overlay; otherwise None (spec in `model_accounts.agyleg`).
    Undecidable → always None (fall back to API / wait = the behaviour before this change)."""
    if not _agy_wanted(prefer_agy, env):
        return None
    from model_accounts import agyleg as _AG  # noqa: PLC0415
    try:
        u = (agy_usable or (lambda: _AG.usable(env=env, now=now, group=_AG.CLAUDE_GROUP)))()
        if u.get("ok") and _AG.has_claude_models(u.get("models") or ()):
            return {_AG.LEG_ENV: _AG.LEG_AGY}
    except Exception as e:  # noqa: BLE001
        _err("[claude-agy] cannot decide on the agy leg (%s: %s); falling back to API leg / waiting" % (type(e).__name__, e))
    return None


def _accounts(home: Optional[str] = None) -> List[str]:
    from model_accounts import balance as B  # noqa: PLC0415
    return list(B.logged_in_accounts(B.env_order(), home))


def _activate(accounts: List[str], *, env, now: float, where: str, path: Optional[str], fetch=None, send=None,
              notify=None, count_spawn: bool = False, digest=None) -> dict:
    """All exhausted → pass three gates (fetch key / key not judged bad / API account limit not blocking) → open / continue this exhaustion period → first time in this period: record "switched to API" in the daily digest
    (`ENTER_DIGEST_EVENT`; fall back to a DM only if not recorded, `DM_GAP_S` throttle; if the DM also fails → release both slots and announce next time)."""
    st = read(path)
    eta_ts = eta(st, accounts)
    try:
        key = fetch_key(now=now, fetch=fetch)
        fetch_err = ""
    except Exception as e:  # noqa: BLE001
        key, fetch_err = "", "%s: %s" % (type(e).__name__, e)
    if not key:
        detail = ("NAS unreachable / unreadable (%s)" % fetch_err[:200]) if fetch_err else \
            "the NAS `harness_secret.service_keys` has no `%s` row" % KEY_ROW
        _alert("key-missing", "🔑 Both claude subscription accounts exhausted, but the API key cannot be fetched → pausing until the subscription recovers",
               "%s.\n· Subscription accounts: %s\n· Subscription expected to recover: %s\n· Enter / update the key (paste, no echo, written to that NAS row): %s" % (
                   detail, _status_line(st, accounts), fmt_local(eta_ts), _paste("bin/claude-api-leg put-key")),
               notify=notify)
        return {"ok": False, "env": None, "eta": eta_ts, "episode": "", "reason": "API key unavailable: " + detail}
    ksha = sha8(key)
    if key_is_bad(st, ksha):
        return {"ok": False, "env": None, "eta": eta_ts, "episode": "",
                "reason": "API key (sha256 %s…) was previously judged invalid (401); waiting for a new key" % ksha}
    lim = api_limit_of(st, ksha, now)
    if lim:
        # Known to be refused: send not a single API request (no hammering); the caller waits per the subscription banner as before.
        return {"ok": False, "env": None, "eta": eta_ts, "episode": "", "api_limited": True,
                "reason": "API account limit reached (%s); not using the API before %s" % (lim.get("why", "")[-120:], fmt_local(lim.get("retry_at")))}

    def _open(s):
        ep = open_episode(s, now)
        if count_spawn:
            ep["spawns"] = int(ep.get("spawns") or 0) + 1
            ep["last_spawn_at"] = now
        return dict(ep), claim_dm(s, "enter", now, ep["id"]), dict(s)

    try:
        ep, tell_now, snap = update(_open, path=path)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "env": None, "eta": eta_ts, "episode": "",
                "reason": "API leg state not writable (%s: %s)" % (type(e).__name__, e)}
    if tell_now:
        _tell_enter(enter_text(snap, accounts, key_sha=ksha), ep["id"], now=now, path=path, send=send, digest=digest)
    return {"ok": True, "env": api_env(key, episode=ep["id"], site=where, now=now), "eta": eta_ts,
            "episode": ep["id"],
            "reason": "both subscription accounts exhausted (%s) → switched to the %s account's API key (sha256 %s…); subscription expected to recover at %s" % (
                _status_line(snap, accounts), KEY_ACCOUNT, ksha, fmt_local(eta_ts))}


def _tell_enter(text: str, episode_id: str, *, now: float, path: Optional[str], send=None, digest=None) -> None:
    """"Switched to API key": record in the daily digest first; not recorded → fall back to a DM (`claim_dm("enter_dm")` throttle); DM also not sent → release the slot. Never raises."""
    if _record_enter_digest(text, digest=digest):
        return
    try:
        dm_now = update(lambda s: claim_dm(s, "enter_dm", now, episode_id), path=path)
    except Exception:  # noqa: BLE001
        dm_now = None       # state not writable: throttle undecidable — release the slot and announce at the next spawn (dev-review v0.6.1 #13; otherwise it is swallowed into permanent silence)
    if dm_now and _deliver("🔑 Both claude subscription accounts exhausted → switched to API key", text, send=send):
        return
    if dm_now is False:
        return      # swallowed by the throttle: this period counts as announced (retrying the digest on every spawn = spamming the error log)
    try:
        update(lambda s: (unclaim_dm(s, "enter_dm", episode_id), unclaim_dm(s, "enter", episode_id)), path=path)
    except Exception:  # noqa: BLE001
        pass


# ───────────────────────── Spawn-time overlay (called by podspawn.plan_child_env) ─────────────────────────
def _probe_one(account: str, *, env, probe_fn=None) -> dict:
    from model_accounts import failover as F  # noqa: PLC0415
    try:
        d = (probe_fn or (lambda a: F.default_probe(a, env=env)))(account)
    except Exception as e:  # noqa: BLE001
        return {"state": "unknown", "reply": "", "why": "probe error %s" % type(e).__name__}
    return {"state": F.quota_state(d), "reply": str((d or {}).get("reply_tail") or "") if isinstance(d, dict) else "",
            "why": str((d or {}).get("reason") or "") if isinstance(d, dict) else "",
            "reset_at": (d or {}).get("reset_at") if isinstance(d, dict) else None}


def recheck(accounts: List[str], *, env, now: float, path: Optional[str] = None, probe_fn=None, send=None,
            digest=None) -> List[str]:
    """Probe each account whose recheck time has arrived with **subscription credentials** (only one process per host probes at a time; skip if unable). → accounts confirmed recovered.
    Confirmed recovered → close this exhaustion period and record a row in the daily digest (`EXIT_DIGEST_EVENT`); not recorded + this period's "enter" was DMed → fall back to a DM."""
    p = path or state_path(env)
    with _locked(p, blocking=False, suffix=".probe.lock") as got:
        if not got:
            return []
        st = read(p)
        todo = [a for a in due(st, accounts, now) if probe_allowed(st, a, now)]
        if not todo:
            return []

        def _claim(s):
            for a in todo:
                _sub(s, "probe")[a] = now
        update(_claim, path=p)
        back = []
        for a in todo:
            r = _probe_one(a, env=env, probe_fn=probe_fn)
            if r["state"] == "available":
                back.append(a)
                continue

            def _remark(s, a=a, r=r):
                if a not in _sub(s, "marks"):
                    return
                if r["state"] == "exhausted":
                    mark(s, a, now=now, reset_at=_probe_reset(r, now), why="recheck probe: still no quota", src=MARK_SRC_RECHECK)
                else:   # inconclusive: keep the mark, probe again after `PROBE_GAP_S` (never blindly switch back to subscription — that would be a wasted per-token run)
                    _sub(s, "marks")[a]["recheck_at"] = now + PROBE_GAP_S
                    _sub(s, "marks")[a]["why"] = "recheck probe inconclusive (%s)" % r["why"][:120]
            update(_remark, path=p)
    if back:
        def _recover(s):
            for a in back:
                clear(s, a)
            ep = close_episode(s, now, back[0])
            return dict(ep) if ep else None
        ep = update(_recover, path=p)
        text = exit_text(ep, back[0], "recheck probe answered") if ep else ""
        if ep and not _record_exit_digest(text, digest=digest):
            claimed = update(lambda s: claim_dm(s, "exit", now, ep["id"]), path=p)
            if claimed and not _deliver("✅ claude subscription quota recovered → switched back to subscription", text, send=send):
                try:
                    update(lambda s: unclaim_dm(s, "exit", ep["id"]), path=p)
                except Exception:  # noqa: BLE001
                    pass
    return back


def overlay(environ: Mapping[str, str], *, where: str = "", now: Optional[float] = None, home: Optional[str] = None,
            path: Optional[str] = None, probe_fn=None, fetch=None, send=None, notify=None,
            prefer_agy: bool = False, agy_usable=None, digest=None) -> Optional[Dict[str, str]]:
    """Asked before spawning a claude child process that **needs auth**: subscription or API this time? → None = subscription; dict = env to override (including the key).

    Cheapest path first: switch off / no exhaustion mark on this host → None (reads one small file; no NAS, no child process).
    `prefer_agy=True` (the caller wired in the agy leg): all exhausted + agy leg usable → `{agyleg.LEG_ENV: "agy"}` (**does not activate the API**; the subscription token
    is injected as usual; before spawning the caller runs `agyleg.route` to reroute, and whatever cannot be translated is switched to the API on the spot)."""
    why = off_reason(environ)
    if why and not _agy_wanted(prefer_agy, environ):
        return None
    now = time.time() if now is None else now
    p = path or state_path(environ)
    st = read(p)
    if not _sub(st, "marks"):
        return None
    accounts = _accounts(home)
    if not all_marked(st, accounts):
        return None
    if due(st, accounts, now):
        if recheck(accounts, env=environ, now=now, path=p, probe_fn=probe_fn, send=send, digest=digest):
            return None
    agy = _agy_leg(prefer_agy, environ, now, agy_usable)
    if agy:
        return agy
    if why:
        return None
    r = _activate(accounts, env=environ, now=now, where=where, path=p, fetch=fetch, send=send, notify=notify,
                  count_spawn=True, digest=digest)
    if not r["ok"]:
        _err("[claude-api] both subscription accounts exhausted, but not using the API this time: %s" % r["reason"])
        return None
    return r["env"]


# ───────────────────────── Key judged invalid ─────────────────────────
def mark_key_bad(key_sha: str, why: str, *, env=None, now: Optional[float] = None, path: Optional[str] = None,
                 notify=None) -> None:
    """An API turn returned 401 (`Invalid API key`) → mark it bad by sha256 (new key = new sha = cleared automatically) + alert."""
    now = time.time() if now is None else now
    if not key_sha:
        return
    try:
        update(lambda s: _sub(s, "key").update({"bad_sha": key_sha, "bad_at": now, "bad_why": str(why)[:200]}),
               path=path or state_path(env))
    except Exception as e:  # noqa: BLE001
        _err("[claude-api] key is bad but could not be recorded (%s)" % e)
    forget_key()
    _alert("key-bad-%s" % key_sha, "🔑 claude account API key invalid (401) → API leg disabled, pausing until the subscription recovers",
           "claude on the API returned an auth failure (sha256 %s…): %s\n· Replace the key (paste, no echo, written to that NAS row): %s\n"
           "· Nothing else to do after replacing it: it is re-enabled automatically once the sha256 changes" % (key_sha, str(why)[:200], _paste("bin/claude-api-leg put-key")),
           notify=notify)


# ───────────────────────── API account limit reached (added later) ─────────────────────────
def _current_key_sha(env) -> str:
    sha = str((env or {}).get(KEYSHA_ENV) or "")
    if sha:
        return sha
    try:
        return sha8(fetch_key())
    except Exception:  # noqa: BLE001 —— NAS unreachable: cannot tell which key; record anyway (a successful session after a key change clears it)
        return ""


def mark_api_limit(why: str, *, key_sha: str = "", env=None, now: Optional[float] = None, path: Optional[str] = None,
                   notify=None) -> dict:
    """An API turn hit the Anthropic account limit → the API leg also counts as exhausted (`note_api_limit` records / extends) + notify the operator the **first time** in this period.
    No retries: `_activate` sends not a single API request while the record exists, until the recovery date in the error / `API_LIMIT_RECHECK_S`. Never raises."""
    env = os.environ if env is None else env
    now = time.time() if now is None else now
    key_sha = key_sha or _current_key_sha(env)
    p = path or state_path(env)
    try:
        first, rec = update(lambda s: (note_api_limit(s, key_sha=key_sha, why=why, now=now), dict(s["api_limit"])), path=p)
    except Exception as e:  # noqa: BLE001
        _err("[claude-api] API account limit not recorded (%s); not using the API this time anyway" % e)
        first, rec = True, {"first_at": now, "retry_at": now + API_LIMIT_RECHECK_S, "why": why}
    if first or not rec.get("dm_ok"):
        st = read(p)
        accts = _accounts()
        ok = _alert("api-limit-%s-%d" % (key_sha or "nokey", int(rec.get("first_at") or now)),
                    "🔑 claude account API limit reached → API leg disabled, pausing until the subscription recovers",
                    "An API turn was refused by the Anthropic account (spend limit / insufficient balance / billing, not subscription quota): %s\n"
                    "· Both subscription accounts: %s; subscription expected to recover %s\n"
                    "· No API requests at all before %s (no retry storm); only this one DM for this period\n"
                    "· To recover immediately after raising the limit / topping up in the console: %s" % (
                        str(why or "").strip()[-200:], _status_line(st, accts), fmt_local(eta(st, accts)),
                        fmt_local(rec.get("retry_at")), _paste("bin/claude-api-leg clear-limit")), notify=notify)
        if ok:
            try:
                update(lambda s: s.get("api_limit", {}).update(dm_ok=True) if isinstance(s.get("api_limit"), dict)
                       else None, path=p)
            except Exception:  # noqa: BLE001
                pass
    return rec


def clear_api_limit(*, env=None, path: Optional[str] = None) -> bool:
    """Clear the "API account limit" record (an API session succeeded / manual `claude-api-leg clear-limit`). → whether there was one."""
    try:
        return bool(update(lambda s: s.pop("api_limit", None), path=path or state_path(env)))
    except Exception as e:  # noqa: BLE001
        _err("[claude-api] API account limit record not cleared (%s)" % e)
        return False


# ───────────────────────── Audit trail (SessionEnd / JSON result) ─────────────────────────
def _ts(raw) -> Optional[float]:
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
    except Exception:  # noqa: BLE001
        return None


def usage_of_lines(lines: Iterable[str], since: float = 0.0) -> dict:
    """Transcript lines → how much this session (after `since`) used on the API: tokens per model + totals + status code of the last API error (pure function).
    Synthetic records (`<synthetic>` / `isApiErrorMessage`) do not count tokens."""
    models: Dict[str, Dict[str, int]] = {}
    turns = 0
    last_err = None
    last_err_text = ""
    seen = set()
    for raw in lines:
        try:
            d = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if not isinstance(d, dict) or d.get("type") != "assistant":
            continue
        t = _ts(d.get("timestamp"))
        if since and t is not None and t < since:
            continue
        if d.get("isApiErrorMessage"):
            last_err = d.get("apiErrorStatus")
            m0 = d.get("message") if isinstance(d.get("message"), dict) else {}
            parts = m0.get("content") if isinstance(m0.get("content"), list) else []
            last_err_text = " ".join([str(d.get("error") or "")] + [str(c.get("text") or "") for c in parts
                                                                      if isinstance(c, dict)]).strip()
            continue
        m = d.get("message") if isinstance(d.get("message"), dict) else {}
        model = str(m.get("model") or "")
        u = m.get("usage") if isinstance(m.get("usage"), dict) else None
        if not u or not model or model == "<synthetic>":
            continue
        rid = d.get("requestId") or d.get("uuid")
        if rid in seen:          # multiple content blocks of the same request each write a line with the same usage
            continue
        seen.add(rid)
        last_err, last_err_text = None, ""
        turns += 1
        row = models.setdefault(model, {"input": 0, "output": 0, "cache_read": 0, "cache_creation": 0, "turns": 0})
        row["input"] += int(u.get("input_tokens") or 0)
        row["output"] += int(u.get("output_tokens") or 0)
        row["cache_read"] += int(u.get("cache_read_input_tokens") or 0)
        row["cache_creation"] += int(u.get("cache_creation_input_tokens") or 0)
        row["turns"] += 1
    total = {k: sum(r[k] for r in models.values()) for k in ("input", "output", "cache_read", "cache_creation")}
    return {"models": models, "tokens": total, "turns": turns, "api_error_status": last_err,
            "api_error_text": last_err_text}


def _read_lines(path: str) -> List[str]:
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            if size > TRANSCRIPT_MAX_BYTES:
                fh.seek(size - TRANSCRIPT_MAX_BYTES)
                fh.readline()
            return fh.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []


def transcript_files(transcript_path: str, session_id: str) -> List[str]:
    """Main transcript + subagent transcripts in the same-named sidecar (`<sid>/subagents/*.jsonl`: subagents use the same process and the same key)."""
    out = [transcript_path] if transcript_path else []
    if transcript_path and session_id:
        sub = os.path.join(os.path.dirname(transcript_path), session_id, "subagents")
        try:
            out += sorted(os.path.join(sub, f) for f in os.listdir(sub) if f.endswith(".jsonl"))
        except OSError:
            pass
    return out


def record_session_end(payload: dict, *, env: Optional[Mapping[str, str]] = None, now: Optional[float] = None,
                       writer=None, path: Optional[str] = None, notify=None) -> Optional[dict]:
    """SessionEnd: this session used the API (`MARK_ENV` in env) → record a `kind=session` row; last entry is a 401 → `mark_key_bad`.
    Not an API session → None (does nothing)."""
    env = os.environ if env is None else env
    episode = str(env.get(MARK_ENV) or "").strip()
    if not episode:
        return None
    now = time.time() if now is None else now
    sid = str(payload.get("session_id") or "")
    try:
        since = float(env.get(SINCE_ENV) or 0)
    except ValueError:
        since = 0.0
    files = transcript_files(str(payload.get("transcript_path") or ""), sid)
    lines: List[str] = []
    for f in files:
        lines += _read_lines(f)
    u = usage_of_lines(lines, since)
    # "Is the last entry an API error" looks only at the main transcript (subagent transcripts are appended after it and would mask the main session's final 401).
    main = usage_of_lines(_read_lines(files[0]), since) if files else {"api_error_status": None, "api_error_text": ""}
    u["api_error_status"], u["api_error_text"] = main["api_error_status"], main["api_error_text"]
    doc = {"kind": "session", "at": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"),
           "host": _machine(), "site": str(env.get(SITE_ENV) or "?"), "episode": episode, "account": KEY_ACCOUNT,
           "key_sha": str(env.get(KEYSHA_ENV) or ""),
           "session_id": sid, "cwd": str(payload.get("cwd") or ""), "end_reason": str(payload.get("reason") or ""),
           "since": datetime.fromtimestamp(since, timezone.utc).isoformat(timespec="seconds") if since else None,
           "models": u["models"], "tokens": u["tokens"], "turns": u["turns"],
           "api_error_status": u["api_error_status"], "api_error_text": u["api_error_text"][:300], "cost_usd": None,
           "cost_note": "SessionEnd has no cost; the watcher-dispatched runs have separate kind=cost rows"}
    ledger_append(doc, "session-%s-%d" % (sid or "nosid", int(since)), writer=writer)
    if u["api_error_status"] == 401:
        mark_key_bad(str(env.get(KEYSHA_ENV) or ""), "last entry of session %s is a 401" % sid, env=env, now=now, path=path,
                     notify=notify)
    elif is_api_account_limit(u["api_error_text"], status=u["api_error_status"]):
        mark_api_limit(u["api_error_text"] or ("api_error_status=%s" % u["api_error_status"]),
                       key_sha=str(env.get(KEYSHA_ENV) or ""), env=env, now=now, path=path, notify=notify)
    elif u["turns"] and u["api_error_status"] is None:
        # An API session actually succeeded = the account-side limit has been lifted (top-up / limit raise / expiry)
        st = read(path or state_path(env))
        rec = st.get("api_limit") if isinstance(st.get("api_limit"), dict) else None
        if rec and (not rec.get("key_sha") or rec.get("key_sha") == str(env.get(KEYSHA_ENV) or "")):
            clear_api_limit(env=env, path=path)
    return doc


def cost_of(stdout_text: str) -> Optional[dict]:
    """`claude -p --output-format json` (or the last result of stream-json) → `{session_id, cost_usd, models}`; absent → None."""
    text = (stdout_text or "").strip()
    cands = [text] + [ln for ln in reversed(text.splitlines()) if ln.strip().startswith("{")]
    for c in cands:
        i = c.find("{")
        if i < 0:
            continue
        try:
            d = json.loads(c[i:c.rfind("}") + 1])
        except ValueError:
            continue
        if isinstance(d, dict) and "total_cost_usd" in d:
            mu = d.get("modelUsage") if isinstance(d.get("modelUsage"), dict) else {}
            return {"session_id": str(d.get("session_id") or ""), "cost_usd": float(d.get("total_cost_usd") or 0.0),
                    "models": {m: {k: v.get(k) for k in ("inputTokens", "outputTokens", "cacheReadInputTokens",
                                                         "cacheCreationInputTokens", "costUSD")}
                               for m, v in mu.items() if isinstance(v, dict)}}
    return None


def note_cost(stdout_text: str, env: Mapping[str, str], *, now: Optional[float] = None, writer=None) -> Optional[dict]:
    """Called by call sites that have the JSON result after a run: this turn used the API (`MARK_ENV` in `env`) → record a `kind=cost` row (accounting only)."""
    episode = str((env or {}).get(MARK_ENV) or "").strip()
    if not episode:
        return None
    c = cost_of(stdout_text)
    if c is None:
        return None
    now = time.time() if now is None else now
    doc = {"kind": "cost", "at": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"),
           "host": _machine(), "site": str(env.get(SITE_ENV) or "?"), "episode": episode, "account": KEY_ACCOUNT,
           **c}
    ledger_append(doc, "cost-%s-%s" % (c["session_id"] or "nosid", str(env.get(SINCE_ENV) or "0")), writer=writer)
    return doc


# ───────────────────────── Read-only status ─────────────────────────
def status(*, env=None, now: Optional[float] = None, home: Optional[str] = None, path: Optional[str] = None) -> dict:
    """This tier's status on this host (read-only: no NAS, no probing)."""
    env = os.environ if env is None else env
    now = time.time() if now is None else now
    st = read(path or state_path(env))
    try:
        accounts = _accounts(home)
    except Exception:  # noqa: BLE001
        accounts = []
    ep = st.get("episode") if isinstance(st.get("episode"), dict) else {}
    want = all_marked(st, accounts)
    return {"switch": off_reason(env) or "on", "accounts": accounts, "marks": _sub(st, "marks"),
            "mode": ON_API if (want and not off_reason(env)) else ON_SUBSCRIPTION,
            "eta": eta(st, accounts), "eta_local": fmt_local(eta(st, accounts)) if want else "",
            "due": due(st, accounts, now), "episode": ep, "dm": _sub(st, "dm"),
            "api_limit": st.get("api_limit") if isinstance(st.get("api_limit"), dict) else {},
            "key_bad_sha": _sub(st, "key").get("bad_sha") or "", "state_path": path or state_path(env)}
