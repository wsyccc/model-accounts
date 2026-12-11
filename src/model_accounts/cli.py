# -*- coding: utf-8 -*-
"""model-accounts -- this repo's single command-line entry point (`bin/model-accounts` / `python -m model_accounts`). Spec `docs/design/accounts.md`.

    model-accounts version [--json]      print this package's version (callers use it to check the pin)
    model-accounts ledger ...            NAS ledger (step-2 shadow writes): status / flush / show / migrate-local / db init|status
                                         (spec docs/design/ledger.md §7; the DB-touching ones must run inside a host -- the host injects the pgcli slot)

The pool's other subcommands (view / pick accounts / token / codex / api / credit) come in later steps; adding a subcommand = updating the spec in the same commit (docs-sync gate).
rc: 0 success; 1 not done (per-command semantics for ledger in the ledgercli header); 2 usage error.
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import List, Optional

from model_accounts import __version__


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="model-accounts", description="account pool (Claude / codex / agy / API key accounts, quotas, switching)")
    sub = p.add_subparsers(dest="cmd", metavar="<subcommand>")
    v = sub.add_parser("version", help="print this package's version")
    v.add_argument("--json", action="store_true", help="output JSON {\"version\": ...}")
    lg = sub.add_parser("ledger", help="NAS ledger (shadow writes, flush, view, absorb old local state, create tables)")
    ls = lg.add_subparsers(dest="ledger_cmd", metavar="<ledger subcommand>")
    st = ls.add_parser("status", help="current state of the local pending queue (no DB)")
    st.add_argument("--json", action="store_true", help="output JSON")
    fl = ls.add_parser("flush", help="send the local pending queue to the NAS")
    fl.add_argument("--requeue-rejected", action="store_true", help="first move readable records in rejected.jsonl back into the queue, then send")
    fl.add_argument("--json", action="store_true", help="output JSON")
    sh = ls.add_parser("show", help="read-only view of each account's limits and readings in the ledger")
    sh.add_argument("--account", default="", help="only this account (account id, e.g. claude:claude_all)")
    sh.add_argument("--json", action="store_true", help="output JSON")
    mg = ls.add_parser("migrate-local", help="absorb not-yet-expired entries from local state files into the ledger (default: view only, no writes)")
    mg.add_argument("--execute", action="store_true", help="really write: enqueue locally and flush immediately")
    mg.add_argument("--json", action="store_true", help="output JSON")
    db = ls.add_parser("db", help="ledger tables (init creates / status checks)")
    ds = db.add_subparsers(dest="db_cmd", metavar="<db subcommand>")
    di = ds.add_parser("init", help="create tables (default only prints SQL; the owner must first run deploy/ledger/admin.sql)")
    di.add_argument("--execute", action="store_true", help="really create (as harness_token)")
    dt = ds.add_parser("status", help="check schema / tables / version / harness_ro permissions (read-only)")
    dt.add_argument("--json", action="store_true", help="output JSON")
    _codex_parser(sub)
    _agy_parser(sub)
    _api_parser(sub)
    _credit_parser(sub)
    _quota_parser(sub)
    _task_parser(sub)
    return p


def _task_parser(sub) -> None:
    from model_accounts import claudepool as CP  # noqa: PLC0415
    from model_accounts import taskcost as TC  # noqa: PLC0415
    tk = sub.add_parser("task", help="pick accounts per task: the tool's model order + task -> the pool switches accounts within each model and judges whether there is enough to finish (docs/design/pick.md)")
    ts = tk.add_subparsers(dest="sub_cmd", metavar="<task subcommand>")
    pk = ts.add_parser("pick", help="pick an account; rc 75 = whole chain exhausted with no account, 78 = no model order defined, 79 = reached the local-model slot")
    pk.add_argument("--site", required=True, help="call site (<project>/<site>, e.g. dev-harness/pod-launch)")
    pk.add_argument("--category", required=True, help="task category (a closed vocabulary defined by the caller, e.g. feature / bug / review)")
    pk.add_argument("--size", default="", help="task size (S / M / L; omit if unknown)")
    pk.add_argument("--task-id", default="", help="task id (use the same one when resuming the same work; estimates stitch segments by it)")
    pk.add_argument("--orders-file", required=True, help="model order definition file in the caller's repo (JSON, modelorder)")
    pk.add_argument("--token-source", choices=CP.TOKEN_SOURCES, default="",
                    help="required when the order has a Claude model: where the token comes from")
    pk.add_argument("--config-dir", default="", help="required when the order has a Claude model: per-account or one fixed directory")
    pk.add_argument("--argv-json", default="", help="the claude command line to run (JSON string array; needed for agy-hosted accounts)")
    pk.add_argument("--start", type=int, default=0, help="which slot of the order to start from (0-based; continue from here when the local-model slot fails)")
    pk.add_argument("--env-file", required=True, help="the full env is written to this 0600 file; never to stdout")
    pk.add_argument("--json", action="store_true", help="output the result as JSON (no tokens / keys)")
    fi = ts.add_parser("finish", help="the picked account finished: report back to that provider + record one usage sample")
    fi.add_argument("--ticket", required=True, help="ticket id from task pick")
    oc = fi.add_mutually_exclusive_group(required=True)
    oc.add_argument("--outcome", choices=CP.OUTCOMES, help="outcome word")
    oc.add_argument("--transcript", default="", help="session transcript (jsonl): read its tail to decide the outcome")
    oc.add_argument("--output-file", default="", help="output of a single call (with --rc): decide the outcome")
    fi.add_argument("--rc", type=int, default=None, help="exit code of that call (with --output-file)")
    fi.add_argument("--until", type=float, default=None, help="structured recovery time (epoch seconds; cool down until then)")
    fi.add_argument("--token-source", choices=CP.TOKEN_SOURCES, default="", help="Claude subscription account: for probing quota after the run")
    fi.add_argument("--config-dir", default="", help="Claude subscription account: per-account or one fixed directory")
    fi.add_argument("--usage-json", default="", help="tokens actually spent in this segment (JSON object, keys input/output/reasoning/cache_read/"
                                                     "cache_write); if omitted and --output-file is claude JSON output, read from it")
    fi.add_argument("--cost-usd", type=float, default=None, help="dollars actually spent on a paid key in this segment (if known)")
    fi.add_argument("--json", action="store_true", help="output JSON")
    es = ts.add_parser("estimate", help="read-only: estimated quota for this kind of task, and on what basis")
    es.add_argument("--site", required=True, help="call site")
    es.add_argument("--category", required=True, help="task category")
    es.add_argument("--size", default="", help="task size")
    es.add_argument("--meter", required=True, choices=sorted(TC.METERS), help="meter (<provider>/<meter>)")
    es.add_argument("--model", required=True, help="concrete model")
    es.add_argument("--effort", required=True, help="reasoning effort")
    es.add_argument("--account", default="", help="which account (only if given: convert by its plan and token basis into a window percentage)")
    es.add_argument("--json", action="store_true", help="output JSON")
    sd = ts.add_parser("seed", help="import cold-start seeds (JSON lines file: each line uid + kind=task|rate; re-importing the same uid is skipped)")
    sd.add_argument("--file", required=True, help="seed file (one JSON object per line)")
    sd.add_argument("--source", required=True, help="where this batch of seeds comes from (e.g. dev-harness/account-quota@2026-12-06)")
    sd.add_argument("--dry-run", action="store_true", help="validate and count only, no writes")
    sd.add_argument("--json", action="store_true", help="output JSON")
    ca = ts.add_parser("calibrate", help="daily calibration: estimated vs actually spent -> write a summary md + correction factors (docs/design/pick-calibration.md)")
    ca.add_argument("--out-dir", required=True, help="where to write the summary (a directory all callers can read; the estimator reads it via env)")
    ca.add_argument("--state", action="append", default=[], help="in-flight ledger / sample file (repeatable; omitted = this machine's copy)")
    ca.add_argument("--from-ledger", action="store_true", help="also read task.cost shadow-written by each machine from the NAS ledger (needs the host's pgcli)")
    ca.add_argument("--narrator-cmd", default="", help="pipe the summary body via stdin to this command; its stdout becomes the narrative section (a local model is recommended)")
    ca.add_argument("--json", action="store_true", help="output JSON")
    cg = ts.add_parser("calib-gate", help="PreToolUse hook: the latest calibration summary must be read in full before submitting an estimate (stdin = hook JSON; block = rc 2)")
    cg.add_argument("--dir", required=True, help="calibration directory (the --out-dir of task calibrate)")
    cg.add_argument("--match", action="append", default=[], help="which calls count as submitting an estimate (regex against the Bash command or the write tool's file path; repeatable)")
    pl = ts.add_parser("plans", help="read-only: each account's plan (with evidence), plan multipliers, model prices (with sources)")
    pl.add_argument("--json", action="store_true", help="output JSON")
    od = sub.add_parser("order", help="a tool's model order definition (file lives in the caller's repo): view / write per the owner's reply (docs/design/pick.md §7)")
    os_ = od.add_subparsers(dest="sub_cmd", metavar="<order subcommand>")
    sh = os_.add_parser("show", help="the model order of one call site; undefined -> rc 78")
    sh.add_argument("--file", required=True, help="definition file")
    sh.add_argument("--site", required=True, help="call site")
    sh.add_argument("--category", default="", help="category (used if a \"site#category\" row exists)")
    sh.add_argument("--json", action="store_true", help="output JSON")
    se = os_.add_parser("set", help="write the model order of one call site (validated first; unknown models are not written, rc 1)")
    se.add_argument("--file", required=True, help="definition file")
    se.add_argument("--site", required=True, help="call site (or \"site#category\")")
    se.add_argument("--chain", required=True, help="the order as written, e.g. 'opus 5.5 high -> gemini-4-neon high'")
    se.add_argument("--by", required=True, help="who decided it (e.g. owner)")
    se.add_argument("--note", default="", help="note (e.g. the thread containing the owner's reply)")
    se.add_argument("--json", action="store_true", help="output JSON")


def _quota_parser(sub) -> None:
    qt = sub.add_parser("quota", help="quota reporting: board / one tick of the server's scheduled collection (docs/design/quota.md)")
    qs = qt.add_subparsers(dest="sub_cmd", metavar="<quota subcommand>")
    bd = qs.add_parser("board", help="quota board (reads the ledger only, no probing; this is what HA reads via the Gideon exporter)")
    bd.add_argument("--json", action="store_true", help="output JSON")
    co = qs.add_parser("collect", help="collect one tick (server scheduled job): read each of the three main sources once -> ledger; redeem reset vouchers when worthwhile")
    co.add_argument("--only", action="append", choices=("claude", "codex", "agy", "credit"), default=[],
                    help="only run this provider (repeatable; credit = reminders about gifted credit)")
    co.add_argument("--dry-run", action="store_true", help="read and decide only: no ledger writes, no voucher redemption, no DMs, no Claude probes")
    co.add_argument("--json", action="store_true", help="output JSON")
    vr = qs.add_parser("voucher-release", help="a codex account's voucher redemption never succeeded and the owner has reviewed it: release it (auto-redeem by the rules afterwards)")
    vr.add_argument("account", help="codex account name (codex / codex_a / codex_b)")
    sl = qs.add_parser("statusline", help="Claude Code status line command (stdin = status line JSON): display + fallback quota bookkeeping (always rc 0)")
    sl.add_argument("--inner", default="", help="the original status line command (gets the same stdin as is; its output is displayed)")
    si = qs.add_parser("statusline-install", help="install the status line command into the config dir's settings.json (wraps the original command; backed up, idempotent)")
    si.add_argument("--command", required=True, help="command prefix that runs the status line (given by the host, e.g. '<host root>/bin/model-accounts quota statusline')")
    si.add_argument("--config-dir", action="append", default=[], required=True, help="config directory (repeatable; missing ones are skipped)")
    si.add_argument("--uninstall", action="store_true", help="uninstall: restore the original command")
    si.add_argument("--unwrap-gideon", action="store_true",
                    help="if the original command is Gideon's push script, remove it and keep only the command it wraps (use after the Gideon exporter switches to reading the pool)")
    si.add_argument("--dry-run", action="store_true", help="only show what it would change to")
    si.add_argument("--json", action="store_true", help="output JSON")


def _codex_parser(sub) -> None:
    cx = sub.add_parser("codex", help="codex provider: pick / report / view accounts (step 3 codex pooling; docs/design/codex.md §7)")
    cs = cx.add_subparsers(dest="sub_cmd", metavar="<codex subcommand>")
    pk = cs.add_parser("pick", help="pick a codex account usable right now (subscription slots -> paid slots); none usable -> rc 75")
    pk.add_argument("--caller", required=True, help="who is picking (e.g. dev-harness/modelcall, owner/codex_auto)")
    pk.add_argument("--no-paid", action="store_true", help="paid slots not allowed this time (gifted credit about to expire may still be used early)")
    pk.add_argument("--no-keys", action="store_true", help="do not use any API key this time (not even gifted credit about to expire)")
    pk.add_argument("--avoid", action="append", default=[], help="accounts not to use this time (repeatable; account name or account id)")
    out = pk.add_mutually_exclusive_group()
    out.add_argument("--print-home", action="store_true",
                     help="subscription slots only; stdout prints only CODEX_HOME (for interactive codex / the bin/codex_auto thin wrapper)")
    out.add_argument("--env-file", default="", help="the full env (including the paid slot's key) is written to this 0600 file; never to stdout")
    pk.add_argument("--json", action="store_true", help="output the result as JSON (no keys)")
    rp = cs.add_parser("report", help="report the result of a run on some account (on hitting quota, cool down until the server's reset time)")
    rp.add_argument("account", help="account name or account id (codex_a / codex:codex_a / codex-api:codex_a)")
    oc = rp.add_mutually_exclusive_group(required=True)
    oc.add_argument("--ok", action="store_true", help="success (clears a local cooldown if any)")
    oc.add_argument("--limited", action="store_true", help="hit quota / out of money")
    oc.add_argument("--auth-failed", action="store_true", help="credential / key rejected")
    rp.add_argument("--text-file", default="", help="file containing the original failure text (redacted before being recorded as the cooldown reason)")
    rp.add_argument("--key-sha", default="", help="first 8 chars of the sha256 of the key used on the paid slot (pick's key_sha; omitted = the current key)")
    rp.add_argument("--json", action="store_true", help="output JSON")
    st = cs.add_parser("status", help="state of each codex account right now (zero-token quota read, cached)")
    st.add_argument("--json", action="store_true", help="output JSON")


def _agy_parser(sub) -> None:
    ag = sub.add_parser("agy", help="agy provider (Gemini): pick / report: login -> Gemini API key (docs/design/legs.md §8)")
    gs = ag.add_subparsers(dest="sub_cmd", metavar="<agy subcommand>")
    pk = gs.add_parser("pick", help="use the agy login or a Gemini API key; none usable -> rc 75")
    pk.add_argument("--caller", required=True, help="who is picking (e.g. dev-harness/agyrunner)")
    pk.add_argument("--no-paid", action="store_true", help="paid keys not allowed this time (gifted credit about to expire may still be used early)")
    pk.add_argument("--no-keys", action="store_true", help="do not use any API key this time")
    pk.add_argument("--env-file", default="", help="the full env (the key slot includes GEMINI_API_KEY) is written to this 0600 file; never to stdout")
    pk.add_argument("--json", action="store_true", help="output the result as JSON (no keys)")
    rp = gs.add_parser("report", help="report the result of a run on some slot (recorded only when the key is out of money / rejected)")
    rp.add_argument("account", help="account id (agy:google / agy-api:gemini)")
    oc = rp.add_mutually_exclusive_group(required=True)
    oc.add_argument("--ok", action="store_true", help="success")
    oc.add_argument("--limited", action="store_true", help="out of money / hit the cap")
    oc.add_argument("--auth-failed", action="store_true", help="key rejected")
    rp.add_argument("--text-file", default="", help="file containing the original failure text (redacted before recording)")
    rp.add_argument("--key-sha", default="", help="first 8 chars of the sha256 of the key used (pick's key_sha; omitted = the current key)")
    rp.add_argument("--json", action="store_true", help="output JSON")


def _api_parser(sub) -> None:
    ap = sub.add_parser("api", help="paid API keys: view / enter / clear the account cap (docs/design/legs.md §6)")
    as_ = ap.add_subparsers(dest="sub_cmd", metavar="<api subcommand>")
    ks = as_.add_parser("key-status", help="for each key: present on the NAS?, first 8 of sha256, blocked by the local ledger? (never prints the key)")
    ks.add_argument("--json", action="store_true", help="output JSON")
    pk = as_.add_parser("put-key", help="enter / update a key: read from stdin, no terminal echo, written to NAS service_keys")
    pk.add_argument("account", help="account id (apikeys.KEYS: claude-api:claude / codex-api:codex_a / agy-api:gemini)")
    cl = as_.add_parser("clear-limit", help="after the owner tops up / raises the limit in the console: clear the \"account cap\" immediately")
    cl.add_argument("account", help="account id")


def _credit_parser(sub) -> None:
    cr = sub.add_parser("credit", help="credit per API key: view / report balance / clear / refresh the local copy (docs/design/legs.md §7)")
    cs = cr.add_subparsers(dest="sub_cmd", metavar="<credit subcommand>")
    ls = cs.add_parser("list", help="every lot of every key: estimated balance, expiry date, whether it is being used early (hits the DB)")
    ls.add_argument("--json", action="store_true", help="output JSON")
    se = cs.add_parser("set", help="report a credit lot's balance / expiry (entered by the owner, or by the billing-page reader with --source billing_page)")
    se.add_argument("account", help="account id (apikeys.KEYS)")
    se.add_argument("--balance", type=float, required=True, help="how much this lot has left now (USD)")
    se.add_argument("--kind", required=True, choices=("gift", "purchased", "postpaid"), help="gifted / purchased / postpaid")
    se.add_argument("--amount", type=float, default=None, help="face value of this lot (the safety margin is based on it; omitted = based on the balance)")
    se.add_argument("--expires", default="", help="expiry date (YYYY-MM-DD, UTC; omit if it never expires)")
    se.add_argument("--starts", default="", help="start date (YYYY-MM-DD; used to judge \"is its lifetime long\")")
    se.add_argument("--cycle-day", type=int, default=None, help="one lot gifted automatically per billing cycle: the day of month the cycle starts (1..28)")
    se.add_argument("--lot", default="", help="this lot's id (omitted = generated from kind + expiry date / cycle day)")
    se.add_argument("--currency", default="USD", help="currency (default USD)")
    se.add_argument("--source", default="manual", choices=("manual", "billing_page"), help="where it was read from")
    se.add_argument("--note", default="", help="note")
    cl = cs.add_parser("clear", help="this lot is used up / expired: stop counting it")
    cl.add_argument("account", help="account id")
    cl.add_argument("lot", help="lot id (see credit list)")
    cl.add_argument("--kind", required=True, choices=("gift", "purchased", "postpaid"), help="that lot's kind")
    cl.add_argument("--note", default="", help="note")
    sy = cs.add_parser("sync", help="ledger -> local credit copy (the pick hot path reads only the copy)")
    sy.add_argument("--json", action="store_true", help="output JSON")


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd == "version":
        if args.json:
            print(json.dumps({"version": __version__}))
        else:
            print(__version__)
        return 0
    if args.cmd == "ledger":
        from model_accounts import ledgercli  # noqa: PLC0415
        from model_accounts import paths  # noqa: PLC0415
        try:
            rc = ledgercli.dispatch(args)
        except paths.HostRootUnset as e:
            sys.stderr.write("model-accounts ledger: host root unknown (%s) -- run it inside a host (dev-harness's bin/model-accounts), "
                             "or set env MODEL_ACCOUNTS_LEDGER_DIR to the local pending queue directory\n" % e)
            return 1
        if rc == 2:
            sys.stderr.write("usage: model-accounts ledger {status|flush|show|migrate-local|db {init|status}} ... "
                             "(model-accounts ledger <subcommand> --help)\n")
        return rc
    if args.cmd in ("task", "order"):
        from model_accounts import paths  # noqa: PLC0415
        from model_accounts import pickcli  # noqa: PLC0415
        try:
            rc = pickcli.dispatch(args.cmd, getattr(args, "sub_cmd", None), args)
        except paths.HostRootUnset as e:
            sys.stderr.write("model-accounts %s: host root unknown (%s) -- run it inside a host\n" % (args.cmd, e))
            return 1
        if rc == 2 and not getattr(args, "sub_cmd", None):
            sys.stderr.write("usage: model-accounts %s <subcommand> ... (model-accounts %s --help)\n" % (args.cmd, args.cmd))
        return rc
    if args.cmd in ("codex", "agy", "api", "credit", "quota"):
        from model_accounts import paths  # noqa: PLC0415
        from model_accounts import poolcli  # noqa: PLC0415
        try:
            rc = poolcli.dispatch(args.cmd, getattr(args, "sub_cmd", None), args)
        except paths.HostRootUnset as e:
            sys.stderr.write("model-accounts %s: host root unknown (%s) -- run it inside a host (dev-harness's bin/model-accounts)\n"
                             % (args.cmd, e))
            return 1
        if rc == 2 and not getattr(args, "sub_cmd", None):
            sys.stderr.write("usage: model-accounts %s <subcommand> ... (model-accounts %s --help)\n" % (args.cmd, args.cmd))
        return rc
    parser.print_help(sys.stderr)
    return 2
