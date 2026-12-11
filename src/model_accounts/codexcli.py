# -*- coding: utf-8 -*-
"""accounts.codexcli -- implementation of `bin/account-token codex <verb>` (package 34; the single source of truth
for codex auth = the NAS).

Design doc: `docs/design/codex-auth-store.md` (full usage = `bin/account-token codex --help`).

Verbs (no verb ever prints a token, only fingerprints):
  status        which mode each of the three local auth.json files is in + the NAS copy (when the switch is on) +
                isolation check; read-only, rc 0
  pull          NAS -> local `<CODEX_HOME>/auth.json` (writes only the copy without a refresh_token); switch off = no-op.
                With `--notify` it also re-runs rejection reports that failed to start (`codexrejected.retry_unstarted`)
  refresh       the single refresh point (runs only on server): refreshes the NAS copy only when it is about to
                expire, then writes it back; switch off = no-op.
                `--rejected-fp <fingerprint>`: the rejected-at-runtime path -- the refresher decides itself whether
                to force-refresh this one account immediately
  rejected      codex on this machine got auth rejected (401) at runtime -> pull first; if still the rejected copy,
                ask the refresher to force-refresh immediately (`model_accounts.codexrejected`; modelcall etc. start
                it in the background, normally not run by hand)
  login <acct>  done once per account by the owner: `codex login` in a temp dir -> the full copy is written to the
                NAS -> this machine switches to the managed copy
  store-init    create the table (as harness_token); dry-run by default, only `--execute --target-ack
                <db>@<host>:<port>` creates it

Exit codes: 0 = success / read-only / no-op; 1 = ran but some account failed; 2 = usage / environment error (NAS
unreachable, not on the refresher); 3 = bad login input.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from typing import List, Optional

from model_accounts import codexauth as A
from model_accounts import token as T

#: "How long without a successful pull before a DM" -- same value as the claude side (`tokencli.PULL_STALE_S`).
_PULL_OK_KEY = "codex_pull_ok_at"


def _out(s: str = "") -> None:
    sys.stdout.write(s + "\n")


def _err(s: str) -> None:
    sys.stderr.write(s + "\n")


def _machine() -> str:
    return T._machine()


def _accounts(a) -> List[tuple]:
    from model_accounts import codexsync as Y  # noqa: PLC0415
    names = [a.account] if getattr(a, "account", None) else None
    out = Y.accounts_map(names)
    if names and not out:
        raise SystemExit("[codex-auth] account %s is not in the codex_auto account table (CODEX_AUTO_ACCOUNTS / the default three accounts)" % a.account)
    return out


def _days(left) -> str:
    return "-" if left is None else ("%.1f days" % (left / 86400.0))


# ───────────────────────── status ─────────────────────────
def cmd_status(a) -> int:
    from model_accounts import codexstore as CS, tokenstore as S  # noqa: PLC0415
    now = time.time()
    rep = {"machine": _machine(), "switch_on": A.switch_on(), "accounts": [], "store": None}
    for name, home in _accounts(a):
        v = A.check(home, now=now)
        mode = ""
        if os.path.exists(v.path):
            mode = oct(os.stat(v.path).st_mode & 0o777)
        rep["accounts"].append({"account": name, "home": home, "ok": v.ok, "kind": v.kind,
                                "access_fp": v.access_fp, "has_refresh_token": bool(v.refresh_fp),
                                "left_s": v.left_s(now), "mode": mode, "reason": v.reason})
    if rep["switch_on"]:
        try:
            cli = S.cli_for()
            iso = CS.isolation(cli)
            rep["store"] = {"rows": CS.fetch_meta(cli), "isolation": iso, "isolation_ok": S.isolation_ok(iso),
                            "target": cli.describe()}
        except S.StoreError as e:
            rep["store"] = {"error": str(e), "kind": e.kind}
    if a.json:
        _out(json.dumps(rep, ensure_ascii=False, indent=2, default=str))
        return 0
    _out("codex auth status (machine %s; fingerprints only)" % rep["machine"])
    for r in rep["accounts"]:
        mark = "✅" if r["ok"] else "❌"
        extra = "" if not r["mode"] or r["mode"] == "0o600" else "  ⚠ permissions %s (should be 0o600)" % r["mode"]
        if r["kind"] == A.KIND_LOGIN and rep["switch_on"]:
            extra += "  ⚠ local login on this machine (has a refresh_token) -- the next pull tick replaces it with the NAS-managed copy"
        _out("  %s %-11s %s%s" % (mark, r["account"], r["reason"], extra))
    if not rep["switch_on"]:
        _out("NAS-managed: switch %s is off (default off; rollout checklist in design doc §7)" % A.ENV_SWITCH)
        return 0
    st = rep["store"] or {}
    if st.get("error"):
        _out("NAS-managed: ❌ cannot query (%s)" % st["error"])
        return 0
    _out("NAS-managed (%s@%s, user %s):" % (st["target"]["db"], st["target"]["host"], st["target"]["user"]))
    for row in st["rows"]:
        local = next((x for x in rep["accounts"] if x["account"] == row["account"]), None)
        same = local and local["access_fp"] == row["access_fp"]
        exp = CS.access_exp_epoch(row)
        _out("  %-11s access %s, %s left · rev %s · %s at %s (%s) · refresh %s @ %s%s%s" % (
            row["account"], row["access_fp"], _days((exp - now) if exp else None), row.get("rev"),
            row.get("updated_by"), row.get("updated_at"), row.get("updated_on"), row.get("refresh_state"),
            row.get("refresh_at") or "-", ("  lease %s until %s" % (row.get("lease_by"), row.get("lease_until")))
            if row.get("lease_until") else "",
            "" if same else "  ⚠ local copy differs / missing -> `bin/account-token codex pull`"))
    missing = [x["account"] for x in rep["accounts"] if x["account"] not in {r["account"] for r in st["rows"]}]
    if missing:
        _out("  ⚠ missing on the NAS: %s -> on the mac run `bin/account-token codex login <account>`" % " / ".join(missing))
    _out("  isolation check (everyday roles %s locked out): %s" % ("/".join(S.EVERYDAY_ROLES),
                                                                 "✅" if st["isolation_ok"] else "❌ they can get in! fix permissions before use"))
    return 0


# ───────────────────────── pull ─────────────────────────
def cmd_pull(a) -> int:
    from model_accounts import codexsync as Y, tokencli as TC, tokenstore as S  # noqa: PLC0415
    if not A.switch_on():
        if a.verbose:
            _out("[codex-auth] NAS-managed switch %s is off -> not pulling (no-op)" % A.ENV_SWITCH)
        return 0
    accounts = _accounts(a)
    now = time.time()
    try:
        plan = Y.pull(S.cli_for(), accounts=accounts, dry_run=a.dry_run, now=now)
    except S.StoreError as e:
        _err("[codex-auth] pull: cannot query the NAS (%s)" % e)
        if a.notify and time.time() - TC._state_get(_PULL_OK_KEY) >= TC.PULL_STALE_S:
            A.alert(A.CodexAuthMissing(
                A.ALL_ACCOUNTS, "no codex credentials pulled from the NAS for over %d hours (%s); the existing local "
                "copy keeps working until it expires. Check the connection and the %s line in ~/.pgpass"
                % (TC.PULL_STALE_S // 3600, str(e)[:200], S.pg_user()),
                machine=_machine(), where="codex-auth-pull", kind="pull_unreachable"))
        return TC.store_unreachable_rc()
    if not a.dry_run:
        TC._state_set(_PULL_OK_KEY, time.time())
    rc = 0
    for it in plan:
        acct = it["account"]
        if it.get("error"):
            rc = 1
            _err("[codex-auth] %s: write failed (%s)" % (acct, it["error"]))
        elif it["action"] == Y.ACT_WRITE:
            if not a.quiet:
                _out("[codex-auth] %s: %s local %s (%s) -> NAS %s" % (
                    acct, "updated" if it["written"] else "(dry-run) would update", it.get("before_fp", it["local_fp"]) or "none",
                    it["local_kind"], it["remote_fp"]))
        elif a.verbose:
            _out("[codex-auth] %s: %s (%s)" % (acct, it["action"], it["remote_fp"] or "-"))
    machine = _machine()
    errs = pull_alerts(plan, machine=machine, now=now)
    for e in errs:
        rc = max(rc, 1)
        if a.notify:
            A.alert(e)
        else:
            _err(e.render())
    if a.notify and not a.dry_run:
        A.recover(pull_recovered(plan, errs, machine=machine), machine=machine)
        # Rejections at runtime whose report process failed to start back then (recorded by modelcall etc.; before
        # v0.6.1 also by the Node supervisor) -> re-run once on this tick (we only get here when the NAS is reachable).
        # One outcome line each goes into the rejection log; a retry nobody picks up = report alerts by itself.
        from model_accounts import codexrejected as RJ  # noqa: PLC0415
        for res in RJ.retry_unstarted(dict(accounts), notify=True):
            _err("[codex-auth] %s: re-ran the rejection report that failed to start -> %s" % (res.get("account"), res.get("action")))
    return rc


def pull_recovered(plan: List[dict], errs: List[A.CodexAuthMissing], *, machine: str) -> List[str]:
    """Recovery keys **actually verified healthy** after the pull (pure): the NAS is reachable (=> "cannot pull" is
    fixed) + accounts with no write error and no alert this time."""
    bad = {e.account for e in errs} | {it["account"] for it in plan if it.get("error")}
    keys = [A.recover_key(machine, A.ALL_ACCOUNTS, A.SCOPE_CLIENT)]
    keys += [A.recover_key(machine, it["account"], A.SCOPE_CLIENT) for it in plan if it["account"] not in bad]
    return keys


def pull_alerts(plan: List[dict], *, machine: str, now: float) -> List[A.CodexAuthMissing]:
    """Which accounts must fail loudly after the pull (pure)."""
    from model_accounts import codexsync as Y  # noqa: PLC0415
    out = []
    for it in plan:
        acct, act, left = it["account"], it["action"], it.get("local_left_s")
        if it.get("error"):
            continue
        if act == Y.ACT_MISSING_REMOTE:
            if it["local_kind"] in (A.KIND_LOGIN, A.KIND_OTHER_MODE):
                continue        # pre-migration: a local login still works; a missing NAS account is reported by the refresher
            out.append(A.CodexAuthMissing(acct, "this account is not on the NAS and there is no usable local copy either (%s)" % it["local_kind"],
                                          machine=machine, where="codex-auth-pull", kind="pull_missing",
                                          store_dead=True))
        elif act == Y.ACT_REMOTE_STALE:
            out.append(A.CodexAuthMissing(acct, "the NAS copy has expired (the refresher failed to refresh); the local copy still works and was not overwritten with the expired one",
                                          machine=machine, where="codex-auth-pull", kind="remote_stale",
                                          store_dead=True))
        elif it.get("written") or act == Y.ACT_SAME:      # the local copy is now the NAS-managed one: check how much time it has left
            if left is None or left <= A.MIN_USABLE_LEFT_S:
                out.append(A.CodexAuthMissing(acct, "the local access_token has expired and the NAS has no newer one",
                                              machine=machine, where="codex-auth-pull", kind="expired",
                                              store_dead=True))
            elif left < A.CLIENT_ALERT_LEFT_S:
                out.append(A.CodexAuthMissing(acct, "the local access_token has only %s left (the NAS side is not refreshing on schedule)" % _days(left),
                                              machine=machine, where="codex-auth-pull", kind="expiring"))
    return out


# ───────────────────────── refresh ─────────────────────────
def cmd_refresh(a) -> int:
    from model_accounts import codexrefresh as R, tokenstore as S  # noqa: PLC0415
    if getattr(a, "rejected_fp", ""):
        return _refresh_rejected(a)
    if not A.switch_on():
        if a.verbose:
            _out("[codex-auth] NAS-managed switch %s is off -> not refreshing (no-op)" % A.ENV_SWITCH)
        return 0
    machine = _machine()
    if machine != R.REFRESHER_MACHINE and not a.any_host:
        _err("[codex-auth] refresh runs only on %s (this machine: %s). Refreshing in several places = kicking each "
             "other out; add --any-host only to stand in temporarily on this machine (server is down; the NAS lease "
             "prevents collisions)" % (R.REFRESHER_MACHINE, machine))
        return 2
    names = [n for n, _ in _accounts(a)]
    try:
        results = R.refresh_all(S.cli_for(), accounts=names, machine=machine, force=a.force)
    except R.Busy as e:
        _out("[codex-auth] %s, skipping this tick" % e)
        return 0
    except S.StoreError as e:
        _err("[codex-auth] refresh: cannot query the NAS (%s)" % e)
        if a.notify:
            A.alert(A.CodexAuthMissing(A.ALL_ACCOUNTS, "the refresher cannot reach the NAS: %s" % str(e)[:200], machine=machine,
                                       where="codex-auth-refresh", kind="refresh_unreachable"))
        return 2
    rc = 0
    for r in results:
        act = r.get("action")
        if act in ("failed", "error", "missing_remote", "dead"):
            rc = 1
        if act != "fresh" or a.verbose:
            _out("[codex-auth] %-11s %s%s%s" % (r["account"], act, ("(%s)" % r["detail"][:160]) if r.get("detail") else "",
                                                "  %s left" % _days(r.get("left_s")) if "left_s" in r else ""))
    errs = R.alerts_for(results, machine=machine)
    for e in errs:
        if a.notify:
            A.alert(e)
        else:
            _err(e.render())
    if a.notify:
        A.recover(R.recovered_keys(results, machine=machine), machine=machine)
    return rc


def _refresh_rejected(a) -> int:
    """The rejected-at-runtime path: some machine's `account-token codex rejected` reports "this copy of account X
    was rejected". The refresher judges (`codexrefresh.rejected_action`) and alerts (`--notify`) by itself; `--json`
    -> stdout has exactly one JSON outcome line (the reporter uses it to decide whether to pull / alert locally,
    criteria in `codexrejected`). Never prints tokens (detail goes through `codexstore.scrub`)."""
    from model_accounts import codexrefresh as R, codexstore as CS, tokenstore as S  # noqa: PLC0415

    def emit(obj: dict, rc: int) -> int:
        obj = dict(obj)
        if obj.get("detail"):
            obj["detail"] = CS.scrub(str(obj["detail"]))[:400]
        if a.json:
            _out(json.dumps(obj, ensure_ascii=False, default=str))
        else:
            _out("[codex-auth] %-11s rejected at runtime (reported by %s) -> %s%s" % (
                obj.get("account") or a.account, a.reported_by or "-", obj.get("action"),
                ("(%s)" % obj["detail"][:160]) if obj.get("detail") else ""))
        return rc

    if not a.account:
        _err("[codex-auth] --rejected-fp must be given together with --account (which account is being reported)")
        return 2
    if not A.switch_on():
        return emit({"account": a.account, "action": "off", "detail": "the NAS-managed switch %s is off on the refresher" % A.ENV_SWITCH}, 0)
    machine = _machine()
    if machine != R.REFRESHER_MACHINE and not a.any_host:
        return emit({"account": a.account, "action": "wrong_host",
                     "detail": "refresh runs only on %s (this is %s)" % (R.REFRESHER_MACHINE, machine)}, 2)
    try:
        res = R.refresh_rejected(S.cli_for(), a.account, a.rejected_fp, machine=machine,
                                 reported_by=a.reported_by or "")
    except R.Busy as e:
        return emit({"account": a.account, "action": "busy", "detail": str(e)}, 0)
    except S.StoreError as e:
        if a.notify:
            A.alert(A.CodexAuthMissing(A.ALL_ACCOUNTS, "the refresher cannot reach the NAS: %s" % str(e)[:200], machine=machine,
                                       where="codex-auth-refresh", kind="refresh_unreachable"))
        return emit({"account": a.account, "action": "store_unreachable", "detail": str(e)}, 2)
    for e in R.rejected_alerts(res, machine=machine):
        if a.notify:
            A.alert(e)
        else:
            _err(e.render())
    if a.notify:
        A.recover(R.recovered_keys([res], machine=machine), machine=machine)
    return emit(res, 1 if res.get("action") in ("failed", "error", "missing_remote") else 0)


# ───────────────────────── rejected (rejected at runtime) ─────────────────────────
def cmd_rejected(a) -> int:
    """codex on this machine got auth rejected at runtime -> `codexrejected.report` (pull first; still the rejected
    copy -> ask the refresher to force-refresh immediately). stdout has one JSON outcome line (that is what the
    detached process's log contains). rc: 0 = handled (incl. not reportable / deduped); 1 = refresher not reached / error."""
    from model_accounts import codexrejected as RJ  # noqa: PLC0415
    home = dict(_accounts(a))[a.account]
    res = RJ.report(a.account, home, fp=a.fp or "", notify=a.notify)
    line = json.dumps(dict(res, at=time.strftime("%Y-%m-%dT%H:%M:%S%z"), machine=_machine()), ensure_ascii=False,
                      default=str)
    RJ.append_log(line)
    _out(line)
    return 1 if res.get("action") == "error" or res.get("unreported") else 0


# ───────────────────────── login ─────────────────────────
def login_argv(device_auth: bool) -> list:
    """argv of `codex login` (the owner logs in from a terminal; `codexprobe` uses it to check whether a new codex version still accepts it)."""
    from model_accounts import codexrefresh as R  # noqa: PLC0415
    argv = [R.codex_bin(), "login", "-c", 'cli_auth_credentials_store="file"']
    if device_auth:
        argv.append("--device-auth")
    return argv


def _run_codex_login(home: str, device_auth: bool) -> int:
    argv = login_argv(device_auth)
    env = {k: v for k, v in os.environ.items() if k not in ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN")}
    env["CODEX_HOME"] = home
    try:
        return subprocess.call(argv, env=env)
    except OSError as e:
        _err("[codex-auth] cannot start codex login: %s" % e)
        return 127


def cmd_login(a) -> int:
    from model_accounts import codexstore as CS, tokenstore as S  # noqa: PLC0415
    if not A.switch_on():
        _err("[codex-auth] NAS-managed switch %s is off: login writes the login to the NAS, turn the switch on first per design doc §7" % A.ENV_SWITCH)
        return 2
    accounts = dict(_accounts(a))
    acct = a.account
    try:
        cli = S.cli_for()
        rows = {r["account"]: r for r in CS.fetch_meta(cli)}       # confirm the NAS is reachable before asking the owner to log in
    except S.StoreError as e:
        _err("[codex-auth] cannot query the NAS (%s) -- not asking you to log in (a login that cannot be written back is wasted)" % e)
        return 2
    tmp = None
    if a.from_home:
        src = os.path.realpath(os.path.expanduser(a.from_home))
        live = {os.path.realpath(h) for h in accounts.values()}
        if src in live:
            _err("[codex-auth] --from-home must not point at an account directory in use (%s): codex on that machine "
                 "would still refresh with the same refresh_token -> they kick each other out. Do a fresh "
                 "`codex login` instead (without --from-home)" % src)
            return 3
        home = src
    else:
        tmp = tempfile.mkdtemp(prefix="codex-login-")
        os.chmod(tmp, 0o700)
        home = tmp
        _out("[codex-auth] logging in account %s: what follows is codex's own login flow (%s). ⚠ Log in with the "
             "ChatGPT account that belongs to account %s."
             % (acct, "device code" if a.device_auth else "browser", acct))
        rc = _run_codex_login(home, a.device_auth)
        if rc != 0:
            _err("[codex-auth] codex login exit code %d -- nothing written" % rc)
            shutil.rmtree(tmp, ignore_errors=True)
            return 3
    try:
        res = store_login(acct, home, cli=cli, rows=rows, accounts=accounts, allow_email_change=a.allow_email_change,
                          from_home=bool(a.from_home))
        if res["rc"] == 2:
            tmp = None  # do not delete: when the NAS write failed this is the only copy of the new login (store_login already printed the --from-home follow-up command)
        return res["rc"]
    finally:
        if tmp:         # delete the temp dir even if cleanup raises (it was try/finally before store_login was split out; review 2026-10-19)
            shutil.rmtree(tmp, ignore_errors=True)


def store_login(acct: str, home: str, *, cli, rows: dict, accounts: dict, allow_email_change: bool = False,
                from_home: bool = False) -> dict:
    """A fresh login (`home/auth.json`, with refresh_token) -> verify identity -> write the full copy to the NAS ->
    switch the local account directory to the managed mode.

    Shared by `cmd_login` (the owner logs in from a terminal) and `reauth` (phone re-authorization); do not keep two copies.
    -> `{"rc": 0|2|3, "email", "row", "error"}`: 0 written; 3 bad input (no ChatGPT login / email differs from the
    NAS one / differs from what `model_accounts.identity` prescribes) -- nothing written; 2 NAS write failed (the
    login result stays in `home`, the caller must not delete it). Never prints any token."""
    from model_accounts import codexstore as CS, codexsync as Y, identity as ID, tokenstore as S  # noqa: PLC0415
    doc = None
    try:
        with open(A.auth_path(home), encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        pass
    fields = A.bundle_fields(doc)
    if not fields:
        msg = "%s has no ChatGPT login with a refresh_token (was an API key / keyring used?) -- nothing written" % home
        _err("[codex-auth] " + msg)
        return {"rc": 3, "email": "", "row": {}, "error": msg}
    email = A.jwt_email(fields["id_token"])
    old = rows.get(acct) or {}
    ok, why = ID.verdict("codex", acct, email)
    if ok is False:
        # not even `--allow-email-change` lets this through: to change the prescribed account, edit model_accounts/identity.py first (after an explicit decision)
        msg = "%s -- nothing written (wrong account: log in again with the right one; to really change the prescribed account, edit model_accounts/identity.py first)" % why
        _err("[codex-auth] " + msg)
        return {"rc": 3, "email": email, "row": {}, "error": msg}
    changed = bool(old.get("email") and email and old["email"].strip().lower() != email.strip().lower())
    # The new email is the prescribed one (ok is True) = correcting a wrong login stored on the NAS (phone
    # re-authorization must be able to fix "the NAS holds a login with another email", otherwise it can never be
    # fixed and pushes every day; review 2026-10-19); only when the prescribed email is unknown is
    # --allow-email-change still required.
    if changed and ok is not True and not allow_email_change:
        msg = ("the email of this login (%s) differs from the one stored on the NAS for account %s (%s) -- nothing "
               "written. To really change it: add --allow-email-change" % (email, acct, old["email"]))
        _err("[codex-auth] " + msg)
        return {"rc": 3, "email": email, "row": {}, "error": msg}
    try:
        row = CS.put_login(cli, acct, fields, machine=_machine())
    except S.StoreError as e:
        msg = ("NAS write failed (%s). The login result stays in %s (700); once the NAS is reachable: "
               "`bin/account-token codex login %s --from-home %s`" % (e, home, acct, home))
        _err("[codex-auth] " + msg)
        return {"rc": 2, "email": email, "row": {}, "error": msg}
    _out("[codex-auth] written to the NAS: %s (%s) access %s rev %s; every machine gets it on the next pull tick (or now via `bin/account-token codex pull`)"
         % (acct, email or "-", row.get("access_fp"), row.get("rev")))
    proj = A.client_projection(id_token=fields["id_token"], access_token=fields["access_token"],
                               account_id=fields["account_id"], last_refresh=fields["last_refresh"])
    if acct in accounts:
        Y.write_auth_file(accounts[acct], proj)
        _out("[codex-auth] local %s switched to the NAS-managed copy (no refresh_token)" % accounts[acct])
    if from_home:
        # from now on the uploaded refresh_token may only be used by the NAS / refresher: strip it from the source dir
        # so nobody ever starts codex with it and refreshes -> kicking each other out
        Y.write_auth_file(home, proj)
    return {"rc": 0, "email": email, "row": row, "error": ""}


# ───────────────────────── store-init ─────────────────────────
def cmd_store_init(a) -> int:
    from model_accounts import codexstore as CS, tokenstore as S  # noqa: PLC0415
    cli = S.cli_for()
    t = cli.describe()
    label = "%s@%s:%s" % (t["db"], t["host"], t["port"])
    stmts = CS.init_sql()
    if not a.execute:
        _out("-- (dry-run) target %s, user %s; to really create: --execute --target-ack %s" % (label, t["user"], label))
        _out("\n".join(stmts))
        return 0
    if a.target_ack != label:
        _err("[codex-auth] --target-ack must equal %s verbatim (got %r)" % (label, a.target_ack))
        return 2
    try:
        cli.run_script(stmts)
        iso = CS.isolation(cli)
    except S.StoreError as e:
        _err("[codex-auth] table creation failed: %s" % e)
        return 2
    except Exception as e:  # noqa: BLE001
        from model_accounts import codexstore as _CS  # noqa: PLC0415
        _err("[codex-auth] table creation failed: %s" % _CS.scrub(str(e)))
        return 2
    _out("[codex-auth] table %s ready; isolation check: %s" % (CS.TABLE, "✅" if S.isolation_ok(iso) else "❌ everyday roles can get in!"))
    return 0 if S.isolation_ok(iso) else 1


# ───────────────────────── Entry point used by codexauto ─────────────────────────
def ensure_local(accounts: List[tuple], *, now: Optional[float] = None, notify: bool = True,
                 where: str = "codex_auto") -> None:
    """Before starting codex: with the switch on, pull missing / broken / nearly expired accounts on demand; accounts
    still unusable after the pull fail loudly. Never raises."""
    try:
        from model_accounts import codexsync as Y, tokenstore as S  # noqa: PLC0415
        if not A.switch_on():
            return
        now = time.time() if now is None else now
        verdicts = {n: A.check(h, now=now) for n, h in accounts}
        stale = [(n, h) for n, h in accounts if A.needs_on_demand_pull(verdicts[n], now=now)]
        if stale:
            try:
                Y.pull(S.cli_for(), accounts=stale, now=now)
            except Exception as e:  # noqa: BLE001
                _err("[codex-auth] on-demand pull failed (%s); using what is on this machine" % e)
        good = []
        for n, h in accounts:
            v = A.check(h, now=now)
            if not v.ok:
                err = A.CodexAuthMissing(n, v.reason, where=where, kind=v.kind)
                if notify:
                    A.alert(err)
                else:
                    _err(err.render())
            else:
                good.append(n)
        if notify and good:
            m = _machine()
            A.recover([A.recover_key(m, n, A.SCOPE_CLIENT) for n in good], machine=m)
    except Exception as e:  # noqa: BLE001
        _err("[codex-auth] credential check before starting codex failed (%s: %s); using what is on this machine" % (type(e).__name__, e))


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="account-token codex",
                                 description="ChatGPT login for the three codex accounts: NAS as single source of truth + "
                                             "single refresh point + per-machine pull (package 34). Design doc "
                                             "docs/design/codex-auth-store.md. Never prints tokens, only fingerprints.")
    sub = ap.add_subparsers(dest="verb", required=True)
    p = sub.add_parser("status", help="read-only: local accounts + the NAS copy + isolation check")
    p.add_argument("--account")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("pull", help="NAS -> local (writes only the copy without refresh_token; no-op with the switch off)")
    p.add_argument("--account")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--notify", action="store_true", help="push Bark on a missing account / near expiry / no successful pull for a day (falls back to Lark DM; "
                   "throttled), push a recovery once fixed; also re-run rejection reports that failed to start")
    p.add_argument("--verbose", action="store_true")
    p.add_argument("--quiet", action="store_true", help="print nothing even when writing (for background on-demand pulls)")
    p = sub.add_parser("refresh", help="single refresh point (server only): refresh only near expiry, then write back to the NAS")
    p.add_argument("--account")
    p.add_argument("--force", action="store_true", help="refresh once regardless of time left (for rollout acceptance)")
    p.add_argument("--notify", action="store_true", help="push Bark when refresh is invalid / keeps failing (falls back to Lark DM), push a recovery once fixed")
    p.add_argument("--any-host", action="store_true", help="run even when not on server (temporary stand-in while server is down; the lease prevents collisions)")
    p.add_argument("--verbose", action="store_true")
    p.add_argument("--rejected-fp", default="",
                   help="rejected at runtime: fingerprint of the access_token codex rejected for this account; the refresher decides whether to force-refresh immediately (needs --account)")
    p.add_argument("--reported-by", default="", help="with --rejected-fp: which machine reported it (only used in alert text)")
    p.add_argument("--json", action="store_true", help="with --rejected-fp: stdout prints exactly one JSON outcome line (read by the reporter)")
    p = sub.add_parser("rejected", help="codex on this machine got auth rejected (401) at runtime -> pull first; if still the rejected copy, ask the refresher to force-refresh immediately (normally started in the background by modelcall etc.)")
    p.add_argument("--account", required=True)
    p.add_argument("--fp", default="", help="fingerprint of the rejected access_token (default = the current local copy; automatic runs always pass the copy used when codex started)")
    p.add_argument("--notify", action="store_true",
                   help="push Bark when nobody takes over (refresher unreachable etc.) / the refresher rotated but this machine cannot pull / the report itself fails (falls back to Lark DM; throttled)")
    p = sub.add_parser("login", help="done once per account by the owner: codex login -> write to the NAS -> switch this machine to the managed copy")
    p.add_argument("account")
    p.add_argument("--device-auth", action="store_true", help="device-code login (for machines without a browser)")
    p.add_argument("--from-home", default="", help="do not log in; upload the login from this CODEX_HOME instead (must not be an account directory in use)")
    p.add_argument("--allow-email-change", action="store_true",
                   help="write even if this login's email differs from the one on the NAS (does not override the email prescribed by model_accounts/identity.py: a wrong account is still rejected)")
    p = sub.add_parser("store-init", help="create the table (dry-run by default)")
    p.add_argument("--execute", action="store_true")
    p.add_argument("--target-ack", default="")
    return ap


_VERBS = {"status": cmd_status, "pull": cmd_pull, "refresh": cmd_refresh, "rejected": cmd_rejected,
          "login": cmd_login, "store-init": cmd_store_init}


def main(argv=None) -> int:
    a = build_parser().parse_args(argv)
    return _VERBS[a.verb](a)
