# -*- coding: utf-8 -*-
"""model_accounts.codexrejected -- codex reports auth rejected (401) **at runtime** -> have the refresher
force-refresh this account **immediately**.

Design doc: `docs/design/codex-auth-store.md` §5.2.

## Why it exists
The server revoked the NAS copy of the access_token while it is still far from its refresh point
(`codexauth.REFRESH_AHEAD_S`) and the NAS `refresh_state` is still ok => the scheduled refresher will not touch it,
and every machine keeps getting rejected with the same token that is bound to 401; phone re-authorization only
triggers once the refresher **actually refreshes** and gets rejected -- up to `REFRESH_AHEAD_S` later. This module
reports "rejected at runtime" straight to the refresher so it refreshes now: success = every machine pulls the new
token and heals on its own (self-healing, the owner is not bothered); failure = the refresher **itself** judges
auth_failed and writes it to the NAS -> the existing alert with the phone re-authorization link / the scan starts a
session within <=10 minutes. This module never writes NAS state (only the refresher judges).

## Callers
- The codex leg of dev-harness `modelcall` (the process is started in dev-harness `codexrun`): a failure judged as
  `FAIL_AUTH` by `codexauto.failure_kind` (auth looks **only at failure events**) ->
  `on_auth_failure(account, home, fp=fingerprint of the copy read before starting)`.
  (Before v0.6.1 the Node supervisor of bare `codex_auto` and the headless three-account relay also called it;
  both were removed together with the interactive relay.)
`on_auth_failure` only runs the cheap gates (switch / is this machine on the managed profile / dedup / did the
caller pass a fingerprint), then **starts a detached report process** (`account-token codex rejected`) and returns
-- it never blocks the caller (asking the refresher over ssh can take up to `ASK_TIMEOUT_S`).
Cannot start it -> create a record in `unstarted_dir()` (one file per record); each machine's scheduled pull tick
(`account-token codex pull --notify`) runs `retry_unstarted`, which re-runs `report` once (self-healing; if the
retry is not picked up either, `report` alerts by itself).

## What one report process (`report`) does
1. Gates (`plan_report`, pure): switch off / this machine is not on the NAS-managed profile (a self-logged-in
   codex refreshes itself) / the same copy was already reported within `REPORT_DEDUP_S` (the window counts from
   the **end** of the previous report) -> do not report. Passing the gates "claims" a slot under the ledger lock;
   of several concurrent reporters only one actually reports.
2. Pull this account once first: the NAS already holds a different copy (the scheduled refresh just rotated it /
   the owner just logged in again) -> pulling fixes it (`pulled_newer`), the refresher is not bothered.
3. Still the same copy -> **first verify it is really rejected** (`probe_token`: one zero-token quota read; the
   managed profile never refreshes): the server accepts it (quota was read) -> `not_rejected`, do not ask the
   refresher to force-refresh (a substring false positive must not escalate into a real rotation); the same copy
   reported again (the previous outcome was `not_rejected`) = second strike: no re-verification, report anyway
   (when the verification keeps disagreeing with codex's 401, hand it to the refresher to converge by its rules).
4. Rejected / undecidable -> ask the refresher (`ask_refresher`: this machine is the refresher -> local
   subprocess; otherwise ssh over via the host slot `fleet_run`)
   `account-token codex refresh --account <account> --rejected-fp <fingerprint> --reported-by <this machine> --json --notify`.
   The refresher judges (`codexrefresh.rejected_action`) and alerts by itself.
5. The refresher says it rotated / it is already a different copy -> pull again (once more if nothing arrived) ->
   `healed` (the local copy is no longer the rejected one).
6. Nobody picked it up (refresher unreachable / switch off on the refresher / unrecognized outcome), the
   refresher rotated but this machine cannot pull, or the report process itself failed -> **local alert**
   (`reject_unreported`; the fix depends on the cause: `codexauth.fix_commands(cause=...)`).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from typing import Callable, Dict, List, Optional, Tuple

from model_accounts import authalert as AA
from model_accounts import codexauth as A
from model_accounts import codexrefresh as R
from model_accounts import token as T

#: Same account, same rejected token: report only once within this window (= the refresher's minimum interval
#: between two force refreshes of the same copy; single source of truth lives in the refresher).
#: The window starts at the **end** of the previous report (`done_at`): the refresher's force-refresh timestamp
#: falls after the reporter's claim (ssh + waiting on the refresh lock in between); counting from the claim, the
#: next report would land exactly on the refresher's `throttled` and waste a whole window (~20 min real retry).
REPORT_DEDUP_S = R.REJECT_RETRY_S
#: Sum of the host-side caps for pushing one notification + the alert exit starting a phone re-authorization
#: session (dev-harness: server-local Bark `barkpush.DEFAULT_TIMEOUT`, `reauth.model.HOOK_WAIT_S`). This package
#: may not import host modules => the value is written here and locked against the host constants by
#: `tests/test_codex_auth_rejected.py::test_ask_timeout_covers_the_refresher_notify_leg`.
HOST_NOTIFY_S = 30
#: The refresher's `--notify` leg: one alert + one recovery, each = auth-alert ledger lock + one push + Lark
#: fallback when the push fails.
REFRESHER_NOTIFY_S = 2 * (AA.LOCK_TIMEOUT_S + AA.LARK_TIMEOUT_S + HOST_NOTIFY_S)
#: Total cap for asking the refresher once: wait for its refresh lock (`REJECT_LOCK_WAIT_S`) + one refresh
#: (`APP_SERVER_TIMEOUT_S`) + its alert / recovery (`REFRESHER_NOTIFY_S`) + margin for ssh connect and process
#: start. Do not make it shorter than what the refresher really needs: a timeout = this machine decides "nobody
#: picked it up" and alerts again, while the refresher has in fact already alerted (the same event pushed twice).
ASK_TIMEOUT_S = R.REJECT_LOCK_WAIT_S + R.APP_SERVER_TIMEOUT_S + REFRESHER_NOTIFY_S + 60
#: Max wait for the ledger lock (concurrent report processes only read-modify-write; fast).
LEDGER_LOCK_WAIT_S = 10

#: Outcomes of `plan_report` / `on_auth_failure`.
PLAN_REPORT = "report"
PLAN_OFF = "off"                # NAS-managed switch is off: every machine logs in itself and codex refreshes itself; not this module's business
PLAN_UNMANAGED = "unmanaged"    # this account on this machine is not the NAS-managed profile (self-logged-in / other auth / expired / no file)
PLAN_DEDUP = "dedup"            # the same copy was already reported within `REPORT_DEDUP_S` (or someone is reporting it now)
PLAN_NO_FP = "no_fp"            # the caller gave no fingerprint of "the copy actually used this time": do not read the on-disk copy now (it may be a freshly swapped-in good token)

#: This module's own outcomes in `report()["action"]` (the rest come from the refresher, see `REFRESHER_HANDLED`).
ACT_PULLED_NEWER = "pulled_newer"
ACT_NOT_REJECTED = "not_rejected"   # verified: the server accepts this token => do not ask the refresher to force-refresh
ACT_ERROR = "error"                 # the report process itself failed

#: Outcomes of `probe_token`.
PROBE_ACCEPTED = "accepted"         # the zero-token quota read really returned quota = the server accepts this token
PROBE_REJECTED = "rejected"         # the quota read was rejected and the error text hits the auth word list
PROBE_UNKNOWN = "unknown"           # failed to start / timeout / other error / unrecognized shape -- undecidable, so report anyway (never treated as accepted)
PROBE_SECOND = "second_strike"      # the same copy, previously verified "accepted by the server", was reported again: no re-verification, report anyway

#: Report outcomes meaning "the NAS now holds a newer copy, just pull it".
PULL_AFTER = (ACT_PULLED_NEWER, "refreshed", R.REJ_ALREADY_ROTATED, "recovered", "recover_superseded", "superseded")
#: Outcomes where the refresher has taken over: it rotated (-> pull), or it retries at its own pace (throttled /
#: busy / lease_busy), or it already alerted itself (failed / missing_remote / store_unreachable /
#: rejected_after_refresh, via its `--notify`) => this machine does not alert again.
#: Allow-list: anything not here (`unreachable`, `off` with the switch off on the refresher, `wrong_host` routing,
#: any unrecognized new outcome) always alerts locally -- the refresher did not take over = nobody will handle this
#: rejection, so it must not be silent.
REFRESHER_HANDLED = PULL_AFTER + (R.REJ_THROTTLED, R.REJ_AFTER_REFRESH, R.REJ_DEAD, "busy", "lease_busy", "failed",
                                  "missing_remote", "store_unreachable")


def needs_local_alert(action: str) -> bool:
    """After asking the refresher, does this machine alert (pure)? The refresher did not take over (not in `REFRESHER_HANDLED`) = yes."""
    return action not in REFRESHER_HANDLED


# ───────────────────────── Pure criteria ─────────────────────────
def _num(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def plan_report(*, switch_on: bool, local_kind: str, rejected_fp: str, record: Optional[dict], now: float) -> str:
    """Report or not (pure) -> `PLAN_*`. `record` = this account's previous report in the local ledger (`{"fp", "at",
    "done_at"?, ...}`, none = None). The dedup window starts at the end of the previous report (`done_at`); still
    reporting (only the claim time `at`) = count from the claim."""
    if not switch_on:
        return PLAN_OFF
    if local_kind != A.KIND_ACCESS_ONLY or not rejected_fp:
        return PLAN_UNMANAGED
    rec = record if isinstance(record, dict) else {}
    start = max(_num(rec.get("at")), _num(rec.get("done_at")))
    if rec.get("fp") == rejected_fp and now - start < REPORT_DEDUP_S:
        return PLAN_DEDUP
    return PLAN_REPORT


def is_second_strike(record: Optional[dict], rejected_fp: str) -> bool:
    """The previous report of the same copy ended in "verified, the server accepts it" (`ACT_NOT_REJECTED`) and it was reported again (pure)."""
    rec = record if isinstance(record, dict) else {}
    return bool(rejected_fp) and rec.get("fp") == rejected_fp and rec.get("outcome") == ACT_NOT_REJECTED


def parse_refresher_reply(stdout: str) -> Optional[dict]:
    """Output of the refresher's `refresh --json` -> the last JSON object line (with `action`); unrecognized -> None (pure)."""
    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("action"):
            return obj
    return None


def unreported_alert(account: str, cause: str, detail: str, *, machine: str) -> A.CodexAuthMissing:
    """This machine's `reject_unreported` alert (pure). `cause` = the refresher's outcome / `codexauth.CAUSE_*` /
    `ACT_ERROR` / `"unstarted"`; the first fix step depends on it (`codexauth.fix_commands`)."""
    detail = (detail or "unknown reason")[:200]
    if cause == A.CAUSE_REFRESHER_OFF:
        why = ("codex reported auth rejected (401), but on the refresher (%s) the NAS-managed switch %s is not on: it "
               "does not accept rejection reports and scheduled refresh is stopped too. Step 1 below enables the switch "
               "only for this one force refresh; to restore scheduled refresh, write %s=on back into .env at the "
               "refresher's repo root (if the rollback was intentional, delete that line on this machine too)"
               % (R.REFRESHER_MACHINE, A.ENV_SWITCH, A.ENV_SWITCH))
    elif cause == A.CAUSE_PULL_FAILED:
        why = ("codex reported auth rejected (401); the refresher already rotated, but this machine cannot pull the "
               "new copy (%s) and still holds the rejected one" % detail)
    elif cause == ACT_ERROR:
        why = ("codex reported auth rejected (401); this machine's rejection report process itself failed (%s) and "
               "never got the refresher (%s) to force-refresh" % (detail, R.REFRESHER_MACHINE))
    else:
        why = ("codex reported auth rejected (401); asking the refresher (%s) to force-refresh immediately failed: "
               "%s: %s. On its normal schedule the refresher will not touch this account until its refresh point"
               % (R.REFRESHER_MACHINE, cause or "?", detail))
    return A.CodexAuthMissing(account, why, machine=machine, where="codex-auth-rejected", kind=A.KIND_REJECT_UNREPORTED,
                              cause=cause)


# ───────────────────────── Local ledger (dedup) ─────────────────────────
def _state_dir() -> str:
    from model_accounts import codexauto  # noqa: PLC0415 -- single source of truth for the state dir (`~/.codex_auto`, 0700)
    return codexauto.state_dir()


def ledger_path() -> str:
    return os.path.join(_state_dir(), "auth-rejected.json")


def log_path() -> str:
    return os.path.join(_state_dir(), "auth-rejected.log")


#: Spool directory name for records awaiting a retry. **One record = one file**: the writer (`record_unstarted`;
#: before v0.6.1 also the Node supervisor) writes a dot-prefixed temp name in the same directory, then renames it to
#: `<millis>-<pid>-<random>.json`; the taker (`take_unstarted`) only accepts names that "do not start with a dot and
#: end in `.json`", and after reading **deletes only the files it read**.
#: Why no longer a single jsonl: Node cannot take flock, so a line appended by the other side at the moment the
#: taker "reads -> rewrites / deletes the whole file" was wiped along with it; with one file per record, append =
#: create a new file and take = delete the files read, with no shared "whole file" between them to wipe.
UNSTARTED_DIR = "auth-rejected-unstarted.d"
#: Suffix of real records in the spool (temp names = dot prefix + `.tmp` suffix, never read as records).
UNSTARTED_SUFFIX = ".json"
#: An unreadable real record is renamed with this suffix (no longer ending in `.json` = no longer taken; kept on
#: disk for inspection, reported on stderr).
UNSTARTED_BAD_SUFFIX = ".bad"


def unstarted_dir() -> str:
    """Spool directory for report processes that failed to start (one JSON file per record:
    `{"at", "account", "fp", "why", "by"}`; `spawn_report` creates files here, the scheduled pull tick's
    `retry_unstarted` re-runs and deletes them)."""
    return os.path.join(_state_dir(), UNSTARTED_DIR)


def unstarted_path() -> str:
    """**Legacy shape** (transitional): a single jsonl that both this process and the Node supervisor appended to
    before the change. The Node supervisor was removed in v0.6.1 and new code no longer writes it; `take_unstarted`
    still collects it under the ledger lock -- an old supervisor process (running old code) in a `codex_auto`
    session started before upgrading to v0.6.1 may keep appending until that session ends. Removal condition: every
    machine is on v0.6.1 **and** all `codex_auto` sessions started before the upgrade have ended (at most the
    lifetime of one bare codex_auto session); then remove this whole branch (including the part of
    `take_unstarted` that collects it)."""
    return os.path.join(_state_dir(), "auth-rejected-unstarted.jsonl")


def unstarted_name(now: float, pid: int, rand: str) -> str:
    """File name of one spool record (pure): `<millis>-<pid>-<random>.json`. Millis first => sorting by name = write order."""
    return "%013d-%d-%s%s" % (int(now * 1000), int(pid), rand, UNSTARTED_SUFFIX)


def is_unstarted_record(name: str) -> bool:
    """Is this spool name a **fully written** record (dot-prefixed temp names / set-aside bad files are not)? Pure."""
    return bool(name) and not name.startswith(".") and name.endswith(UNSTARTED_SUFFIX)


def load_ledger() -> Dict[str, dict]:
    try:
        with open(ledger_path(), encoding="utf-8") as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_ledger(obj: dict) -> None:
    from model_accounts._internal import atomicio  # noqa: PLC0415
    os.makedirs(os.path.dirname(ledger_path()), mode=0o700, exist_ok=True)
    atomicio.write_json_atomic(ledger_path(), obj, indent=2, mode=0o600)


class _LedgerLock:
    def __enter__(self):
        from model_accounts._internal import flockwait  # noqa: PLC0415
        os.makedirs(_state_dir(), mode=0o700, exist_ok=True)
        self.fh = open(ledger_path() + ".lock", "a+", encoding="utf-8")  # atomicio: ok(flock anchor, never read as data)
        try:
            flockwait.acquire(self.fh.fileno(), timeout=LEDGER_LOCK_WAIT_S, lock_path=ledger_path() + ".lock")
        except BaseException:
            self.fh.close()
            raise
        return self

    def __exit__(self, *exc):
        self.fh.close()
        return False


def claim(account: str, fp: str, *, now: float) -> bool:
    """Claim a slot under the ledger lock: the same copy already reported / being reported within `REPORT_DEDUP_S`
    -> False; otherwise record "reporting" -> True."""
    with _LedgerLock():
        led = load_ledger()
        if plan_report(switch_on=True, local_kind=A.KIND_ACCESS_ONLY, rejected_fp=fp, record=led.get(account),
                       now=now) == PLAN_DEDUP:
            return False
        led[account] = {"fp": fp, "at": now, "outcome": "reporting"}
        _write_ledger(led)
        return True


def settle(account: str, fp: str, outcome: str, detail: str = "", *, now: Optional[float] = None) -> None:
    """Report finished: record the outcome and end time (`done_at`, start of the next dedup window) in the ledger. Never raises."""
    try:
        with _LedgerLock():
            led = load_ledger()
            row = led.get(account) if isinstance(led.get(account), dict) else {}
            if row.get("fp") != fp:
                return              # someone reported a newer copy meanwhile: do not overwrite it
            row.update(outcome=outcome, detail=(detail or "")[:300], done_at=time.time() if now is None else now)
            led[account] = row
            _write_ledger(led)
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("[codex-auth] rejection ledger not updated (%s: %s)\n" % (type(e).__name__, e))


# ───────────────────────── Verify / ask the refresher (IO) ─────────────────────────
def probe_token(home: str, *, reader: Optional[Callable] = None) -> Tuple[str, str]:
    """Zero-token check of "does the server accept this machine's token" -> `(PROBE_*, one-line reason)`. Never raises.
    Starts a `codex app-server` and reads `account/rateLimits/read` (`codexquota.read_account`; the managed profile
    has no refresh_token, so it never refreshes).
    Measured (codex-cli 0.163.0, 2026-10-26, a managed-profile token the server rejects): error after 0.4s
    "failed to fetch codex rate limits: GET .../wham/usage failed: 401 Unauthorized; ... Could not parse your
    authentication token" => hits the auth word list = `rejected`; a good token returns the quota windows (verified
    on all three accounts 2026-10-12) = `accepted`; anything else = `unknown`."""
    from model_accounts import codexquota as Q  # noqa: PLC0415
    try:
        r = (reader or Q.read_account)(home) or {}
    except Exception as e:  # noqa: BLE001
        return PROBE_UNKNOWN, ("%s: %s" % (type(e).__name__, e))[:200]
    if r.get("ok") and Q.parse_rate_limits(r.get("result")) is not None:
        return PROBE_ACCEPTED, "the server accepts this token (zero-token quota read succeeded)"
    err = str(r.get("error") or "")
    if not r.get("ok") and Q.is_auth_text(err):
        return PROBE_REJECTED, err[:200]
    return PROBE_UNKNOWN, (err or "quota read returned an unrecognized shape")[:200]


def refresher_argv(account: str, fp: str, *, reported_by: str) -> List[str]:
    """The command to run on the refresher (path relative to the host repo root; pure)."""
    return ["bin/account-token", "codex", "refresh", "--account", account, "--rejected-fp", fp,
            "--reported-by", reported_by, "--json", "--notify"]


def ask_refresher(account: str, fp: str, *, reported_by: str, machine: Optional[str] = None,
                  run: Optional[Callable] = None, fleet_run: Optional[Callable] = None,
                  timeout: float = ASK_TIMEOUT_S) -> dict:
    """-> the refresher's outcome (`parse_refresher_reply`) or `{"action": "unreachable", "detail": ...}`. Never raises.
    This machine is the refresher -> local subprocess (`run`); otherwise -> host slot `fleet_run` (dev-harness:
    fleet inventory + ssh, `brainpods.remote.run_host_cli`)."""
    from model_accounts import paths  # noqa: PLC0415
    machine = machine or T._machine()
    argv = refresher_argv(account, fp, reported_by=reported_by)
    try:
        if machine == R.REFRESHER_MACHINE:
            run = run or subprocess.run
            p = run([sys.executable, os.path.join(paths.host_root(), argv[0])] + argv[1:], capture_output=True,
                    text=True, timeout=timeout, stdin=subprocess.DEVNULL, errors="replace", cwd=paths.host_root())
            rc, out, err, via = p.returncode, p.stdout or "", p.stderr or "", "local"
        else:
            if fleet_run is None:
                from model_accounts import host  # noqa: PLC0415
                fleet_run = host.get("fleet_run")
            res = fleet_run(R.REFRESHER_MACHINE, argv, timeout=timeout) or {}
            rc, out, err, via = res.get("rc"), res.get("stdout") or "", res.get("stderr") or "", res.get("routed") or "?"
            if rc is None:
                return {"action": "unreachable", "detail": (res.get("error") or "did not run")[:300], "via": via}
    except Exception as e:  # noqa: BLE001 -- timeout / failed to start / host slot not injected: normalize to unreachable
        return {"action": "unreachable", "detail": ("%s: %s" % (type(e).__name__, e))[:300]}
    reply = parse_refresher_reply(out)
    if reply is None:
        tail = (err.strip().splitlines() or out.strip().splitlines() or [""])[-1]
        return {"action": "unreachable", "detail": ("refresher gave no outcome (rc %s, %s): %s" % (rc, via, tail))[:300], "via": via}
    reply["via"] = via
    return reply


# ───────────────────────── The report process itself ─────────────────────────
def _pull_one(account: str, home: str) -> str:
    """Pull this one account; -> error reason ("" = no error). Never raises."""
    try:
        from model_accounts import codexsync as Y, tokenstore as S  # noqa: PLC0415
        plan = Y.pull(S.cli_for(), accounts=[(account, home)])
        errs = [it.get("error") for it in plan if it.get("error")]
        return "; ".join(errs)
    except Exception as e:  # noqa: BLE001
        return "%s: %s" % (type(e).__name__, e)


def _local_alert(err: A.CodexAuthMissing, *, notify: bool, alert: Callable) -> None:
    if notify:
        alert(err)
    else:
        sys.stderr.write(err.render() + "\n")


def report(account: str, home: str, *, fp: str = "", notify: bool = True, now: Optional[float] = None,
           ask: Optional[Callable] = None, pull: Optional[Callable] = None, alert: Optional[Callable] = None,
           recover: Optional[Callable] = None, probe: Optional[Callable] = None) -> dict:
    """The report process itself (see steps 1-6 in the module docstring).
    -> `{account, action, healed?, rejected_fp?, probe?, refresher?, detail?, unreported?}`.
    Never raises; an error is itself alerted (`ACT_ERROR`, rule 8: a rejection nobody handles must not only go to a log).
    Note: this machine's previous `reject_unreported` alert (recovery key on the `codexauth.SCOPE_REJECTED` side) is
      cleared only here: the NAS holds a different copy (`pulled_newer`) / the refresher took over
      (`REFRESHER_HANDLED`) / verified that the server accepts this copy = "nobody handles this rejection" is really
      no longer true."""
    now = time.time() if now is None else now
    ask = ask or ask_refresher
    pull = pull or _pull_one
    alert = alert or A.alert
    recover = recover or A.recover
    probe = probe or probe_token
    out: Dict[str, object] = {"account": account}
    machine, claimed = "", False
    try:
        machine = T._machine()
        v = A.check(home, now=now)
        fp = fp or v.access_fp
        out["rejected_fp"] = fp
        prev = load_ledger().get(account)
        decision = plan_report(switch_on=A.switch_on(), local_kind=v.kind, rejected_fp=fp, record=prev, now=now)
        if decision != PLAN_REPORT:
            out["action"] = decision
            return out
        second = is_second_strike(prev, fp)
        if not claim(account, fp, now=now):
            out["action"] = PLAN_DEDUP
            return out
        claimed = True
        cause = ""
        perr = pull(account, home)
        after = A.check(home).access_fp
        if after and after != fp:
            out.update(action=ACT_PULLED_NEWER, healed=True)
        else:
            verdict, pdetail = (PROBE_SECOND, "") if second else probe(home)
            out["probe"] = verdict
            if verdict == PROBE_ACCEPTED:
                out.update(action=ACT_NOT_REJECTED, healed=False, detail=pdetail)
            else:
                res = ask(account, fp, reported_by=machine)
                out["refresher"] = res
                out["action"] = str(res.get("action") or "unreachable")
                if out["action"] in PULL_AFTER:
                    for _ in range(2):               # the refresher rotated: pull; pull once more if nothing arrived (bounded)
                        perr = pull(account, home)
                        after = A.check(home).access_fp
                        if after and after != fp:
                            break
                out["healed"] = bool(after and after != fp)
                if needs_local_alert(str(out["action"])):
                    cause = str(out["action"])
                    detail = str(res.get("detail") or "-")
                elif out["action"] in PULL_AFTER and not out["healed"]:
                    cause, detail = A.CAUSE_PULL_FAILED, (perr or "pull reported no error, but this machine still has the rejected copy")
        if cause:
            out["unreported"] = True
            _local_alert(unreported_alert(account, cause, detail, machine=machine), notify=notify, alert=alert)
        elif notify:
            recover([A.recover_key(machine, account, A.SCOPE_REJECTED)], machine=machine)
        if perr:
            out["pull_error"] = perr[:300]
        ref = out.get("refresher")
        settle(account, fp, str(out["action"]),
               str(ref.get("detail") or "") if isinstance(ref, dict) else str(out.get("detail") or ""))
        return out
    except Exception as e:  # noqa: BLE001 -- the report process is detached: do not raise; but an error = the refresher was never called, so alert
        detail = "%s: %s" % (type(e).__name__, e)
        out.update(action=ACT_ERROR, detail=detail, unreported=True)
        try:
            _local_alert(unreported_alert(account, ACT_ERROR, detail, machine=machine or T._machine()),
                         notify=notify, alert=alert)
        except Exception as e2:  # noqa: BLE001
            sys.stderr.write("[codex-auth] rejection report failed and the alert could not be sent either (%s: %s)\n" % (type(e2).__name__, e2))
        if claimed:                 # only settle the row we claimed (not claimed = the row belongs to someone else, do not overwrite)
            settle(account, str(out["rejected_fp"]), ACT_ERROR, detail)
        return out


# ───────────────────────── Caller entry: cheap gates + detached process ─────────────────────────
def rejected_command() -> Optional[List[str]]:
    """The command that starts the report process (the caller appends the account name). Switch off -> None (no-op)."""
    try:
        if not A.switch_on():
            return None
    except Exception:  # noqa: BLE001
        return None
    from model_accounts import paths  # noqa: PLC0415
    return [sys.executable, os.path.join(paths.host_root(), "bin", "account-token"), "codex", "rejected", "--notify",
            "--account"]


#: Double fork through a short-lived intermediate process into its own session: the caller (modelcall etc.) exiting
#: right away does not take it down, and no zombie is left in a long-lived caller. Same trick as
#: `reauth.control._spawn` (this package may not import host modules, so each keeps its own copy).
_DETACH = ("import subprocess, sys; subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL, stdout=1, stderr=2, "
           "start_new_session=True, close_fds=True)")


def append_log(line: str) -> None:
    """Append one outcome line of the report process to `log_path()` (0600; `account-token codex rejected` writes it
    itself instead of relying on its starter to redirect). Never raises."""
    try:
        os.makedirs(_state_dir(), mode=0o700, exist_ok=True)
        fd = os.open(log_path(), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:  # atomicio: ok(append-only log, never polled)
            fh.write(line.rstrip("\n") + "\n")
    except Exception:  # noqa: BLE001
        pass


def record_unstarted(account: str, fp: str, why: str, *, by: str = "python", now: Optional[float] = None) -> bool:
    """The report process failed to start -> create a record in `unstarted_dir()` (re-run on the scheduled pull tick,
    `retry_unstarted`). -> whether it was recorded. Written under a dot-prefixed temp name and then renamed
    (`atomicio`), so the taker never sees a half-written record. Never raises."""
    try:
        import uuid  # noqa: PLC0415
        from model_accounts._internal import atomicio  # noqa: PLC0415
        at = time.time() if now is None else now
        os.makedirs(_state_dir(), mode=0o700, exist_ok=True)
        os.makedirs(unstarted_dir(), mode=0o700, exist_ok=True)
        row = {"at": at, "account": account, "fp": fp or "", "why": (why or "")[:300], "by": by}
        target = os.path.join(unstarted_dir(), unstarted_name(at, os.getpid(), uuid.uuid4().hex[:12]))
        atomicio.write_text_atomic(target, json.dumps(row, ensure_ascii=False) + "\n", mode=0o600)
        return True
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("[codex-auth] could not record the unstarted rejection report either (%s: %s)\n" % (type(e).__name__, e))
        return False


def _set_aside(path: str, why: str) -> None:
    """Unreadable real record -> rename it aside (no longer taken) + report on stderr. Not deleted: kept for
    inspection (rule 8, never drop silently)."""
    try:
        os.replace(path, path + UNSTARTED_BAD_SUFFIX)
        where = path + UNSTARTED_BAD_SUFFIX
    except OSError:
        where = path
    sys.stderr.write("[codex-auth] unreadable pending rejection report record (%s), set aside and not retried: %s\n" % (why, where))


def _take_legacy(names: set, take: Dict[tuple, dict]) -> None:
    """The legacy-shape jsonl (`unstarted_path`, transitional; the caller holds the ledger lock). Warning: only a Node
    supervisor started before the code change still appends to it, and this branch keeps the old window where "a
    line appended at the moment of read-and-replace is lost" -- all new writes go to the spool, never through here."""
    try:
        with open(unstarted_path(), encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return
    keep: List[str] = []
    mine: Dict[tuple, dict] = {}
    for ln in lines:
        try:
            row = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(row, dict) or not row.get("account"):
            continue
        if row["account"] in names:
            mine[(row["account"], row.get("fp") or "")] = row
        else:
            keep.append(ln)
    from model_accounts._internal import atomicio  # noqa: PLC0415
    if keep:
        atomicio.write_text_atomic(unstarted_path(), "\n".join(keep) + "\n", mode=0o600)
    else:
        os.unlink(unstarted_path())
    take.update(mine)                # only counts as taken once the file was replaced (not replaced = left as is, taken next tick)


def _take_spool(names: set, take: Dict[tuple, dict]) -> None:
    """Records in the spool directory belonging to `names`: read in name order (= write order) -> collect into
    `take` (for the same account and copy, the later write overrides the earlier) -> **delete only the file just
    read**; other accounts' files are not touched at all. If the file is already gone on delete (a concurrent taker
    got it first) -> this record is not ours. A file newly created by a writer either did not exist yet at
    `listdir` time (taken next tick) or exists and is read completely -- there is no window for loss."""
    try:
        files = sorted(os.listdir(unstarted_dir()))
    except FileNotFoundError:
        return
    for fn in files:
        if not is_unstarted_record(fn):
            continue
        path = os.path.join(unstarted_dir(), fn)
        try:
            with open(path, encoding="utf-8") as fh:
                row = json.loads(fh.read())
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as e:
            _set_aside(path, "%s: %s" % (type(e).__name__, e))
            continue
        if not isinstance(row, dict) or not row.get("account"):
            _set_aside(path, "not a JSON object with an account")
            continue
        if row["account"] not in names:
            continue
        try:
            os.unlink(path)
        except FileNotFoundError:
            continue
        take[(row["account"], row.get("fp") or "")] = row


def take_unstarted(accounts) -> List[dict]:
    """Under the ledger lock, take the pending-retry records for `accounts` (only the newest per account and copy;
    other accounts' records are left as is). Never raises.
    First the legacy-shape jsonl (transitional), then the spool (writers do not take the lock and still lose
    nothing, see `_take_spool`)."""
    names = set(accounts)
    take: Dict[tuple, dict] = {}
    try:
        with _LedgerLock():
            _take_legacy(names, take)
            _take_spool(names, take)
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("[codex-auth] could not read the unstarted rejection report records (%s: %s)\n" % (type(e).__name__, e))
    return list(take.values())


def retry_unstarted(homes: Dict[str, str], *, notify: bool = True, report_fn: Optional[Callable] = None) -> List[dict]:
    """Re-run the reports that failed to start (called on each machine's scheduled pull tick
    `account-token codex pull --notify`; self-healing: a successful retry = the refresher takes over, the owner is not
    bothered; a retry nobody picks up = `report` alerts by itself). Each record is retried only once (deleted when
    taken). -> the outcome of each retry. Never raises."""
    out: List[dict] = []
    for row in take_unstarted(homes):
        account = row["account"]
        try:
            res = (report_fn or report)(account, homes[account], fp=str(row.get("fp") or ""), notify=notify)
        except Exception as e:  # noqa: BLE001
            res = {"account": account, "action": ACT_ERROR, "detail": "%s: %s" % (type(e).__name__, e)}
        res = dict(res, retried_unstarted=row.get("why") or "?", unstarted_by=row.get("by") or "?")
        append_log(json.dumps(dict(res, at=time.strftime("%Y-%m-%dT%H:%M:%S%z")), ensure_ascii=False, default=str))
        out.append(res)
    return out


def spawn_report(account: str, fp: str = "") -> bool:
    """Start the detached report process (it writes its outcome to `log_path()` itself; stderr goes there too; cwd =
    host repo root, never the caller's cwd -- that may be an already-deleted worktree / pod directory). -> whether it
    started; not started -> `record_unstarted` (re-run on the scheduled pull tick). Never raises."""
    cmd = rejected_command()
    if not cmd:
        return False
    argv = cmd + [account] + (["--fp", fp] if fp else [])
    try:
        from model_accounts import paths  # noqa: PLC0415
        os.makedirs(_state_dir(), mode=0o700, exist_ok=True)
        fd = os.open(log_path(), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as log:  # atomicio: ok(append-only log, never polled)
            p = subprocess.Popen([sys.executable, "-c", _DETACH] + argv, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=log, close_fds=True, cwd=paths.host_root())
            rc = p.wait(timeout=30)
        if rc == 0:
            return True
        why = "intermediate process rc %s (see %s)" % (rc, log_path())
    except Exception as e:  # noqa: BLE001
        why = "%s: %s" % (type(e).__name__, e)
    sys.stderr.write("[codex-auth] failed to start the rejection report process (%s); recorded, will retry on the scheduled pull tick\n" % why)
    record_unstarted(account, fp, why, by="python")
    return False


def on_auth_failure(account: str, home: str, *, fp: str, now: Optional[float] = None,
                    spawner: Optional[Callable] = None) -> dict:
    """The only thing a caller calls (after codex auth was rejected): if the cheap gates pass, start the detached
    report process. `fp` = fingerprint of **the copy actually used this time** (read before starting codex,
    `CodexResult.access_fp`) -- missing = no report (`PLAN_NO_FP`); never read the on-disk copy now: the scheduled
    pull may already have swapped in a good one, and reporting that = asking the refresher to force-refresh a good
    account (the one just rotated in because of a rejection gets reported again -> the refresher judges auth_failed
    and the whole account must log in again).
    -> `{"spawned": bool, "why": PLAN_*}`. Never raises, never blocks (the gates only read local files)."""
    try:
        now = time.time() if now is None else now
        v = A.check(home, now=now)
        if not fp and v.kind == A.KIND_ACCESS_ONLY and A.switch_on():
            sys.stderr.write("[codex-auth] %s auth rejected, but the caller gave no fingerprint of the copy used -- not reporting (never read the on-disk copy now)\n" % account)
            return {"spawned": False, "why": PLAN_NO_FP}
        why = plan_report(switch_on=A.switch_on(), local_kind=v.kind, rejected_fp=fp,
                          record=load_ledger().get(account), now=now)
        if why != PLAN_REPORT:
            return {"spawned": False, "why": why}
        return {"spawned": bool((spawner or spawn_report)(account, fp)), "why": why}
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("[codex-auth] failed to start reporting the auth rejection (%s: %s)\n" % (type(e).__name__, e))
        return {"spawned": False, "why": "error"}
