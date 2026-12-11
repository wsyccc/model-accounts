# -*- coding: utf-8 -*-
"""model_accounts.collect -- one tick of the quota-reporting scheduled job (every 2 minutes on server; `model-accounts quota collect`).

Spec: `docs/design/quota.md` §3-5 (dev-harness design `docs/design/model-accounts.md` §13.3 / §13.3a / §13.6; design decision: numbers must be live and complete,
"use their APIs or code wherever possible, with the latest quota reported by each machine as the fallback").

## What one tick does (the three providers are independent: one failing read only marks that collector "failed + raw error", the others still read)
- **codex** (X1): one zero-token `account/rateLimits/read` per account with credentials -> readings (`ledgermirror.codex_quota`) + reset vouchers / workspace credits
  (ledger `credit`) -> vouchers are redeemed when `voucher.decide` says so (claim first, then redeem, verify a few seconds later, DM the owner).
- **agy** (A1): `agy -p /usage` + `/credits` (`--output-format json`; zero quota cost, measured `num_turns 0`) -> readings (`parse_agy_usage`) + AI credits.
  `GEMINI_API_KEY` is stripped from env before running (with it agy uses key identity and `/usage` exits 2). A reply with `num_turns != 0` -> failed (reading quota must never spend quota).
- **claude** (C2): subscription accounts with a setup-token on this machine, through the window gate (`windowgate.decide`, evidence read live from the ledger; **ledger unreadable = undecidable = no probe this tick**)
  -> quota-header probe (`balance._quota_request`) -> readings + limit / allow (`ledgermirror.claude_probe`, call site `collect.claude`).
- Readings, credits and collector status (`ledger.collector_rec`) all go into the local outbox, then flush immediately (server can reach the NAS; no need to wait for the scheduled flush).
- **credit**: each lot of each key gets reminders from `credit.judge` (design §2.5: expiring soon with balance left / balance stale while in use / reached the safety margin) -> at most one DM per lot per kind per day
  (claim-key dedup: sent once across four machines and two projects). Needs to read the ledger; unreadable -> this provider is marked failed.
- `dry_run`: read and decide only (quota is really read -- reading is free; the Claude probe is **not** sent either), no ledger writes, no redemption, no DMs.

Local state (when the collector last probed each Claude account, used for the window-gate cadence): `state/model-accounts-collect.json` under the host root (env `MODEL_ACCOUNTS_COLLECT_STATE`).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from model_accounts import codexauto as A
from model_accounts import codexquota as CQ
from model_accounts import ledger as L
from model_accounts import ledgermirror as M
from model_accounts import voucher as V
from model_accounts import windowgate as W

SOURCES = ("claude", "codex", "agy", "credit")
#: Second half of the collector name (`<machine>:<this>` in the ledger `collector` table; the board finds the primary source's collector by it, `quotaboard.COLLECTOR_OF_SOURCE`).
COLLECTOR_SUFFIX = {"claude": "claude-probe", "codex": "codex-read", "agy": "agy-usage", "credit": "credit-remind"}
CALLER = {"claude": "collect.claude", "codex": "collect.codex", "agy": "collect.agy", "credit": "collect.credit"}
#: DM class for credit reminders; at most one reminder per lot per kind per day (claim key `credit-remind:<account>:<lot>:<kind>:<UTC day>`).
CREDIT_NOTIFY_KIND = "credit_reminder"
AGY_TIMEOUT_S = 40
CLAUDE_PROBE_TIMEOUT_S = 30
#: DM class for voucher redemption (recognized by the host's `notifier.should_dm`).
NOTIFY_KIND = "codex_voucher_redeemed"
NOTIFY_TIMEOUT_S = 20
STATE_ENV = "MODEL_ACCOUNTS_COLLECT_STATE"
STATE_NAME = "model-accounts-collect.json"
#: agy `/usage` group / window -> ledger window name (`7d@gemini` ..., same notation as codex's `7d@<limitId>`).
AGY_GROUPS = {"Gemini Models": "gemini", "Claude and GPT models": "claude_gpt"}
AGY_WINDOWS = {"weekly": "7d", "5h": "5h"}
#: How far back to look at ledger events (the 24-hour voucher cap + whether work is pending recently).
EVENT_LOOKBACK_S = 86400


def _run(argv: Sequence[str], env: Mapping[str, str]) -> dict:
    try:
        p = subprocess.run(list(argv), env=dict(env), capture_output=True, text=True, timeout=AGY_TIMEOUT_S,
                           stdin=subprocess.DEVNULL, cwd=tempfile.gettempdir())
    except (OSError, subprocess.SubprocessError) as e:
        return {"rc": None, "stdout": "", "stderr": "%s: %s" % (type(e).__name__, e)}
    return {"rc": p.returncode, "stdout": p.stdout, "stderr": p.stderr}


def _claude_request(account: str, token: str) -> dict:
    from model_accounts import balance as B  # noqa: PLC0415
    return B._quota_request(account, token, model=B.DEFAULT_PROBE_MODEL, timeout=CLAUDE_PROBE_TIMEOUT_S)


def _notify(text: str, kind: str = NOTIFY_KIND) -> dict:
    """DM the owner (host slot `notifier`: if the class says no DM, nothing is sent). Never raises."""
    try:
        from model_accounts import host as _host  # noqa: PLC0415
        n = _host.get("notifier")
        if not n.should_dm(kind):
            return {"ok": True, "via": "", "why": "class does not DM"}
        out = n.lark(n.stamp(text), timeout=NOTIFY_TIMEOUT_S)
        return {"ok": out is not False and not (isinstance(out, dict) and out.get("ok") is False), "via": "lark", "why": ""}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "via": "", "why": "%s: %s" % (type(e).__name__, e)}


@dataclass
class Deps:
    """IO seams (tests swap in fakes; production uses the defaults)."""
    codex_read: Callable[[str], dict] = CQ.read_account
    agy_run: Callable[[Sequence[str], Mapping[str, str]], dict] = _run
    claude_request: Callable[[str, str], dict] = _claude_request
    consume: Callable[[str, str], dict] = V.consume
    notify: Callable[..., dict] = _notify
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.time
    accounts: Optional[Callable[[], List[A.Account]]] = None
    agy_bin: Optional[Callable[[], str]] = None
    claude_accounts: Optional[Callable[[], List[str]]] = None
    token_of: Optional[Callable[[str], str]] = None
    extra: Dict[str, object] = field(default_factory=dict)


def machine_slug() -> str:
    """Machine part of the collector name (`ledger._COLLECTOR_RE` only accepts lowercase alphanumerics and `_.-`)."""
    return re.sub(r"[^a-z0-9_.-]+", "-", L.machine().lower()).strip("-")[:40] or "unknown"


# ───────────────────────── agy(A1)─────────────────────────
def parse_agy_usage(stdout: str) -> dict:
    """Output of `agy -p /usage --output-format json` -> `{ok, readings, error}`; readings = `[{window, used_pct, resets_at,
    remaining_fraction, group, bucket}]`. Pure function. `num_turns` other than 0 = this quota read started a turn (spent quota) -> failed."""
    try:
        doc = json.loads(stdout or "")
    except ValueError:
        return {"ok": False, "readings": [], "error": "output is not JSON: %s" % (stdout or "").strip()[-200:]}
    if not isinstance(doc, dict):
        return {"ok": False, "readings": [], "error": "output is not a JSON object"}
    if doc.get("num_turns") not in (0, None) or ((doc.get("usage") or {}).get("total_tokens") or 0) != 0:
        return {"ok": False, "readings": [], "error": "the quota read started a turn (num_turns=%r): agy behavior changed, disable this read path" % doc.get("num_turns")}
    groups = (((doc.get("command") or {}).get("data") or {}).get("groups")) or []
    out = []
    for g in groups if isinstance(groups, list) else []:
        gname = AGY_GROUPS.get(str((g or {}).get("name") or ""))
        if not gname:
            continue
        for b in g.get("buckets") or []:
            win = AGY_WINDOWS.get(str((b or {}).get("window") or ""))
            if not win:
                continue
            rem = b.get("remaining_fraction")
            ok = isinstance(rem, (int, float)) and not isinstance(rem, bool) and 0 <= rem <= 1
            ra = _iso(b.get("reset_time"))
            out.append({"window": "%s@%s" % (win, gname), "used_pct": round((1 - float(rem)) * 100, 2) if ok else None,
                        "remaining_fraction": rem if ok else None, "resets_at": ra if ra and ra > 86400 else None,
                        "group": g.get("name"), "bucket": b.get("id")})
    if not out:
        return {"ok": False, "readings": [], "error": "no recognized quota group in the output (did agy change the /usage shape?)"}
    return {"ok": True, "readings": out, "error": ""}


def parse_agy_credits(stdout: str) -> Optional[float]:
    try:
        doc = json.loads(stdout or "")
        v = ((doc.get("command") or {}).get("data") or {}).get("remaining_credits")
    except (ValueError, AttributeError):
        return None
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else None


def _iso(s) -> Optional[float]:
    try:
        return datetime.strptime(str(s), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def collect_agy(deps: Deps, *, now: float) -> Tuple[List[dict], bool, str, dict]:
    from model_accounts import agyauto  # noqa: PLC0415
    binary = (deps.agy_bin or agyauto.agy_binary)()
    if not binary:
        return [], False, "agy is not installed on this machine (executable not found)", {}
    env = {k: v for k, v in os.environ.items() if k != "GEMINI_API_KEY"}
    u = deps.agy_run([binary, "-p", "/usage", "--output-format", "json"], env)
    if u.get("rc") != 0:
        return [], False, "agy /usage rc=%s:%s" % (u.get("rc"), (u.get("stderr") or u.get("stdout") or "")[-200:]), {}
    got = parse_agy_usage(u.get("stdout") or "")
    if not got["ok"]:
        return [], False, got["error"], {}
    recs = [L.quota_rec(L.AGY_ACCOUNT, window=r["window"], source="A1", at=now, caller=CALLER["agy"], used_pct=r["used_pct"],
                        null_reason="" if r["used_pct"] is not None else "agy gave no remaining fraction for this cell",
                        resets_at=r["resets_at"], identity="agy-login",
                        raw={"remaining_fraction": r["remaining_fraction"], "group": r["group"], "bucket": r["bucket"]})
            for r in got["readings"]]
    c = deps.agy_run([binary, "-p", "/credits", "--output-format", "json"], env)
    credits = parse_agy_credits(c.get("stdout") or "") if c.get("rc") == 0 else None
    err = ""
    if credits is None:
        err = "agy /credits unreadable (rc=%s)" % c.get("rc")
    else:
        recs.append(L.credit_rec(L.AGY_ACCOUNT, lot="ai-credits", kind="ai_credits", source="agy_cli", at=now,
                                 caller=CALLER["agy"], balance=credits, currency="credits"))
    return recs, not err, err, {"windows": len(got["readings"]), "ai_credits": credits}


# ───────────────────────── codex (X1) + reset vouchers ─────────────────────────
def voucher_recs(name: str, vouchers: Sequence[Mapping], *, now: float) -> List[dict]:
    """Each reset voucher -> one ledger `credit` lot (lot id = voucher id; not available -> used, past its expiry -> expired)."""
    out = []
    for v in vouchers:
        exp = v.get("expires_at")
        st = "active" if v.get("status") == "available" else "used"
        if exp and exp <= now and st == "active":
            st = "expired"
        out.append(L.credit_rec(L.codex_id(name), lot=str(v["id"])[-96:], kind="reset_voucher", source="app_server", at=now,
                                caller=CALLER["codex"], status=st, amount=1.0, balance=1.0 if st == "active" else 0.0,
                                currency="credits", starts_at=v.get("granted_at"), expires_at=exp,
                                note=str(v.get("title") or "")))
    return out


def workspace_rec(name: str, result: Optional[Mapping], *, now: float) -> List[dict]:
    rl = (result or {}).get("rateLimits") if isinstance(result, Mapping) else None
    box = (rl or {}).get("credits") if isinstance(rl, Mapping) else None
    if not isinstance(box, Mapping):
        return []
    bal = box.get("balance")
    bal = float(bal) if isinstance(bal, (int, float)) and not isinstance(bal, bool) and bal >= 0 else None
    return [L.credit_rec(L.codex_id(name), lot="workspace", kind="workspace_credits", source="app_server", at=now,
                         caller=CALLER["codex"], balance=bal, currency="credits",
                         detail={"has_credits": box.get("hasCredits"), "unlimited": box.get("unlimited")})]


def collect_codex(deps: Deps, *, now: float, cli, ledger_ok: bool, events: Sequence[Mapping],
                  dry_run: bool) -> Tuple[List[dict], bool, str, dict]:
    accts = (deps.accounts or A.parse_accounts)()
    recs: List[dict] = []
    errs: List[str] = []
    reads: Dict[str, dict] = {}
    for a in accts:
        reads[a.name] = {"parsed": None, "vouchers": [], "home": a.home}     # present even when unreadable: the voucher rules need to know "undecidable"
        if not a.logged_in:
            errs.append("%s has no usable credentials" % a.name)
            recs.append(L.quota_rec(L.codex_id(a.name), window="all", source="X1", at=now, caller=CALLER["codex"],
                                    used_pct=None, null_reason="no usable credentials on this machine (the NAS-hosted copy expired / was not fetched)"))
            continue
        r = deps.codex_read(a.home)
        ok = bool(r.get("ok"))
        parsed = CQ.parse_rate_limits(r.get("result")) if ok else None
        recs += M.codex_quota(a.name, parsed, ok=ok and parsed is not None, error=str(r.get("error") or ""), read_at=now,
                              caller=CALLER["codex"])
        if not ok or parsed is None:
            errs.append("%s unreadable: %s" % (a.name, str(r.get("error") or "no quota returned")[:120]))
            continue
        vs = V.vouchers_of(r.get("result"))
        recs += voucher_recs(a.name, vs, now=now) + workspace_rec(a.name, r.get("result"), now=now)
        reads[a.name].update(parsed=parsed, vouchers=vs)
    detail: Dict[str, object] = {"accounts": {L.codex_id(n): {"vouchers": len([v for v in d["vouchers"]
                                                                                 if v["status"] == "available"])}
                                              for n, d in reads.items() if d["parsed"] is not None}}
    more, vdetail = _vouchers(deps, reads, now=now, cli=cli, ledger_ok=ledger_ok, events=events, dry_run=dry_run)
    recs += more
    detail["vouchers"] = vdetail
    errs += [v["why"] for v in vdetail if v.get("action") == "notify_failed"]
    for n, d in reads.items():
        detail["accounts"].setdefault(L.codex_id(n), {})["ok"] = d["parsed"] is not None      # type: ignore[union-attr]
    return recs, not errs, ";".join(errs), detail


#: How long after a claim without a result (process killed mid-redemption) the same machine may resume (same idempotencyKey: the server redeems at most once).
RESUME_AFTER_S = 600
DONE_PREFIX = "voucher-done:"
FAILED_PREFIX = "voucher-failed:"


def voucher_history(events: Sequence[Mapping]) -> List[dict]:
    """Ledger events -> the `{account, at, kind, voucher}` that `voucher.bounded` needs: claims (written to the DB synchronously before redeeming), failures (written synchronously), owner releases. Pure function."""
    kinds = {"voucher.claim": "claim", "voucher.failed": "failed", "voucher.release": "release"}
    return [{"account": str(e.get("account") or "").split(":", 1)[-1], "at": e.get("at"), "kind": kinds[e["name"]],
             "voucher": str((e.get("detail") or {}).get("voucher") or "")}
            for e in events if e.get("name") in kinds]


def _may_resume(cli, vid: str, *, now: float) -> str:
    """The claim key is already taken: may we resume -> reason (empty = no: someone else is redeeming / just claimed / already has a result)."""
    from model_accounts import ledgerdb as D  # noqa: PLC0415
    c = D.read_claim(cli, V.CLAIM_PREFIX + vid)
    if not c:
        return ""
    if str(c.get("host") or "") != L.machine() or now - float(c.get("at") or now) < RESUME_AFTER_S:
        return ""
    if D.read_claim(cli, DONE_PREFIX + vid) or D.read_claim(cli, FAILED_PREFIX + vid):
        return ""
    return "claimed on this machine %d minutes ago with no result recorded (most likely the process died mid-redemption): resuming with the same idempotencyKey" % ((now - float(c["at"])) // 60)


def _vouchers(deps: Deps, reads: Mapping[str, dict], *, now: float, cli, ledger_ok: bool, events: Sequence[Mapping],
              dry_run: bool) -> Tuple[List[dict], List[dict]]:
    waiting = any(e.get("name") == "pick.wait" and ((e.get("detail") or {}).get("family") == "codex")
                  and now - float(e.get("at") or 0) <= V.WAITING_WINDOW_S for e in events)
    acts = V.decide({n: {"parsed": d["parsed"], "vouchers": d["vouchers"]} for n, d in reads.items()},
                    history=voucher_history(events), waiting=waiting, now=now)
    recs: List[dict] = []
    log: List[dict] = []
    done, failed, bounds = [], [], []
    for act in acts:
        name, v = act["account"], act["voucher"]
        vid = str(v["id"])
        entry = {"action": act["action"], "account": name, "voucher_expires": v.get("expires_at"), "why": act["why"]}
        log.append(entry)
        if dry_run or act["action"] == V.ACT_LET_EXPIRE:
            continue
        if not ledger_ok:
            entry["skipped"] = "ledger unreadable: cannot claim, not redeeming this tick (never redeem without a claim)"
            continue
        if act["action"] == V.ACT_BOUND:
            key = "voucher-bound:%s:%s" % (name, time.strftime("%Y%m%d", time.gmtime(now)))
            try:
                if _claim(cli, L.event_rec("voucher.bound", at=now, caller=CALLER["codex"], account=L.codex_id(name),
                                           detail={"why": act["why"]}), key):
                    bounds.append(act)
            except Exception as e:  # noqa: BLE001
                entry["skipped"] = "claim failed: %s" % type(e).__name__
            continue
        try:
            mine = _claim(cli, L.event_rec("voucher.claim", at=now, caller=CALLER["codex"], account=L.codex_id(name),
                                           detail={"voucher": vid, "why": act["why"]}), V.CLAIM_PREFIX + vid)
            resume = "" if mine else _may_resume(cli, vid, now=now)
        except Exception as e:  # noqa: BLE001
            entry["skipped"] = "claim failed: %s (not redeeming this tick)" % type(e).__name__
            continue
        if not mine and not resume:
            entry["skipped"] = "someone else is already redeeming this voucher (or it already has a result)"
            continue
        if resume:
            entry["resumed"] = resume
        home = reads[name]["home"]
        res = deps.consume(home, vid)
        if not res.get("ok"):
            entry["result"] = "redemption failed: %s" % res.get("error")
            failed.append(dict(act, error=res.get("error")))
            recs += _mark_failed(cli, name, vid, now, {"error": str(res.get("error"))[:200]})
            continue
        deps.sleep(V.VERIFY_AFTER_S)
        t2 = deps.clock()
        r2 = deps.codex_read(home)
        chk = V.verified(vid, before=reads[name]["parsed"], after_result=r2.get("result") if r2.get("ok") else None, now=t2)
        entry["result"] = ("redeemed: " if chk["ok"] else "verification failed: ") + chk["why"]
        left = [x for x in V.vouchers_of(r2.get("result")) if x["status"] == "available"] if r2.get("ok") else []
        if chk["ok"]:
            done.append(dict(act, check=chk["why"], left=len(left),
                             next=time.strftime("%m-%d %H:%M", time.localtime(left[0]["expires_at"])) if left else ""))
            rec = L.event_rec("voucher.redeemed", at=t2, caller=CALLER["codex"], account=L.codex_id(name),
                              detail={"voucher": vid, "why": act["why"], "check": chk["why"]})
            try:
                _claim(cli, rec, DONE_PREFIX + vid)          # synchronous write: the resume check uses it to know "already has a result"
            except Exception:  # noqa: BLE001 -- if it cannot be written, queue it (the result is not lost; the resume check just sees it later)
                recs.append(rec)
            recs += voucher_recs(name, [dict(v, status="used")], now=t2)
            recs += M.codex_quota(name, chk["after"], ok=chk["after"] is not None, error="", read_at=t2, caller=CALLER["codex"])
        else:
            failed.append(dict(act, check=chk["why"]))
            recs += _mark_failed(cli, name, vid, t2, {"check": chk["why"]})
    if done or failed or bounds:
        sent = deps.notify(V.summary_text(done, failed, bounds))
        log.append({"action": "notify", "ok": bool(sent.get("ok")), "why": sent.get("why", "")})
        if not sent.get("ok"):
            log.append({"action": "notify_failed", "why": "voucher DM was not sent: %s (collector marked failed this tick)" % sent.get("why", "")})
    return recs, log


def voucher_log_line(entry: Mapping) -> str:
    """One entry of `detail.vouchers` in the `collect_codex` report -> one line of text output. Pure function.
    That list mixes two things: decisions about a specific voucher of an account (have `account`) and this tick's DM to the owner (`notify` / `notify_failed`,
    no account) -- do not print them with the same "account action: reason" template (it would print "voucher None notify:", which looks like an empty DM was sent)."""
    act = entry.get("action")
    if act == "notify":
        return "voucher DM to owner: %s" % ("sent" if entry.get("ok") else "not sent (%s)" % (entry.get("why") or "?"))
    if act == "notify_failed":
        return "voucher DM to owner: %s" % entry.get("why")
    tail = entry.get("result") or entry.get("skipped")
    return "voucher %s %s: %s%s" % (entry.get("account"), act, entry.get("why"), " → %s" % tail if tail else "")


def _mark_failed(cli, name: str, vid: str, at: float, detail: dict) -> List[dict]:
    """Redemption failed / verification failed: written to the DB **synchronously** (the next tick's bound check immediately sees "this account had a failed redemption"); queued if it cannot be written."""
    rec = L.event_rec("voucher.failed", at=at, caller=CALLER["codex"], account=L.codex_id(name),
                      detail=dict(detail, voucher=vid))
    try:
        _claim(cli, rec, FAILED_PREFIX + vid)
        return []
    except Exception:  # noqa: BLE001
        return [rec]


def _claim(cli, rec: dict, key: str) -> bool:
    from model_accounts import ledgerdb as D  # noqa: PLC0415
    return D.claim(cli, dict(rec, project=L.project(), host=L.machine()), key)


# ───────────────────────── credit reminders ─────────────────────────
def collect_credit(deps: Deps, *, now: float, cli, ledger_ok: bool, dry_run: bool) -> Tuple[List[dict], bool, str, dict]:
    if not ledger_ok:
        return [], False, "ledger unreadable, credit reminders undecidable", {}
    from model_accounts import apikeys as K  # noqa: PLC0415
    from model_accounts import credit as C  # noqa: PLC0415
    from model_accounts import ledgerdb as D  # noqa: PLC0415
    lots = D.read_credits(cli)
    spends = D.read_usage_spend(cli, accounts=list(K.KEYS), since=now - 400 * C.DAY)
    st = K.load()
    day = time.strftime("%Y%m%d", time.gmtime(now))
    texts: List[str] = []
    log: List[dict] = []
    for acct in K.KEYS:
        hit = (st.get(acct) or {}).get("limit_at") if isinstance(st.get(acct), dict) else None
        v = C.key_view(acct, lots, spends, now, limit_hit_at=float(hit) if hit else None)
        for j in v["judged"]:
            for r in j["reminders"]:
                key = "credit-remind:%s:%s:%s:%s" % (acct, j["lot"], r["kind"], day)
                entry = {"account": acct, "lot": j["lot"], "kind": r["kind"], "text": r["text"]}
                log.append(entry)
                if dry_run:
                    continue
                if _claim(cli, L.event_rec("credit.remind", at=now, caller=CALLER["credit"], account=acct,
                                           detail={"lot": j["lot"], "kind": r["kind"]}), key):
                    texts.append(r["text"])
                else:
                    entry["skipped"] = "already reminded today"
    if texts:
        sent = deps.notify("💳 API key credits:\n" + "\n".join("· " + t for t in texts), kind=CREDIT_NOTIFY_KIND)
        log.append({"action": "notify", "ok": bool(sent.get("ok")), "why": sent.get("why", "")})
        if not sent.get("ok"):
            return [], False, "credit reminder DM was not sent: %s" % sent.get("why", ""), {"reminders": log}
    return [], True, "", {"reminders": log}


# ───────────────────────── claude (C2, behind the window gate) ─────────────────────────
def state_path(env: Optional[Mapping[str, str]] = None) -> str:
    env = os.environ if env is None else env
    forced = str(env.get(STATE_ENV) or "").strip()
    if forced:
        return forced
    from model_accounts import paths as _paths  # noqa: PLC0415
    return os.path.join(_paths.host_root(env), "state", STATE_NAME)


def _load_state() -> dict:
    try:
        with open(state_path(), encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(d: dict) -> None:
    from model_accounts._internal import atomicio  # noqa: PLC0415
    atomicio.write_json_atomic(state_path(), d, indent=1, mode=0o600)


def gate_inputs(account_id: str, raw: Mapping, events: Sequence[Mapping], *, now: float) -> dict:
    """Compute what the window gate needs from raw ledger rows: latest reading per window (any source), usage evidence (excluding the collector's own probes), rate-limited until when. Pure function."""
    rows = [q for q in raw.get("quota") or [] if q.get("account") == account_id]
    latest: Dict[str, Mapping] = {}
    for q in rows:
        w = str(q.get("window"))
        if w not in latest or float(q.get("captured_at") or 0) > float(latest[w].get("captured_at") or 0):
            latest[w] = q
    evidence = [float(q["captured_at"]) for q in rows
                if q.get("captured_at") and not str(q.get("caller") or "").startswith("collect.")]
    rejected = None
    for x in raw.get("limits") or []:
        if x.get("account") != account_id:
            continue
        if x.get("observed_at") and not str(x.get("caller") or "").startswith("collect."):   # the collector's own probes do not count as someone using it
            evidence.append(float(x["observed_at"]))
        u = x.get("until_at")
        if x.get("scope") == "all" and x.get("state") in (L.ST_RATE_LIMITED, L.ST_EXHAUSTED) and u and float(u) > now:
            rejected = max(rejected or 0.0, float(u))
    evidence += [float(e["at"]) for e in events if e.get("name") == "pick" and e.get("account") == account_id and e.get("at")]
    return {"readings": [{"window": w, "resets_at": q.get("resets_at")} for w, q in latest.items()],
            "evidence_at": evidence, "rejected_until": rejected}


def collect_claude(deps: Deps, *, now: float, raw: Optional[Mapping], events: Sequence[Mapping],
                   dry_run: bool) -> Tuple[List[dict], bool, str, dict]:
    from model_accounts import balance as B  # noqa: PLC0415
    from model_accounts import token as T  # noqa: PLC0415
    if raw is None:
        return [], False, "ledger unreadable, window gate undecidable -- no probe this tick (never probe blindly: the probe opens a window)", {}
    accts = (deps.claude_accounts or (lambda: B.logged_in_accounts(B.env_order())))()
    st = _load_state()
    last = st.get("claude_last_probe") if isinstance(st.get("claude_last_probe"), dict) else {}
    recs: List[dict] = []
    errs: List[str] = []
    detail: Dict[str, dict] = {}
    for a in accts:
        aid = L.claude_id(a)
        g = W.decide(**gate_inputs(aid, raw, events, now=now), last_probe_at=last.get(aid), now=now)
        detail[aid] = {"probe": g["probe"], "eligible": g["eligible"], "reason": g["reason"], "interval": g["interval"]}
        if not g["probe"] or dry_run:
            continue
        token = (deps.token_of or B.read_token)(a)
        if not token:
            errs.append("%s has no setup-token" % a)
            detail[aid]["ok"] = False
            continue
        r = deps.claude_request(a, token)
        last[aid] = now
        st_code = r.get("http_status")
        if not isinstance(st_code, int) or isinstance(st_code, bool):
            errs.append("%s probe did not run: %s" % (a, L.scrub(str(r.get("error") or "?"))[:120]))
            detail[aid]["ok"] = False
            continue
        if st_code == 401:
            errs.append("%s setup-token rejected (HTTP 401)" % a)
            detail[aid]["ok"] = False
        elif not (200 <= st_code < 300 or st_code == 429):          # 429 = server says limit hit; that is data, not a fault
            errs.append("%s probe returned HTTP %d" % (a, st_code))
            detail[aid]["ok"] = False
        recs += M.claude_probe(a, r, token_fp=T.fingerprint(token), now=now, caller=CALLER["claude"])
        B._observed(a, r)
    if not dry_run:
        _save_state(dict(st, claude_last_probe=last))
    return recs, not errs, ";".join(errs), {"accounts": detail}


# ───────────────────────── one tick ─────────────────────────
def tick(cli, *, only: Sequence[str] = (), dry_run: bool = False, deps: Optional[Deps] = None) -> dict:
    """Run one tick -> report `{machine, collectors: {provider: {ok, error, detail}}, records, flush}`. Never skips other providers because one failed."""
    deps = deps or Deps()
    now = deps.clock()
    want = [s for s in SOURCES if not only or s in only]
    machine = machine_slug()
    raw, events, ledger_err = None, [], ""
    try:
        from model_accounts import ledgerdb as D  # noqa: PLC0415
        raw = D.read_board(cli)
        events = D.read_events(cli, names=["voucher.claim", "pick.wait", "pick"], since=now - EVENT_LOOKBACK_S)
        # "redemption failed -> wait for owner release" is not limited by the lookback window: these two kinds are always read back (very few rows)
        events += D.read_events(cli, names=["voucher.failed", "voucher.release"], since=1.0)
    except Exception as e:  # noqa: BLE001 -- ledger unreadable: codex / agy still read (no redemption), claude does not probe this tick
        raw, events, ledger_err = None, [], L.scrub("%s: %s" % (type(e).__name__, e))[:200]
    report: Dict[str, object] = {"machine": machine, "dry_run": dry_run, "ledger_error": ledger_err, "collectors": {}}
    recs: List[dict] = []
    for src in want:
        try:
            if src == "codex":
                got = collect_codex(deps, now=now, cli=cli, ledger_ok=raw is not None, events=events, dry_run=dry_run)
            elif src == "agy":
                got = collect_agy(deps, now=now)
            elif src == "credit":
                got = collect_credit(deps, now=now, cli=cli, ledger_ok=raw is not None, dry_run=dry_run)
            else:
                got = collect_claude(deps, now=now, raw=raw, events=events, dry_run=dry_run)
        except Exception as e:  # noqa: BLE001
            got = ([], False, L.scrub("%s: %s" % (type(e).__name__, e))[:300], {})
        r, ok, err, detail = got
        recs += r
        recs.append(L.collector_rec("%s:%s" % (machine, COLLECTOR_SUFFIX[src]), at=now, ok=ok, error=err or "",
                                    detail=detail, caller="collect.tick"))
        report["collectors"][src] = {"ok": ok, "error": err, "detail": detail}   # type: ignore[index]
    report["records"] = len(recs)
    if dry_run:
        report["flush"] = None
        return report
    written = L.record(recs)
    report["written"] = written
    try:
        from model_accounts import ledgerdb as D  # noqa: PLC0415
        report["flush"] = D.flush(cli)
    except Exception as e:  # noqa: BLE001
        report["flush"] = {"ok": False, "kind": "error", "error": L.scrub("%s: %s" % (type(e).__name__, e))[:200]}
    return report


def tick_rc(report: Mapping) -> int:
    """Exit code of one tick (pure rule): every provider succeeded, records queued, flush clean -> 0; otherwise 1 (dry-run only looks at whether each provider succeeded)."""
    cols = report.get("collectors") or {}
    if not all(c.get("ok") for c in cols.values()):
        return 1
    if report.get("dry_run"):
        return 0
    if report.get("written") != report.get("records"):
        return 1
    fl = report.get("flush") or {}
    return 0 if fl.get("ok") else 1
