# -*- coding: utf-8 -*-
"""Per-task account picking (`src/model_accounts/pool.py::pick_for` / `finish`; spec `docs/design/pick.md` §1-§6).

Fake tokens / fake probes / fake agy `/usage` (injected via `claude=` / `readers=`), in-flight ledger under `tmp_path`; no
processes, no database, no network. Expectations are hand-written. Each test states which production change turns it red
(Break: ...).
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
from model_accounts import cli  # noqa: E402
from model_accounts import modelorder as MO  # noqa: E402
from model_accounts import pool  # noqa: E402
from model_accounts import taskcost as TC  # noqa: E402

NOW = 1_900_000_000.0
TOK = {"claude": "sk-ant-oat01-" + "Aa1" * 20, "claude_all": "sk-ant-oat01-" + "Bb2" * 20}
TASK = pool.Task(site="dev-harness/pod-launch", category="feature", size="M", id="1234567")
CHAIN = MO.parse_chain("opus 5.5 high -> gemini-4-neon high")
R5, R7 = NOW + 3600, NOW + 86400 * 3


@pytest.fixture(autouse=True)
def _same_plan(monkeypatch):
    """Two fake Claude accounts on the same plan: these tests cover falling through / enough-or-not; cross-plan conversion
    is in `tests/test_taskcost.py` (in the real registry the two plans differ, samples would be scaled across accounts and
    the hand-written percentage expectations would no longer hold)."""
    from model_accounts import plans as PL  # noqa: PLC0415
    monkeypatch.setattr(PL, "ACCOUNT_PLANS", dict(PL.ACCOUNT_PLANS, **{
        "claude:claude": {"plan": "claude-max", "checked": "test", "evidence": "test: both accounts on the same plan"},
        "claude:claude_all": {"plan": "claude-max", "checked": "test", "evidence": "test: both accounts on the same plan"}}))


def avail(s, w):
    return {"usable": True, "session_pct": s, "week_pct": w, "reason": "usable", "resets": {"5h": R5, "7d": R7}}


UNKNOWN = {"usable": False, "quota_unknown": True, "reason": "quota request failed"}


def _usage(used=10.0, ok=True):
    if not ok:
        return {"ok": False, "readings": [], "error": "unreadable"}
    return {"ok": True, "readings": [{"window": "5h@gemini", "used_pct": used, "resets_at": R5},
                                     {"window": "7d@gemini", "used_pct": used, "resets_at": R7}]}


def _samples(path, d5, d7, n=3):
    TC.update(lambda st: st["samples"].extend(
        {"ticket": "s%d" % i, "task": "old%d" % i, "site": TASK.site, "category": TASK.category, "size": TASK.size,
         "meter": "claude/subscription", "model": "claude-opus-5-5", "effort": "high", "account": "claude:claude",
         "start": NOW - 7200, "end": NOW - 3600, "delta": {"5h": d5, "7d": d7}, "outcome": "ok"} for i in range(n)),
        path=path)


def _go(tmp_path, probes, *, usage=None, order=CHAIN, extra=None, **kw):
    copts = dict(token_source=dict(TOK), config_dir=lambda n: str(tmp_path / n), order=["claude", "claude_all"],
                 probe_fn=lambda n, _t: probes[n], state={"cooldowns": {}, "backoff": {}}, mirror={"ok": False},
                 key_state={})
    readers = {"agy_usage": lambda: usage if usage is not None else _usage()}
    readers.update(extra or {})
    return pool.pick_for(TASK, order, caller="test/pick-for", claude=copts, agy={"mirror": {"ok": False}, "key_state": {}},
                         now=NOW, path=str(tmp_path / "tc.json"), readers=readers, **kw)


def test_undefined_order_is_reported_not_defaulted(tmp_path):
    # Break: with no order defined the pool picks a default order for the tool (decision n2: the tool's definition rules).
    r = _go(tmp_path, {}, order=None)
    assert isinstance(r, pool.Undefined) and r.site == TASK.site


def test_insufficient_account_is_skipped_for_one_that_can_finish(tmp_path):
    # Break: handed out whenever there is quota, ignoring whether it is enough to finish (decision n1) / an insufficient
    # account not avoided, no next account tried in the same entry.
    p = str(tmp_path / "tc.json")
    _samples(p, 10.0, 80.0)                                   # similar tasks need 5h 10%, 7d 80%
    t = _go(tmp_path, {"claude": avail(70, 20), "claude_all": avail(75, 10)})
    assert isinstance(t, pool.Ticket) and t.choice.account == "claude:claude_all"
    assert t.need == {"5h": 10.0, "7d": 80.0} and t.basis == "quantile"
    assert any("not enough" in v and "claude:claude" in k for k, v in t.skipped.items())
    assert TOK["claude_all"] not in json.dumps(t.public())


def test_model_exhausted_moves_to_next_model_in_tool_order_never_beyond(tmp_path):
    # Break: when no Opus account suffices, not moving to the next model in the tool's order / after the chain is exhausted,
    # downgrading to a model the tool did not list.
    p = str(tmp_path / "tc.json")
    _samples(p, 40.0, 5.0)
    probes = {"claude": avail(70, 20), "claude_all": avail(80, 20)}
    t = _go(tmp_path, probes)
    assert (t.candidate.model, t.tier, t.choice.account) == ("gemini-4-neon", "subscription", "agy:google")
    w = _go(tmp_path, probes, order=CHAIN[:1])
    assert isinstance(w, pool.Wait) and w.until == R5           # enough once the 5h window resets
    assert all("gemini" not in k for k in w.reasons)


def test_unjudgeable_account_is_given_only_after_whole_order_has_nothing(tmp_path):
    # Break: "cannot probe" treated as enough (rule 7) / Wait as soon as no account in the chain is judged and enough (one
    # probe failure stops everything, D1).
    p = str(tmp_path / "tc.json")
    _samples(p, 30.0, 5.0)
    t = _go(tmp_path, {"claude": UNKNOWN, "claude_all": avail(80, 10)}, usage=_usage(used=100.0))   # Gemini is full too
    assert t.blind and t.choice.account == "claude:claude"
    assert any("cannot tell" in v for v in t.skipped.values())


def test_open_tickets_reserve_quota_for_later_picks(tmp_path):
    # Break: in-flight usage not subtracted -> the same account gets two tasks it cannot both finish.
    p = str(tmp_path / "tc.json")
    _samples(p, 30.0, 5.0)
    probes = {"claude": avail(40, 10), "claude_all": avail(90, 10)}
    t1 = _go(tmp_path, probes, order=CHAIN[:1])
    assert t1.choice.account == "claude:claude"
    w = _go(tmp_path, probes, order=CHAIN[:1])
    assert isinstance(w, pool.Wait) and any("in flight 30%" in v for v in w.reasons.values())


def test_finish_reports_and_records_sample_from_fresh_reading(tmp_path):
    # Break: finish does not call the family's report / does not read post-run quota, so samples learn nothing.
    p = str(tmp_path / "tc.json")
    _samples(p, 10.0, 5.0)
    t = _go(tmp_path, {"claude": avail(20, 30), "claude_all": avail(90, 90)}, order=CHAIN[:1])
    after = avail(41, 33)
    r = pool.finish(t.id, "ok", claude={"token_source": dict(TOK), "config_dir": lambda n: str(tmp_path / n)},
                    now=NOW + 1800, path=p, readers={"claude_now": lambda n, _t: after})
    assert r["sample"]["delta"] == {"5h": 21.0, "7d": 3.0} and r["report"]["account"] == "claude:claude"
    assert TC.load(p)["tickets"] == {}
    assert [x["name"] for x in ledgerkit.outbox_records() if x.get("name") in ("pick", "task.cost")] == ["pick",
                                                                                                         "task.cost"]
    with pytest.raises(ValueError):
        pool.finish(t.id, "ok", path=p)


def test_local_model_cell_is_external_and_start_resumes_after_it(tmp_path):
    # Break: the local-model entry swallowed by the pool / when the caller fails, picking cannot resume at the next entry.
    order = MO.parse_chain("local:qwen3 medium -> opus 5.5 high")
    r = _go(tmp_path, {"claude": avail(1, 1), "claude_all": avail(1, 1)}, order=order)
    assert isinstance(r, pool.External) and r.index == 0
    t = _go(tmp_path, {"claude": avail(1, 1), "claude_all": avail(1, 1)}, order=order, start=1)
    assert isinstance(t, pool.Ticket) and t.basis == "none" and "cannot tell" in t.why


def test_cli_task_pick_undefined_exit_code(tmp_path):
    # Break: CLI rc 0 / 75 when no order is defined (the caller would not ask the owner).
    rc = cli.main(["task", "pick", "--site", "gideon/runner", "--category", "chat", "--orders-file",
                   str(tmp_path / "none.json"), "--env-file", str(tmp_path / "env")])
    assert rc == 78 and not os.path.exists(str(tmp_path / "env"))


def test_finish_by_id_routes_claude_via_agy_to_claudepool(tmp_path, monkeypatch):
    # Break: when another process finishes by ticket id, Claude's agy-type account (id `agy:google`) is routed to agypool by
    # prefix (agy Opus hitting its limit is not recorded).
    from model_accounts import agyleg  # noqa: PLC0415
    monkeypatch.setenv("ACCOUNT_FAILOVER", "1")
    monkeypatch.setenv("AGY_CLAUDE_LEG", "1")
    order = [MO.parse_entry("opus 5.5 high [agy]")]
    copts = dict(token_source=dict(TOK), config_dir=lambda n: str(tmp_path / n), order=["claude"],
                 argv=["claude", "-p", "--model", "claude-opus-5-5", "--effort", "high", "hi"],
                 agy_usable=lambda: {"ok": True, "models": ["claude-opus-5-5-high"]})
    p = str(tmp_path / "tc.json")
    t = pool.pick_for(TASK, order, caller="test/pick-for", claude=copts, now=NOW, path=p,
                      readers={"agy_usage": lambda: {"ok": False, "readings": []}})
    assert t.choice.account == "agy:google" and t.tier == "agy"
    marked = []
    monkeypatch.setattr(agyleg, "mark_exhausted", lambda why, now=None, group="": (marked.append((why, group)), NOW + 99)[1])
    r = pool.finish(t.id, {"outcome": "limited", "why": "quota exhausted"}, now=NOW + 5, path=p,
                    readers={"agy_usage": lambda: {"ok": False, "readings": []}})
    assert r["report"]["action"] == "exhausted" and marked and marked[0][1] == "claude_gpt"   # only the Claude group is recorded


def test_codex_windows_keep_their_own_reset():
    # Break: "max usage" paired with "earliest reset" -> an account with nearly full weekly quota judged enough (review
    # 2026-12-06).
    row = {"windows": [{"limit_id": "codex", "name": "primary", "used_pct": 20.0, "resets_at": NOW + 3600},
                       {"limit_id": "codex", "name": "secondary", "used_pct": 90.0, "resets_at": NOW + 86400 * 5}]}
    rd = pool._codex_readings(row)
    assert rd["secondary"]["used"] == 90.0 and rd["secondary"]["resets_at"] == NOW + 86400 * 5
    v = TC.enough(rd, {"secondary": 30.0}, windows=TC.METERS["codex/subscription"], dur=7200.0, now=NOW)
    assert v["ok"] is False


def test_promoted_key_is_given_as_paid_and_paid_waits_behind_unjudged_subscription(tmp_path, monkeypatch):
    # Break: a soon-to-expire credit key judged by windows like a subscription (undecidable -> pushed back, §2.6 defeated) /
    # spending money on an API key as soon as a subscription cannot be probed (D1).
    from model_accounts import credit  # noqa: PLC0415
    monkeypatch.setenv("ACCOUNT_FAILOVER", "1")
    monkeypatch.setenv("CLAUDE_API_FALLBACK", "1")
    key = "sk-ant-api03-" + "Pp8" * 20
    monkeypatch.setattr(credit, "promoted", lambda fam, **kw: {"claude-api:claude": {"reason": "expiring soon"}}
                        if fam == "claude" else {})
    copts = dict(token_source=dict(TOK), config_dir=lambda n: str(tmp_path / n), order=["claude"],
                 probe_fn=lambda n, _t: avail(1, 1), state={"cooldowns": {}, "backoff": {}}, mirror={"ok": False},
                 key_state={}, key_fetch=lambda _n: key)
    t = pool.pick_for(TASK, CHAIN[:1], caller="t", claude=copts, now=NOW, path=str(tmp_path / "tc0.json"))
    assert (t.choice.account, t.tier, t.meter) == ("claude-api:claude", "paid", "claude/paid")
    monkeypatch.setattr(credit, "promoted", lambda fam, **kw: {})
    _samples(str(tmp_path / "tc.json"), 30.0, 5.0)
    t2 = pool.pick_for(TASK, CHAIN[:1], caller="t", now=NOW, path=str(tmp_path / "tc.json"),
                       claude=dict(token_source=dict(TOK), config_dir=lambda n: str(tmp_path / n), order=["claude"],
                                   probe_fn=lambda n, _t: UNKNOWN, state={"cooldowns": {}, "backoff": {}},
                                   mirror={"ok": False}, key_state={}, key_fetch=lambda _n: key))
    assert t2.blind and t2.choice.account == "claude:claude"
    assert key not in json.dumps(t2.public())


def test_agy_tier_runs_the_ticket_model_and_effort_exactly(tmp_path, monkeypatch):
    # Break: the agy-type account runs the model / effort from the caller's command line / handed out when the catalog only
    # has a lower effort (decision n2: no downgrade) / the wrapper silently falls back to a paid key.
    from model_accounts import agyleg  # noqa: PLC0415
    monkeypatch.setenv("ACCOUNT_FAILOVER", "1")
    monkeypatch.setenv("AGY_CLAUDE_LEG", "1")
    order = [MO.parse_entry("opus 5.5 high [agy]")]
    copts = dict(token_source=dict(TOK), config_dir=lambda n: str(tmp_path / n), order=["claude"],
                 argv=["claude", "-p", "--model", "claude-sonnet-5", "--effort=low", "hi"],
                 agy_usable=lambda: {"ok": True, "models": ["claude-opus-5-5-high", "claude-opus-5-5-low"]})
    t = pool.pick_for(TASK, order, caller="t", claude=copts, now=NOW, path=str(tmp_path / "tc.json"),
                      readers={"agy_usage": lambda: {"ok": False, "readings": []}})
    assert t.choice.evidence["agy_model"] == "claude-opus-5-5-high"
    assert t.choice.argv[3:7] == ["--model", "claude-opus-5-5", "--effort", "high"]
    assert t.choice.env[agyleg.NO_FALLBACK_ENV] == "1"
    copts["agy_usable"] = lambda: {"ok": True, "models": ["claude-opus-5-5-low"]}
    w = pool.pick_for(TASK, order, caller="t", claude=copts, now=NOW, path=str(tmp_path / "tc2.json"),
                      readers={"agy_usage": lambda: {"ok": False, "readings": []}})
    assert isinstance(w, pool.Wait) and any("no effort downgrade" in v for v in w.reasons.values())


def test_finish_keeps_ticket_when_report_cannot_be_written_and_reports_without_row(tmp_path, monkeypatch):
    # Break: the ticket is closed even though the cooldown ledger write failed (that limit hit is lost) / an expired ticket
    # held as a Ticket is not reported.
    from model_accounts import claudepool as CP  # noqa: PLC0415
    p = str(tmp_path / "tc.json")
    t = _go(tmp_path, {"claude": avail(1, 1), "claude_all": avail(50, 50)}, order=CHAIN[:1])

    def busy(*a, **k):
        raise CP.StateBusy("lock unavailable")
    real = CP.report
    monkeypatch.setattr(CP, "report", busy)
    with pytest.raises(CP.StateBusy):
        pool.finish(t.id, "limited", path=p, now=NOW + 5)
    assert t.id in TC.load(p)["tickets"]
    monkeypatch.setattr(CP, "report", real)
    TC.update(lambda st: st["tickets"].clear(), path=p)
    r = pool.finish(t, {"outcome": "limited", "until": NOW + 999}, path=p, now=NOW + 6)
    assert r["sample"] is None and r["report"]["action"] == "cooldown"


def test_blind_pick_is_refused_under_lock_when_reservations_now_make_it_known_short(tmp_path, monkeypatch):
    # Break (review M2): the first account tried is undecidable and not re-judged under the lock -> another process just
    # took its 5h headroom, and it is dispatched anyway (handed out though known insufficient).
    p = str(tmp_path / "tc.json")
    _samples(p, 30.0, 5.0)
    half = {"usable": True, "session_pct": 40, "week_pct": None, "reason": "weekly quota unreadable", "resets": {"5h": R5}}
    real = TC.record_open

    def racing(ticket, path=None, now=None, check=None):
        real({"id": "rival", "account": ticket["account"], "meter": ticket["meter"], "need": {"5h": 40.0},
              "start": NOW}, path=path, now=now)
        return real(ticket, path=path, now=now, check=check)
    monkeypatch.setattr(TC, "record_open", racing)
    w = _go(tmp_path, {"claude": half, "claude_all": avail(90, 10)}, order=CHAIN[:1])
    assert isinstance(w, pool.Wait), w
    assert list(TC.load(p)["tickets"]) == ["rival"]


def test_codex_limit_groups_are_judged_separately():
    # Break (review M3): same-named windows of several limit groups merged into one cell -> group A used more but resets
    # soon, group B slightly less but resets late; B is insufficient yet judged enough.
    row = {"windows": [{"limit_id": "codex", "name": "primary", "used_pct": 90.0, "resets_at": NOW + 600},
                       {"limit_id": "codex_bengal", "name": "primary", "used_pct": 85.0, "resets_at": NOW + 4 * 3600}]}
    rd = pool._codex_readings(row)
    est = {"need": {"primary": 20.0}, "dur": 7200.0}
    merged = TC.enough({"primary": rd["primary"]}, est["need"], windows=TC.METERS["codex/subscription"], dur=7200.0,
                       now=NOW)
    assert merged["ok"] is True                                   # the merged cell cannot tell
    v = pool._enough("codex/subscription", rd, est, reserved={}, now=NOW)
    assert v["ok"] is False and "codex_bengal" in v["why"] and v["until"] == NOW + 4 * 3600
    one = pool._codex_readings({"windows": row["windows"][:1]})
    assert set(one) == {"primary"}                                # a single group: one cell as before


def test_pin_argv_keeps_everything_after_double_dash():
    # Break (review): a literal `--model` in the body after `--` is stripped as an option (the body gets altered).
    out = pool._pin_argv(["claude", "-p", "--model", "x", "--", "use --model y", "--effort"], "claude-opus-5-5", "high")
    assert out == ["claude", "--model", "claude-opus-5-5", "--effort", "high", "-p", "--", "use --model y", "--effort"]


def test_cli_closes_ticket_when_env_cannot_be_delivered_and_file_finish_needs_rc(tmp_path, monkeypatch):
    # Break (review): env not handed over (= not run) but the ticket stays open, holding in-flight quota for 24 h /
    #        finishing from an output file without an exit code still judges / `--output-format json` is_error:true (rc 0)
    #        taken as success.
    from model_accounts import envout  # noqa: PLC0415
    p = str(tmp_path / "tc.json")
    monkeypatch.setenv(TC.STATE_ENV, p)
    t = _go(tmp_path, {"claude": avail(1, 1), "claude_all": avail(50, 50)}, order=CHAIN[:1])
    assert t.id in TC.load(p)["tickets"]
    monkeypatch.setattr(pool, "pick_for", lambda *a, **k: t)

    def boom(*a, **k):
        raise envout.EnvFileError("not writable")
    monkeypatch.setattr(envout, "deliver", boom)
    rc = cli.main(["task", "pick", "--site", TASK.site, "--category", "feature", "--orders-file", str(tmp_path / "o.json"),
                   "--env-file", str(tmp_path / "env")])
    assert rc == 1 and TC.load(p)["tickets"] == {}
    out = tmp_path / "out.txt"
    out.write_text('{"type": "result", "is_error": true, "result": "boom"}\n')
    assert cli.main(["task", "finish", "--ticket", "x", "--output-file", str(out)]) == 2
    from model_accounts import pickcli  # noqa: PLC0415
    assert pickcli._json_is_error(out.read_text()) is True and pickcli._json_is_error("plain text") is False


def test_unreadable_quota_is_probed_once_more_before_going_blind(tmp_path):
    # Break: unreadable readings marked blind and passed over without one live probe first (decision D1, 2026-12-06: "one
    # prompt tells you") / the live probe result not used to judge enough-or-not.
    p = str(tmp_path / "tc.json")
    _samples(p, 30.0, 5.0)
    asked = []
    t = _go(tmp_path, {"claude": UNKNOWN, "claude_all": avail(90, 10)}, order=CHAIN[:1],
            extra={"claude_now": lambda n, _t: (asked.append(n), avail(20, 10))[1]})
    assert isinstance(t, pool.Ticket) and t.choice.account == "claude:claude"
    assert (t.blind, t.probed) == (False, True) and asked == ["claude"]
    assert t.readings["5h"]["used"] == 20.0 and "after one live probe" in t.why
    w = _go(tmp_path, {"claude": UNKNOWN, "claude_all": avail(90, 10)}, order=CHAIN[:1],
            extra={"claude_now": lambda n, _t: avail(85, 10)})
    assert isinstance(w, pool.Wait) and any("not enough" in v and "claude:claude" in k for k, v in w.reasons.items())


def test_fresh_probe_that_says_limited_is_not_given(tmp_path):
    # Break (review B1): the live probe keeps only percentages and drops the family's "rate limited / used up / auth failed"
    # verdict -> a 429 account dispatched as "read OK, enough".
    p = str(tmp_path / "tc.json")
    _samples(p, 10.0, 5.0)
    limited = {"usable": False, "ok": False, "reason": "429 rate_limit_error", "reset_at": R5}
    w = _go(tmp_path, {"claude": UNKNOWN, "claude_all": UNKNOWN}, order=CHAIN[:1],
            extra={"claude_now": lambda n, _t: limited})
    assert isinstance(w, pool.Wait) and w.until == R5
    assert all("live probe" in v for k, v in w.reasons.items() if "claude:claude" in k)


def test_cold_start_with_nothing_readable_probes_before_giving(tmp_path):
    # Break (review M1): with no history (empty estimate) and unreadable readings it is judged "enough" and dispatched --
    # even a cold start must read first to know whether it is full (D1).
    asked = []
    t = _go(tmp_path, {"claude": UNKNOWN, "claude_all": UNKNOWN}, order=CHAIN[:1],
            extra={"claude_now": lambda n, _t: (asked.append(n), avail(30, 10))[1]})
    assert isinstance(t, pool.Ticket) and t.probed and not t.blind and asked == ["claude"]
    asked.clear()
    t2 = _go(tmp_path, {"claude": UNKNOWN, "claude_all": UNKNOWN}, order=CHAIN[:1],
             extra={"claude_now": lambda n, _t: (asked.append(n), UNKNOWN)[1]})
    assert isinstance(t2, pool.Ticket) and t2.blind and asked == ["claude", "claude_all"]   # only when none can be probed: hand out blind


def _tok_samples(path, out_tokens, n=3):
    TC.update(lambda st: st["samples"].extend(
        {"ticket": "k%d" % i, "task": "tk%d" % i, "site": TASK.site, "category": TASK.category, "size": TASK.size,
         "meter": "claude/subscription", "model": "claude-opus-5-5", "effort": "high", "account": "claude:claude",
         "start": NOW - 7200, "end": NOW - 3600, "delta": {}, "outcome": "ok", "tokens": {"output": out_tokens},
         "usd": out_tokens * 20.0 / 1e6} for i in range(n)), path=path)


def test_paid_key_is_judged_by_estimated_dollars_against_registered_credit(tmp_path, monkeypatch):
    # Break: a paid key not judged against credit in token-derived USD (decision D4) / a key with no registered credit
    # blocked on money (n5: unregistered = postpaid, use it).
    from model_accounts import credit  # noqa: PLC0415
    monkeypatch.setenv("ACCOUNT_FAILOVER", "1")
    monkeypatch.setenv("CLAUDE_API_FALLBACK", "1")
    monkeypatch.setattr(credit, "promoted", lambda fam, **kw: {})
    key = "sk-ant-api03-" + "Qq9" * 20
    p = str(tmp_path / "tc.json")
    _tok_samples(p, 200_000)                                    # 3 similar tasks, 200k output tokens each = $4
    order = [MO.parse_entry("opus 5.5 high [paid]")]

    def go(lots):
        mirror = {"ok": True, "lots": lots, "spends": []}
        copts = dict(token_source=dict(TOK), config_dir=lambda n: str(tmp_path / n), order=["claude"],
                     probe_fn=lambda n, _t: avail(1, 1), state={"cooldowns": {}, "backoff": {}}, mirror={"ok": False},
                     key_state={}, key_fetch=lambda _n: key)
        return pool.pick_for(TASK, order, caller="t", claude=copts, now=NOW, path=p,
                             readers={"credit_mirror": mirror, "agy_usage": lambda: _usage()})
    gift = {"account": "claude-api:claude", "credit_kind": "gift", "lot": "g1", "currency": "USD", "amount": 3.0,
            "balance": 3.0, "reported_at": NOW - 3600, "status": "active"}
    w = go([gift])
    assert isinstance(w, pool.Wait) and any("estimated at $4.00" in v for v in w.reasons.values())
    t = go([])                                                  # no credit registered: postpaid, use it
    assert isinstance(t, pool.Ticket) and t.tier == "paid" and t.usd == 4.0 and "estimated at $4.00" in t.why
    assert key not in json.dumps(t.public())


def test_paid_in_flight_tickets_reserve_dollars_on_the_same_key(tmp_path, monkeypatch):
    # Break (review M6): paid tickets do not reserve dollars -> the same key's credit is given to two tasks at once and the
    # second runs out of money halfway.
    from model_accounts import credit  # noqa: PLC0415
    monkeypatch.setenv("ACCOUNT_FAILOVER", "1")
    monkeypatch.setenv("CLAUDE_API_FALLBACK", "1")
    monkeypatch.setattr(credit, "promoted", lambda fam, **kw: {})
    key = "sk-ant-api03-" + "Rr8" * 20
    p = str(tmp_path / "tc.json")
    _tok_samples(p, 200_000)                                    # each estimated at $4
    order = [MO.parse_entry("opus 5.5 high [paid]")]
    gift = {"account": "claude-api:claude", "credit_kind": "gift", "lot": "g1", "currency": "USD", "amount": 7.0,
            "balance": 7.0, "reported_at": NOW - 3600, "status": "active"}

    def go():
        copts = dict(token_source=dict(TOK), config_dir=lambda n: str(tmp_path / n), order=["claude"],
                     probe_fn=lambda n, _t: avail(1, 1), state={"cooldowns": {}, "backoff": {}}, mirror={"ok": False},
                     key_state={}, key_fetch=lambda _n: key)
        return pool.pick_for(TASK, order, caller="t", claude=copts, now=NOW, path=p,
                             readers={"credit_mirror": {"ok": True, "lots": [gift], "spends": []},
                                      "agy_usage": lambda: _usage()})
    t1 = go()
    assert isinstance(t1, pool.Ticket) and t1.usd == 4.0
    assert TC.reserved_usd(TC.load(p), "claude-api:claude", now=NOW) == 4.0
    w = go()
    assert isinstance(w, pool.Wait) and any("in-flight reserved $4.00" in v for v in w.reasons.values())
    # Break (review round 2, must 5): the hold is released as soon as the ticket closes, while the credit mirror only
    # deducts at the next sync -> the same credit is handed out twice.
    pool.finish(t1.id, "ok", now=NOW + 60, path=p, cost_usd=4.0)
    w2 = go()
    assert isinstance(w2, pool.Wait) and any("in-flight reserved $4.00" in v for v in w2.reasons.values())
    # the mirror cannot see pick_for tickets' spend (dev-review v0.6.1 round 2 #7) -> held even after a mirror sync,
    # released only at this key's next balance report
    assert TC.reserved_usd(TC.load(p), "claude-api:claude", now=NOW + 60, synced_at=NOW + 120) == 4.0
    assert TC.reserved_usd(TC.load(p), "claude-api:claude", now=NOW + 60, synced_at=NOW + 120, reported_at=NOW + 90) == 0.0


def test_settled_spend_on_a_key_the_mirror_cannot_see_waits_for_the_next_balance_report():
    # Break (dev-review v0.6.1 #6): codex / agy key spend never reaches the ledger, so the mirror never has it -- a mirror
    # sync releases the finished spend and the same credit is handed out twice. Expected: held even after a mirror sync,
    # released only after this key's next balance report. Same for the Claude API key (round 2 #7: the API leg picked by
    # `pick_for` lacks `apileg.MARK_ENV`, so its spend is not in the ledger -> nor in the mirror).
    st = {"settled": [{"account": "codex-api:codex_a", "at": NOW, "usd": 3.0},
                      {"account": "claude-api:claude", "at": NOW, "usd": 2.0}]}
    assert TC.reserved_usd(st, "codex-api:codex_a", now=NOW + 60, synced_at=NOW + 30) == 3.0
    assert TC.reserved_usd(st, "codex-api:codex_a", now=NOW + 60, synced_at=NOW + 30, reported_at=NOW + 40) == 0.0
    assert TC.reserved_usd(st, "codex-api:codex_a", now=NOW + 8 * 3600) == 3.0        # still held after 6 hours (spend not visible)
    assert TC.reserved_usd(st, "claude-api:claude", now=NOW + 60, synced_at=NOW + 30, reported_at=NOW - 1) == 2.0
    assert TC.reserved_usd(st, "claude-api:claude", now=NOW + 60, synced_at=NOW + 30, reported_at=NOW + 40) == 0.0
    assert TC.reserved_usd(st, "claude-api:claude", now=NOW + 8 * 3600) == 2.0


def test_finish_records_tokens_and_the_estimate_it_was_picked_with(tmp_path):
    # Break: finish does not accept token usage (token-based learning impossible) / samples lack the pick-time estimate
    # (daily calibration cannot compare estimated vs spent).
    p = str(tmp_path / "tc.json")
    _samples(p, 10.0, 5.0)
    t = _go(tmp_path, {"claude": avail(20, 30), "claude_all": avail(90, 90)}, order=CHAIN[:1])
    copts = {"token_source": dict(TOK), "config_dir": lambda n: str(tmp_path / n)}
    with pytest.raises(ValueError):
        pool.finish(t.id, "ok", claude=copts, now=NOW + 60, path=p, usage={"outputs": 1})
    assert t.id in TC.load(p)["tickets"]                         # misspelled key: ticket stays open
    r = pool.finish(t.id, "ok", claude=copts, now=NOW + 1800, path=p, readers={"claude_now": lambda n, _t: avail(41, 33)},
                    usage={"input": 1000, "output": 50_000, "cache_read": 2_000_000})
    s = r["sample"]
    assert s["tokens"] == {"input": 1000.0, "output": 50_000.0, "cache_read": 2_000_000.0}
    assert s["usd"] == pytest.approx(0.004 + 1.0 + 0.4) and s["usd_kind"] == "api-equivalent"
    assert s["est"]["raw"] == {"5h": 10.0, "7d": 5.0} and s["est"]["basis"] == "quantile"


def test_agy_session_on_pod_resumes_on_agy_opus_and_waits_with_a_time_not_paid(tmp_path, monkeypatch):
    # Field case (2026-12-08, pods p1 / p4): the session is an agy session (started by the Gemini entry), agy's Gemini weekly
    # quota is full, the Claude group at 0% (reset ?).
    # Break: the pool picks the paid claude-api:claude (cannot be moved) / a subscription account (No conversation found)
    #        instead of agy-hosted Opus; when the Claude group is also out, the chain returns "unknown time" or a paid key.
    from model_accounts import agyleg as AG  # noqa: PLC0415
    monkeypatch.setenv("ACCOUNT_FAILOVER", "1")
    monkeypatch.setenv("AGY_CLAUDE_LEG", "1")
    monkeypatch.setenv("CLAUDE_API_FALLBACK", "1")
    st = str(tmp_path / "agy-leg.json")
    monkeypatch.setenv(AG.ENV_STATE, st)
    b = tmp_path / "agy-bin"
    b.write_text("#!/bin/sh\nexit 0\n")
    b.chmod(0o755)
    monkeypatch.setenv(AG.BIN_ENV, str(b))
    AG.update(lambda s: s.__setitem__("catalog", {"ok": True, "why": "", "bin": str(b), "at": NOW,
                                                  "models": ["claude-opus-5-5-high", "gemini-4-neon-high"]}), path=st)
    sid = "d3c0b4ea-84a0-44a1-8a23-334a2669918e"
    AG.record_conv(sid, sid, where="dev-harness/pod-watcher", now=NOW - 600, path=st)
    AG.mark_exhausted("Individual quota reached. Resets in 96h4m37s.", now=NOW - 60, path=st, group="gemini")
    usage = {"ok": True, "readings": [{"window": "7d@gemini", "used_pct": 100.0, "resets_at": R7},
                                      {"window": "5h@gemini", "used_pct": 70.8, "resets_at": R5},
                                      {"window": "7d@claude_gpt", "used_pct": 0.0, "resets_at": None},
                                      {"window": "5h@claude_gpt", "used_pct": 0.0, "resets_at": None}]}
    argv = ["claude", "-p", "--resume", sid, "--model", "claude-opus-5-5", "--effort", "high", "go on"]
    copts = dict(token_source=dict(TOK), config_dir=lambda n: str(tmp_path / n), order=["claude", "claude_all"],
                 probe_fn=lambda n, _t: avail(10, 20), state={"cooldowns": {}, "backoff": {}}, mirror={"ok": False},
                 key_state={}, key_fetch=lambda _n: "sk-ant-api03-" + "Kk7" * 20, argv=argv)
    kw = dict(caller="dev-harness/pod-watcher", claude=copts, agy={"mirror": {"ok": False}, "key_state": {}}, now=NOW,
              readers={"agy_usage": lambda: usage})
    t = pool.pick_for(TASK, CHAIN, path=str(tmp_path / "tc.json"), **kw)
    assert isinstance(t, pool.Ticket), t
    assert (t.choice.account, t.tier, t.candidate.model, t.choice.evidence["conv"]) == \
        ("agy:google", "agy", "claude-opus-5-5", sid)
    assert any(k.endswith("/subscription session") for k in t.skipped)
    # Claude group also used up -> wait, stating when and how to land; never a paid key, never a subscription account
    AG.mark_exhausted("quota exceeded", now=NOW - 60, path=st, group="claude_gpt")
    w = pool.pick_for(TASK, CHAIN, path=str(tmp_path / "tc2.json"), **kw)
    assert isinstance(w, pool.Wait), w
    assert w.until == NOW - 60 + AG.EXHAUSTED_RECHECK_S
    assert any("drop --resume" in v for v in w.reasons.values())
    assert any("claude-api:claude" in k and "cannot resume agy session" in v for k, v in w.reasons.items())
