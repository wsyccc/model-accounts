# -*- coding: utf-8 -*-
"""model_accounts.claudepool -- **generic** account picking and reporting for the Claude family (`pool.pick("claude")`; independent of dev-harness pod / watcher shapes).

Spec: `docs/design/pick.md` §10 (area `pick`, also `failover`; dev-harness design `docs/design/model-accounts.md` §2.1 / §2.5 / §4.1 / §6.2). Purpose:
replace Gideon's account-rotation loop, `SessionAuth` and `DEFAULT_ACCOUNTS` with the account pool.
The existing dev-harness `balance` / `failover` / `apileg` / `agyleg` are unchanged: this module **reuses** their criteria (three-state quota `failover.quota_state`,
evidence strength `failover.evidence` / `switch_reason`, quota-header probe `quotahdr` + `balance`'s local cache, most-headroom-first `balance.pick_most_headroom`,
rate-limit wait `ratelimit.next_wait_sec`, key discipline `apikeys` + `apileg`'s local ledger, agy catalog and argv translation `agyleg`, promotional credit `credit`);
Do not write a second copy. The two callers differ (where the token comes from, how config dirs are laid out) only through `pick` **parameters** (iron rule 4).

## The ladder (`pick`; callers must not re-order it on their side)
0. Exception (design §2.5): if `claude-api:claude` has promotional credit about to expire that normal usage would not use up (`credit.promoted`), that key goes ahead of the subscription tier,
      regardless of whether paid use is allowed (`no_keys=True` still blocks it).
1. Subscription tier: accounts in registration order (`order`, default `balance.env_order()`) -- skipped if no token / caller avoid / in local cooldown (cooldown ledger, below);
      the rest get one quota-header probe (`max_tokens=1`, via `balance`'s local cache, `balance.DEFAULT_TTL` seconds): those **with quota** go most-headroom first;
      if none has positive evidence but some are **unprobeable** -> try the first in registration order (`Choice.blind=True`; NOT treated as having quota; if it hits a limit the caller `report`s it and the cooldown ledger prevents spinning);
      those **probed as out of quota** are skipped (that is a known fact).
2. agy tier (Claude provided free by agy): only when the caller passed **the claude command line it will run** (`argv`), the agy leg is on, agy is logged in locally, the catalog has
      **this model**, and the command translates to agy (`agyleg.translate`); the returned `Choice.argv` is replaced by this package's claude-shaped shim (`agyshim`).
3. Paid tier: `claude-api:claude` (NAS row `anthropic-api:claude`) -- when the caller allows paid use, the API-leg switch is on (`apileg.ENV_SWITCH`),
      neither local ledger (`apikeys` / `apileg`) blocks this key, and credit has not reached the safety margin.
Nothing usable -> `Wait` (earliest time an account frees up + why each account is unusable); the pool never sleeps or spins. The paid tier is **not sticky**: every `pick` walks the ladder from the top.

## Session affinity (`session_of`)
If the caller's `argv` has `--resume <session>`, the pool first determines where that session lives (NOT from the caller's "current account" -- the account in pod state may be stale):
- In agy's session registry (`agyleg.conv_lookup`) = an **agy session**: only the agy tier (same agy-hosted model, same agy login) can resume it;
    subscription / paid tiers (real claude) cannot resume it or migrate it (different format) -> not candidates for this request; reason recorded, and `until` excludes them.
    The agy tier's argv translation recognizes the session (`conv_of` = the registry), and no longer rejects it as "a claude session cannot resume on agy".
- Transcript found in exactly **one** subscription account's config dir (`<dir>/projects/*/<session>.jsonl`) = a **claude session** on that account: if it has quota in the subscription tier it
    gets priority (resume on the original account when usable; do NOT move the session for "more headroom"); dirs shared by several accounts / not found anywhere = no preference (old behavior).
- Unrecognized (no `--resume`, malformed session id, registry unreadable) = old behavior.

## Cooldown ledger (local `state/model-accounts-claude.json`, env `STATE_ENV`; the pool's single source of "this account is unusable until when")
- Rate limited (`report(..., "limited")`): caller passed a structured reset instant (transcript `quotaLimits.resetsAt` / quota header, `until=`) -> cool down to that instant
    (capped at `MAX_COOLDOWN_S`); only the banner text -> dev-harness criteria `ratelimit.parse_reset_instant` + `next_wait_sec` (banner points to the future =
    trust it, clamped to bounds; **already past** = backoff ladder, count kept in the ledger and reset on one success; unparseable = fallback wait). Design §6.2 "reset time unknown" follows dev-harness.
    A **model family's own** quota hit (`ratelimit.model_quota_family`, e.g. Fable) -> only that family cools down (scope `family:<family>`); the account's other models stay usable.
- Auth failure (`"auth_failed"`): first re-fetch credentials once (store source force-refreshes the NAS copy / files source re-reads the token file); **token changed = don't blame the new one**, nothing recorded;
    unchanged -> cool down `AUTH_COOLDOWN_S`, recording the token fingerprint: once the token changes the entry is void (design §6.2 "does it still count after credentials change" follows Gideon) + alert once.
- Transient (`"transient"`: 529 / 503 / Cloudflare 403 block page, `ratelimit.is_transient_overload`) / other failure (`"failed"`) -> nothing recorded (retry same account / not the account's fault).
- Success (`"ok"`) -> clears this account's **whole-account** (`all`) cooldown and backoff count (model-family cooldowns untouched; with `since` = when that run started ->
    only clears entries recorded before it, so a late success does not erase cooldowns others recorded during the run). Each entry is also shadow-written to the NAS ledger (`limit` / `clear`; decisions still read only the local ledger).
Anti-ping-pong = cool down until the window reset: an account that just hit a limit is not picked again before its window resets (same criterion as dev-harness `failover.held`, using the account's own ledger).
"Which accounts this job already tried" is tracked by the caller and passed via `avoid=` (the pool only tracks facts about accounts).
"""
from __future__ import annotations

import contextlib
import dataclasses
import glob
import hmac
import json
import os
import re
import sys
import time
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Union

from model_accounts import ledger as L

FAMILY = "claude"
API_ACCOUNT = "claude-api:claude"
AGY_ACCOUNT = L.AGY_ACCOUNT
TIER_SUB = "subscription"
TIER_AGY = "agy"
TIER_PAID = "paid"
#: Token source: `files` = `.oauth-token` in each account's config dir (on each dev-harness machine fetched by `bin/account-token pull`);
#: `store` = read-only local copy of the NAS `harness_secret.claude_tokens` (`model_accounts.creds`, formerly Gideon's `agents/creds.py`).
TOKEN_SOURCES = ("files", "store")
#: This `config_dir` value = one config dir per account, via `balance.config_dir` (`~/.<account>`, dev-harness layout; switching accounts migrates transcripts).
PER_ACCOUNT = "per-account"
#: Report outcomes (closed vocabulary; produced by `classify_output`, accepted by `report`).
OUTCOMES = ("ok", "limited", "auth_failed", "transient", "failed")
STATE_ENV = "MODEL_ACCOUNTS_CLAUDE_STATE"
STATE_NAME = "model-accounts-claude.json"
#: Auth-failure cooldown (original value of Gideon `agents/cooldown.py::AUTH_COOLDOWN_S`; void once the token changes).
AUTH_COOLDOWN_S = 6 * 3600
#: Max horizon trusted for a structured reset instant (original Gideon `MAX_COOLDOWN_S`: weekly quota can be just over a week).
MAX_COOLDOWN_S = 8 * 24 * 3600
#: Max wait for the cooldown-ledger lock (not acquired -> `StateBusy`, this entry not recorded; never wait forever).
LOCK_TIMEOUT_S = 5.0
#: Env keys for subscription token / API key / config dir.
API_KEY_ENV = "ANTHROPIC_API_KEY"
OAUTH_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
CONFIG_ENV = "CLAUDE_CONFIG_DIR"
#: Keys that, if inherited from the parent, override the subscription token (measured: `ANTHROPIC_API_KEY` beats `CLAUDE_CODE_OAUTH_TOKEN`, see `apileg` header): always stripped for subscription / agy tiers.
STRIP_FOR_SUB = (API_KEY_ENV, "ANTHROPIC_AUTH_TOKEN")


class StateBusy(RuntimeError):
    """Cooldown ledger lock not acquired / not writable (this entry not recorded; caller proceeds, it will be recorded next time it hits)."""


@dataclasses.dataclass
class Choice:
    account: str                      # account id (`claude:<name>` / `agy:google` / `claude-api:claude`)
    name: str                         # account name (subscription = account name; agy = `google`; paid = name the key hangs on, `claude`)
    tier: str                         # subscription / agy / paid
    model: str                        # the concrete model the caller asked for
    config_dir: str                   # CLAUDE_CONFIG_DIR for the child process
    why: str
    env: Dict[str, str]               # env without secrets (empty value = key to unset)
    evidence: Dict[str, object] = dataclasses.field(default_factory=dict)
    skipped: Dict[str, str] = dataclasses.field(default_factory=dict)
    argv: List[str] = dataclasses.field(default_factory=list)   # agy tier: translated command line; other tiers empty = run as-is
    blind: bool = False               # subscription tier: quota unprobeable, tried first by registration order
    promoted: bool = False            # paid tier was promoted because of soon-to-expire promotional credit
    token_fp: str = ""                # fingerprint of the subscription token (`token.fingerprint`; on auth-failure reports, tells whether the token changed)
    key_sha: str = ""                 # first 8 hex of the paid-tier key's sha256
    token_source: str = ""
    secret_env: Dict[str, str] = dataclasses.field(default_factory=dict, repr=False)

    def full_env(self) -> Dict[str, str]:
        """Full env (including token / key) -- only hand it to a child process or to `envout.deliver` (0600 file); never print it."""
        return dict(self.env, **self.secret_env)

    def public(self) -> dict:
        d = dataclasses.asdict(self)
        d.pop("secret_env", None)
        d["kind"] = "choice"
        return d


@dataclasses.dataclass
class Wait:
    until: Optional[float]            # earliest time some account is usable (unknown = None)
    reasons: Dict[str, str]

    def public(self) -> dict:
        return {"kind": "wait", "until": self.until, "reasons": dict(self.reasons)}


Pick = Union[Choice, Wait]


def _fmt(ts: Optional[float]) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "?"


def _name_of(account: str) -> str:
    return account.split(":", 1)[1] if account.startswith(FAMILY + ":") else account


def family_of(model: str) -> str:
    """Concrete model -> model family (`claude-fable-5-2` -> `fable`; unrecognized -> ""). Only the family names in `ratelimit.MODEL_QUOTA_RE`. Pure."""
    low = str(model or "").strip().lower()
    for fam in ("fable", "opus", "sonnet", "haiku", "mythos"):
        if low == fam or low.startswith("claude-%s" % fam) or low.startswith(fam + "-"):
            return fam
    return ""


# ───────────────────────── cooldown ledger ─────────────────────────
def state_path(env: Optional[Mapping[str, str]] = None) -> str:
    env = os.environ if env is None else env
    forced = str(env.get(STATE_ENV) or "").strip()
    if forced:
        return os.path.abspath(os.path.expanduser(forced))
    from model_accounts import paths as _paths  # noqa: PLC0415
    return os.path.join(_paths.host_root(env), "state", STATE_NAME)


def load(path: Optional[str] = None) -> dict:
    """Cooldown ledger (missing -> empty; unparseable -> empty + `unreadable` reason, which `pick` puts into `skipped`; never silent)."""
    p = path or state_path()
    try:
        with open(p, encoding="utf-8") as fh:
            d = json.load(fh)
    except FileNotFoundError:
        return {"cooldowns": {}, "backoff": {}}
    except (OSError, ValueError) as e:
        return {"cooldowns": {}, "backoff": {}, "unreadable": "%s: %s" % (type(e).__name__, str(e)[:120])}
    if not isinstance(d, dict):
        return {"cooldowns": {}, "backoff": {}, "unreadable": "top level is not an object"}
    if not isinstance(d.get("cooldowns"), dict):
        d["cooldowns"] = {}
    if not isinstance(d.get("backoff"), dict):
        d["backoff"] = {}
    return d


@contextlib.contextmanager
def _locked(path: str):
    import fcntl  # noqa: PLC0415
    from model_accounts._internal import flockwait  # noqa: PLC0415
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd = os.open(path + ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        flockwait.acquire(fd, timeout=LOCK_TIMEOUT_S, lock_path=path + ".lock", error=StateBusy)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _update(fn: Callable[[dict], object], *, path: Optional[str] = None):
    """Under flock: read -> `fn(st)` mutates in place -> atomic write-back -> return `fn`'s result."""
    from model_accounts._internal import atomicio  # noqa: PLC0415
    p = path or state_path()
    with _locked(p):
        st = load(p)
        st.pop("unreadable", None)
        out = fn(st)
        try:
            atomicio.write_json_atomic(p, st, indent=1)
        except OSError as e:
            raise StateBusy("cooldown ledger not writable (%s: %s)" % (type(e).__name__, e)) from None
    return out


def active(st: Mapping, account: str, *, family: str = "", token_fp: str = "", now: float) -> Optional[dict]:
    """Is this account cooling down now (scope `all`, or `family:<family>`) -> the latest-expiring entry; not cooling -> None. Pure.
    Auth-failure entries record a token fingerprint: a different fingerprint now = token was replaced -> does not count (do not blame a new token)."""
    rows = ((st.get("cooldowns") or {}).get(account) or {}) if isinstance(st, Mapping) else {}
    best = None
    for scope, r in (rows.items() if isinstance(rows, Mapping) else ()):
        if scope != "all" and not (family and scope == "family:" + family):
            continue
        if not isinstance(r, Mapping):
            continue
        try:
            until = float(r.get("until") or 0)
        except (TypeError, ValueError):
            continue
        if until <= now:
            continue
        if r.get("kind") == "auth_failed" and r.get("fp") and token_fp and r.get("fp") != token_fp:
            continue
        if best is None or until > float(best.get("until") or 0):
            best = dict(r, scope=scope)
    return best


# ───────────────────────── tokens and config dirs ─────────────────────────
def _config_dir_fn(config_dir) -> Callable[[str], str]:
    if config_dir == PER_ACCOUNT:
        from model_accounts import balance as B  # noqa: PLC0415
        return lambda name: B.config_dir(name)
    if callable(config_dir):
        return lambda name: str(config_dir(name))
    if isinstance(config_dir, str) and config_dir.strip():
        fixed = os.path.abspath(os.path.expanduser(config_dir.strip()))
        return lambda _name: fixed
    raise ValueError("config_dir is required: %r (one dir per account) / a fixed dir (long sessions only swap token) / callable(name) -> dir"
                     % PER_ACCOUNT)


def tokens_of(order: Sequence[str], token_source, cfg: Callable[[str], str], *, force: bool = False,
              creds=None) -> Dict[str, dict]:
    """Current token of each account in registration order -> `{name: {"token", "fp"} | {"why"}}` (reason when unavailable). Never print the returned tokens.

    `token_source`: `files` (read `<config dir>/.oauth-token`, same reader as `token.check`) / `store` (NAS copy, `creds.Creds`) /
    a `{name: token}` mapping (obtained by the caller; same for tests). `force=True` = store source force-refreshes its copy first (re-fetch once after an auth failure)."""
    from model_accounts import token as T  # noqa: PLC0415
    out: Dict[str, dict] = {}
    if isinstance(token_source, Mapping):
        for n in order:
            tok = str(token_source.get(n) or "").strip()
            out[n] = {"token": tok, "fp": T.fingerprint(tok)} if T.shape_ok(tok) else {"why": "caller-supplied tokens have no entry for this account"}
        return out
    if token_source == "files":
        for n in order:
            v = T.check(account=n, config_dir=cfg(n))
            out[n] = {"token": v.token, "fp": v.fp} if v.ok else {"why": "no usable setup-token: %s" % v.reason}
        return out
    if token_source == "store":
        from model_accounts import creds as CR  # noqa: PLC0415
        c = creds if creds is not None else CR.Creds()
        got = c.get(force=force).get("claude") or {}
        for n in order:
            tok = str((got.get(n) or {}).get("token") or "")
            if T.shape_ok(tok):
                out[n] = {"token": tok, "fp": T.fingerprint(tok)}
            else:
                out[n] = {"why": "NAS copy has no setup-token for this account%s" % ((" (%s)" % c.note) if c.note else "")}
        return out
    raise ValueError("token_source must be one of %r or a {name: token} mapping, not %r" % (TOKEN_SOURCES, token_source))


def account_of_token(token: str, tokens: Mapping[str, Mapping]) -> str:
    """Identify by token: which account `token` belongs to (constant-time compare; no match -> ""). `tokens` = result of `tokens_of`. Never print tokens."""
    tok = str(token or "").strip()
    if not tok:
        return ""
    for n, row in tokens.items():
        t = str((row or {}).get("token") or "")
        if t and hmac.compare_digest(tok.encode("utf-8"), t.encode("utf-8")):
            return n
    return ""


# ───────────────────────── quota probing ─────────────────────────
def _probe(name: str, token: str, *, model: str, cache: dict, now: float) -> dict:
    """One quota-header probe (reuses cache within `balance.DEFAULT_TTL` seconds; shares the local cache with dev-harness cc-launch) -> `quotahdr.decide` verdict."""
    from model_accounts import balance as B  # noqa: PLC0415
    from model_accounts import probe as P  # noqa: PLC0415
    from model_accounts import quotahdr as Q  # noqa: PLC0415
    hit = B.cache_get_quota(cache, name, ttl=B.DEFAULT_TTL, now=now)
    if hit is not None:
        r = {"http_status": hit.get("http_status") if isinstance(hit.get("http_status"), int) else 200,
             "headers": hit["unified"], "body": "", "error": ""}
    else:
        r = Q.request(token, model=model, timeout=B.DEFAULT_PROBE_TIMEOUT)
        B._observed(name, r)
        B._ledger_probe(name, r, token)
    v = Q.decide(http_status=r.get("http_status"), headers=r.get("headers") or {}, body=r.get("body") or "",
                 error=r.get("error") or "", session_max=P.DEFAULT_SESSION_MAX_PCT, week_max=P.DEFAULT_WEEK_MAX_PCT)
    v.update(account=name, cached=hit is not None, reply_probe=(hit is None and isinstance(r.get("http_status"), int)))
    if hit is None and isinstance(v.get("unified"), dict) and v["unified"]:
        cache[name] = {"unified": v["unified"], "http_status": v.get("http_status"), "ts": now}
        cache["__dirty__"] = True
    return v


def _probe_all(names: Sequence[str], toks: Mapping[str, dict], *, model: str, now: float,
               probe_fn: Optional[Callable[[str, str], dict]]) -> Dict[str, dict]:
    """Probe each candidate once -> `{name: verdict}`; a crashing probe = that account is "unprobeable" (neither available nor exhausted)."""
    from model_accounts import balance as B  # noqa: PLC0415
    out: Dict[str, dict] = {}
    cache: dict = {}
    cpath = ""
    if probe_fn is None:
        try:
            cpath = B.cache_file()
            cache = B.load_cache(cpath)
        except Exception:  # noqa: BLE001 -- cache location unknown = no cache (still probe for real)
            cache, cpath = {}, ""
    for n in names:
        try:
            d = probe_fn(n, toks[n]["token"]) if probe_fn else _probe(n, toks[n]["token"], model=model, cache=cache,
                                                                      now=now)
        except Exception as e:  # noqa: BLE001
            d = {"usable": False, "quota_unknown": True, "reason": "probe call failed (%s)" % type(e).__name__}
        out[n] = d if isinstance(d, dict) else {"usable": False, "quota_unknown": True, "reason": "probe call failed (no result)"}
    if cpath and cache.pop("__dirty__", False):
        B.save_cache(cpath, cache)
    return out


# ───────────────────────── picking ─────────────────────────
def _key_choice(*, model: str, cfg_key: str, now: float, promoted_view: Optional[Mapping], key_state: Mapping,
                key_fetch: Optional[Callable[[str], str]], skipped: Dict[str, str], mirror: Optional[Mapping],
                env: Mapping[str, str]) -> Optional[Choice]:
    """Paid tier: API-leg switch off / blocked by either ledger / credit at margin (except the promoted path) / no NAS row / fetch failed / key judged bad -> None (reason into `skipped`)."""
    from model_accounts import apikeys as K  # noqa: PLC0415
    from model_accounts import apileg as AL  # noqa: PLC0415
    from model_accounts import credit as C  # noqa: PLC0415
    off = AL.off_reason(env)
    if off:
        skipped[API_ACCOUNT] = off
        return None
    why = K.blocked(API_ACCOUNT, now=now, state=key_state)
    if not why and not promoted_view:
        why = C.paid_gate(API_ACCOUNT, now=now, mirror=mirror, key_state=key_state)
    if why:
        skipped[API_ACCOUNT] = why
        return None
    try:
        key = K.fetch(API_ACCOUNT, now=now, fetcher=key_fetch)
    except Exception as e:  # noqa: BLE001 -- unreachable / host did not inject secret_fetch: this tier is unavailable; never raise to the caller
        skipped[API_ACCOUNT] = "cannot fetch key (%s)" % K.scrub("%s: %s" % (type(e).__name__, e))[:200]
        return None
    if not key:
        skipped[API_ACCOUNT] = "NAS has no %s row (not entered yet: `bin/claude-api-leg put-key`)" % K.spec(API_ACCOUNT).row
        return None
    ksha = K.sha8(key)
    why = K.blocked(API_ACCOUNT, key_sha=ksha, now=now, state=key_state)
    if not why:
        try:
            st = AL.read()
        except Exception:  # noqa: BLE001 -- API leg's local ledger unreadable: judge by the pool's own ledger only (whatever it blocks is already blocked above)
            st = {}
        if AL.key_is_bad(st, ksha):
            why = "this key (sha256 %s...) was previously judged invalid (401) by the API leg; waiting for a new key" % ksha
        else:
            lim = AL.api_limit_of(st, ksha, now)
            if lim:
                why = "API account limit reached (%s); no API use before %s" % (str(lim.get("why") or "")[-120:], _fmt(lim.get("retry_at")))
    if why:
        skipped[API_ACCOUNT] = why
        return None
    reason = ("soon-to-expire promotional credit promoted ahead of subscription accounts: %s" % promoted_view.get("reason")) if promoted_view else \
        "no subscription account usable; using the claude account's Anthropic API key (sha256 %s..., pay-as-you-go)" % ksha
    return Choice(account=API_ACCOUNT, name=API_ACCOUNT.split(":", 1)[1], tier=TIER_PAID, model=model, config_dir=cfg_key,
                  why=reason, env={CONFIG_ENV: cfg_key, OAUTH_ENV: "", "ANTHROPIC_AUTH_TOKEN": ""},
                  skipped=dict(skipped), promoted=bool(promoted_view), key_sha=ksha, secret_env={API_KEY_ENV: key})


#: Only session ids of this shape are looked up in account dirs (never splice arbitrary strings into a glob).
_SID_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z_-]{7,79}$")
SESSION_AGY = "agy"
SESSION_CLAUDE = "claude"


def session_of(argv: Optional[Sequence[str]], *, env: Mapping[str, str], order: Sequence[str],
               cfg: Callable[[str], str]) -> dict:
    """Where the session to resume lives (module header "Session affinity") -> `{"id", "engine", "home"}`: `engine` = `SESSION_AGY` / `SESSION_CLAUDE` / "" (unrecognized);
    `home` = account name (when a claude session is found in exactly one subscription dir) / `AGY_ACCOUNT` / "". Never raises (undecidable = unrecognized = old behavior)."""
    from model_accounts import agyleg as AG  # noqa: PLC0415
    out = {"id": "", "engine": "", "home": ""}
    key = AG._resume_key(list(argv or ())) if argv else ""
    if not key:
        return out
    out["id"] = key
    try:
        if AG.conv_lookup(key, path=AG.state_path(env)):
            return dict(out, engine=SESSION_AGY, home=AGY_ACCOUNT)
    except Exception:  # noqa: BLE001  registry unreadable (no host root) = unrecognized
        return out
    if not _SID_RE.match(key):
        return out
    homes: Dict[str, List[str]] = {}
    for n in order:
        try:
            d = cfg(n)
        except Exception:  # noqa: BLE001
            continue
        if d and glob.glob(os.path.join(glob.escape(d), "projects", "*", glob.escape(key) + ".jsonl")):
            homes.setdefault(os.path.normpath(os.path.expanduser(d)), []).append(n)
    if not homes:
        return out
    if len(homes) == 1 and len(next(iter(homes.values()))) == 1:
        return dict(out, engine=SESSION_CLAUDE, home=next(iter(homes.values()))[0])
    return dict(out, engine=SESSION_CLAUDE)


def _agy_session_note(sid: str) -> str:
    return ("session %s to resume is an agy session: Claude subscription accounts / API key cannot resume it (cannot migrate across engines); only the same agy-hosted model can; "
            "to switch to a Claude account = drop --resume and start a new session (context carried over via enginecarry), then pick again" % sid)


def _agy_choice(*, model: str, argv: Optional[Sequence[str]], caller: str, cfg_any: str, now: float,
                skipped: Dict[str, str], env: Mapping[str, str], agy_usable=None,
                waits: Optional[Dict[str, float]] = None) -> Optional[Choice]:
    """agy tier (design §2.1 step 2): all criteria live in `agyleg`; any step undecidable -> None + reason (never raises).
    If `--resume` targets an agy session (registry) -> translation continues it (`conv`); "exhausted" only looks at the Claude group (`agyleg.CLAUDE_GROUP`)."""
    from model_accounts import agyleg as AG  # noqa: PLC0415
    if not argv:
        skipped[AGY_ACCOUNT] = "caller gave no claude command line (argv); cannot tell whether it translates to agy"
        return None
    off = AG.off_reason(env)
    if off:
        skipped[AGY_ACCOUNT] = off
        return None
    try:
        u = (agy_usable or (lambda: AG.usable(env=env, now=now, group=AG.quota_group(model) or AG.CLAUDE_GROUP)))()
        if not u.get("ok"):
            skipped[AGY_ACCOUNT] = "agy leg unavailable now (%s%s)" % (
                u.get("why") or "?", (", until %s" % _fmt(u.get("until"))) if u.get("until") else "")
            if waits is not None and isinstance(u.get("until"), (int, float)) and u["until"] > now:
                waits[AGY_ACCOUNT] = float(u["until"])
            return None
        sp = AG.state_path(env)
        plan = AG.translate(list(argv), conv_of=lambda k: AG.conv_lookup(k, path=sp), has_agent=AG.plugin_has_agent)
        if not plan.get("ok"):
            skipped[AGY_ACCOUNT] = "this command cannot be translated to agy: %s" % plan.get("why")
            return None
        agy_model = AG.agy_model(model.split("[", 1)[0].strip(), plan.get("effort") or "", u.get("models") or ())
        state = AG.state_path(env)        # returned argv runs in a fresh process (no host injected): state path and agy binary computed here, passed via env
    except Exception as e:  # noqa: BLE001
        skipped[AGY_ACCOUNT] = "agy leg undecidable (%s)" % type(e).__name__
        return None
    if not agy_model:
        skipped[AGY_ACCOUNT] = "agy catalog has no %s" % model
        return None
    menv = {AG.REAL_CLAUDE_ENV: str(argv[0]), AG.SITE_ENV: str(caller)[:80], CONFIG_ENV: cfg_any, OAUTH_ENV: "",
            AG.NO_FALLBACK_ENV: "1",      # the shim must not silently fall back to real claude / API key: the pool decides the next account (paid use is the caller's call)
            AG.ENV_STATE: state}          # shim is a fresh `python -m model_accounts.agyshim` process: finds the same agy state even without a host root (review M1)
    if u.get("bin"):
        menv[AG.BIN_ENV] = str(u["bin"])
    menv.update({k: "" for k in STRIP_FOR_SUB})
    why = ("continuing agy session %s on agy-provided %s (free quota)" % (plan["conv"], agy_model) if plan.get("conv")
           else "no subscription account usable -> agy-provided %s (free quota, ranked before API key)" % agy_model)
    return Choice(account=AGY_ACCOUNT, name=AGY_ACCOUNT.split(":", 1)[1], tier=TIER_AGY, model=model, config_dir=cfg_any,
                  why=why, env=menv,
                  skipped=dict(skipped), argv=[sys.executable, "-m", "model_accounts.agyshim"] + list(argv[1:]),
                  evidence={"agy_model": agy_model, "conv": plan.get("conv") or ""})


def pick(*, caller: str, model: str, allow_paid: bool, token_source, config_dir, avoid: Sequence[str] = (),
         no_keys: bool = False, argv: Optional[Sequence[str]] = None, order: Optional[Sequence[str]] = None,
         now: Optional[float] = None, env: Optional[Mapping[str, str]] = None,
         probe_fn: Optional[Callable[[str, str], dict]] = None, key_fetch: Optional[Callable[[str], str]] = None,
         mirror: Optional[Mapping] = None, key_state: Optional[Mapping] = None, state: Optional[Mapping] = None,
         creds=None, agy_usable=None, tiers: Optional[Sequence[str]] = None, record: bool = True) -> Pick:
    """Pick a Claude account usable right now (ladder: see module header) -> `Choice` or `Wait`. Quota read / key fetch / agy undecidable all become "tier unavailable + reason".

    Required: `caller` (who is picking, e.g. `gideon/runner`), `model` (**concrete** model; tier resolved by the caller first -- models are not the pool's concern), `allow_paid`,
    `token_source` (`files` / `store` / `{name: token}`), `config_dir` (`PER_ACCOUNT` / fixed dir / callable). No silent defaults (iron rule 3).
    `avoid`: accounts not to use this time (account id or bare subscription name; `claude-api:claude` / `agy:google` only by id). `no_keys`: no API key at all this time.
    `argv`: the claude command line to run (agy tier is considered only if given). Usage errors (no caller / model, unknown token_source / config_dir) -> `ValueError`.
    `tiers`: only these tiers (`pool.pick_for` asks tier by tier; None = whole ladder). Soon-to-expire credit follows the subscription tier (it already ranks before it).
    `record=False`: do not write a pick event to the ledger (used by `pool.pick_for` when probing tiers; it records the final choice itself)."""
    from model_accounts import balance as B  # noqa: PLC0415
    now = time.time() if now is None else now
    env = os.environ if env is None else env
    if not str(caller or "").strip():
        raise ValueError("caller is required (who is picking, e.g. gideon/runner)")
    if not str(model or "").strip():
        raise ValueError("model must be a concrete model (tier resolved by the caller first; models are not the pool's concern)")
    cfg = _config_dir_fn(config_dir)
    if token_source == "files" and isinstance(config_dir, str) and config_dir != PER_ACCOUNT:
        raise ValueError("token_source=files needs one config dir per account (the token lives there); for a fixed dir use token_source=store")
    order = list(order) if order is not None else B.env_order()
    want = set(tiers) if tiers is not None else {TIER_SUB, TIER_AGY, TIER_PAID}
    bad = want - {TIER_SUB, TIER_AGY, TIER_PAID}
    if bad:
        raise ValueError("unknown tier(s) in tiers: %r" % sorted(bad))
    avoid_set = set(avoid)
    fam = family_of(model)
    sess = session_of(argv, env=env, order=order, cfg=cfg)
    # agy session: real-claude tiers (subscription / paid) cannot resume or migrate it -> not candidates for this request (module header "Session affinity")
    agy_sess = sess["engine"] == SESSION_AGY
    toks = tokens_of(order, token_source, cfg, creds=creds) if not agy_sess else {}
    st = load() if state is None else state
    skipped: Dict[str, str] = {}
    if st.get("unreadable"):
        skipped["cooldown-ledger"] = "unreadable (%s); treated as no cooldown records this time" % st["unreadable"]
    if agy_sess and (TIER_SUB in want or TIER_PAID in want):
        skipped["session"] = _agy_session_note(sess["id"])
    waits: Dict[str, float] = {}
    live: List[str] = []
    for n in (order if not agy_sess else ()):
        aid = L.claude_id(n)
        if n in avoid_set or aid in avoid_set:
            skipped[aid] = "caller asked not to use it this time (avoid)"
            continue
        t = toks.get(n) or {}
        if not t.get("token"):
            skipped[aid] = t.get("why") or "no token"
            continue
        cd = active(st, aid, family=fam, token_fp=t["fp"], now=now)
        if cd:
            waits[n] = float(cd["until"])
            skipped[aid] = "cooling down until %s (%s; %s)" % (_fmt(cd["until"]), cd.get("scope"), str(cd.get("reason") or "")[:120])
            continue
        live.append(n)
    keys_ok = not no_keys and not agy_sess
    kstate: Mapping = {}
    prom: Dict[str, dict] = {}
    if keys_ok:
        from model_accounts import apikeys as K  # noqa: PLC0415
        from model_accounts import credit as C  # noqa: PLC0415
        kstate = K.load() if key_state is None else key_state
        prom = C.promoted(FAMILY, now=now, mirror=mirror, key_state=kstate)
    cfg_key = cfg("claude")
    choice: Optional[Choice] = None
    if API_ACCOUNT in prom and API_ACCOUNT not in avoid_set and TIER_SUB in want:
        choice = _key_choice(model=model, cfg_key=cfg_key, now=now, promoted_view=prom[API_ACCOUNT], key_state=kstate,
                             key_fetch=key_fetch, skipped=skipped, mirror=mirror, env=env)
    if choice is None and live and TIER_SUB in want:
        choice = _sub_choice(live, toks, model=model, cfg=cfg, now=now, probe_fn=probe_fn, skipped=skipped,
                             waits=waits, token_source=token_source,
                             prefer=sess["home"] if sess["engine"] == SESSION_CLAUDE else "")
    if choice is None and TIER_AGY in want:
        if AGY_ACCOUNT in avoid_set:
            skipped[AGY_ACCOUNT] = "caller asked not to use it this time (avoid)"
        else:
            choice = _agy_choice(model=model, argv=argv, caller=caller, cfg_any=cfg(order[0]) if order else cfg_key,
                                 now=now, skipped=skipped, env=env, agy_usable=agy_usable, waits=waits)
    if choice is None and keys_ok and allow_paid and API_ACCOUNT not in avoid_set and API_ACCOUNT not in skipped \
            and TIER_PAID in want:
        choice = _key_choice(model=model, cfg_key=cfg_key, now=now, promoted_view=None, key_state=kstate,
                             key_fetch=key_fetch, skipped=skipped, mirror=mirror, env=env)
    if choice is None:
        if TIER_PAID not in want:
            pass
        elif agy_sess:
            skipped[API_ACCOUNT] = "cannot resume agy session %s (runs real claude)" % sess["id"]
        elif API_ACCOUNT in avoid_set:
            skipped[API_ACCOUNT] = "caller asked not to use it this time (avoid)"
        elif not keys_ok:
            skipped.setdefault(API_ACCOUNT, "caller asked for no API key at all this time (no_keys)")
        elif not allow_paid:
            skipped.setdefault(API_ACCOUNT, "caller does not allow paid use")
        future = [t for k, t in waits.items() if t > now and (TIER_SUB in want or k == AGY_ACCOUNT)]
        wait = Wait(until=min(future) if future else None, reasons=skipped)
        if record:
            L.shadow(lambda: [L.event_rec("pick.wait", at=now, caller="claudepool.pick",
                                          detail={"family": FAMILY, "for": str(caller)[:80], "until": wait.until})])
        return wait
    picked = choice
    if record:
        L.shadow(lambda: [L.event_rec("pick", at=now, caller="claudepool.pick", account=picked.account,
                                      detail={"tier": picked.tier, "for": str(caller)[:80], "promoted": picked.promoted,
                                              "blind": picked.blind})])
    return picked


def _sub_choice(live: Sequence[str], toks: Mapping[str, dict], *, model: str, cfg, now: float, probe_fn,
                skipped: Dict[str, str], waits: Dict[str, float], token_source, prefer: str = "") -> Optional[Choice]:
    """Subscription tier: probe -> three states -> available ones, most headroom first; none available but some unprobeable -> try the first in order; all exhausted -> None.
    `prefer` = the account the resumed session lives on (`session_of`): it gets priority when it has quota (resume on the original account when usable)."""
    from model_accounts import balance as B  # noqa: PLC0415
    from model_accounts import failover as F  # noqa: PLC0415
    from model_accounts import reserve as RV  # noqa: PLC0415
    probes = _probe_all(live, toks, model=model, now=now, probe_fn=probe_fn)
    # Reserve line (`reserve.py`): accounts at the line are unusable for automated tasks and rank lower; the reason says "at reserve line", never "out of quota"
    probes = {n: RV.apply(L.claude_id(n), d) for n, d in probes.items()}
    avail, unknown = [], []
    for n in live:
        d = probes[n]
        state = F.quota_state(d)
        if state == F.QUOTA_AVAILABLE:
            avail.append(dict(d, account=n))
        elif state == F.QUOTA_UNKNOWN:
            unknown.append(n)
        else:
            ra = F._epoch(d.get("reset_at"))
            if ra and ra > now:
                waits[n] = ra
            skipped[L.claude_id(n)] = (str(d.get("reason") or "")[:200] if RV.is_reserved(d)
                                       else "probed out of quota: %s" % str(d.get("reason") or "")[:200])
    blind = False
    stayed = False
    if avail and prefer and prefer in [a["account"] for a in avail]:
        name, stayed = prefer, True
    elif avail:
        name = B.pick_most_headroom(avail)["account"]
    elif unknown:
        name, blind = unknown[0], True
        for n in unknown[1:]:
            skipped[L.claude_id(n)] = "quota unprobeable (%s); ranked after %s" % (str(probes[n].get("reason") or "")[:160], name)
    else:
        return None
    d = probes[name]
    ev = F.evidence(d)
    why = ("subscription account %s: quota unprobeable (%s); trying once in registration order (NOT treated as having quota)" % (name, str(d.get("reason") or "")[:160])
           if blind else "subscription account " + F.switch_reason(name, ev, str(d.get("reason") or "")))
    if stayed:
        why = "session to resume lives on %s and it has quota -> stay on the original account; " % name + why
    c = cfg(name)
    tok = toks[name]
    envd = {CONFIG_ENV: c}
    envd.update({k: "" for k in STRIP_FOR_SUB})
    return Choice(account=L.claude_id(name), name=name, tier=TIER_SUB, model=model, config_dir=c, why=why, env=envd,
                  evidence={"state": ev["state"], "basis": ev["basis"], "axes": ev["axes_text"],
                            "session_pct": d.get("session_pct"), "week_pct": d.get("week_pct"),
                            "week_models": dict(d.get("week_models") or {}),
                            "reset_at": d.get("reset_at"), "resets": dict(d.get("resets") or {}),
                            "cached": d.get("cached")},
                  skipped=dict(skipped), blind=blind, token_fp=tok["fp"],
                  token_source=token_source if isinstance(token_source, str) else "given",
                  secret_env={OAUTH_ENV: tok["token"]})


def read_now(name: str, *, token_source, config_dir, model: str, creds=None,
             probe_fn: Optional[Callable[[str, str], dict]] = None) -> dict:
    """Current quota of one subscription account (**fresh probe**, no cache; used by `pool.finish` to read "after the run") -> `quotahdr.decide` verdict; no token /
    probe failed -> `{"quota_unknown": True, "reason"}`. Never raises, never prints the token."""
    try:
        toks = tokens_of([name], token_source, _config_dir_fn(config_dir), creds=creds)
        tok = (toks.get(name) or {}).get("token")
        if not tok:
            return {"usable": False, "quota_unknown": True, "reason": (toks.get(name) or {}).get("why") or "no token"}
        if probe_fn is not None:
            return dict(probe_fn(name, tok) or {})
        from model_accounts import balance as B  # noqa: PLC0415
        from model_accounts import probe as P  # noqa: PLC0415
        from model_accounts import quotahdr as Q  # noqa: PLC0415
        r = Q.request(tok, model=model, timeout=B.DEFAULT_PROBE_TIMEOUT)
        B._observed(name, r)
        return Q.decide(http_status=r.get("http_status"), headers=r.get("headers") or {}, body=r.get("body") or "",
                        error=r.get("error") or "", session_max=P.DEFAULT_SESSION_MAX_PCT,
                        week_max=P.DEFAULT_WEEK_MAX_PCT)
    except Exception as e:  # noqa: BLE001
        return {"usable": False, "quota_unknown": True, "reason": "fresh probe failed (%s)" % type(e).__name__}


# ───────────────────────── classifying a failure ─────────────────────────
def classify_output(text: str, *, rc=None, is_error: bool = False, account: str = "") -> dict:
    """One finished claude call -> `{"outcome", "until", "scope", "why", "from_banner"}` (`outcome` in `OUTCOMES`). Pure
    (the 529 half of transient overload goes through a host slot, see `ratelimit.is_transient_overload`).

    All criteria are existing ones (do not write new ones): exit code `ratelimit.exit_failed`; a model family's own quota -> `limited` + scope `family:<family>`;
    account rate-limit banner -> `limited` (`until` = instant in the banner, None if unparseable; real limits checked first); Cloudflare 403 block page / 529 -> `transient`
    (checked before auth: the CLI wraps the block page as "Failed to authenticate"); auth failure -> `auth_failed`; agy shim's no-fallback line (`agyleg.NO_FALLBACK_TAG`)
    by kind; paid tier (`account=claude-api:claude`) first goes through
    `apikeys.classify_failure` (out of money / at limit -> `limited`, key rejected -> `auth_failed`). Other failures -> `failed` (not the account's fault)."""
    from model_accounts import failover as F  # noqa: PLC0415
    from model_accounts import ratelimit as RL  # noqa: PLC0415
    s = str(text or "")
    if not RL.exit_failed(rc, is_error):
        return {"outcome": "ok", "until": None, "scope": "all", "why": "", "from_banner": False}
    tail = s[-RL.TAIL_CHARS:].strip()
    base = {"until": None, "scope": "all", "why": tail[-300:], "from_banner": False}
    if account == AGY_ACCOUNT:
        from model_accounts import agyleg as AG  # noqa: PLC0415
        for line in reversed(tail.splitlines()):
            if line.startswith(AG.NO_FALLBACK_TAG):
                kind = line[len(AG.NO_FALLBACK_TAG):].strip().split(":", 1)[0].strip()
                return dict(base, outcome={"quota": "limited", "auth": "auth_failed"}.get(kind, "failed"))
    if account == API_ACCOUNT:
        from model_accounts import apikeys as K  # noqa: PLC0415
        k = K.classify_failure(API_ACCOUNT, s)
        if k == K.ST_ACCOUNT_LIMIT:
            return dict(base, outcome="limited")
        if k == K.ST_KEY_INVALID:
            return dict(base, outcome="auth_failed")
    fam = RL.model_quota_family(s)
    if fam or RL.should_failover(s):   # real rate limits first: don't let the overload branch grab a banner containing "try again later" etc. (see `should_failover` header)
        try:
            ra = RL.parse_reset_instant(tail)
        except Exception:  # noqa: BLE001 -- cannot compute = unparseable; never guess
            ra = None
        return dict(base, outcome="limited", until=F._epoch(ra), scope=("family:" + fam) if fam else "all",
                    from_banner=True)
    if RL.is_transient_overload(s):
        return dict(base, outcome="transient")
    if RL.is_auth_failure(s):
        return dict(base, outcome="auth_failed")
    return dict(base, outcome="failed")


def classify_session(st) -> dict:
    """`sessionstate.SessionState` (conclusion from the transcript tail) -> same shape as `classify_output` (used after each turn of a long session). Pure.
    `LIMITED` reset instant comes from structured transcript fields (or the banner it already parsed) -> `from_banner=False` (cool down to that instant, no backoff)."""
    from model_accounts import ratelimit as RL  # noqa: PLC0415
    from model_accounts import sessionstate as S  # noqa: PLC0415
    state = getattr(st, "state", "")
    detail = str(getattr(st, "detail", "") or "")
    base = {"until": None, "scope": "all", "why": detail[:300], "from_banner": False}
    if state == S.LIMITED:
        if getattr(st, "limit_type", "") == "api_account":
            return dict(base, outcome="limited")
        ra = getattr(st, "resets_at", None)
        fam = RL.model_quota_family(detail)
        return dict(base, outcome="limited", until=ra.timestamp() if ra is not None else None,
                    scope=("family:" + fam) if fam else "all")
    if state == S.AUTH:
        return dict(base, outcome="auth_failed")
    if state == S.TRANSIENT:
        return dict(base, outcome="transient")
    if state == S.FATAL:
        return dict(base, outcome="failed")
    if state == S.ENDED:
        return dict(base, outcome="ok", why="")
    # EMPTY (no transcript) / ACTIVE (stopped at the user turn, not finished) = no conclusion: NOT a success (would clear cooldowns and record fake samples)
    return dict(base, outcome="failed", why="transcript has no conclusion (%s)" % (state or "?"))


# ───────────────────────── reporting ─────────────────────────
def _limited_until(c: Mapping, *, account: str, now: float, st: Mapping):
    """Cooldown for a rate-limit hit -> `(until, source, new backoff count)`. See module header "Cooldown ledger"."""
    from model_accounts import ratelimit as RL  # noqa: PLC0415
    try:
        n = int(((st.get("backoff") or {}).get(account)) or 0)
    except (TypeError, ValueError):
        n = 0
    u = c.get("until")
    num = isinstance(u, (int, float)) and not isinstance(u, bool)
    if num and not c.get("from_banner") and u > now:
        return min(float(u), now + MAX_COOLDOWN_S), "header", 0
    ahead = (float(u) - now) if num else None
    wait, n2 = RL.next_wait_sec(ahead, n)
    return now + wait, ("banner" if ahead is not None and ahead > 0 else "cooldown"), n2


def report(account: str, outcome, *, text: str = "", until: Optional[float] = None, scope: str = "",
           token_fp: str = "", key_sha: str = "", token_source=None, config_dir=None, now: Optional[float] = None,
           key_fetch: Optional[Callable[[str], str]] = None, creds=None, path: Optional[str] = None,
           alert: bool = True, since: Optional[float] = None) -> dict:
    """Report the result of a run with `account` (account id or bare subscription name) -> what was recorded `{account, outcome, action, until, ...}`.

    `outcome`: one word from `OUTCOMES`, or the whole verdict from `classify_output` / `classify_session` (with `until` / `scope`).
    `until=`: a **structured** reset instant held by the caller (epoch seconds; cool down to that instant, no banner backoff).
    Subscription accounts: `token_fp` = fingerprint of the token used (`Choice.token_fp`); on auth failure, if `token_source` + `config_dir` are given, re-fetch credentials once and compare
    (changed = nothing recorded); if not given, record against that fingerprint. Paid tier: `key_sha` = first 8 hex of the sha256 of the key used (`Choice.key_sha`).
    `since`: when the run started (success only clears cooldowns recorded before it; `pool.finish` always passes it). Cooldown ledger not writable -> `StateBusy` (not recorded)."""
    now = time.time() if now is None else now
    c = dict(outcome) if isinstance(outcome, Mapping) else {"outcome": outcome}
    if until is not None:
        c["until"], c["from_banner"] = until, False
    if scope:
        c["scope"] = scope
    if text and not c.get("why"):
        c["why"] = text
    oc = c.get("outcome")
    if oc not in OUTCOMES:
        raise ValueError("outcome %r not in %r" % (oc, OUTCOMES))
    if account == API_ACCOUNT:
        return _report_key(oc, text=str(c.get("why") or text), now=now, key_fetch=key_fetch, key_sha=key_sha, since=since)
    if account == AGY_ACCOUNT:
        return _report_agy(oc, why=str(c.get("why") or text), now=now, since=since)
    name = _name_of(account)
    if not name or ":" in name:
        raise ValueError("unknown Claude account %r (subscription: name or claude:<name>; the other two tiers: %s / %s)"
                         % (account, API_ACCOUNT, AGY_ACCOUNT))
    aid = L.claude_id(name)
    note = L.scrub(" ".join(str(c.get("why") or text or "").split()))[-300:]
    if oc in ("transient", "failed"):
        return {"account": aid, "outcome": oc, "action": "none", "until": None,
                "basis": "transient (retry same account)" if oc == "transient" else "other failure, not the account's fault"}
    if oc == "ok":
        scopes = {"all"} | ({str(c["scope"])} if c.get("scope") else set())

        def _clear(st):
            rows = st["cooldowns"].get(aid) or {}
            gone = [sc for sc, r in rows.items() if sc in scopes and isinstance(r, Mapping)
                    and (since is None or float(r.get("at") or 0) <= float(since))]
            for sc in gone:
                rows.pop(sc, None)
            if not rows:
                st["cooldowns"].pop(aid, None)
            if "all" not in rows:
                st["backoff"].pop(aid, None)
            return bool(gone)
        had = _update(_clear, path=path)
        if had:
            L.shadow(lambda: [L.clear_rec(aid, at=now, evidence="reply", caller="claudepool.report")])
        return {"account": aid, "outcome": oc, "action": "cleared" if had else "none", "until": None}
    if oc == "auth_failed":
        if _token_changed(name, token_fp, token_source=token_source, config_dir=config_dir, creds=creds):
            return {"account": aid, "outcome": oc, "action": "token_changed", "until": None,
                    "basis": "credentials just changed (fingerprint differs); not blaming the new token; next pick will use it"}
        u = now + AUTH_COOLDOWN_S

        def _auth(st):
            st["cooldowns"].setdefault(aid, {})["all"] = {"until": u, "kind": "auth_failed", "reason": note,
                                                          "fp": token_fp, "at": now, "source": "cooldown"}
        _update(_auth, path=path)
        L.shadow(lambda: [L.limit_rec(aid, state=L.ST_AUTH_FAILED, at=now, until=u, until_source="cooldown",
                                      caller="claudepool.report", fp=token_fp, note=note)])
        if alert:
            _alert_auth(name, note, config_dir)
        return {"account": aid, "outcome": oc, "action": "cooldown", "until": u,
                "basis": "credentials rejected: cool down %d h, void once the token changes" % (AUTH_COOLDOWN_S // 3600)}
    sc = str(c.get("scope") or "all")
    box: Dict[str, object] = {}

    def _lim(st):
        u, src, n2 = _limited_until(c, account=aid, now=now, st=st)
        st["cooldowns"].setdefault(aid, {})[sc] = {"until": u, "kind": "limited", "reason": note, "fp": token_fp,
                                                   "at": now, "source": src}
        if n2:
            st["backoff"][aid] = n2
        else:
            st["backoff"].pop(aid, None)
        box.update(until=u, src=src)
    _update(_lim, path=path)
    L.shadow(lambda: [L.limit_rec(aid, state=L.ST_RATE_LIMITED, at=now, until=box["until"], until_source=box["src"],
                                  scope=sc, caller="claudepool.report", fp=token_fp, note=note)])
    return {"account": aid, "outcome": oc, "action": "cooldown", "until": box["until"], "scope": sc,
            "basis": {"header": "structured reset instant from caller", "banner": "instant from banner",
                      "cooldown": "reset instant unparseable / banner instant already past: backoff ladder"}[str(box["src"])]}


def _token_changed(name: str, token_fp: str, *, token_source, config_dir, creds) -> bool:
    """After an auth failure, re-fetch credentials once: current token fingerprint != the one used -> True. Undecidable (no source / fetch failed) -> False (record anyway)."""
    if not token_fp or token_source is None or config_dir is None:
        return False
    try:
        toks = tokens_of([name], token_source, _config_dir_fn(config_dir), force=True, creds=creds)
    except Exception:  # noqa: BLE001
        return False
    fp = (toks.get(name) or {}).get("fp") or ""
    return bool(fp) and fp != token_fp


def _alert_auth(name: str, note: str, config_dir) -> None:
    """Alert once on auth failure (`token.alert_missing`: throttling / dedup happen there). Never raises."""
    try:
        from model_accounts import token as T  # noqa: PLC0415
        cfg = _config_dir_fn(config_dir)(name) if config_dir is not None else ""
        T.alert_missing(T.TokenMissing(T.rejected_verdict(name, cfg, detail=note)), where="claudepool.report")
    except Exception:  # noqa: BLE001
        pass


def _report_key(outcome: str, *, text: str, now: float, key_fetch, key_sha: str = "", since: Optional[float] = None) -> dict:
    from model_accounts import apikeys as K  # noqa: PLC0415
    if outcome in ("transient", "failed"):
        return {"account": API_ACCOUNT, "outcome": outcome, "action": "none", "until": None}
    key = ""
    if not key_sha:
        try:
            key = K.fetch(API_ACCOUNT, now=now, fetcher=key_fetch)
        except Exception as e:  # noqa: BLE001
            return {"account": API_ACCOUNT, "outcome": outcome, "action": "none", "until": None,
                    "error": "cannot fetch key; cannot tell which one it was (%s)" % type(e).__name__}
        if not key:
            return {"account": API_ACCOUNT, "outcome": outcome, "action": "none", "until": None,
                    "error": "NAS has no such key"}
    ksha = key_sha or K.sha8(key)
    if outcome == "ok":
        st = K.load()
        if K.blocked(API_ACCOUNT, now=now, state=st):
            at = (st.get(API_ACCOUNT) or {}).get("limit_at") if isinstance(st.get(API_ACCOUNT), Mapping) else None
            if since is not None and isinstance(at, (int, float)) and float(at) > float(since):
                return {"account": API_ACCOUNT, "outcome": outcome, "action": "none", "until": None,
                        "basis": "limit was recorded after this run started (another process hit it); a late success does not clear it (review M4)"}
            K.clear_limit(API_ACCOUNT, now=now, caller="claudepool.report")
            return {"account": API_ACCOUNT, "outcome": outcome, "action": "cleared", "until": None}
        return {"account": API_ACCOUNT, "outcome": outcome, "action": "none", "until": None}
    kind = K.ST_ACCOUNT_LIMIT if outcome == "limited" else K.ST_KEY_INVALID
    row = K.mark(API_ACCOUNT, kind, key_sha=ksha, why=K.scrub(text, key), now=now, caller="claudepool.report")
    return {"account": API_ACCOUNT, "outcome": outcome, "action": kind, "until": row.get("limit_until")}


def _report_agy(outcome: str, *, why: str, now: float, since: Optional[float] = None) -> dict:
    """agy tier finished: out of quota -> mark exhausted (`agyleg.mark_exhausted`); auth lost -> mark logged out; success -> clear exhausted (only marks before `since`:
    an "exhausted" mark another process just set during the run is not erased by a late success, review M4); nothing else recorded."""
    from model_accounts import agyleg as AG  # noqa: PLC0415
    # Claude's agy account only consumes the Claude group: mark / clear per group (do not clear the Gemini group's exhaustion, and don't let it block this group)
    if outcome == "limited":
        u = AG.mark_exhausted(L.scrub(why), now=now, group=AG.CLAUDE_GROUP)
        return {"account": AGY_ACCOUNT, "outcome": outcome, "action": "exhausted", "until": u}
    if outcome == "auth_failed":
        AG.mark_not_logged_in(L.scrub(why), now=now)
        return {"account": AGY_ACCOUNT, "outcome": outcome, "action": "not_logged_in", "until": None}
    if outcome == "ok":
        had = AG.clear_exhausted(since=since, group=AG.CLAUDE_GROUP)
        return {"account": AGY_ACCOUNT, "outcome": outcome, "action": "cleared" if had else "none", "until": None}
    return {"account": AGY_ACCOUNT, "outcome": outcome, "action": "none", "until": None}


# ───────────────────────── status (read-only, no probing) ─────────────────────────
def status(*, token_source, config_dir, order: Optional[Sequence[str]] = None, now: Optional[float] = None,
           creds=None) -> List[dict]:
    """Current state of each Claude subscription account (read-only: token present?, fingerprint first 8, cooldown until; no probing, never prints tokens)."""
    from model_accounts import balance as B  # noqa: PLC0415
    now = time.time() if now is None else now
    order = list(order) if order is not None else B.env_order()
    cfg = _config_dir_fn(config_dir)
    toks = tokens_of(order, token_source, cfg, creds=creds)
    st = load()
    out = []
    for n in order:
        aid = L.claude_id(n)
        t = toks.get(n) or {}
        rows = {}
        for sc, r in ((st.get("cooldowns") or {}).get(aid) or {}).items():
            try:
                u = float((r or {}).get("until") or 0)
            except (TypeError, ValueError, AttributeError):
                continue
            if u > now:
                rows[sc] = {"until": u, "kind": r.get("kind"), "reason": str(r.get("reason") or "")[:160]}
        out.append({"account": aid, "config_dir": cfg(n), "has_token": bool(t.get("token")),
                    "token_fp": (t.get("fp") or "")[:8], "why": t.get("why") or "", "cooldowns": rows,
                    "unreadable": st.get("unreadable") or ""})
    return out
