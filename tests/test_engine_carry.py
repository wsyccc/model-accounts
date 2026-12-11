# -*- coding: utf-8 -*-
"""Regression locks for carrying context across an engine switch (claude <-> agy) -- pure functions + the transcript-reading layer.

Logic: src/model_accounts/enginecarry.py; both directions through the shim are exercised for real in tests/test_claude_agy_leg.py. Spec in the dev-harness repo
docs/design/account-failover.md §5.12 (in this repo: docs/design/legs.md). Transcript parsing / redaction are host slots (`transcript_flow` / `text_redact`);
here they are pure-function fakes from `fakehost`. Pool repo (moved 2026-11-30): the engine=agy pod handoff (dev-harness `podwatcher/agyrunner.py`)
and the three watcher-wiring locks stay in dev-harness.
`Break:` on each test = which production change would turn it red. Fixture transcripts are hand-written line by line (field names follow claude / agy transcripts as measured 2026-11-30);
expected values are unique literals from the fixtures, never taken from the module under test.
"""
from __future__ import annotations

import json
import os
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(REPO, "src")
if LIB not in sys.path:
    sys.path.insert(0, LIB)

from model_accounts import agyleg as L  # noqa: E402
from model_accounts import enginecarry as EC  # noqa: E402


def _j(**kw) -> str:
    return json.dumps(kw, ensure_ascii=False)


CLAUDE_LINES = [
    _j(type="user", uuid="u1", message={"role": "user", "content": "OPENING-TASK-ALPHA do ticket 12345 end to end"}),
    _j(type="assistant", uuid="a1", message={"id": "m1", "role": "assistant", "content": [
        {"type": "text", "text": "Reading the code first."},
        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "git status --short"}}]}),
    _j(type="user", uuid="u2", message={"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": "M lib/thing.py TOOL-OUT-BETA"}]}),
    _j(type="assistant", uuid="a2", message={"id": "m2", "role": "assistant", "content": [
        {"type": "text", "text": "LAST-STEP-OMEGA committed the fix"}]}),
]

AGY_LINES = [
    _j(step_index=0, type="USER_INPUT", status="DONE",
       content="<USER_REQUEST>\nAGY-OPENING do ticket 777\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nMETA-NOISE\n"
               "</ADDITIONAL_METADATA>"),
    _j(step_index=1, type="SYSTEM_MESSAGE", status="DONE", content="HOOK-NOISE from SessionStart"),
    _j(step_index=2, type="PLANNER_RESPONSE", status="DONE", content="",
       tool_calls=[{"name": "run_command", "args": {"CommandLine": "git log -1"}},
                   {"name": "read_file", "args": {"Path": "/p/a.py"}}]),
    _j(step_index=3, type="GENERIC", status="DONE",
       content="Created At: 2026-11-30T13:10:12-07:00\nCompleted At: 2026-11-30T13:10:13-07:00\ncommit abc FIRST-OUT"),
    _j(step_index=4, type="GENERIC", status="ERROR", error="denied by hook SECOND-ERR", content="Created At: x"),
    _j(step_index=5, type="PLANNER_RESPONSE", status="DONE", content="AGY-LAST-WORDS pushed the branch"),
]


def _agy_home(tmp_path, conv, lines):
    home = tmp_path / "home"
    logs = home / ".gemini" / "antigravity-cli" / "brain" / conv / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    (logs / "transcript_full.jsonl").write_text("\n".join(lines) + "\n")
    return str(home)


# ───────────────────────── render ─────────────────────────
# Break: keeps the oldest instead of the newest / the head entry shows up again in the tail / drop count not stated / exceeds the budget.
def test_render_keeps_the_opening_and_the_newest_entries_within_budget():
    items = [{"role": "user", "kind": "prompt", "text": "FIRST-INSTR"}]
    items += [{"role": "assistant", "kind": "text", "text": "MSG-%d-" % i + "x" * 193} for i in range(10)]
    # each = "[assistant] " (12) + 199 chars + newline = 212; budget 1000 - len("FIRST-INSTR") = 989 => fits 4 entries (by hand)
    d = EC.render("", items, 1000)
    assert d["kept"] == 4 and d["omitted"] == 6 and d["total"] == 10
    t = d["text"]
    assert "MSG-9-" in t and "MSG-6-" in t and "MSG-5-" not in t and "MSG-0-" not in t
    assert t.count("FIRST-INSTR") == 1 and t.index("FIRST-INSTR") < t.index("MSG-6-")
    assert "[... 6 earlier entries omitted to fit ...]" in t


# Break: with a compaction summary present, still pulls the first user entry out of the flow as the head (summary dropped / misused).
def test_render_prefers_the_compaction_summary_as_the_head():
    items = [{"role": "user", "kind": "prompt", "text": "AFTER-SUMMARY-PROMPT"}]
    t = EC.render("SUMMARY-HEAD", items, 5000)["text"]
    assert t.index("SUMMARY-HEAD") < t.index("[user] AFTER-SUMMARY-PROMPT")


# ───────────────────────── claude transcript ─────────────────────────
# Break: takes the first compaction instead of the last / the verbatim-preserved segment (last tool call before the boundary) is lost / pre-compaction content is carried again.
def test_split_at_last_compact_keeps_summary_preserved_segment_and_after():
    lines = [
        _j(type="user", uuid="old", message={"role": "user", "content": "STALE-BEFORE-COMPACT"}),
        _j(type="system", subtype="compact_boundary", uuid="b0",
           compactMetadata={"preservedSegment": {"headUuid": "old", "anchorUuid": "s0", "tailUuid": "old"}}),
        _j(type="user", uuid="s0", isCompactSummary=True, message={"role": "user", "content": "FIRST-SUMMARY"}),
        _j(type="user", uuid="mid", message={"role": "user", "content": "MIDDLE-STALE"}),
        _j(type="assistant", uuid="p1", message={"id": "m9", "role": "assistant", "content": [
            {"type": "tool_use", "id": "t9", "name": "Bash", "input": {"command": "echo PRESERVED-CALL"}}]}),
        _j(type="user", uuid="p2", message={"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t9", "content": "PRESERVED-RESULT"}]}),
        _j(type="system", subtype="compact_boundary", uuid="b1",
           compactMetadata={"preservedSegment": {"headUuid": "p1", "anchorUuid": "s1", "tailUuid": "p2"}}),
        _j(type="user", uuid="s1", isCompactSummary=True,
           message={"role": "user", "content": [{"type": "text", "text": "LAST-SUMMARY of earlier work"}]}),
        _j(type="assistant", uuid="a5", message={"id": "m5", "role": "assistant", "content": [
            {"type": "text", "text": "AFTER-COMPACT reply"}]}),
    ]
    summary, rest = EC.split_at_last_compact("\n".join(lines))
    assert summary == "LAST-SUMMARY of earlier work"
    assert "PRESERVED-CALL" in rest and "PRESERVED-RESULT" in rest and "AFTER-COMPACT" in rest
    assert "STALE-BEFORE-COMPACT" not in rest and "MIDDLE-STALE" not in rest and "FIRST-SUMMARY" not in rest


# Break: transcript not found when the cwd encoding does not match (symlink / moved dir) / `*` or `/` in the session id gets spliced into the glob.
def test_find_claude_transcript_falls_back_to_the_session_id_and_refuses_unsafe_ids(tmp_path):
    cfg = tmp_path / "cfg"
    d = cfg / "projects" / "-somewhere-else-entirely"
    d.mkdir(parents=True)
    (d / "sid-abc-1.jsonl").write_text("{}\n")
    (cfg / "projects" / "sid-abc-1.jsonl").write_text("{}\n")   # decoy reachable via `projects/*/../sid-abc-1.jsonl`
    got = EC.find_claude_transcript("sid-abc-1", str(tmp_path / "not-the-cwd"), [str(cfg)])
    assert got == str(d / "sid-abc-1.jsonl")
    assert EC.find_claude_transcript("*", str(tmp_path), [str(cfg)]) == ""
    assert EC.find_claude_transcript("../sid-abc-1", str(tmp_path), [str(cfg)]) == ""


# Break: the digest lacks the opening task / the latest step / the tool result; or the preamble names the wrong source session.
def test_claude_carry_renders_opening_tool_and_latest_step(tmp_path):
    cfg = tmp_path / "cfg"
    d = cfg / "projects" / "-x"
    d.mkdir(parents=True)
    (d / "sid-c1.jsonl").write_text("\n".join(CLAUDE_LINES) + "\n")
    r = EC.claude_carry("sid-c1", cwd=str(tmp_path), env={}, dirs=[str(cfg)])
    t = r["text"]
    assert t.startswith("[CONTEXT CARRIED OVER FROM YOUR PREVIOUS SESSION]")
    assert "earlier Claude session (sid-c1)" in t and "runs on agy (Antigravity)" in t
    assert "OPENING-TASK-ALPHA" in t and "TOOL-OUT-BETA" in t and "LAST-STEP-OMEGA" in t
    assert t.index("OPENING-TASK-ALPHA") < t.index("LAST-STEP-OMEGA")
    assert r["src"] == str(d / "sid-c1.jsonl")


# Break: carries even though the master switch (shared with account-switch carry-over) is off / raises instead of returning empty when the transcript is missing (caller must fall back).
def test_claude_carry_respects_the_shared_switch_and_never_raises(tmp_path):
    cfg = tmp_path / "cfg"
    d = cfg / "projects" / "-x"
    d.mkdir(parents=True)
    (d / "sid-c1.jsonl").write_text("\n".join(CLAUDE_LINES) + "\n")
    off = EC.claude_carry("sid-c1", cwd=str(tmp_path), env={"ACCOUNT_SESSION_CARRYOVER": "0"}, dirs=[str(cfg)])
    assert off["text"] == "" and "ACCOUNT_SESSION_CARRYOVER" in off["why"]
    miss = EC.claude_carry("sid-nope", cwd=str(tmp_path), env={}, dirs=[str(cfg)])
    assert miss["text"] == "" and "sid-nope" in miss["why"]


# ───────────────────────── agy transcript ─────────────────────────
# Break: `<USER_REQUEST>` not unwrapped (metadata leaks in) / hook-injected system messages carried / tool results paired with the wrong call / ERROR not using the error field /
#        "Created At" timestamp lines not stripped.
def test_agy_items_parse_the_real_step_shapes():
    head, items = EC.agy_items(AGY_LINES)
    assert head == ""
    assert items[0] == {"role": "user", "kind": "prompt", "text": "AGY-OPENING do ticket 777"}
    tools = [it for it in items if it["kind"] == "tool"]
    assert [t["name"] for t in tools] == ["run_command", "read_file"]
    assert tools[0]["result"] == "commit abc FIRST-OUT" and tools[0]["is_error"] is False
    assert tools[1]["result"] == "denied by hook SECOND-ERR" and tools[1]["is_error"] is True
    assert items[-1] == {"role": "assistant", "kind": "text", "text": "AGY-LAST-WORDS pushed the branch"}
    assert "HOOK-NOISE" not in json.dumps(items) and "META-NOISE" not in json.dumps(items)


# Break: agy's own compaction summary (CHECKPOINT) not used as the head / steps before the compaction remain in the flow.
def test_agy_items_restart_at_the_last_checkpoint():
    lines = AGY_LINES + [
        _j(step_index=6, type="CHECKPOINT", status="DONE", content="# Resuming from a compaction\nCKPT-SUMMARY"),
        _j(step_index=7, type="PLANNER_RESPONSE", status="DONE", content="POST-CKPT answer"),
    ]
    head, items = EC.agy_items(lines)
    assert head == "# Resuming from a compaction\nCKPT-SUMMARY"
    assert items == [{"role": "assistant", "kind": "text", "text": "POST-CKPT answer"}]


# Break: the prompt just sent to agy (recorded but unanswered) appears again at the end of the digest (and once more verbatim after it = duplicated).
def test_agy_carry_drops_the_unanswered_current_prompt(tmp_path):
    home = _agy_home(tmp_path, "conv-d1", AGY_LINES + [
        _j(step_index=6, type="USER_INPUT", status="DONE", content="<USER_REQUEST>\nDUP-PROMPT now\n</USER_REQUEST>")])
    with_dup = EC.agy_carry("conv-d1", env={}, home=home)["text"]
    assert "DUP-PROMPT now" in with_dup
    r = EC.agy_carry("conv-d1", env={}, home=home, current_prompt="DUP-PROMPT now")
    assert "DUP-PROMPT now" not in r["text"] and "AGY-LAST-WORDS" in r["text"]
    assert "earlier agy (Antigravity) session (conv-d1)" in r["text"]


# Break: agy-side tool output is sent to claude unredacted (a key lands in the new session verbatim).
def test_agy_carry_redacts_secrets(tmp_path):
    secret = "sk-" "ant-api03-abcdefghijklmnopqrstuvwxyz0123456789ABCD"
    home = _agy_home(tmp_path, "conv-s1", AGY_LINES[:3] + [
        _j(step_index=3, type="GENERIC", status="DONE", content="export ANTHROPIC_API_KEY=%s" % secret)])
    t = EC.agy_carry("conv-s1", env={}, home=home)["text"]
    assert "run_command" in t and secret not in t


# ───────────────────────── agyleg.translate ─────────────────────────
# Break: dropping a claude session does not say which one (shim cannot find the transcript) / when an agy session cannot be continued, the bare argv still has the body or that `--resume`.
def test_translate_reports_the_dropped_claude_session_and_a_bare_claude_argv():
    argv = ["/c", "-p", "--resume", "sid-x", "--model", "m", "PROMPT TEXT"]
    dropped = L.translate(argv, conv_of=lambda k: "", fresh_ok=True)
    assert dropped["ok"] and dropped["dropped_resume"] and dropped["dropped_key"] == "sid-x"
    aff = L.translate(argv, conv_of=lambda k: "conv-9" if k == "sid-x" else "")
    assert aff["conv"] == "conv-9" and aff["dropped_key"] == ""
    assert aff["claude_fresh"] == ["/c", "-p", "--model", "m", "PROMPT TEXT"]
    assert aff["claude_bare"] == ["/c", "-p", "--model", "m"]


