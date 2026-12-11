# -*- coding: utf-8 -*-
"""model_accounts.agyleg — the **agy leg** of the Claude pool: the Claude Opus quota bundled with agy (Antigravity), ranked after "switch between subscriptions" and
before "API key (paid)" (decision 2026-11-30).

Manual: `docs/design/account-failover.md` §5.11 (the rules live only in this module; the manual just points here).

## Intent
Bring agy's bundled Opus into the normal Claude flow — not only for agy-launched runs, but under the same decisions as ordinary claude usage.

## Order (same ladder as `apileg`; do not reorder at call sites)
Switch subscriptions (`failover.pick_failover`) → no switch possible and every local subscription is recorded as exhausted (**the same** `apileg` markers + recheck) →
**this leg** (agy installed, logged in, model in catalog, not recorded as exhausted, command translatable) → else API leg → else wait as before.
agy has no command to query remaining quota ⇒ in the three-state rule it is always "unknown": it only gets a turn when no subscription "has quota" (= after subscriptions);
free ⇒ ranked before API.

## Three concerns, all decided here
1. **Can this call go to agy** (`ready` / `agy_model` / `translate`):
   · agy not installed / not logged in (`agy models` returns `Please sign in`) / switch off → unavailable, skipped **silently** ("installed but not logged in" on some machines is not a fault).
     Do not probe login state with a real `agy -p`: when not logged in it **hangs waiting for browser authorization** (measured 2026-11-30, 60 s timeout);
     `agy models` returns `Please sign in` instantly. Catalog and login state are cached in a small local state file (`READY_TTL_S` / `NOT_READY_TTL_S`).
   · Model = the agy-catalog model with the same name as the one the claude tier table requires (`claude_model_of`), effort baked into the name (`agy_model`);
     not in the catalog (Fable / Haiku) → this call does not go to agy.
   · The claude command line is checked flag by flag (`FLAG_RULES`): translatable flags are translated, harmless ones dropped, unreproducible ones (MCP config / tool allowlist / `--settings` with hooks
     / forked sessions …) → the whole call stays off agy (reasons listed per flag in `REFUSE_WHY`).
2. **Reroute at spawn time** (`route`, called once by wired call sites after env is computed and before spawning): argv[0] is replaced with `bin/claude-agy`,
   a **claude-shaped shim** (`model_accounts.agyshim`: accepts the claude command line, runs agy, emits claude-shaped output; the prompt goes via stdin, never argv),
   so the caller's parsing / rate-limit logic needs no change. Session affinity: `--resume` of an agy session (local registry `convs`) → can only continue on agy.
   On engine switch (claude session moved to agy / unresumable agy session moved back to claude) the original session's context is carried over: `model_accounts.enginecarry`.
3. **When exhausted**: the shim detects agy quota exhaustion (`agyauto.classify_result` → `FAIL_QUOTA`) → records "exhausted until" (`mark_exhausted`;
   retried after `EXHAUSTED_RECHECK_S`; free, a retry costs a few seconds) → **immediately** reruns the same command on the next tier (API leg / subscription unchanged);
   the caller sees a normal claude run. Lost auth works the same way (records "not logged in"). ⇒ this leg self-heals and sends no DM (rule 8: successful self-healing does not interrupt).

## Wiring (only registered call sites use this leg — registry `accounts.spawnsites.AGY_LEG`)
The env-building step passes `agy_ok=True` (`podspawn.plan_child_env` → `apileg.overlay(prefer_agy=True)`: all subscriptions exhausted + this leg usable →
**API not activated**, only `LEG_ENV=agy` is left in env), then calls `route(argv, env, where=…)`; a command that cannot be translated is switched to the API leg on the spot by `route`.
The switching layer (`failover.after_no_switch(agy_ok=True)`) works the same: returns `kind="agy"`, and the caller retries immediately as with "switch to API" (marker in env).
Unregistered call sites are unchanged byte for byte (still subscription → API).

## Switches
`AGY_CLAUDE_LEG=0/off/false/no` disables this leg; it also stays inactive when the master switch `ACCOUNT_FAILOVER=0` is off. `HARNESS_AGY_CLAUDE_LEG_STATE` overrides the state file location.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# ───────────────────────── Constants (single source of truth) ─────────────────────────
ENV_SWITCH = "AGY_CLAUDE_LEG"
ENV_STATE = "HARNESS_AGY_CLAUDE_LEG_STATE"
#: Where the agy binary is (same key `agyauto.agy_binary` reads; when the pool picks an agy account it hands the found binary to the shim).
BIN_ENV = "AGY_AUTO_BIN"
#: Marker the spawn overlay leaves for `route` (= `LEG_AGY`): all subscriptions exhausted, this leg usable, **API leg not activated**.
LEG_ENV = "HARNESS_CLAUDE_LEG"
LEG_AGY = "agy"
#: The real claude for shim fallback (the argv[0] `route` replaced) / call-site name / the note the shim adds when dropping a claude `--resume`
#: (used only when context carry-over fails, `model_accounts.enginecarry`).
REAL_CLAUDE_ENV = "HARNESS_AGY_REAL_CLAUDE"
SITE_ENV = "HARNESS_AGY_SITE"
FRESH_NOTE_ENV = "HARNESS_AGY_FRESH_NOTE"
#: `route` decided "the agy session to resume cannot be resumed" → the shim **does not touch agy**, starts a new session on the real claude and carries this agy session's context
#: (value = agy session id; env is already computed for the next tier by `route`, the shim does not recompute — recomputing would make the API leg log an extra spawn).
CARRY_FROM_ENV = "HARNESS_AGY_CARRY_FROM"
#: = "1": the shim (`agyshim`) does **not fall back** to the real claude / API key this time — if agy fails, fail as-is (line prefix `NO_FALLBACK_TAG` + kind + reason).
#: Always set by the pool's generic picker (`claudepool`'s agy slot, `pool.pick_for`): the pool decides the next account by the caller's order / paid policy; the shim must not switch on its own.
NO_FALLBACK_ENV = "MODEL_ACCOUNTS_AGY_NO_FALLBACK"
NO_FALLBACK_TAG = "[claude-agy no-fallback]"
#: Always stripped when inherited (`childenv.should_strip`): must not stick to the next level.
MARK_KEYS = (LEG_ENV, REAL_CLAUDE_ENV, SITE_ENV, FRESH_NOTE_ENV, CARRY_FROM_ENV, NO_FALLBACK_ENV)

_OFF = ("0", "off", "false", "no")
#: Catalog / login-state cache: usable → no `agy models` rerun for 6h; unusable (not logged in / cannot run) → recheck after 30 min (usable within half an hour of logging in).
READY_TTL_S = 6 * 3600
NOT_READY_TTL_S = 1800
MODELS_TIMEOUT_S = 25
#: How long after exhaustion to retry (agy gives no reset time; free + immediate shim fallback ⇒ a retry costs only a few seconds).
EXHAUSTED_RECHECK_S = 3600
#: agy quota is **per group** and groups are independent (`agy -p /usage` has two groups: "Claude and GPT models" / "Gemini Models", window-name suffixes
#: `@claude_gpt` / `@gemini`, `agypool.read_usage`). ⇒ "exhausted" is also recorded per group: a full Gemini group must not block agy-hosted Opus (2026-12-08: a full Gemini weekly quota was recorded as the whole leg exhausted, blocking the Opus slot for an hour and making a pod conclude "the original account is unusable"). Group name → model id prefixes.
QUOTA_GROUPS: Dict[str, Tuple[str, ...]] = {"claude_gpt": ("claude-", "gpt-"), "gemini": ("gemini-",)}
#: The group consumed by the Claude family's agy account (agy-hosted Opus etc.; claudepool / apileg check only this group for "exhausted").
CLAUDE_GROUP = "claude_gpt"
#: Session registry caps (entries / seconds): oldest evicted first. Lost entry = that agy session is no longer recognized; the caller's `--resume` goes to claude, finds no session → new session.
CONV_MAX = 300
CONV_TTL_S = 14 * 86400
LOCK_TIMEOUT_S = 10.0

#: effort suffixes of claude models in the agy catalog, low to high (only those present in the catalog are chosen).
EFFORT_LADDER = ("low", "medium", "high", "xhigh", "max")
DEFAULT_EFFORT = "high"

#: Unavailability reasons (closed vocabulary; for status / logs).
WHY_OFF = "off"
WHY_NO_BIN = "not_installed"
WHY_NOT_LOGGED_IN = "not_logged_in"
WHY_MODELS_FAILED = "models_failed"
WHY_EXHAUSTED = "exhausted"


def _err(s: str) -> None:
    try:
        sys.stderr.write(s + "\n")
    except Exception:  # noqa: BLE001
        pass


# ───────────────────────── Switch ─────────────────────────
def off_reason(env: Optional[Mapping[str, str]] = None) -> str:
    """Why this leg is off (empty string = on). Reads both the passed env and this process's env; off in either means off (same as `apileg.off_reason`)."""
    from model_accounts import failover as F  # noqa: PLC0415
    for e in ((os.environ,) if env is None or env is os.environ else (env, os.environ)):
        if not F.enabled(e):
            return "automatic account failover master switch is off (ACCOUNT_FAILOVER=0)"
        if (e.get(ENV_SWITCH) or "").strip().lower() in _OFF:
            return "agy leg switch is off (%s=0)" % ENV_SWITCH
    return ""


# ───────────────────────── State file (local, disposable) ─────────────────────────
def state_path(env: Optional[Mapping[str, str]] = None) -> str:
    env = os.environ if env is None else env
    forced = str(env.get(ENV_STATE) or os.environ.get(ENV_STATE) or "").strip()
    if forced:
        return forced
    from model_accounts import paths as _paths  # noqa: PLC0415
    default = os.path.join(_paths.host_root(env), "state", "claude-agy-leg.json")
    try:
        from model_accounts import host as _host  # noqa: PLC0415 — probe sandbox rewrites the location (dev-harness: probesandbox.ledger_path)
        return _host.get("ledger_path")(default)
    except Exception:  # noqa: BLE001
        return default


def read(path: Optional[str] = None) -> dict:
    from model_accounts import apileg as AL  # noqa: PLC0415 — same read / lock / atomic write (rule 5)
    return AL._load(path or state_path())


def update(fn: Callable[[dict], object], *, path: Optional[str] = None):
    """Same as `apileg.update` (same lock / atomic write); after writing back, shadow-write into the NAS ledger in this leg's shape (`_mirror`)."""
    from model_accounts import apileg as AL  # noqa: PLC0415
    return AL.update(fn, path=path or state_path(), mirror=_mirror)


def _mirror(before: dict, after: dict, ts: float) -> None:
    """One read-modify-write of the agy leg state file → ledger (exhausted until / logged in locally; mapping in `ledgermirror.agy_diff`; `ts` = the time `apileg.update` took inside the lock).
    Never raises."""
    from model_accounts import ledger as _L  # noqa: PLC0415
    from model_accounts import ledgermirror as _M  # noqa: PLC0415
    _L.shadow(lambda: _M.agy_diff(before, after, now=ts, machine=_L.machine(), caller="agyleg.update"))


# ───────────────────────── Catalog / login state ─────────────────────────
def parse_models(text: str) -> Tuple[Optional[bool], List[str]]:
    """`agy models` output → (logged in?, list of model ids). `Please sign in` → (False, []); no id extractable → (None, []) (undecidable)."""
    t = str(text or "")
    if "please sign in" in t.lower() or "authentication required" in t.lower():
        return False, []
    ids = []
    for line in t.splitlines():
        s = line.strip()
        if not s or s.lower().startswith(("fetching", "error")):
            continue
        tok = s.split()[0]
        if tok and all(c.isalnum() or c in "-._" for c in tok):
            ids.append(tok)
    return (True, ids) if ids else (None, [])


def _run_models(agy_bin: str) -> Tuple[int, str]:
    r = subprocess.run([agy_bin, "models"], capture_output=True, text=True, timeout=MODELS_TIMEOUT_S,
                       stdin=subprocess.DEVNULL, cwd=os.path.expanduser("~"))
    return r.returncode, (r.stdout or "") + "\n" + (r.stderr or "")


def catalog(*, env=None, now: Optional[float] = None, path: Optional[str] = None,
            run_models: Optional[Callable[[str], Tuple[int, str]]] = None, agy_bin: Optional[str] = None) -> dict:
    """Local agy catalog and login state (cached) → `{"ok", "why", "models", "bin", "at"}`. Call only when **actually using this leg** (never on the hot path)."""
    from model_accounts import agyauto  # noqa: PLC0415
    now = time.time() if now is None else now
    b = agy_bin if agy_bin is not None else agyauto.agy_binary()
    if not b:
        return {"ok": False, "why": WHY_NO_BIN, "models": [], "bin": "", "at": now}
    p = path or state_path(env)
    c = read(p).get("catalog")
    if isinstance(c, dict) and c.get("bin") == b:
        ttl = READY_TTL_S if c.get("ok") else NOT_READY_TTL_S
        if now - float(c.get("at") or 0) < ttl:
            return c
    try:
        rc, out = (run_models or _run_models)(b)
        logged, ids = parse_models(out)
        if logged is False:
            c = {"ok": False, "why": WHY_NOT_LOGGED_IN, "models": [], "bin": b, "at": now}
        elif logged and ids:
            c = {"ok": True, "why": "", "models": ids, "bin": b, "at": now}
        else:
            c = {"ok": False, "why": WHY_MODELS_FAILED, "models": [], "bin": b, "at": now,
                 "detail": "rc=%s %s" % (rc, out.strip()[-200:])}
    except Exception as e:  # noqa: BLE001 — cannot run = this leg is unavailable right now (never block the caller)
        c = {"ok": False, "why": WHY_MODELS_FAILED, "models": [], "bin": b, "at": now,
             "detail": "%s: %s" % (type(e).__name__, e)}
    try:
        update(lambda s: s.__setitem__("catalog", c), path=p)
    except Exception as e:  # noqa: BLE001
        _err("[claude-agy] cannot write catalog cache (%s: %s)" % (type(e).__name__, e))
    return c


def mark_not_logged_in(why: str, *, env=None, now: Optional[float] = None, path: Optional[str] = None) -> None:
    """Auth lost mid-run → set the catalog cache to "not logged in" (recheck after `NOT_READY_TTL_S`)."""
    now = time.time() if now is None else now

    def _fn(s):
        c = s.get("catalog") if isinstance(s.get("catalog"), dict) else {}
        s["catalog"] = {"ok": False, "why": WHY_NOT_LOGGED_IN, "models": [], "bin": c.get("bin") or "", "at": now,
                        "detail": str(why or "")[-200:]}
    update(_fn, path=path or state_path(env))


# ───────────────────────── Quota ─────────────────────────
def quota_group(model: str) -> str:
    """Model id (agy catalog entry `claude-opus-5-5-high` / `gemini-4-neon-high`, or claude-side `claude-opus-5-5`) → which agy quota group it consumes
    (a key of `QUOTA_GROUPS`); unrecognized → "" (caller records / checks against the whole leg; never guess). Pure function."""
    m = str(model or "").strip().lower()
    for g, prefixes in QUOTA_GROUPS.items():
        if m.startswith(prefixes):
            return g
    return ""


def _ex_until(e, now: float) -> Optional[float]:
    if isinstance(e, Mapping) and isinstance(e.get("until"), (int, float)) and float(e["until"]) > now:
        return float(e["until"])
    return None


def exhausted_until(st: Mapping, now: float, group: str = "") -> Optional[float]:
    """Recorded as exhausted and retry time not reached → that time; else None. `exhausted` = whole leg (recorded when the group was unknown / old state files);
    `exhausted_groups[<group>]` = that group. With `group` → the later of the whole-leg entry and this group's entry; without → whole-leg entry only
    (do not let one full group block callers asking "is the leg up?")."""
    if not isinstance(st, Mapping):
        return None
    us = [_ex_until(st.get("exhausted"), now)]
    gs = st.get("exhausted_groups")
    if group and isinstance(gs, Mapping):
        us.append(_ex_until(gs.get(group), now))
    known = [u for u in us if u is not None]
    return max(known) if known else None


def exhausted_why(st: Mapping, group: str = "") -> str:
    """Original text (scrubbed) of the `exhausted_until` entry (group entry preferred; for status / reasons)."""
    if not isinstance(st, Mapping):
        return ""
    gs = st.get("exhausted_groups")
    e = gs.get(group) if group and isinstance(gs, Mapping) else None
    if not isinstance(e, Mapping):
        e = st.get("exhausted")
    return str(e.get("why") or "") if isinstance(e, Mapping) else ""


def mark_exhausted(why: str, *, env=None, now: Optional[float] = None, path: Optional[str] = None,
                   group: str = "") -> float:
    """Record "exhausted" until `now + EXHAUSTED_RECHECK_S`. `group` = the group that hit the limit (`quota_group(model that ran)`); unknown → whole leg."""
    now = time.time() if now is None else now
    until = now + EXHAUSTED_RECHECK_S
    if group and group not in QUOTA_GROUPS:
        raise ValueError("agy quota group %r not in %r" % (group, sorted(QUOTA_GROUPS)))
    rec = {"at": now, "until": until, "why": str(why or "")[-300:]}

    def _fn(s):
        if group:
            gs = s.get("exhausted_groups") if isinstance(s.get("exhausted_groups"), dict) else {}
            gs[group] = rec
            s["exhausted_groups"] = gs
        else:
            s["exhausted"] = rec
    update(_fn, path=path or state_path(env))
    return until


def clear_exhausted(*, env=None, path: Optional[str] = None, since: Optional[float] = None, group: str = "") -> bool:
    """Clear "exhausted". `since` = when that run started: clear only entries recorded before it (later ones were just hit by another process's run; a late success must not erase them); None = clear all as before.
    `group` = the group that succeeded: clear that group + the whole-leg entry (that group works = the leg is up); **other groups untouched** (one group succeeding says nothing about another's quota).
    No `group` = old behavior: clear the whole-leg entry and all groups."""
    def _old(ex) -> bool:
        if not isinstance(ex, Mapping):
            return True
        try:
            at = float(ex.get("at") or 0)
        except (TypeError, ValueError):
            at = 0.0
        return since is None or at <= float(since)

    def _fn(s):
        had = False
        if "exhausted" in s and _old(s.get("exhausted")):
            had = s.pop("exhausted", None) is not None or had
        gs = s.get("exhausted_groups")
        if isinstance(gs, dict):
            for g in ([group] if group else list(gs)):
                if g in gs and _old(gs.get(g)):
                    gs.pop(g, None)
                    had = True
            if not gs:
                s.pop("exhausted_groups", None)
        elif gs is not None:
            s.pop("exhausted_groups", None)
        return had
    return bool(update(_fn, path=path or state_path(env)))


# ───────────────────────── Models ─────────────────────────
def claude_model_of(spec: Optional[str]) -> str:
    """claude `--model` value → concrete claude model (strip `[1m]`); empty = claude default tier (`BUILTIN_DEFAULT_TIER`).
    Tier spelling → look up the claude tier table; family alias (`opus` …) → the first slot of that family in the tier table. Unrecognized → unchanged.
    Host without a tier table (the shim returned by the pool's generic picker is a fresh `python -m model_accounts.agyshim` process, and hosts like Gideon have no tier table):
    concrete model ids (`claude-…`) returned unchanged (strip `[1m]`), other spellings undecidable → "" (never guess)."""
    from model_accounts import host as _host  # noqa: PLC0415
    T = _host.Lazy("tiertable")  # tier rules live in the host (slot tiertable; model tiers are not the pool's concern)
    s = str(spec or "").strip()
    if "tiertable" not in _host.provided():
        base = s.split("[", 1)[0].strip()
        return base if base.lower().startswith("claude-") and len(base) > len("claude-") else ""
    if not s:
        s = T.BUILTIN_DEFAULT_TIER[T.ENGINE_CLAUDE]
    if T.parse_spec(s) is not None:
        try:
            s = T.resolve(T.ENGINE_CLAUDE, s)
        except Exception:  # noqa: BLE001
            return ""
    s = s.split("[", 1)[0].strip()
    if s.lower() in T.CLAUDE_FAMILIES:
        for cell in T.CELLS.get(T.ENGINE_CLAUDE, ()):
            try:
                m = T.resolve(T.ENGINE_CLAUDE, cell).split("[", 1)[0].strip()
            except Exception:  # noqa: BLE001
                continue
            if T.model_family(m) == s.lower():
                return m
        return ""
    return s


def agy_model(claude_model: str, effort: str, models: Iterable[str]) -> str:
    """Concrete claude model + effort → the agy catalog entry (`<model>-<effort>`); model not in catalog → "".
    effort = the highest catalog level not above the request; if all are above → the lowest."""
    base = str(claude_model or "").strip().lower()
    if not base:
        return ""
    have = {}
    for m in models or ():
        ml = str(m).strip().lower()
        if ml.startswith(base + "-") and ml[len(base) + 1:] in EFFORT_LADDER:
            have[ml[len(base) + 1:]] = str(m).strip()
    if not have:
        return ""
    want = str(effort or "").strip().lower()
    want = want if want in EFFORT_LADDER else DEFAULT_EFFORT
    idx = EFFORT_LADDER.index(want)
    below = [e for e in EFFORT_LADDER[:idx + 1] if e in have]
    pick = below[-1] if below else [e for e in EFFORT_LADDER if e in have][0]
    return have[pick]


# ───────────────────────── claude command line → agy ─────────────────────────
#: claude flag → (takes a value?, handling). Handling: `print` (-p) / `model` / `effort` / `fmt` / `drop` (harmless, dropped) / `skip_perm` /
#: `perm_mode` / `settings` / `resume` / `session_id` / `agent` / `add_dir` / `json_schema` / `refuse` (whole call stays off agy).
#: Unlisted flags are always refused (unknown = cannot vouch for it).
FLAG_RULES: Dict[str, Tuple[bool, str]] = {
    "-p": (False, "print"), "--print": (False, "print"),
    "--model": (True, "model"), "--effort": (True, "effort"), "--output-format": (True, "fmt"),
    "--verbose": (False, "drop"), "--include-partial-messages": (False, "drop"),
    "--max-turns": (True, "drop"), "--fallback-model": (True, "drop"), "--setting-sources": (True, "drop"),
    "--dangerously-skip-permissions": (False, "skip_perm"), "--permission-mode": (True, "perm_mode"),
    "--settings": (True, "settings"),
    "--resume": (True, "resume"), "-r": (True, "resume"), "--session-id": (True, "session_id"),
    "--agent": (True, "agent"), "--add-dir": (True, "add_dir"), "--json-schema": (True, "json_schema"),
    "--fork-session": (False, "refuse"), "--continue": (False, "refuse"), "-c": (False, "refuse"),
    "--mcp-config": (True, "refuse"), "--strict-mcp-config": (False, "refuse"),
    "--allowedTools": (True, "refuse"), "--allowed-tools": (True, "refuse"),
    "--disallowedTools": (True, "refuse"), "--disallowed-tools": (True, "refuse"), "--tools": (True, "refuse"),
    "--append-system-prompt": (True, "refuse"), "--system-prompt": (True, "refuse"), "--agents": (True, "refuse"),
    "--input-format": (True, "refuse"),
}
REFUSE_WHY: Dict[str, str] = {
    "--fork-session": "agy cannot fork a new session from an existing one",
    "--continue": "\"continue the most recent session\" does not mean the same session on agy", "-c": "same as --continue",
    "--mcp-config": "agy has no flag to attach an MCP config for a single run (pr-qa's browser MCP cannot be reproduced)",
    "--strict-mcp-config": "same as --mcp-config",
    "--allowedTools": "agy has no tool allowlist; a read-only review would become writable", "--allowed-tools": "same as --allowedTools",
    "--disallowedTools": "agy has no tool denylist", "--disallowed-tools": "same as --disallowedTools", "--tools": "same as --allowedTools",
    "--append-system-prompt": "agy has no flag to append a system prompt", "--system-prompt": "same as --append-system-prompt",
    "--agents": "agy does not understand ad-hoc subagent JSON", "--input-format": "the caller is feeding stream-json itself; the shim does not take over",
}
#: `--permission-mode` value → agy flags; unlisted ones (`default` / `dontAsk` / `auto` …) = rely on an allowlist or interactive confirmation, not reproducible on agy → refuse.
PERM_MODE_MAP: Dict[str, Tuple[str, ...]] = {
    "bypassPermissions": ("--dangerously-skip-permissions",),
    "plan": ("--mode", "plan"),
    "acceptEdits": ("--mode", "accept-edits"),
}
#: Harmless `--settings` keys that are dropped (no agy equivalent and not gate-bearing); any other key (hooks / permissions …) → refuse.
DROPPABLE_SETTINGS = ("autoMemoryEnabled",)


def _split(tok: str) -> Tuple[str, Optional[str]]:
    if tok.startswith("--") and "=" in tok:
        k, v = tok.split("=", 1)
        return k, v
    return tok, None


def _settings_ok(raw: str) -> Tuple[bool, str]:
    s = str(raw or "").strip()
    try:
        obj = json.loads(s) if s.startswith("{") else None
    except ValueError:
        obj = None
    if obj is None and s and os.path.isfile(s):
        try:
            with open(s, encoding="utf-8") as fh:
                obj = json.load(fh)
        except (OSError, ValueError):
            obj = None
    if not isinstance(obj, dict):
        return False, "--settings is not a JSON object"
    extra = sorted(k for k in obj if k not in DROPPABLE_SETTINGS)
    if extra:
        return False, "--settings contains %s (hooks / permissions cannot be reproduced on agy)" % ", ".join(extra)
    return True, ""


def translate(argv: Sequence[str], *, conv_of: Optional[Callable[[str], str]] = None,
              has_agent: Optional[Callable[[str], bool]] = None, fresh_ok: bool = False) -> dict:
    """Full claude argv (including argv[0]) → what agy needs (pure function; IO via two callbacks). Always returns a dict:

    `ok` / `why` (the item that cannot be translated) / `model_spec` / `effort` / `fmt` (text|json|stream-json) / `prompt` (None = read from stdin) /
    `agy_flags` (excluding model, format, session, prompt) / `session_key` (the session id the caller knows: from `--session-id` or `--resume`) /
    `conv` (agy session id to continue) / `dropped_resume` (a claude session's `--resume` was dropped under `fresh_ok`) /
    `dropped_key` (the dropped claude session id — the shim uses it to find the transcript and carry context to agy, `model_accounts.enginecarry`) /
    `claude_fresh` (claude argv with `--resume <agy session>` removed — used when the shim falls back to claude) /
    `claude_bare` (`claude_fresh` minus the positional prompt — used when the shim sends "carried context + prompt" via stdin)."""
    out = {"ok": False, "why": "", "model_spec": "", "effort": "", "fmt": "text", "prompt": None, "agy_flags": [],
           "session_key": "", "conv": "", "dropped_resume": False, "dropped_key": "", "claude_fresh": list(argv),
           "claude_bare": list(argv)}
    toks = list(argv[1:])
    positional: List[str] = []
    pos_idx: List[int] = []
    flags: List[str] = []
    printed = False
    resume_key = ""
    resume_idx: List[int] = []
    i = 0
    while i < len(toks):
        raw = toks[i]
        if raw == "--":
            positional.extend(toks[i + 1:])
            pos_idx.extend(range(i + 1, len(toks)))
            break
        if not raw.startswith("-") or raw == "-":
            positional.append(raw)
            pos_idx.append(i)
            i += 1
            continue
        name, inline = _split(raw)
        rule = FLAG_RULES.get(name)
        if rule is None:
            out["why"] = "unknown flag %s (not registered in agyleg.FLAG_RULES)" % name
            return out
        takes, kind = rule
        val = None
        start = i
        if takes:
            if inline is not None:
                val = inline
            elif i + 1 < len(toks):
                val = toks[i + 1]
                i += 1
            else:
                out["why"] = "flag %s is missing its value" % name
                return out
        i += 1
        if kind == "refuse":
            out["why"] = "%s: %s" % (name, REFUSE_WHY.get(name, "cannot be reproduced on agy"))
            return out
        if kind == "print":
            printed = True
        elif kind == "model":
            out["model_spec"] = val or ""
        elif kind == "effort":
            out["effort"] = val or ""
        elif kind == "fmt":
            if val not in ("text", "json", "stream-json"):
                out["why"] = "unknown --output-format %s" % val
                return out
            out["fmt"] = val
        elif kind == "skip_perm":
            if "--dangerously-skip-permissions" not in flags:
                flags.append("--dangerously-skip-permissions")
        elif kind == "perm_mode":
            mapped = PERM_MODE_MAP.get(val or "")
            if not mapped:
                out["why"] = "--permission-mode %s: relies on an allowlist / interactive confirmation, cannot be reproduced on agy" % val
                return out
            if not (mapped == ("--dangerously-skip-permissions",) and mapped[0] in flags):
                flags.extend(mapped)
        elif kind == "settings":
            ok, why = _settings_ok(val or "")
            if not ok:
                out["why"] = why
                return out
        elif kind == "resume":
            resume_key = val or ""
            resume_idx = list(range(start, i))
        elif kind == "session_id":
            out["session_key"] = val or ""
        elif kind == "agent":
            if has_agent is not None and not has_agent(val or ""):
                out["why"] = "--agent %s: no such expert in agy's dev-harness plugin (run bin/agy-plugin-render first)" % val
                return out
            flags.extend(["--agent", val or ""])
        elif kind == "add_dir":
            flags.extend(["--add-dir", val or ""])
        elif kind == "json_schema":
            flags.extend(["--json-schema", val or ""])
    if not printed:
        out["why"] = "not a headless -p call (interactive sessions are not rerouted)"
        return out
    if len(positional) > 1:
        out["why"] = "more than one positional argument (%d); cannot tell which is the prompt" % len(positional)
        return out
    out["prompt"] = positional[0] if positional else None
    drop = set(pos_idx)
    if resume_key:
        conv = (conv_of or (lambda _k: ""))(resume_key)
        if conv:
            out["conv"] = conv
            out["session_key"] = out["session_key"] or resume_key
            out["claude_fresh"] = [argv[0]] + [t for j, t in enumerate(toks) if j not in set(resume_idx)]
            drop |= set(resume_idx)
        elif fresh_ok:
            out["dropped_resume"] = True
            out["dropped_key"] = resume_key
        else:
            out["why"] = "--resume %s is a claude session; cannot be continued on agy" % resume_key
            return out
    out["claude_bare"] = [argv[0]] + [t for j, t in enumerate(toks) if j not in drop]
    out["agy_flags"] = flags
    out["ok"] = True
    return out


# ───────────────────────── Session registry ─────────────────────────
def conv_lookup(key: str, *, path: Optional[str] = None) -> str:
    if not key:
        return ""
    c = read(path).get("convs")
    rec = c.get(key) if isinstance(c, dict) else None
    return str(rec.get("conv") or "") if isinstance(rec, dict) else ""


def record_conv(key: str, conv: str, *, where: str = "", now: Optional[float] = None,
                path: Optional[str] = None) -> None:
    """Session id known to the caller (`key`) → agy session id; `conv` itself is also registered (the caller may resume with the session_id from the output)."""
    if not conv:
        return
    now = time.time() if now is None else now

    def _fn(s):
        c = s.get("convs") if isinstance(s.get("convs"), dict) else {}
        for k in {key or conv, conv}:
            c[k] = {"conv": conv, "at": now, "where": str(where or "")[:60]}
        live = sorted(((k, v) for k, v in c.items()
                       if isinstance(v, dict) and now - float(v.get("at") or 0) < CONV_TTL_S),
                      key=lambda kv: float(kv[1].get("at") or 0))
        s["convs"] = dict(live[-CONV_MAX:])
    update(_fn, path=path)


# ───────────────────────── Experts in the plugin ─────────────────────────
def plugin_has_agent(name: str, *, home: Optional[str] = None) -> bool:
    if not name or "/" in name or name.startswith("."):
        return False
    base = os.path.join(home or os.path.expanduser("~"), ".gemini", "config", "plugins", "dev-harness", "agents")
    return os.path.isfile(os.path.join(base, name + ".md"))


# ───────────────────────── Can this call go to agy ─────────────────────────
def usable(*, env=None, now: Optional[float] = None, path: Optional[str] = None, run_models=None,
           agy_bin: Optional[str] = None, group: str = "") -> dict:
    """Is this leg usable right now (regardless of the specific command) → `{"ok", "why", "models", "bin", "until"}`. Call only after all subscriptions are exhausted.
    `group` = the quota group the model to run consumes (`quota_group`): unusable only if that group is recorded as exhausted (a full Gemini group does not block the Claude group); omitted = whole-leg entry only."""
    now = time.time() if now is None else now
    if off_reason(env):
        return {"ok": False, "why": WHY_OFF, "models": [], "bin": "", "until": None}
    p = path or state_path(env)
    until = exhausted_until(read(p), now, group)
    if until:
        return {"ok": False, "why": WHY_EXHAUSTED, "models": [], "bin": "", "until": until}
    c = catalog(env=env, now=now, path=p, run_models=run_models, agy_bin=agy_bin)
    return {"ok": bool(c.get("ok")), "why": c.get("why") or "", "models": list(c.get("models") or []),
            "bin": c.get("bin") or "", "until": None}


def has_claude_models(models: Iterable[str]) -> bool:
    """Does the catalog have any claude model (used by `apileg` to decide "is this leg worth leaving a marker for"; the specific model this command needs is checked again by `route`,
    which switches to API on the spot if missing). Do not parse the tier table here: the spawn overlay runs right after the hot path and must not read the NAS for a marker."""
    return any(str(m).strip().lower().startswith("claude-") for m in (models or ()))


# ───────────────────────── Reroute at spawn time ─────────────────────────
def shim_path() -> str:
    from model_accounts import paths as _paths  # noqa: PLC0415
    return os.path.join(_paths.host_root(), "bin", "claude-agy")


def strip_marks(env: Mapping[str, str]) -> Dict[str, str]:
    return {k: v for k, v in env.items() if k not in MARK_KEYS}


def api_fallback_env(env: Mapping[str, str], *, where: str = "", overlay=None) -> Dict[str, str]:
    """Not using agy this time → recompute env for the next tier: all subscriptions exhausted and API leg usable → API env; else unchanged (subscription; the caller handles limits as before).
    Marker keys are always stripped. The rule lives only in `apileg.overlay` (`prefer_agy=False`)."""
    from model_accounts import apileg as AL, failover as F  # noqa: PLC0415
    base = strip_marks(env)
    try:
        ov = (overlay or (lambda e, w: AL.overlay(e, where=w)))(base, where)
    except Exception as e:  # noqa: BLE001
        _err("[claude-agy] API leg undecidable (%s: %s); using subscription" % (type(e).__name__, e))
        ov = None
    return F.apply_env(base, ov) if ov else base


def _resume_key(argv: Sequence[str]) -> str:
    """Value of `--resume` / `-r` in a claude argv (none → ""). Used only by `route`'s "switch off" branch to check session affinity (pure function)."""
    toks = list(argv[1:])
    for i, t in enumerate(toks):
        if t == "--":
            break
        if t in ("--resume", "-r") and i + 1 < len(toks):
            return toks[i + 1]
        if t.startswith("--resume="):
            return t.split("=", 1)[1]
    return ""


def _on_api(env: Mapping[str, str]) -> bool:
    from model_accounts import apileg as AL  # noqa: PLC0415
    return bool(env.get(AL.MARK_ENV))


def route(argv: Sequence[str], env: Mapping[str, str], *, where: str, fresh_ok: bool = False,
          fresh_note: str = "", path: Optional[str] = None, now: Optional[float] = None, run_models=None,
          agy_bin: Optional[str] = None, overlay=None, has_agent=None) -> Tuple[List[str], Dict[str, str], dict]:
    """Called once by a wired call site before starting claude → `(argv, env, info)`; `info["leg"]` ∈ `agy` / `api` / `""` (unchanged).

    · `--resume` of an agy session (registry) → can only continue on agy: leg usable → shim; unusable → drop `--resume` and start a new claude session
      (env recomputed for the next tier), **carrying that agy session's context** (still via the shim: `CARRY_FROM_ENV`, `model_accounts.enginecarry.agy_carry`).
    · env has `LEG_ENV=agy` (the env step decided "all subscriptions exhausted + this leg usable") → translatable → shim; not translatable → switch to the API leg on the spot.
    · Otherwise → unchanged (while subscriptions have quota, this leg reads no files at all).
    `fresh_ok=True` (only for call sites that can continue from a fresh session — the pod's dispatch leg) = when all subscriptions are exhausted, a claude session's `--resume` is also dropped and a new
    session started on agy; the shim prepends that claude session's context to the prompt (`enginecarry.claude_carry`; only if that fails falls back to the `fresh_note`
    "where to re-read context" line); do not pass it from one-shot call sites."""
    argv = list(argv)
    env = dict(env)
    info = {"leg": "", "why": "", "where": where}
    p = path or state_path(env)
    off = off_reason(env)
    if off and not conv_lookup(_resume_key(argv), path=p):
        if env.get(LEG_ENV):
            env = api_fallback_env(env, where=where, overlay=overlay)
            info.update(leg="api" if _on_api(env) else "", why=off)
        return argv, env, info
    # Switch off, but the session to resume is an agy session (switch turned off mid-session) → treat as "cannot resume": new claude session + its carried context
    # (do not hand it to claude unchanged: `--resume <agy session>` yields No conversation found on claude). Does not touch agy.
    has_agent = has_agent or plugin_has_agent
    plan = translate(argv, conv_of=lambda k: conv_lookup(k, path=p), has_agent=has_agent,
                     fresh_ok=fresh_ok and env.get(LEG_ENV) == LEG_AGY)
    affinity = bool(plan.get("conv"))
    if not affinity and env.get(LEG_ENV) != LEG_AGY:
        return argv, env, info
    want = claude_model_of(plan["model_spec"]) if plan["ok"] else ""
    u = ({"ok": False, "why": WHY_OFF, "models": [], "bin": "", "until": None} if off else
         usable(env=env, now=now, path=p, run_models=run_models, agy_bin=agy_bin, group=quota_group(want)))
    model = ""
    if plan["ok"] and u["ok"]:
        model = agy_model(want, plan["effort"], u["models"])
    if plan["ok"] and u["ok"] and model:
        new_env = strip_marks(env)
        new_env[REAL_CLAUDE_ENV] = argv[0]
        new_env[SITE_ENV] = where or "?"
        if plan["dropped_resume"] and fresh_note:
            new_env[FRESH_NOTE_ENV] = fresh_note
        info.update(leg="agy", why="all subscriptions exhausted → %s on agy (free quota)" % model if not affinity
                    else "continuing agy session %s" % plan["conv"], model=model)
        return [shim_path()] + argv[1:], new_env, info
    why = plan["why"] if not plan["ok"] else ("agy leg currently unavailable (%s)" % u["why"] if not u["ok"]
                                              else "%s not in the agy catalog" % (claude_model_of(plan["model_spec"]) or "?"))
    new_env = api_fallback_env(env, where=where, overlay=overlay) if (env.get(LEG_ENV) or affinity) else env
    if affinity:
        # Unresumable agy session → new claude session **carrying that agy session's context**: handed to the shim's "straight back to claude" branch
        # (`CARRY_FROM_ENV`) — the prompt may be piped by the caller on stdin, which only the shim can read; with context prepended it must also go via stdin (Linux 128KB per argument).
        # env is the one computed above for the next tier (the shim does not recompute); if the shim blows up / cannot carry → open a new session with `claude_fresh` as before.
        new_env = dict(new_env)
        new_env[REAL_CLAUDE_ENV] = argv[0]
        new_env[SITE_ENV] = where or "?"
        new_env[CARRY_FROM_ENV] = plan["conv"]
        if fresh_note:
            new_env[FRESH_NOTE_ENV] = fresh_note
        info.update(leg="api" if _on_api(new_env) else "", carry=plan["conv"],
                    why="agy session %s cannot be resumed (%s) → new claude session carrying its context" % (plan["conv"], why))
        return [shim_path()] + argv[1:], new_env, info
    info.update(leg="api" if _on_api(new_env) else "", why=why)
    return argv, new_env, info


# ───────────────────────── Read-only status ─────────────────────────
def status(*, env=None, now: Optional[float] = None, path: Optional[str] = None) -> dict:
    """Read-only (no `agy models`, no probing): switch / catalog cache / exhausted until / number of registered sessions."""
    from model_accounts import agyauto  # noqa: PLC0415
    now = time.time() if now is None else now
    p = path or state_path(env)
    st = read(p)
    c = st.get("catalog") if isinstance(st.get("catalog"), dict) else {}
    claude_models = sorted(m for m in (c.get("models") or []) if str(m).startswith("claude-"))
    return {"off": off_reason(env), "bin": agyauto.agy_binary(), "catalog_ok": c.get("ok"), "catalog_why": c.get("why"),
            "catalog_at": c.get("at"), "claude_models": claude_models,
            "exhausted_until": exhausted_until(st, now), "exhausted_why": exhausted_why(st),
            "exhausted_groups": {g: {"until": exhausted_until(st, now, g), "why": exhausted_why(st, g)}
                                 for g in QUOTA_GROUPS if exhausted_until(st, now, g) is not None},
            "convs": len(st.get("convs") or {}) if isinstance(st.get("convs"), dict) else 0, "state": p}
