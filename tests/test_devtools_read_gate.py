# -*- coding: utf-8 -*-
"""Read gate `devtools/hooks/read_gate.py`: real hook process + real payload JSON + synthetic transcripts; checks
exit 2 / 0."""
from __future__ import annotations

import json
import os
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "devtools", "lib"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import devtools_kit as K  # noqa: E402
import readgate as RG  # noqa: E402

HOOK = os.path.join(REPO, "devtools", "hooks", "read_gate.py")
AGENTS = os.path.join(REPO, "AGENTS.md")
GUIDE = os.path.join(REPO, "REVIEW_GUIDE.md")
#: The three knowledge-base docs (expected values hand-written here; never derived from kb.required_docs -- that is
#: exactly what is under test).
KB_INDEX = os.path.join(REPO, "docs", "README.md")
SERVE_INDEX = os.path.join(REPO, "docs", "pitfalls", "accounts", "README.md")
SERVE_DOC = os.path.join(REPO, "docs", "design", "accounts.md")


def _use(name, **inp):
    return {"type": "assistant", "message": {"role": "assistant",
                                             "content": [{"type": "tool_use", "id": "t", "name": name, "input": inp}]}}


def _transcript(path, *events):
    with open(path, "w", encoding="utf-8") as fh:
        for e in events:
            fh.write(json.dumps(e, ensure_ascii=False) + "\n")
    return str(path)


def _payload(tp, file_path, tool="Write", **extra):
    d = {"tool_name": tool, "tool_input": {"file_path": file_path, "content": "x"}, "transcript_path": str(tp),
         "cwd": REPO, "session_id": "s", "hook_event_name": "PreToolUse"}
    d.update(extra)
    return d


def test_unread_agents_blocks_any_repo_write(tmp_path):
    """Name the Break: the read gate stops requiring AGENTS.md -> exit 0 -> red."""
    tp = _transcript(tmp_path / "t.jsonl", _use("Read", file_path="/etc/hosts"))
    rc, err = K.run_hook(HOOK, _payload(tp, os.path.join(REPO, "docs", "design", "x.md")))
    assert rc == 2 and "Must read AGENTS.md" in err and AGENTS in err


def test_code_write_needs_review_guide_too(tmp_path):
    tp = _transcript(tmp_path / "t.jsonl", _use("Read", file_path=AGENTS))
    rc, _err = K.run_hook(HOOK, _payload(tp, os.path.join(REPO, "docs", "design", "x.md")))
    assert rc == 0, "docs only: reading AGENTS.md is enough"
    for rel in ("src/model_accounts/x.py", "tests/test_x.py", "devtools/lib/x.py", "deploy/host/serve.json",
                "githooks/pre-push", ".claude/settings.json", "pyproject.toml"):
        rc, err = K.run_hook(HOOK, _payload(tp, os.path.join(REPO, rel), tool="Edit"))
        assert rc == 2 and "REVIEW_GUIDE.md" in err, rel
    tp2 = _transcript(tmp_path / "t2.jsonl", _use("Read", file_path=AGENTS), _use("Read", file_path=GUIDE),
                      _use("Read", file_path=KB_INDEX))
    rc, _err = K.run_hook(HOOK, _payload(tp2, os.path.join(REPO, "deploy", "x.py"), tool="MultiEdit"))
    assert rc == 0, "new file outside every area: the top-level index is enough (lint unrouted in pre-push forces adding a route)"
    rc, err = K.run_hook(HOOK, _payload(tp2, os.path.join(REPO, "src", "model_accounts", "x.py"), tool="MultiEdit"))
    assert rc == 2 and "docs/design/accounts.md" in err, "new file in the package falls into the accounts area: its index + design doc are required too"


def test_deny_text_echoed_back_does_not_count_as_read(tmp_path):
    """Only tool_use counts: the deny text (with the absolute AGENTS.md path) echoed back as a tool_result must not make
    the gate block only once."""
    echoed = {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t", "content": "⛔ Must read AGENTS.md before write\n" + AGENTS},
        {"type": "text", "text": "Read " + AGENTS}]}}
    tp = _transcript(tmp_path / "t.jsonl", echoed)
    rc, _err = K.run_hook(HOOK, _payload(tp, os.path.join(REPO, "README.md")))
    assert rc == 2


def test_bash_read_counts_and_outside_repo_is_ignored(tmp_path):
    tp = _transcript(tmp_path / "t.jsonl", _use("Bash", command="cat AGENTS.md | head -50"))
    rc, _err = K.run_hook(HOOK, _payload(tp, os.path.join(REPO, "README.md")))
    assert rc == 0, "cat of the relative AGENTS.md with repo-root cwd counts as read"
    empty = _transcript(tmp_path / "e.jsonl", _use("Read", file_path="/etc/hosts"))
    rc, _err = K.run_hook(HOOK, _payload(empty, str(tmp_path / "elsewhere.py")))
    assert rc == 0, "files outside the repo are ignored"


def test_code_write_needs_the_area_knowledge(tmp_path):
    """Decision 2026-10-25 (hard gate, read first): writing accounts-area code requires, besides AGENTS + REVIEW_GUIDE,
    fully reading the top-level index + accounts area index + accounts design doc. Name the Break: the gate stops
    requiring the knowledge base / routes to the wrong area / requires only the top-level index -> some assert goes red."""
    target = os.path.join(REPO, "src", "model_accounts", "host.py")
    guides = (_use("Read", file_path=AGENTS), _use("Read", file_path=GUIDE))
    rc, err = K.run_hook(HOOK, _payload(_transcript(tmp_path / "a.jsonl", *guides), target, tool="Edit"))
    assert rc == 2
    for must in (KB_INDEX, SERVE_INDEX, SERVE_DOC):
        assert must in err, must
    assert os.path.join(REPO, "docs", "design", "dev-gates.md") not in err, "another area's design doc must not be required"
    only_index = _transcript(tmp_path / "b.jsonl", *guides, _use("Read", file_path=KB_INDEX))
    rc, err = K.run_hook(HOOK, _payload(only_index, target, tool="Edit"))
    assert rc == 2 and SERVE_INDEX in err and SERVE_DOC in err and KB_INDEX not in err.split("has not yet")[1]
    full = _transcript(tmp_path / "c.jsonl", *guides, _use("Read", file_path=KB_INDEX),
                       _use("Read", file_path=SERVE_INDEX), _use("Read", file_path=SERVE_DOC))
    rc, err = K.run_hook(HOOK, _payload(full, target, tool="Edit"))
    assert rc == 0, err
    # another area: tests/test_atomic_write.py -> devtools area
    rc, err = K.run_hook(HOOK, _payload(full, os.path.join(REPO, "tests", "test_atomic_write.py"), tool="Edit"))
    assert rc == 2 and os.path.join(REPO, "docs", "design", "dev-gates.md") in err


def test_mentioning_or_partly_reading_a_doc_is_not_reading_it(tmp_path):
    """dev-harness card read-gate-bash-mention-is-not-a-read: grep / sed -i / head / Read(limit=5) are not full reads.
    Name the Break: the Bash leg reverts to "path appears in the command" / Read ignores limit -> red."""
    target = os.path.join(REPO, "src", "model_accounts", "host.py")
    base = (_use("Read", file_path=AGENTS), _use("Read", file_path=GUIDE), _use("Read", file_path=KB_INDEX),
            _use("Read", file_path=SERVE_INDEX))
    for fake in (_use("Bash", command="grep -n sched docs/design/accounts.md"),
                 _use("Bash", command="sed -i '' 's/a/b/' docs/design/accounts.md"),
                 _use("Bash", command="head -5 docs/design/accounts.md"),
                 _use("Bash", command="echo docs/design/accounts.md > /dev/null"),
                 _use("Read", file_path=SERVE_DOC, limit=5),
                 _use("Read", file_path=SERVE_DOC, offset=200, limit=100000)):
        rc, err = K.run_hook(HOOK, _payload(_transcript(tmp_path / "f.jsonl", *base, fake), target, tool="Edit"))
        assert rc == 2 and SERVE_DOC in err, fake
    for real in (_use("Bash", command="cd /tmp && cat %s | wc -l" % SERVE_DOC),
                 _use("Bash", command="nl -ba docs/design/accounts.md"),
                 _use("Read", file_path=SERVE_DOC, offset=1, limit=100000),
                 _use("Read", file_path=SERVE_DOC)):
        rc, err = K.run_hook(HOOK, _payload(_transcript(tmp_path / "r.jsonl", *base, real), target, tool="Edit"))
        assert rc == 0, (real, err)


def test_subagent_reads_its_own_transcript(tmp_path):
    """A subagent's tool_use lives in `<session>/subagents/agent-<id>.jsonl`; the main transcript has none of its Reads."""
    main = _transcript(tmp_path / "sess.jsonl", _use("Read", file_path="/etc/hosts"))
    os.makedirs(tmp_path / "sess" / "subagents")
    _transcript(tmp_path / "sess" / "subagents" / "agent-abc123.jsonl",
                _use("Read", file_path=AGENTS), _use("Read", file_path=GUIDE), _use("Read", file_path=KB_INDEX))
    rc, _err = K.run_hook(HOOK, _payload(main, os.path.join(REPO, "src", "x.py"), agent_id="abc123"))
    assert rc == 0
    rc, _err = K.run_hook(HOOK, _payload(main, os.path.join(REPO, "src", "x.py")))
    assert rc == 2, "main session did not read -> still blocked (no borrowing reads across sessions)"
    assert RG.resolve_transcript({"transcript_path": main, "agent_id": "../x"}) == main


def test_fail_open_on_garbage_and_missing_transcript(tmp_path):
    r = subprocess.run([sys.executable, HOOK], input="not json", capture_output=True, text=True)
    assert r.returncode == 0 and "[read-gate]" in r.stderr
    rc, err = K.run_hook(HOOK, _payload(tmp_path / "nope.jsonl", os.path.join(REPO, "README.md")))
    assert rc == 0 and "transcript" in err
    rc, _err = K.run_hook(HOOK, {"tool_name": "Read", "tool_input": {"file_path": AGENTS}})
    assert rc == 0


def test_launcher_and_settings_wire_the_hook(tmp_path):
    """Real wiring: the .claude/settings.json command (via devtools/hooks/run) starts and really blocks."""
    with open(os.path.join(REPO, ".claude", "settings.json"), encoding="utf-8") as fh:
        hooks = json.load(fh)["hooks"]["PreToolUse"]
    write_entry = next(h for h in hooks if "Write" in h["matcher"])
    cmd = write_entry["hooks"][0]["command"].replace("$CLAUDE_PROJECT_DIR", REPO)
    tp = _transcript(tmp_path / "t.jsonl")
    r = subprocess.run(["sh", "-c", cmd], input=json.dumps(_payload(tp, os.path.join(REPO, "README.md"))),
                       capture_output=True, text=True, env=dict(os.environ, CLAUDE_PROJECT_DIR=REPO))
    assert r.returncode == 2 and "Must read AGENTS.md" in r.stderr
