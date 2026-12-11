# -*- coding: utf-8 -*-
"""Account reserve lines (`src/model_accounts/reserve.py`; spec `docs/design/pick.md` §2a; task q-poolnext n2, 2026-12-05).

Fake probes / fake quota headers / fake ledger rows; no processes, no database, no network. Expectations are hand-written.
Each test states which production change turns it red (Break: ...).
"""
from __future__ import annotations

import os
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(_REPO, "src"), os.path.join(_REPO, "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import fakehost  # noqa: E402,F401  -- the pool repo's fake host (balance finds the host root through it)
from model_accounts import balance as B  # noqa: E402
from model_accounts import claudepool as CP  # noqa: E402
from model_accounts import failover as F  # noqa: E402
from model_accounts import modelorder as MO  # noqa: E402
from model_accounts import pool  # noqa: E402
from model_accounts import quotaboard as QB  # noqa: E402
from model_accounts import reserve as RV  # noqa: E402
from model_accounts import status as S  # noqa: E402
from model_accounts import taskcost as TC  # noqa: E402

NOW = 1_900_000_000.0
R5, R7 = NOW + 3600, NOW + 3 * 86400
TOK = {"claude": "sk-ant-oat01-" + "Aa1" * 20, "claude_all": "sk-ant-oat01-" + "Bb2" * 20}


def avail(s, w, **extra):
    return dict({"usable": True, "session_pct": s, "week_pct": w, "reason": "usable", "resets": {"5h": R5, "7d": R7}},
                **extra)


def test_registry_is_the_decided_rule_and_only_families_whose_every_picker_honours_it():
    # Break: the rule registered wrong (line not 90 / claude_all also gets a line / a line by default); or a codex / agy
    # account registered (their direct picking entry points ignore reserve lines = silently ineffective).
    assert RV.lines("claude:claude") == {"7d": 90.0}
    assert RV.lines("claude:claude_all") == {} and RV.lines("codex:codex") == {}
    for acc in RV.RESERVES:
        assert acc.split(":", 1)[0] in RV.FAMILIES, acc


def test_hit_is_at_or_over_the_line_and_counts_per_model_week_axes():
    # Break: judged with `>` (the rule says ">= 90%": exactly 90 is not handed out either) / per-model weekly axes ignored /
    # reset time not carried / a missing number treated as reached.
    assert RV.hit("claude:claude", avail(10, 89)) is None
    h = RV.hit("claude:claude", avail(10, 90))
    assert (h["window"], h["used"], h["line"], h["reset_at"]) == ("7d", 90.0, 90.0, R7)
    h = RV.hit("claude:claude", dict(avail(10, 40), week_models={"7d_opus": 93}, resets={"7d_opus": R7 + 5}))
    assert (h["window"], h["reset_at"]) == ("7d_opus", R7 + 5)
    assert RV.hit("claude:claude", {"usable": True, "session_pct": 99, "week_pct": None}) is None
    assert RV.hit("claude:claude_all", avail(10, 99)) is None


def test_apply_marks_unusable_as_reserved_and_leaves_harder_verdicts_alone():
    # Break: still usable at the line (automated tasks eat the owner's 10%) / reaching the line indistinguishable from "no
    # quota" / a rate-limited verdict rewritten as "reserve line reached".
    d = RV.apply("claude:claude", avail(5, 91))
    assert d["usable"] is False and RV.is_reserved(d) and d["reason"].startswith(RV.REASON_PREFIX)
    assert d["reset_at"] == R7 and F.quota_state(d) == F.QUOTA_EXHAUSTED
    limited = {"usable": False, "session_pct": 100, "week_pct": 95, "reason": "rate limited", "reset_at": R5}
    assert RV.apply("claude:claude", limited) == limited and not RV.is_reserved(RV.apply("claude:claude", limited))
    assert RV.apply("claude:claude_all", avail(5, 99)) == avail(5, 99)


def _pick(probes, **kw):
    return CP.pick(caller="test/reserve", model="claude-opus-5-5", allow_paid=False, token_source=dict(TOK),
                   config_dir=lambda n: "/tmp/cfg-" + n, order=["claude", "claude_all"], now=NOW,
                   probe_fn=lambda n, _t: probes[n], state={"cooldowns": {}, "backoff": {}}, key_state={},
                   mirror={"ok": False}, tiers=("subscription",), record=False, **kw)


def test_claude_pool_skips_a_reserved_account_and_says_reserved_not_exhausted():
    # Break: generic picking (Gideon's runner, dev-harness process launch) ignores the reserve line and picks claude at 91%
    # weekly as "most headroom"; or the reason says "probed: no quota" (board / logs cannot tell the difference).
    c = _pick({"claude": avail(5, 91), "claude_all": avail(60, 80)})
    assert isinstance(c, CP.Choice) and c.account == "claude:claude_all"
    assert c.skipped["claude:claude"].startswith(RV.REASON_PREFIX)
    w = _pick({"claude": avail(5, 91), "claude_all": {"usable": False, "week_pct": 100, "reason": "used up"}})
    assert isinstance(w, CP.Wait) and w.reasons["claude:claude"].startswith(RV.REASON_PREFIX) and w.until == R7


CHAIN = MO.parse_chain("opus 5.5 high -> gemini-4-neon high")
TASK = pool.Task(site="dev-harness/pod-launch", category="feature", size="M", id="r-1")


def _go(tmp_path, probes, monkeypatch, *, extra=None, d7=10.0):
    from model_accounts import plans as PL  # noqa: PLC0415
    monkeypatch.setattr(PL, "ACCOUNT_PLANS", dict(PL.ACCOUNT_PLANS, **{
        "claude:claude": {"plan": "claude-max"}, "claude:claude_all": {"plan": "claude-max"}}))   # same plan: test only the reserve line
    p = str(tmp_path / "tc.json")
    TC.update(lambda st: st["samples"].extend(
        {"ticket": "s%d" % i, "task": "old%d" % i, "site": TASK.site, "category": TASK.category, "size": TASK.size,
         "meter": "claude/subscription", "model": "claude-opus-5-5", "effort": "high", "account": "claude:claude_all",
         "start": NOW - 7200, "end": NOW - 3600, "delta": {"5h": 1.0, "7d": d7}, "outcome": "ok"} for i in range(3)),
        path=p)
    copts = dict(token_source=dict(TOK), config_dir=lambda n: str(tmp_path / n), order=["claude", "claude_all"],
                 probe_fn=lambda n, _t: probes[n], state={"cooldowns": {}, "backoff": {}}, mirror={"ok": False},
                 key_state={})
    readers = {"agy_usage": lambda: {"ok": True, "readings": []}, "factors": None}
    readers.update(extra or {})
    return pool.pick_for(TASK, CHAIN, caller="test/reserve", claude=copts, agy={"mirror": {"ok": False}, "key_state": {}},
                         now=NOW, path=p, readers=readers)


def test_pick_for_counts_the_estimate_against_the_reserve_line(tmp_path, monkeypatch):
    # Break: "enough to finish?" ignores the reserve line (used + estimate > 90% must not get claude either) -- claude at 85%
    # weekly with a 10% estimate gets dispatched and ends at 95%. claude_all is at 96% weekly (10 does not fit either) =>
    # both go through the "enough?" check, and claude's reason must be the reserve line.
    t = _go(tmp_path, {"claude": avail(5, 85), "claude_all": avail(5, 96)}, monkeypatch)
    reasons = t.reasons if isinstance(t, pool.Wait) else t.skipped
    assert isinstance(t, pool.Wait) or t.choice.account != "claude:claude", t
    why = [v for k, v in reasons.items() if k.endswith("claude:claude")]
    assert why and "reserve line 90%" in why[0], reasons
    t2 = _go(tmp_path / "b", {"claude": avail(5, 80), "claude_all": avail(5, 96)}, monkeypatch)
    assert isinstance(t2, pool.Ticket) and t2.choice.account == "claude:claude"      # 80 + 10 = 90 <= 90: handed out


def test_fresh_probe_reports_reserved_as_blocked(tmp_path, monkeypatch):
    # Break: unknown at pick time, the live probe (D1) reads claude at 92% weekly -> not run through the reserve line and
    # handed out blindly as "read OK, judge as usual".
    unknown = {"usable": False, "quota_unknown": True, "reason": "quota request failed"}
    used = {"usable": False, "week_pct": 100, "reason": "used up", "reset_at": R7}
    t = _go(tmp_path, {"claude": unknown, "claude_all": used}, monkeypatch,
            extra={"claude_now": lambda n, _t: avail(5, 92)})
    assert isinstance(t, pool.Wait) or t.choice.account != "claude:claude", t
    reasons = t.reasons if isinstance(t, pool.Wait) else t.skipped
    assert any(k.endswith("claude:claude") and RV.REASON_PREFIX in v for k, v in reasons.items()), reasons


def test_balance_probe_account_applies_the_reserve_for_dev_harness_callers(monkeypatch, tmp_path):
    # Break: the legacy dev-harness interface (pick-account / switching / account-failover status all go through
    # `balance.probe_account`) ignores the reserve line.
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / ".oauth-token").write_text("sk-ant-oat01-" + "K" * 60 + "\n", encoding="utf-8")
    monkeypatch.setattr(B, "_quota_request", lambda *a, **k: {"http_status": 200, "headers": {}, "body": "", "error": ""})
    from model_accounts import quotahdr as Q  # noqa: PLC0415
    monkeypatch.setattr(Q, "decide", lambda **kw: avail(10, 95))
    v = B.probe_account("claude", reply_probe=True, session_max=95, week_max=97, model="high", timeout=5,
                        home=str(home), usage_cache=None, ttl=0, now=NOW)
    assert RV.is_reserved(v) and F.quota_state(v) == F.QUOTA_EXHAUSTED
    row = S.account_row(account="claude", logged_in=True, has_token=True, probe_decision=v)
    assert row["verdict"].startswith("⏸") and RV.REASON_PREFIX in row["verdict"] and not row["verdict"].startswith("❌")


def test_board_cells_say_reserved_for_ha_and_unreserved_accounts_are_untouched():
    # Break: the board / HA cannot show "reserve line reached" for claude at 91% weekly (it must be distinguishable from
    # exhausted); or accounts without a line also get the fields.
    def r(acc, pct):
        return {"account": acc, "window": "7d", "source": "C2", "used_pct": pct, "null_reason": "", "resets_at": R7,
                "captured_at": NOW - 30, "host": "server", "caller": "x", "raw": {}}
    b = QB.board({"quota": [r("claude:claude", 91.0), r("claude:claude_all", 95.0)],
                  "collectors": [{"name": "server:claude-probe", "last_run_at": NOW - 30, "detail": {}}]}, now=NOW)
    cell = b["accounts"]["claude:claude"]["windows"]["7d"]
    assert (cell["reserve_pct"], cell["reserved"]) == (90.0, True) and RV.REASON_PREFIX in cell["reserve_note"]
    assert b["accounts"]["claude:claude"]["reserve"]["reserved"] is True
    assert "reserve_pct" not in b["accounts"]["claude:claude_all"]["windows"]["7d"]
    assert "reserve" not in b["accounts"]["claude:claude_all"]


def _bal(probes, monkeypatch, tmp_path, *, logged, **kw):
    monkeypatch.setattr(B, "logged_in_accounts", lambda order, home=None: list(logged))
    return B.balance(order=["claude_all", "claude"], home=str(tmp_path), use_cache=False, now=NOW,
                     probe_fn=lambda a: dict(probes[a], account=a), **kw)


def test_legacy_balancer_never_falls_back_to_a_reserved_account(monkeypatch, tmp_path):
    # Break (dev-review v0.6.1 #3/#4): when nothing is usable, the dev-harness pick-account balancer (`balance.balance`)
    # falls back to the most headroom across all accounts -- claude at the line (92%) beats rate-limited claude_all (100%);
    # or with a single logged-in account it hands it out without probing.
    exhausted = {"usable": False, "session_pct": 100, "week_pct": 100, "reason": "rate limited"}
    v = _bal({"claude": avail(5, 92), "claude_all": exhausted}, monkeypatch, tmp_path, logged=["claude_all", "claude"])
    assert v["account"] == "claude_all" and v["degraded"], v                 # fallback picks among accounts below the line
    v = _bal({"claude": avail(5, 92)}, monkeypatch, tmp_path, logged=["claude"])
    assert v["account"] is None and v["reserved_all"] and RV.REASON_PREFIX in v["reason"], v
    v = _bal({"claude": avail(5, 50)}, monkeypatch, tmp_path, logged=["claude"])
    assert v["account"] == "claude", v
    # the owner's own interactive session (`--owner-session`): that slice is reserved for it
    v = _bal({"claude": avail(5, 92)}, monkeypatch, tmp_path, logged=["claude"], honor_reserve=False)
    assert v["account"] == "claude", v


def test_legacy_balancer_fallback_skips_an_at_line_account_that_also_carries_a_harder_verdict(monkeypatch, tmp_path):
    # Break (dev-review v0.6.1 round 2 #2/#3): `reserve.apply` does not tag already-unusable verdicts as `reserved` ->
    # claude with "5h full + weekly 92" or "weekly 98 (over week_max)" still enters the fallback; or claude whose lined
    # window is unreadable (cannot probe) is handed out by the second tier as "cannot probe".
    no_pct = {"usable": False, "reason": "auth failed"}                        # claude_all: no percentages
    for claude in ({"usable": False, "session_pct": 100, "week_pct": 92, "reason": "5h full"},
                   {"usable": False, "session_pct": 10, "week_pct": 98, "reason": "weekly over threshold"},
                   {"usable": False, "quota_unknown": True, "reason": "quota headers unreadable"}):
        v = _bal({"claude": claude, "claude_all": no_pct}, monkeypatch, tmp_path, logged=["claude", "claude_all"])
        assert v["account"] == "claude_all" and v["degraded"], (claude, v)
        v = _bal({"claude": claude}, monkeypatch, tmp_path, logged=["claude"])
        assert v["account"] is None and v["reserved_all"], (claude, v)
    # below the line, just hitting another limit: fallback still works (the reserve line governs only the line)
    v = _bal({"claude": {"usable": False, "session_pct": 96, "week_pct": 50, "reason": "5h over threshold"},
              "claude_all": {"usable": False, "session_pct": 100, "week_pct": 100, "reason": "used up"}},
             monkeypatch, tmp_path, logged=["claude_all", "claude"])
    assert v["account"] == "claude", v


def test_legacy_balancer_cli_exits_75_instead_of_naming_a_reserved_account(monkeypatch, capsys):
    # Break: with only at-line accounts left, the CLI still prints the first in the order (possibly the at-line one), and
    # the caller takes it as "selected".
    monkeypatch.setattr(B, "balance", lambda **kw: {"account": None, "reserved_all": True, "reason": "reserve line reached"})
    assert B.main(["--order", "claude claude_all"]) == B.EX_NO_ACCOUNT
    assert capsys.readouterr().out == ""
    seen = {}
    monkeypatch.setattr(B, "balance", lambda **kw: seen.update(kw) or {"account": "claude", "reason": "ok"})
    assert B.main(["--owner-session"]) == 0 and seen["honor_reserve"] is False


def test_headroom_counts_against_the_reserve_line():
    # Break (#15): dev-harness card dispatch judges "enough to finish?" with `balance.headroom` -- the line is ignored, so
    # claude at 82% weekly counts as 18% left.
    assert B.headroom(10, 82, "claude") == 8 and B.headroom(10, 82, "claude_all") == 18 and B.headroom(10, 82) == 18
    assert B.headroom(None, None, "claude") is None


def test_unreadable_line_window_is_probe_unknown_not_below_the_line():
    # Break (#22): claude's weekly usage unreadable (quota headers lack 7d) -> treated as below the line and handed to
    # automated tasks (undecidable != passed).
    d = RV.apply("claude:claude", {"usable": True, "session_pct": 10, "week_pct": None, "reason": "usable"})
    assert d["usable"] is False and d["quota_unknown"] is True and d["reserve_unknown"] == ["7d"]
    assert F.quota_state(d) == F.QUOTA_UNKNOWN and not RV.is_reserved(d)
    # a readable per-model weekly axis counts as readable
    assert RV.apply("claude:claude", {"usable": True, "week_pct": None, "week_models": {"7d_opus": 40}})["usable"] is True
    # accounts without a line are unaffected
    assert RV.apply("claude:claude_all", {"usable": True, "week_pct": None})["usable"] is True


def test_board_cell_at_100_is_exhausted_not_reserved():
    # Break (#23): a fully used (100%) weekly cell is also tagged "reserve line reached" -- HA shows "exhausted" as "reserve
    # line reached".
    cell = RV.board_cell("claude:claude", "7d", {"used_pct": 100.0})
    assert cell["reserved"] is False and "reserve_note" not in cell and cell["reserve_pct"] == 90.0
    assert RV.board_cell("claude:claude", "7d", {"used_pct": 90.0})["reserved"] is True


def test_fit_counts_the_task_models_own_weekly_axis():
    # Break (dev-review v0.6.1 #21): "enough to finish?" only looks at the all-model weekly axis -- claude's Opus axis at 85%,
    # all-model at 40%: a 10% Opus task is judged enough and ends with Opus at 95%, past the line. Other models' weekly
    # axes do not gate this model's tasks.
    d = avail(5, 40, week_models={"7d_opus": 85}, resets={"5h": R5, "7d": R7, "7d_opus": R7 + 9})
    rd = pool._claude_readings(d, "claude-opus-5-5")
    assert rd["7d"]["used"] == 85.0 and rd["7d"]["resets_at"] == R7 + 9
    assert pool._claude_readings(d, "claude-sonnet-5-5")["7d"]["used"] == 40.0
    assert pool._claude_readings(d)["7d"]["used"] == 85.0                     # unknown model: err on the strict side
