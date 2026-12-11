# -*- coding: utf-8 -*-
"""Estimation and judgment of "is the remaining quota enough to finish" (`src/model_accounts/taskcost.py`; spec `docs/design/pick.md` §3-§6).

All pure functions + an in-flight ledger in a temp dir; expected values hand-written. Each test states which production change would turn it red (Break: ...).
"""
from __future__ import annotations

import json
import os
import sys

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(_REPO, "src"), os.path.join(_REPO, "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import ledgerkit  # noqa: E402
from model_accounts import taskcost as TC  # noqa: E402

NOW = 1_900_000_000.0
M = "claude/subscription"


def _s(task, d5, d7=1.0, *, site="dev-harness/pod-launch", cat="feature", size="M", outcome="ok", start=NOW - 3600,
       end=NOW, model="claude-opus-5-5", effort="high"):
    return {"ticket": "t-" + task + str(start), "task": task, "site": site, "category": cat, "size": size, "meter": M,
            "model": model, "effort": effort, "account": "claude:claude", "start": start, "end": end,
            "delta": {"5h": d5, "7d": d7}, "outcome": outcome}


def _est(samples, **kw):
    base = dict(site="dev-harness/pod-launch", category="feature", size="M", meter=M, model="claude-opus-5-5",
                effort="high")
    base.update(kw)
    return TC.estimate(samples, **base)


def test_estimate_uses_quantile_of_most_specific_level_with_enough_samples():
    # Break: no layering (mixing in big samples from other call sites) / quantile computed as mean / layer order reversed.
    same = [_s("a%d" % i, v) for i, v in enumerate((10, 20, 30, 40, 50))]
    other = [_s("b%d" % i, 90, site="dev-harness/brain-ask") for i in range(5)]
    e = _est(same + other)
    assert e["basis"] == "quantile" and e["level"] == 1 and e["n"] == 5
    assert e["need"]["5h"] == 40          # P80 of 5 (nearest rank) = the 4th


def test_estimate_falls_back_to_coarser_level_then_sparse_then_meter_max_then_none():
    # Break: quantile estimate with too few samples / cold start invents a constant.
    three_other_size = [_s("c%d" % i, v, size="L") for i, v in enumerate((5, 6, 7))]
    e = _est(three_other_size)
    assert (e["basis"], e["level"]) == ("quantile", 2)          # size doesn't match -> layer 2 (call site x category) has 3 tasks
    e = _est([_s("d", 12), _s("e", 30, site="x/y")])
    assert (e["basis"], e["need"]["5h"]) == ("sparse", 12)      # layer 1 has only 1 task: use its max
    e = _est([_s("f", 33, model="claude-sonnet-5", site="x/y")])
    assert (e["basis"], e["need"]["5h"]) == ("meter-max", 33)   # nothing for this model x effort: max of any task on this meter
    assert _est([])["basis"] == "none" and _est([])["need"] == {}


def test_censored_floor_raises_the_estimate_and_resumed_segments_join_into_one_task():
    # Break: the limit-hit segment treated as a complete sample (underestimate never corrected) / continuation segments not joined.
    done = [_s("g%d" % i, 10) for i in range(3)]
    cut = _s("h", 55, outcome="limited")
    assert _est(done + [cut])["need"]["5h"] == 55
    segs = [_s("k", 30, outcome="limited", start=NOW - 7200, end=NOW - 3600), _s("k", 25, start=NOW - 3000, end=NOW)]
    u = [x for x in TC.units(segs) if x["meter"] == M]
    assert len(u) == 1 and u[0]["complete"] and u[0]["delta"]["5h"] == 55 and u[0]["segments"] == 2


def test_delta_drops_windows_that_reset_mid_task():
    # Break: window reset mid-run still subtracted (negative / absurdly small samples).
    b = {"5h": TC.reading(80, 95, NOW + 600), "7d": TC.reading(40, 97, NOW + 86400)}
    a = {"5h": TC.reading(10, 95, NOW + 18600), "7d": TC.reading(46, 97, NOW + 86400 + 3)}
    assert TC.delta(b, a) == {"7d": 6.0}


W = TC.METERS[M]


def test_enough_accounts_for_reservations_and_window_reset_before_task_ends():
    # Break: in-flight reservation not subtracted / "window resets before the task finishes" ignored.
    rd = {"5h": TC.reading(70, 95, NOW + 3600), "7d": TC.reading(10, 97, NOW + 86400 * 3)}
    need = {"5h": 30.0, "7d": 5.0}
    assert TC.enough(rd, need, windows=W, dur=None, now=NOW)["ok"] is False                 # 25 left < 30
    assert TC.enough(rd, need, windows=W, dur=7200.0, now=NOW)["ok"] is True                # resets in 1h: front part needs only 15
    v = TC.enough(rd, {"5h": 10.0, "7d": 1.0}, windows=W, dur=None, reserved={"5h": 20.0}, now=NOW)
    assert v["ok"] is False and v["until"] == NOW + 3600                                    # 20 in flight, 5 left < 10
    assert TC.enough({"7d": rd["7d"]}, need, windows=W, dur=None, now=NOW)["ok"] is None    # missing 5h reading = undecidable


def test_enough_checks_every_window_known_shortfall_beats_unknown():
    # Break: only checking windows present in the estimate (missing one that is already full) / one unreadable window hides another window's known shortfall (review 2026-12-06).
    full7 = {"5h": TC.reading(10, 95, NOW + 3600), "7d": TC.reading(97, 97, NOW + 86400)}
    v = TC.enough(full7, {"5h": 5.0}, windows=W, dur=None, now=NOW)
    assert v["ok"] is False and "7d fully used" in v["why"]
    short5 = {"5h": TC.reading(90, 95, NOW + 3600)}
    assert TC.enough(short5, {"5h": 30.0, "7d": 5.0}, windows=W, dur=None, now=NOW)["ok"] is False
    assert TC.enough({}, {}, windows=W, dur=None, now=NOW)["ok"] is True                   # no history, unreadable: not judged (D2)


def test_estimate_is_per_window_and_empty_samples_are_not_recorded(tmp_path):
    # Break: few samples in one window drag down another window's estimate / unreadable-after-run still records an empty sample (turning "no history" into "undecidable").
    sam = [_s("p%d" % i, 10.0 + i) for i in range(3)]
    for x in sam[:2]:
        x["delta"].pop("7d")
    e = _est(sam)
    assert e["windows"]["5h"]["basis"] == "quantile" and e["windows"]["7d"]["basis"] == "sparse"
    assert e["basis"] == "mixed" and set(e["need"]) == {"5h", "7d"}
    p = str(tmp_path / "tc.json")
    TC.record_open({"id": "t9", "account": "claude:claude", "meter": M, "before": {"5h": TC.reading(1, 95, NOW)},
                    "need": {}, "start": NOW, "task": {}}, path=p, now=NOW)
    assert TC.record_close("t9", outcome="ok", after={}, until=None, path=p, now=NOW + 5) is None
    assert TC.load(p)["samples"] == [] and TC.load(p)["tickets"] == {}


def test_record_open_check_runs_under_lock_and_can_refuse(tmp_path):
    # Break: enough-check and in-flight ticket recording not under the same lock -> two processes hand out the same headroom.
    p = str(tmp_path / "tc.json")
    assert TC.record_open({"id": "a", "account": "x", "meter": M, "need": {"5h": 50.0}, "start": NOW}, path=p, now=NOW)
    seen = []
    ok = TC.record_open({"id": "b", "account": "x", "meter": M, "need": {"5h": 50.0}, "start": NOW}, path=p, now=NOW,
                        check=lambda st: (seen.append(TC.reserved(st, "x", M, now=NOW)), False)[1])
    assert ok is False and seen == [{"5h": 50.0}] and list(TC.load(p)["tickets"]) == ["a"]


def test_runs_with_same_task_id_split_at_completion():
    # Break: same task id run again after finishing (a redo) is summed into one task, doubling the estimate.
    segs = [_s("z", 10, start=NOW - 9000, end=NOW - 8000), _s("z", 12, start=NOW - 5000, end=NOW - 4000)]
    us = TC.units(segs)
    assert sorted(u["delta"]["5h"] for u in us) == [10, 12] and all(u["complete"] for u in us)


def test_tickets_reserve_until_closed_and_samples_go_to_ledger_without_secrets(tmp_path):
    # Break: closing a ticket records no sample / expired tickets still reserve / ledger sample leaks other fields.
    p = str(tmp_path / "tc.json")
    before = {"5h": TC.reading(20, 95, NOW + 9000), "7d": TC.reading(30, 97, NOW + 400000)}
    TC.record_open({"id": "t1", "account": "claude:claude", "meter": M, "model": "claude-opus-5-5", "effort": "high",
                    "before": before, "need": {"5h": 12.0}, "start": NOW,
                    "task": {"site": "s/x", "category": "feature", "size": "", "id": "T"}}, path=p, now=NOW)
    TC.record_open({"id": "old", "account": "claude:claude", "meter": M, "need": {"5h": 50.0},
                    "start": NOW - TC.TICKET_TTL_S - 1}, path=p, now=NOW)
    st = TC.load(p)
    assert TC.reserved(st, "claude:claude", M, now=NOW) == {"5h": 12.0}
    after = {"5h": TC.reading(31, 95, NOW + 9000), "7d": TC.reading(33, 97, NOW + 400000)}
    s = TC.record_close("t1", outcome="ok", after=after, until=None, path=p, now=NOW + 1800)
    assert s["delta"] == {"5h": 11.0, "7d": 3.0} and s["task"] == "T"
    assert TC.load(p)["tickets"] == {} and len(TC.load(p)["samples"]) == 1
    ev = [r for r in ledgerkit.outbox_records() if r.get("name") == "task.cost"]
    assert len(ev) == 1 and ev[0]["detail"]["delta"] == {"5h": 11.0, "7d": 3.0}
    assert "before" not in json.dumps(ev[0])


def test_limited_close_records_floor_on_the_window_that_hit(tmp_path):
    # Break: the limit-hit segment has no lower bound (estimate never learns "not enough") / lower bound recorded on a window that wasn't hit.
    p = str(tmp_path / "tc.json")
    before = {"5h": TC.reading(60, 95, NOW + 5000), "7d": TC.reading(30, 97, NOW + 400000)}
    TC.record_open({"id": "t2", "account": "claude:claude", "meter": M, "before": before, "need": {}, "start": NOW,
                    "task": {"site": "s/x", "category": "c"}}, path=p, now=NOW)
    s = TC.record_close("t2", outcome="limited", after={}, until=NOW + 5010, path=p, now=NOW + 600)
    assert s["delta"] == {"5h": 35.0} and s["outcome"] == "limited"


def test_io_error_on_read_does_not_replace_the_ledger_with_an_empty_one(tmp_path, monkeypatch):
    # Break (review): transient unreadability (OSError) treated as a corrupt file -> moved aside, empty ledger written back, all in-flight tickets and samples lost.
    import builtins  # noqa: PLC0415
    p = str(tmp_path / "tc.json")
    TC.record_open({"id": "keep", "account": "x", "meter": M, "need": {}, "start": NOW}, path=p, now=NOW)
    real_open = builtins.open

    def flaky(f, *a, **k):
        if str(f) == p and (not a or "r" in a[0]):
            raise PermissionError("busy")
        return real_open(f, *a, **k)
    monkeypatch.setattr(builtins, "open", flaky)
    with pytest.raises(TC.StateBusy):
        TC.update(lambda st: st["tickets"].clear(), path=p)
    monkeypatch.setattr(builtins, "open", real_open)
    assert list(TC.load(p)["tickets"]) == ["keep"]


# ───────────────────────── token basis / self-calibration / plans (spec docs/design/pick-calibration.md) ─────────────────────────
def _ts(task, *, tokens, usd, delta=None, account="claude:claude", meter=M, outcome="ok", overlap=0, end=NOW,
        model="claude-opus-5-5", effort="high"):
    return {"ticket": "t-" + task + meter, "task": task, "site": "dev-harness/pod-launch", "category": "feature", "size": "M",
            "meter": meter, "model": model, "effort": effort, "account": account, "start": end - 3600, "end": end,
            "delta": dict(delta or {}), "outcome": outcome, "tokens": dict(tokens), "usd": usd, "overlap": overlap}


def test_token_estimate_joins_segments_across_meters_and_uses_quantile():
    # Break: token estimate joined per meter (a subscription limit hit + paid-key continuation of the same job split into two tasks, each underestimated) / not using the quantile.
    segs = []
    for i, usd in enumerate((1.0, 2.0, 3.0)):
        segs.append(_ts("a%d" % i, tokens={"output": usd * 25_000}, usd=usd / 2, outcome="limited", end=NOW - 100))
        segs.append(_ts("a%d" % i, tokens={"output": usd * 25_000}, usd=usd / 2, meter="claude/paid"))
    e = TC.estimate_tokens(segs, site="dev-harness/pod-launch", category="feature", size="M", model="claude-opus-5-5",
                           effort="high")
    assert (e["basis"], e["n"], e["usd"]) == ("quantile", 3, 3.0)
    assert e["tokens"]["output"] == 150_000


def test_rates_use_clean_segments_only_and_ratio_of_sums():
    # Break: concurrent segments (others' consumption mixed in) / failed segments used to calibrate "points per dollar" / mean of ratios instead of ratio of totals.
    s = [_ts("r1", tokens={"output": 1}, usd=1.0, delta={"5h": 2.0}),
         _ts("r2", tokens={"output": 1}, usd=3.0, delta={"5h": 10.0}),
         _ts("r3", tokens={"output": 1}, usd=1.0, delta={"5h": 50.0}, overlap=1),
         _ts("r4", tokens={"output": 1}, usd=1.0, delta={"5h": 50.0}, outcome="limited")]
    r = TC.rates(s, [{"account": "claude:claude", "window": "5h", "pct": 4.0, "usd": 1.0}])
    assert r["claude:claude|5h"] == {"k": 3.2, "n": 3, "usd": 5.0, "pct": 16.0}        # (2 + 10 + 4) / (1 + 3 + 1)


def test_rate_for_falls_back_to_plan_then_scales_across_plans(monkeypatch):
    # Break: conversion for accounts on other plans not scaled by the official multiplier (1% on a Max account is 5% on a Pro account, D3) / used with too few samples.
    from model_accounts import plans as PL  # noqa: PLC0415
    monkeypatch.setattr(PL, "ACCOUNT_PLANS", {"claude:pro1": {"plan": "claude-pro"}, "claude:max1": {"plan": "claude-max"},
                                              "claude:max2": {"plan": "claude-max"}})
    table = {"plan:claude-max|5h": {"k": 2.0, "n": 3, "usd": 9.0, "pct": 18.0},
             "claude:max1|5h": {"k": 9.0, "n": 2, "usd": 1.0, "pct": 9.0}}
    assert TC.rate_for(table, "claude:max1", "5h")["k"] == 2.0                # own account has too few -> same plan
    assert TC.rate_for(table, "claude:pro1", "5h")["k"] == 10.0                # Max 2% per dollar -> Pro 10% per dollar
    assert TC.rate_for({"plan:claude-max|5h": {"k": 2.0, "n": 2, "usd": 1.0, "pct": 18.0}}, "claude:pro1", "5h") is None


def test_ultra_converts_week_by_its_week_scale_and_leaves_5h_unscaled_as_assumed(monkeypatch):
    # Break: plan multipliers not per window -- Ultra (weekly 10 x Pro, 5h multiplier unpublished) 5h samples scaled 10x onto a Max account (invented multiplier),
    # or 7d not scaled either (4% of weekly quota on an Ultra account is 8% on a Max account).
    from model_accounts import plans as PL  # noqa: PLC0415
    monkeypatch.setattr(PL, "ACCOUNT_PLANS", {"claude:u": {"plan": "claude-ultra"}, "claude:m": {"plan": "claude-max"}})
    assert TC.plan_factor("claude:u", "claude:m", "7d") == (2.0, False)
    assert TC.plan_factor("claude:u", "claude:m", "5h") == (1.0, True)
    hist = [dict(_s("u%d" % i, 3.0, 4.0), account="claude:u") for i in range(3)]
    e = _est(hist, account="claude:m")
    assert e["need"] == {"5h": 3.0, "7d": 8.0} and e["plan_assumed"] is True
    table = {"plan:claude-ultra|7d": {"k": 1.0, "n": 3, "usd": 20.0, "pct": 20.0},
             "plan:claude-ultra|5h": {"k": 4.0, "n": 3, "usd": 5.0, "pct": 20.0}}
    assert TC.rate_for(table, "claude:m", "7d")["k"] == 2.0 and TC.rate_for(table, "claude:m", "5h") is None


def test_rate_needs_enough_percent_points_and_positive_k():
    # Break (review M5): readings have percentage-point granularity; segments summing to only 1-2 points (or 0) used as "points per dollar" -> estimated 0 = hits the limit halfway.
    few = {"claude:claude|5h": {"k": 0.5, "n": 5, "usd": 4.0, "pct": 2.0}}
    zero = {"claude:claude|5h": {"k": 0.0, "n": 5, "usd": 4.0, "pct": 0.0}}
    ok = {"claude:claude|5h": {"k": 3.0, "n": 5, "usd": 4.0, "pct": 12.0}}
    assert TC.rate_for(few, "claude:claude", "5h") is None and TC.rate_for(zero, "claude:claude", "5h") is None
    assert TC.rate_for(ok, "claude:claude", "5h")["k"] == 3.0


def test_shared_rates_from_the_calibration_summary_fill_in_for_a_thin_machine():
    # Break (review M9): the fleet-wide rate table from the server's daily calibration (rates in calibration.json) goes unused; each machine starts from scratch.
    local = {"claude:claude|5h": {"k": 9.0, "n": 1, "usd": 1.0, "pct": 9.0}}
    shared = {"claude:claude|5h": {"k": 3.0, "n": 8, "usd": 10.0, "pct": 30.0}, "bad": "x"}
    m = TC.merge_rates(local, shared)
    assert m["claude:claude|5h"]["k"] == 3.0 and "bad" not in m
    assert TC.merge_rates({"claude:claude|5h": {"k": 2.0, "n": 9, "usd": 9, "pct": 18}}, shared)["claude:claude|5h"]["k"] == 2.0


def test_estimate_prefers_token_path_and_scales_pct_history_by_plan(monkeypatch):
    # Break: with a token estimate and a conversion available, still estimating only from percentage history (D4: should be token-based) / cross-plan percentage samples not scaled.
    from model_accounts import plans as PL  # noqa: PLC0415
    monkeypatch.setattr(PL, "ACCOUNT_PLANS", {"claude:pro1": {"plan": "claude-pro"}, "claude:max1": {"plan": "claude-max"}})
    hist = [_ts("h%d" % i, tokens={"output": 100_000}, usd=2.0, delta={"5h": 4.0, "7d": 1.0}, account="claude:max1")
            for i in range(3)]
    e = TC.estimate(hist, site="dev-harness/pod-launch", category="feature", size="M", meter=M, model="claude-opus-5-5",
                    effort="high", account="claude:pro1")
    assert e["need"] == {"5h": 20.0, "7d": 5.0} and e["basis"] == "quantile"      # no rate table: percentage history x 5
    rt = {"claude:pro1|5h": {"k": 3.0, "n": 3, "usd": 6.0, "pct": 18.0}}
    e = TC.estimate(hist, site="dev-harness/pod-launch", category="feature", size="M", meter=M, model="claude-opus-5-5",
                    effort="high", account="claude:pro1", rate_table=rt)
    assert e["need"] == {"5h": 6.0, "7d": 5.0} and e["basis"] == "mixed"          # 5h via tokens: $2 x 3%/$
    assert e["windows"]["5h"]["basis"] == "tokens" and "estimated by tokens" in TC.describe(e)


def test_resumed_segments_on_different_plans_are_each_scaled_by_their_own_plan(monkeypatch):
    # Break (review M8): limit-hit account-switch segments joined first, then scaled as a whole by the first segment's plan -> Max segments treated as Pro, 5x underestimate.
    from model_accounts import plans as PL  # noqa: PLC0415
    monkeypatch.setattr(PL, "ACCOUNT_PLANS", {"claude:pro1": {"plan": "claude-pro"}, "claude:max1": {"plan": "claude-max"}})
    hist = []
    for i in range(3):
        hist.append(dict(_s("m%d" % i, 2.0, 1.0, end=NOW - 100), account="claude:pro1", outcome="limited"))
        hist.append(dict(_s("m%d" % i, 2.0, 1.0), account="claude:max1"))
    e = _est(hist, account="claude:pro1")
    assert e["need"]["5h"] == pytest.approx(12.0)               # 2 (Pro segment) + 2x5 (Max segment scaled to Pro)


def test_non_finite_numbers_never_reach_the_estimate():
    # Break (review M4): NaN / inf sneaking in via seeds or token usage -> every comparison False, "not enough" judged "enough".
    rows = [{"uid": "n1", "kind": "rate", "account": "claude:claude", "window": "5h", "pct": float("nan"), "usd": 1.0},
            {"uid": "n2", "kind": "task", "site": "a/b", "category": "c", "meter": M, "model": "claude-opus-5-5",
             "effort": "high", "account": "claude:claude", "start": NOW - 1, "end": NOW, "outcome": "ok",
             "delta": {"5h": float("inf")}},
            {"uid": "n3", "kind": "task", "site": "a/b", "category": "c", "meter": M, "model": "claude-opus-5-5",
             "effort": "high", "account": "claude:claude", "start": NOW - 1, "end": NOW, "outcome": "ok",
             "tokens": "oops"},
            {"_bad": "line 9 is not JSON"}]
    r = TC.import_seed(rows, source="s", path=None, dry_run=True)
    assert (r["task"], r["rate"], len(r["bad"])) == (0, 0, 4) and "line 9 is not JSON" in r["bad"]
    with pytest.raises(ValueError):
        PL_tokens({"output": float("nan")})
    assert TC._num(float("nan")) is None and TC._num(float("inf")) is None


def test_bad_seed_rows_never_land_and_never_echo_their_values(tmp_path):
    # Break (review round 2 must 1): a wrongly typed field (model is a list) lands in the ledger -> every later pick raises;
    # bad-row errors echo caller-supplied values verbatim (could be credentials, iron rule 9); overlap=inf makes the whole import raise OverflowError.
    secret = "sk-ant-oat01-" + "Zz9" * 10
    base = {"kind": "task", "site": "a/b", "category": "c", "meter": M, "model": "claude-opus-5-5", "effort": "high",
            "account": "claude:claude", "start": NOW - 1, "end": NOW, "outcome": "ok", "delta": {"5h": 1.0}}
    rows = [dict(base, uid="b1", model=["x"]), dict(base, uid="b2", overlap=secret), dict(base, uid="b3", overlap=float("inf")),
            dict(base, uid="b4", meter="nope"), dict(base, uid="b5", usd=-1), dict(base, uid="ok1")]
    p = str(tmp_path / "tc.json")
    r = TC.import_seed(rows, source="s", path=p)
    assert (r["task"], len(r["bad"])) == (1, 5) and secret not in json.dumps(r)
    _est(TC.load(p)["samples"])                                 # the row that landed in the ledger does not make estimation raise

    class Odd(dict):                                            # unexpected exceptions (message carrying values) also report only the type name
        def get(self, k, default=None):
            if k == "tokens":
                raise ValueError(secret)
            return dict.get(self, k, default)
    r2 = TC.import_seed([Odd(base, uid="odd")], source="s", path=None, dry_run=True)
    assert len(r2["bad"]) == 1 and secret not in json.dumps(r2) and "ValueError" in r2["bad"][0]


def PL_tokens(u):
    from model_accounts import plans as PL  # noqa: PLC0415
    return PL.tokens_of(u)


def test_a_ticket_opened_later_marks_the_earlier_one_as_overlapped(tmp_path):
    # Break (review #23): only the later ticket marked concurrent; the earlier one closes as a "clean segment" and calibrates points per dollar (others' consumption mixed in).
    p = str(tmp_path / "tc.json")
    TC.record_open({"id": "a", "account": "claude:claude", "meter": M, "start": NOW}, path=p, now=NOW)
    TC.record_open({"id": "b", "account": "claude:claude", "meter": M, "start": NOW + 1}, path=p, now=NOW + 1)
    tk = TC.load(p)["tickets"]
    assert (tk["a"]["overlap"], tk["b"]["overlap"]) == (1, 1)


def test_paid_segment_with_only_a_cost_is_still_recorded(tmp_path):
    # Break (review #24): a paid segment reported actual spend but no tokens -> sample dropped, dollar basis learns nothing.
    p = str(tmp_path / "tc.json")
    TC.record_open({"id": "c", "account": "claude-api:claude", "meter": "claude/paid", "model": "claude-opus-5-5",
                    "start": NOW - 60, "task": {"site": "a/b", "category": "c", "size": "M"}}, path=p, now=NOW - 60)
    s = TC.record_close("c", outcome="ok", after={}, until=None, path=p, now=NOW, cost_usd=1.25)
    assert s is not None and s["cost_usd"] == 1.25 and s["usd"] is None and s["usd_kind"] == "api-equivalent"


def test_unit_with_a_segment_missing_tokens_is_only_a_lower_bound():
    # Break (review #25): a task with a segment lacking tokens enters the quantile as a "complete" dollar amount -> underestimate.
    segs = [_ts("p%d" % i, tokens={"output": 50_000}, usd=1.0, outcome="limited", end=NOW - 100) for i in range(3)]
    segs += [dict(_ts("p%d" % i, tokens={}, usd=None, meter="claude/paid"), usd=None) for i in range(3)]
    u = [x for x in TC.units(segs, by_meter=False)]
    assert all(x["usd_partial"] for x in u)
    e = TC.estimate_tokens(segs, site="dev-harness/pod-launch", category="feature", size="M", model="claude-opus-5-5",
                           effort="high")
    assert e is None or e.get("basis") != "quantile"


def test_estimate_multiplies_calibration_factor_but_keeps_raw():
    # Break: correction factor not applied (self-learning ineffective) / ticket records only the corrected value (next calibration compares corrected values, compounding drift).
    hist = [_s("f%d" % i, 10.0, 2.0) for i in range(3)]
    doc = {"factors": {"model=claude-opus-5-5|effort=high": {"factor": 1.5, "n": 7, "median": 1.2}}}
    e = _est(hist, factors=doc)
    assert e["raw"] == {"5h": 10.0, "7d": 2.0} and e["need"] == {"5h": 15.0, "7d": 3.0}
    assert e["factor"]["key"] == "model=claude-opus-5-5|effort=high" and "×1.50" in TC.describe(e)


def test_import_seed_is_idempotent_reports_bad_rows_and_feeds_rates(tmp_path):
    # Break: same seed batch imported twice is recorded twice / bad rows silently dropped / rate seeds not used in "points per dollar" calibration.
    p = str(tmp_path / "tc.json")
    rows = [{"uid": "u1", "kind": "task", "site": "dev-harness/pod-launch", "category": "feature", "meter": M,
             "model": "claude-opus-5-5", "effort": "high", "account": "claude:claude", "start": NOW - 10, "end": NOW,
             "outcome": "ok", "delta": {"5h": 7.0}, "tokens": {"output": 10_000}},
            {"uid": "r1", "kind": "rate", "account": "claude:claude", "window": "7d", "pct": 3.0, "usd": 2.0},
            {"uid": "x1", "kind": "task", "site": "a/b"},
            {"kind": "rate"}]
    r = TC.import_seed(rows, source="dev-harness/account-quota", path=p)
    assert (r["task"], r["rate"], r["dup"], len(r["bad"])) == (1, 1, 0, 2)
    assert "category must be a non-empty string" in r["bad"][0]
    r2 = TC.import_seed(rows, source="dev-harness/account-quota", path=p)
    assert (r2["task"], r2["rate"], r2["dup"]) == (0, 0, 2)
    st = TC.load(p)
    assert st["samples"][0]["usd"] == 0.2 and st["samples"][0]["seed"] == "dev-harness/account-quota"
    assert TC.rates(st["samples"], st["rate_seeds"])["claude:claude|7d"]["k"] == 1.5


def test_paid_segment_with_tokens_is_recorded_without_windows(tmp_path):
    # Break: a paid-key segment with tokens not recorded (token estimate misses the continuation) / a paid segment without tokens recorded as an empty sample.
    p = str(tmp_path / "tc.json")
    base = {"account": "claude-api:claude", "meter": "claude/paid", "model": "claude-opus-5-5", "effort": "high",
            "before": {}, "need": {}, "start": NOW - 60, "task": {"site": "a/b", "category": "c", "size": "", "id": "9"}}
    TC.record_open(dict(base, id="p1"), path=p, now=NOW - 60)
    TC.record_open(dict(base, id="p2"), path=p, now=NOW - 60)
    assert TC.record_close("p1", outcome="ok", after={}, until=None, path=p, now=NOW) is None
    s = TC.record_close("p2", outcome="ok", after={}, until=None, path=p, now=NOW, usage={"output": 1_000_000},
                        cost_usd=19.5)
    assert s["delta"] == {} and s["usd"] == 20.0 and s["cost_usd"] == 19.5 and s["usd_kind"] == "api-equivalent"


def test_actual_cost_never_feeds_the_token_estimate(tmp_path):
    # Break (#3): actual paid spend (discounts / other prices) used as API-equivalent dollars in token estimation / self-calibration -> estimates skew when actual price deviates from list price;
    # old v0.6.0 samples (`usd_kind=actual`) still treated as API-equivalent.
    old = dict(_ts("o1", tokens={"output": 1_000_000}, usd=3.0), usd_kind="actual")
    assert TC.api_usd(old) == 20.0                                  # recomputed from tokens (Opus output $20 / million)
    assert TC.api_usd(dict(old, tokens={})) is None                 # only actual spend: excluded from API-equivalent basis
    assert TC.units([old], by_meter=False)[0]["usd"] == 20.0
    r = TC.rates([dict(old, delta={"5h": 4.0})])
    assert r["claude:claude|5h"]["usd"] == 20.0


def test_malformed_marker_is_never_persisted_and_the_original_is_kept(tmp_path):
    # Break (dev-review v0.6.1 #24): the `malformed` marker from `load` written back by `update` -> ledger stays "corrupt" even after the file is fixed,
    # calibrate refuses to publish forever; or the corrupt original is overwritten when normalizing to empty (no evidence kept).
    p = tmp_path / "tc.json"
    p.write_text('{"tickets": {}, "samples": {"oops": 1}}', encoding="utf-8")
    assert TC.load(str(p))["malformed"] == ["samples"]
    TC.update(lambda st: None, path=str(p))
    assert "malformed" not in TC.load(str(p)) and "malformed" not in json.loads(p.read_text(encoding="utf-8"))
    kept = [x for x in os.listdir(tmp_path) if x.startswith("tc.json.malformed-")]
    assert kept and '"oops"' in (tmp_path / kept[0]).read_text(encoding="utf-8")
    p.write_text('{"tickets": {}, "samples": [], "malformed": ["samples"]}', encoding="utf-8")   # marker written back by an older version
    assert "malformed" not in TC.load(str(p))


def test_malformed_state_keeps_its_live_file_when_the_rewrite_fails(tmp_path, monkeypatch):
    # Break (dev-review v0.6.1 round 2 #15/#33): corrupt in-flight ledger moved aside first, then write-back fails -> the live copy is gone, intact in-flight tickets lost with it.
    from model_accounts._internal import atomicio
    p = tmp_path / "tc.json"
    raw = '{"tickets": {"t1": {"account": "claude:claude"}}, "samples": {"oops": 1}}'
    p.write_text(raw, encoding="utf-8")

    def boom(*_a, **_k):
        raise OSError("disk full")
    monkeypatch.setattr(atomicio, "write_json_atomic", boom)
    with pytest.raises(TC.StateBusy):
        TC.update(lambda st: None, path=str(p))
    assert p.read_text(encoding="utf-8") == raw


def test_settled_keep_windows_match_the_credit_staleness_limits():
    # Break (dev-review v0.6.1 #27): local retention of finished spend and credit's mirror / balance freshness limit defined separately; changing one doesn't update the other.
    from model_accounts import credit as CR
    assert TC.SETTLED_KEEP_S == CR.MIRROR_MAX_AGE_S
    assert TC.SETTLED_KEEP_UNMIRRORED_S == CR.STALE_DAYS * 86400
