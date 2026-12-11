# -*- coding: utf-8 -*-
"""accounts.codexrefresh -- the **only refresh point** for codex credentials (package 34; runs only on
`REFRESHER_MACHINE`, scheduled as `codex-auth-refresh`).

Design doc: `docs/design/codex-auth-store.md` §5.

## How one refresh works (never call the OAuth endpoint ourselves -- the official CI/CD docs: "do not call the
## refresh API yourself; let codex refresh and save auth.json")
1. Read the NAS metadata (no tokens) -> act only if `codexauth.needs_refresh` (less than `REFRESH_AHEAD_S` left).
2. **Take the lease first** (`codexstore.claim_lease`, rev unchanged + nobody holds it) -- no lease, no touching
   the refresh_token (two users at once = they kick each other out).
3. First persist `pending.json` (base rev + baseline fingerprints, fsync), then write the full auth.json into a
   local private directory `<codex_auto state dir>/refresher/<account>/` (700 / 600).
4. Start `codex app-server` (stdio) -> `initialize` -> `account/read {refreshToken: true}`: in the official
   protocol this step "triggers the normal refresh-token flow" on the managed profile (codex-rs app-server
   `refresh_token_if_requested` -> `AuthManager::refresh_token`; it does not check freshness and always refreshes;
   verified in E5). codex itself writes the rotated refresh_token back to auth.json.
5. **Positive receipt** (`judge`, pure): the refresh_token or access_token fingerprint in the refreshed auth.json
   changed => refreshed. Never look at the rpc return value or the exit code (measured: under a mock the rpc
   errored but the token had already rotated).
6. Refreshed -> CAS write-back (`WHERE rev = base`) -> delete the local copy + pending. CAS miss (the owner logged
   in again meanwhile) -> discard our copy. Write-back failed (NAS unreachable) -> **keep** pending + the local
   copy; the next tick pushes it first via `recovery_action` (the refresh_token has already rotated; losing this
   copy means logging in again).
7. Not refreshed -> classify codex's own words as auth_failed (refresh_token revoked / expired / invalidated) or
   transient, record it on the NAS, release the lease.

Alerts go through `accounts.authalert` (package 36: Bark first, Lark fallback; machine + account + reason + one
complete pasteable command line; throttling lives there): auth_failed alerts immediately; transient alerts only when
the NAS copy has less than `REFRESHER_TRANSIENT_ALERT_LEFT_S` left; once healthy (`recovered_keys`) a recovery is pushed.
"""
from __future__ import annotations

import json
import os
import re
import select
import signal
import subprocess
import time
from typing import Callable, List, Optional

from model_accounts import codexauth as A
from model_accounts import token as T

#: Refresh runs only on this host (server is always on, has larkx, is close to the NAS; the claude health check runs
#: there too). Do not schedule it on several machines -- the lease prevents collisions, but the second machine would
#: run for nothing every tick and report "lease held by someone else".
REFRESHER_MACHINE = "server"
#: Cap for one app-server initialize + account/read.
APP_SERVER_TIMEOUT_S = 90
STATE_OK = "ok"
STATE_TRANSIENT = "transient"
STATE_AUTH_FAILED = "auth_failed"

#: Markers in codex's own output for "the refresh_token is no longer usable" (error codes and messages from
#: codex-rs/login/src/auth/manager.rs).
PERMANENT_MARKERS = ("refresh_token_reused", "refresh_token_expired", "refresh_token_invalidated", "invalid_grant",
                     "your refresh token was already used", "your refresh token has expired",
                     "your refresh token was revoked")
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def refresher_root() -> str:
    from model_accounts import codexauto  # noqa: PLC0415 -- single source of truth for the state dir (`~/.codex_auto`, 0700)
    return os.path.join(codexauto.state_dir(), "refresher")


def account_dir(account: str) -> str:
    return os.path.join(refresher_root(), account)


# ───────────────────────── Pure criteria ─────────────────────────
def is_permanent(text: str) -> bool:
    low = _ANSI.sub("", text or "").lower()
    if any(m in low for m in PERMANENT_MARKERS):
        return True
    # codex always treats an oauth 401 as permanent (manager.rs: status == UNAUTHORIZED -> Permanent)
    return bool(re.search(r"failed to refresh token\s+status=401", low))


def judge(before: dict, after_doc, rpc: dict, stderr: str) -> tuple:
    """-> (state, detail, new_fields|None) (pure). `before` = the stored fields before the refresh."""
    new = A.bundle_fields(after_doc)
    if new is not None:
        moved = (T.fingerprint(new["refresh_token"]) != T.fingerprint(before.get("refresh_token") or "")
                 or T.fingerprint(new["access_token"]) != T.fingerprint(before.get("access_token") or ""))
        if moved:
            return STATE_OK, "", new
    err = rpc.get("error") or ""
    text = "%s\n%s" % (err, stderr or "")
    if is_permanent(text):
        tail = [re.sub(r"^\s*\d{4}-\d\d-\d\dT[\d:.]+Z\s*", "", ln)
                for ln in _ANSI.sub("", stderr or "").splitlines() if "refresh" in ln.lower()][-2:]
        return STATE_AUTH_FAILED, ("%s %s" % (err, " | ".join(tail))).strip()[-400:], None
    res = rpc.get("result")
    if isinstance(res, dict) and res.get("account") is None and res.get("requiresOpenaiAuth"):
        return STATE_AUTH_FAILED, "codex considers this login unusable (account/read returned account=null)", None
    return STATE_TRANSIENT, (err or _ANSI.sub("", stderr or "").strip()[-300:] or "refresh failed (unknown reason)")[-400:], None


def recovery_action(pending: dict, local: Optional[dict], row_rev: Optional[int]) -> str:
    """What to do with a pending left by the previous tick (pure) -> push / discard / clear.
    - local copy missing, or fingerprints equal the baseline (never refreshed) -> clear;
    - refreshed and the NAS is still at base rev -> push (write the rotated copy back);
    - the NAS has changed already (the owner logged in again) -> discard."""
    if not local:
        return "clear"
    if (T.fingerprint(local.get("refresh_token") or "") == pending.get("base_refresh_fp")
            and T.fingerprint(local.get("access_token") or "") == pending.get("base_access_fp")):
        return "clear"
    if row_rev is not None and int(row_rev) == int(pending.get("base_rev", -1)):
        return "push"
    return "discard"


# ───────────────────────── app-server driver (IO) ─────────────────────────
def _clean_env(home: str) -> dict:
    env = {k: v for k, v in os.environ.items()
           if k not in ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN")}
    env["CODEX_HOME"] = home
    env["NO_COLOR"] = "1"
    return env


def codex_bin() -> str:
    """The codex executable: `CODEX_AUTO_CODEX_BIN` (codex_auto's existing seam) -> PATH -> `~/.local/bin/codex`
    (pm2 cron does not source the profile, so PATH may lack ~/.local/bin; same rule as `tokenhealth` finding claude)."""
    import shutil  # noqa: PLC0415
    raw = (os.environ.get("CODEX_AUTO_CODEX_BIN") or "").strip()
    return raw or shutil.which("codex") or os.path.expanduser("~/.local/bin/codex")


def app_server_argv(binary: Optional[str] = None) -> List[str]:
    """argv of the stdio app-server (shared by refresh / quota read; `codexprobe` uses it to check whether a new codex
    version still accepts it; do not copy it elsewhere).
    Warning: keep it a list literal: `codexspawnsites` recognizes spawn sites by the element right after the first
    one in the list being "app-server"."""
    return [binary or codex_bin(), "app-server", "-c", 'cli_auth_credentials_store="file"']


def app_server_calls(home: str, calls, *, binary: Optional[str] = None, timeout: float = APP_SERVER_TIMEOUT_S,
                     stderr_path: Optional[str] = None, client_name: str = "harness_codex_refresher",
                     client_title: str = "dev-harness codex refresher") -> tuple:
    """Start `codex app-server` (stdio) -> initialize -> send `calls` in order (`[(method, params), ...]`) -> shut down.

    -> `([one {"result"|"error"} per call], stderr tail)`. Never raises (failed start / timeout / exit all become
    error). After one step fails the remaining calls are not sent; each gets `{"error": "previous step failed, not sent"}`.
    Empty `stderr_path` = stderr goes to DEVNULL (the read-only quota leg writes no files into CODEX_HOME).
    Shared by: refresh (`drive_app_server`, this module) / zero-token quota read (`src/model_accounts/codexquota.py`).
    Do not copy the JSON-RPC transport a third time."""
    calls = list(calls)
    if stderr_path:
        try:
            errfh = open(stderr_path, "w", encoding="utf-8")  # atomicio: ok(child process stderr log, never polled)
        except OSError as e:
            return [{"error": "cannot write stderr log: %s" % e} for _ in calls], ""
    else:
        errfh = subprocess.DEVNULL
    argv = app_server_argv(binary)
    try:
        proc = subprocess.Popen(argv, env=_clean_env(home), cwd=home, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=errfh, start_new_session=True)
    except OSError as e:
        if errfh is not subprocess.DEVNULL:
            errfh.close()
        return [{"error": "cannot start %s: %s" % (argv[0], e)} for _ in calls], ""
    deadline = time.monotonic() + timeout
    buf = b""
    out: List[dict] = []

    def send(obj):
        proc.stdin.write((json.dumps(obj) + "\n").encode("utf-8"))
        proc.stdin.flush()

    def wait_for(msg_id):
        nonlocal buf
        while time.monotonic() < deadline:
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                try:
                    m = json.loads(line.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if isinstance(m, dict) and m.get("id") == msg_id and "method" not in m:
                    return m
            r, _, _ = select.select([proc.stdout], [], [], 0.5)
            if r:
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    return None
                buf += chunk
            elif proc.poll() is not None:
                return None
        return None

    try:
        send({"id": 1, "method": "initialize",
              "params": {"clientInfo": {"name": client_name, "title": client_title, "version": "1"},
                         "capabilities": {"experimentalApi": True}}})
        if wait_for(1) is None:
            out = [{"error": "app-server did not answer initialize (timeout or exit)"} for _ in calls]
        else:
            send({"method": "initialized", "params": {}})
            for i, (method, params) in enumerate(calls):
                if out and "error" in out[-1]:
                    out.append({"error": "previous step failed, not sent"})
                    continue
                send({"id": i + 2, "method": method, "params": params or {}})
                m = wait_for(i + 2)
                if m is None:
                    out.append({"error": "app-server did not answer %s (timeout or exit)" % method})
                elif m.get("error"):
                    out.append({"error": str((m.get("error") or {}).get("message") or m.get("error"))})
                else:
                    out.append({"result": m.get("result")})
    except (OSError, ValueError) as e:
        out = out + [{"error": "communication with app-server failed: %s" % e} for _ in range(len(calls) - len(out))]
    finally:
        # Close stdin first and let it shut down on its own (measured: 0.162.0 exits cleanly on EOF right away); only
        # kill the whole group if it does not -- never TERM straight away: before shutting down it may still be
        # writing the rotated refresh_token back to auth.json.
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.wait()
        if errfh is not subprocess.DEVNULL:
            errfh.close()
    tail = ""
    if stderr_path:
        try:
            with open(stderr_path, encoding="utf-8", errors="replace") as f:
                tail = f.read()[-4000:]
        except OSError:
            tail = ""
    return out, tail


def drive_app_server(home: str, *, binary: Optional[str] = None, timeout: float = APP_SERVER_TIMEOUT_S) -> tuple:
    """Start `codex app-server` (stdio) -> initialize -> account/read{refreshToken:true} -> shut down.
    -> (rpc: {"result"|"error"}, stderr tail). Never raises (a failed start also becomes error)."""
    rpcs, tail = app_server_calls(home, [("account/read", {"refreshToken": True})], binary=binary, timeout=timeout,
                                  stderr_path=os.path.join(home, "app-server.stderr"))
    return rpcs[0], tail


# ───────────────────────── Private directory (IO) ─────────────────────────
def _write_private_json(path: str, obj: dict) -> None:
    from model_accounts._internal import atomicio  # noqa: PLC0415
    old = os.umask(0o077)
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        atomicio.write_json_atomic(path, obj, indent=2, fsync=True, mode=0o600)
    finally:
        os.umask(old)


def _read_json(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _wipe(d: str) -> None:
    for name in ("auth.json", "pending.json"):
        try:
            os.unlink(os.path.join(d, name))
        except FileNotFoundError:
            pass


def _materialize(d: str, fields: dict) -> None:
    os.makedirs(d, mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)
    cfg = os.path.join(d, "config.toml")
    if not os.path.isfile(cfg):
        from model_accounts._internal import atomicio  # noqa: PLC0415
        atomicio.write_text_atomic(cfg, 'cli_auth_credentials_store = "file"\n', mode=0o600)
    _write_private_json(os.path.join(d, "auth.json"), A.full_bundle(**fields))


# ───────────────────────── One account ─────────────────────────
def _fields_of(row: dict) -> dict:
    return {k: str(row.get(k) or "") for k in ("id_token", "access_token", "refresh_token", "account_id",
                                                "last_refresh")}


def recover(cli, account: str, row_rev: Optional[int], *, machine: str, store=None) -> Optional[dict]:
    """Handle a pending left by the previous tick (see `recovery_action`). No pending -> None."""
    from model_accounts import codexstore as CS  # noqa: PLC0415
    store = store or CS
    d = account_dir(account)
    pending = _read_json(os.path.join(d, "pending.json"))
    if not pending:
        return None
    local = A.bundle_fields(_read_json(os.path.join(d, "auth.json")))
    act = recovery_action(pending, local, row_rev)
    if act == "push":
        row = store.cas_refreshed(cli, account, int(pending["base_rev"]), local, machine=machine,
                                  updated_by="recover")
        _wipe(d)
        return {"action": "recovered" if row else "recover_superseded", "rev": (row or {}).get("rev")}
    _wipe(d)
    return {"action": "pending_" + act}


def refresh_one(cli, meta: dict, *, machine: str, force: bool = False, now: Optional[float] = None,
                driver: Optional[Callable] = None, store=None) -> dict:
    """Refresh one account (see steps 1-7 in the module docstring). -> {account, action, state?, detail?, left_s?}.
    NAS errors propagate as `StoreError`."""
    from model_accounts import codexstore as CS  # noqa: PLC0415
    store = store or CS
    driver = driver or drive_app_server
    now = time.time() if now is None else now
    account = meta["account"]
    out = {"account": account}
    rec = recover(cli, account, meta.get("rev"), machine=machine, store=store)
    if rec:
        out["recovery"] = rec
        if rec["action"] in ("recovered", "recover_superseded"):
            out["action"] = rec["action"]
            return out
    exp = store.access_exp_epoch(meta)
    out["left_s"] = (exp - now) if exp else None
    last = str(meta.get("refresh_state") or "")
    if not force and not A.needs_refresh(exp, now=now):
        # Note: "far from the refresh point" != "this copy is good" (fixed 2026-10-20): the rejected-at-runtime path
        #   can mark the NAS auth_failed (force refresh rejected / the freshly rotated copy rejected again) or
        #   transient (force refresh temporarily failed) **far from the refresh point**. Previously this still
        #   returned `fresh` => `recovered_keys` turned the alert just sent into "recovered by itself" and cleared the
        #   6-hour throttle => the next rejection alerted again = flip-flopping pushes.
        #   · auth_failed -> `dead` (not in `_OK_ACTIONS`; `alerts_for` reports store_dead from the state, no repeat
        #     within the throttle) -- only a new login (rev changes, state resets) or a real refresh recovers it;
        #   · transient -> not judged good; go on and **actually refresh once** (the last force refresh failed and
        #     this copy is known to be rejected; at most once per tick, bounded).
        if last == STATE_AUTH_FAILED:
            out.update(action="dead", state=STATE_AUTH_FAILED, detail=str(meta.get("refresh_detail") or "")[:300])
            return out
        if last != STATE_TRANSIENT:
            out["action"] = "fresh"
            return out
    rev = int(meta["rev"])
    if not store.claim_lease(cli, account, rev, machine=machine):
        out["action"] = "lease_busy"
        out["detail"] = "lease held by %s or rev changed" % (meta.get("lease_by") or "someone else")
        return out
    full = store.fetch_full(cli, account)
    if not full or int(full.get("rev", -1)) != rev:
        out["action"] = "lease_busy"
        out["detail"] = "rev changed after taking the lease"
        return out
    before = _fields_of(full)
    d = account_dir(account)
    _write_private_json(os.path.join(d, "pending.json"), {
        "base_rev": rev, "base_refresh_fp": T.fingerprint(before["refresh_token"]),
        "base_access_fp": T.fingerprint(before["access_token"]), "at": now})
    _materialize(d, before)
    rpc, stderr = driver(d)
    state, detail, new = judge(before, _read_json(os.path.join(d, "auth.json")), rpc, stderr)
    out["state"] = state
    if state == STATE_OK:
        row = store.cas_refreshed(cli, account, rev, new, machine=machine)   # raises if the NAS is unreachable -> pending stays for the next tick
        _wipe(d)
        if row is None:
            out["action"] = "superseded"
            return out
        out["action"] = "refreshed"
        out["access_fp"] = T.fingerprint(new["access_token"])   # fingerprint of the new copy (the rejected-at-runtime path records "this copy was rotated in because of a 401")
        nexp = A.jwt_exp(new["access_token"])
        out["left_s"] = (nexp - now) if nexp else None
        return out
    _wipe(d)
    out["action"] = "failed"
    out["detail"] = detail
    store.record_refresh(cli, account, rev, state, detail, machine=machine)
    return out


# ───────────────────────── All accounts + alerts ─────────────────────────
class Busy(RuntimeError):
    pass


def _lock(wait_s: float = 0):
    """Local refresh lock. `wait_s<=0` = try once (scheduled tick: skip on contention); >0 = wait at most this long
    (rejected-at-runtime path: if the scheduled tick is running, wait for it rather than drop this report).
    Not acquired -> `Busy`."""
    from model_accounts._internal import flockwait  # noqa: PLC0415
    root = refresher_root()
    os.makedirs(root, mode=0o700, exist_ok=True)
    fh = open(os.path.join(root, ".lock"), "a+", encoding="utf-8")  # atomicio: ok(flock anchor, never read as data)
    try:
        flockwait.acquire(fh.fileno(), timeout=wait_s, lock_path=os.path.join(root, ".lock"), error=Busy,
                          timeout_message=lambda w: "another refresh is running on this machine (waited %.0fs)" % w)
    except BaseException:
        fh.close()
        raise
    return fh


def refresh_all(cli, *, accounts: List[str], machine: str, force: bool = False, now: Optional[float] = None,
                driver=None, store=None) -> List[dict]:
    from model_accounts import codexstore as CS  # noqa: PLC0415
    store = store or CS
    fh = _lock()
    try:
        rows = {r["account"]: r for r in store.fetch_meta(cli)}
        out = []
        for a in accounts:
            meta = rows.get(a)
            if not meta:
                out.append({"account": a, "action": "missing_remote"})
                continue
            try:
                out.append(refresh_one(cli, meta, machine=machine, force=force, now=now, driver=driver, store=store))
            except Exception as e:  # noqa: BLE001 -- one account failing must not drag down the others; report as is
                # write-back failures land here too: pending stays and the next tick's recover fills it in; time left
                # is computed from the NAS copy (same alert rule as transient)
                exp = store.access_exp_epoch(meta)
                t = time.time() if now is None else now
                out.append({"account": a, "action": "error", "state": STATE_TRANSIENT,
                            "detail": store.scrub("%s: %s" % (type(e).__name__, e)),
                            "left_s": (exp - t) if exp else None})
        return out
    finally:
        fh.close()


def alerts_for(results: List[dict], *, machine: str) -> List[A.CodexAuthMissing]:
    """Which results need an alert (pure)."""
    errs = []
    for r in results:
        act, left = r.get("action"), r.get("left_s")
        if act == "missing_remote":
            errs.append(A.CodexAuthMissing(r["account"], "the NAS has no login for this account yet (after rollout each account must log in once)",
                                           machine=machine, where="codex-auth-refresh", kind="store_missing",
                                           store_dead=True))
        elif r.get("state") == STATE_AUTH_FAILED:
            errs.append(A.CodexAuthMissing(r["account"], "the NAS login is no longer valid, refresh rejected: %s" % (r.get("detail") or "")[:200],
                                           machine=machine, where="codex-auth-refresh", kind="store_dead",
                                           store_dead=True))
        elif act in ("failed", "error") and (left is None or left < A.REFRESHER_TRANSIENT_ALERT_LEFT_S):
            errs.append(A.CodexAuthMissing(
                r["account"], "refreshing the NAS copy keeps failing (%s); access_token has %s left, fix it before it expires"
                % ((r.get("detail") or "")[:200], "%.1f days" % (left / 86400) if left is not None else "unknown"),
                machine=machine, where="codex-auth-refresh", kind="refresh_transient"))
    return errs


#: Actions meaning "this account is currently healthy on the refresher side".
_OK_ACTIONS = ("fresh", "refreshed", "recovered", "recover_superseded", "superseded")


def recovered_keys(results: List[dict], *, machine: str) -> List[str]:
    """Recovery keys for accounts this refresh tick **actually verified as healthy** (pure): the NAS is reachable
    (true if we got here) + accounts whose action is a healthy one. lease_busy (not checked) / failed / error /
    missing_remote do not count."""
    keys = [A.recover_key(machine, A.ALL_ACCOUNTS, A.SCOPE_REFRESH)]
    keys += [A.recover_key(machine, r["account"], A.SCOPE_REFRESH) for r in results if r.get("action") in _OK_ACTIONS]
    return keys


# ───────────────────────── Rejected at runtime: force refresh immediately ─────────────────────────
# On some machine codex, running on the NAS-managed copy, suddenly gets a 401 (the server revoked the NAS copy while
# it is still far from `REFRESH_AHEAD_S` and `refresh_state` is still ok) => that machine's
# `model_accounts.codexrejected` reports "which account, which copy was rejected (access_token fingerprint)" here
# (`account-token codex refresh --account <account> --rejected-fp <fingerprint> --json --notify`, via ssh or locally).
# The refresher **itself** decides whether to refresh (`rejected_action`) and writes the NAS as usual afterwards;
# refresh fails = the usual path judges auth_failed and writes the NAS -> the alert carries the phone
# re-authorization link / the scan starts a session within <=10 minutes. Clients never touch NAS state; only this
# code judges. Design doc `docs/design/codex-auth-store.md` §5.2.

#: Minimum gap between two "force refresh immediately" runs for the same rejected token (fingerprint) -- the retry
#: pace when the last one failed (transient / lease busy); also absorbs several machines / processes reporting the
#: same copy at once (after the first report refreshes, the rest land on `already_rotated`).
REJECT_RETRY_S = 10 * 60
#: The copy just rotated in because of a 401 is reported rejected again: no further rotation within this window. If
#: the new token is rejected too => it is not a token freshness problem (account disabled / workspace change / needs a
#: new login), and refreshing again would only spin the refresh_token -- alert and ask the owner to log in again.
REJECT_REMINT_MIN_S = 6 * 3600
#: When a rejection is reported while the scheduled tick holds the local refresh lock: wait at most this long (that
#: tick takes <= `APP_SERVER_TIMEOUT_S` per account). Not acquired -> `busy`; the reporter reports again on the next
#: rejection after `REJECT_RETRY_S`.
REJECT_LOCK_WAIT_S = 150

REJ_FORCE = "force"                        # the NAS copy is the rejected one -> force refresh immediately
REJ_ALREADY_ROTATED = "already_rotated"    # the NAS already holds a different copy (refreshed / someone logged in again) -> no refresh, the reporter pulls
REJ_THROTTLED = "throttled"                # this copy was force-refreshed for a rejection within `REJECT_RETRY_S` (and failed) -> no refresh this time
REJ_AFTER_REFRESH = "rejected_after_refresh"   # this copy was just rotated in because of a rejection and is rejected again -> no refresh, NAS records auth_failed, alert asks for a new login
REJ_DEAD = "already_dead"                  # the NAS already judged this copy auth_failed -> no more force refreshes (pointless), alert as before


def rejected_action(store_fp: str, rejected_fp: str, record: Optional[dict], now: float,
                    store_state: str = "") -> str:
    """Reported: "copy `rejected_fp` of account X was rejected by codex" -> what the refresher does (pure, one of `REJ_*`).

    `store_fp` = access_token fingerprint of the current NAS copy; `record` = this account's last force refresh for a
    rejection in the local ledger (`{"rejected_fp", "at", "outcome", "minted_fp", "minted_at"}`, none = None);
    `store_state` = the NAS row's `refresh_state`.
    The order is a contract:
      1. NAS copy != rejected copy -> `already_rotated` (no refresh: the rejected copy is no longer on the NAS, we
         would refresh a copy nobody reported as bad);
      1'. the NAS already judged this copy `auth_failed` -> `already_dead` (no refresh: previously it force-refreshed
         again every `REJECT_RETRY_S` with no upper bound; only a new login fixes this copy, the refresher alerts as
         before, no repeat within the throttle);
      2. rejected copy = the copy rotated in last time because of a rejection, less than `REJECT_REMINT_MIN_S` ago
         -> `rejected_after_refresh`;
      3. the same copy was already force-refreshed for a rejection within `REJECT_RETRY_S` -> `throttled`;
      4. otherwise -> `force`."""
    if (store_fp or "") != (rejected_fp or ""):
        return REJ_ALREADY_ROTATED
    if store_state == STATE_AUTH_FAILED:
        return REJ_DEAD
    rec = record if isinstance(record, dict) else {}
    try:
        minted_at = float(rec.get("minted_at") or 0)
        at = float(rec.get("at") or 0)
    except (TypeError, ValueError):
        minted_at = at = 0.0
    if rec.get("minted_fp") and rec.get("minted_fp") == rejected_fp and now - minted_at < REJECT_REMINT_MIN_S:
        return REJ_AFTER_REFRESH
    if rec.get("rejected_fp") == rejected_fp and now - at < REJECT_RETRY_S:
        return REJ_THROTTLED
    return REJ_FORCE


def rejected_ledger_path() -> str:
    """The refresher's local "force-refreshed because of a rejection" ledger (not on the NAS: the NAS only holds the
    `refresh_state` the refresher judged)."""
    return os.path.join(refresher_root(), "rejected.json")


def _load_rejected() -> dict:
    obj = _read_json(rejected_ledger_path())
    return obj if isinstance(obj, dict) else {}


def rejected_record(prev: Optional[dict], result: dict, rejected_fp: str, now: float) -> dict:
    """What the ledger records for this account after this force refresh (pure). Refreshed -> record the new copy's
    fingerprint and time (`minted_*`, used to detect "just rotated in and rejected again"); not refreshed -> keep the
    previously rotated copy (`minted_*` is not lost)."""
    rec = {"rejected_fp": rejected_fp, "at": now, "outcome": result.get("action"), "state": result.get("state")}
    if result.get("action") == "refreshed" and result.get("access_fp"):
        rec["minted_fp"], rec["minted_at"] = result["access_fp"], now
    elif isinstance(prev, dict) and prev.get("minted_fp"):
        rec["minted_fp"], rec["minted_at"] = prev.get("minted_fp"), prev.get("minted_at")
    return rec


def refresh_rejected(cli, account: str, rejected_fp: str, *, machine: str, reported_by: str = "",
                     now: Optional[float] = None, driver=None, store=None, wait_s: float = REJECT_LOCK_WAIT_S) -> dict:
    """The rejected-at-runtime path (see this section's header). -> `{account, rejected: REJ_*, action, state?,
    detail?, left_s?, access_fp?, reported_by}`; local refresh lock not acquired -> raises `Busy`; NAS errors propagate
    as `StoreError`. Only `force` actually refreshes (`refresh_one(force=True)`; lease / pending / receipt / CAS are
    all the usual machinery)."""
    from model_accounts import codexstore as CS  # noqa: PLC0415
    store = store or CS
    fh = _lock(wait_s)
    try:
        t = time.time() if now is None else now
        rows = {r["account"]: r for r in store.fetch_meta(cli)}
        meta = rows.get(account)
        out = {"account": account, "reported_by": reported_by}
        if not meta:
            out.update(rejected=REJ_FORCE, action="missing_remote")
            return out
        ledger = _load_rejected()
        verdict = rejected_action(str(meta.get("access_fp") or ""), rejected_fp, ledger.get(account), t,
                                  store_state=str(meta.get("refresh_state") or ""))
        out["rejected"] = verdict
        if verdict == REJ_DEAD:
            out.update(action=verdict, state=STATE_AUTH_FAILED, detail=str(meta.get("refresh_detail") or "")[:300])
            return out
        if verdict == REJ_AFTER_REFRESH:
            # Note: the copy just rotated in because of a 401 is rejected again = only a new login fixes it =>
            #   **write it to the NAS**: previously this was only in the refresher's local ledger and the NAS still
            #   said ok => the next scheduled tick judged `fresh` and turned the alert into "recovered" (flip-flopping
            #   pushes), the phone re-authorization scan (which reads the NAS `refresh_state`) ignored it, and the
            #   alert carried no re-authorization link. After writing auth_failed: `rejected_alerts` takes the usual
            #   store_dead path (with phone re-authorization), the scan starts a session within <=10 minutes, and the
            #   scheduled tick judges `dead` and does not clear it.
            why = ("codex on %s reported auth rejected (401), and the rejected copy is the one the refresher rotated in "
                   "less than %d hours ago because of the same rejection -- not a token freshness problem (account "
                   "disabled / workspace change / needs a new login); refreshing again would only spin"
                   % (reported_by or "some machine", REJECT_REMINT_MIN_S // 3600))
            out["action"] = verdict
            if store.record_refresh(cli, account, int(meta["rev"]), STATE_AUTH_FAILED, why, machine=machine):
                out.update(state=STATE_AUTH_FAILED, detail=why)
            return out
        if verdict != REJ_FORCE:
            out["action"] = verdict
            return out
        out.update(refresh_one(cli, meta, machine=machine, force=True, now=t, driver=driver, store=store))
        ledger[account] = rejected_record(ledger.get(account), out, rejected_fp, t)
        _write_private_json(rejected_ledger_path(), ledger)
        return out
    finally:
        fh.close()


def rejected_alerts(result: dict, *, machine: str) -> List[A.CodexAuthMissing]:
    """Alerts for the rejected-at-runtime path (pure).
    - force refresh rejected (`auth_failed`) / account missing on the NAS -> **the usual** `alerts_for`
      (`store_dead` -> the alert carries the phone re-authorization link; `refresh_one` already recorded the NAS
      `refresh_state` as auth_failed -> the scan accepts it too);
    - force refresh failed transiently -> alert immediately (do not wait based on days left: that machine is being
      rejected right now);
    - the copy just rotated in because of a rejection is rejected again -> the NAS already records auth_failed
      (`refresh_rejected`) => same as the first case via `alerts_for` (store_dead); only if writing the NAS failed
      (rev changed meanwhile) fall back to the "refreshing again is pointless, please log in again" alert below;
    - the NAS already judged auth_failed (`already_dead`) -> same as the first case (no repeat within the throttle);
    - `already_rotated` / `throttled` / refreshed -> no alert (a successful refresh recovers via `recovered_keys`)."""
    acct, src = result.get("account") or "", result.get("reported_by") or "some machine"
    rej, act = result.get("rejected"), result.get("action")
    if act == "missing_remote" or result.get("state") == STATE_AUTH_FAILED:
        return alerts_for([result], machine=machine)
    if rej == REJ_AFTER_REFRESH:
        return [A.CodexAuthMissing(
            acct, "codex on %s reported auth rejected (401), and the rejected copy is the one the refresher rotated in "
                  "less than %d hours ago because of the same rejection -- not a token freshness problem (account "
                  "disabled / workspace change / needs a new login); refreshing again would only spin"
                  % (src, REJECT_REMINT_MIN_S // 3600),
            machine=machine, where="codex-auth-refresh(401)", kind=REJ_AFTER_REFRESH, store_dead=True)]
    if rej == REJ_FORCE and act in ("failed", "error"):
        return [A.CodexAuthMissing(
            acct, "codex on %s reported auth rejected (401); the refresher's immediate force refresh failed "
                  "(transient: %s). If the same copy is rejected again after %d minutes it will retry"
                  % (src, (result.get("detail") or "")[:200], REJECT_RETRY_S // 60),
            machine=machine, where="codex-auth-refresh(401)", kind="rejected_refresh_transient")]
    return []
