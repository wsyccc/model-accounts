# -*- coding: utf-8 -*-
"""accounts.token -- the **single source of truth** for "which credential unattended automation uses to start claude" (claude auth unification, phase 1).

Spec: `docs/design/claude-auth-token.md`.

## Principles (decided 2026-10-05; do not change the rules)
- login (interactive login / mac keychain / Linux `.credentials.json`) is **only for the owner's own chats**.
- **All unattended automation** (pod start / resume / amend, pod-watcher, standalone-watcher, pr-qa, findings root-cause backfill,
  doctor, backend-review, brain-ask, auto-feature, reviewer subprocesses ...) on any machine **uses only the setup-token**,
  i.e. `<config_dir>/.oauth-token` in that account's config dir.
- token **missing / invalid = fail loudly**: state machine + account + a pasteable fix command; never silently fall back to login.

## What this module provides
  - `check(account=, config_dir=)` -> `Verdict` (pure predicate + one file read, reader injectable): can this account run automation right now.
  - `require(...)` -> token string; fails -> raises `TokenMissing` (with machine / account / reason / fix).
  - `ready_accounts(order)` -> accounts that have a token (order preserved) -- the new definition of "logged in" (the old one was "config dir exists").
  - `fingerprint(token)` -> fingerprint (for NAS storage / cross-machine comparison; the token itself is never printed).
  - `alert_missing(err, where=)` -> a stderr block + an auth alert (`accounts.authalert`: Bark first, Lark fallback, throttling / dedup / failure backoff).
  - `fallback_on()` -> whether the fallback valve `HARNESS_CLAUDE_LOGIN_FALLBACK=on` is open (only for rollback during rollout, see spec §6).

## The old `account=keychain` mode was removed (phase 2, 2026-10-21)
It used to be the login mode "no CLAUDE_CONFIG_DIR, no token injection, use the mac keychain"; phase 1 first made automation treat it as unusable,
phase 2 removed the special case entirely. Now `keychain` is just an ordinary account name (dir computed by the general rule in `balance.config_dir`),
and without a setup-token it is judged `missing` like any other account -- do not add the special case back (login is for owner interaction only).

## Fallback valve (the only "non-strict" entry)
`HARNESS_CLAUDE_LOGIN_FALLBACK=on` (process env first, repo-root `.env` as fallback) => restores the pre-change behavior: inject the token if present,
otherwise inject nothing and let claude use the config dir's own login state. **Every time this leg is taken a line is left on stderr**; this is not a normal configuration.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from typing import Callable, Iterable, List, Mapping, NamedTuple, Optional

#: The account's persistent setup-token file (relative to the config dir; SECRETS.md §5.6).
TOKEN_FILE = ".oauth-token"
#: Fallback valve (see header). Only the value `on` counts as open; everything else is closed.
ENV_FALLBACK = "HARNESS_CLAUDE_LOGIN_FALLBACK"
#: Poison value injected when the shell side **cannot abort the caller** (`pick_claude_account.sh` sourced by a `set -e` script):
#: claude is guaranteed to fail authenticating with it (401 / Failed to authenticate), and that failure shape is recognized by `ratelimit.is_auth_failure` --
#: so a "missing token" neither silently falls to login nor is mistaken for an ordinary failure. On the python side `podspawn.build_child_env` / `inherit_or_pick_env` also return an env carrying it **by default** (`on_missing="fail_closed"`);
#: only `on_missing="raise"` raises `TokenMissing` (spec docs/design/claude-auth-token.md §2).
FAIL_CLOSED_TOKEN = "claude-setup-token-missing"
#: Throttle: how often at most to DM for the same machine x account x reason.
ALERT_INTERVAL_S = 6 * 3600
ENV_ALERT_STATE = "HARNESS_CLAUDE_AUTH_ALERT_STATE"

#: Values of `Verdict.kind`.
OK = "ok"
KIND_MISSING = "missing"            # no .oauth-token file
KIND_EMPTY = "empty"                # file exists, content empty
KIND_UNREADABLE = "unreadable"      # file exists, cannot be read (permissions / IO)
KIND_BAD_SHAPE = "bad_shape"        # content has whitespace / too short, does not look like a token (most likely mis-pasted)
KIND_FALLBACK = "fallback"          # check failed, but the fallback valve is open -> caller injects nothing as before (old behavior)
KIND_REJECTED = "rejected"          # file is fine, but actually starting claude was rejected (401 / Failed to authenticate); `check` never returns it,
                                    # it is only constructed by callers that "actually ran once" (`podspawn.run_with_auth_failover`)

_REASON = {
    KIND_MISSING: "no %s in the config dir" % TOKEN_FILE,
    KIND_EMPTY: "%s is an empty file" % TOKEN_FILE,
    KIND_UNREADABLE: "%s is unreadable" % TOKEN_FILE,
    KIND_BAD_SHAPE: "%s does not look like a token (contains whitespace / multiple lines; most likely mis-pasted)" % TOKEN_FILE,
    KIND_REJECTED: "%s exists, but claude's authentication with it was rejected (401 / Failed to authenticate; most likely expired)" % TOKEN_FILE,
}


def rejected_verdict(account: str, config_dir: str, *, detail: str = "") -> "Verdict":
    """Verdict for "actually ran once and got rejected" (`KIND_REJECTED`). `detail` = a short tail of the output (token-free; the caller is responsible)."""
    reason = _REASON[KIND_REJECTED] + ((": " + detail.strip()[-160:]) if detail.strip() else "")
    return Verdict(False, KIND_REJECTED, account, config_dir, token_path(config_dir) if config_dir else "", "", reason)


def _repo() -> str:
    """Host repo root (where `.env` / `state/` live). After extraction it comes from `model_accounts.paths.host_root()` (env `AGENTKIT_HOST_ROOT` first,
    otherwise host slot `host_root`; dev-harness = the same repo root `__file__` derived before extraction). Do not rename: callers / tests patch `T._repo`."""
    from model_accounts import paths as _paths  # noqa: PLC0415
    return _paths.host_root()


def fallback_on(env: Optional[Mapping[str, str]] = None, repo: Optional[str] = None) -> bool:
    """Is the fallback valve open (non-empty process env first, repo-root `.env` as fallback; `repo=""` = do not read .env)."""
    env = os.environ if env is None else env
    raw = str(env.get(ENV_FALLBACK) or "").strip()
    # Key not in the given env -> read the repo-root `.env` (dev-review round 1: callers often pass a dict copy of env; only honoring os.environ
    # would make "enable the fallback valve in .env" not work for inherit_or_pick_env / podnudge). `repo=""` = explicitly do not read.
    if not raw and repo != "":
        root = repo if repo else _repo()   # compute host root first, outside the try: unknown -> HostRootUnset propagates (must not be swallowed as a silent "unreadable = off" below, iron rule 7; pool move 2026-11-30)
        try:
            from model_accounts._internal import envfile  # noqa: PLC0415  -- package-internal helper (lib/envfile.py in the dev-harness era)
            raw = envfile.value(ENV_FALLBACK, env={}, repo=root)
        except Exception:  # noqa: BLE001 -- .env unreadable = valve closed (strict is the default)
            raw = ""
    return raw.strip().lower() == "on"


def config_dir_of(account: Optional[str], home: Optional[str] = None) -> str:
    """Account name -> config dir (delegates to `accounts.balance.config_dir`, the single source of truth)."""
    from model_accounts import balance as _B  # noqa: PLC0415  lazy: balance also imports this module
    return _B.config_dir(account or "claude", home)


def account_of(config_dir: str, home: Optional[str] = None) -> str:
    """Config dir -> account name (for alert text): `~/.claude` -> `claude`, `~/.<x>` -> `x`, anything else -> the original path."""
    home = home or os.path.expanduser("~")
    cfg = os.path.normpath(os.path.expanduser(config_dir or os.path.join(home, ".claude")))
    if os.path.dirname(cfg) == os.path.normpath(home):
        base = os.path.basename(cfg)
        return base[1:] if base.startswith(".") else base
    return cfg


def token_path(config_dir: str) -> str:
    return os.path.join(config_dir, TOKEN_FILE)


def _read_file(path: str):
    """-> (stripped content, error kind or None)."""
    try:
        if not os.path.isfile(path):
            return "", KIND_MISSING
        with open(path, encoding="utf-8") as f:
            tok = f.read().strip()
    except OSError:
        return "", KIND_UNREADABLE
    if not tok:
        return "", KIND_EMPTY
    return tok, None


def shape_ok(token: str) -> bool:
    """Token shape (pure function): non-empty, no inner whitespace (whitespace after strip = multiple lines / two things pasted together).
    Does not check prefix or length (do not falsely block if the format changes in a new generation; truly invalid tokens are caught by the health check's 401)."""
    return bool(token) and not any(c.isspace() for c in token)


def fingerprint(token: str) -> str:
    """Token fingerprint (first 16 hex chars of sha256). Empty -> `""`. Only this appears in cross-machine comparison / alerts / the NAS table."""
    if not token:
        return ""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


class Verdict(NamedTuple):
    ok: bool
    kind: str            # OK / KIND_*
    account: str
    config_dir: str
    path: str            # token file path
    token: str           # the token when ok, otherwise "" (do not print)
    reason: str          # one human-readable sentence (token-free)

    @property
    def fp(self) -> str:
        return fingerprint(self.token)


def check(*, account: Optional[str] = None, config_dir: Optional[str] = None, home: Optional[str] = None,
          reader: Optional[Callable[[str], tuple]] = None) -> Verdict:
    """Can this account run automation right now (reads the token file once; `reader(path)->(token, err_kind|None)` is injectable).

    Give either `account` or `config_dir`: only account -> dir computed via `balance.config_dir`;
    only config_dir -> account name derived from the dir (for text only). Both given -> both used as is.
    """
    home = home or os.path.expanduser("~")
    reader = reader or _read_file
    cfg = config_dir or config_dir_of(account, home)
    acct = account or account_of(cfg, home)
    path = token_path(cfg)
    tok, err = reader(path)
    if err:
        return Verdict(False, err, acct, cfg, path, "", "%s (%s)" % (_REASON.get(err, err), path))
    if not shape_ok(tok):
        return Verdict(False, KIND_BAD_SHAPE, acct, cfg, path, "", "%s (%s)" % (_REASON[KIND_BAD_SHAPE], path))
    return Verdict(True, OK, acct, cfg, path, tok, "has setup-token (fingerprint %s)" % fingerprint(tok))


def _machine() -> str:
    """This machine's name (host slot `machine_name`; the dev-harness era imported `machineid` directly, the move turned it into a slot, design §4.3)."""
    try:
        from model_accounts import host as _host  # noqa: PLC0415
        return str(_host.get("machine_name")() or "unknown machine")
    except Exception:  # noqa: BLE001
        return "unknown machine"


def fix_commands(account: str) -> List[str]:
    """Fixes (try in order). All commands run at the agent-dev-harness repo root (`bin/account-token`)."""
    return [
        "bin/account-token pull --account %s" % account,          # pull it if the NAS has it (instant)
        "bin/account-token mint %s" % account,                    # not on the NAS either / expired -> regenerate and write back to the NAS
    ]


class TokenMissing(RuntimeError):
    """Automation wants to start claude, but this account has no usable setup-token. Do not catch this and carry on -- either re-raise or `alert_missing`."""

    def __init__(self, verdict: Verdict, *, machine: Optional[str] = None, where: str = ""):
        self.verdict = verdict
        self.machine = machine or _machine()
        self.where = where
        self.account = verdict.account
        self.config_dir = verdict.config_dir
        self.kind = verdict.kind
        super().__init__(self.render())

    def render(self) -> str:
        fixes = fix_commands(self.account)
        head = "[claude-auth] account %s on %s (%s) cannot be used for automation%s: %s. " % (
            self.account, self.machine, self.config_dir, (" @" + self.where) if self.where else "",
            self.verdict.reason)
        try:
            from model_accounts import authalert as AA  # noqa: PLC0415
            f0 = AA.paste_line(fixes[0], on=self.machine if self.machine != "unknown machine" else None)
            f1 = AA.paste_line(fixes[1], on="mac")
        except Exception:  # noqa: BLE001
            f0, f1 = "`%s`" % fixes[0], "`%s`" % fixes[1]
        body = ("Automation uses only the setup-token and never falls back to login. Fix: "
                "(1) if the NAS has it, pull it -- %s; (2) not on the NAS either / expired (interactive, browser authorization; written back to the NAS after minting, every machine pulls it automatically) -- %s."
                % (f0, f1))
        return head + body


def require(*, account: Optional[str] = None, config_dir: Optional[str] = None, home: Optional[str] = None,
            reader=None, where: str = "") -> str:
    """-> token; on failure raises `TokenMissing`."""
    v = check(account=account, config_dir=config_dir, home=home, reader=reader)
    if not v.ok:
        raise TokenMissing(v, where=where)
    return v.token


def ready_accounts(order: Iterable[str], home: Optional[str] = None, reader=None) -> List[str]:
    """Accounts in `order` that **have a usable setup-token** (order preserved)."""
    return [a for a in order if check(account=a, home=home, reader=reader).ok]


def pick_ready(order: Iterable[str], home: Optional[str] = None, reader=None) -> str:
    """The first account in `order` with a usable setup-token; none -> raises `TokenMissing` (with the first account's reason).
    For one-off automation that "is not bound to a pod and just needs any working account" (`podspawn.inherit_or_pick_env`)."""
    order = list(order)
    first = None
    for a in order:
        v = check(account=a, home=home, reader=reader)
        if v.ok:
            return a
        first = first or v
    if first is None:
        first = check(account="claude", home=home, reader=reader)
    raise TokenMissing(first, where="pick an account with a setup-token (%s)" % " ".join(order))


# ───────────────────────── Alerts (IO) ─────────────────────────
def _alert_state_path(env: Optional[Mapping[str, str]] = None) -> str:
    env = os.environ if env is None else env
    p = str(env.get(ENV_ALERT_STATE) or "").strip()
    if p:
        return p
    default = os.path.join(_repo(), "state", "claude-auth-alerts.json")
    try:
        from model_accounts import host as _host  # noqa: PLC0415 -- dev-harness injects probesandbox.ledger_path
        return _host.get("ledger_path")(default)
    except Exception:  # noqa: BLE001
        return default


def _load_state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def alert_key(err: TokenMissing) -> str:
    """Throttle key = recovery key + reason (machine x account x reason; changing any dimension allows sending again)."""
    return "%s|%s" % (recover_key(err.machine, err.account), err.kind)


def recover_key(machine: str, account: str) -> str:
    """Recovery key for "this account on this machine has no usable setup-token" (`bin/account-token pull --notify` reports recovery once it is fine)."""
    return "claude|%s|%s|token" % (machine, account)


def due(state: Mapping[str, float], key: str, now: float, interval: float = ALERT_INTERVAL_S) -> bool:
    """Throttle predicate (pure function): has more than interval passed since this key was last **sent successfully**."""
    try:
        last = float(state.get(key) or 0)
    except (TypeError, ValueError):
        last = 0.0
    return now - last >= interval


def dm_text(err: TokenMissing) -> str:
    """Alert body (the first-line machine name is stamped by the outlet; fixes are complete pasteable `cd <repo root> && ...` lines, predicate `authalert.paste_line`)."""
    fixes = fix_commands(err.account)
    try:
        from model_accounts import authalert as AA  # noqa: PLC0415
        runs = "\n".join([
            "(1) If the NAS has it, pull it (instant): " + AA.paste_line(fixes[0], on=err.machine if err.machine != "unknown machine" else None),
            "(2) Not on the NAS either / expired -> regenerate (needs browser authorization): " + AA.paste_line(fixes[1], on="mac")])
    except Exception:  # noqa: BLE001 -- send anyway if it cannot be assembled; the commands are already in the body
        runs = "\n".join("`%s`" % c for c in fixes)
    what = "'s setup-token was rejected" if err.kind == KIND_REJECTED else " has no usable setup-token"
    return ("🔑 claude automation auth failed: account **%s** (`%s`)%s%s.\n"
            "- Reason: %s\n"
            "- Impact: this automation will not authenticate (claude was not started, or will certainly fail with 401; never falls back to login); the same reason is reported at most once per %d hours.\n"
            "- Fix:\n%s"
            % (err.account, err.config_dir, what, (" @" + err.where) if err.where else "", err.verdict.reason,
               ALERT_INTERVAL_S // 3600, runs))


def alert_missing(err: TokenMissing, *, where: str = "", env=None, send=None, bark=None, now: Optional[float] = None,
                  stderr=None) -> bool:
    """A stderr block (always) + an auth alert (`accounts.authalert.notify`: Bark first, Lark fallback; throttling / concurrent dedup / failure backoff all live there).
    Returns "was it actually delivered this time". Never raises (an alert failure must not blow up the caller's failure handling).

    `send(text)` (Lark fallback) / `bark(title, body, group=)` are injectable. Throttle is recorded only on success; on failure retry after `authalert.FAIL_BACKOFF_S`
    (not permanently silent, and the dispatch leg holding a lock does not pay the timeout every time).
    """
    if where and not err.where:
        err.where = where
    stderr = stderr or sys.stderr
    try:
        stderr.write(str(err.render()) + "\n")
    except Exception:  # noqa: BLE001
        pass
    try:
        from model_accounts import authalert as AA  # noqa: PLC0415
        title = "Claude automation cannot start · %s · %s" % (err.machine, err.account)
        return AA.notify(alert_key(err), title, dm_text(err), now=now, send=send, bark=bark,
                         open_keys={recover_key(err.machine, err.account):
                                    "claude account %s: a usable setup-token is available on %s again" % (err.account, err.machine)},
                         path=_alert_state_path(env))
    except Exception as e:  # noqa: BLE001
        try:
            stderr.write("[claude-auth] alert not sent (%s: %s); will report next time\n" % (type(e).__name__, e))
        except Exception:  # noqa: BLE001
            pass
        return False
