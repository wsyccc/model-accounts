# -*- coding: utf-8 -*-
"""model_accounts.apikeys -- API keys in the pool (the paid tier): registry, fetching a key, storing one, and "is this key usable right now".

Spec: `docs/design/legs.md` §6 (dev-harness design `docs/design/model-accounts.md` §2.2-2.6, §12 V4 / the "API key limits" decision).

## Registry (`KEYS`, the single copy in the pool; callers must not duplicate it)
Account id -> which row of the NAS `harness_secret.service_keys`, which vendor, and which env key the child process receives.
- `claude-api:claude`: the Claude API key (third-tier API leg; its decision logic stays in `apileg`, this table just gives credit / the board the same name).
- `codex-api:codex_a`: the OpenAI API key for codex_a. codex runs `codex exec` with env `CODEX_API_KEY`,
  using a **dedicated** CODEX_HOME (`codexpool.api_home`) -- never write the key into codex_a's account directory (design V6: it would overwrite that account's subscription login).
- `agy-api:gemini`: agy's Google AI Studio (Gemini API) key (decision V4) => can only run Gemini; never a fallback for Claude Opus.

## Key discipline (iron rule 9)
The plaintext key is fetched only via the host slot `secret_fetch`, lives only in memory, and goes only into that one child process's env (handed over via a 0600 file from `envout`);
messages / state / ledger only ever show the first 8 hex chars of its sha256. Storing goes only via the host slot `secret_put` (read from stdin, not echoed; `model-accounts api put-key`).

## "Usable or not" (local state `state/model-accounts-keys.json`, env `MODEL_ACCOUNTS_KEY_STATE`)
By design, limits are configured on each vendor's platform; when hit, the API errors -> the pool marks that key unusable and moves to the next tier / reports the error faithfully. No separate spend cap.
- Account out of credit / limit reached (`classify_failure` -> `account_limit`) -> disabled until `until` (if not given, retry once after `LIMIT_RECHECK_S`);
- Key rejected (-> `key_invalid`) -> marked bad by sha256: replacing the key (sha changes) clears it automatically, regardless of time.
Each mark is also shadow-written to the NAS ledger (`limit_state`: account limit scope `all`, bad key scope `key:<first 8 of sha>`).
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from typing import Callable, Dict, Mapping, Optional, Tuple

from model_accounts import host as _host


@dataclass(frozen=True)
class KeySpec:
    account: str     # account id in the pool (used by ledger / credit / board)
    row: str         # name in the NAS `harness_secret.service_keys`
    family: str      # claude / codex / agy (whose paid tier it belongs to)
    env: str         # env key the child process receives the key in
    vendor: str      # anthropic / openai / google
    console: str     # billing page (for the ego reader that reads credit, and for reminders to top up; the actual page after login is authoritative)


#: Account id -> registration. Adding a key = edit here (+ spec legs.md §6); callers must not keep their own copy.
KEYS: Dict[str, KeySpec] = {
    "claude-api:claude": KeySpec("claude-api:claude", "anthropic-api:claude", "claude", "ANTHROPIC_API_KEY", "anthropic",
                                 "https://console.anthropic.com/settings/billing"),
    "codex-api:codex_a": KeySpec("codex-api:codex_a", "openai-api:codex_a", "codex", "CODEX_API_KEY", "openai",
                                    "https://platform.openai.com/settings/organization/billing/overview"),
    "agy-api:gemini": KeySpec("agy-api:gemini", "gemini-api:agy", "agy", "GEMINI_API_KEY", "google",
                              "https://aistudio.google.com/usage"),
}
FAMILIES = ("claude", "codex", "agy")

ST_ACCOUNT_LIMIT = "account_limit"
ST_KEY_INVALID = "key_invalid"
MARK_KINDS = (ST_ACCOUNT_LIMIT, ST_KEY_INVALID)
#: Hit "account out of credit / limit reached" with no recovery time given -> disable this long, then try once more (one real request decides; cost of a wrong guess = one error).
#: Why 6 hours: limits are mostly daily / monthly and topping up is done by a human -- retrying once or twice within half a day is enough without hammering; after topping up, `api clear-limit` clears it manually.
LIMIT_RECHECK_S = 6 * 3600
#: In-process key cache lifetime in seconds (saves a DB round-trip; never persisted).
KEY_CACHE_S = 300
STATE_ENV = "MODEL_ACCOUNTS_KEY_STATE"
STATE_NAME = "model-accounts-keys.json"
#: Minimum key length / no whitespace allowed (catches "pasted half of it / pasted something else" when storing).
MIN_KEY_LEN = 20
#: Max wait (seconds) for the local-state lock (on the pick-account hot path): timing out = local state undecidable -> treat this key as blocked (never as unblocked).
LOCK_TIMEOUT_S = 2.0
#: Marker key returned by `load` when local state is unreadable / unlockable: `blocked` seeing it = undecidable = blocked (iron rule 7: unreadable != not blocked).
UNREADABLE = "__unreadable__"

# -- Failure-classification vocabulary (verbatim vendor API messages; lower-case match). Only ever feed it **failure** output.
#: Account out of credit / limit reached (hitting the limit errors -> mark unusable).
LIMIT_MARKERS: Dict[str, Tuple[str, ...]] = {
    "openai": ("insufficient_quota", "exceeded your current quota", "billing_hard_limit", "out of credits",
               "check your plan and billing"),
    # Do not include bare `402` / `billing` / `RESOURCE_EXHAUSTED`: the latter is mostly a per-minute rate limit (transient), not an empty account -- treating it as such would disable the key for 6 hours
    "google": ("payment required", "prepayment credits are depleted", "credits are depleted", "billing account",
               "enable billing"),
    "anthropic": ("credit balance is too low", "spend limit"),
}
#: The key itself is rejected.
INVALID_MARKERS: Dict[str, Tuple[str, ...]] = {
    "openai": ("invalid_api_key", "incorrect api key", "401 unauthorized", "invalid api key"),
    "google": ("api_key_invalid", "api key not valid", "api key expired", "permission_denied"),
    "anthropic": ("invalid x-api-key", "invalid api key", "authentication_error"),
}


def spec(account: str) -> KeySpec:
    try:
        return KEYS[account]
    except KeyError:
        raise KeyError("API key not registered in the pool: %r (registry apikeys.KEYS: %s)" % (account, ", ".join(KEYS))) from None


def keys_of(family: str) -> Tuple[KeySpec, ...]:
    """Keys in this family's paid tier (registration order; with several keys per family, `credit.paid_order` decides which goes first)."""
    if family not in FAMILIES:
        raise ValueError("family %r is not in %r" % (family, FAMILIES))
    return tuple(k for k in KEYS.values() if k.family == family)


def sha8(key: str) -> str:
    """key -> first 8 hex chars of sha256 (the only "which key" identifier allowed in messages / state / ledger)."""
    return hashlib.sha256((key or "").encode("utf-8")).hexdigest()[:8]


def scrub(text, key: str = "") -> str:
    """Replace the raw key with `<api key sha256 xxxxxxxx…>`, then apply the ledger's generic redaction (both: the raw text may contain other credential shapes)."""
    from model_accounts import ledger as _L  # noqa: PLC0415
    out = str(text or "")
    if key:
        out = out.replace(key, "<api key sha256 %s…>" % sha8(key))
    return _L.scrub(out)


def classify_failure(account: str, text: str) -> str:
    """**Failure** output of a run with this key -> `account_limit` / `key_invalid` / `""` (some other failure, not the key's fault). Pure.
    Account limit is checked before invalid key: out-of-credit errors often mention `billing` / `quota`, invalid-key errors do not."""
    vendor = spec(account).vendor
    low = str(text or "").lower()
    if any(m in low for m in LIMIT_MARKERS.get(vendor, ())):
        return ST_ACCOUNT_LIMIT
    if any(m in low for m in INVALID_MARKERS.get(vendor, ())):
        return ST_KEY_INVALID
    return ""


# ───────────────────────── fetch / store key (via host slots) ─────────────────────────
_cache: Dict[str, Tuple[float, str]] = {}


def fetch(account: str, *, now: Optional[float] = None, fetcher: Optional[Callable[[str], str]] = None) -> str:
    """Plaintext of this key (memory only; no such row on the NAS -> `""`). Unreachable / host did not inject `secret_fetch` -> raises (caller treats it as "this tier unavailable").
    The in-process cache only serves the host-slot path (`fetcher` not given); a caller-supplied `fetcher` = direct fetch, no cache read or write (so an injected fetcher never leaks elsewhere)."""
    row = spec(account).row
    if fetcher is not None:
        return str(fetcher(row) or "").strip()
    now = time.time() if now is None else now
    hit = _cache.get(account)
    if hit and 0 <= now - hit[0] < KEY_CACHE_S:
        return hit[1]
    key = str(_host.get("secret_fetch")(row) or "").strip()
    _cache[account] = (now, key)
    return key


def forget(account: str = "") -> None:
    """Clear the in-process cache (after storing a new key)."""
    if account:
        _cache.pop(account, None)
    else:
        _cache.clear()


def validate(key: str) -> str:
    """Shape check before storing -> problem description (empty = fine). The description never contains the key."""
    if not key:
        return "no key was read"
    if len(key) < MIN_KEY_LEN:
        return "key too short (%d chars, at least %d): probably only half of it was pasted" % (len(key), MIN_KEY_LEN)
    if any(ch.isspace() for ch in key):
        return "key contains whitespace: probably something else was pasted along with it"
    return ""


def put(account: str, key: str, *, putter: Optional[Callable[..., Mapping]] = None) -> dict:
    """Write the key into its NAS row (host slot `secret_put`) -> plaintext-free metadata `{account, row, sha8, rev}`. Bad shape -> `ValueError`."""
    problem = validate(key)
    if problem:
        raise ValueError(problem)
    sp = spec(account)
    putter = putter or _host.get("secret_put")
    meta = dict(putter(sp.row, key) or {})
    forget(account)
    return {"account": account, "row": sp.row, "sha8": sha8(key), "rev": meta.get("rev")}


# ───────────────────────── local "usable or not" state ─────────────────────────
def state_path(env: Optional[Mapping[str, str]] = None) -> str:
    env = os.environ if env is None else env
    forced = str(env.get(STATE_ENV) or "").strip()
    if forced:
        return forced
    from model_accounts import paths as _paths  # noqa: PLC0415
    return os.path.join(_paths.host_root(env), "state", STATE_NAME)


@contextlib.contextmanager
def _locked(path: str):
    from model_accounts._internal import flockwait  # noqa: PLC0415
    os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
    fh = open(path + ".lock", "a+", encoding="utf-8")  # atomicio: ok (flock anchor, not read as data)
    try:
        flockwait.acquire(fh.fileno(), timeout=LOCK_TIMEOUT_S, lock_path=path + ".lock")
        yield
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def _load(path: str) -> dict:
    """Local state -> `{account id: entry}`; missing file = empty (never blocked); present but unreadable -> `{UNREADABLE: reason}` (never empty: that would silently unblock blocked keys)."""
    try:
        with open(path, encoding="utf-8") as fh:
            obj = json.load(fh)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, UnicodeError) as e:
        return {UNREADABLE: "local key state %s is unreadable (%s)" % (path, type(e).__name__)}
    keys = obj.get("keys") if isinstance(obj, dict) else None
    if not isinstance(keys, dict):
        return {UNREADABLE: "local key state %s is unreadable (wrong shape)" % path}
    return keys


def _save(path: str, keys: dict) -> None:
    from model_accounts._internal import atomicio  # noqa: PLC0415
    atomicio.write_json_atomic(path, {"version": 1, "keys": keys}, indent=1, mode=0o600)


class StateUnreadable(RuntimeError):
    """Local key state is unreadable: never overwrite it with a fresh one-account state (that would silently unblock other blocked keys) -- fix or delete the file, then record again."""


def load(path: Optional[str] = None) -> dict:
    """Local state (for the pick-account hot path; **never raises**): lock timeout / unreadable -> `{UNREADABLE: reason}`, and `blocked` then treats everything as blocked."""
    try:
        path = path or state_path()
        with _locked(path):
            return _load(path)
    except Exception as e:  # noqa: BLE001 -- host root unknown / lock timeout / bad disk: undecidable = blocked
        return {UNREADABLE: "local key state is unreadable / undecidable (%s)" % type(e).__name__}


def mark(account: str, kind: str, *, key_sha: str, why: str, now: Optional[float] = None,
         until: Optional[float] = None, caller: str = "apikeys.mark", path: Optional[str] = None) -> dict:
    """Record "this key is unusable now" -> the recorded entry. `account_limit`: until `until` (not given = `now + LIMIT_RECHECK_S`);
    `key_invalid`: marked bad by `key_sha` (first 8 of sha256). Shadow-written to the ledger too. `why` is redacted before recording (the caller's raw text may contain the key)."""
    if kind not in MARK_KINDS:
        raise ValueError("kind %r is not in %r" % (kind, MARK_KINDS))
    spec(account)
    if not re.fullmatch(r"[0-9a-f]{8}", str(key_sha or "")):
        raise ValueError("key_sha must be the first 8 hex chars of sha256 (not the key itself)")
    now = time.time() if now is None else now
    path = path or state_path()
    from model_accounts import ledger as _L  # noqa: PLC0415
    note = _L.scrub(" ".join(str(why or "").split()))[-200:]
    with _locked(path):
        keys = _load(path)
        if keys.get(UNREADABLE):
            raise StateUnreadable("%s -- not recorded; fix or delete that file, then record again (while unreadable every key is treated as blocked)" % keys[UNREADABLE])
        row = dict(keys.get(account) or {})
        if kind == ST_ACCOUNT_LIMIT:
            u = float(until) if until is not None and float(until) > now else now + LIMIT_RECHECK_S
            row.update(limit_until=u, limit_why=note, limit_at=now, limit_sha=key_sha)
        else:
            row.update(bad_sha=key_sha, bad_why=note, bad_at=now)
        keys[account] = row
        _save(path, keys)
    limit = kind == ST_ACCOUNT_LIMIT
    _L.shadow(lambda: [_L.limit_rec(account, state=kind, at=now, caller=caller,
                                    until=row["limit_until"] if limit else None,
                                    until_source="recheck" if limit else "",
                                    scope="all" if limit else "key:" + key_sha, note=note)])
    return row


def clear_limit(account: str, *, now: Optional[float] = None, caller: str = "apikeys.clear_limit",
                path: Optional[str] = None) -> bool:
    """After topping up / raising the limit in the console: clear the "account limit" now (without waiting for the recheck time) -> whether it was blocked. Bad keys are not cleared here (replacing the key clears them)."""
    spec(account)
    now = time.time() if now is None else now
    path = path or state_path()
    with _locked(path):
        keys = _load(path)
        if keys.get(UNREADABLE):
            raise StateUnreadable("%s -- not cleared; fix or delete that file, then retry" % keys[UNREADABLE])
        row = dict(keys.get(account) or {})
        had = _num(row.get("limit_until")) > now
        for k in ("limit_until", "limit_why", "limit_at", "limit_sha"):
            row.pop(k, None)
        keys[account] = row
        _save(path, keys)
    from model_accounts import ledger as _L  # noqa: PLC0415
    _L.shadow(lambda: [_L.clear_rec(account, at=now, evidence="recheck", caller=caller)])
    return had


def _num(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def blocked(account: str, *, key_sha: str = "", now: Optional[float] = None, state: Optional[Mapping] = None) -> str:
    """Is this key blocked by local state right now -> reason (empty = not blocked). Pure (`state` = result of `load()`).
    Empty `key_sha` = key not fetched yet (only the account limit is checked; a bad key can only be detected once fetched and its sha compared)."""
    now = time.time() if now is None else now
    if (state or {}).get(UNREADABLE):
        return "%s: cannot tell whether this key is blocked, not using it for now (fix or delete that file)" % state[UNREADABLE]
    row = (state or {}).get(account) or {}
    lu = _num(row.get("limit_until"))
    if lu > now:
        return "API account out of credit / limit reached (%s), retry at %s" % (row.get("limit_why") or "?",
                                                                         time.strftime("%m-%d %H:%M", time.localtime(lu)))
    if key_sha and row.get("bad_sha") == key_sha:
        return "this key (sha256 %s…) was judged invalid: %s -- cleared automatically after replacing the key (`model-accounts api put-key %s`)" % (
            key_sha, row.get("bad_why") or "?", account)
    return ""
