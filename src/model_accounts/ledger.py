# -*- coding: utf-8 -*-
"""model_accounts.ledger -- **shadow-write** entry point for the NAS ledger: every observation first lands in a local outbox, then `ledger flush` writes it into the NAS PostgreSQL.

Spec: `docs/design/ledger.md` (step 2 of the account-pool migration; dev-harness design `docs/design/model-accounts.md` §3 / §9.2).

## What this step does and does not do
- **Does**: at the same moment the pool records "who is unusable until when / who recovered / how much quota was read / how much was spent / which alert fired"
  in the local state file, the same fact is also written as a ledger record (`limit` / `clear` / `quota` / `usage` / `event`) and appended to the local `outbox.jsonl`.
  The local state file is **read and written as before** and decisions still read only local state -- the ledger is **write-only** in this step (shadow period).
- **Does not**: make decisions from the ledger (flipped after a week of reconciliation, `docs/design/ledger.md` §6), cross-machine locks, DB connections on the hot path.

## Load-bearing rules
1. **Zero cost and zero behavior change on the hot path**: recording never raises, never connects to the DB, never waits on a lock longer than `LOCK_TIMEOUT_S`; if it cannot persist it says so once on stderr
   (`_warn_once`), and it never changes any return value / exit code of the caller. The rule "what does this observation mean" lives in `ledgermirror` (pure functions).
2. **The observation time travels with the record** (`at`): a flush hours late does not affect merging -- on the NAS side "take the later until" and "clear only on newer positive evidence"
   both compare observation times (the SQL in `ledgerdb`), so the order in which machines flush does not change the result.
3. **No credentials**: a record may only contain account names and the first 8 chars of a credential sha256 (`fp8`); every string value goes through `scrub` before hitting disk (defensive: in case raw text from
   the caller contains something shaped like a key / token).
4. **Closed vocabularies**: states (`STATES`), until sources (`UNTIL_SOURCES`), quota sources (`QUOTA_SOURCES`) and positive evidence (`EVIDENCE`)
   are explicit constants; record constructors raise `ValueError` on values outside the vocabulary (a programming error, red in tests; in production caught by `shadow` and reported once on stderr).
"""
from __future__ import annotations

import json
import math
import os
import re
import secrets
import sys
import time
from typing import Callable, Dict, Iterable, List, Optional

#: Ledger schema name and the schema version this release writes (additive only; still writes when it reads a higher version, design §9.3).
SCHEMA = "model_accounts"
#: 1 = step 2 (limit_obs / limit_state / quota_reading / usage / event); 2 = step 3 adds the `credit` / `collector` tables
#: (additive only: a v1 database still accepts the five v1 record kinds, `KIND_MIN_VERSION`).
SCHEMA_VERSION = 2
#: Override for the local outbox directory (tests / sandbox); default = `state/model-accounts-ledger/` under the host root (the probe sandbox rewrites it via the `ledger_path` slot).
ENV_DIR = "MODEL_ACCOUNTS_LEDGER_DIR"
DIR_NAME = "model-accounts-ledger"
OUTBOX = "outbox.jsonl"
#: The batch flush is currently sending (deleted on success; kept on failure and sent first next time).
INFLIGHT = "inflight.jsonl"
#: Records the DB explicitly rejected (SQL error, not unreachable): moved here and reported by `ledger status`; never retried forever, never silently dropped.
REJECTED = "rejected.jsonl"
#: Unparseable lines (truncated / not a ledger record) are moved here from rejected by `ledger flush --requeue-rejected` for the record (no longer counted as "rejected" in status).
UNREADABLE = "unreadable.jsonl"
LAST_FLUSH = "last-flush.json"
#: Records the DB schema is too old to accept (step 3: credit / collector while the DB is still v1) are parked here while the rest is sent; after the DB is upgraded, the next flush moves them back into the outbox.
HELD = "held.jsonl"
LOCK = "lock"
#: Marker for "the outbox is full and some observations were not recorded" (empty file; deleted when flush moves the outbox away).
FULL_MARK = "full"
#: Outbox cap: beyond it nothing more is appended (`ledger status` reports "full"). One record is roughly 300-600 bytes => over ten thousand observations,
#: versus a few dozen on a normal day; hitting this means flush has failed for days and someone should look (iron rule 7). Never grows unbounded.
OUTBOX_MAX_BYTES = 8 * 1024 * 1024
#: Max seconds to wait for the lock on the hot path; timeout = this record is skipped (said once on stderr), never slows process startup.
LOCK_TIMEOUT_S = 2.0
#: Cap on the raw-text summary (design §3.2 (2): "one line of raw text, <= 200 chars").
NOTE_MAX = 200
RECORD_VERSION = 1

KINDS = ("limit", "clear", "quota", "usage", "event", "credit", "collector")
#: Minimum DB schema version needed to accept each record kind (flush decides by it: DB too old and the batch has a newer kind -> keep the whole batch and report "run db init first").
KIND_MIN_VERSION = {"limit": 1, "clear": 1, "quota": 1, "usage": 1, "event": 1, "credit": 2, "collector": 2}
#: limit_state states (design §3.2 (2): rate limited / probed with no quota / auth lost / paid-account cap / invalid key / not logged in).
ST_RATE_LIMITED = "rate_limited"
ST_EXHAUSTED = "quota_exhausted"
ST_AUTH_FAILED = "auth_failed"
ST_ACCOUNT_LIMIT = "account_limit"
ST_KEY_INVALID = "key_invalid"
ST_NOT_LOGGED_IN = "not_logged_in"
STATES = (ST_RATE_LIMITED, ST_EXHAUSTED, ST_AUTH_FAILED, ST_ACCOUNT_LIMIT, ST_KEY_INVALID, ST_NOT_LOGGED_IN)
#: Where "until" comes from: server quota headers / rate-limit banner or transcript / reset time recorded by the API leg (from a banner or quota headers) /
#: recovery date in the raw API error / our own recheck time (not server-provided) / fixed local cooldown / reset time collected by `migrate-local`
#: from pod state (that ledger did not record whether a banner or headers gave it). No until = `""`.
UNTIL_SOURCES = ("header", "banner", "apileg", "regain", "recheck", "cooldown", "migrated", "")
#: Quota reading sources (numbering from design §13.2): C2 = Claude quota-header probe; C3 = `rate_limit_event` in automation stream-json;
#: C4 = interactive session statusline; C5 = `resetsAt` in a rate-limit transcript; X1 = codex app-server zero-token read; X2 = `rate_limits` in codex
#: rollouts; A1 = `agy -p /usage`. Primary vs fallback is defined in `quotaboard.PRIMARY_SOURCES` (do not classify again here).
QUOTA_SOURCES = ("C2", "C3", "C4", "C5", "X1", "X2", "A1")
#: Positive evidence (the only thing that clears a limit): probe shows the server allows / a real reply came back on this account / local recheck removed the flag / directory reads as logged in.
EVIDENCE = ("probe", "reply", "recheck", "catalog")
#: Scope: the whole account / one machine (agy login state is per machine) / one model family (design §3.2 (2) `family:fable`) /
#: one key (`key:<first 8 of sha>`: a bad key blocks only that key, recorded separately from the account cap; clearing one does not clear the other).
SCOPE_ALL = "all"
_SCOPE_RE = re.compile(r"^(all|host:[^\s]{1,64}|family:[a-z0-9_]{1,32}|key:[0-9a-f]{8})$")
_ACCOUNT_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}:[A-Za-z0-9_.@-]{1,64}$")
_WINDOW_RE = re.compile(r"^[A-Za-z0-9_@:.-]{1,64}$")

#: agy account id: all four machines are logged into the same Google account (decision 2026-11-30) => one quota, one limit state; agy cannot report who is logged in,
#: so the account id is fixed to this one (split by account if a second account is ever logged in).
AGY_ACCOUNT = "agy:google"


def claude_id(name: str) -> str:
    return "claude:" + str(name)


def codex_id(name: str) -> str:
    return "codex:" + str(name)


def claude_api_id(name: str) -> str:
    """Account id for the Claude API-key leg (the account that key belongs to; dev-harness currently only has `claude`)."""
    return "claude-api:" + str(name)


# ───────────────────────── credit (design §2.5 / §3.2 (7) / §13.5) ─────────────────────────
#: What a credit is: granted / purchased / postpaid (real money) / codex reset voucher / codex workspace credits / agy AI credits.
CREDIT_KINDS = ("gift", "purchased", "postpaid", "reset_voucher", "workspace_credits", "ai_credits")
#: Where this one was read from: entered manually by the owner / billing page (ego) / codex app-server / agy CLI / the pool itself (voucher redemption).
CREDIT_SOURCES = ("manual", "billing_page", "app_server", "agy_cli", "pool")
#: Its current status: usable / used (voucher redeemed) / void / cleared by the owner (used up / no longer counted).
CREDIT_STATUSES = ("active", "used", "expired", "cleared")
_LOT_RE = re.compile(r"^[A-Za-z0-9_.:@-]{1,96}$")


def credit_rec(account: str, *, lot: str, kind: str, source: str, at: float, caller: str,
               status: str = "active", amount: Optional[float] = None, balance: Optional[float] = None,
               currency: str = "USD", starts_at: Optional[float] = None, expires_at: Optional[float] = None,
               cycle_day: Optional[int] = None, note: str = "", detail: Optional[dict] = None) -> dict:
    """One report of a credit (`at` = when it was read / entered; the ledger keeps only the report with the latest `at` per credit, regardless of arrival order).
    `cycle_day` = auto-granted once per billing cycle, with the cycle starting on this day of the month (design §2.5 "register as one credit per cycle"); not per-cycle = None."""
    if not isinstance(lot, str) or not _LOT_RE.match(lot):
        raise ValueError("bad credit lot id shape: %r" % (lot,))
    for name, v in (("amount", amount), ("balance", balance)):
        if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v))
                              or float(v) < 0):
            raise ValueError("%s must be a non-negative finite number or None, got %r" % (name, v))
    if cycle_day is not None and (isinstance(cycle_day, bool) or not isinstance(cycle_day, int)
                                  or not 1 <= cycle_day <= 28):
        raise ValueError("cycle_day must be an integer in 1..28 (days 29-31 do not exist in every month), got %r" % (cycle_day,))
    if not re.fullmatch(r"[A-Z]{3}|credits", str(currency or "")):
        raise ValueError("currency must be three uppercase letters (USD) or credits (points such as agy AI credits), got %r" % (currency,))
    return {"kind": "credit", "at": _epoch(at, "at", allow_none=False), "account": _account(account), "lot": lot,
            "credit_kind": _check(kind, CREDIT_KINDS, "credit kind"), "source": _check(source, CREDIT_SOURCES, "credit source"),
            "status": _check(status, CREDIT_STATUSES, "credit status"),
            "amount": None if amount is None else float(amount), "balance": None if balance is None else float(balance),
            "currency": currency, "starts_at": _epoch(starts_at, "starts_at"), "expires_at": _epoch(expires_at, "expires_at"),
            "cycle_day": cycle_day, "note": _note(note), "detail": scrub(detail or {}), "caller": _caller(caller)}


# ───────────────────────── collectors (design §13.5 (8)) ─────────────────────────
_COLLECTOR_RE = re.compile(r"^[a-z0-9_.-]{1,40}:[a-z0-9_.-]{1,40}$")


def collector_rec(name: str, *, at: float, ok: bool, caller: str, error: str = "",
                  detail: Optional[dict] = None) -> dict:
    """One tick of a collector (`<machine>:<what>`, e.g. `server:codex-read`): success or not, raw error (lets HA tell "numbers are stale" from "collector is down")."""
    if not isinstance(name, str) or not _COLLECTOR_RE.match(name):
        raise ValueError("bad collector name shape: %r (expected `<machine>:<what>`)" % (name,))
    if not isinstance(ok, bool):
        raise ValueError("ok must be a bool")
    if not ok and not str(error or "").strip():
        raise ValueError("a failure must include the raw error")
    return {"kind": "collector", "at": _epoch(at, "at", allow_none=False), "name": name, "ok": ok,
            "error": _note(error), "detail": scrub(detail or {}), "caller": _caller(caller)}


# ───────────────────────── redaction (iron rule 9) ─────────────────────────
#: Credential shapes: Anthropic / OpenAI keys, JWTs (codex id_token / access_token), Google keys, Bearer headers;
#: plus **any run of 32+ consecutive alphanumerics/underscores**: raw text in the local state file is tail-truncated before storing (`why` in `apileg` / `agyleg`),
#: and when the cut lands inside `sk-ant-api03-` the remaining key body no longer looks like a key -- long runs are always redacted as credential fragments.
#: Normal long strings in the ledger all contain separators (longest uuid segment 12, uid 24 hex, fingerprint 8), so they never match this.
_SECRET_RE = re.compile(
    r"sk-[A-Za-z0-9_\-]{8,}"
    r"|eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-.]+"
    r"|AIza[0-9A-Za-z_\-]{20,}"
    r"|ya29\.[0-9A-Za-z_\-]{10,}"
    r"|(?i:bearer)\s+[A-Za-z0-9_\-.=]{12,}"
    r"|[A-Za-z0-9_]{32,}")
SCRUBBED = "<redacted>"


def scrub(value):
    """Recursively replace credential shapes in strings with a placeholder (pure function; dict / list keep their shape)."""
    if isinstance(value, str):
        return _SECRET_RE.sub(SCRUBBED, value)
    if isinstance(value, dict):
        return {str(k): scrub(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(v) for v in value]
    return value


def fp8(fingerprint: Optional[str]) -> str:
    """Credential fingerprint -> first 8 chars (the only "which credential" that may appear in the ledger); empty -> `""`. The argument must already be a fingerprint, never the credential itself."""
    s = str(fingerprint or "").strip().lower()
    if s and not re.fullmatch(r"[0-9a-f]{8,64}", s):
        raise ValueError("bad fingerprint shape (expected a hex prefix of a sha256)")
    return s[:8]


def _note(text) -> str:
    """Raw text -> one-line summary: **redact first, then truncate** (the other order lets a key body escape redaction when the cut lands mid-key); keeps the tail (raw errors usually end with the useful part)."""
    return scrub(" ".join(str(text or "").split()))[-NOTE_MAX:]


def _epoch(v, what: str, *, allow_none: bool = True) -> Optional[float]:
    if v is None and allow_none:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)) or float(v) <= 0:
        raise ValueError("%s must be epoch seconds (positive finite number), got %r" % (what, v))
    return float(v)


def _check(value: str, allowed: Iterable[str], what: str) -> str:
    if value not in tuple(allowed):
        raise ValueError("%s %r is not in vocabulary %r" % (what, value, tuple(allowed)))
    return value


def _account(a: str) -> str:
    if not isinstance(a, str) or not _ACCOUNT_RE.match(a):
        raise ValueError("bad account id shape: %r (expected `<family>:<name>`)" % (a,))
    return a


def _scope(s: str) -> str:
    if not isinstance(s, str) or not _SCOPE_RE.match(s):
        raise ValueError("bad scope shape: %r" % (s,))
    return s


def _caller(c: str) -> str:
    c = str(c or "").strip()
    if not c:
        raise ValueError("caller is required (`module.function`)")
    return c[:80]


# ───────────────────────── record constructors (pure functions; bad input raises ValueError) ─────────────────────────
def limit_rec(account: str, *, state: str, at: float, caller: str, until: Optional[float] = None,
              until_source: str = "", scope: str = SCOPE_ALL, fp: str = "", note: str = "") -> dict:
    """"`account` is unusable on `scope` right now, until `until` (None = unknown / wait for positive evidence)"."""
    until = _epoch(until, "until")
    src = _check(until_source if until is not None else "", UNTIL_SOURCES, "until source")
    if until is not None and not src:
        raise ValueError("an until requires a source (`UNTIL_SOURCES`)")
    return {"kind": "limit", "at": _epoch(at, "at", allow_none=False), "account": _account(account),
            "scope": _scope(scope), "state": _check(state, STATES, "state"), "until": until, "until_source": src,
            "fp": fp8(fp), "note": _note(note), "caller": _caller(caller)}


def clear_rec(account: str, *, at: float, evidence: str, caller: str, scopes=(SCOPE_ALL,)) -> dict:
    """"At `at` there is positive evidence that `account` is usable on these scopes" (clears only limits older than it)."""
    sc = [_scope(s) for s in scopes]
    if not sc:
        raise ValueError("at least one scope is required")
    return {"kind": "clear", "at": _epoch(at, "at", allow_none=False), "account": _account(account), "scopes": sc,
            "evidence": _check(evidence, EVIDENCE, "positive evidence"), "caller": _caller(caller)}


def quota_rec(account: str, *, window: str, source: str, at: float, caller: str, used_pct: Optional[float],
              resets_at: Optional[float] = None, null_reason: str = "", identity: str = "",
              raw: Optional[dict] = None) -> dict:
    """One reading: account x window x source. Unreadable = `used_pct=None` and `null_reason` is required (never fill 0 / 100, design §3.2 (3))."""
    if used_pct is not None:
        if isinstance(used_pct, bool) or not isinstance(used_pct, (int, float)) or not math.isfinite(float(used_pct)):
            raise ValueError("used_pct must be a finite number or None")
        used_pct = float(used_pct)
    elif not str(null_reason or "").strip():
        raise ValueError("an unreadable quota requires a reason (null_reason)")
    if not isinstance(window, str) or not _WINDOW_RE.match(window):
        raise ValueError("bad window name shape: %r" % (window,))
    return {"kind": "quota", "at": _epoch(at, "at", allow_none=False), "account": _account(account),
            "window": window, "source": _check(source, QUOTA_SOURCES, "quota source"), "used_pct": used_pct,
            "resets_at": _epoch(resets_at, "resets_at"), "null_reason": _note(null_reason),
            "identity": _note(identity), "raw": scrub(raw or {}), "caller": _caller(caller)}


def usage_rec(account: str, *, uid: str, at: float, caller: str, doc: dict) -> dict:
    """One usage entry of a paid leg (the same `doc` row dev-harness used to write to the NAS `claude-api` ledger; same uid => replays are not double-counted)."""
    if not str(uid or "").strip():
        raise ValueError("a usage record requires a uid")
    doc = doc if isinstance(doc, dict) else {}
    return {"kind": "usage", "at": _epoch(at, "at", allow_none=False), "account": _account(account),
            "uid": str(uid)[:200], "doc": scrub(doc), "caller": _caller(caller)}


def event_rec(name: str, *, at: float, caller: str, account: str = "", detail: Optional[dict] = None) -> dict:
    """An event (alert sent, entering / leaving the paid tier, ...). No claim key during the shadow period (dedup is still done by the local state file, design §3.2 (5), until the read flip)."""
    if not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", str(name or "")):
        raise ValueError("bad event name shape: %r" % (name,))
    return {"kind": "event", "at": _epoch(at, "at", allow_none=False), "name": name,
            "account": _account(account) if account else "", "detail": scrub(detail or {}), "caller": _caller(caller)}


# ───────────────────────── host info ─────────────────────────
def project() -> str:
    """Host project name (slot `project_name`; dev-harness / gideon). Not injected -> a conspicuous placeholder (never guess a project)."""
    try:
        from model_accounts import host as _host  # noqa: PLC0415
        return str(_host.get("project_name")() or "").strip()[:40] or "(host did not inject project_name)"
    except Exception:  # noqa: BLE001
        return "(host did not inject project_name)"


def machine() -> str:
    from model_accounts import token as _token  # noqa: PLC0415 -- the same "what is this machine called" (slot `machine_name`)
    return _token._machine()


def outbox_dir(env=None) -> str:
    """Local outbox directory (env `MODEL_ACCOUNTS_LEDGER_DIR` first; else `state/model-accounts-ledger` under the host root, rewritten via slot in the probe sandbox).
    Host root unknown -> raises `paths.HostRootUnset` (caught by `record` on the recording path; propagated on the CLI path)."""
    env = os.environ if env is None else env
    forced = str(env.get(ENV_DIR) or "").strip()
    if forced:
        return forced
    from model_accounts import paths as _paths  # noqa: PLC0415
    default = os.path.join(_paths.host_root(env), "state", DIR_NAME)
    try:
        from model_accounts import host as _host  # noqa: PLC0415 -- rewrite the location under the probe sandbox (dev-harness: probesandbox.ledger_path)
        return _host.get("ledger_path")(default)
    except Exception:  # noqa: BLE001
        return default


# ───────────────────────── persistence (local, locked append) ─────────────────────────
class OutboxFull(RuntimeError):
    pass


class _Lock:
    """Directory lock (flock; raises if not acquired within `timeout` seconds). Held only around "which file name to touch"; never connects to the DB while holding it."""

    def __init__(self, d: str, timeout: float):
        self.path = os.path.join(d, LOCK)
        self.timeout = timeout
        self.fh = None

    def __enter__(self):
        from model_accounts._internal import flockwait  # noqa: PLC0415
        os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
        self.fh = open(self.path, "a+", encoding="utf-8")  # atomicio: ok (flock anchor, not read as data)
        try:
            flockwait.acquire(self.fh.fileno(), timeout=self.timeout, lock_path=self.path)
        except BaseException:
            self.fh.close()
            raise
        return self

    def __exit__(self, *exc):
        self.fh.close()
        return False


def lock(d: str, timeout: float = LOCK_TIMEOUT_S) -> _Lock:
    return _Lock(d, timeout)


def encode(rec: dict, *, now: Optional[float] = None) -> str:
    """Record -> one JSON line (adds version, uid, project, machine, write time; every string value goes through `scrub`)."""
    full = dict(rec)
    full.setdefault("uid", secrets.token_hex(12))
    full.update(v=RECORD_VERSION, project=project(), host=machine(),
                queued_at=time.time() if now is None else now)
    return json.dumps(scrub(full), ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n"


def append(lines: List[str], *, d: Optional[str] = None) -> int:
    """Append lines to `outbox.jsonl` under the lock -> number of lines written. Over the cap -> `OutboxFull`; lock not acquired -> flockwait's timeout exception."""
    if not lines:
        return 0
    d = d or outbox_dir()
    data = "".join(lines).encode("utf-8")
    with lock(d):
        path = os.path.join(d, OUTBOX)
        try:
            size = os.path.getsize(path)
        except FileNotFoundError:
            size = 0
        if size + len(data) > OUTBOX_MAX_BYTES:
            open(os.path.join(d, FULL_MARK), "a").close()  # atomicio: ok (empty marker file, only existence matters)
            raise OutboxFull("outbox is full (%d bytes >= cap %d): flush has probably failed for days" % (size, OUTBOX_MAX_BYTES))
        write_all(path, data)
    return len(lines)


def write_all(path: str, data) -> None:
    """O_APPEND append, finishing short writes (`os.write` does not guarantee a full write). Caller holds the lock.
    Both ways a partial line can corrupt the next good record are blocked: (1) this write fails midway (disk full) -> truncate back to the previous length and raise; (2) the file already ends with a partial line
    (a previous process was killed mid-write) -> add a newline first so the new record starts on its own line (the partial line goes to rejected on flush; unparseable lines are kept separately)."""
    buf = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        start = os.fstat(fd).st_size
        if start and os.pread(fd, 1, start - 1) != b"\n":
            buf = b"\n" + buf
        view = memoryview(buf)
        try:
            while view:
                n = os.write(fd, view)
                view = view[n:]
        except BaseException:
            os.ftruncate(fd, start)
            raise
    finally:
        os.close(fd)


_warned: set = set()


def _warn_once(why: str) -> None:
    """Recording could not persist: each process says it once per reason on stderr (iron rule 7: never silent, never spammy)."""
    if why in _warned:
        return
    _warned.add(why)
    try:
        sys.stderr.write("[model-accounts] ⚠ ledger shadow write not persisted (%s); local state unchanged, this call is unaffected. "
                         "See `model-accounts ledger status`\n" % scrub(why))
    except Exception:  # noqa: BLE001
        pass


def record(recs: Iterable[dict]) -> int:
    """Append records to the local outbox -> number written. **Never raises** (runs alongside the hot path, rule 1)."""
    try:
        lines = [encode(r) for r in recs if r]
        return append(lines)
    except Exception as e:  # noqa: BLE001
        _warn_once(type(e).__name__)
        return 0


def shadow(build: Callable[[], Iterable[dict]]) -> int:
    """The only way to call it: `ledger.shadow(lambda: ledgermirror.xxx(...))`. Exceptions while building the record are also caught (said once on stderr)."""
    try:
        recs = list(build() or ())
    except Exception as e:  # noqa: BLE001
        _warn_once("building the record failed %s: %s" % (type(e).__name__, str(e)[:120]))
        return 0
    return record(recs)


def read_lines(path: str) -> List[str]:
    """Split on `\\n` (not splitlines: it also splits on U+2028 / U+2029 etc., which appear verbatim inside lines of `ensure_ascii=False` JSON)."""
    try:
        with open(path, encoding="utf-8", errors="replace", newline="") as fh:
            return [ln for ln in fh.read().split("\n") if ln.strip()]
    except FileNotFoundError:
        return []


def parse_lines(lines: Iterable[str]):
    """-> (records, number of unparseable lines). A partial line (process killed mid-write) counts as unparseable; flush moves it to rejected and reports it."""
    good, bad = [], []
    for ln in lines:
        try:
            d = json.loads(ln)
        except ValueError:
            bad.append(ln)
            continue
        if isinstance(d, dict) and d.get("kind") in KINDS and d.get("uid"):
            good.append(d)
        else:
            bad.append(ln)
    return good, bad


def status(d: Optional[str] = None, *, now: Optional[float] = None) -> Dict[str, object]:
    """Current state of the local outbox (reads local files only, no DB)."""
    d = d or outbox_dir()
    now = time.time() if now is None else now
    out: Dict[str, object] = {"dir": d}
    for name, key in ((OUTBOX, "outbox"), (INFLIGHT, "inflight"), (REJECTED, "rejected"), (HELD, "held")):
        p = os.path.join(d, name)
        lines = read_lines(p)
        recs, bad = parse_lines(lines)
        oldest = min((float(r.get("queued_at") or now) for r in recs), default=None)
        try:
            size = os.path.getsize(p)
        except OSError:          # flush just renamed / deleted it
            size = 0
        out[key] = {"records": len(recs), "unreadable": len(bad), "bytes": size,
                    "oldest_age_s": (now - oldest) if oldest is not None else None}
    out["full"] = os.path.exists(os.path.join(d, FULL_MARK))
    try:
        with open(os.path.join(d, LAST_FLUSH), encoding="utf-8") as fh:
            out["last_flush"] = json.load(fh)
    except (OSError, ValueError):
        out["last_flush"] = None
    return out
