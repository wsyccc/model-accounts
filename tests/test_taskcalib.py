# -*- coding: utf-8 -*-
"""Estimate self-learning and the read-the-summary hard gate (`src/model_accounts/taskcalib.py` · `calibgate.py`; spec
`docs/design/pick-calibration.md` §6-§8).

Samples / transcripts are hand-written fake data under `tmp_path`; no database, no network. Expectations are hand-written.
Each test states which production change turns it red (Break: ...).
"""
from __future__ import annotations

import io
import json
import time
import os
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if os.path.join(_REPO, "src") not in sys.path:
    sys.path.insert(0, os.path.join(_REPO, "src"))

from model_accounts import calibgate as G  # noqa: E402
from model_accounts import cli  # noqa: E402
from model_accounts import taskcalib as CAL  # noqa: E402

NOW = 1_900_000_000.0
M = "claude/subscription"


def _s(task, raw5, act5, *, site="dev-harness/pod-launch", overlap=0, outcome="ok", basis="quantile", end=NOW - 60,
       est=True):
    s = {"ticket": "t" + task, "task": task, "site": site, "category": "feature", "size": "M", "meter": M,
         "model": "claude-opus-5-5", "effort": "high", "account": "claude:claude", "start": end - 600, "end": end,
         "delta": {"5h": act5}, "outcome": outcome, "overlap": overlap}
    if est:
        s["est"] = {"raw": {"5h": raw5}, "need": {"5h": raw5 * 2}, "basis": basis, "windows": {"5h": {"basis": basis}}}
    return s


def test_pairs_compare_actual_to_raw_estimate_and_tag_why():
    # Break: compared against the factor-multiplied need (drifts by compounding) / attribution tags missing (the summary
    # cannot answer "why high / low").
    p = CAL.pairs([_s("a", 10.0, 25.0, overlap=1, basis="sparse")])[0]
    assert p["ratio"] == 2.5 and p["complete"] and set(p["tags"]) == {"sparse", "overlap"}


def test_factors_take_quantile_of_ratios_per_group_with_floor_and_clamp():
    # Break: a factor below MIN_PAIRS tasks / mean instead of quantile / extremes not clamped (one or two tasks inflate
    # estimates dozens of times).
    rows = CAL.pairs([_s("x%d" % i, 10.0, v) for i, v in enumerate((5.0, 10.0, 12.0, 15.0, 400.0))])
    f = CAL.factors(rows)
    assert f["site=dev-harness/pod-launch|category=feature|model=claude-opus-5-5|effort=high"]["factor"] == 1.5
    f2 = CAL.factors(CAL.pairs([_s("y%d" % i, 1.0, 90.0) for i in range(5)]))
    assert f2["*"]["factor"] == 4.0
    assert CAL.factors(CAL.pairs([_s("z%d" % i, 1.0, 2.0) for i in range(4)])) == {}


def test_write_summary_md_and_factors_then_estimator_reads_them(tmp_path, monkeypatch):
    # Break: summary md / json not written / estimator cannot read the written factors (self-learning breaks at the last
    # step) / a broken narrator prevents the summary.
    samples = [_s("w%d" % i, 10.0, 20.0) for i in range(5)] + [_s("n0", 0, 5.0, est=False)]

    def boom(_md):
        raise RuntimeError("model down")
    r = CAL.write_summary(str(tmp_path / "cal"), samples, now=NOW, narrator=boom)
    md = open(r["md"], encoding="utf-8").read()
    assert os.path.basename(r["md"]).startswith("calibration-") and "underestimated" in md and "narrative not generated: RuntimeError" in md
    assert r["narrative"] == "not generated (RuntimeError)"
    assert "segments with no estimate at pick time (no history): 1." in md
    monkeypatch.setenv(CAL.CALIB_DIR_ENV, str(tmp_path / "cal"))
    doc, note = CAL.load_factors()
    assert doc["factors"]["*"]["factor"] == 2.0 and note.startswith("calibration ")
    assert CAL.factor_for(doc, site="x/y", category="bug", model="gpt-5.5", effort="low")["value"] == 2.0
    assert CAL.latest_md(str(tmp_path / "cal")) == r["md"]
    monkeypatch.delenv(CAL.CALIB_DIR_ENV)
    assert CAL.load_factors() == (None, "calibration directory not wired (env %s unset)" % CAL.CALIB_DIR_ENV)


def _transcript(tmp_path, uses):
    return _transcript2(tmp_path, [(n, i, False) for n, i in uses], name="session.jsonl")


def _hook(tmp_path, cal_dir, uses, command="model-accounts task pick --size L --site a/b"):
    data = {"tool_name": "Bash", "tool_input": {"command": command}, "transcript_path": _transcript(tmp_path, uses)}
    err = io.StringIO()
    rc = G.main(cal_dir, [r"task pick .*--size"], stdin=io.StringIO(json.dumps(data)), err=err)
    return rc, err.getvalue()


def test_calib_gate_blocks_estimate_until_latest_summary_is_fully_read(tmp_path):
    # Break: an estimate can be submitted without reading the latest summary (the gate makes it mandatory) / a partial read
    # with limit counts / calls that do not submit estimates get blocked too.
    cal = str(tmp_path / "cal")
    r = CAL.write_summary(cal, [_s("g%d" % i, 10.0, 20.0) for i in range(5)], now=NOW)
    rc, msg = _hook(tmp_path, cal, [])
    assert rc == 2 and r["md"] in msg
    assert _hook(tmp_path, cal, [("Read", {"file_path": r["md"], "limit": 3})])[0] == 2
    assert _hook(tmp_path, cal, [("Read", {"file_path": r["md"]})])[0] == 0
    assert _hook(tmp_path, cal, [("Bash", {"command": "cat %s" % r["md"]})])[0] == 0
    assert _hook(tmp_path, cal, [], command="git status")[0] == 0


def test_calib_gate_missing_or_empty_dir_blocks_with_the_way_out(tmp_path):
    # Break: a miswired calibration dir counts as a pass (rule 7) / an empty dir (unmounted mount point) passes as "cold
    # start" -> the gate is disabled forever (review round 2, must 3); summary md present but index gone also counts as
    # cold start.
    rc, msg = _hook(tmp_path, str(tmp_path / "nope"), [])
    assert rc == 2 and "does not exist" in msg
    os.makedirs(str(tmp_path / "empty"))
    rc, msg = _hook(tmp_path, str(tmp_path / "empty"), [])
    assert rc == 2 and "task calibrate" in msg and "empty directory" in msg
    (tmp_path / "empty" / "calibration-2026-12-01.md").write_text("# x\n", encoding="utf-8")
    assert CAL.latest_md_state(str(tmp_path / "empty"))[0] == "broken"


def test_cli_calibrate_writes_summary_from_state_file(tmp_path, capsys):
    # Break: CLI calibrate writes no summary / ignores --state.
    st = tmp_path / "tc.json"
    st.write_text(json.dumps({"tickets": {}, "samples": [_s("c%d" % i, 10.0, 8.0) for i in range(5)]}), encoding="utf-8")
    rc = cli.main(["task", "calibrate", "--out-dir", str(tmp_path / "out"), "--state", str(st), "--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["done_n"] == 5 and os.path.isfile(out["md"])


def test_censored_units_already_over_estimate_count_and_zero_estimates_are_listed():
    # Break (review #21 / M5): truncated tasks whose lower bound is already > 1 are dropped from the factors (losing the
    # strongest "underestimate" signal); tasks estimated at 0 that actually spent have no ratio and vanish from the summary.
    rows = CAL.pairs([_s("c%d" % i, 10.0, 20.0, outcome="limited") for i in range(5)])
    assert all(not r["complete"] for r in rows) and CAL.factors(rows)["*"]["factor"] == 2.0
    assert CAL.factors(CAL.pairs([_s("d%d" % i, 10.0, 5.0, outcome="limited") for i in range(5)])) == {}
    sm = CAL.summarize([_s("z", 0.0, 30.0)], now=NOW)
    assert sm["zero_est_n"] == 1 and "but actually spent: 1 " in CAL.render_md(sm, day="d")


def test_factor_from_a_hand_edited_file_is_clamped():
    # Break (review #37): a hand-edited / corrupt cell in calibration.json (0, negative, 1e9) multiplied in as-is.
    doc = {"factors": {"*": {"factor": 1e9, "n": 9}, "model=m|effort=e": {"factor": -1, "n": 9}}}
    assert CAL.factor_for(doc, site="s", category="c", model="m", effort="e")["value"] == 4.0


def _iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)) + ".250Z"


def _transcript2(tmp_path, uses, name="session2.jsonl", at=None):
    """uses = [(name, input, denied? | None = no result yet)] -> tool_use with id + matching tool_result (the result
    record has a `timestamp`, default = now, i.e. after the summary was written; `at` in seconds = that time, `at=False` =
    none)."""
    p = tmp_path / name
    lines = []
    for i, (n, inp, denied) in enumerate(uses):
        lines.append(json.dumps({"type": "assistant", "cwd": str(tmp_path),
                                 "message": {"content": [{"type": "tool_use", "id": "u%d" % i, "name": n, "input": inp}]}}))
        if denied is not None:
            rec = {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "u%d" % i, "is_error": denied, "content": "x"}]}}
            if at is not False:
                rec["timestamp"] = _iso(time.time() if at is None else at)
            lines.append(json.dumps(rec))
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(p)


def test_calib_gate_counts_only_real_full_reads(tmp_path):
    # Break (review #2 / #34): a hook-denied Read, `cat x | head`, `echo cat x` count as "read in full" -> toothless gate.
    cal = str(tmp_path / "cal")
    md = CAL.write_summary(cal, [_s("g%d" % i, 10.0, 20.0) for i in range(5)], now=NOW)["md"]
    assert not G.read_fully(_transcript2(tmp_path, [("Read", {"file_path": md}, True)]), md)
    assert G.read_fully(_transcript2(tmp_path, [("Read", {"file_path": md}, False)]), md)
    for cmd, ok in (("cat %s | head -3" % md, False), ("echo cat %s" % md, False), ("cat %s > /tmp/x" % md, False),
                    ("cd /tmp && cat %s" % md, True), ("echo hi\ncat %s" % md, True), ("LC_ALL=C cat %s" % md, True)):
        assert G.read_fully(_transcript2(tmp_path, [("Bash", {"command": cmd}, False)]), md) is ok, cmd


def test_calib_gate_broken_index_and_bad_regex_block_not_pass(tmp_path):
    # Break (review M2 / M3): a broken calibration.json / one pointing to a missing md passes as "cold start"; a bad
    # --match regex -> raises -> exit 1 (fail-open).
    cal = tmp_path / "cal"
    cal.mkdir()
    (cal / CAL.FACTORS_NAME).write_text("{not json", encoding="utf-8")
    rc, msg = _hook(tmp_path, str(cal), [])
    assert rc == 2 and "broken" in msg
    (cal / CAL.FACTORS_NAME).write_text(json.dumps({"md": "calibration-1999-01-01.md"}), encoding="utf-8")
    rc, msg = _hook(tmp_path, str(cal), [])
    assert rc == 2 and "missing" in msg
    data = {"tool_name": "Bash", "tool_input": {"command": "x"}, "transcript_path": ""}
    err = io.StringIO()
    assert G.main(str(cal), ["(unclosed"], stdin=io.StringIO(json.dumps(data)), err=err) == 2 and "regex" in err.getvalue()


def test_cli_calibrate_does_not_publish_when_a_source_is_unreadable(tmp_path, capsys):
    # Break (review M7): a required source is unreadable yet a summary is still published, overwriting the previous good
    # factors with empty ones, rc 0.
    st = tmp_path / "tc.json"
    st.write_text(json.dumps({"tickets": {}, "samples": [_s("c%d" % i, 10.0, 8.0) for i in range(5)]}), encoding="utf-8")
    out = str(tmp_path / "out")
    assert cli.main(["task", "calibrate", "--out-dir", out, "--state", str(st)]) == 0
    before = open(os.path.join(out, CAL.FACTORS_NAME), encoding="utf-8").read()
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    assert cli.main(["task", "calibrate", "--out-dir", out, "--state", str(st), "--state", str(bad)]) == 1
    assert cli.main(["task", "calibrate", "--out-dir", out, "--state", str(tmp_path / "missing.json")]) == 1
    assert open(os.path.join(out, CAL.FACTORS_NAME), encoding="utf-8").read() == before
    assert "not published" in capsys.readouterr().err


def test_resumed_tail_on_another_meter_is_not_paired_as_a_whole_task():
    # Break (review round 2, must 2): the tail resumed on another meter after hitting a limit compares the whole-task
    # estimate with the remaining actual -> tiny ratio, factor pushed to the floor, underestimates learned as overestimates.
    rows = []
    for i in range(5):
        head = _s("r%d" % i, 10.0, 8.0, outcome="limited", end=NOW - 600)
        tail = dict(_s("r%d" % i, 20.0, 2.0, end=NOW - 60), meter="agy/subscription", ticket="tail%d" % i,
                    delta={"5h@gemini": 2.0},
                    est={"raw": {"5h@gemini": 20.0}, "need": {"5h@gemini": 20.0}, "basis": "quantile"})
        rows += [head, tail]
    prs = CAL.pairs(rows)
    assert len(prs) == 5 and all(p["meter"] == M and not p["complete"] and "resumed" in p["tags"] for p in prs)
    assert CAL.factors(prs) == {}


def test_attempts_are_split_at_ok_across_meters_before_grouping():
    # Break (dev-review v0.6.1 #5): A truncated (+5) -> B resumes and finishes (+3) -> later the same id runs on A again and
    # finishes (+9): without splitting by attempt first, A's two runs merge into one task (14, ratio 1.4) and B's tail is
    # compared alone against the whole-task estimate (0.3). Hand-written expectation: first = A truncated, paired (lower
    # bound 0.5, B is its tail); second = A finished (0.9).
    a1 = _s("t", 10.0, 5.0, outcome="limited", end=NOW - 900)
    b1 = dict(_s("t", 10.0, 3.0, end=NOW - 600), meter="agy/subscription", ticket="tb", delta={"5h@gemini": 3.0},
              est={"raw": {"5h@gemini": 10.0}, "need": {"5h@gemini": 10.0}, "basis": "quantile"})
    a2 = dict(_s("t", 10.0, 9.0, end=NOW - 60), ticket="ta2")
    a2["start"] = NOW - 300
    prs = sorted(CAL.pairs([a2, b1, a1]), key=lambda p: p["end"])
    assert [(p["meter"], p["ratio"], p["complete"]) for p in prs] == [(M, 0.5, False), (M, 0.9, True)], prs


def test_calib_gate_needs_a_successful_result_and_the_agents_own_transcript(tmp_path):
    # Break (review round 2, must 4 / #29): a tool_use without a result (this very `cat md; task estimate`) counts as a
    # read -> it lets itself through; with the subagent's own transcript missing, falling back to the main session's ->
    # the main session's read lets the subagent through.
    cal = str(tmp_path / "cal")
    md = CAL.write_summary(cal, [_s("g%d" % i, 10.0, 20.0) for i in range(5)], now=NOW)["md"]
    assert not G.read_fully(_transcript2(tmp_path, [("Read", {"file_path": md}, None)]), md)
    main = _transcript2(tmp_path, [("Read", {"file_path": md}, False)], name="main.jsonl")
    assert G.resolve_transcript({"transcript_path": main}) == main
    sub = G.resolve_transcript({"transcript_path": main, "agent_id": "abc"})
    assert sub != main and sub.endswith("agent-abc.jsonl")
    data = {"tool_name": "Bash", "tool_input": {"command": "model-accounts task pick --size L"},
            "transcript_path": main, "agent_id": "abc"}
    assert G.decide(data, calib_dir=cal, patterns=[r"task pick .*--size"])[0] == 2


def test_resumed_segments_on_another_plan_are_converted_to_the_head_accounts_plan(monkeypatch):
    # Break (#6): for segments resumed on another account within the same meter, actual = raw percentage points summed --
    # 4% on a Max account taken as 4% on the Ultra account (should be 2%), ratio too high, factor learned as "underestimate".
    from model_accounts import plans as PL  # noqa: PLC0415
    monkeypatch.setattr(PL, "ACCOUNT_PLANS", {"claude:u": {"plan": "claude-ultra"}, "claude:m": {"plan": "claude-max"}})
    head = dict(_s("x", 10.0, 0.0, outcome="limited", end=NOW - 600), account="claude:u", delta={"7d": 3.0},
                est={"raw": {"7d": 10.0}, "need": {"7d": 10.0}, "basis": "quantile"})
    tail = dict(_s("x", 0.0, 0.0, end=NOW - 60, est=False), account="claude:m", ticket="tx2", delta={"7d": 4.0, "5h": 6.0})
    p = CAL.pairs([head, tail])[0]
    assert p["actual"]["7d"] == 5.0 and p["ratio"] == 0.5 and p["complete"]          # 3 + 4 x 5/10
    assert p["actual"]["5h"] == 6.0 and "plan-assumed" in p["tags"]                  # Ultra 5h multiple unpublished: 1x, and tagged


def test_cli_calibrate_refuses_a_malformed_state_or_no_source_at_all(tmp_path, monkeypatch, capsys):
    # Break (#4): a malformed in-flight ledger (samples not a list) normalised to empty and published anyway; with no
    # --state, the default ledger missing, and no --from-ledger, zero samples still published -- both overwrite the
    # previous good factors with empty ones.
    st = tmp_path / "tc.json"
    st.write_text(json.dumps({"tickets": {}, "samples": [_s("c%d" % i, 10.0, 8.0) for i in range(5)]}), encoding="utf-8")
    out = str(tmp_path / "out")
    assert cli.main(["task", "calibrate", "--out-dir", out, "--state", str(st)]) == 0
    before = open(os.path.join(out, CAL.FACTORS_NAME), encoding="utf-8").read()
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"tickets": {}, "samples": {"oops": 1}}), encoding="utf-8")
    assert cli.main(["task", "calibrate", "--out-dir", out, "--state", str(bad)]) == 1
    monkeypatch.setenv("MODEL_ACCOUNTS_TASKCOST_STATE", str(tmp_path / "nowhere.json"))
    from model_accounts import taskcost as TC  # noqa: PLC0415
    assert TC.state_path() == str(tmp_path / "nowhere.json")
    assert cli.main(["task", "calibrate", "--out-dir", out]) == 1
    assert open(os.path.join(out, CAL.FACTORS_NAME), encoding="utf-8").read() == before
    err = capsys.readouterr().err
    assert "is malformed" in err and "no sample source at all" in err


def test_stale_calibration_is_not_applied_and_the_gate_says_so(tmp_path, monkeypatch):
    # Break (#5): the server's calibrate stopped for weeks; old factors still applied, old summary still passes the gate
    # (self-learning silently stopped).
    cal = str(tmp_path / "cal")
    r = CAL.write_summary(cal, [_s("g%d" % i, 10.0, 20.0) for i in range(5)], now=time.time() - CAL.MAX_AGE_S - 3600)
    monkeypatch.setenv(CAL.CALIB_DIR_ENV, cal)
    doc, note = CAL.load_factors()
    assert doc is None and "stale" in note
    assert CAL.load_factors(now=time.time() - CAL.MAX_AGE_S)[0] is not None
    rc, msg = _hook(tmp_path, cal, [("Read", {"file_path": r["md"]})])
    assert rc == 2 and "too old" in msg


def test_gate_judges_freshness_on_the_same_index_it_found_the_summary_through(tmp_path, monkeypatch):
    # Break (dev-review v0.6.1 #17): the gate finds the summary via the index, then re-reads the index to judge freshness
    # -- calibrate replaced it in between, and the new index's generation time vouches for the old summary; or the "cannot
    # list dir" path has the wrong shape (a triple missing an item) and blows up the decision.
    cal = str(tmp_path / "cal")
    r = CAL.write_summary(cal, [_s("g%d" % i, 10.0, 20.0) for i in range(5)], now=time.time() - CAL.MAX_AGE_S - 3600)
    monkeypatch.setattr(CAL, "read_index", lambda d: {"generated_at": time.time(), "md": os.path.basename(r["md"])})
    rc, msg = _hook(tmp_path, cal, [("Read", {"file_path": r["md"]})])
    assert rc == 2 and "too old" in msg, msg
    assert CAL.latest(str(tmp_path / "nope"))[0::2] == ("broken", None)        # no directory at all: cannot list


def test_gate_needs_a_read_after_the_summary_was_rewritten_and_an_unconditional_cat(tmp_path):
    # Break (#1 / #2): `false && cat <md>`, which never reads, counts as read; when calibrate reruns the same day and
    # overwrites the md, a morning read counts for the afternoon version; a read without a time counts.
    cal = str(tmp_path / "cal")
    md = CAL.write_summary(cal, [_s("g%d" % i, 10.0, 20.0) for i in range(5)], now=NOW)["md"]
    mt = os.path.getmtime(md)
    rd = [("Read", {"file_path": md}, False)]
    assert G.read_fully(_transcript2(tmp_path, rd, at=mt + 1), md, not_before=mt)
    assert not G.read_fully(_transcript2(tmp_path, rd, at=mt - 3 * 3600), md, not_before=mt)
    assert not G.read_fully(_transcript2(tmp_path, rd, at=False), md, not_before=mt)
    assert G.read_fully(_transcript2(tmp_path, rd, at=mt - G.READ_SKEW_S + 5), md, not_before=mt)   # within clock skew
    for cmd, ok in (("false && cat %s" % md, False), ("true || cat %s" % md, False), ("! true && cat %s" % md, False),
                    ("[ -f /nope ] && cat %s" % md, False), ("false; cat %s" % md, True), ("cd / && cat %s" % md, True)):
        assert G.read_fully(_transcript2(tmp_path, [("Bash", {"command": cmd}, False)]), md) is ok, cmd


def test_gate_blocks_when_the_hook_input_is_not_json_or_judging_raises(tmp_path, monkeypatch):
    # Break (#8): hook stdin not JSON / not an object, or deciding raises -> allowed (fail-open: lets an estimate through
    # without knowing whether the summary was read).
    for raw in ("not json", "[1, 2]"):
        err = io.StringIO()
        assert G.main(str(tmp_path), [r"task pick"], stdin=io.StringIO(raw), err=err) == 2 and "blocked" in err.getvalue()

    def boom(*_a, **_k):
        raise RuntimeError("x")
    monkeypatch.setattr(G, "decide", boom)
    err = io.StringIO()
    data = {"tool_name": "Bash", "tool_input": {"command": "model-accounts task pick --size L"}, "transcript_path": ""}
    assert G.main(str(tmp_path), [r"task pick"], stdin=io.StringIO(json.dumps(data)), err=err) == 2
    assert "error while deciding" in err.getvalue()
