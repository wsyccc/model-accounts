# -*- coding: utf-8 -*-
"""Implementation of `model-accounts task ...` / `model-accounts order ...` (arguments in `cli.build_parser`; spec
`docs/design/pick.md` §8).

Exit codes: 0 success; 1 not done (reason on stderr); 2 usage error; `EX_WAIT` = the whole chain is exhausted, no account
right now (stderr gives the earliest time and why each account in each entry was skipped); `EX_UNDEFINED` = no model order
defined for this site (the caller asks the owner; no default order is used); `EX_EXTERNAL` = the turn has reached a local
model entry (the caller runs it itself).
No output ever contains a key / token: the full env only goes through `--env-file` (0600, `envout`).
"""
from __future__ import annotations

import json
import os
import sys
import time

from model_accounts.poolcli import EX_WAIT  # noqa: F401 -- the same "wait" code

#: No model order defined for this site (= sysexits EX_CONFIG).
EX_UNDEFINED = 78
#: The turn has reached a local model entry (`local:`); not the pool's business, the caller runs it.
EX_EXTERNAL = 79
#: Max runtime of the `task calibrate --narrator-cmd` command (seconds; timeout = no narrative, the summary still ships).
NARRATOR_TIMEOUT_S = 600
#: How many days of `task.cost` events `task calibrate --from-ledger` reads back.
LEDGER_LOOKBACK_DAYS = 60
#: `usage` keys in claude JSON output -> `plans.TOKEN_KINDS`.
CLAUDE_USAGE_KEYS = {"input_tokens": "input", "output_tokens": "output", "cache_read_input_tokens": "cache_read",
                     "cache_creation_input_tokens": "cache_write"}


def _out(s: str) -> None:
    sys.stdout.write(s + "\n")


def _err(s: str) -> None:
    sys.stderr.write(s + "\n")


def _fmt(ts) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "?"


def _claude_opts(args) -> dict:
    from model_accounts import pool  # noqa: PLC0415
    o: dict = {}
    if getattr(args, "token_source", ""):
        o["token_source"] = args.token_source
    cd = getattr(args, "config_dir", "")
    if cd:
        o["config_dir"] = pool.PER_ACCOUNT if cd == "per-account" else cd
    return o


def cmd_task_pick(args) -> int:
    from model_accounts import envout  # noqa: PLC0415
    from model_accounts import modelorder as MO  # noqa: PLC0415
    from model_accounts import pool  # noqa: PLC0415
    try:
        order = MO.resolve(MO.load(args.orders_file), args.site, args.category)
    except MO.OrderError as e:
        _err("[task pick] cannot read the model order definition: %s" % e)
        return 1
    copts = _claude_opts(args)
    if args.argv_json:
        try:
            argv = json.loads(args.argv_json)
        except ValueError:
            _err("[task pick] --argv-json is not JSON")
            return 2
        if not isinstance(argv, list) or not all(isinstance(x, str) for x in argv):
            _err("[task pick] --argv-json must be an array of strings")
            return 2
        copts["argv"] = argv
    task = pool.Task(site=args.site, category=args.category, size=args.size, id=args.task_id)
    try:
        res = pool.pick_for(task, order, caller=args.site, claude=copts, start=args.start)
    except ValueError as e:
        _err("[task pick] usage error: %s" % e)
        return 2
    if args.json and not isinstance(res, pool.Ticket):
        _out(json.dumps(res.public(), ensure_ascii=False, indent=1, default=str))
    if isinstance(res, pool.Undefined):
        _err("[task pick] %s (definition file %s; after the reply, write it with model-accounts order set)"
             % (res.why, args.orders_file))
        return EX_UNDEFINED
    if isinstance(res, pool.External):
        _err("[task pick] %s" % res.why)
        return EX_EXTERNAL
    if isinstance(res, pool.Wait):
        _err("[task pick] whole chain exhausted, no account right now; earliest available at %s" % _fmt(res.until))
        for k, v in sorted(res.reasons.items()):
            _err("  %s:%s" % (k, v))
        return EX_WAIT
    try:
        envout.deliver(res.choice.full_env(), args.env_file, tag="[task pick]", err=sys.stderr)
    except envout.EnvFileError as e:
        try:
            pool.finish(res, "failed", claude=copts)          # not handed over = not run: close the ticket now so it does not hold in-flight quota for 24 h (review)
            closed = "ticket closed"
        except Exception as e2:  # noqa: BLE001
            closed = "ticket %s not closed (%s); run finish --outcome failed" % (res.id, type(e2).__name__)
        _err("[task pick] env not handed over (%s) -- do not treat this as picked; %s" % (e, closed))
        return 1
    if args.json:
        _out(json.dumps(res.public(), ensure_ascii=False, indent=1, default=str))
    else:
        _out("TICKET=%s" % res.id)
        _out("ACCOUNT=%s" % res.choice.account)
        _out("MODEL=%s" % res.candidate.model)
        _out("EFFORT=%s" % res.candidate.effort)
        _out("TIER=%s" % res.tier)
        if getattr(res.choice, "argv", None):
            _out("ARGV_JSON=%s" % json.dumps(res.choice.argv, ensure_ascii=False))   # agy-type account: launch with this command line (this package's wrapper)
        _err("[task pick] %s;%s" % (getattr(res.choice, "why", ""), res.why))
    return 0


def _json_is_error(text: str) -> bool:
    """Output of `claude -p --output-format json`: `is_error: true` in the last JSON object = failed (even with rc 0;
    review). Not JSON -> False."""
    for line in reversed([x for x in str(text or "").strip().splitlines() if x.strip()][-3:] or [""]):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict):
            return d.get("is_error") is True
    try:
        d = json.loads(str(text or ""))
    except ValueError:
        return False
    return isinstance(d, dict) and d.get("is_error") is True


def _claude_result(text: str) -> dict:
    """`claude -p --output-format json` (or the last result of stream-json) -> that JSON object; otherwise -> {}."""
    for line in reversed([x for x in str(text or "").strip().splitlines() if x.strip()][-3:]):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict) and ("usage" in d or "total_cost_usd" in d):
            return d
    try:
        d = json.loads(str(text or ""))
    except ValueError:
        return {}
    return d if isinstance(d, dict) else {}


def usage_from_claude(text: str) -> dict:
    """`usage` in claude JSON output -> `plans.TOKEN_KINDS` shape (none -> {})."""
    u = _claude_result(text).get("usage")
    if not isinstance(u, dict):
        return {}
    return {k2: float(u[k1]) for k1, k2 in CLAUDE_USAGE_KEYS.items()
            if isinstance(u.get(k1), (int, float)) and not isinstance(u.get(k1), bool)}


def cmd_task_finish(args) -> int:
    from model_accounts import pool  # noqa: PLC0415
    usage, cost = None, args.cost_usd
    if args.usage_json:
        try:
            usage = json.loads(args.usage_json)
        except ValueError:
            _err("[task finish] --usage-json is not JSON")
            return 2
        if not isinstance(usage, dict):
            _err("[task finish] --usage-json must be a JSON object")
            return 2
    if args.outcome:
        oc: object = {"outcome": args.outcome}
    elif args.transcript:
        oc = pool.classify_session(pool.classify_transcript(args.transcript))
    else:
        if args.rc is None:
            _err("[task finish] judging the outcome from --output-file also needs --rc (that process's exit code; without it "
                 "success cannot be judged)")
            return 2
        try:
            with open(args.output_file, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError as e:
            _err("[task finish] cannot read --output-file (%s)" % type(e).__name__)
            return 1
        from model_accounts import taskcost as TC  # noqa: PLC0415
        row = TC.get_ticket(args.ticket) or {}
        fam = row.get("family") or ""
        if fam == "codex":
            from model_accounts import codexpool as XP  # noqa: PLC0415
            oc = {"outcome": "ok" if args.rc == 0 else
                  (XP.classify(str(row.get("account") or ""), text, returncode=args.rc) or "failed")}
        elif fam == "claude":
            oc = pool.classify_output(text, rc=args.rc, is_error=_json_is_error(text),
                                      account=str(row.get("account") or ""))
            if usage is None:
                usage = usage_from_claude(text) or None
            res = _claude_result(text)
            if cost is None and row.get("tier") == "paid" and isinstance(res.get("total_cost_usd"), (int, float)):
                cost = float(res["total_cost_usd"])      # paid key: claude's own cost figure for this run = money actually spent
        else:
            _err("[task finish] this ticket belongs to family %s: the pool has no output rules for it, give the outcome "
                 "with --outcome" % (fam or "?"))
            return 2
    if args.until is not None and isinstance(oc, dict):
        oc = dict(oc, until=args.until, from_banner=False)
    try:
        r = pool.finish(args.ticket, oc, claude=_claude_opts(args), usage=usage, cost_usd=cost)
    except ValueError as e:
        _err("[task finish] %s" % e)
        return 1
    if args.json:
        _out(json.dumps(r, ensure_ascii=False, indent=1, default=str))
    else:
        rep = r.get("report") or {}
        _out("OUTCOME=%s" % rep.get("outcome"))
        _out("ACTION=%s" % rep.get("action"))
        _err("[task finish] ticket %s: %s; sample %s" % (r["ticket"], rep.get("basis") or rep.get("action"),
                                                        "recorded" if r.get("sample") else "not recorded"))
    return 0


def cmd_task_estimate(args) -> int:
    from model_accounts import taskcost as TC  # noqa: PLC0415
    from model_accounts import taskcalib as CAL  # noqa: PLC0415
    st = TC.load()
    samples = st.get("samples") or []
    factors, note = CAL.load_factors()
    est = TC.estimate(samples, site=args.site, category=args.category, size=args.size, meter=args.meter,
                      model=args.model, effort=args.effort, account=args.account,
                      rate_table=TC.merge_rates(TC.rates(samples, st.get("rate_seeds") or []),
                                                 (factors or {}).get("rates")), factors=factors)
    est["describe"] = TC.describe(est)
    est["calibration"] = note
    if args.json:
        _out(json.dumps(est, ensure_ascii=False, indent=1))
    else:
        _out("NEED=%s" % json.dumps(est["need"], ensure_ascii=False))
        _err("[task estimate] %s" % est["describe"])
    return 0


def cmd_order_show(args) -> int:
    from model_accounts import modelorder as MO  # noqa: PLC0415
    try:
        chain = MO.resolve(MO.load(args.file), args.site, args.category)
    except MO.OrderError as e:
        _err("[order show] %s" % e)
        return 1
    if chain is None:
        if args.json:
            _out(json.dumps({"site": args.site, "category": args.category, "chain": None}, ensure_ascii=False))
        _err("[order show] %s has no model order defined" % args.site)
        return EX_UNDEFINED
    if args.json:
        _out(json.dumps({"site": args.site, "category": args.category, "chain": [c.text() for c in chain]},
                        ensure_ascii=False))
    else:
        _out(" -> ".join(c.text() for c in chain))
    return 0


def cmd_order_set(args) -> int:
    from model_accounts import modelorder as MO  # noqa: PLC0415
    try:
        row = MO.set_chain(args.file, args.site, args.chain, by=args.by, note=args.note)
    except MO.OrderError as e:
        _err("[order set] not written: %s" % e)
        return 1
    except OSError as e:
        _err("[order set] cannot write %s (%s)" % (args.file, type(e).__name__))
        return 1
    if args.json:
        _out(json.dumps(row, ensure_ascii=False))
    else:
        _out(" -> ".join(row["chain"]))
        _err("[order set] written to %s; remember to commit this file in the caller's repo" % args.file)
    return 0


def cmd_task_seed(args) -> int:
    from model_accounts import taskcost as TC  # noqa: PLC0415
    rows = []
    try:
        with open(args.file, encoding="utf-8") as fh:
            for i, line in enumerate(fh, start=1):
                if not line.strip():
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    rows.append({"_bad": "line %d is not JSON" % i})
    except OSError as e:
        _err("[task seed] cannot read %s (%s)" % (args.file, type(e).__name__))
        return 1
    try:
        r = TC.import_seed(rows, source=args.source, dry_run=args.dry_run)
    except (ValueError, TC.StateBusy) as e:
        _err("[task seed] not imported: %s" % e)
        return 1
    if args.json:
        _out(json.dumps(r, ensure_ascii=False, indent=1))
    else:
        _out("TASK=%d RATE=%d DUP=%d BAD=%d" % (r["task"], r["rate"], r["dup"], len(r["bad"])))
    for b in r["bad"][:20]:
        _err("[task seed] bad line: %s" % b)
    return 1 if r["bad"] else 0


def _narrator(cmd: str):
    import shlex  # noqa: PLC0415
    import subprocess  # noqa: PLC0415

    def run(md: str) -> str:
        p = subprocess.run(shlex.split(cmd), input=md, capture_output=True, text=True, timeout=NARRATOR_TIMEOUT_S,
                           check=False)
        if p.returncode != 0:
            raise RuntimeError("narrator rc=%s" % p.returncode)
        return p.stdout
    return run


def _ledger_samples(now: float) -> list:
    """`task.cost` events shadow-written by each host into the NAS ledger -> samples (event detail + account id)."""
    from model_accounts import ledgercli  # noqa: PLC0415
    from model_accounts import ledgerdb as D  # noqa: PLC0415
    out = []
    for ev in D.read_events(ledgercli._cli(), names=["task.cost"], since=now - LEDGER_LOOKBACK_DAYS * 86400):
        d = ev.get("detail") if isinstance(ev.get("detail"), dict) else {}
        if d.get("meter"):
            out.append(dict(d, account=ev.get("account") or d.get("account") or ""))
    return out


def cmd_task_calibrate(args) -> int:
    from model_accounts import taskcalib as CAL  # noqa: PLC0415
    from model_accounts import taskcost as TC  # noqa: PLC0415
    now = time.time()
    samples, seeds, seen = [], [], set()

    def add(rows):
        for x in rows:
            k = str(x.get("ticket") or "") or json.dumps(x, sort_keys=True, default=str)
            if k not in seen:
                seen.add(k)
                samples.append(x)
    # a required source is unreadable -> publish nothing (rc 1): factors computed from partial data would overwrite the
    # previous good ones (review M7)
    broken = []
    for p in (args.state or [None]):
        if p is not None and not os.path.isfile(p):
            broken.append("%s does not exist" % p)
            continue
        if p is None and not args.from_ledger and not os.path.isfile(TC.state_path()):
            # no --state and no --from-ledger: the only source is the local in-flight ledger; missing = 0 samples, never
            # overwrite the previous factors with empty ones (#4)
            broken.append("no --state / --from-ledger given and the default in-flight ledger %s does not exist (no sample "
                          "source at all)" % TC.state_path())
            continue
        st = TC.load(p)
        if st.get("unreadable"):
            broken.append("cannot parse %s (%s)" % (p or TC.state_path(), st["unreadable"]))
            continue
        if st.get("malformed"):
            broken.append("%s is malformed (%s not of the expected shape)" % (p or TC.state_path(), ", ".join(st["malformed"])))
            continue
        add(st.get("samples") or [])
        seeds += st.get("rate_seeds") or []
    if args.from_ledger:
        try:
            add(_ledger_samples(now))
        except Exception as e:  # noqa: BLE001
            broken.append("cannot read the NAS ledger (%s)" % type(e).__name__)
    if broken:
        _err("[task calibrate] not published (previous summary and factors left as they were): " + "; ".join(broken))
        return 1
    try:
        r = CAL.write_summary(args.out_dir, samples, now=now, rate_seeds=seeds,
                              narrator=_narrator(args.narrator_cmd) if args.narrator_cmd else None)
    except (OSError, ValueError) as e:
        _err("[task calibrate] summary not written (%s: %s)" % (type(e).__name__, e))
        return 1
    if args.json:
        _out(json.dumps(r, ensure_ascii=False, indent=1))
    else:
        _out("MD=%s" % r["md"])
        _out("JSON=%s" % r["json"])
        _err("[task calibrate] %s: %d comparable tasks; narrative: %s" % (r["day"], r["done_n"], r["narrative"]))
    return 0


def cmd_task_calib_gate(args) -> int:
    from model_accounts import calibgate  # noqa: PLC0415
    return calibgate.main(args.dir, args.match)


def cmd_task_plans(args) -> int:
    from model_accounts import plans as PL  # noqa: PLC0415
    from model_accounts import reserve as RV  # noqa: PLC0415
    t = dict(PL.table(), reserves=RV.table())
    if args.json:
        _out(json.dumps(t, ensure_ascii=False, indent=1))
        return 0
    for acc, row in sorted(t["accounts"].items()):
        _out("%s\t%s\t%s" % (acc, row.get("plan") or "(unregistered)", row.get("evidence") or ""))
    for acc, row in sorted(t["reserves"].items()):
        _out("%s\treserve line %s\t%s: %s" % (acc, " ".join("%s>=%g%%" % (w, v) for w, v in sorted(row["windows"].items())),
                                       row.get("by") or "", row.get("why") or ""))
    for m, p in sorted(t["prices"].items()):
        _out("%s\tin %.2f / out %.2f / cache r %.2f w %.2f USD per million tokens (%s)" % (
            m, p["input"], p["output"], p["cache_read"], p["cache_write"], t["sources"][p["src"]]))
    return 0


DISPATCH = {
    ("task", "pick"): cmd_task_pick, ("task", "finish"): cmd_task_finish, ("task", "estimate"): cmd_task_estimate,
    ("task", "seed"): cmd_task_seed, ("task", "calibrate"): cmd_task_calibrate, ("task", "calib-gate"): cmd_task_calib_gate,
    ("task", "plans"): cmd_task_plans,
    ("order", "show"): cmd_order_show, ("order", "set"): cmd_order_set,
}


def dispatch(group: str, sub, args) -> int:
    fn = DISPATCH.get((group, sub or ""))
    if fn is None:
        return 2
    return fn(args)
