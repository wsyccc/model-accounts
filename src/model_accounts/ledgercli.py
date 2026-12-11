# -*- coding: utf-8 -*-
"""Implementation of `model-accounts ledger …` (argument table in `cli.build_parser`, spec `docs/design/ledger.md` §7).

Exit codes (no credentials ever appear in output: the ledger only holds the first 8 chars of fingerprints):
- `status`: `status_rc` -- any rejected / unparseable lines in the queue / was full -> 1, else 0 (same with `--json`);
- `flush`: `flush_rc` -- sent cleanly / another flush on this machine is sending (busy) -> 0; unreachable / timeout while the host slot `unreachable_is_failure` says this machine does not count it as failure -> 0;
  everything else (an always-on machine unreachable, ledger not created, records rejected, host did not inject pgcli) -> 1;
- `show` / `db status`: cannot query / problems found -> 1; `db init`: print only -> 0, `--execute` with problems found on the post-check -> 1;
- `migrate-local`: look only -> 0; `--execute` with a source not read / something not collected -> 1, otherwise per flush semantics (a laptop away from home also counts as 1: this is a one-off operation run under supervision);
- host root unknown (no host and no `MODEL_ACCOUNTS_LEDGER_DIR`) -> 1; incomplete subcommand -> 2.
"""
from __future__ import annotations

import json
import sys
from typing import Callable, Optional

from model_accounts import ledger as L


def _out(s: str) -> None:
    sys.stdout.write(s + "\n")


def _err(s: str) -> None:
    sys.stderr.write(s + "\n")


def _cli(make: Optional[Callable] = None):
    """DB exit (identity `harness_token`, the same role as the credential table; host did not inject pgcli -> `host.HostMissing`)."""
    if make is not None:
        return make()
    from model_accounts import tokenstore  # noqa: PLC0415
    return tokenstore.cli_for()


def _unreachable_ok() -> bool:
    """Whether this machine being unable to reach the NAS counts as failure (host slot; unreadable = counts as failure; never forgive on the host's behalf)."""
    try:
        from model_accounts import host as _host  # noqa: PLC0415
        return not bool(_host.get("unreachable_is_failure")())
    except Exception:  # noqa: BLE001
        return False


def flush_rc(res: dict, *, unreachable_ok: bool) -> int:
    """flush result -> exit code (pure rule)."""
    if res.get("ok"):
        return 0          # includes kind=busy (another flush on this machine is sending: doing nothing this time is not a failure)
    if res.get("kind") in ("unreachable", "unknown_outcome") and unreachable_ok and not res.get("rejected"):
        return 0
    return 1


def status_rc(st: dict) -> int:
    """Exit code of `ledger status` (pure rule): any rejected (parseable or not) / unparseable lines in the queue / was full -> 1."""
    bad = any(int(st[k]["unreadable"]) for k in ("outbox", "inflight", "rejected"))  # type: ignore[index]
    held = int((st.get("held") or {}).get("records") or 0)  # type: ignore[union-attr]
    return 1 if (st["rejected"]["records"] or bad or st["full"] or held) else 0  # type: ignore[index]


def cmd_status(args) -> int:
    st = L.status()
    rc = status_rc(st)
    if args.json:
        _out(json.dumps(dict(st, rc=rc), ensure_ascii=False, indent=1))
        return rc
    _out("local outbox: %s" % st["dir"])
    for key, label in (("outbox", "queued"), ("inflight", "in flight"), ("rejected", "rejected"), ("held", "held for DB upgrade")):
        b = st.get(key) or {"records": 0, "unreadable": 0, "oldest_age_s": None}
        age = b["oldest_age_s"]
        _out("  %-8s %d records%s%s" % (label, b["records"], ", oldest %.0f minutes ago" % (age / 60) if age is not None else "",
                                   ", %d unparseable lines" % b["unreadable"] if b["unreadable"] else ""))
    if st["full"]:
        _out("  ⚠ outbox is full (cap ledger.OUTBOX_MAX_BYTES): new observations cannot be recorded; get flush working first")
    lf = st.get("last_flush")
    _out("  last flush: %s" % (json.dumps(lf, ensure_ascii=False) if lf else "never ran"))
    if st["rejected"]["records"]:  # type: ignore[index]
        _out("  ⚠ records were rejected by the DB: see rejected.jsonl; after fixing, `model-accounts ledger flush --requeue-rejected` moves them back for resend"
             " (unparseable lines are moved to unreadable.jsonl for the record)")
    return rc


def cmd_flush(args, *, make=None) -> int:
    from model_accounts import ledgerdb as D  # noqa: PLC0415
    moved = D.requeue_rejected() if getattr(args, "requeue_rejected", False) else None
    try:
        cli = _cli(make)
    except Exception as e:  # noqa: BLE001
        res = {"ok": False, "kind": D._kind(e), "error": L.scrub("%s: %s" % (type(e).__name__, e))[:300]}
    else:
        res = D.flush(cli)
        if res.get("ok") and res.get("kind") != "busy":
            res = dict(res, credit_mirror=_sync_credit(cli))
    if moved is not None:
        res = dict(res, requeued=moved)
    rc = flush_rc(res, unreachable_ok=_unreachable_ok())
    if args.json:
        _out(json.dumps(dict(res, rc=rc), ensure_ascii=False))
    else:
        _out("flush: sent %s, rejected %s, kept %s%s" % (res.get("sent", 0), res.get("rejected", 0), res.get("left", 0),
                                                "; %s %s" % (res.get("kind"), res.get("error")) if not res.get("ok") else ""))
    return rc


def _sync_credit(cli) -> str:
    """After a clean flush, also refresh the local credit mirror (the picking hot path only reads the mirror, `credit.sync`) -> one-line result. Never changes flush's exit code:
    if the mirror cannot be refreshed, picking stays conservative on its own ("mirror too old = estimate unreliable = no early use", `credit.load_mirror`)."""
    try:
        from model_accounts import credit as C  # noqa: PLC0415
        got = C.sync(cli)
        return "ok: %d lots" % got["lots"]
    except Exception as e:  # noqa: BLE001
        return "not refreshed: %s" % L.scrub("%s: %s" % (type(e).__name__, e))[:200]


def cmd_show(args, *, make=None) -> int:
    from model_accounts import ledgerdb as D  # noqa: PLC0415
    try:
        res = D.show(_cli(make), account=args.account or "")
    except Exception as e:  # noqa: BLE001
        _err("cannot query the ledger (%s) -- this is NOT \"no rate limits\"" % L.scrub("%s: %s" % (type(e).__name__, e))[:300])
        return 1
    _out(json.dumps(res, ensure_ascii=False, indent=1, default=str) if args.json else D.rows_text(res))
    return 0


def cmd_migrate(args, *, make=None) -> int:
    from model_accounts import ledgerdb as D  # noqa: PLC0415
    from model_accounts import ledgermigrate as MG  # noqa: PLC0415
    res = MG.collect()
    recs = res["records"]
    if not args.execute:
        if args.json:
            _out(json.dumps(dict(res, execute=False), ensure_ascii=False, indent=1))
        else:
            _out("migrate-local (read-only; add --execute to write): %d records collected" % len(recs))
            for ln in MG.summary_lines(res):
                _out(ln)
        return 0
    n = L.append([L.encode(r) for r in recs])
    try:
        fl = D.flush(_cli(make))
    except Exception as e:  # noqa: BLE001
        fl = {"ok": False, "kind": D._kind(e), "error": L.scrub("%s: %s" % (type(e).__name__, e))[:300]}
    errs = {k: v["error"] for k, v in res["by_source"].items() if v["error"]}  # sources that blew up, and sources read but partly not collected
    rc = 1 if errs else flush_rc(fl, unreachable_ok=False)
    for k, why in errs.items():
        _err("migrate-local: ⚠ source %s was not read (%s) -- legacy state from it was not collected" % (k, why))
    if args.json:
        _out(json.dumps({"queued": n, "flush": fl, "by_source": res["by_source"], "rc": rc}, ensure_ascii=False))
    else:
        _out("migrate-local: %d records into the local outbox; flush -> %s" % (n, json.dumps(fl, ensure_ascii=False)))
        if rc:
            _out("  ⚠ not fully sent: records stay in the local outbox; once the ledger exists / is reachable, `model-accounts ledger flush` sends them (no need to re-run migrate)")
    return rc


def cmd_db_init(args, *, make=None) -> int:
    from model_accounts import ledgerdb as D  # noqa: PLC0415
    stmts = D.init_sql(machine=L.machine())
    if not args.execute:
        _out("-- DDL to run as harness_token (runs only with --execute; the owner must run deploy/ledger/admin.sql first for the schema)")
        _out("\n".join(stmts))
        return 0
    try:
        cli = _cli(make)
        cli.run_script(stmts)
        st = D.db_status(cli)
    except Exception as e:  # noqa: BLE001
        _err("db init failed: %s" % L.scrub("%s: %s" % (type(e).__name__, e))[:500])
        return 1
    probs = D.db_status_problems(st)
    _out(json.dumps(dict(st, problems=probs), ensure_ascii=False, indent=1))
    return 1 if probs else 0


def cmd_db_status(args, *, make=None) -> int:
    from model_accounts import ledgerdb as D  # noqa: PLC0415
    try:
        st = D.db_status(_cli(make))
    except Exception as e:  # noqa: BLE001
        _err("cannot query the ledger (%s)" % L.scrub("%s: %s" % (type(e).__name__, e))[:300])
        return 1
    probs = D.db_status_problems(st)
    if args.json:
        _out(json.dumps(dict(st, problems=probs), ensure_ascii=False, indent=1))
    else:
        _out("schema %s: %s" % (st["schema"], "owned by %s" % st["schema_owner"] if st["schema_owner"] else "does not exist"))
        for t, ok in st["tables"].items():
            _out("  %-36s %s  harness_ro can read: %s" % (t, "✅" if ok else "❌ not created", st["ro_select"].get(t)))
        _out("  schema version: %s (this release writes %d)" % (st["version"], L.SCHEMA_VERSION))
        for p in probs:
            _out("  ⚠ " + p)
    return 1 if probs else 0


def dispatch(args) -> int:
    sub = getattr(args, "ledger_cmd", None)
    if sub == "status":
        return cmd_status(args)
    if sub == "flush":
        return cmd_flush(args)
    if sub == "show":
        return cmd_show(args)
    if sub == "migrate-local":
        return cmd_migrate(args)
    if sub == "db":
        if getattr(args, "db_cmd", None) == "init":
            return cmd_db_init(args)
        if getattr(args, "db_cmd", None) == "status":
            return cmd_db_status(args)
    return 2
