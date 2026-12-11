# -*- coding: utf-8 -*-
"""codexquota -- single source of truth for "**can this Codex account take work right now**" and
"**what kind of failure was this**" across the three Codex accounts (package 29).

Design doc: `docs/design/model-call.md` (unified model call). The only callers are `lib/modelcall.py` (and the
reviewer entry point `review_entry`, which reads quota as a liveness probe). Do not judge quota at the call site
or copy the failure word list there.

## Two halves
1. **Zero-token read of the real quota**: the stdio JSON-RPC `account/rateLimits/read` of `codex app-server`
   (verified on all three accounts 2026-10-12; returns `usedPercent` / `resetsAt` for the primary (5h) and
   secondary (weekly) windows, plus `rateLimitReachedType` and `ordinaryUsageAllowed`).
   Transport reuses `accounts.codexrefresh.app_server_calls`. The verdict has three states (never collapse to a bool):
     · `available` -- percentages were actually read, all below the reserve line, no "limit reached" flag;
     · `exhausted` -- there is **positive evidence**: any window >= the reserve line (95% by design) /
       non-empty `rateLimitReachedType` / `ordinaryUsageAllowed=false` / `spendControlReached`;
     · `unknown` -- could not read / no percentage. Treated neither as 0 (= full) nor as 100 (= empty): it is
       still tried, ranked after the available ones.
   Snapshots use a short-TTL cache + flock dedup (of several concurrent legs only one actually starts
   app-server; the rest wait for it to finish writing and read the cache).
2. **Failure classification** (`classify_failure`): quota / auth / timeout / invalid_output / error / cancel /
   denied -- modelcall acts per class (switch account / fall back to Opus / stop); the criteria live only here.
   The single source of truth for the "account out of quota" word list is still
   `src/model_accounts/codex_quota_markers.json`; the three copies that reviewer / doctor / crossfamily each kept
   have been removed (before 2026-10-12 the reviewer copy treated `context length` as rate limiting -> an
   over-long context got a 10-minute cooldown, although it was not a quota problem).
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import signal
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# ══════════════════════════ Failure classification (pure functions) ══════════════════════════

#: Single-source-of-truth file for the "account out of quota / rate limited" word list.
QUOTA_MARKERS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "codex_quota_markers.json")
with open(QUOTA_MARKERS_FILE, encoding="utf-8") as _fh:
    QUOTA_MARKERS: Tuple[str, ...] = tuple(str(m) for m in json.load(_fh)["markers"])
del _fh

#: How codex says "this account's credentials no longer work" (codex-rs login error codes + measured 401 text).
#: A hit = mark unavailable, switch account, and send this account down "refresher force-refreshes immediately ->
#: re-authorize if refresh fails" (`model_accounts.codexrejected`).
#: Word-list single source of truth = `src/model_accounts/codex_auth_markers.json` (measured verbatim text in its `_doc`).
AUTH_MARKERS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "codex_auth_markers.json")
with open(AUTH_MARKERS_FILE, encoding="utf-8") as _fh:
    AUTH_MARKERS: Tuple[str, ...] = tuple(str(m).lower() for m in json.load(_fh)["markers"])
del _fh

FAIL_QUOTA = "quota"                    # account out of quota / rate limited -> cool down until resetsAt, try the next account
FAIL_AUTH = "auth"                      # credentials broken -> mark unavailable, try the next account
FAIL_TIMEOUT = "timeout"                # timeout -> fall back to Opus directly (another account would run the same slow task)
FAIL_INVALID_OUTPUT = "invalid_output"  # finished but output invalid (no JSON / schema fails) -> fall back to Opus directly
FAIL_ERROR = "error"                    # any other failure -> fall back to Opus directly
FAIL_CANCEL = "cancel"                  # cancelled by the caller (SIGINT / SIGTERM) -> stop, no fallback
FAIL_DENIED = "denied"                  # hard permission denial (e.g. read-only shape self-check failed) -> stop, no fallback (a fallback would bypass the denial)
FAIL_KINDS = (FAIL_QUOTA, FAIL_AUTH, FAIL_TIMEOUT, FAIL_INVALID_OUTPUT, FAIL_ERROR, FAIL_CANCEL, FAIL_DENIED)
#: The two classes where switching accounts helps (the rest either fall back to Opus or stop).
SWITCH_KINDS = (FAIL_QUOTA, FAIL_AUTH)
#: The two classes that stop with no fallback.
STOP_KINDS = (FAIL_CANCEL, FAIL_DENIED)
#: Exit codes of a signal cancel (negative = signal as seen by Popen; 128+N = as relayed by a shell).
_CANCEL_RCS = (-int(signal.SIGINT), -int(signal.SIGTERM), 128 + int(signal.SIGINT), 128 + int(signal.SIGTERM))


def is_quota_text(text: Optional[str]) -> bool:
    """Is this **failed** output "this Codex account is out of quota / rate limited"? **Only the word list counts**
    (`codex_quota_markers.json`). Only ask this of **failed** output -- a successful output mentioning rate limits is
    not a signal.

    Note: before 2026-10-26 this also ORed in `accounts.ratelimit.should_failover` (the regex for the claude
      family's banners + a bare `429`), which the Node supervisor of the time (removed in v0.6.1) lacked => the same
      text was judged quota by Python and auth-rejected by Node. The shapes from that leg that codex really prints
      (`unexpected status 429 Too Many Requests` / `rate_limit` / `ratelimit`) were moved into the word list;
      codex never prints claude's `session|weekly|message limit` banners. Do not add the regex leg back -- to
      recognize new text, edit the word list.
      Locked by `tests/test_codex_auth_rejected.py::test_quota_is_judged_before_auth_on_the_hand_written_corpus`."""
    if not text:
        return False
    low = text.lower()
    return any(m.lower() in low for m in QUOTA_MARKERS)


def is_auth_text(text: Optional[str]) -> bool:
    if not text:
        return False
    low = text.lower()
    return any(m in low for m in AUTH_MARKERS)


def classify_failure(text: Optional[str], *, returncode: Optional[int] = None, timed_out: bool = False,
                     cancelled: bool = False, auth_text: Optional[str] = None) -> str:
    """One **failed** codex call -> one of `FAIL_*`. Pure function.

    The order matters: cancel > timeout > quota > auth > other. Quota comes before auth: rate-limit text often
    contains `exceeded your` / `429`, while 401 text never contains quota words; the reverse order would mark an
    "out of quota" account as "credentials broken" and disable it.
    `context length` / `maximum context` is not quota (another account is just as over-long) -> error.

    `auth_text`: the auth leg looks **only at this** (a caller that started codex passes this run's **failure
    events**: turn.failed / error / failed items, which `codexauto.failure_kind` takes from
    `CodexResult.failure_events`). Do not judge auth on the whole stderr / stdout: it contains MCP server logs,
    tool output and agent prose, and the broad word list (unauthorized / 403 forbidden) would flag it as rejected
    on any touch => a healthy account gets force-refreshed, and a second hit within 6 hours marks it dead.
    None = callers with only one text (word-list / ordering unit tests); auth then also looks at `text`."""
    if cancelled or (returncode is not None and returncode in _CANCEL_RCS):
        return FAIL_CANCEL
    low = (text or "").lower()
    if timed_out or returncode == 124 or "timed out after" in low:
        return FAIL_TIMEOUT
    if is_quota_text(text):
        return FAIL_QUOTA
    if is_auth_text(text if auth_text is None else auth_text):
        return FAIL_AUTH
    return FAIL_ERROR


# ══════════════════════════ Quota snapshot (pure functions) ══════════════════════════

STATE_AVAILABLE = "available"
STATE_EXHAUSTED = "exhausted"
STATE_UNKNOWN = "unknown"
STATES = (STATE_AVAILABLE, STATE_EXHAUSTED, STATE_UNKNOWN)

#: Quota reserve line (set 2026-10-12): any window's usage >= this = treated as insufficient, no more large tasks for
#: this account. Overridable via env.
RESERVE_PCT_ENV = "CODEX_QUOTA_RESERVE_PCT"
DEFAULT_RESERVE_PCT = 95.0
#: Snapshot cache seconds (short: quota changes fast; concurrent dedup relies on it + the lock). Overridable via env.
SNAPSHOT_TTL_ENV = "CODEX_QUOTA_SNAPSHOT_TTL"
DEFAULT_SNAPSHOT_TTL = 120
#: Max seconds to read one account's quota (measured ~1s per read; fails to start / hangs -> unknown, never blocks dispatch).
READ_TIMEOUT_S = 25
#: Cap on a cooldown until resetsAt (so a nonsense resetsAt cannot sideline an account forever).
MAX_COOLDOWN_S = 8 * 24 * 3600
#: Wait a bit past resetsAt (the server-side window switch is not instantaneous).
RESET_BUFFER_S = 60


def reserve_pct(env: Optional[Mapping[str, str]] = None) -> float:
    raw = str((os.environ if env is None else env).get(RESERVE_PCT_ENV, "") or "").strip()
    if not raw:
        return DEFAULT_RESERVE_PCT
    try:
        v = float(raw)
    except ValueError:
        raise ValueError(f"{RESERVE_PCT_ENV}={raw!r} is not a number; not falling back to the default -- a mistyped reserve line must be visible")
    if not 0 < v <= 100:
        raise ValueError(f"{RESERVE_PCT_ENV}={raw!r} must be in (0, 100]")
    return v


def _num(v) -> Optional[float]:
    if isinstance(v, bool) or v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def parse_rate_limits(result) -> Optional[dict]:
    """`account/rateLimits/read` result -> normalized shape; not that shape -> None. Pure function.

    ```
    {"ordinary_allowed": bool|None, "reached": str|None, "spend_reached": bool|None,
     "windows": [{"limit_id", "name": "primary|secondary", "used_pct": float|None,
                  "resets_at": float|None, "window_mins": int|None}]}
    ```
    Both `rateLimits` (the default group) and every group in `rateLimitsByLimitId` are collected (deduped by
    limit_id) -- any group at its limit counts as at the limit."""
    if not isinstance(result, dict):
        return None
    groups: List[dict] = []
    if isinstance(result.get("rateLimits"), dict):
        groups.append(result["rateLimits"])
    by_id = result.get("rateLimitsByLimitId")
    if isinstance(by_id, dict):
        groups.extend(g for g in by_id.values() if isinstance(g, dict))
    if not groups:
        return None
    seen, windows, reached, spend = set(), [], None, None
    for g in groups:
        lid = str(g.get("limitId") or "")
        if lid in seen:
            continue
        seen.add(lid)
        if g.get("rateLimitReachedType"):
            reached = str(g.get("rateLimitReachedType"))
        if g.get("spendControlReached") is True:
            spend = True
        elif spend is None and g.get("spendControlReached") is False:
            spend = False
        for name in ("primary", "secondary"):
            w = g.get(name)
            if not isinstance(w, dict):
                continue
            mins = _num(w.get("windowDurationMins"))
            windows.append({"limit_id": lid, "name": name, "used_pct": _num(w.get("usedPercent")),
                            "resets_at": _num(w.get("resetsAt")),
                            "window_mins": int(mins) if mins is not None else None})
    allowed = result.get("ordinaryUsageAllowed")
    return {"ordinary_allowed": allowed if isinstance(allowed, bool) else None, "reached": reached,
            "spend_reached": spend, "windows": windows}


def classify_snapshot(parsed: Optional[dict], *, reserve: float = DEFAULT_RESERVE_PCT,
                      now: Optional[float] = None) -> dict:
    """Normalized quota -> `{"state", "reason", "max_used_pct", "headroom", "resets_at"}`. Pure function.

    `resets_at`: when exhausted = the **latest** reset among the windows at their limit (all of them must reset
    before the account is really usable); when available = the earliest one (if a rate limit is actually hit, cool
    down until then and re-read the snapshot). Unreadable = None."""
    now = time.time() if now is None else now
    if not parsed:
        return {"state": STATE_UNKNOWN, "reason": "quota not read", "max_used_pct": None, "headroom": None,
                "resets_at": None}
    wins = [w for w in parsed.get("windows") or [] if w.get("used_pct") is not None]
    # A window past its reset time reports the previous window's usage -- not evidence (as 0 it would call a full
    # account empty; as-is it would call an empty account full).
    live = [w for w in wins if w.get("resets_at") is None or w["resets_at"] > now]
    futures = [w["resets_at"] for w in parsed.get("windows") or [] if w.get("resets_at") and w["resets_at"] > now]
    max_used = max((w["used_pct"] for w in live), default=None)
    over = [w for w in live if w["used_pct"] >= reserve]
    flags = []
    if parsed.get("ordinary_allowed") is False:
        flags.append("ordinaryUsageAllowed=false")
    if parsed.get("reached"):
        flags.append("rateLimitReachedType=%s" % parsed["reached"])
    if parsed.get("spend_reached") is True:
        flags.append("spendControlReached")
    if over or flags:
        parts = ["%s %s%% ≥ %g%%" % (w["name"], _fmt_pct(w["used_pct"]), reserve) for w in over] + flags
        resets = [w["resets_at"] for w in over if w.get("resets_at") and w["resets_at"] > now] or futures
        return {"state": STATE_EXHAUSTED, "reason": "out of quota: " + "; ".join(parts), "max_used_pct": max_used,
                "headroom": (100.0 - max_used) if max_used is not None else None,
                "resets_at": max(resets) if resets else None}
    if max_used is None:
        return {"state": STATE_UNKNOWN, "reason": "quota returned but no usable usage percentage", "max_used_pct": None,
                "headroom": None, "resets_at": min(futures) if futures else None}
    desc = ",".join("%s %s%%" % (w["name"], _fmt_pct(w["used_pct"])) for w in live)
    return {"state": STATE_AVAILABLE, "reason": "available (%s)" % desc, "max_used_pct": max_used,
            "headroom": 100.0 - max_used, "resets_at": min(futures) if futures else None}


def _fmt_pct(v: float) -> str:
    return ("%d" % v) if float(v).is_integer() else ("%.1f" % v)


def rank(accounts: Sequence[Tuple[str, bool]], rows: Mapping[str, dict], *,
         limited_until: Mapping[str, float], now: Optional[float] = None) -> Tuple[List[str], Dict[str, str]]:
    """Dispatch order. Pure function. `accounts` = `[(name, logged_in?)]` (config order); `rows` = per-account
    snapshots (`classify_snapshot` shape); `limited_until` = per-account cooldown expiry (codex_auto's health
    ledger; only present after a real rate-limit hit / broken credentials).

    -> `(accounts to try in order, {skipped account: reason})`. Order = available by headroom, most first ->
    unknown in config order. Skipped: not logged in / cooling down / exhausted. unknown is not skipped (not
    treated as 0) and not ranked before available (not treated as 100)."""
    now = time.time() if now is None else now
    avail, unknown, skipped = [], [], {}
    for idx, (name, logged_in) in enumerate(accounts):
        if not logged_in:
            skipped[name] = "no usable credentials (not logged in / the NAS-managed copy has expired)"
            continue
        until = float(limited_until.get(name) or 0)
        if until > now:
            skipped[name] = "cooling down until %s" % time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(until))
            continue
        row = rows.get(name) or {}
        state = row.get("state") or STATE_UNKNOWN
        if state == STATE_EXHAUSTED:
            skipped[name] = row.get("reason") or "out of quota"
        elif state == STATE_AVAILABLE and row.get("headroom") is not None:
            avail.append((-float(row["headroom"]), idx, name))
        else:
            unknown.append((idx, name))
    return [n for _h, _i, n in sorted(avail)] + [n for _i, n in sorted(unknown)], skipped


def cooldown_until(row: Optional[Mapping], *, now: float, default_s: float) -> float:
    """This account hit a rate limit; how long to cool it down: if the snapshot has a future resetsAt, until then
    (+ buffer, capped at `MAX_COOLDOWN_S`), otherwise `now + default_s` (codex_auto's
    `CODEX_AUTO_COOLDOWN_SECONDS`). Pure function."""
    ra = _num((row or {}).get("resets_at"))
    if ra is not None and ra > now:
        return min(ra + RESET_BUFFER_S, now + MAX_COOLDOWN_S)
    return now + float(default_s)


# ══════════════════════════ Quota read + snapshot cache (IO) ══════════════════════════

def read_account(home: str, *, timeout: float = READ_TIMEOUT_S, caller=None) -> dict:
    """Zero-token read of one account's quota -> `{"ok", "result"|None, "error"}`. Never raises."""
    from model_accounts import codexrefresh as R  # noqa: PLC0415
    call = caller or R.app_server_calls
    try:
        rpcs, _tail = call(home, [("account/rateLimits/read", {})], timeout=timeout,
                           client_name="harness_codex_quota", client_title="dev-harness codex quota")
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "result": None, "error": "quota read raised %s: %s" % (type(e).__name__, e)}
    rpc = rpcs[0] if rpcs else {"error": "no response"}
    if "error" in rpc:
        return {"ok": False, "result": None, "error": str(rpc["error"])[:500]}
    return {"ok": True, "result": rpc.get("result"), "error": ""}


def snapshot_ttl(env: Optional[Mapping[str, str]] = None) -> int:
    raw = str((os.environ if env is None else env).get(SNAPSHOT_TTL_ENV, "") or "").strip()
    try:
        return max(0, int(raw)) if raw else DEFAULT_SNAPSHOT_TTL
    except ValueError:
        return DEFAULT_SNAPSHOT_TTL


def _snapshot_path(root: Optional[str]) -> str:
    from model_accounts import codexauto  # noqa: PLC0415 -- single source of truth for the state dir (`~/.codex_auto`, env `CODEX_AUTO_STATE_DIR`)
    return os.path.join(root or codexauto.state_dir(), "quota-snapshot.json")


@contextlib.contextmanager
def _locked(path: str):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fh = open(path + ".lock", "a+", encoding="utf-8")  # atomicio: ok(advisory lock inode; never parsed)
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


def _load(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            obj = json.load(f)
    except (OSError, ValueError, UnicodeError):
        return {}
    rows = obj.get("accounts") if isinstance(obj, dict) else None
    return rows if isinstance(rows, dict) else {}


def snapshot(accounts: Iterable[Tuple[str, str]], *, ttl: Optional[int] = None, now: Optional[float] = None,
             root: Optional[str] = None, reader: Optional[Callable[[str], dict]] = None,
             reserve: Optional[float] = None) -> Dict[str, dict]:
    """Current quota snapshot per account -> `{name: row}`. `accounts` = `[(name, CODEX_HOME)]`.

    row = the `classify_snapshot` fields + `{"account", "home", "read_at", "cached", "error", "parsed"}`.
    Cache: `<codex_auto state dir>/quota-snapshot.json`; same account, same home and `read_at` within the TTL is
    reused -- what is cached is the **raw quota as read** (`parsed`); the verdict is recomputed every time against
    the **current** reserve line and time (do not cache verdicts: after a reserve-line change / a window reset the
    old verdict is wrong; hit for real on 2026-10-12: an exhausted verdict computed at a 25% reserve was copied by
    the next call at 95%). The whole thing runs under flock => of concurrent callers only the first actually reads;
    the rest wait for it to finish writing and take the cache (dedup).
    An account whose read failed is written as unknown, not exhausted (unreadable != out of quota)."""
    accounts = list(accounts)
    now = time.time() if now is None else now
    ttl = snapshot_ttl() if ttl is None else ttl
    reserve = reserve_pct() if reserve is None else reserve
    read = reader or (lambda home: read_account(home))
    path = _snapshot_path(root)
    with _locked(path):
        cache = _load(path)
        out: Dict[str, dict] = {}
        stale = []
        for name, home in accounts:
            row = cache.get(name)
            if (isinstance(row, dict) and row.get("home") == home and ttl > 0
                    and 0 <= now - float(row.get("read_at") or 0) < ttl):
                out[name] = _row(name, home, row.get("parsed"), ok=not row.get("error"), error=row.get("error") or "",
                                 read_at=float(row["read_at"]), reserve=reserve, now=now, cached=True)
            else:
                stale.append((name, home))
        if stale:
            with ThreadPoolExecutor(max_workers=len(stale)) as ex:
                got = list(ex.map(lambda nh: (nh, read(nh[1])), stale))
            for (name, home), r in got:
                parsed = parse_rate_limits(r.get("result")) if r.get("ok") else None
                row = _row(name, home, parsed, ok=bool(r.get("ok")), error=r.get("error") or "", read_at=now,
                           reserve=reserve, now=now, cached=False)
                out[name] = row
                cache[name] = {"home": home, "read_at": now, "parsed": parsed, "error": row["error"]}
            from model_accounts._internal import atomicio  # noqa: PLC0415
            atomicio.write_json_atomic(path, {"version": 1, "accounts": cache}, indent=1, mode=0o600)
    if stale:
        _ledger_readings([(name, cache[name]) for name, _home in stale if name in cache], now)
    return out


def _ledger_readings(rows, now: float) -> None:
    """Shadow-write the accounts **actually read** this time (cache hits excluded) into the NAS ledger
    `quota_reading` (`ledgermirror.codex_quota`). Never raises."""
    try:
        from model_accounts import ledger as _L  # noqa: PLC0415
        from model_accounts import ledgermirror as _M  # noqa: PLC0415
        _L.shadow(lambda: [r for name, c in rows
                           for r in _M.codex_quota(name, c.get("parsed"), ok=not c.get("error"),
                                                   error=str(c.get("error") or ""), read_at=now,
                                                   caller="codexquota.snapshot")])
    except Exception:  # noqa: BLE001
        pass


def _row(name: str, home: str, parsed, *, ok: bool, error: str, read_at: float, reserve: float, now: float,
         cached: bool) -> dict:
    verdict = classify_snapshot(parsed if ok else None, reserve=reserve, now=now)
    if not ok:
        verdict["reason"] = "quota unreadable: %s" % (error or "?")
    return dict(verdict, account=name, home=home, read_at=read_at, cached=cached, error=error if not ok else "",
                parsed=parsed)


def summary(rows: Mapping[str, dict]) -> Dict[str, dict]:
    """The quota snapshot recorded in receipts / the ledger (drops host-local paths like home; keeps only criteria and numbers). Pure function."""
    keep = ("state", "reason", "max_used_pct", "headroom", "resets_at", "read_at", "cached")
    return {n: {k: r.get(k) for k in keep} for n, r in rows.items()}
