# -*- coding: utf-8 -*-
"""model_accounts.codexpool -- account picking and reporting for the codex family (step 3 "codex joins the pool":
the three accounts get the same treatment as the two Claude accounts).

Design doc: `docs/design/codex.md` §7 (dev-harness design `docs/design/model-accounts.md` §2.2 / §8 / §9.2 step 3).
Requirement (2026-11-30): when workers see an account is out of quota, they should automatically move on to codex,
codex_a or codex_b. Decision: `bin/codex_auto` is kept, as a thin shell over the pool.

## The ladder (`pick`; callers must not build their own ordering)
1. Subscription tier: the three accounts (`codexauto.parse_accounts`) -- skip those with no credentials / cooling
   down locally / **out of quota per the zero-token read**; most headroom first, unreadable ones last in
   registration order (criterion `codexquota.rank`; quota is the server's copy => an account exhausted on another
   machine is known here after one read, without relying on the local cooldown ledger).
2. Paid tier: codex_a's OpenAI API key (`apikeys.KEYS["codex-api:codex_a"]`) -- only when the caller allows paid
   usage, the key is on the NAS, and the local ledger does not block it.
   How it runs: env `CODEX_API_KEY` + a **dedicated** CODEX_HOME (`api_home`; not codex_a's account directory:
   design V6, it would overwrite that account's subscription login).
   Warning: codex only honors `CODEX_API_KEY` in `codex exec`: interactive `codex` cannot use this tier
   (`--print-home` only returns the subscription tier).
Exception (design §2.5): when the paid key holds granted credit that expires soon and would not be used up at the
normal pace (`credit.promoted`) -> that key moves ahead of the subscription tier, regardless of "is paid allowed"
(unused credit is lost; a caller's one-off "no API key this time", `no_keys=True`, still applies).
Nothing usable -> `Wait` (earliest time an account frees up + why each account is unusable); the pool never sleeps
or spins.

## Reporting (`report`; the only criteria -- the dev-harness `modelcall` codex leg and the `bin/codex_auto` shell both call it)
- subscription account hits quota -> cool down until **the server's reset time** (one fresh zero-token quota read,
  `codexquota.cooldown_until`; `COOLDOWN_S` only if unreadable);
- subscription account credentials rejected -> cool down `COOLDOWN_S` (once the NAS pull / refresh fixes it, it is
  retried naturally when due; asking the refresher to force-refresh is the caller's `codexrejected` path);
- success -> clear a local cooldown if there is one;
- API key: out of money / limit reached -> `apikeys.mark(account_limit)`; key rejected -> marked bad by sha;
  success while the local ledger blocks it -> cleared.
Cooldowns are still recorded locally in `~/.codex_auto/accounts.json` (`codexauto.mark_limited`, shadow-written to
the ledger in the same step; switching reads over to the ledger is a later step).
"""
from __future__ import annotations

import dataclasses
import os
import time
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Union

from model_accounts import apikeys as K
from model_accounts import codexauto as A
from model_accounts import codexquota as CQ
from model_accounts import ledger as L

FAMILY = "codex"
API_ACCOUNT = "codex-api:codex_a"
TIER_SUB = "subscription"
TIER_PAID = "paid"
#: Dedicated CODEX_HOME for the paid tier (`state/<API_HOME_NAME>` under the host root; overridable via env). Holds only
#: the sessions / logs codex writes itself, never the key.
API_HOME_ENV = "MODEL_ACCOUNTS_CODEX_API_HOME"
API_HOME_NAME = "codex-api-home"
#: Key env vars codex would pick up if a child inherited them from its parent: the subscription tier always strips them
#: (empty value = unset), the paid tier only gets `CODEX_API_KEY`.
KEY_ENV_KEYS = ("CODEX_API_KEY", "OPENAI_API_KEY")
#: Cooldown when quota is hit but the reset time is unreadable / credentials are rejected (same constant as codex_auto;
#: env `CODEX_AUTO_COOLDOWN_SECONDS` still overrides).
COOLDOWN_S = A.DEFAULT_COOLDOWN_SECONDS
OUTCOMES = ("ok", "limited", "auth_failed")
#: Picking uses the zero-token quota read: one read of all three accounts takes about 1.7 s (measured 2026-11-30),
#: cached for `codexquota.DEFAULT_SNAPSHOT_TTL` seconds.


@dataclasses.dataclass
class Choice:
    account: str                      # account id (`codex:<name>` / `codex-api:codex_a`)
    name: str                         # account name (subscription tier = codex_auto's name; paid tier = the account the key belongs to)
    tier: str                         # subscription / paid
    home: str                         # CODEX_HOME for the child process
    why: str
    env: Dict[str, str]               # env without secrets (CODEX_HOME; empty value = key to unset)
    evidence: Dict[str, object] = dataclasses.field(default_factory=dict)
    skipped: Dict[str, str] = dataclasses.field(default_factory=dict)
    promoted: bool = False            # the paid tier was moved up because of "granted credit about to expire"
    key_sha: str = ""                 # first 8 hex chars of the paid key's sha256
    secret_env: Dict[str, str] = dataclasses.field(default_factory=dict, repr=False)

    def full_env(self) -> Dict[str, str]:
        """Full env (including the key) -- only ever hand it to `envout.deliver` to write a 0600 file; never print it."""
        return dict(self.env, **self.secret_env)

    def public(self) -> dict:
        d = dataclasses.asdict(self)
        d.pop("secret_env", None)
        d["kind"] = "choice"
        return d


@dataclasses.dataclass
class Wait:
    until: Optional[float]            # earliest time an account becomes usable (unknown = None)
    reasons: Dict[str, str]

    def public(self) -> dict:
        return {"kind": "wait", "until": self.until, "reasons": dict(self.reasons)}


Pick = Union[Choice, Wait]


def api_home(env: Optional[Mapping[str, str]] = None) -> str:
    env = os.environ if env is None else env
    forced = str(env.get(API_HOME_ENV) or "").strip()
    if forced:
        return os.path.abspath(os.path.expanduser(forced))
    from model_accounts import paths as _paths  # noqa: PLC0415
    return os.path.join(_paths.host_root(env), "state", API_HOME_NAME)


def _cooldown_s() -> int:
    return A._positive_int("CODEX_AUTO_COOLDOWN_SECONDS", COOLDOWN_S)


def _fmt(ts: Optional[float]) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "?"


def _limited_until(health: Mapping) -> Dict[str, float]:
    out = {}
    for name, row in (health.get("accounts") or {}).items():
        try:
            out[str(name)] = float((row or {}).get("limited_until") or 0)
        except (TypeError, ValueError):
            continue
    return out


def _key_choice(*, now: float, promoted_view: Optional[Mapping], key_state: Mapping,
                key_fetch: Optional[Callable[[str], str]], skipped: Dict[str, str],
                mirror: Optional[Mapping] = None) -> Optional[Choice]:
    """Paid tier: blocked by the local ledger / credit down to its reserve (not the early-use path) / no row on the NAS /
    cannot fetch / this key judged bad -> None (reason written to `skipped`)."""
    sp = K.spec(API_ACCOUNT)
    why = K.blocked(API_ACCOUNT, now=now, state=key_state)
    if not why and not promoted_view:
        from model_accounts import credit as _C  # noqa: PLC0415
        why = _C.paid_gate(API_ACCOUNT, now=now, mirror=mirror, key_state=key_state)
    if why:
        skipped[API_ACCOUNT] = why
        return None
    try:
        key = K.fetch(API_ACCOUNT, now=now, fetcher=key_fetch)
    except Exception as e:  # noqa: BLE001 -- unreachable / host did not inject secret_fetch: this tier is unusable; never raise to the caller
        skipped[API_ACCOUNT] = "cannot fetch the key (%s)" % K.scrub("%s: %s" % (type(e).__name__, e))[:200]
        return None
    if not key:
        skipped[API_ACCOUNT] = "the NAS has no %s row (the owner has not stored it yet: `model-accounts api put-key %s`)" % (sp.row, API_ACCOUNT)
        return None
    ksha = K.sha8(key)
    why = K.blocked(API_ACCOUNT, key_sha=ksha, now=now, state=key_state)
    if why:
        skipped[API_ACCOUNT] = why
        return None
    home = api_home()
    env = {"CODEX_HOME": home, "OPENAI_API_KEY": ""}
    reason = ("granted credit about to expire moved ahead of the subscription accounts: %s" % promoted_view.get("reason")) if promoted_view else \
        "no subscription account usable, using codex_a's OpenAI API key instead (sha256 %s..., pay-as-you-go)" % ksha
    return Choice(account=API_ACCOUNT, name=API_ACCOUNT.split(":", 1)[1], tier=TIER_PAID, home=home, why=reason,
                  env=env, skipped=dict(skipped), promoted=bool(promoted_view), key_sha=ksha,
                  secret_env={sp.env: key})


def pick(*, caller: str, allow_paid: bool, avoid: Sequence[str] = (), no_keys: bool = False,
         subscription_only: bool = False, now: Optional[float] = None,
         accounts: Optional[Sequence[A.Account]] = None, snapshot_fn: Optional[Callable] = None,
         health: Optional[Mapping] = None, key_fetch: Optional[Callable[[str], str]] = None,
         mirror: Optional[Mapping] = None, key_state: Optional[Mapping] = None,
         tiers: Optional[Sequence[str]] = None, record: bool = True) -> Pick:
    """Pick a codex account usable right now (ladder in the module docstring) -> `Choice` or `Wait`. Never raises
    (quota read / key fetch failures become "this tier unusable + reason").

    `avoid`: accounts not to use this time -- account ids (`codex:codex_a` / `codex-api:codex_a`) or a subscription
    account's bare name (`codex_a` = `codex:codex_a`); the paid tier only matches its own id (do not truncate
    `codex-api:codex_a` to `codex_a` and block the subscription account too). Callers track "already tried for this
    job" themselves.
    `subscription_only`: subscription tier only (interactive `codex` cannot use an API key -- the `bin/codex_auto`
    shell / `--print-home`).
    `tiers`: only these tiers (`pool.pick_for` asks tier by tier; None = the whole ladder). Credit about to expire
    goes with the subscription tier (it is ranked ahead of it).
    `record=False`: do not write the pick event to the ledger (used by `pool.pick_for` when probing tiers; it records
    the one finally handed out)."""
    want = set(tiers) if tiers is not None else {TIER_SUB, TIER_PAID}
    now = time.time() if now is None else now
    if not str(caller or "").strip():
        raise ValueError("caller is required (who is picking, e.g. dev-harness/modelcall)")
    avoid_set = set(avoid)
    if accounts is None:
        accounts = A.parse_accounts()
        A.ensure_store_auth(list(accounts))
    skipped: Dict[str, str] = {}
    usable = []
    for a in accounts:
        if a.name in avoid_set or ("codex:" + a.name) in avoid_set:
            skipped[a.name] = "caller said not to use it this time (avoid)"
        else:
            usable.append(a)
    logged = [(a.name, a.logged_in) for a in usable]
    live = [(a.name, a.home) for a, (_n, ok) in zip(usable, logged) if ok]
    snap = snapshot_fn or CQ.snapshot
    try:
        rows = snap(live) if live else {}
    except Exception as e:  # noqa: BLE001 -- the whole quota read blew up: treat every account as "unreadable" (neither as having quota nor as out of it)
        rows = {n: {"state": CQ.STATE_UNKNOWN, "reason": "quota read failed %s" % type(e).__name__} for n, _h in live}
    health = A.load_health() if health is None else health
    limited = _limited_until(health)
    order, why_skip = CQ.rank(logged, rows, limited_until=limited, now=now)
    skipped.update(why_skip)
    homes = {a.name: a.home for a in usable}
    keys_ok = not no_keys and not subscription_only
    kstate = (K.load() if key_state is None else key_state) if keys_ok else {}
    prom = {}
    if keys_ok:
        from model_accounts import credit as _C  # noqa: PLC0415
        prom = _C.promoted(FAMILY, now=now, mirror=mirror, key_state=kstate)
    choice: Optional[Choice] = None
    if API_ACCOUNT in prom and API_ACCOUNT not in avoid_set and TIER_SUB in want:
        choice = _key_choice(now=now, promoted_view=prom[API_ACCOUNT], key_state=kstate, key_fetch=key_fetch,
                             skipped=skipped, mirror=mirror)
    if choice is None and order and TIER_SUB in want:
        name = order[0]
        row = rows.get(name) or {}
        choice = Choice(account=L.codex_id(name), name=name, tier=TIER_SUB, home=homes[name],
                        why="subscription account %s: %s" % (name, row.get("reason") or "quota unreadable, tried first in registration order (not treated as having quota)"),
                        env=dict({"CODEX_HOME": homes[name]}, **{k: "" for k in KEY_ENV_KEYS}),
                        evidence=dict({k: row.get(k) for k in ("state", "max_used_pct", "headroom", "resets_at", "cached")},
                                      windows=[{k: w.get(k) for k in ("limit_id", "name", "used_pct", "resets_at")}
                                               for w in ((row.get("parsed") or {}).get("windows") or [])
                                               if isinstance(w, Mapping)]),
                        skipped=dict(skipped))
    if choice is None and keys_ok and allow_paid and API_ACCOUNT not in avoid_set and TIER_PAID in want:
        choice = _key_choice(now=now, promoted_view=None, key_state=kstate, key_fetch=key_fetch, skipped=skipped,
                             mirror=mirror)
    if choice is None:
        if keys_ok and not allow_paid and API_ACCOUNT not in skipped:
            skipped[API_ACCOUNT] = "caller does not allow paid usage"
        if API_ACCOUNT in avoid_set:
            skipped[API_ACCOUNT] = "caller said not to use it this time (avoid)"
        wait = Wait(until=_earliest([n for n, _h in live], limited, rows, now) if TIER_SUB in want else None,
                    reasons=skipped)
        if record:
            L.shadow(lambda: [L.event_rec("pick.wait", at=now, caller="codexpool.pick",
                                          detail={"family": FAMILY, "for": str(caller)[:80], "until": wait.until})])
        return wait
    if record:
        _ledger_pick(choice, caller, now)
    return choice


def _earliest(names: Sequence[str], limited: Mapping[str, float], rows: Mapping[str, Mapping],
              now: float) -> Optional[float]:
    """Earliest time an account becomes usable: only accounts pickable this time (have credentials, not avoided); each
    must wait until **both the local cooldown and the server reset have passed** (the max), and the earliest across
    accounts wins. An account with neither a cooldown nor an "exhausted until" time (unreadable / no time given)
    cannot give a time and is left out; none can -> None (unknown)."""
    ready = []
    for n in names:
        t = [limited.get(n, 0.0)]
        r = rows.get(n) or {}
        ra = r.get("resets_at") if isinstance(r, Mapping) else None
        if r.get("state") == CQ.STATE_EXHAUSTED and isinstance(ra, (int, float)):
            t.append(float(ra))
        best = max(t)
        if best > now:
            ready.append(best)
    return min(ready) if ready else None


def _ledger_pick(choice: Choice, caller: str, now: float) -> None:
    """Handing out an account = evidence that "someone is using this account" (for the quota-report window gate,
    `windowgate`). Shadow write, never raises."""
    L.shadow(lambda: [L.event_rec("pick", at=now, caller="codexpool.pick", account=choice.account,
                                  detail={"tier": choice.tier, "for": str(caller)[:80], "promoted": choice.promoted})])


# ───────────────────────── Reporting ─────────────────────────
def classify(account: str, text: str, *, returncode: Optional[int] = None, timed_out: bool = False) -> str:
    """One **failed** codex call -> `limited` / `auth_failed` / `""` (another failure, not the account's fault). Pure.
    Subscription accounts use `codexquota.classify_failure` (quota / auth word lists); the API key uses
    `apikeys.classify_failure` (out of money / key rejected)."""
    if account == API_ACCOUNT:
        k = K.classify_failure(API_ACCOUNT, text)
        return {K.ST_ACCOUNT_LIMIT: "limited", K.ST_KEY_INVALID: "auth_failed"}.get(k, "")
    kind = CQ.classify_failure(text, returncode=returncode, timed_out=timed_out)
    return {CQ.FAIL_QUOTA: "limited", CQ.FAIL_AUTH: "auth_failed"}.get(kind, "")


def report(account: str, outcome: str, *, text: str = "", now: Optional[float] = None,
           reader: Optional[Callable[[str], dict]] = None, key_fetch: Optional[Callable[[str], str]] = None,
           accounts: Optional[Sequence[A.Account]] = None, key_sha: str = "") -> dict:
    """Report the result of a run with `account` (account id or subscription account name) -> what was recorded
    `{account, outcome, action, until}`.

    `outcome`: `ok` / `limited` (quota hit / out of money) / `auth_failed` (credentials / key rejected). `text` = the
    verbatim failure text (redacted before going into the cooldown reason).
    `key_sha`: first 8 hex chars of the sha256 of the key used by that paid-tier run (`Choice.key_sha`) -- if given,
    record against it; do not fetch "the current" key (if the owner swapped keys meanwhile, a late failure would
    wrongly mark the new key bad); only fetch when not given."""
    if outcome not in OUTCOMES:
        raise ValueError("outcome %r is not in %r" % (outcome, OUTCOMES))
    now = time.time() if now is None else now
    if account == API_ACCOUNT:
        return _report_key(outcome, text=text, now=now, key_fetch=key_fetch, key_sha=key_sha)
    name = account.split(":", 1)[1] if account.startswith("codex:") else account
    accts = list(accounts) if accounts is not None else A.parse_accounts()
    home = {a.name: a.home for a in accts}.get(name)
    if home is None:
        raise ValueError("unknown codex account %r (registered: %s)" % (account, ", ".join(a.name for a in accts)))
    note = L.scrub(" ".join(str(text or "").split()))[-1500:]
    if outcome == "ok":
        lu = _limited_until(A.load_health()).get(name, 0.0)
        if lu > now:
            A.mark_limited(name, until=0, reason="codexpool.report: ok")
            return {"account": L.codex_id(name), "outcome": outcome, "action": "cleared", "until": None}
        return {"account": L.codex_id(name), "outcome": outcome, "action": "none", "until": None}
    if outcome == "limited":
        rows = CQ.snapshot([(name, home)], ttl=0, reader=reader, now=now)   # read the real reset time now (0 tokens)
        until = CQ.cooldown_until(rows.get(name), now=now, default_s=_cooldown_s())
        src = "server reset time" if (rows.get(name) or {}).get("resets_at") else "reset time unreadable, fixed cooldown"
        A.mark_limited(name, until=until, reason="codexpool: quota(%s): %s" % (src, note))
        return {"account": L.codex_id(name), "outcome": outcome, "action": "cooldown", "until": until, "basis": src}
    until = now + _cooldown_s()
    A.mark_limited(name, until=until, reason="codexpool: auth: %s" % note)
    return {"account": L.codex_id(name), "outcome": outcome, "action": "cooldown", "until": until,
            "basis": "credentials rejected (asking the refresher to force-refresh goes through codexrejected; the caller's job)"}


def _report_key(outcome: str, *, text: str, now: float, key_fetch, key_sha: str = "") -> dict:
    key = ""
    if not key_sha:
        try:
            key = K.fetch(API_ACCOUNT, now=now, fetcher=key_fetch)
        except Exception as e:  # noqa: BLE001
            return {"account": API_ACCOUNT, "outcome": outcome, "action": "none",
                    "error": "cannot fetch the key, so cannot tell which one to record (%s)" % type(e).__name__, "until": None}
        if not key:
            return {"account": API_ACCOUNT, "outcome": outcome, "action": "none", "error": "the NAS has no such key", "until": None}
    ksha = key_sha or K.sha8(key)
    if outcome == "ok":
        st = K.load()
        if K.blocked(API_ACCOUNT, now=now, state=st):
            K.clear_limit(API_ACCOUNT, now=now, caller="codexpool.report")
            return {"account": API_ACCOUNT, "outcome": outcome, "action": "cleared", "until": None}
        return {"account": API_ACCOUNT, "outcome": outcome, "action": "none", "until": None}
    kind = K.ST_ACCOUNT_LIMIT if outcome == "limited" else K.ST_KEY_INVALID
    row = K.mark(API_ACCOUNT, kind, key_sha=ksha, why=K.scrub(text, key), now=now, caller="codexpool.report")
    return {"account": API_ACCOUNT, "outcome": outcome, "action": kind, "until": row.get("limit_until")}


def status(*, now: Optional[float] = None, snapshot_fn: Optional[Callable] = None) -> List[dict]:
    """Current state of each codex account (read-only; does one zero-token quota read, cached). Used by
    `model-accounts codex status` and as the dashboard fallback."""
    now = time.time() if now is None else now
    accts = A.parse_accounts()
    snap = snapshot_fn or CQ.snapshot
    live = [(a.name, a.home) for a in accts if a.logged_in]
    try:
        rows = snap(live) if live else {}
    except Exception:  # noqa: BLE001
        rows = {}
    limited = _limited_until(A.load_health())
    out = []
    for a in accts:
        r = rows.get(a.name) or {}
        lu = limited.get(a.name, 0.0)
        out.append({"account": L.codex_id(a.name), "home": a.home, "logged_in": a.logged_in,
                    "cooldown_until": lu if lu > now else None, "state": r.get("state"), "reason": r.get("reason"),
                    "max_used_pct": r.get("max_used_pct"), "resets_at": r.get("resets_at")})
    return out
