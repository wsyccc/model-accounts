# -*- coding: utf-8 -*-
"""codex-granted reset vouchers: when to redeem, bounds, how to redeem, verification afterwards (`src/model_accounts/voucher.py`; spec `docs/design/quota.md` §5;
design dev-harness `docs/design/model-accounts.md` §13.3a). Pure functions + a fake app-server, expected values written by hand. Each case names "which production change turns it red" (Break: ...).
"""
from __future__ import annotations

import os
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(_REPO, "src"), os.path.join(_REPO, "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from model_accounts import codexquota as CQ  # noqa: E402
from model_accounts import voucher as V  # noqa: E402

NOW = 1_900_000_000.0
H = 3600.0


def _result(*, five=20.0, week=30.0, reached=None, vouchers=(), five_reset=NOW + 2 * H, week_reset=NOW + 3 * 86400):
    return {"ordinaryUsageAllowed": reached is None, "rateLimits": {
        "limitId": "codex", "rateLimitReachedType": reached,
        "primary": {"usedPercent": five, "windowDurationMins": 300, "resetsAt": five_reset},
        "secondary": {"usedPercent": week, "windowDurationMins": 10080, "resetsAt": week_reset}},
        "rateLimitResetCredits": {"credits": [{"id": i, "status": st, "grantedAt": NOW - 29 * 86400, "expiresAt": exp,
                                               "title": "Full reset (Weekly + 5 hr)"} for i, st, exp in vouchers]}}


def _acct(**kw):
    r = _result(**kw)
    return {"parsed": CQ.parse_rate_limits(r), "vouchers": V.vouchers_of(r)}


# Break: about to expire and at the limit but not redeemed immediately / redeemed while not about to expire / with several vouchers on one account, not looking at the earliest-expiring one first.
def test_near_expiry_and_at_limit_redeems_the_earliest():
    acc = {"codex": _acct(week=100.0, reached="workspace_member_credits_depleted",
                          vouchers=[("late", "available", NOW + 20 * 86400), ("soon", "available", NOW + 5 * H)])}
    (a,) = V.decide(acc, history=[], waiting=False, now=NOW)
    assert (a["action"], a["account"], a["voucher"]["id"]) == (V.ACT_REDEEM, "codex", "soon")
    late = NOW + 3 * 86400 + V.AFTER_RESET_SHORT_S + H          # weekly window (resets in 3 days) with a long stretch before expiry after the reset: wait
    acc = {"codex": _acct(week=100.0, reached="x", vouchers=[("late", "available", late)])}
    assert V.decide(acc, history=[], waiting=False, now=NOW) == []


# Break: in the last half hour, not redeeming a voucher with "plenty of weekly used" (expires for nothing) / redeeming when too little is used (buys back too little and still uses up a cap slot).
def test_last_call_redeems_only_when_worth_it():
    acc = {"codex_a": _acct(week=V.MIN_WORTH_PCT, vouchers=[("v", "available", NOW + 20 * 60)])}
    (a,) = V.decide(acc, history=[], waiting=False, now=NOW)
    assert a["action"] == V.ACT_REDEEM
    acc = {"codex_a": _acct(week=V.MIN_WORTH_PCT - 0.5, vouchers=[("v", "available", NOW + 20 * 60)])}
    (a,) = V.decide(acc, history=[], waiting=False, now=NOW)
    assert a["action"] == V.ACT_LET_EXPIRE
    acc = {"codex_a": _acct(week=50.0, vouchers=[("v", "available", NOW + 2 * H)])}       # about to expire but not yet in the last half hour: wait
    assert V.decide(acc, history=[], waiting=False, now=NOW) == []


# Break: not redeeming when all three accounts are at the limit with work waiting / redeeming an account other than the one whose reset is latest / redeeming with no work waiting (waste).
def test_all_blocked_and_waiting_redeems_the_latest_reset():
    acc = {"codex": _acct(week=100.0, reached="r", week_reset=NOW + 1 * 86400, vouchers=[("a", "available", NOW + 9 * 86400)]),
           "codex_a": _acct(week=100.0, reached="r", week_reset=NOW + 5 * 86400,
                               vouchers=[("b", "available", NOW + 9 * 86400)]),
           "codex_b": _acct(week=100.0, reached="r", week_reset=NOW + 3 * 86400,
                               vouchers=[("c", "available", NOW + 9 * 86400)])}
    (a,) = V.decide(acc, history=[], waiting=True, now=NOW)
    assert (a["action"], a["account"], a["voucher"]["id"]) == (V.ACT_REDEEM, "codex_a", "b")
    assert V.decide(acc, history=[], waiting=False, now=NOW) == []
    acc["codex"] = _acct(week=40.0, vouchers=[("a", "available", NOW + 9 * 86400)])         # one account is still usable: do not redeem
    assert V.decide(acc, history=[], waiting=True, now=NOW) == []


# Break: interval / daily cap do not block (if the rules keep asking, it keeps redeeming).
def test_bounds_stop_and_say_why():
    acc = {"codex": _acct(week=100.0, reached="r", vouchers=[("soon", "available", NOW + 5 * H)])}
    (a,) = V.decide(acc, history=[{"account": "codex", "at": NOW - V.MIN_GAP_S + 60}], waiting=False, now=NOW)
    assert a["action"] == V.ACT_BOUND and "stopping" in a["why"]
    hist = [{"account": "codex", "at": NOW - 23 * H}, {"account": "codex", "at": NOW - 6 * H}]
    (a,) = V.decide(acc, history=hist, waiting=False, now=NOW)
    assert a["action"] == V.ACT_BOUND and "24 hours" in a["why"]
    (a,) = V.decide(acc, history=[{"account": "codex", "at": NOW - 6 * H}], waiting=False, now=NOW)
    assert a["action"] == V.ACT_REDEEM


# Break: redemption without a fixed idempotencyKey (two machines / retries redeem twice) / an outcome other than reset counted as redeemed.
def test_consume_sends_the_fixed_idempotency_key():
    sent = []

    def caller(home, calls, **kw):
        sent.extend(calls)
        return [{"result": {"outcome": "reset"}}], ""
    assert V.consume("/h", "RateLimitResetCredit_x", caller=caller) == {"ok": True, "outcome": "reset", "error": ""}
    assert sent == [(V.CONSUME_METHOD, {"creditId": "RateLimitResetCredit_x",
                                        "idempotencyKey": "model-accounts:RateLimitResetCredit_x"})]
    got = V.consume("/h", "x", caller=lambda h, c, **kw: ([{"result": {"outcome": "alreadyUsed"}}], ""))
    assert got["ok"] is False and "alreadyUsed" in got["error"]
    assert V.consume("/h", "x", caller=lambda h, c, **kw: ([{"error": "boom"}], ""))["ok"] is False


# Break: voucher still available after redemption / limit not lifted / usage not dropped, yet counted as redeemed (the DM says it worked when it did not).
def test_verified_needs_the_voucher_gone_and_usage_down():
    before = CQ.parse_rate_limits(_result(week=100.0, reached="r"))
    after_ok = _result(five=0.0, week=0.0, vouchers=[("other", "available", NOW + 9 * 86400)])
    assert V.verified("v", before=before, after_result=after_ok, now=NOW)["ok"] is True
    still = _result(five=0.0, week=0.0, vouchers=[("v", "available", NOW + 9 * 86400)])
    assert V.verified("v", before=before, after_result=still, now=NOW)["ok"] is False
    stuck = _result(week=100.0, reached="r")
    assert V.verified("v", before=before, after_result=stuck, now=NOW)["ok"] is False
    before = CQ.parse_rate_limits(_result(five=40.0, week=60.0))
    assert V.verified("v", before=before, after_result=_result(five=40.0, week=60.0), now=NOW)["ok"] is False
    assert V.verified("v", before=before, after_result=None, now=NOW)["ok"] is False


# Break: bounds count only "redeemed" (lands asynchronously) -> claimed but failed / unverified ones do not count; after a failure, a second voucher is redeemed automatically.
def test_bounds_count_claims_and_a_failure_blocks_the_account():
    acc = {"codex": _acct(week=100.0, reached="r", vouchers=[("soon", "available", NOW + 5 * H)])}
    (a,) = V.decide(acc, history=[{"account": "codex", "at": NOW - 60, "kind": "claim"}], waiting=False, now=NOW)
    assert a["action"] == V.ACT_BOUND
    (a,) = V.decide(acc, history=[{"account": "codex", "at": NOW - 20 * H, "kind": "failed"}], waiting=False, now=NOW)
    assert a["action"] == V.ACT_BOUND and "failed redemption" in a["why"]
    (a,) = V.decide(acc, history=[{"account": "codex_a", "at": NOW - 60, "kind": "failed"}], waiting=False, now=NOW)
    assert a["action"] == V.ACT_REDEEM


# Break: one of the three accounts unreadable is still treated as "all at the limit" / choosing which account to redeem does not look at the reset time of the window that blocks it.
def test_all_blocked_needs_every_account_and_uses_the_binding_reset():
    full = dict(reached="r", week=100.0)
    acc = {"codex": _acct(week_reset=NOW + 1 * 86400, vouchers=[("a", "available", NOW + 9 * 86400)], **full),
           "codex_a": {"parsed": None, "vouchers": []}}
    assert V.decide(acc, history=[], waiting=True, now=NOW) == []
    # codex_a: weekly window blocking, weekly reset in 2 days; codex_b: 5-hour window blocking (weekly not full), 5-hour resets in 1 hour, weekly resets only in 6 days but does not block it
    acc = {"codex_a": _acct(week=100.0, reached=None, week_reset=NOW + 2 * 86400,
                               vouchers=[("k", "available", NOW + 9 * 86400)]),
           "codex_b": _acct(five=100.0, week=40.0, five_reset=NOW + H, week_reset=NOW + 6 * 86400,
                               vouchers=[("t", "available", NOW + 9 * 86400)])}
    (a,) = V.decide(acc, history=[], waiting=True, now=NOW)
    assert (a["account"], a["voucher"]["id"]) == ("codex_a", "k")


# Break: an empty shell read after redemption (no voucher list / no usage) is judged "redeemed".
def test_verified_needs_a_real_post_read():
    before = CQ.parse_rate_limits(_result(week=100.0, reached="r"))
    assert V.verified("v", before=before, after_result={"rateLimits": {}}, now=NOW)["ok"] is False
    no_box = _result(five=0.0, week=0.0)
    no_box.pop("rateLimitResetCredits")
    assert V.verified("v", before=before, after_result=no_box, now=NOW)["ok"] is False



# Break (2026-12-05 case: all three accounts at 100% weekly, resetting only on 12-10, each with one voucher expiring 12-12; the old rules did not redeem):
# not redeeming when the weekly window is at the limit and the voucher expires shortly after the weekly natural reset (or before it) / loosening the threshold so vouchers expiring long after the reset are redeemed too /
# redeeming when only the 5-hour window is at the limit and the weekly is not full (weekly usage will still grow; redeeming early buys back less) / not subject to the bounds.
def test_weekly_at_limit_and_voucher_dies_soon_after_the_natural_reset_redeems_now():
    reset = NOW + 5 * 86400
    acc = {n: _acct(week=100.0, reached="r", week_reset=reset, vouchers=[(n + "-v", "available", reset + 2 * 86400),
                                                                         (n + "-w", "available", NOW + 20 * 86400)])
           for n in ("codex", "codex_a", "codex_b")}
    got = V.decide(acc, history=[], waiting=False, now=NOW)
    assert [(a["action"], a["account"], a["voucher"]["id"]) for a in got] == [
        (V.ACT_REDEEM, "codex", "codex-v"), (V.ACT_REDEEM, "codex_a", "codex_a-v"),
        (V.ACT_REDEEM, "codex_b", "codex_b-v")]
    assert "48 hours" in got[0]["why"]
    edge = {"codex": _acct(week=100.0, reached="r", week_reset=reset,
                           vouchers=[("v", "available", reset + V.AFTER_RESET_SHORT_S)])}
    assert [a["action"] for a in V.decide(edge, history=[], waiting=False, now=NOW)] == [V.ACT_REDEEM]
    far = {"codex": _acct(week=100.0, reached="r", week_reset=reset,
                          vouchers=[("v", "available", reset + V.AFTER_RESET_SHORT_S + H)])}
    assert V.decide(far, history=[], waiting=False, now=NOW) == []
    before = {"codex": _acct(week=100.0, reached="r", week_reset=reset, vouchers=[("v", "available", reset - 86400)])}
    (a,) = V.decide(before, history=[], waiting=False, now=NOW)
    assert a["action"] == V.ACT_REDEEM and "before the weekly reset" in a["why"]
    five_only = {"codex": _acct(five=100.0, week=40.0, week_reset=reset, vouchers=[("v", "available", reset + 86400)])}
    assert V.decide(five_only, history=[], waiting=False, now=NOW) == []
    not_limited = {"codex": _acct(week=60.0, week_reset=reset, vouchers=[("v", "available", reset + 86400)])}
    assert V.decide(not_limited, history=[], waiting=False, now=NOW) == []
    (a,) = V.decide({"codex": acc["codex"]}, history=[{"account": "codex", "at": NOW - H}], waiting=False, now=NOW)
    assert a["action"] == V.ACT_BOUND
