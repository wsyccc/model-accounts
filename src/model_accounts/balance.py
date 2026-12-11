"""Account balancing (most-headroom) — the **shared** account picker for the cc persistent-session launcher and pod account assignment (REVIEW_GUIDE iron rules 1/5).

★ Since 2026-10-27, **headroom is read from the `POST /v1/messages` response headers** (`model_accounts.quotahdr`): for an account with a setup-token,
  one `max_tokens=1` request returns `anthropic-ratelimit-unified-5h/7d-*` headers that tell, all at once, "rate-limited or not + how much of the session/week is used +
  when it runs out". Before that we read `claude -p /usage`: with an injected token it **does not render the panel**, so session/week were always None and balancing degraded to plain order.
  The old path (`/usage` parsing) only runs in one case now: **the fallback valve is on and the account has no token** (`_probe_cli`). Spec:
  `docs/design/account-quota-probe.md`。

This module:
  · Account enumeration (**has a usable setup-token = selectable**; the old rule "config dir exists = logged in" is only used when the fallback valve is on)
  · Per-account probe (`probe_account`: one quota request → verdict) + short-TTL cache (local quota headers; cc and pod share one source of truth)
  · most-headroom selection (pure functions pick_most_headroom / headroom, testable)

Selection policy (decided 2026-07): **purely pick the most remaining** (headroom = 100 - max(session%, week%); the tighter of the two axes wins).
Accounts may alternate freely; no primary-account preference. Fail-open: only one logged-in account → use it; none can be probed / none has quota → pick by the fallback order below (no hard block, but loud).

Both paths share this module (single source of truth); the only difference is **whether they use the cache**:
  · cc-launch (reply_probe=False): quota-header cache within the TTL may be used directly (opening ×2 in a row does not send duplicate requests).
  · pick-account / account switch (reply_probe=True): **must probe live** (cache not read; the result is written back to the cache).
Only used when **creating a new session**: an existing session is reattached, its account is fixed, never re-picked.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

from model_accounts import childenv as _childenv
from model_accounts import probe
from model_accounts import host as _host

_tiers = _host.Lazy("tiertable")  # model tiers are not the pool's concern: host slot `tiertable`, resolved lazily (design model-accounts.md §5.1)
from model_accounts import token as _token

DEFAULT_ORDER = ["claude_all", "claude"]
DEFAULT_TTL = 90                 # quota cache TTL in seconds (opening ×2 in a row does not resend; only applies to readers with reply_probe=False)
#: Probe model: rate-limit windows are per model, so the probe must use the same tier as the heaviest use (kept verbatim in step with the default of the pod session slot `pod_session`, locked by
#: `tests/test_modelroute_slots.py::test_probe_defaults_stay_in_step_with_the_pod_session_slot`). Written as a **tier**:
#: resolved to a concrete model via the host slot `tiertable`'s `resolve` at the moment claude starts (dev-harness host = the NAS tier table).
DEFAULT_PROBE_MODEL = "high[1m]"
DEFAULT_PROBE_TIMEOUT = 60


# ───────────────────────── Pure functions (testable, no side effects) ─────────────────────────
def config_dir(account: str, home: str | None = None) -> str:
    """Account name → config dir. **Single source of truth** (2026-09-05, audit F-G-09):

      · absolute path → as is;
      · anything else → `~/.<account>`. **No special names** (the old `keychain` → `~/.claude` special case was removed with keychain mode, 2026-10-21; `keychain` now simply means `~/.keychain`).

    This table used to exist in four copies (`pod-launch.sh` / `pick-account.sh cfg_of` / `pick_claude_account.sh` / here),
    so the same account name could point at two different dirs on the pod-launch and account-pick sides. Shell now only calls
    `python3 -m accounts.balance config-dir <name>` (lint `tests/test_account_config_dir_parity.py`);
    the pure-shell fallback of the install script, `bin/account-config-dir.sh::acct_config_dir_fallback`, is locked to this by a behavior-parity check.
    """
    home = home or os.path.expanduser("~")
    if account.startswith("/"):
        return account
    return os.path.join(home, "." + account)


def _line(account, window: str):
    """This account's cap for automated tasks in this window: reserve line registered → that line (`reserve.cap`), else 100. No account → 100."""
    if not account:
        return 100
    from model_accounts import reserve as _RV  # noqa: PLC0415
    from model_accounts.ledger import claude_id as _cid  # noqa: PLC0415
    ln = _RV.cap(_cid(account), window, 100.0)
    return int(ln) if float(ln).is_integer() else ln


def headroom(session_pct, week_pct, account=None):
    """Remaining quota = line − the higher-usage axis (the tighter axis decides how much more can run). Line defaults to 100; if `account` is given and has a registered reserve line
    (`reserve.py`, e.g. `claude` weekly 90) → that window is measured against the line ("enough to finish" is also measured against the line, decided 2026-12-05). Both axes missing → None (unknown)."""
    vals = [_line(account, w) - p for w, p in (("5h", session_pct), ("7d", week_pct)) if isinstance(p, int)]
    return min(vals) if vals else None


def pick_most_headroom(probes: list[dict], *, honor_reserve: bool = True) -> dict:
    """probes (order preserved): each {account, usable, session_pct, week_pct} → {account, reason, headroom}.

    Pick order (three tiers; **the order is load-bearing**):
      1. Among accounts confirmed usable, pick the largest headroom (ties go to the earlier input; headroom is measured against the reserve line, `headroom(…, account)`);
      2. None confirmed usable, but some have **unknown quota** (`quota_unknown=True`) → take the first in order,
         with `degraded=True` and an explicit "unknown ≠ usable" (⛔ do not compare its headroom with "confirmed out of quota" accounts — the latter is a known fact);
      3. All confirmed unusable → fall back to the largest headroom among accounts **not at their reserve line**; no percentages at all → first in order (fail-open, no hard block, but loud).
         ⛔ An account with a registered reserve line that **cannot be ruled out** as at the line (`_past_line`: at the line, even if the verdict also carries a harder "rate-limited / over threshold"; or the line's window is unreadable)
         is excluded from tiers 2 and 3 (by design: never handed to any automated task; if undecidable, do not hand it out). If only such accounts remain for tiers 2/3 →
         `account=None` + `reserved_all=True` (callers treat it as "no account"; ⛔ do not fall back to it yourself).
    `honor_reserve=False` (the owner's own interactive session, `--owner-session`): headroom ignores the line (that slice is reserved for the owner in the first place).
    """
    if not probes:
        return {"account": None, "reason": "no logged-in account", "headroom": None}
    from model_accounts import reserve as _RV  # noqa: PLC0415
    from model_accounts.ledger import claude_id as _cid  # noqa: PLC0415
    enriched = [{**p, "headroom": headroom(p.get("session_pct"), p.get("week_pct"),
                                           p.get("account") if honor_reserve else None)} for p in probes]
    usable = [p for p in enriched if p.get("usable")]
    # ★ The fallback when everything is unusable **must be loud** (once on mac p1 at pod launch: claude's token got 401, claude_all weekly quota was 99%,
    #   and falling back to claude_all produced not a single warning). `degraded=True` + why each account is unusable; callers print it in the launch receipt.
    why_all = "" if usable else ";".join(
        "%s:%s" % (p.get("account"), p.get("reason") or "unusable") for p in enriched)
    def _past_line(p) -> bool:
        """Reserve line registered and the reading cannot rule out "at the line" (dev-review v0.6.1 round 2 #2/#3: `reserve.apply` does not tag `reserved` on verdicts already judged unusable,
        so judge directly from the reading here, ignoring `usable`). `honor_reserve=False` → always False."""
        a = p.get("account")
        if not honor_reserve or not a:
            return False
        cid = _cid(a)
        if not _RV.lines(cid):
            return False
        return _RV.is_reserved(p) or _RV.hit(cid, p) is not None or bool(_RV.unread(cid, p))

    unknown = [p for p in enriched if not p.get("usable") and p.get("quota_unknown") and not _past_line(p)]
    if not usable and unknown:
        u0 = unknown[0]
        return {"account": u0["account"], "headroom": None, "degraded": True,
                "reason": "⚠ no account confirmed usable; taking %s in order among those with unknown quota (unknown ≠ usable) — %s" % (u0["account"], why_all)}
    pool = usable if usable else [p for p in enriched if not _past_line(p)]   # all unusable → fall back among those that can be ruled out as at the line
    if not pool:
        return {"account": None, "headroom": None, "degraded": True, "reserved_all": True,
                "reason": "⚠ no usable account; the only fallback candidates are at their reserve line (or undecidable) (accounts at the reserve line are not handed to automated tasks) — %s" % why_all}
    known = [p for p in pool if p["headroom"] is not None]
    if known:
        best = max(known, key=lambda p: p["headroom"])  # max returns the first maximum → ties go to the earlier one
        note = "" if usable else " (⚠ all accounts unusable; falling back to the most remaining — %s)" % why_all
        return {"account": best["account"],
                "reason": f"most-headroom {best['headroom']}% ({best['account']}){note}",
                "headroom": best["headroom"], "degraded": not usable}
    first = pool[0]
    tail = "usable" if usable else "⚠ all accounts unusable — %s" % why_all
    return {"account": first["account"],
            "reason": f"no usage data, falling back to first in order {first['account']} ({tail})", "headroom": None,
            "degraded": not usable}


def logged_in_accounts(order: list[str], home: str | None = None, *, fallback: bool | None = None) -> list[str]:
    """Accounts in `order` **that can run automation** (order preserved).

    ★ (2026-10-12): criterion = the account has a usable setup-token (`accounts.token.ready_accounts`).
      The old criterion "does the config dir exist" also counted login-only accounts (on mac, claude_all only had a keychain login) → it got picked →
      the pod silently ran on login. Only with the fallback valve `HARNESS_CLAUDE_LOGIN_FALLBACK=on` does it revert to the old criterion.
    """
    fb = _token.fallback_on() if fallback is None else fallback
    if fb:
        return [a for a in order if os.path.isdir(config_dir(a, home))]
    return _token.ready_accounts(order, home)


def env_order() -> list[str]:
    raw = os.environ.get("ACCOUNT_ORDER", "").strip()
    return raw.split() if raw else list(DEFAULT_ORDER)


# ───────────────────────── Cache (local quota-header data, shared by cc and pod; old-format `/usage` text still readable) ─────────────────────────
def _repo_root() -> str:
    """Host repo root (`model_accounts.paths.host_root()`: env or host slot `host_root`; for dev-harness = the same dir that was derived from `__file__` before packaging). ⛔ Do not rename: tests stub `B._repo_root`."""
    from model_accounts import paths as _paths  # noqa: PLC0415
    return os.path.normpath(_paths.host_root())


def cache_file() -> str:
    p = os.environ.get("ACCOUNT_USAGE_CACHE")
    return p if p else os.path.join(_repo_root(), ".cache", "account-usage.json")


def load_cache(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_cache(path: str, cache: dict) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        pass


def cache_get(cache: dict, account: str, *, ttl: int, now: float):
    """Old-path (`/usage` text) cache: fresh hit → return the entry (with usage_out); stale/missing → None."""
    e = cache.get(account)
    if not e or "usage_out" not in e:
        return None
    return e if (now - float(e.get("ts", 0))) <= ttl else None


def cache_get_quota(cache: dict, account: str, *, ttl: int, now: float):
    """Quota-header cache: fresh hit → entry `{unified, http_status, ts}`; stale / missing / old format → None.

    ⛔ The cache holds only the quota-header subset (`quotahdr.unified_headers`): no token, no request headers.
    """
    e = cache.get(account) if isinstance(cache, dict) else None
    if not isinstance(e, dict) or not isinstance(e.get("unified"), dict) or not e["unified"]:
        return None
    try:
        age = now - float(e.get("ts", 0))
    except (TypeError, ValueError):
        return None
    return e if 0 <= age <= ttl else None


# ───────────────────────── Probe (side effect: one quota request; the old path spawns a claude -p subprocess) ─────────────────────────
def _claude_bin(home: str) -> str:
    return shutil.which("claude") or os.path.join(home, ".local", "bin", "claude")


def token_file(account, home=None) -> str:
    """Path of the account's `.oauth-token` — **one definition shared by the probe and the real run** (`failover.switch_env` calls it too)."""
    return _token.token_path(config_dir(account, home))


def read_token(account, home=None) -> str:
    """The account's oauth token (no file / unreadable / malformed → `""`). Reading is delegated to `accounts.token.check`."""
    v = _token.check(account=account, home=home)
    return v.token if v.ok else ""


#: Inherited env that must be **stripped first** before spawning claude (load-bearing, see `probe_env`).
_STRIP_ENV = ("CLAUDE_CONFIG_DIR", "CLAUDECODE", "AI_AGENT", "CLAUDE_EFFORT",
              "CLAUDE_CODE_OAUTH_TOKEN",
              # ★ API auth keys (2026-10-22, tier-3 API leg): measured — in `claude -p`, `ANTHROPIC_API_KEY` **overrides** the OAuth token;
              #   if inherited, we probe the API instead of this subscription account, and "has the subscription recovered" always reads "can reply" → wrongly switch back to the subscription / wrongly report recovery.
              "ANTHROPIC_AUTH_TOKEN") + _childenv.STRIP_API_EXACT   # = ANTHROPIC_API_KEY + tier-3 marker keys (a probe session is not an API session)


def probe_env(account, *, base=None, home=None) -> dict:
    """The env for the claude subprocess when probing one account.

    ★★ Load-bearing (2026-08-12, learned from a fix that nearly caused an incident): **the probe must use the same auth path as the real run**.
      Under the same `CLAUDE_CONFIG_DIR`, `.oauth-token` and that dir's login credentials (`.credentials.json`
      / keychain) are **two identities with two independent quota buckets** — verified on one host: the same prompt with the token returned
      `You've hit your session limit`, without the token returned `OK`. Therefore:
      · **whenever the account has a token file, it must be injected** (that is the identity the pod actually runs as);
      · **an inherited `CLAUDE_CODE_OAUTH_TOKEN` is always stripped first** (`pick_claude_account.sh` exports it)
        — not stripping it = probing this account with **another account's** credentials; the result describes that other account, **confidently wrong**.
      Together: the two auth keys of this env are **verbatim identical** to what `failover.switch_env`/`apply_env` hand to the real run
      (regression lock `tests/test_account_balance.py::test_probe_env_matches_the_real_run_env`).
    ★ The account has **no usable setup-token** → raises `accounts.token.TokenMissing` (only with the fallback valve on does it keep the old behavior
      "inject if present, else don't"). `probe_account` checks this **before** spawning, so the normal path never raises here.
    """
    src = os.environ if base is None else base
    env = {k: v for k, v in src.items() if k not in _STRIP_ENV}
    env.update(_childenv.HEADLESS_EXPORT)      # the probe is an unattended `claude -p` (keys/values live only in model_accounts.childenv)
    env["CLAUDE_CONFIG_DIR"] = config_dir(account, home)
    v = _token.check(account=account, home=home)
    if v.ok:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = v.token
    elif not _token.fallback_on():
        raise _token.TokenMissing(v, where="account probe")
    return env


def _run_claude(account, args, *, home, model, timeout, claude_bin=None):
    """Run `claude -p --model <model> <args>` with the account's config dir → (stdout+stderr, rc). Model passed explicitly (iron rule 4).

    The env is built by `probe_env` (**same auth path as the real run**, see its header comment).
    """
    env = probe_env(account, home=home)
    model = _tiers.resolve(_tiers.ENGINE_CLAUDE, model or DEFAULT_PROBE_MODEL)   # tier notation → concrete model
    cmd = [claude_bin or _claude_bin(home), "-p", "--model", model, *args]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        return ((r.stdout or "") + (r.stderr or ""), r.returncode)
    except subprocess.TimeoutExpired:
        return ("", 124)
    except OSError as e:
        return (str(e), 127)


def _quota_request(account, token, *, model, timeout):
    """Actually send one quota request (**test seam**: stubbed as `B._quota_request`, same shape as the old path's `_run_claude`).

    `model` is a tier or a concrete model → resolved via the tier table first; the `[1m]` suffix is stripped by `quotahdr.api_model`.
    ⛔ Never prints or returns the token (`quotahdr.request` returns only the quota-header subset + a redacted tail of the response body).
    """
    from model_accounts import quotahdr as _Q  # noqa: PLC0415
    m = _tiers.resolve(_tiers.ENGINE_CLAUDE, model or DEFAULT_PROBE_MODEL)
    return _Q.request(token, model=m, timeout=timeout)


def _observed(account, r: dict) -> None:
    """A real probe read quota headers → hand an observation to the host (slot `quota_observed`; raw input for the shadow measurement of quota-window warm-up start rules).
    Cache hits do not count (not a new probe); no headers read does not count. ⛔ Never raises, never blocks selection: host not injected / cannot record → treat as if nothing happened."""
    hdr = r.get("headers") if isinstance(r, dict) else None
    if not isinstance(r.get("http_status") if isinstance(r, dict) else None, int) or not hdr:
        return
    try:
        from model_accounts import host as _host  # noqa: PLC0415
        from model_accounts import quotahdr as _Q  # noqa: PLC0415
        u = _Q.unified_headers(hdr)
        if u:
            _host.get("quota_observed")(account, u, r["http_status"], time.time())
    except Exception:  # noqa: BLE001 —— observation is a side-car: host not injected (HostMissing) / switch off / outbox not writable must never affect selection
        pass


def _ledger_probe(account, r: dict, token: str) -> None:
    """The same real probe is also shadow-written to the NAS ledger (reading + server said rate-limited / 401 / allowed; mapping in `ledgermirror.claude_probe`).
    ⛔ Never raises, never connects to the DB (only appends to the local pending queue, `model_accounts.ledger` rule 1); passes only the token fingerprint, never the token."""
    try:
        from model_accounts import ledger as _L  # noqa: PLC0415
        from model_accounts import ledgermirror as _M  # noqa: PLC0415
        fp = _token.fingerprint(token)
        _L.shadow(lambda: _M.claude_probe(account, r, token_fp=fp, now=time.time(), caller="balance._probe_quota"))
    except Exception:  # noqa: BLE001
        pass


def _probe_quota(account, token, *, reply_probe, session_max, week_max, model, timeout,
                 usage_cache, ttl, now) -> dict:
    """Account with a setup-token: one quota request (or the cache within the TTL) → `quotahdr.decide`."""
    from model_accounts import quotahdr as _Q  # noqa: PLC0415
    hit = None
    if not reply_probe and usage_cache is not None:
        hit = cache_get_quota(usage_cache, account, ttl=ttl, now=now)
    if hit is not None:
        r = {"http_status": hit.get("http_status") if isinstance(hit.get("http_status"), int) else 200,
             "headers": hit["unified"], "body": "", "error": ""}
    else:
        r = _quota_request(account, token, model=model, timeout=timeout)
        _observed(account, r)
        _ledger_probe(account, r, token)
    v = _Q.decide(http_status=r.get("http_status"), headers=r.get("headers") or {}, body=r.get("body") or "",
                  error=r.get("error") or "", session_max=session_max, week_max=week_max)
    # `reply_probe` tells the truth: this time a request was **really sent** and the server replied (cache hit / no connection = False).
    v.update(account=account, cached=hit is not None, usage_out="",
             reply_probe=(hit is None and isinstance(r.get("http_status"), int)), reply_tail="")
    return v


def probe_account(account, *, reply_probe, session_max, week_max, model, timeout,
                  home, claude_bin=None, usage_cache=None, ttl=DEFAULT_TTL, now=None, honor_reserve: bool = True) -> dict:
    """Probe one account → verdict dict (shape of `quotahdr.decide` / old-path `probe.decide`) + {account, cached, usage_out, reply_probe}.

    ★ 2026-10-27: accounts with a setup-token **always** use the quota-header probe (`_probe_quota`): one `max_tokens=1`
      request checks rate limiting + reads session/week usage + gets the reset time (`reset_at`). `reply_probe` now only decides **whether the cache is used**:
      True = must probe live (account switch / pick-account), False = quota-header cache within the TTL is fine (cc-launch).
      Quota headers missing → `quota_unknown=True` (**unknown**); ⛔ never treated as usable.
    ★ The old path `_probe_cli` (`claude -p` reply + `/usage`) only runs when **the fallback valve is on and the account has no token**.
      It is structurally blind with an injected token (`/usage` does not render the panel) — do not use it for accounts with a token again;
      and do not try "skip injecting the token so the panel renders": that reads the quota of **a different identity** (see the signpost in the `probe` module header).
    ★ The return value must **truthfully carry `reply_probe`** (2026-08-11): downstream `failover.quota_state` uses it to tell "really probed" from "probed nothing".
    """
    now = now if now is not None else time.time()
    # ★ An account without a usable setup-token **is not probed**; it is judged "confirmed unusable" directly (⛔ not "unknown" —
    #   `failover.quota_state` sees usable=False with a reason lacking "probe call failed" and judges it exhausted, so it will not be tried blindly).
    tv = _token.check(account=account, home=home)
    if not tv.ok and not _token.fallback_on():
        return {"session_pct": None, "week_pct": None, "week_models": {}, "usable": False,
                "auth_failed": True, "token_missing": True,
                "reason": "missing setup-token: %s — fix: `bin/account-token pull --account %s`; if the NAS has none either, `bin/account-token mint %s`"
                          % (tv.reason, account, account),
                "account": account, "cached": False, "usage_out": "", "reply_probe": bool(reply_probe)}
    # Reserve line (decided 2026-12-05, criterion in `reserve.py`): an account at its line = unusable for automated tasks (`reserved` lets the display layer tell "at reserve line" ≠ "exhausted").
    # Honoring the line is the default (pick-account / account switch / read-only account view all go through here, fail-safe); the owner's own interactive session passes `honor_reserve=False` explicitly
    # (CLI `--owner-session`) — that slice of quota is reserved for the owner in the first place.
    from model_accounts import reserve as _RV  # noqa: PLC0415
    from model_accounts.ledger import claude_id as _cid  # noqa: PLC0415
    if not honor_reserve:
        _RV = _NoReserve  # noqa: N806
    if tv.ok:
        return _RV.apply(_cid(account), _probe_quota(account, tv.token, reply_probe=reply_probe, session_max=session_max,
                                                     week_max=week_max, model=model, timeout=timeout,
                                                     usage_cache=usage_cache, ttl=ttl, now=now))
    return _RV.apply(_cid(account), _probe_cli(account, reply_probe=reply_probe, session_max=session_max,
                                               week_max=week_max, model=model, timeout=timeout, home=home,
                                               claude_bin=claude_bin, usage_cache=usage_cache, ttl=ttl, now=now))


class _NoReserve:
    """Stand-in for `reserve`'s one function when `honor_reserve=False`: returns the verdict unchanged (a copy)."""

    @staticmethod
    def apply(_account, decision):
        return dict(decision or {})


def _probe_cli(account, *, reply_probe, session_max, week_max, model, timeout,
               home, claude_bin=None, usage_cache=None, ttl=DEFAULT_TTL, now=None) -> dict:
    """Old path (**only** when the fallback valve is on and this account has no setup-token): `claude -p` reply checks rate limiting + `/usage` extracts percentages.

    reply_probe=True: first send a real reply to check rate limiting (rate-limited/failed short-circuits, no /usage); False: reply_out='ok' (zero tokens, /usage only).
    ⚠ With `reply_probe=False`, step 1 is **hard-coded, never probed**; when both evidence sources are empty `decide` still ends with `usable=True` —
      downstream tells them apart via `reply_probe` in the return value (criterion in `failover.quota_state`).
    """
    reply_out, reply_rc = ("ok", 0)
    if reply_probe:
        from model_accounts.tokenhealth import PROBE_PROMPT  # noqa: PLC0415  —— the liveness prompt exists once (the session-text index recognizes probe sessions by it)
        reply_out, reply_rc = _run_claude(account, [PROBE_PROMPT],
                                          home=home, model=model, timeout=timeout, claude_bin=claude_bin)
        if probe.is_rate_limited(reply_out) or reply_rc != 0:
            v = probe.decide(reply_out=reply_out, reply_rc=reply_rc, usage_out="",
                             session_max=session_max, week_max=week_max)
            # `reply_tail`: tail of the probe reply (the rate-limit banner carries the reset time) — the tier-3 API leg records "this account is exhausted until when" from it.
            v.update(account=account, cached=False, usage_out="", reply_probe=True,
                     reply_tail=str(reply_out or "")[-400:])
            return v
    usage_out, cached = None, False
    if usage_cache is not None:
        hit = cache_get(usage_cache, account, ttl=ttl, now=now)
        if hit is not None:
            usage_out, cached = hit["usage_out"], True
    if usage_out is None:
        usage_out, _urc = _run_claude(account, ["/usage"], home=home, model=model,
                                      timeout=timeout, claude_bin=claude_bin)
    v = probe.decide(reply_out=reply_out, reply_rc=reply_rc, usage_out=usage_out,
                     session_max=session_max, week_max=week_max)
    v.update(account=account, cached=cached, usage_out=usage_out, reply_probe=bool(reply_probe))
    return v


def balance(*, order=None, reply_probe=False, session_max=None, week_max=None, model=None,
            timeout=None, ttl=None, home=None, claude_bin=None, use_cache=True, now=None,
            probe_fn=None, honor_reserve: bool = True) -> dict:
    """Enumerate logged-in accounts → probe (quota headers, TTL cache, concurrent for lower latency) → most-headroom. Returns {account, reason, headroom}.

    probe_fn: injectable (account)->decide_dict (lets tests skip the subprocess); default probes for real (injected probe results also go through the reserve line).
    `honor_reserve`: honors the reserve line by default (automated tasks); the owner's own interactive session passes False (`--owner-session`).
    """
    order = order or env_order()
    session_max = session_max if session_max is not None else int(os.environ.get("ACCOUNT_SESSION_MAX_PCT", probe.DEFAULT_SESSION_MAX_PCT))
    week_max = week_max if week_max is not None else int(os.environ.get("ACCOUNT_WEEK_MAX_PCT", probe.DEFAULT_WEEK_MAX_PCT))
    model = model or os.environ.get("ACCOUNT_PROBE_MODEL") or os.environ.get("POD_SESSION_MODEL") or DEFAULT_PROBE_MODEL
    timeout = timeout if timeout is not None else int(os.environ.get("ACCOUNT_PROBE_TIMEOUT", DEFAULT_PROBE_TIMEOUT))
    ttl = ttl if ttl is not None else int(os.environ.get("ACCOUNT_USAGE_TTL", DEFAULT_TTL))
    now = now if now is not None else time.time()
    home = home or os.path.expanduser("~")

    viable = logged_in_accounts(order, home)
    if not viable:
        # Return the first in order: downstream (podspawn child-env) will find the missing token, fail loudly and alert; we do not invent a usable account here.
        return {"account": order[0] if order else None,
                "reason": "no account has a usable setup-token (%s); falling back to first in order — spawning the subprocess will detect the missing token and alert"
                          % " ".join(order), "headroom": None, "degraded": True}
    from model_accounts import reserve as _RV  # noqa: PLC0415
    from model_accounts.ledger import claude_id as _cid  # noqa: PLC0415
    if len(viable) == 1 and not (honor_reserve and _RV.lines(_cid(viable[0]))):
        # Only one account: use it without probing — unless it has a registered reserve line (whether it is at the line needs a probe; decided 2026-12-05)
        return {"account": viable[0], "reason": f"only one logged-in account {viable[0]}, using it directly", "headroom": None}

    cpath = cache_file()
    cache = load_cache(cpath) if (use_cache and probe_fn is None) else {}

    def _one(a):
        if probe_fn is not None:
            v = dict(probe_fn(a)); v.setdefault("account", a); v.setdefault("cached", True)
            return _RV.apply(_cid(a), v) if honor_reserve else v
        return probe_account(a, reply_probe=reply_probe, session_max=session_max, week_max=week_max,
                             model=model, timeout=timeout, home=home, claude_bin=claude_bin,
                             usage_cache=(cache if use_cache else None), ttl=ttl, now=now,
                             honor_reserve=honor_reserve)

    if probe_fn is None:
        with ThreadPoolExecutor(max_workers=max(1, len(viable))) as ex:
            results = {a: v for a, v in zip(viable, ex.map(_one, viable))}
    else:
        results = {a: _one(a) for a in viable}

    probes, dirty = [], False
    for a in viable:
        v = results[a]
        probes.append(v)
        if use_cache and probe_fn is None and not v.get("cached"):
            if isinstance(v.get("unified"), dict) and v["unified"]:
                # quota-header subset (⛔ no token / request headers); only cache results that **did read headers**; unknown results are not cached
                cache[a] = {"unified": v["unified"], "http_status": v.get("http_status"), "ts": now}
                dirty = True
            elif v.get("usage_out"):
                cache[a] = {"usage_out": v["usage_out"], "ts": now}
                dirty = True
    if use_cache and probe_fn is None and dirty:
        save_cache(cpath, cache)
    return pick_most_headroom(probes, honor_reserve=honor_reserve)


#: CLI picker: no account can be handed to automated tasks (only accounts at the reserve line remain as fallback) → this exit code, empty stdout (same as `poolcli.EX_WAIT`).
EX_NO_ACCOUNT = 75


def main(argv=None) -> int:
    import argparse
    import sys
    # ── Three thin verbs (2026-09-05, audit F-G-09/F-G-25): pull "account name → dir / which accounts are logged in / account-switch env"
    #    back out of shell. When argv[0] is a verb, handle it here; otherwise this is the picker as before (argument shape unchanged).
    if argv is None:
        argv = sys.argv[1:]
    if argv and argv[0] in ("config-dir", "logged-in", "env"):
        vp = argparse.ArgumentParser(prog="accounts.balance " + argv[0])
        if argv[0] == "config-dir":
            vp.add_argument("account", help="account name (name → ~/.<name>; absolute path as is)")
            a = vp.parse_args(argv[1:])
            sys.stdout.write(config_dir(a.account))
            return 0
        if argv[0] == "logged-in":
            vp.add_argument("--order", help="override ACCOUNT_ORDER (space-separated); output keeps this order")
            a = vp.parse_args(argv[1:])
            order = a.order.split() if a.order else env_order()
            sys.stdout.write(" ".join(logged_in_accounts(order)))
            return 0
        vp.add_argument("account", help="env the child claude must override when switching to this account, one KEY=VAL per line (empty VAL = unset that key)")
        vp.add_argument("--env-file", dest="env_file", default="",
                        help="write full KEY=VAL into this file (0600, regular files only; caller creates it with mktemp and deletes it after reading). "
                             "Omitted = full values go nowhere, stderr prints only a redacted version; ⛔ never on stdout")
        a = vp.parse_args(argv[1:])
        from model_accounts import envout as _EO  # noqa: PLC0415
        from model_accounts.failover import switch_env  # noqa: PLC0415
        try:
            pairs = switch_env(a.account)
        except _token.TokenMissing as e:
            # rc 3 = this account has no usable setup-token. Emit no KEY=VAL — the caller sees non-zero and fails closed itself.
            if a.env_file:      # if given, always rewrite: the file must not keep the previous env
                try:
                    _EO.write_env_file(a.env_file, {})
                except _EO.EnvFileError:
                    pass
            _token.alert_missing(e, where="accounts.balance env")
            return 3
        # ★ The env (including the plaintext OAuth token) only goes into `--env-file`; stderr prints a redacted version; nothing on stdout.
        try:
            _EO.deliver(pairs, a.env_file, tag="[accounts.balance env]", err=sys.stderr)
        except _EO.EnvFileError as e:
            # rc 4 = env could not be delivered (file not writable / not a regular file). Caller sees non-zero and fails closed; ⛔ do not treat it as "switched".
            sys.stderr.write("[accounts.balance env] ⚠ could not deliver the new env (%s)\n" % e)
            return 4
        return 0
    ap = argparse.ArgumentParser(description="Account balancing: pick the logged-in account with the most remaining quota (stdout=account name, stderr=reason)")
    ap.add_argument("--order", help="override ACCOUNT_ORDER (space-separated)")
    ap.add_argument("--reply-probe", action="store_true", help="must probe live, bypassing the quota cache (pod / account-switch path; omitted = cache within the TTL is fine)")
    ap.add_argument("--session-max", type=int, default=None)
    ap.add_argument("--week-max", type=int, default=None)
    ap.add_argument("--model", default=None)
    ap.add_argument("--ttl", type=int, default=None)
    ap.add_argument("--no-cache", action="store_true")
    ap.add_argument("--owner-session", action="store_true",
                    help="the owner's own interactive session: ignore reserve lines (that slice of quota is reserved for exactly this kind of session); ⛔ never for automated tasks")
    a = ap.parse_args(argv)
    order = a.order.split() if a.order else None
    v = balance(order=order, reply_probe=a.reply_probe, session_max=a.session_max,
                week_max=a.week_max, model=a.model, ttl=a.ttl, use_cache=not a.no_cache,
                honor_reserve=not a.owner_session)
    sys.stderr.write((v.get("reason") or "") + "\n")
    if v.get("reserved_all"):
        return EX_NO_ACCOUNT        # ⛔ do not fall back to first in order: that may be exactly the account at its line
    acct = v.get("account") or (order or env_order())[0]
    sys.stdout.write(acct)
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
