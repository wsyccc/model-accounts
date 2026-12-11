# -*- coding: utf-8 -*-
"""model_accounts.voucher -- codex-granted reset vouchers ("Full reset (Weekly + 5 hr)"): when redeeming is worthwhile, bounds, how to redeem, verification afterwards.

Spec: `docs/design/quota.md` §5 (dev-harness design `docs/design/model-accounts.md` §13.3a; revised decision n2, 2026-11-30:
"redeem them; from now on, work out what is worthwhile and just do it, notify me when done" => the pool redeems by its rules and DMs afterwards, no longer asking first).

## Facts (measured 2026-11-30)
- Read: `rateLimitResetCredits.credits[]` from `account/rateLimits/read` (id / status / grantedAt / expiresAt; expires 30 days after grant);
- Redeem: `account/rateLimitResetCredit/consume {creditId, idempotencyKey}`; three real redemptions all had outcome `reset`; afterwards 5-hour and weekly are both zeroed,
  and **the windows restart from the moment of redemption** => what one voucher buys back = what was already used at that moment => redeem when usage is highest / work is blocked;
- Reading right after redeeming may still show old numbers; read again a few seconds later (`VERIFY_AFTER_S`).

## Rules (`decide`, pure function; the numbers are the recommended values from design §13.3a)
- **About to expire** (time to expiry <= `NEAR_EXPIRY_S`; with several vouchers on one account, look at the earliest-expiring first): if this account is at the limit right now (`rateLimitReachedType` non-empty /
  `ordinaryUsageAllowed=false`) or any window >= the reserve line (`codexquota.DEFAULT_RESERVE_PCT`) -> redeem now; otherwise wait, and when time to expiry <= `LAST_CALL_S`
  and still not at the limit: weekly used >= `MIN_WORTH_PCT` -> redeem (it would expire anyway); below that -> let it expire (recorded, no DM).
- **At the limit, and the voucher expires shortly after the next natural reset** (decided 2026-12-05): this account's weekly window itself is at the reserve line (`_weekly` usage >=
  `codexquota.DEFAULT_RESERVE_PCT`; weekly usage cannot get higher than now) and the voucher expires within `AFTER_RESET_SHORT_S` after the weekly window's natural reset (or before the reset)
  -> redeem now. If we waited: after the natural reset weekly usage starts from 0, weekly used is very low by expiry, and the last-half-hour `MIN_WORTH_PCT` rule would most likely let it expire for nothing;
  redeeming now buys back a whole week. Only the 5-hour window at the limit with the weekly window not full does not count (weekly usage will still grow; the later you redeem the more you get back).
- **Not about to expire (the rest)**: redeem only when "all three accounts are at the limit and work is waiting" -- among the limited accounts pick the one whose reset is latest, and redeem its earliest-expiring voucher.
- **All three accounts at the limit** requires a conclusive reading for **every registered account** (unreadable / no credentials = undecidable -> do not redeem on this rule; never compute "all" over only the accounts that read successfully).
- **Bounds**: at least `MIN_GAP_S` between two redemptions on the same account; at most `MAX_PER_DAY` per account per 24 hours; over the bound, stop and DM the owner (which rule keeps asking to redeem); never keep redeeming.
  Counts are by **claim** (`voucher.claim` events, written synchronously to the DB before redeeming; redeemed / failed / failed verification each count once), never by the "redeemed" events that land asynchronously.
- **Redemption failed / verification failed** (`voucher.failed`, also written synchronously) -> this account is **never** auto-redeemed again until the owner releases it
  (`model-accounts quota voucher-release <account>` writes a `voucher.release`; the rule only checks "any failure after the most recent release", not limited by the lookback window).
- A voucher's own claim does not count against itself (resuming the same voucher = the same idempotencyKey, the server redeems at most once; otherwise a voucher whose process died mid-way could not be resumed for 5 hours).
- **One place only, no double redemption**: only the collector on server redeems; `idempotencyKey` = `IDEMPOTENCY_PREFIX` + voucher id; before redeeming, write the claim key
  `CLAIM_PREFIX` + voucher id into the ledger `event` (cannot write = someone else is already redeeming, skip this tick; done by `collect`).
- **Verification afterwards** (`verified`): read again after >= `VERIFY_AFTER_S` seconds; it counts as redeemed only if the voucher is no longer available and the window that was limited / high before has dropped;
  outcome not `reset` or no visible change -> failed, DM the owner, never auto-redeem a second one.
"""
from __future__ import annotations

import time
from typing import Callable, List, Mapping, Optional, Sequence

from model_accounts import codexquota as CQ

NEAR_EXPIRY_S = 24 * 3600
LAST_CALL_S = 30 * 60
#: When the weekly window is at the limit, a voucher expiring within this long after the weekly window's natural reset = "that time is barely usable" -> redeem now (the 2026-12-05 case expired 2 days after the reset;
#: the first 3 days of a fresh week usually use less than half, while redeeming now buys back a whole week).
AFTER_RESET_SHORT_S = 3 * 86400
#: About to expire and not at the limit: only worth redeeming once weekly used reaches this percentage (if too little would be bought back, let it expire).
MIN_WORTH_PCT = 10.0
MIN_GAP_S = 5 * 3600
MAX_PER_DAY = 2
VERIFY_AFTER_S = 10
#: "Work waiting" = within this many seconds a `codex pick` returned "wait until" (the `pick.wait` event shadow-written by `codexpool`).
#: Other machines' `pick.wait` reaches the DB only after that machine flushes (the dev-harness flush job ticks about every 10 minutes) => window of 30 minutes; never shorter than the flush interval.
WAITING_WINDOW_S = 1800
IDEMPOTENCY_PREFIX = "model-accounts:"
CLAIM_PREFIX = "voucher:"
CONSUME_METHOD = "account/rateLimitResetCredit/consume"
OUTCOME_OK = "reset"

ACT_REDEEM = "redeem"
ACT_LET_EXPIRE = "let_expire"
ACT_BOUND = "bound_hit"


def vouchers_of(result: Optional[Mapping]) -> List[dict]:
    """`account/rateLimits/read` result -> each voucher as `{id, status, granted_at, expires_at, title}` (ordered by expiry). Pure function."""
    box = (result or {}).get("rateLimitResetCredits") if isinstance(result, Mapping) else None
    out = []
    for c in (box or {}).get("credits") or [] if isinstance(box, Mapping) else []:
        if not isinstance(c, Mapping) or not c.get("id"):
            continue
        out.append({"id": str(c["id"]), "status": str(c.get("status") or ""), "granted_at": CQ._num(c.get("grantedAt")),
                    "expires_at": CQ._num(c.get("expiresAt")), "title": str(c.get("title") or "")[:80]})
    return sorted(out, key=lambda v: v["expires_at"] or float("inf"))


def _at_limit(parsed: Optional[Mapping], now: float) -> bool:
    if not parsed:
        return False
    return CQ.classify_snapshot(parsed, reserve=CQ.DEFAULT_RESERVE_PCT, now=now)["state"] == CQ.STATE_EXHAUSTED


def _weekly(parsed: Optional[Mapping], now: float) -> Optional[Mapping]:
    """Weekly window of the default group (limit_id `codex`) that is not yet past its reset (`{used_pct, resets_at, ...}`); none -> None."""
    for w in (parsed or {}).get("windows") or []:
        if w.get("window_mins") == 10080 and str(w.get("limit_id") or "codex") == "codex":
            ra = w.get("resets_at")
            if ra is None or ra > now:
                return w
    return None


def _weekly_used(parsed: Optional[Mapping], now: float) -> Optional[float]:
    w = _weekly(parsed, now)
    return w.get("used_pct") if w else None


def _expires_soon_after_reset(parsed: Optional[Mapping], expires_at: float, now: float) -> Optional[float]:
    """Weekly window itself at the reserve line and the voucher expires within `AFTER_RESET_SHORT_S` after the weekly window's natural reset (or before it) -> the weekly reset time; otherwise None. Pure function."""
    w = _weekly(parsed, now)
    if not w or w.get("used_pct") is None or not w.get("resets_at"):
        return None
    if float(w["used_pct"]) < CQ.DEFAULT_RESERVE_PCT:
        return None
    ra = float(w["resets_at"])
    return ra if expires_at <= ra + AFTER_RESET_SHORT_S else None


def _binding_reset(parsed: Optional[Mapping], now: float) -> float:
    """The time that is blocking this account (the latest reset among limited windows; `resets_at` from `classify_snapshot`). Unreadable -> 0."""
    if not parsed:
        return 0.0
    v = CQ.classify_snapshot(parsed, reserve=CQ.DEFAULT_RESERVE_PCT, now=now)
    return float(v["resets_at"]) if v["state"] == CQ.STATE_EXHAUSTED and v.get("resets_at") else 0.0


def bounded(account: str, history: Sequence[Mapping], now: float, *, voucher_id: str = "") -> str:
    """Whether this account may redeem again right now -> the blocking reason (empty = may). Pure function.
    `history` = `{account, at, kind, voucher}`: `kind` = `claim` (claimed a redemption once, whatever the result; within the lookback window) / `failed` (redemption failed / verification failed) /
    `release` (owner release) -- failed / release are not limited by the lookback window. `voucher_id` = the voucher to redeem now: its own claim does not count (resume)."""
    mine_h = [h for h in history if h.get("account") == account]
    released = max([float(h.get("at") or 0) for h in mine_h if h.get("kind") == "release"] or [0.0])
    failed = [float(h.get("at") or 0) for h in mine_h if h.get("kind") == "failed" and float(h.get("at") or 0) > released]
    if failed:
        return "account %s had a failed redemption; waiting for the owner (release: model-accounts quota voucher-release %s), no automatic retry" % (
            time.strftime("%m-%d %H:%M", time.localtime(max(failed))), account)
    mine = sorted(float(h["at"]) for h in mine_h
                  if h.get("kind", "claim") == "claim" and h.get("at") is not None
                  and not (voucher_id and h.get("voucher") == voucher_id))
    if mine and now - mine[-1] < MIN_GAP_S:
        return "last redemption was %d minutes ago (at least %d hours between two)" % ((now - mine[-1]) // 60, MIN_GAP_S // 3600)
    if len([t for t in mine if now - t < 86400]) >= MAX_PER_DAY:
        return "already redeemed %d within 24 hours (cap %d)" % (MAX_PER_DAY, MAX_PER_DAY)
    return ""


def decide(accounts: Mapping[str, Mapping], *, history: Sequence[Mapping], waiting: bool, now: float) -> List[dict]:
    """`{parsed, vouchers}` read this tick for **every registered account** (unreadable = `parsed` is None) -> actions `[{action, account, voucher, why}]`. Pure function.
    `parsed` = shape of `codexquota.parse_rate_limits`; `vouchers` = `vouchers_of`; `waiting` = work waiting recently (only consulted when all three accounts are at the limit)."""
    acts: List[dict] = []
    picked = set()
    for name in sorted(accounts):
        row = accounts[name]
        avail = [v for v in row.get("vouchers") or [] if v.get("status") == "available" and v.get("expires_at")]
        if not avail:
            continue
        v = avail[0]
        left = v["expires_at"] - now
        if left <= 0:
            continue
        parsed = row.get("parsed")
        if left > NEAR_EXPIRY_S:
            ra = _expires_soon_after_reset(parsed, v["expires_at"], now)
            if ra is not None:
                gap = v["expires_at"] - ra
                acts.append({"action": ACT_REDEEM, "account": name, "voucher": v, "why": (
                    "weekly quota at the limit, voucher %s expires %s (after the %s natural reset weekly usage starts from 0 and that time is barely usable; redeeming now buys back a whole week)" % (
                        time.strftime("%m-%d %H:%M", time.localtime(v["expires_at"])),
                        "before the weekly reset" if gap <= 0 else "only %d hours after the weekly reset" % (gap // 3600),
                        time.strftime("%m-%d %H:%M", time.localtime(ra))))})
                picked.add(name)
            continue
        if _at_limit(parsed, now):
            acts.append({"action": ACT_REDEEM, "account": name, "voucher": v, "why": "expires soon (in %d minutes) and this account is at the limit" % (left // 60)})
            picked.add(name)
        elif left <= LAST_CALL_S:
            wk = _weekly_used(parsed, now)
            if wk is not None and wk >= MIN_WORTH_PCT:
                acts.append({"action": ACT_REDEEM, "account": name, "voucher": v,
                             "why": "expires in %d minutes, weekly used %g%% (it would expire anyway; redeeming buys back this part)" % (left // 60, wk)})
                picked.add(name)
            else:
                acts.append({"action": ACT_LET_EXPIRE, "account": name, "voucher": v,
                             "why": "expires in %d minutes, weekly used %s (< %g%%, too little to buy back)" % (
                                 left // 60, "unreadable" if wk is None else "%g%%" % wk, MIN_WORTH_PCT)})
    names = sorted(accounts)
    if waiting and names and all(accounts[n].get("parsed") and _at_limit(accounts[n]["parsed"], now) for n in names):
        cands = [n for n in names if n not in picked and any(v.get("status") == "available"
                                                              for v in accounts[n].get("vouchers") or [])]
        if cands and not any(a["action"] == ACT_REDEEM for a in acts):
            n = max(cands, key=lambda x: (_binding_reset(accounts[x].get("parsed"), now), x))
            v = [x for x in accounts[n]["vouchers"] if x.get("status") == "available"][0]
            acts.append({"action": ACT_REDEEM, "account": n, "voucher": v,
                         "why": "all three accounts at the limit with work waiting: redeem %s, whose reset is latest (recovers only at %s)" % (n, time.strftime(
                             "%m-%d %H:%M", time.localtime(_binding_reset(accounts[n].get("parsed"), now))))})
    out = []
    for a in acts:
        if a["action"] == ACT_REDEEM:
            why = bounded(a["account"], history, now, voucher_id=str(a["voucher"].get("id") or ""))
            if why:
                a = dict(a, action=ACT_BOUND, why="%s -- but %s, stopping" % (a["why"], why))
        out.append(a)
    return out


def consume(home: str, credit_id: str, *, caller: Optional[Callable] = None, timeout: float = 30.0) -> dict:
    """Redeem one voucher (app-server `account/rateLimitResetCredit/consume`) -> `{ok, outcome, error}`. Never raises."""
    from model_accounts import codexrefresh as R  # noqa: PLC0415
    call = caller or R.app_server_calls
    params = {"creditId": credit_id, "idempotencyKey": IDEMPOTENCY_PREFIX + credit_id}
    try:
        rpcs, _tail = call(home, [(CONSUME_METHOD, params)], timeout=timeout, client_name="model_accounts_voucher",
                           client_title="model-accounts voucher")
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "outcome": "", "error": "redemption raised %s: %s" % (type(e).__name__, e)}
    rpc = rpcs[0] if rpcs else {"error": "no response"}
    if "error" in rpc:
        return {"ok": False, "outcome": "", "error": str(rpc["error"])[:300]}
    res = rpc.get("result") if isinstance(rpc.get("result"), Mapping) else {}
    outcome = str(res.get("outcome") or "")
    return {"ok": outcome == OUTCOME_OK, "outcome": outcome,
            "error": "" if outcome == OUTCOME_OK else "outcome is not %s: %r" % (OUTCOME_OK, outcome or res)}


def verified(credit_id: str, *, before: Optional[Mapping], after_result: Optional[Mapping], now: float) -> dict:
    """Read again after redeeming -> `{ok, why, after}`: the voucher is no longer available, and the window that was limited / high before has dropped. Pure function."""
    after = CQ.parse_rate_limits(after_result)
    box = (after_result or {}).get("rateLimitResetCredits") if isinstance(after_result, Mapping) else None
    if not isinstance(box, Mapping) or not isinstance(box.get("credits"), list):
        return {"ok": False, "why": "post-redemption reading has no voucher list; cannot tell whether the voucher was used", "after": after}
    still = [v for v in vouchers_of(after_result) if v["id"] == credit_id and v["status"] == "available"]
    if still:
        return {"ok": False, "why": "the voucher is still available", "after": after}
    if after is None or not any(w.get("used_pct") is not None for w in after.get("windows") or []):
        return {"ok": False, "why": "post-redemption usage unreadable; cannot see a change", "after": after}
    b = CQ.classify_snapshot(before, now=now) if before else None
    a = CQ.classify_snapshot(after, now=now)
    if b and b["state"] == CQ.STATE_EXHAUSTED and a["state"] == CQ.STATE_EXHAUSTED:
        return {"ok": False, "why": "at the limit before redemption and still at the limit after (%s)" % a["reason"], "after": after}
    bu, au = (b or {}).get("max_used_pct"), a.get("max_used_pct")
    if bu is not None and au is not None and au >= bu:
        return {"ok": False, "why": "highest usage after redemption %g%% did not drop (before %g%%)" % (au, bu), "after": after}
    return {"ok": True, "why": "before %s → after %s" % ((b or {}).get("reason") or "?", a.get("reason")), "after": after}


def summary_text(done: Sequence[Mapping], failed: Sequence[Mapping], bounds: Sequence[Mapping]) -> str:
    """What this tick redeemed / failed / hit the cap on -> one DM to the owner (merged per tick). Contains only account names, voucher expiry dates and readings, no credentials."""
    lines = []
    for d in done:
        v = d["voucher"]
        lines.append("✅ codex account %s redeemed a reset voucher (would have expired %s): %s; %s; this account has %s left%s" % (
            d["account"], time.strftime("%m-%d %H:%M", time.localtime(v["expires_at"])), d["why"], d.get("check", ""),
            d.get("left", "?"), ", next one expires %s" % d["next"] if d.get("next") else ""))
    for f in failed:
        lines.append("⚠ codex account %s redemption failed (%s): %s -- no second voucher was redeemed automatically, please take a look" % (f["account"], f["voucher"]["id"][-8:],
                                                                        f.get("error") or f.get("check")))
    for b in bounds:
        lines.append("⚠ codex account %s: the voucher rules keep asking to redeem, but the cap was hit: %s" % (b["account"], b["why"]))
    return "\n".join(lines)
