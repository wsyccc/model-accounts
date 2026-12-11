# -*- coding: utf-8 -*-
"""Implementation of `model-accounts codex|api|credit …` (argument table in `cli.build_parser`; design docs
`docs/design/accounts.md` §5, `docs/design/codex.md` §7, `docs/design/legs.md` §6–7).

Exit codes: 0 success; 1 not done (reason on stderr); 2 usage error; `EX_WAIT` (75) = `codex pick` has no usable account right
now (stderr states the earliest time and why for each account).
⛔ No output ever contains a key / token: the paid tier's full env goes only through `--env-file` (0600, `envout`); keys are
printed only as the first 8 hex digits of their sha256.
"""
from __future__ import annotations

import getpass
import json
import os
import sys
import time
from datetime import datetime, timezone
from typing import Optional

#: Exit code for "no usable account right now" (= sysexits EX_TEMPFAIL, same as codex_auto): glue code uses it to decide
#: whether to wait or report.
EX_WAIT = 75


def _out(s: str) -> None:
    sys.stdout.write(s + "\n")


def _err(s: str) -> None:
    sys.stderr.write(s + "\n")


def _fmt(ts) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "?"


# ───────────────────────── codex ─────────────────────────
def cmd_codex_pick(args) -> int:
    from model_accounts import codexpool as P  # noqa: PLC0415
    from model_accounts import envout  # noqa: PLC0415
    res = P.pick(caller=args.caller, allow_paid=not args.no_paid, avoid=tuple(args.avoid or ()), no_keys=args.no_keys,
                 subscription_only=bool(args.print_home))
    if isinstance(res, P.Wait):
        if args.json:
            _out(json.dumps(res.public(), ensure_ascii=False, indent=1))
        _err("[codex pick] no usable codex account right now; earliest available at %s" % _fmt(res.until))
        for k, v in sorted(res.reasons.items()):
            _err("  %s: %s" % (k, v))
        return EX_WAIT
    if args.print_home:
        _out(res.home)
        _err("[codex pick] %s (%s)" % (res.account, res.why))
        return 0
    try:
        envout.deliver(res.full_env(), args.env_file or "", tag="[codex pick]", err=sys.stderr)
    except envout.EnvFileError as e:
        _err("[codex pick] env was not handed over (%s) -- do not treat this as picked" % e)
        return 1
    if args.json:
        _out(json.dumps(res.public(), ensure_ascii=False, indent=1, default=str))
    else:
        _out("ACCOUNT=%s" % res.account)
        _out("TIER=%s" % res.tier)
        _err("[codex pick] %s" % res.why)
    return 0


def cmd_codex_report(args) -> int:
    from model_accounts import codexpool as P  # noqa: PLC0415
    outcome = "ok" if args.ok else "limited" if args.limited else "auth_failed"
    text = ""
    if args.text_file:
        with open(args.text_file, encoding="utf-8", errors="replace") as fh:
            text = fh.read()[-20000:]
    from model_accounts import apikeys as K  # noqa: PLC0415
    try:
        res = P.report(args.account, outcome, text=text, key_sha=args.key_sha)
    except K.StateUnreadable as e:
        _err("[codex report] %s" % e)
        return 1
    except ValueError as e:
        _err("[codex report] %s" % e)
        return 2
    if args.json:
        _out(json.dumps(res, ensure_ascii=False, indent=1))
    else:
        _out("%s %s → %s%s" % (res["account"], outcome, res["action"],
                               ", until %s" % _fmt(res.get("until")) if res.get("until") else ""))
    return 1 if res.get("error") else 0


def cmd_codex_status(args) -> int:
    from model_accounts import codexpool as P  # noqa: PLC0415
    rows = P.status()
    if args.json:
        _out(json.dumps(rows, ensure_ascii=False, indent=1))
        return 0
    for r in rows:
        _out("%-18s %-9s %s%s" % (r["account"], r["state"] or "-", r["reason"] or ("no credentials" if not r["logged_in"] else "?"),
                                  "; cooling down until %s" % _fmt(r["cooldown_until"]) if r["cooldown_until"] else ""))
    return 0


# ───────────────────────── agy ─────────────────────────
def cmd_agy_pick(args) -> int:
    from model_accounts import agypool as G  # noqa: PLC0415
    from model_accounts import codexpool as P  # noqa: PLC0415
    from model_accounts import envout  # noqa: PLC0415
    res = G.pick(caller=args.caller, allow_paid=not args.no_paid, no_keys=args.no_keys)
    if isinstance(res, P.Wait):
        if args.json:
            _out(json.dumps(res.public(), ensure_ascii=False, indent=1))
        _err("[agy pick] neither agy login nor key is usable right now; earliest %s" % _fmt(res.until))
        for k, v in sorted(res.reasons.items()):
            _err("  %s: %s" % (k, v))
        return EX_WAIT
    try:
        envout.deliver(res.full_env(), args.env_file or "", tag="[agy pick]", err=sys.stderr)
    except envout.EnvFileError as e:
        _err("[agy pick] env was not handed over (%s) -- do not treat this as picked" % e)
        return 1
    if args.json:
        _out(json.dumps(res.public(), ensure_ascii=False, indent=1, default=str))
    else:
        _out("ACCOUNT=%s" % res.account)
        _out("TIER=%s" % res.tier)
        _err("[agy pick] %s" % res.why)
    return 0


def cmd_agy_report(args) -> int:
    from model_accounts import agypool as G  # noqa: PLC0415
    outcome = "ok" if args.ok else "limited" if args.limited else "auth_failed"
    text = ""
    if args.text_file:
        with open(args.text_file, encoding="utf-8", errors="replace") as fh:
            text = fh.read()[-20000:]
    try:
        res = G.report(args.account, outcome, text=text, key_sha=args.key_sha)
    except Exception as e:  # noqa: BLE001
        _err("[agy report] not recorded: %s" % type(e).__name__)
        return 1
    _out(json.dumps(res, ensure_ascii=False) if args.json else "%s %s → %s" % (res["account"], outcome, res["action"]))
    return 1 if res.get("error") else 0


# ───────────────────────── api (paid keys) ─────────────────────────
def cmd_api_key_status(args) -> int:
    from model_accounts import apikeys as K  # noqa: PLC0415
    st = K.load()
    rows, rc = [], 0
    for acct, sp in K.KEYS.items():
        row = {"account": acct, "row": sp.row, "family": sp.family, "present": None, "sha8": "", "blocked": ""}
        try:
            key = K.fetch(acct)
            row["present"] = bool(key)
            row["sha8"] = K.sha8(key) if key else ""
            row["blocked"] = K.blocked(acct, key_sha=row["sha8"], state=st)
        except Exception as e:  # noqa: BLE001
            row["error"] = K.scrub("%s: %s" % (type(e).__name__, e))[:200]
            rc = 1
        rows.append(row)
    if args.json:
        _out(json.dumps(rows, ensure_ascii=False, indent=1))
        return rc
    for r in rows:
        state = ("unreadable: %s" % r["error"]) if r.get("error") else ("missing (not entered yet)" if not r["present"] else
                                                                   "sha256 %s…" % r["sha8"])
        _out("%-22s %-24s %s%s" % (r["account"], r["row"], state, "; %s" % r["blocked"] if r["blocked"] else ""))
    return rc


def cmd_api_put_key(args) -> int:
    from model_accounts import apikeys as K  # noqa: PLC0415
    try:
        K.spec(args.account)
    except KeyError as e:
        _err("[api put-key] %s" % e.args[0])
        return 2
    if sys.stdin.isatty():
        key = getpass.getpass("Paste the key for %s (not echoed): " % args.account).strip()
    else:
        key = sys.stdin.read().strip()
    try:
        meta = K.put(args.account, key)
    except ValueError as e:      # bad shape (this package) or a ValueError from the host secret_put: always scrub the text (⛔ never trust it to be key-free)
        _err("[api put-key] not written: %s" % K.scrub(str(e), key)[:300])
        return 2
    except Exception as e:  # noqa: BLE001
        _err("[api put-key] not written to the NAS: %s" % K.scrub("%s: %s" % (type(e).__name__, e), key)[:300])
        return 1
    _out("written %s (%s): sha256 %s… · rev %s" % (meta["account"], meta["row"], meta["sha8"], meta.get("rev")))
    return 0


def cmd_api_clear_limit(args) -> int:
    from model_accounts import apikeys as K  # noqa: PLC0415
    try:
        had = K.clear_limit(args.account)
    except KeyError as e:
        _err("[api clear-limit] %s" % e.args[0])
        return 2
    except K.StateUnreadable as e:
        _err("[api clear-limit] %s" % e)
        return 1
    _out("%s: %s" % (args.account, "account-limit block cleared" if had else "was not blocked"))
    return 0


# ───────────────────────── credit ─────────────────────────
def _day(s: str) -> Optional[float]:
    """`YYYY-MM-DD` (at 00:00 UTC) or epoch seconds -> epoch; empty -> None. Unrecognized -> ValueError."""
    s = str(s or "").strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        pass
    return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()


def _money(v) -> str:
    return "?" if v is None else "%.2f" % v


def default_lot(kind: str, expires_at: Optional[float], cycle_day: Optional[int]) -> str:
    """Lot name when `--lot` is not given (same key, same kind, same expiry day = same lot; recurring grants are keyed by
    cycle day). Pure function."""
    if cycle_day:
        return "%s-monthly-%02d" % (kind, cycle_day)
    if expires_at:
        return "%s-%s" % (kind, time.strftime("%Y%m%d", time.gmtime(expires_at)))
    return kind


def _flush_now(cli) -> dict:
    from model_accounts import ledgerdb as D  # noqa: PLC0415
    return D.flush(cli)


def cmd_credit_set(args) -> int:
    from model_accounts import apikeys as K  # noqa: PLC0415
    from model_accounts import ledger as L  # noqa: PLC0415
    try:
        K.spec(args.account)
        expires, starts = _day(args.expires), _day(args.starts)
        lot = args.lot or default_lot(args.kind, expires, args.cycle_day)
        rec = L.credit_rec(args.account, lot=lot, kind=args.kind, source=args.source, at=time.time(),
                           caller="model-accounts credit set", amount=args.amount, balance=args.balance,
                           currency=args.currency, starts_at=starts, expires_at=expires, cycle_day=args.cycle_day,
                           status="active", note=args.note or "")
    except (KeyError, ValueError) as e:
        _err("[credit set] %s" % (e.args[0] if e.args else e))
        return 2
    return _commit_credit([rec], "credit set", args)


def cmd_credit_clear(args) -> int:
    from model_accounts import apikeys as K  # noqa: PLC0415
    from model_accounts import ledger as L  # noqa: PLC0415
    try:
        K.spec(args.account)
        rec = L.credit_rec(args.account, lot=args.lot, kind=args.kind, source="manual", at=time.time(),
                           caller="model-accounts credit clear", status="cleared", note=args.note or "cleared by owner")
    except (KeyError, ValueError) as e:
        _err("[credit clear] %s" % (e.args[0] if e.args else e))
        return 2
    return _commit_credit([rec], "credit clear", args)


def _still_queued(uids) -> int:
    """How many of these records are still on this machine (pending / half-sent / waiting for a DB upgrade / rejected)."""
    from model_accounts import ledger as L  # noqa: PLC0415
    d = L.outbox_dir()
    left = 0
    for name in (L.OUTBOX, L.INFLIGHT, L.HELD, L.REJECTED):
        recs, _bad = L.parse_lines(L.read_lines(os.path.join(d, name)))
        left += sum(1 for r in recs if r.get("uid") in uids)
    return left


def _commit_credit(recs, tag: str, args) -> int:
    """Record into the local queue -> flush right away -> verify **these records** actually left this machine -> refresh the
    local mirror. Not sent to the NAS -> rc 1 (records stay queued and the next flush resends them, ⛔ nothing is lost).
    ⚠ flush returning ok is not enough: another flush currently sending (busy) also returns ok, and that one did not send ours."""
    import secrets  # noqa: PLC0415
    from model_accounts import credit as C  # noqa: PLC0415
    from model_accounts import ledger as L  # noqa: PLC0415
    from model_accounts import ledgercli  # noqa: PLC0415
    recs = [dict(r, uid=secrets.token_hex(12)) for r in recs]
    uids = {r["uid"] for r in recs}
    n = L.record(recs)
    if n != len(recs):
        _err("[%s] not recorded in the local queue (see `model-accounts ledger status`)" % tag)
        return 1
    try:
        cli = ledgercli._cli()
        res = _flush_now(cli)
    except Exception as e:  # noqa: BLE001
        _err("[%s] recorded in the local queue, but not sent to the NAS this time (%s); the next flush will resend" % (tag, L.scrub(str(e))[:200]))
        return 1
    left = _still_queued(uids)
    if left:
        _err("[%s] recorded in the local queue, but %d record(s) not yet sent to the NAS (flush: %s %s); the next flush will resend" % (
            tag, left, res.get("kind") or ("ok" if res.get("ok") else "?"), res.get("error") or ""))
        return 1
    try:
        C.sync(cli)
    except Exception as e:  # noqa: BLE001
        _err("[%s] written to the NAS; local credit mirror not refreshed (%s), it will refresh after the next flush" % (tag, type(e).__name__))
    for r in recs:
        _out("%s %s: %s (%s)%s" % (r["account"], r["lot"], r["status"], r["credit_kind"],
                                 "" if r.get("balance") is None else " balance %.2f %s" % (r["balance"], r["currency"])))
    return 0


def cmd_credit_list(args) -> int:
    """Every lot of every key in the ledger + the current verdict (estimated balance / expiry / whether it is being used
    early). Connects to the database (host)."""
    from model_accounts import apikeys as K  # noqa: PLC0415
    from model_accounts import credit as C  # noqa: PLC0415
    from model_accounts import ledgerdb as D  # noqa: PLC0415
    from model_accounts import ledgercli  # noqa: PLC0415
    now = time.time()
    try:
        cli = ledgercli._cli()
        lots = D.read_credits(cli)
        spends = D.read_usage_spend(cli, accounts=list(K.KEYS), since=now - 400 * C.DAY)
    except Exception as e:  # noqa: BLE001
        _err("[credit list] cannot read the ledger (%s)" % type(e).__name__)
        return 1
    st = K.load()
    views = []
    for fam in K.FAMILIES:
        accts = [k.account for k in K.keys_of(fam)]
        hits = {a: float(st[a]["limit_at"]) for a in accts if (st.get(a) or {}).get("limit_at")}
        views += C.paid_order(accts, lots, spends, now, limit_hits=hits)
    other = [x for x in lots if x.get("credit_kind") not in ("gift", "purchased", "postpaid")]
    if args.json:
        clean = [{k: v for k, v in x.items() if k != "sort"} for x in views]      # sort may be inf (not valid JSON)
        _out(json.dumps({"keys": clean, "other_lots": other}, ensure_ascii=False, indent=1, default=str, allow_nan=False))
        return 0
    for v in views:
        _out("%-22s tier %s%s: %s" % (v["account"], v["tier"] or "-", " (in early use)" if v["promote"] else "",
                                       v["reason"]))
        for j in v["judged"]:
            _out("    %-24s face %s · used %s · left %s (%s %s, %s) · expires %s · next grant %s · %s" % (
                j["lot"], _money(j.get("face")), _money(j.get("used")), _money(j.get("est")), j.get("remaining_basis") or "?",
                j.get("source") or "?", _fmt(j.get("reported_at")), _fmt(j["expires_at"]),
                _fmt(j.get("next_grant_at")) if j.get("next_grant_at") else "not a monthly grant", j["reason"]))
    for x in other:
        _out("%-22s %-24s %s %s expires %s" % (x.get("account"), x.get("lot"), x.get("credit_kind"), x.get("status"),
                                          _fmt(x.get("expires_at"))))
    return 0


def cmd_credit_sync(args) -> int:
    from model_accounts import credit as C  # noqa: PLC0415
    from model_accounts import ledgercli  # noqa: PLC0415
    try:
        res = C.sync(ledgercli._cli())
    except Exception as e:  # noqa: BLE001
        _err("[credit sync] not refreshed (%s)" % type(e).__name__)
        return 1
    _out(json.dumps(res, ensure_ascii=False) if args.json else "local credit mirror: %d lot(s), %d spend record(s) -> %s" % (
        res["lots"], res["spends"], res["path"]))
    return 0


# ───────────────────────── quota ─────────────────────────
def cmd_quota_board(args) -> int:
    from model_accounts import ledgercli  # noqa: PLC0415
    from model_accounts import quotaboard as QB  # noqa: PLC0415
    try:
        b = QB.load(ledgercli._cli())
    except Exception as e:  # noqa: BLE001
        _err("[quota board] cannot read the ledger (%s) -- ⛔ this is NOT \"no quota data\"" % type(e).__name__)
        return 1
    if args.json:
        _out(json.dumps(b, ensure_ascii=False, indent=1, default=str))
        return 0
    for name, c in sorted(b["collectors"].items()):
        _out("collector %-26s %s last ok %s%s" % (name, "ok" if c.get("ok") else "failed", _fmt(c.get("last_ok_at")),
                                          ": %s" % c.get("error") if c.get("error") else ""))
    for a, v in sorted(b["accounts"].items()):
        _out(a)
        for w, x in sorted(v["windows"].items()):
            val = "%.1f%%" % x["used_pct"] if x.get("used_pct") is not None else "—(%s)" % x.get("null_reason")
            _out("  %-16s %s resets %s · %s@%s %s%s" % (w, val, _fmt(x.get("resets_at")), x.get("source"), x.get("host"),
                                                 _fmt(x.get("captured_at")),
                                                 " ⚠ %s" % x["stale_reason"] if x.get("stale_reason") else ""))
        if v.get("credit_est"):
            _out("  credit: %s" % v["credit_est"]["reason"])
    return 0


def cmd_quota_collect(args) -> int:
    from model_accounts import collect as CO  # noqa: PLC0415
    from model_accounts import ledgercli  # noqa: PLC0415
    try:
        cli = ledgercli._cli()
    except Exception as e:  # noqa: BLE001 -- host did not inject pgcli: still read (no voucher redemption, no Claude probe), report the ledger half as failed
        cli = None
        _err("[quota collect] no database client (%s): this tick is read-only, the ledger is not written" % type(e).__name__)
    from model_accounts import ledger as L  # noqa: PLC0415
    rep = L.scrub(CO.tick(cli, only=tuple(args.only or ()), dry_run=bool(args.dry_run or cli is None)))
    rc = CO.tick_rc(rep) if cli is not None else 1
    if args.json:
        _out(json.dumps(dict(rep, rc=rc), ensure_ascii=False, indent=1, default=str))
        return rc
    for src, c in rep["collectors"].items():
        _out("%-6s %s%s" % (src, "ok" if c["ok"] else "failed", ": %s" % c["error"] if c["error"] else ""))
        for k, v in sorted(((c.get("detail") or {}).get("accounts") or {}).items()):
            if isinstance(v, dict) and "reason" in v:
                _out("    %s %s: %s" % (k, "probed" if v.get("probe") else "not probed", v["reason"]))
        for v in (c.get("detail") or {}).get("vouchers") or []:
            _out("    " + CO.voucher_log_line(v))
    fl = rep.get("flush")
    if fl:
        _out("ledger: recorded %s, flush %s%s" % (rep.get("written"), "drained" if fl.get("ok") else "not drained",
                                         ": %s %s" % (fl.get("kind"), fl.get("error")) if not fl.get("ok") else ""))
    return rc


def cmd_quota_voucher_release(args) -> int:
    from model_accounts import codexauto as A  # noqa: PLC0415
    from model_accounts import collect as CO  # noqa: PLC0415
    from model_accounts import ledger as L  # noqa: PLC0415
    from model_accounts import ledgercli  # noqa: PLC0415
    names = [a.name for a in A.parse_accounts()]
    if args.account not in names:
        _err("[voucher-release] unknown codex account %r (registered: %s)" % (args.account, ", ".join(names)))
        return 2
    now = time.time()
    try:
        ok = CO._claim(ledgercli._cli(), L.event_rec("voucher.release", at=now, caller="model-accounts quota voucher-release",
                                                     account=L.codex_id(args.account), detail={"by": "owner"}),
                       "voucher-release:%s:%d" % (args.account, int(now)))
    except Exception as e:  # noqa: BLE001
        _err("[voucher-release] not written to the ledger (%s): not released" % type(e).__name__)
        return 1
    _out("%s: %s" % (args.account, "released (auto-redeemed by the rules from the next tick)" if ok
                                    else "not written (duplicate within the same second? run again)"))
    return 0 if ok else 1


def cmd_quota_statusline(args) -> int:
    from model_accounts import statusline as S  # noqa: PLC0415
    return S.main(["--inner", args.inner] if args.inner else [])


def cmd_quota_statusline_install(args) -> int:
    from model_accounts import ledger as L  # noqa: PLC0415
    from model_accounts import statusline as S  # noqa: PLC0415
    if S.MARK not in args.command:
        _err("[statusline-install] --command must contain %r (the installer uses it to recognize its own install; otherwise a rerun "
             "wraps twice and cannot be uninstalled)" % S.MARK)
        return 2
    rows = [L.scrub(S.install(d, args.command, uninstall=args.uninstall, unwrap_gideon=args.unwrap_gideon,
                              dry_run=args.dry_run))
            for d in args.config_dir]                     # the original command might contain a credential-shaped string: scrub before printing
    # a missing config directory is skipped, not an error (decided by the directory itself, not by the problem text)
    rc = 1 if any(r["problem"] and os.path.isdir(r["config_dir"]) for r in rows) else 0
    if args.json:
        _out(json.dumps(rows, ensure_ascii=False, indent=1))
        return rc
    for r in rows:
        _out("%s: %s" % (r["config_dir"], r["problem"] or ("changed (backup %s)" % r["backup"] if r["changed"] and r["backup"]
                                                           else "would change" if r["changed"] else "no change needed")))
        if r["changed"]:
            _out("    old: %s\n    new: %s" % (r["before"], r["after"]))
    return rc


DISPATCH = {
    ("quota", "board"): cmd_quota_board, ("quota", "collect"): cmd_quota_collect,
    ("quota", "statusline"): cmd_quota_statusline, ("quota", "statusline-install"): cmd_quota_statusline_install,
    ("quota", "voucher-release"): cmd_quota_voucher_release,
    ("agy", "pick"): cmd_agy_pick, ("agy", "report"): cmd_agy_report,
    ("codex", "pick"): cmd_codex_pick, ("codex", "report"): cmd_codex_report, ("codex", "status"): cmd_codex_status,
    ("api", "key-status"): cmd_api_key_status, ("api", "put-key"): cmd_api_put_key,
    ("api", "clear-limit"): cmd_api_clear_limit,
    ("credit", "list"): cmd_credit_list, ("credit", "set"): cmd_credit_set, ("credit", "clear"): cmd_credit_clear,
    ("credit", "sync"): cmd_credit_sync,
}


def dispatch(group: str, sub: Optional[str], args) -> int:
    fn = DISPATCH.get((group, sub or ""))
    if fn is None:
        return 2
    return fn(args)
