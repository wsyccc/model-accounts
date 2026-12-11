# -*- coding: utf-8 -*-
"""accounts.codexauth -- auth **criteria** for the three codex (ChatGPT login) accounts (package 34; the single
source of truth for codex auth = the NAS).

Design doc: `docs/design/codex-auth-store.md` (measured evidence, structure and the rollout checklist live there;
this file only holds the criteria).

## Why clients only get "the copy without a refresh_token" (measured 2026-10-12 + official source / docs; evidence in design doc §1)
- The ChatGPT-login refresh_token is **single-use and rotates**: after a refresh codex writes the new refresh_token
  returned by the server back into auth.json; reusing the old one gets `refresh_token_reused` from the server
  (codex-rs/login/src/auth/manager.rs); the official CI/CD docs say explicitly
  "Do not share the same file across concurrent jobs or multiple machines" / "another machine ... rotated the token first".
- A codex process holding a refresh_token refreshes on **any 401** (even with 9 days left on the access_token;
  measured E1b) => "each machine holds a full auth.json and avoids collisions by refreshing eagerly" **cannot
  guarantee they never kick each other out**.
- An auth.json with `auth_mode = "chatgptAuthTokens"` and an empty refresh_token: codex 0.162.0 loads it and works
  normally, **never initiates a refresh** (no usable refresh_token; `should_refresh_proactively` only accepts the
  `chatgpt` mode), and on a 401 only **re-reads from disk** (measured E2 / E3 / real accounts R1 / R4) => refresh can
  physically only happen where the refresh_token is held (the NAS + the refresher on server).

## What this module provides (pure criteria + reading local files; no DB connection, no processes)
- `jwt_exp(token)` -> the access_token's exp (epoch seconds); unrecognized -> None.
- `classify(doc, now)` -> `Verdict`: which mode the local `<CODEX_HOME>/auth.json` is in and whether it can run.
- `client_projection(fields)` -> the auth.json written for clients (never contains a refresh_token).
- `check(home, now)`: read the file + classify. `usable(home)`: used by `codexauto` to pick accounts.
- Time thresholds (refresh lead time / client alert / on-demand pull) all live here; do not repeat them at call sites.
- `CodexAuthMissing` + `fix_commands`: loud-failure text (machine + account + pasteable command).
"""
from __future__ import annotations

import base64
import json
import os
import time
from typing import List, Mapping, NamedTuple, Optional

from model_accounts import token as T

AUTH_FILE = "auth.json"
#: codex's own two ChatGPT modes (serde names in `codex-rs/protocol/src/auth.rs`).
MODE_LOGIN = "chatgpt"                # full login: has a refresh_token, codex refreshes itself
MODE_ACCESS_ONLY = "chatgptAuthTokens"  # externally managed: access_token only, codex never refreshes
#: Switch: default off = everything in this package is a no-op (a non-empty process env wins, repo-root `.env` as fallback).
ENV_SWITCH = "HARNESS_CODEX_AUTH_STORE"

#: Measured access_token lifetime is 240h (JWT exp-iat is 864000s on all three accounts, 2026-10-12). The thresholds
#: below are relative to it: refresh when the NAS access token has less than this left (=> normally a refresh about
#: every 4 days; if the refresher stalls, clients still have at least 6 days).
REFRESH_AHEAD_S = 6 * 24 * 3600
#: Transient refresher failures (network / NAS) only DM when less than this is left (auth_failed always DMs immediately).
REFRESHER_TRANSIENT_ALERT_LEFT_S = 5 * 24 * 3600
#: Client: local copy has less than this left = the NAS is not refreshing or this machine cannot pull -> DM.
CLIENT_ALERT_LEFT_S = 3 * 24 * 3600
#: Before `codexauto` starts codex: pull on demand only if the local copy has less than this left (or is missing /
#: broken) (on the normal schedule more than 5.9 days are always left, so it never triggers).
ON_DEMAND_PULL_LEFT_S = 5 * 24 * 3600
#: Less than this left counts as "expired" -- codex is bound to get a 401 with it.
MIN_USABLE_LEFT_S = 10 * 60

#: Verdict.kind
KIND_ACCESS_ONLY = "access_only"     # the copy issued by the NAS (ok depends on time left)
KIND_LOGIN = "local_login"           # a full login made on this machine (codex refreshes itself; the pre-migration setup)
KIND_EXPIRED = "expired"             # access_only but expired / about to expire
KIND_MISSING = "missing"
KIND_UNREADABLE = "unreadable"
KIND_BAD_SHAPE = "bad_shape"         # not JSON / missing access_token or account_id / unrecognized mode
KIND_OTHER_MODE = "other_mode"       # API key or another auth method (not this package's business, let through)

_REASON = {
    KIND_MISSING: "no auth.json",
    KIND_UNREADABLE: "auth.json unreadable",
    KIND_BAD_SHAPE: "auth.json has the wrong shape (not JSON / missing access_token or account_id / unrecognized mode)",
}


def switch_on(env: Optional[Mapping[str, str]] = None, repo: str = "") -> bool:
    """NAS-managed switch (default off). A non-empty process env wins, repo-root `.env` as fallback."""
    env = os.environ if env is None else env
    raw = str(env.get(ENV_SWITCH) or "").strip()
    if not raw and (repo or env is os.environ):
        root = repo or T._repo()   # compute the host root first, outside the try: unknown -> HostRootUnset propagates (must not be swallowed by "unreadable = off" below as a silent off, rule 7; account-pool move 2026-11-30)
        try:
            from model_accounts._internal import envfile  # noqa: PLC0415
            raw = envfile.value(ENV_SWITCH, env={}, repo=root)
        except Exception:  # noqa: BLE001 -- unreadable = off (default)
            raw = ""
    return raw.strip().lower() == "on"


def jwt_claims(token: str) -> dict:
    """JWT payload (signature not verified; only time fields like exp are read); unrecognized -> {}."""
    try:
        part = str(token).split(".")[1]
        part += "=" * (-len(part) % 4)
        out = json.loads(base64.urlsafe_b64decode(part.encode("ascii")))
        return out if isinstance(out, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def jwt_exp(token: str) -> Optional[float]:
    exp = jwt_claims(token).get("exp")
    try:
        return float(exp) if exp is not None else None
    except (TypeError, ValueError):
        return None


def jwt_email(token: str) -> str:
    """The email in the id_token (guards against "logged into the wrong account"; unavailable -> "")."""
    c = jwt_claims(token)
    e = c.get("email") or (c.get("https://api.openai.com/profile") or {}).get("email")
    return str(e or "")


class Verdict(NamedTuple):
    ok: bool                 # can it be used to start codex right now
    kind: str
    home: str
    path: str
    access_fp: str           # access_token fingerprint ("" = none)
    refresh_fp: str          # refresh_token fingerprint (always "" for access_only)
    access_exp: Optional[float]
    account_id: str
    reason: str

    def left_s(self, now: Optional[float] = None) -> Optional[float]:
        if self.access_exp is None:
            return None
        return self.access_exp - (time.time() if now is None else now)


def classify(doc, *, home: str = "", path: str = "", now: Optional[float] = None,
             min_left_s: float = MIN_USABLE_LEFT_S) -> Verdict:
    """Local auth.json content (a json.loads'ed dict) -> Verdict (pure).

    - `chatgptAuthTokens` + access_token + account_id: time left > min_left_s -> ok (access_only); otherwise expired.
    - `chatgpt` + refresh_token: local_login, ok (codex refreshes itself; the pre-migration setup, a pull replaces it
      with access_only).
    - Any other mode (API key etc.) -> other_mode, ok (not this package's business). A refresh_token present with the
      chatgptAuthTokens mode is still judged access_only (codex decides whether to refresh by mode only, measured E2).
    """
    now = time.time() if now is None else now
    if not isinstance(doc, dict):
        return Verdict(False, KIND_BAD_SHAPE, home, path, "", "", None, "", _REASON[KIND_BAD_SHAPE])
    mode = doc.get("auth_mode")
    tokens = doc.get("tokens") if isinstance(doc.get("tokens"), dict) else {}
    access = str(tokens.get("access_token") or "")
    refresh = str(tokens.get("refresh_token") or "")
    acct = str(tokens.get("account_id") or "")
    exp = jwt_exp(access) if access else None
    afp, rfp = T.fingerprint(access), T.fingerprint(refresh)
    if mode == MODE_ACCESS_ONLY:
        if not access or not acct:
            return Verdict(False, KIND_BAD_SHAPE, home, path, afp, "", exp, acct, _REASON[KIND_BAD_SHAPE])
        if exp is None or exp - now <= min_left_s:
            return Verdict(False, KIND_EXPIRED, home, path, afp, "", exp, acct,
                           "access_token expired or expires in under %d minutes (the NAS copy was not refreshed, or this machine did not pull it)" % (min_left_s // 60))
        return Verdict(True, KIND_ACCESS_ONLY, home, path, afp, "", exp, acct,
                       "NAS-managed (access_token fingerprint %s, %.1f days left)" % (afp, (exp - now) / 86400))
    if mode == MODE_LOGIN or (mode is None and refresh):
        if not access or not refresh:
            return Verdict(False, KIND_BAD_SHAPE, home, path, afp, rfp, exp, acct, _REASON[KIND_BAD_SHAPE])
        return Verdict(True, KIND_LOGIN, home, path, afp, rfp, exp, acct,
                       "local login on this machine (has a refresh_token, codex refreshes itself; not the NAS-managed copy)")
    if mode is None and not access and not refresh:
        # `{}` written by old test fixtures / half-finished writes: not our mode, leave it to codex (this package does not block)
        return Verdict(True, KIND_OTHER_MODE, home, path, "", "", None, acct, "auth.json is not a ChatGPT mode (not this package's business)")
    if mode not in (MODE_LOGIN, MODE_ACCESS_ONLY, None):
        return Verdict(True, KIND_OTHER_MODE, home, path, afp, rfp, exp, acct, "auth mode %s (not this package's business)" % mode)
    return Verdict(False, KIND_BAD_SHAPE, home, path, afp, rfp, exp, acct, _REASON[KIND_BAD_SHAPE])


def auth_path(home: str) -> str:
    return os.path.join(home, AUTH_FILE)


def read_doc(path: str):
    """-> (dict|None, error kind|None)."""
    if not os.path.isfile(path):
        return None, KIND_MISSING
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f), None
    except OSError:
        return None, KIND_UNREADABLE
    except ValueError:
        return None, KIND_BAD_SHAPE


def check(home: str, *, now: Optional[float] = None, min_left_s: float = MIN_USABLE_LEFT_S) -> Verdict:
    path = auth_path(home)
    doc, err = read_doc(path)
    if err:
        return Verdict(False, err, home, path, "", "", None, "", "%s(%s)" % (_REASON[err], path))
    return classify(doc, home=home, path=path, now=now, min_left_s=min_left_s)


def usable(home: str, *, now: Optional[float] = None) -> bool:
    return check(home, now=now).ok


def needs_on_demand_pull(v: Verdict, *, now: Optional[float] = None) -> bool:
    """Should `codexauto` pull on demand before starting codex (pure): missing / broken / expired / managed copy with
    less than ON_DEMAND_PULL_LEFT_S left; a local login (local_login) is pulled too -- with the switch on it should be
    replaced by the managed copy."""
    if v.kind in (KIND_OTHER_MODE,):
        return False
    if v.kind != KIND_ACCESS_ONLY:
        return True
    left = v.left_s(now)
    return left is None or left < ON_DEMAND_PULL_LEFT_S


def needs_refresh(access_exp: Optional[float], *, now: Optional[float] = None,
                  ahead_s: float = REFRESH_AHEAD_S) -> bool:
    """Should the NAS copy be refreshed (pure): unrecognized exp / less than ahead_s left -> yes."""
    now = time.time() if now is None else now
    return access_exp is None or access_exp - now < ahead_s


def _rfc3339(epoch: float) -> str:
    import datetime as _dt  # noqa: PLC0415
    return _dt.datetime.fromtimestamp(epoch, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def client_projection(*, id_token: str, access_token: str, account_id: str, last_refresh: str = "",
                      now: Optional[float] = None) -> dict:
    """The auth.json written for clients (pure). Never has a refresh_token -- this is the root of "refresh happens in
    exactly one place".

    `last_refresh` is always a timestamp, never null: measured on real accounts 2026-10-12, with the same access_token
    a managed profile with `last_refresh: null` always got 401 from codex 0.162.0 (`workspace routing discovery
    unauthorized`), while a timestamp got PONG. Not given -> the access_token's iat, failing that -> now."""
    if not last_refresh:
        iat = jwt_claims(access_token).get("iat")
        try:
            base = float(iat) if iat is not None else (time.time() if now is None else now)
        except (TypeError, ValueError):
            base = time.time() if now is None else now
        last_refresh = _rfc3339(base)
    return {
        "auth_mode": MODE_ACCESS_ONLY,
        "OPENAI_API_KEY": None,
        "tokens": {"id_token": id_token, "access_token": access_token, "refresh_token": "",
                   "account_id": account_id},
        "last_refresh": last_refresh,
    }


def full_bundle(*, id_token: str, access_token: str, refresh_token: str, account_id: str,
                last_refresh: str = "") -> dict:
    """The refresher's copy (codex's own `chatgpt` mode). Only written briefly to the refresher's private directory on server."""
    return {
        "auth_mode": MODE_LOGIN,
        "OPENAI_API_KEY": None,
        "tokens": {"id_token": id_token, "access_token": access_token, "refresh_token": refresh_token,
                   "account_id": account_id},
        "last_refresh": last_refresh or None,
    }


def bundle_fields(doc) -> Optional[dict]:
    """Full auth.json written by codex -> fields to store (pure); not a ChatGPT mode with a refresh_token -> None."""
    if not isinstance(doc, dict):
        return None
    t = doc.get("tokens") if isinstance(doc.get("tokens"), dict) else {}
    need = ("id_token", "access_token", "refresh_token", "account_id")
    if any(not str(t.get(k) or "") for k in need):
        return None
    if doc.get("auth_mode") not in (MODE_LOGIN, None):
        return None
    return {"id_token": str(t["id_token"]), "access_token": str(t["access_token"]),
            "refresh_token": str(t["refresh_token"]), "account_id": str(t["account_id"]),
            "last_refresh": str(doc.get("last_refresh") or "")}


# ───────────────────────── Loud failures ─────────────────────────
#: "All accounts" placeholder (problems not tied to one account, e.g. the refresher / this machine cannot reach the NAS).
ALL_ACCOUNTS = "(all accounts)"
#: Which side an alert belongs to (decides the recovery key + fix): client = local pull / before starting codex;
#: refresh = the single refresh point on server.
SCOPE_CLIENT = "client"
SCOPE_REFRESH = "refresh"
#: A third side used only for recovery keys: this machine was "rejected at runtime but could not get the refresher to
#: take over" (`KIND_REJECT_UNREPORTED`). It must not share the client side's recovery key: the client side recovers
#: on "the local copy is not expired" (`codexcli.pull_recovered` / the check before starting codex), and the rejected
#: token is precisely one that is **not expired** => the next scheduled pull would mark it "recovered", clear the
#: throttle, and the next rejection would alert again. This side is cleared only when "the refresher took over / the
#: NAS holds a different copy" (`codexrejected.report`).
SCOPE_REJECTED = "rejected"


#: The alert `kind`s that **only a new login can fix** -- only for these does the alert exit also start a phone
#: re-authorization session.
#: Warning: must match the codex conditions accepted by `reauth.model.needs_from_store` one for one (account missing
#: on the NAS <-> store_missing / pull_missing; refresh rejected <-> store_dead), otherwise the session started by the
#: alert is withdrawn by the scan on the next tick as "account already fine" (found in review 2026-10-19).
#: Cross-check lock: `tests/test_phone_reauth.py::test_alert_relogin_kinds_match_what_the_sweep_considers_relogin`.
#: `remote_stale` / `expired` also have `store_dead=True`, but usually the refresher just failed to refresh
#: (transient), and a new login is not necessarily the right fix => not started.
RELOGIN_KINDS = ("store_missing", "store_dead", "pull_missing")


#: Kind of the alert "codex on this machine was rejected at runtime, but the refresher could not be made to force-refresh
#: immediately" (`model_accounts.codexrejected`).
KIND_REJECT_UNREPORTED = "reject_unreported"
#: The two causes of `KIND_REJECT_UNREPORTED` with a **different fix** (`CodexAuthMissing.cause`, set by
#: `codexrejected`; every other cause -- refresher unreachable / unrecognized outcome / report process error / failed
#: to start -- is fixed by "force-refresh it on the refresher"):
#:   · the NAS-managed switch is off on the refresher (it replied `off`): copying the "force refresh" line verbatim
#:     would do nothing (switch off = no-op) => the first step enables the switch for this one run only (process env
#:     beats `.env`, `switch_on`);
#:   · the refresher already rotated, but this machine cannot pull the new copy => the first step is to pull locally.
CAUSE_REFRESHER_OFF = "off"
CAUSE_PULL_FAILED = "pull_failed"


def fix_commands(account: str, *, store_dead: bool = False, scope: str = SCOPE_CLIENT,
                 machine: str = "", kind: str = "", cause: str = "") -> List[tuple]:
    """Fixes -> [(command, machine to run it on)] (pure). login needs a browser => always mac; the NAS copy is invalid
    => a new login is the only way. `kind == KIND_REJECT_UNREPORTED` -> the first step depends on `cause` (see
    `CAUSE_*`): by default force-refresh this account on the refresher (if that fails, the refresher judges it invalid
    itself and goes to re-authorization)."""
    on = machine if machine and machine != "unknown machine" else None
    if account == ALL_ACCOUNTS:
        return [("bin/account-token codex status", on)]
    login = ("bin/account-token codex login %s" % account, "mac")
    if kind == KIND_REJECT_UNREPORTED:
        from model_accounts import codexrefresh as _R  # noqa: PLC0415 -- single source of truth for which host is the refresher (it imports this module back)
        if cause == CAUSE_PULL_FAILED:
            return [("bin/account-token codex pull --account %s" % account, on), login]
        force = "bin/account-token codex refresh --force --account %s --notify" % account
        if cause == CAUSE_REFRESHER_OFF:
            force = "%s=on %s" % (ENV_SWITCH, force)
        return [(force, _R.REFRESHER_MACHINE), login]
    if store_dead:
        return [login]
    if scope == SCOPE_REFRESH:
        return [("bin/account-token codex refresh --account %s --verbose" % account, on), login]
    return [("bin/account-token codex pull --account %s" % account, on), login]


class CodexAuthMissing(RuntimeError):
    """An account cannot start codex right now (missing / expired locally, or the NAS copy is invalid). The text carries
    machine + account + a pasteable fix (one complete line, with cd to the repo root)."""

    def __init__(self, account: str, reason: str, *, machine: Optional[str] = None, where: str = "",
                 kind: str = "", store_dead: bool = False, cause: str = ""):
        self.account = account
        self.reason = reason
        self.machine = machine or T._machine()
        self.where = where
        self.kind = kind or "codex"
        self.store_dead = store_dead
        self.cause = cause          # only used by KIND_REJECT_UNREPORTED: decides the first fix step (`CAUSE_*`)
        self.scope = SCOPE_REFRESH if str(where).startswith("codex-auth-refresh") else SCOPE_CLIENT
        super().__init__(self.render())

    def fixes(self) -> List[tuple]:
        return fix_commands(self.account, store_dead=self.store_dead, scope=self.scope, machine=self.machine,
                            kind=self.kind, cause=self.cause)

    def _lines(self) -> List[str]:
        try:
            from model_accounts import authalert as AA  # noqa: PLC0415
            return [AA.paste_line(c, on=on) for c, on in self.fixes()]
        except Exception:  # noqa: BLE001
            return ["`%s`" % c for c, _ in self.fixes()]

    def render(self) -> str:
        steps = "; ".join("%s %s" % ("①②③"[i] if i < 3 else "·", ln) for i, ln in enumerate(self._lines()))
        return ("[codex-auth] on %s, codex account %s has an auth problem%s: %s. Fix: %s"
                " (login needs a browser, run it on the mac; one login is written to the NAS and every machine pulls it automatically)."
                % (self.machine, self.account, (" @" + self.where) if self.where else "", self.reason, steps))

    def dm_text(self) -> str:
        runs = "\n".join(self._lines())
        return ("🔑 codex auth: on **%s**, account **%s** has a problem%s.\n· Reason: %s\n"
                "· Impact: codex on this account (interactive / codex_auto / dev-review cross-family / doctor) cannot "
                "start or is bound to get 401; when the pool picks codex accounts (`codexpool`) and this one is rejected, "
                "it is cooled down and another account is used. The same cause is reported at most once per %d hours; "
                "a \"recovered\" message follows once it is fixed.\n· Fix:\n%s"
                % (self.machine, self.account, (" @" + self.where) if self.where else "", self.reason,
                   T.ALERT_INTERVAL_S // 3600, runs))

    def recover_key(self) -> str:
        return recover_key(self.machine, self.account,
                           SCOPE_REJECTED if self.kind == KIND_REJECT_UNREPORTED else self.scope)

    def title(self) -> str:
        return "Codex auth problem · %s · %s" % (self.machine, self.account)


def recover_key(machine: str, account: str, scope: str) -> str:
    """Recovery key (used by `authalert.recover`): this machine x this account x which side."""
    return "codex|%s|%s|%s" % (machine, account, scope)


def alert(err: CodexAuthMissing, *, send=None, bark=None, now: Optional[float] = None, stderr=None) -> bool:
    """One stderr block (always) + an auth alert (`accounts.authalert.notify`: Bark first, Lark fallback; once per
    `T.ALERT_INTERVAL_S` per machine x account x side x reason, recorded only when sent, retried after
    `authalert.FAIL_BACKOFF_S` on failure). Never raises. Returns whether it was actually delivered this time."""
    import sys  # noqa: PLC0415
    stderr = stderr or sys.stderr
    try:
        stderr.write(err.render() + "\n")
    except Exception:  # noqa: BLE001
        pass
    try:
        from model_accounts import authalert as AA  # noqa: PLC0415
        rk = err.recover_key()
        label = "codex account %s (%s, %s side): %s" % (err.account, err.machine,
                                                        "refresher" if err.scope == SCOPE_REFRESH else "local", err.reason[:80])
        # only the kinds a new login fixes (`RELOGIN_KINDS`) -> the alert also carries the phone re-authorization link (only started on the host's re-authorization machine)
        reauth = ("codex", err.account, err.reason, err.machine) if err.kind in RELOGIN_KINDS else None
        # same class (the owner must log in again): also send a step-by-step Lark guide (`model_accounts.credguide`)
        guide = ""
        if err.kind in RELOGIN_KINDS:
            from model_accounts import credguide as CG  # noqa: PLC0415
            guide = CG.codex_guide([err.account], machine=err.machine, state=err.reason[:160])
        return AA.notify("%s|%s" % (rk, err.kind), err.title(), err.dm_text(), open_keys={rk: label},
                         now=now, send=send, bark=bark, reauth=reauth, guide=guide)
    except Exception as e:  # noqa: BLE001
        try:
            stderr.write("[codex-auth] alert not sent (%s: %s)\n" % (type(e).__name__, e))
        except Exception:  # noqa: BLE001
            pass
        return False


def recover(keys, *, machine: str, send=None, bark=None, now: Optional[float] = None) -> List[str]:
    """Recovery keys actually verified healthy this time -> the ones that had alerted are merged into one "recovered"
    message (`authalert.recover`). Never raises."""
    try:
        from model_accounts import authalert as AA  # noqa: PLC0415
        return AA.recover(keys, title="Codex auth recovered · %s" % machine, machine=machine, now=now, send=send, bark=bark)
    except Exception:  # noqa: BLE001
        return []
