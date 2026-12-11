# -*- coding: utf-8 -*-
"""Spending gifted credit early / order within the paid tier / balance estimates (`src/model_accounts/credit.py`; spec `docs/design/legs.md` §7;
dev-harness design `docs/design/model-accounts.md` §2.5 + the hand-computed examples in §10.3). Expected values are computed and written by hand.

Each test states which production change would turn it red (Break: …).
"""
from __future__ import annotations

import json
import os
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(_REPO, "src"), os.path.join(_REPO, "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from model_accounts import credit as C  # noqa: E402

DAY = 86400.0
NOW = 1_900_000_000.0          # 2030-03-17T17:46:40Z
KEY = "codex-api:codex_a"


def _gift(days_left, *, balance=50.0, amount=100.0, reported_days_ago=1.0, starts_days_ago=None, **kw):
    lot = {"account": KEY, "lot": "g1", "credit_kind": "gift", "status": "active", "currency": "USD",
           "balance": balance, "amount": amount, "expires_at": NOW + days_left * DAY,
           "reported_at": NOW - reported_days_ago * DAY}
    if starts_days_ago is not None:
        lot["starts_at"] = NOW - starts_days_ago * DAY
    lot.update(kw)
    return lot


def _spend(days_ago, usd, account=KEY):
    return {"account": account, "at": NOW - days_ago * DAY, "cost_usd": usd}


# Break: early window computed wrong (monthly 7 days → something else) / "would be left over at normal usage" not computed / estimate not reduced by spend after the report.
def test_six_days_left_and_would_be_left_over_is_promoted_eight_days_is_not():
    j = C.judge(_gift(6), [], NOW)
    assert j["promote"] is True and j["usable"] is True and j["reliable"] is True
    assert abs(j["projected_left"] - 50.0) < 1e-9          # no spend: 50 left at expiry
    assert C.judge(_gift(8), [], NOW)["promote"] is False
    # 30 spent after the report (half a day ago): estimate 20; daily = 30 / 14
    spends = [_spend(0.5, 30.0)]
    j = C.judge(_gift(6), spends, NOW)
    assert abs(j["est"] - 20.0) < 1e-9
    assert abs(j["projected_left"] - (20.0 - 30.0 / 14 * 6)) < 1e-9      # ≈ 7.14
    assert j["margin"] == 10.0 and j["promote"] is False                   # 7.14 left at expiry < safety margin 10: not promoted
    j = C.judge(_gift(6, amount=50.0), spends, NOW)                         # face 50 → margin 5: 7.14 > 5 → promoted
    assert j["margin"] == 5.0 and j["promote"] is True


# Break: a lot that normal usage would use up anyway is still promoted ahead of subscription accounts (needlessly moving subscription work onto a paid key).
def test_would_be_used_up_anyway_is_not_promoted():
    spends = [_spend(d, 10.0) for d in range(2, 16)]       # 10 per day on the 13 days before the report (2..14 days ago) — daily 13*10/14
    j = C.judge(_gift(6, balance=50.0, reported_days_ago=1.0), spends, NOW)
    assert j["est"] == 50.0                                 # nothing spent after the report
    assert j["projected_left"] < j["margin"] and j["promote"] is False


# Break: keeps spending past the safety margin (overspending real money) / safety margin is not "the larger of 10% and 2 USD".
def test_stops_at_the_safety_margin():
    assert C.margin({"amount": 100.0}) == 10.0
    assert C.margin({"amount": 5.0}) == 2.0
    assert C.margin({"balance": 30.0}) == 3.0                # no face value: use the balance
    assert C.margin({"amount": 100.0, "detail": {"margin_usd": 0.5}}) == 0.5
    j = C.judge(_gift(3, balance=9.0, amount=100.0), [], NOW)
    assert j["promote"] is False and j["usable"] is False
    assert [r["kind"] for r in j["reminders"]] == ["at_margin"]


# Break: stale balance still spent early (unreliable) / stale and in continuous use without reminding the owner to refresh.
def test_stale_balance_is_not_promoted_and_reminds_only_when_in_use():
    j = C.judge(_gift(3, reported_days_ago=8), [], NOW)
    assert j["promote"] is False and j["reliable"] is False and j["reminders"] == []
    j = C.judge(_gift(3, reported_days_ago=8), [_spend(1, 1.0)], NOW)
    assert [r["kind"] for r in j["reminders"]] == ["refresh_balance"]


# Break: after an "insufficient balance" hit following the report, the estimate is still trusted (the key is spent elsewhere too).
def test_limit_hit_after_the_report_makes_the_estimate_unreliable():
    j = C.judge(_gift(3), [], NOW, limit_hit_at=NOW - 3600)
    assert (j["promote"], j["usable"], j["reliable"]) == (False, False, False)
    assert [r["kind"] for r in j["reminders"]] == ["refresh_balance"]
    assert C.judge(_gift(3), [], NOW, limit_hit_at=NOW - 2 * DAY)["promote"] is True     # hit before the report: does not count


# Break: a long-lived lot (yearly / 90-day) is not given the 30-day window.
def test_long_lived_lot_uses_thirty_days():
    assert C.judge(_gift(25, starts_days_ago=340), [], NOW)["promote"] is True
    assert C.judge(_gift(35, starts_days_ago=330), [], NOW)["promote"] is False
    assert C.judge(_gift(25, starts_days_ago=5), [], NOW)["promote"] is False           # 30-day lifetime: monthly, 7-day window
    assert C.judge(_gift(25), [], NOW)["promote"] is False                              # unknown lifetime: short window (conservative)
    assert C.judge(_gift(10, detail={"early_days": 12}), [], NOW)["promote"] is True     # per-lot override


# Break: a per-period automatic grant (cycle_day) gets no expiry / cycle boundary off by one day.
def test_cycle_day_lot_expires_at_the_end_of_the_current_cycle():
    # NOW = 2030-03-17T17:46:40Z
    assert C.cycle_end(15, NOW) == 1_902_441_600.0          # 2030-04-15T00:00:00Z
    assert C.cycle_end(20, NOW) == 1_900_195_200.0          # 2030-03-20T00:00:00Z
    lot = _gift(0, cycle_day=20)
    lot.pop("expires_at")
    j = C.judge(lot, [], NOW)
    assert j["expires_at"] == 1_900_195_200.0 and j["promote"] is True


# Break: purchased / postpaid / cleared lots are also "spent early"; expired ones still count as usable.
def test_only_active_gifts_are_promoted():
    assert C.judge(_gift(3, credit_kind="purchased"), [], NOW)["promote"] is False
    assert C.judge(_gift(3, status="cleared"), [], NOW)["usable"] is False
    assert C.judge(_gift(-1), [], NOW)["usable"] is False


# Break: paid-tier order is not "promoted gift → other gift → purchased → postpaid" / keys at the margin not last / same tier not earliest-expiry-first.
def test_paid_order_follows_the_design_ladder():
    a, b, c, d, e = "k:a", "k:b", "k:c", "k:d", "k:e"
    lots = [dict(_gift(20), account=a, lot="x"),
            dict(_gift(3), account=b, lot="y"),
            dict(_gift(40, credit_kind="purchased"), account=c, lot="z"),
            dict(_gift(3, balance=1.0), account=e, lot="w")]
    order = C.paid_order([a, b, c, d, e], lots, [], NOW)
    assert [v["account"] for v in order] == [b, a, c, d, e]
    assert [v["tier"] for v in order] == [C.TIER_PROMOTED, C.TIER_GIFT, C.TIER_PURCHASED, C.TIER_POSTPAID, None]
    assert order[-1]["usable"] is False and order[3]["usable"] is True      # nothing registered: treated as postpaid


# Break: early spending while the local copy is too old / unreadable (treating an unreliable estimate as reliable).
def test_promoted_needs_a_fresh_mirror(tmp_path):
    lots = [_gift(3)]
    fresh = {"ok": True, "lots": lots, "spends": [], "age_s": 60, "why": ""}
    assert list(C.promoted("codex", now=NOW, mirror=fresh, key_state={})) == [KEY]
    assert C.promoted("codex", now=NOW, mirror=dict(fresh, ok=False), key_state={}) == {}
    p = tmp_path / C.MIRROR_NAME
    p.write_text(json.dumps({"version": 1, "synced_at": NOW - C.MIRROR_MAX_AGE_S - 1, "lots": lots, "spends": []}))
    got = C.load_mirror(d=str(tmp_path), now=NOW)
    assert got["ok"] is False and "unreliable" in got["why"]
    p.write_text(json.dumps({"version": 1, "synced_at": NOW - 10, "lots": lots, "spends": []}))
    assert C.load_mirror(d=str(tmp_path), now=NOW)["ok"] is True
    p.write_text("{half")
    assert C.load_mirror(d=str(tmp_path), now=NOW)["ok"] is False


# ───────── Monthly renewing grants (decision 2026-12-06 n4 items 2 and 3; n5: nothing registered / current period expired and next one not read = treated as postpaid) ─────────
CLAUDE_KEY = "claude-api:claude"
NOV28, DEC23, DEC27, DEC28, JAN28 = 1795824000.0, 1797984000.0, 1798329600.0, 1798416000.0, 1801094400.0


def _claude_gift(**kw):
    lot = {"account": CLAUDE_KEY, "lot": "gift-20261228", "credit_kind": "gift", "status": "active", "currency": "USD",
           "amount": 200.0, "balance": 53.38, "starts_at": NOV28, "expires_at": DEC28, "reported_at": DEC23 - 3600,
           "source": "billing_page"}
    lot.update(kw)
    return lot


# Break: same day of month exactly one calendar month apart is not recognized as monthly (hard-coded vendor/day) / one day off still treated as monthly (guessing) / next grant date wrong.
def test_monthly_cycle_is_inferred_from_billing_page_dates():
    lot = _claude_gift()
    assert C.cycle_of(lot) == {"every": "month", "day": 28, "basis": "dates"}
    assert C.next_grant_at(lot, DEC23) == DEC28
    assert C.next_grant_at(lot, DEC28 + 60) == JAN28                       # current period past: step forward whole months
    assert C.cycle_of(_claude_gift(expires_at=DEC27)) is None
    assert C.cycle_of(_claude_gift(starts_at=None)) is None
    assert C.cycle_of(dict(_claude_gift(starts_at=None, expires_at=None), cycle_day=28))["basis"] == "cycle_day"


# Break: a monthly renewing lot is not spent early in its last 7 days / is spent early before day 6.
def test_monthly_gift_is_used_early_in_its_last_seven_days():
    assert C.judge(_claude_gift(), [], DEC23)["promote"] is True           # 5 days to expiry, would be left over at normal usage
    assert C.judge(_claude_gift(reported_at=DEC23 - 8 * DAY + 3600), [], DEC23 - 8 * DAY + 7200)["promote"] is False


# Break: dashboard cannot get face / used / remaining / expiry / next grant date / source and time of remaining; still says "reported" after spending since the report.
def test_face_view_gives_face_used_remaining_with_source_and_time():
    v = C.face_view(_claude_gift(), [], DEC23)
    assert (v["face"], v["remaining"], v["used"], v["remaining_basis"]) == (200.0, 53.38, 146.62, "reported")
    assert (v["expires_at"], v["next_grant_at"], v["source"], v["reported_at"]) == (DEC28, DEC28, "billing_page", DEC23 - 3600)
    spent = [{"account": CLAUDE_KEY, "at": DEC23 - 1800, "cost_usd": 3.38}]
    v = C.face_view(_claude_gift(), spent, DEC23)
    assert (v["remaining"], v["used"], v["remaining_basis"], v["spent_since"]) == (50.0, 150.0, "estimated", 3.38)
    v = C.face_view(_claude_gift(balance=None, amount=None), [], DEC23)
    assert (v["remaining"], v["used"], v["remaining_basis"]) == (None, None, "unknown")


# Break: monthly renewing lot expired this period with the next one not read → key judged dead (n5: same as nothing registered, treated as postpaid) / a one-off gift still used after expiring.
def test_expired_monthly_lot_falls_back_to_postpaid_but_one_off_gift_does_not():
    v = C.key_view(CLAUDE_KEY, [_claude_gift()], [], DEC28 + 600)
    assert (v["usable"], v["tier"]) == (True, C.TIER_POSTPAID) and "next one" in v["reason"]
    one_off = _claude_gift(starts_at=None)
    v = C.key_view(CLAUDE_KEY, [one_off], [], DEC28 + 600)
    assert (v["usable"], v["tier"]) == (False, None)
    assert C.key_view(CLAUDE_KEY, [], [], DEC28)["tier"] == C.TIER_POSTPAID    # nothing registered: postpaid (reaffirmed in n5)
