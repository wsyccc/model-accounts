# -*- coding: utf-8 -*-
"""accounts.tokencli -- implementation of `bin/account-token` (claude auth unification, phase 1).

Spec: `docs/design/claude-auth-token.md` (full usage = `bin/account-token --help`).

Verbs (no verb ever prints the token itself, only its fingerprint):
  status        local token files per account + NAS store (when the switch is on) + isolation check + fallback valve; read-only, rc 0
  pull          pull from the NAS into local `~/.<account>/.oauth-token` (switch off = no-op, rc 0); `--notify` pushes Bark when pulling has failed too long / an account is missing on the NAS / the local copy is not uploaded
                (falls back to a Lark DM if the push fails), and pushes recovery when fixed (`accounts.authalert`)
  push <acct>   upload the local copy to the NAS (rollout migration / local copy not uploaded); health check first (`--no-check` skips it), dry-run by default, writes only with `--execute`
  put <acct>    paste a token (no echo; `--stdin` reads from a pipe) -> health check -> write locally -> write back to the NAS when the switch is on
  mint <acct>   run `claude setup-token` interactively (browser authorization) -> same as put
  check         daily health check: switch on -> checks every account on the NAS, off -> checks local files; invalid / unrecognized / NAS store unreachable -> push Bark (falls back to DM), push recovery when fixed (`--notify`)
  store-init    create the table (as harness_token); dry-run prints SQL by default, creates only with `--execute --target-ack <db>@<host>:<port>`
  codex ...     the group for the three codex accounts (package 34; implemented in `accounts.codexcli`, spec docs/design/codex-auth-store.md)

Exit codes: 0 = success / read-only report; 1 = ran but some account failed (health check found invalid ones, pull could not write some); 2 = usage / environment error
(NAS unreachable, missing --target-ack); 3 = this account has no usable token (bad input to put / push).
Exception: `pull` on a **roaming machine** (`nassync.config.ROAMING_MACHINES`, the MacBook taken out of the house) that cannot reach the NAS -> rc 0 (stderr still says so;
`store_unreachable_rc`) -- that is normal by design and must not be judged DRIFT and DMed by `deploy-check cron`.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from typing import List, Optional

from model_accounts import token as T

#: "How long pulling can fail before a DM": one day (pull runs every 30 minutes; occasional unreachability stays quiet, only a full day without a successful pull is reported).
PULL_STALE_S = 24 * 3600
_PULL_OK_KEY = "pull_ok_at"


def _out(s: str = "") -> None:
    sys.stdout.write(s + "\n")


def _err(s: str) -> None:
    sys.stderr.write(s + "\n")


def _order(a) -> List[str]:
    from model_accounts import balance as B  # noqa: PLC0415
    if getattr(a, "account", None):
        return [a.account]
    return B.env_order()


def _machine() -> str:
    return T._machine()


# ───────────────────────── State ledger (reuses accounts.token's alert ledger; read-modify-write under flock, accounts.authalert) ─────────────────────────
def _state_get(key: str) -> float:
    st = T._load_state(T._alert_state_path())
    try:
        return float(st.get(key) or 0)
    except (TypeError, ValueError):
        return 0.0


def _state_set(key: str, value) -> None:
    from model_accounts import authalert as AA  # noqa: PLC0415

    def _set(st):
        st[key] = value
    AA.update_state(_set)


def _token_lock():
    """Write lock for local token files (pull vs put / mint / push are mutually exclusive, nit #21)."""
    from model_accounts import authalert as AA  # noqa: PLC0415
    return AA._locked(os.path.join(os.path.dirname(T._alert_state_path()), "claude-token-write"))


def _key(*parts) -> str:
    return "claude|" + "|".join(str(p) for p in parts)


# ───────────────────────── verbs ─────────────────────────
def cmd_status(a) -> int:
    from model_accounts import tokenstore as S  # noqa: PLC0415
    order = _order(a)
    rep = {"machine": _machine(), "fallback_valve_on": T.fallback_on(), "store_switch_on": S.switch_on(),
           "accounts": [], "store": None}
    for acct in order:
        v = T.check(account=acct)
        mode = ""
        if v.path and os.path.exists(v.path):
            mode = oct(os.stat(v.path).st_mode & 0o777)
        rep["accounts"].append({"account": acct, "ok": v.ok, "kind": v.kind, "fingerprint": v.fp,
                                "path": v.path, "mode": mode, "reason": v.reason})
    if rep["store_switch_on"]:
        try:
            cli = S.cli_for()
            rows = S.fetch(cli)
            iso = S.isolation(cli)
            rep["store"] = {"rows": rows, "isolation": iso, "isolation_ok": S.isolation_ok(iso),
                            "target": cli.describe()}
        except S.StoreError as e:
            rep["store"] = {"error": str(e), "kind": e.kind}
    if a.json:
        _out(json.dumps(rep, ensure_ascii=False, indent=2, default=str))
        return 0
    _out("claude setup-token status (machine %s; fingerprints only, never tokens)" % rep["machine"])
    if rep["fallback_valve_on"]:
        _out("⚠ fallback valve %s=on: automation **falls back to login** when the token is missing (only for rollback during rollout; turn it off afterwards)" % T.ENV_FALLBACK)
    for r in rep["accounts"]:
        mark = "✅" if r["ok"] else "❌"
        extra = "" if not r["mode"] or r["mode"] == "0o600" else "  ⚠ file mode %s (should be 0o600)" % r["mode"]
        _out("  %s %-10s %s%s" % (mark, r["account"], r["reason"], extra))
    if not rep["store_switch_on"]:
        _out("NAS central store: switch %s is off (default off; rollout checklist in spec §7)" % S.ENV_SWITCH)
    elif rep["store"] and rep["store"].get("error"):
        _out("NAS central store: ❌ cannot query (%s)" % rep["store"]["error"])
    else:
        st = rep["store"]
        _out("NAS central store (%s@%s, user %s):" % (st["target"]["db"], st["target"]["host"], st["target"]["user"]))
        for row in st["rows"]:
            local = next((x for x in rep["accounts"] if x["account"] == row["account"]), None)
            same = local and local["fingerprint"] == row["fingerprint"]
            _out("  %-10s fingerprint %s (minted on %s at %s, rev %s) check %s @ %s%s" % (
                row["account"], row["fingerprint"], row.get("minted_on"), row.get("minted_at"), row.get("rev"),
                row.get("check_state"), row.get("checked_at") or "-",
                "" if same else "  ⚠ local fingerprint differs / missing -> `bin/account-token pull`"))
        _out("  isolation check (everyday roles %s cannot get in): %s" % (
            "/".join(S.EVERYDAY_ROLES), "✅" if st["isolation_ok"] else "❌ they can get in! fix permissions before use"))
    return 0


def store_unreachable_rc() -> int:
    """Exit code for `pull` when the NAS store is unreachable (shared by the claude / codex pulls).

    pm2 records it as the exit_code of `claude-token-pull` / `codex-auth-pull`, and `deploy-check cron` treats non-zero as DRIFT and DMs =>
    the roaming machine (the MacBook the owner takes out) would be reported every tick while away. The rule comes from host slot `unreachable_is_failure` (dev-harness implementation =
    `nassync.streak.unreachable_counts_as_failure`): roaming machine -> 0 (stderr still says so; a DM is still sent after `PULL_STALE_S` without a successful pull); always-on machines -> 2."""
    from model_accounts import host as _host  # noqa: PLC0415  -- this package never imports host modules; the predicate comes via a host slot
    try:
        counts = bool(_host.get("unreachable_is_failure")())
    except Exception:  # noqa: BLE001  -- host did not inject / predicate broken: be strict = pre-change behavior (rc 2)
        counts = True
    return 2 if counts else 0


def cmd_pull(a) -> int:
    from model_accounts import authalert as AA, tokenstore as S, tokensync as Y  # noqa: PLC0415
    if not S.switch_on():
        if a.verbose:
            _out("[account-token] NAS central store switch %s is off -> not pulling (no-op)" % S.ENV_SWITCH)
        return 0
    order = _order(a)
    machine = _machine()
    try:
        with _token_lock():
            plan = Y.pull(S.cli_for(), order=order, dry_run=a.dry_run)
    except S.StoreError as e:
        _err("[account-token] pull: NAS store unreachable (%s)" % e)
        if a.notify:
            last = _state_get(_PULL_OK_KEY)
            if time.time() - last >= PULL_STALE_S:
                AA.notify(_key(machine, STORE_KEY, "pull", "unreachable"),
                          "Claude token cannot be pulled · %s · NAS store unreachable" % machine,
                          "🔑 %s has not been able to pull claude setup-tokens from the NAS for over %d hours: %s\n"
                          "- The existing local tokens still work; only new tokens replaced on the NAS cannot be pulled.\n"
                          "- Self-check (look at the connection and whether ~/.pgpass has a line for %s): %s"
                          % (machine, PULL_STALE_S // 3600, str(e)[:200], S.pg_user(),
                             AA.paste_line("bin/account-token status", on=machine)),
                          open_keys={_key(machine, STORE_KEY, "pull"): "claude pull: %s can reach the NAS again" % machine})
        return store_unreachable_rc()
    _state_set(_PULL_OK_KEY, time.time())
    rc = 0
    missing_both, unpushed = [], []
    for it in plan:
        if it.get("error"):
            rc = 1
            _err("[account-token] %s: cannot write (%s)" % (it["account"], it["error"]))
        elif it["action"] == Y.ACT_WRITE:
            _out("[account-token] %s: %s local %s -> NAS %s" % (
                it["account"], "updated" if it["written"] else "(dry-run) would update", it["local_fp"] or "none", it["remote_fp"]))
        elif it["action"] == Y.ACT_LOCAL_NEWER:
            rc = 1
            unpushed.append(it)
            _err("[account-token] %s: not overwriting (the local copy was put / mint'd only locally and not yet uploaded to the NAS; local %s / NAS %s) -> "
                 "`bin/account-token push %s --execute` (health check first; refuses to write if it fails)" % (
                     it["account"], it["local_fp"], it["remote_fp"], it["account"]))
        elif it["action"] == Y.ACT_REMOTE_DEAD:
            _err("[account-token] %s: not overwriting (the NAS copy has been judged invalid by the health check; local %s / NAS %s) -- the daily check will report the NAS copy; "
                 "once you confirm the local copy works, `bin/account-token push %s --execute`" % (
                     it["account"], it["local_fp"], it["remote_fp"], it["account"]))
        elif it["action"] == Y.ACT_MISSING_REMOTE:
            if not it["local_fp"]:
                missing_both.append(it["account"])
            elif a.verbose:
                _out("[account-token] %s: not on the NAS, present locally (fingerprint %s) -> during rollout migration `bin/account-token push %s --execute`"
                     % (it["account"], it["local_fp"], it["account"]))
        elif a.verbose:
            _out("[account-token] %s: in sync (%s)" % (it["account"], it["remote_fp"]))
    if missing_both:
        rc = 1
        md = ("🔑 on %s, account(s) %s have no setup-token either locally or on the NAS -- automation cannot use them (never falls back to login).\n"
              "- Fix (needs browser authorization; written back to the NAS after minting, every machine pulls it on its next tick):\n%s"
              % (machine, " / ".join(missing_both),
                 "\n".join(AA.paste_line("bin/account-token mint %s" % x, on="mac") for x in missing_both)))
        _err(md)
        if a.notify:
            from model_accounts import credguide as CG  # noqa: PLC0415
            AA.notify(_key(machine, ",".join(missing_both), "pull_missing"),
                      "Claude token missing · %s · %s" % (machine, " / ".join(missing_both)), md,
                      open_keys={T.recover_key(machine, x): "claude account %s: a usable setup-token is available on %s again" % (x, machine)
                                 for x in missing_both},
                      guide=CG.claude_guide(missing_both, machine=machine, state="no token for this account either locally or on the NAS"))
    if unpushed and a.notify:
        for it in unpushed:
            acct = it["account"]
            AA.notify(_key(machine, acct, "local_newer", "unpushed"),
                      "Claude token not uploaded to the NAS · %s · %s" % (machine, acct),
                      "🔑 the setup-token of account %s on %s (fingerprint %s) was put / mint'd on this machine and has not been written to the NAS yet (NAS fingerprint %s); "
                      "other machines cannot pull it, and this machine's scheduled pull will not overwrite it with the NAS copy either.\n"
                      "- Fix (health-checks this copy first and refuses to write if it fails -- which means the local copy is bad; regenerate it with mint instead):\n%s\n%s"
                      % (acct, machine, it["local_fp"], it["remote_fp"],
                         AA.paste_line("bin/account-token push %s --execute" % acct, on=machine),
                         AA.paste_line("bin/account-token mint %s" % acct, on="mac")),
                      open_keys={_key(machine, acct, "local_newer"): "claude account %s: the copy on %s now matches the NAS" % (acct, machine)})
    if a.notify and not a.dry_run:
        AA.recover(pull_recovered(plan, machine=machine, ready=lambda x: T.check(account=x).ok),
                   title="Claude token recovered · %s" % machine, machine=machine)
    return rc


def pull_recovered(plan, *, machine: str, ready) -> list:
    """Recovery keys **actually verified as fixed** after a pull (`ready(account)->bool` = a usable local token exists now). NAS reachable => "cannot pull" is fixed."""
    from model_accounts import tokensync as Y  # noqa: PLC0415
    keys = [_key(machine, STORE_KEY, "pull")]
    for it in plan:
        if it.get("error"):
            continue
        if it["action"] in (Y.ACT_SAME, Y.ACT_WRITE):
            keys.append(_key(machine, it["account"], "local_newer"))
        if ready(it["account"]):
            keys.append(T.recover_key(machine, it["account"]))
    return keys


def _read_token_input(a) -> str:
    if getattr(a, "stdin", False):
        return sys.stdin.read().strip()
    import getpass  # noqa: PLC0415
    return getpass.getpass("Paste the setup-token here (no echo), then press Enter: ").strip()


def _accept(acct: str, token: str, *, check: bool, push: bool, health=None) -> int:
    """Second half shared by put / mint: health check -> write locally -> (switch on) write back to the NAS."""
    from model_accounts import tokenhealth as H, tokenstore as S, tokensync as Y  # noqa: PLC0415
    if not T.shape_ok(token):
        _err("[account-token] this does not look like a token (empty / inner whitespace) -- nothing written")
        return 3
    fp = T.fingerprint(token)
    if check:
        res = (health or H.probe_token)(token)
        _out("[account-token] health check: %s (%s)" % (res["state"], res["detail"][-120:]))
        if res["state"] not in (H.ST_OK, H.ST_QUOTA):
            _err("[account-token] health check failed (%s) -- nothing written; make sure you pasted the right thing and retry, or skip the check with `--no-check`" % res["state"])
            return 3
    path = T.token_path(T.config_dir_of(acct))
    base_rev = None
    if S.switch_on():
        # Which revision the NAS row is at write time: if another machine updates the NAS later (rev grows) -> pull lets the NAS win; cannot query = unknown -> conservatively keep the local copy + alert
        try:
            base_rev = next((r.get("rev") for r in S.fetch(S.cli_for()) if r.get("account") == acct), 0)
        except Exception:  # noqa: BLE001 -- failing to query only affects the provenance predicate (conservative); never blocks the local write
            base_rev = None
    with _token_lock():
        Y.write_token_file(path, token)
        # First record "written locally, not yet uploaded"; change it to store only after the NAS write-back succeeds (do not reverse -- being killed midway would let pull overwrite the new with the old)
        Y.write_origin(path, fp=fp, source=Y.SRC_LOCAL, rev=base_rev)
        _out("[account-token] written locally %s (fingerprint %s, mode 600)" % (path, fp))
        if push and S.switch_on():
            try:
                row = S.put(S.cli_for(), acct, token, machine=_machine())
                Y.write_origin(path, fp=fp, source=Y.SRC_STORE, rev=row.get("rev"))
                _out("[account-token] written back to the NAS (rev %s); every machine pulls it on its next tick" % row.get("rev"))
            except S.StoreError as e:
                _err("[account-token] writing back to the NAS failed (%s) -- local copy updated; once the NAS is reachable run `bin/account-token push %s --execute`"
                     % (e, acct))
                return 1
        elif push:
            _out("[account-token] NAS central store switch is off -> wrote locally only (other machines must be configured separately, or push after turning the switch on)")
    return 0


def cmd_put(a) -> int:
    tok = _read_token_input(a)
    return _accept(a.account, tok, check=not a.no_check, push=not a.no_push)


def cmd_mint(a) -> int:
    acct = a.account
    cfg = T.config_dir_of(acct)
    os.makedirs(cfg, mode=0o700, exist_ok=True)
    from model_accounts import childenv  # noqa: PLC0415 -- the single strip predicate (podspawn uses it too)
    env = {k: v for k, v in os.environ.items() if not childenv.should_strip(k)}
    env["CLAUDE_CONFIG_DIR"] = cfg
    _out("[account-token] generating a setup-token for account %s: what follows is claude's own interaction (browser authorization; on machines without a browser, paste the auth code back as prompted)."
         % acct)
    _out("               At the end it **prints the token in the terminal** -- copy it and paste it back here (no echo). Note: authorize with the account that belongs to %s." % acct)
    try:
        rc = subprocess.call(["claude", "setup-token"], env=env)
    except OSError as e:
        _err("[account-token] could not start claude setup-token: %s" % e)
        return 2
    if rc != 0:
        _err("[account-token] claude setup-token exit code %d (if the token was already printed, paste it anyway)" % rc)
    tok = _read_token_input(a)
    return _accept(acct, tok, check=not a.no_check, push=not a.no_push)


def cmd_push(a, *, health=None) -> int:
    """Local copy -> NAS. Health check first (when following pull's "local copy not uploaded" hint, do not overwrite the good NAS copy with an old / dead local token);
    only `--no-check` skips it."""
    from model_accounts import tokenhealth as H, tokenstore as S, tokensync as Y  # noqa: PLC0415
    v = T.check(account=a.account)
    if not v.ok:
        _err("[account-token] local account %s has no usable token: %s" % (a.account, v.reason))
        return 3
    if not getattr(a, "no_check", False):
        res = (health or H.probe_token)(v.token)
        _out("[account-token] health check: %s (%s)" % (res["state"], (res.get("detail") or "")[-120:]))
        if res["state"] not in (H.ST_OK, H.ST_QUOTA):
            _err("[account-token] local copy of account %s failed the health check (%s) -- not writing to the NAS; this copy is bad, regenerate it with `bin/account-token mint %s`"
                 % (a.account, res["state"], a.account))
            return 3
    if not a.execute:
        _out("[account-token] (dry-run) would write the local token of %s (fingerprint %s) to NAS %s; add --execute to write"
             % (a.account, v.fp, S.TABLE))
        return 0
    try:
        with _token_lock():
            row = S.put(S.cli_for(), a.account, v.token, machine=_machine())
            Y.write_origin(v.path, fp=v.fp, source=Y.SRC_STORE, rev=row.get("rev"))
    except S.StoreError as e:
        _err("[account-token] writing to the NAS failed: %s" % e)
        return 2
    _out("[account-token] written to the NAS: %s fingerprint %s rev %s" % (a.account, row.get("fingerprint"), row.get("rev")))
    return 0


def run_check(a, *, health=None, send=None, bark=None) -> int:
    """Health check body (`health(token)->{state,detail,rc}`, `send(text)` (Lark fallback), `bark(title, body, group=)` are injectable)."""
    from model_accounts import tokenhealth as H, tokenstore as S  # noqa: PLC0415
    order = _order(a)
    machine = _machine()
    items = []          # {account, fingerprint, token?, source}
    store_err = None
    cli = None
    if S.switch_on():
        try:
            cli = S.cli_for()
            rows = {r["account"]: r for r in S.fetch(cli, with_token=True)}
        except S.StoreError as e:
            store_err, rows = e, {}
        for acct in order:
            r = rows.get(acct)
            if r:
                items.append({"account": acct, "fingerprint": r.get("fingerprint"), "token": r.get("token") or "",
                              "source": "NAS"})
            elif store_err is None:
                items.append({"account": acct, "fingerprint": "", "token": "", "source": "NAS"})
    else:
        for acct in order:
            v = T.check(account=acct)
            items.append({"account": acct, "fingerprint": v.fp, "token": v.token, "source": "local file"})
    probe = health or H.probe_token
    bad = []
    for it in items:
        if not it["token"]:
            it.update(state=H.ST_AUTH, detail="no token (this account is missing from %s)" % it["source"])
        else:
            res = probe(it["token"])
            it.update(state=res["state"], detail=res["detail"])
            if cli is not None and it["source"] == "NAS":
                try:
                    S.record_check(cli, it["account"], it["fingerprint"], it["state"], it["detail"], machine=machine)
                except S.StoreError as e:
                    _err("[account-token] could not write the health check result back to the NAS (%s)" % e)
        _out("[account-token] %-10s (%s, fingerprint %s): %s" % (it["account"], it["source"], it["fingerprint"] or "-",
                                                      it["state"]))
        if it["state"] in H.DM_STATES:
            bad.append({k: v for k, v in it.items() if k != "token"})
    rc = 0
    msgs = []
    problems = {}       # judged problematic this time: account -> state; NAS store unreachable -> STORE_KEY
    if store_err is not None:
        rc = 2
        problems[STORE_KEY] = "unreachable"
        msgs.append("🔑 claude setup-token daily health check (ran on %s): NAS store unreachable (%s) -- the tokens on the NAS were not checked this time.\n%s"
                    % (machine, str(store_err)[:200], _run_line("bin/account-token status", on=None)))
    if bad:
        rc = max(rc, 1)
        msgs.append(H.dm_text(bad, machine=machine))
        for b in bad:
            problems[b["account"]] = b["state"]
    if T.fallback_on():
        msgs.append("⚠ fallback valve %s=on on %s (automation falls back to login when the token is missing) -- remember to turn it off after the rollout rollback" % (T.ENV_FALLBACK, machine))
    for m in msgs:
        _err(m)
    if not a.notify:
        return rc
    checked = {it["account"] for it in items}
    if store_err is None:
        checked.add(STORE_KEY)
    prev_open = _open_get()
    prev_fp = _open_fp_get()
    still_open, recovered = check_transitions(prev_open, problems, checked)
    now_fp = {it["account"]: it.get("fingerprint") or "" for it in items}
    # Recovery split by source (decided 2026-10-15): push a confirmation only if the token was replaced (fingerprint changed = the owner mint / put it);
    # everything else (quota back / NAS reachable again / the same token working again) only goes into the daily digest, falling back to a push if that fails.
    manual, auto = split_check_recovered(recovered, prev_fp, now_fp)
    pushed_auto = []
    if auto and not _AA().record_recovered_digest(recovered_text(auto, prev_open, machine=machine, manual=False)):
        pushed_auto = auto                       # digest not recorded -> merged into the push (notifytier rule 2)
    push_rec = manual + pushed_auto
    if msgs or push_rec:
        # "some account broke" and "some account recovered" in the same check are pushed as one message (never two)
        parts = list(msgs)
        # invalid / missing accounts: also start a phone re-authorization session and merge its URL into the same message (only started on the host's re-auth machine, empty elsewhere)
        for b in bad:
            if b["state"] == H.ST_AUTH:
                blk = _AA().reauth_block("claude", b["account"], (b.get("detail") or "")[-160:], machine)
                if blk:
                    parts.append(blk)
        if manual:
            parts.append(recovered_text(manual, prev_open, machine=machine, manual=True))
        if pushed_auto:
            parts.append(recovered_text(pushed_auto, prev_open, machine=machine, manual=False))
        title = (alert_title(problems, machine=machine) if msgs
                 else "Claude automation token recovered · %s · %s" % (machine, " / ".join(_label(k) for k in push_rec)))
        # accounts the owner must renew -> a separate Lark step-by-step guide (accounts that merely ran out of quota are not in bad; they heal themselves)
        guide = _guide_for(bad, machine) if bad else ""
        if not _notify_owner(title, "\n\n".join(parts), send=send, bark=bark, guide=guide):
            rc = max(rc, 2) if msgs else rc
            # recovery not reported -> keep it in "not recovered", report at the next check (never swallow it)
            still_open.update({k: prev_open[k] for k in push_rec})
    _open_set(still_open)
    # Record "the fingerprint at first failure" for accounts not yet recovered (keep the old one if already recorded): only a later fingerprint change counts as the owner replacing the token manually
    _open_fp_set({k: prev_fp[k] if k in prev_fp else now_fp.get(k, "") for k in still_open})
    return rc


# ───────────────────────── Health-check alerts: Bark first, Lark DM fallback (package 35) ─────────────────────────
#: The key for "NAS store unreachable" in the "not recovered" ledger (account names never start with _).
STORE_KEY = "_store"
#: Keys that "had a problem at the last check and have not been reported as recovered" -> their state then (stored in claude-auth-alerts.json).
_OPEN_KEY = "check_open"
BARK_GROUP = "harness-claude-token"


def _label(key: str) -> str:
    return "NAS store" if key == STORE_KEY else key


def check_transitions(prev_open: dict, problems: dict, checked) -> tuple:
    """Pure function: -> `(still-unrecovered {key: state} after this run, list of keys recovered this time)`.

    Only keys **actually checked this time** (in `checked`) and without problems count as recovered -- when the NAS store is unreachable those accounts were not checked at all,
    and "not checked" must not be taken as "fixed".
    """
    prev_open = dict(prev_open or {})
    still = {k: v for k, v in prev_open.items() if k not in checked}
    still.update(problems)
    recovered = sorted(k for k in prev_open if k in checked and k not in problems)
    return still, recovered


def alert_title(problems: dict, *, machine: str) -> str:
    accts = [k for k in problems if k != STORE_KEY]
    if accts:
        return "Claude automation token invalid · %s · %s" % (machine, " / ".join(sorted(accts)))
    if STORE_KEY in problems:
        return "Claude automation token check did not run · %s · NAS store unreachable" % machine
    return "Claude automation token check notice · %s" % machine


def split_check_recovered(recovered, prev_fp: dict, now_fp: dict) -> tuple:
    """**Pure predicate**: keys recovered in a health check -> `(manual, auto)`. Manual = a fingerprint was recorded when it broke and the current fingerprint **differs and is non-empty**
    (claude setup-tokens never renew themselves, so a changed fingerprint can only mean the owner mint / put / push'd); the NAS store key, keys with no recorded fingerprint
    (old ledger) and unchanged fingerprints all count as automatic -- undecidable goes to "digest, no push", never lost."""
    manual, auto = [], []
    for k in recovered:
        was, now = (prev_fp or {}).get(k), (now_fp or {}).get(k)
        (manual if (k != STORE_KEY and was is not None and now and now != was) else auto).append(k)
    return manual, auto


def _AA():
    from model_accounts import authalert as AA  # noqa: PLC0415
    return AA


def recovered_text(keys, prev_open: dict, *, machine: str, manual: bool = False) -> str:
    lines = [("✅ claude setup-token daily health check (ran on %s): recovered after you replaced the token -- that action worked, nothing more to do."
              if manual else "claude setup-token daily health check (ran on %s): recovered on its own, nothing to do.") % machine]
    for k in keys:
        lines.append("· %s: was %s, now fine" % (_label(k), prev_open.get(k) or "problematic"))
    return "\n".join(lines)


def to_plain(md: str) -> str:
    """Lark markdown -> Bark plain text (single implementation in `accounts.authalert.to_plain`)."""
    from model_accounts import authalert as AA  # noqa: PLC0415
    return AA.to_plain(md)


def _run_line(cmd: str, *, on) -> str:
    """A complete pasteable fix line (`cd <that machine's repo root> && <cmd>`; predicate `accounts.authalert.paste_line`)."""
    from model_accounts import authalert as AA  # noqa: PLC0415
    return AA.paste_line(cmd, on=on)


def _notify_owner(title: str, md: str, *, send=None, bark=None, guide: str = "") -> bool:
    """Push Bark first (owner's phone; mac / rusty push via server), fall back to a Lark DM only if that fails. No double sending (the step-by-step guide `guide` always goes separately to Lark,
    see `authalert.deliver`). Returns whether it reached the owner. Implemented in `accounts.authalert.deliver` (the single auth-alert outlet); the health check uses its own
    Bark group `BARK_GROUP`."""
    from model_accounts import authalert as AA  # noqa: PLC0415
    return bool(AA.deliver(title, md, send=send, bark=bark, group=BARK_GROUP, guide=guide).get("ok"))


def _guide_for(bad: list, machine: str) -> str:
    """Accounts the health check judged bad -> one step-by-step guide (`model_accounts.credguide`; cannot assemble -> empty string, the alert is still sent)."""
    from model_accounts import credguide as CG, tokenhealth as H  # noqa: PLC0415
    states = sorted({b["state"] for b in bad})
    state = "daily health check judged %s" % ("the credential invalid" if states == [H.ST_AUTH] else "a problem (%s)" % " / ".join(states))
    return CG.claude_guide([b["account"] for b in bad], machine=machine, state=state)


def _open_get() -> dict:
    v = T._load_state(T._alert_state_path()).get(_OPEN_KEY)
    return dict(v) if isinstance(v, dict) else {}


def _open_set(value: dict) -> None:
    _state_set(_OPEN_KEY, value)


#: Token fingerprints of the "not recovered" accounts **at first failure** (compared at recovery: changed = the owner replaced the token manually).
_OPEN_FP_KEY = "check_open_fp"


def _open_fp_get() -> dict:
    v = T._load_state(T._alert_state_path()).get(_OPEN_FP_KEY)
    return dict(v) if isinstance(v, dict) else {}


def _open_fp_set(value: dict) -> None:
    _state_set(_OPEN_FP_KEY, value)


def settle_check_open(account: str) -> bool:
    """Remove this account from the health check's "reported, awaiting recovery" (without pushing) -> whether removed. For phone re-authorization (`reauth`): after success that side already pushed a receipt with the result,
    so another "recovered" push at the next check would duplicate it. Read-modify-write under the flock of `authalert.update_state`."""
    from model_accounts import authalert as AA  # noqa: PLC0415

    def _clear(st):
        hit = False
        for key in (_OPEN_KEY, _OPEN_FP_KEY):
            v = st.get(key)
            if isinstance(v, dict) and account in v:
                v.pop(account)
                hit = True
        return hit
    return bool(AA.update_state(_clear))


def cmd_check(a) -> int:
    return run_check(a)


def cmd_store_init(a) -> int:
    from model_accounts import tokenstore as S  # noqa: PLC0415
    cli = S.cli_for()
    t = cli.describe()
    label = "%s@%s:%s" % (t["db"], t["host"], t["port"])
    stmts = S.init_sql()
    if not a.execute:
        _out("-- (dry-run) target %s, user %s; to really create: --execute --target-ack %s" % (label, t["user"], label))
        _out("\n".join(stmts))
        return 0
    if a.target_ack != label:
        _err("[account-token] --target-ack must equal %s exactly (got %r)" % (label, a.target_ack))
        return 2
    try:
        cli.run_script(stmts)
        iso = S.isolation(cli)
    except S.StoreError as e:
        _err("[account-token] creating the table failed: %s" % e)
        return 2
    except Exception as e:  # noqa: BLE001 -- native pgcli exception (not passed through _wrap)
        _err("[account-token] creating the table failed: %s" % S.scrub(str(e)))
        return 2
    _out("[account-token] table %s ready; isolation check: %s" % (S.TABLE, "✅" if S.isolation_ok(iso) else "❌ everyday roles can get in!"))
    return 0 if S.isolation_ok(iso) else 1


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="account-token",
                                 description="claude setup-token: NAS central store + per-machine pull + daily health check. "
                                             "Spec docs/design/claude-auth-token.md. Never prints tokens, only fingerprints.")
    sub = ap.add_subparsers(dest="verb", required=True)
    p = sub.add_parser("status", help="read-only: local accounts + NAS store + isolation check")
    p.add_argument("--account", help="only this account (default ACCOUNT_ORDER)")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("pull", help="pull from the NAS to this machine (no-op when the switch is off)")
    p.add_argument("--account", help="only pull this account")
    p.add_argument("--dry-run", action="store_true", help="only say what would be written, write nothing")
    p.add_argument("--notify", action="store_true", help="push Bark when an account is missing on the NAS / no successful pull for a day / the local copy is not uploaded (falls back to Lark DM; throttled), push recovery when fixed")
    p.add_argument("--verbose", action="store_true", help="also print a line for accounts in sync")
    p = sub.add_parser("push", help="upload the local copy to the NAS (for migration / when the local copy was not uploaded); health check first")
    p.add_argument("account")
    p.add_argument("--execute", action="store_true")
    p.add_argument("--no-check", action="store_true", help="skip the health check (not recommended: may overwrite the good NAS copy with a bad token)")
    for name, hlp in (("put", "paste a token -> health check -> write locally (+ NAS)"),
                      ("mint", "interactive claude setup-token -> same as put")):
        p = sub.add_parser(name, help=hlp)
        p.add_argument("account")
        p.add_argument("--no-check", action="store_true", help="skip the health check (not recommended)")
        p.add_argument("--no-push", action="store_true", help="write locally only, do not write back to the NAS")
        if name == "put":
            p.add_argument("--stdin", action="store_true", help="read the token from standard input (pipe)")
    p = sub.add_parser("check", help="daily health check (switch on: checks the NAS; off: checks local files)")
    p.add_argument("--account", help="only check this account")
    p.add_argument("--notify", action="store_true", help="push Bark to the owner when invalid / unrecognized / NAS store unreachable (falls back to Lark DM); push again on recovery")
    p = sub.add_parser("store-init", help="create the table (dry-run by default)")
    p.add_argument("--execute", action="store_true")
    p.add_argument("--target-ack", default="", help="must equal exactly the target printed by the dry-run")
    p = sub.add_parser("codex", add_help=False,
                       help="the three codex accounts: NAS as the single source of truth + single refresh point (package 34; `account-token codex --help`)")
    p.add_argument("rest", nargs=argparse.REMAINDER)
    return ap


_VERBS = {"status": cmd_status, "pull": cmd_pull, "push": cmd_push, "put": cmd_put, "mint": cmd_mint,
          "check": cmd_check, "store-init": cmd_store_init}


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "codex":
        from model_accounts import codexcli  # noqa: PLC0415 -- the codex group of verbs (package 34)
        return codexcli.main(argv[1:])
    a = build_parser().parse_args(argv)
    if a.verb == "mint":
        a.stdin = False
    return _VERBS[a.verb](a)
