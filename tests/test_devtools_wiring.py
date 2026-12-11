# -*- coding: utf-8 -*-
"""Wiring locks: a gate that is written but not hooked up never fires, and its logs look exactly like a normal allow."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

EXECUTABLES = ("githooks/pre-push", "githooks/commit-msg", "githooks/pre-commit", "devtools/hooks/run",
               "devtools/mutate", "devtools/setup-dev", "devtools/kb")


def _settings():
    with open(os.path.join(REPO, ".claude", "settings.json"), encoding="utf-8") as fh:
        return json.load(fh)


def test_claude_settings_register_both_gates():
    """Name the Break: deleting / breaking the matcher or command path -> red."""
    entries = _settings()["hooks"]["PreToolUse"]
    by_matcher = {e["matcher"]: e["hooks"][0]["command"] for e in entries}
    write = next(m for m in by_matcher if re.fullmatch(r"(?:\w+\|)*\w+", m) and "Write" in m.split("|"))
    assert set(write.split("|")) == {"Write", "Edit", "MultiEdit", "NotebookEdit"}
    assert "Bash" in by_matcher
    for matcher, script in ((write, "read_gate.py"), ("Bash", "bash_gate.py")):
        cmd = by_matcher[matcher]
        assert "$CLAUDE_PROJECT_DIR" in cmd and "devtools/hooks/run" in cmd and script in cmd, cmd
        rel = cmd.split("$CLAUDE_PROJECT_DIR\"/")[-1]
        assert os.path.isfile(os.path.join(REPO, rel)), rel
    for e in entries:
        assert 0 < e["hooks"][0]["timeout"] <= 60


def test_entry_points_are_executable():
    for rel in EXECUTABLES:
        p = os.path.join(REPO, rel)
        assert os.path.isfile(p) and os.access(p, os.X_OK), rel


def test_git_hook_shims_have_no_switches():
    """githooks/* are thin shims: they must not read any SKIP / NO_VERIFY-style env switch (logic is in devtools/lib/)."""
    sys.path.insert(0, os.path.join(REPO, "devtools", "lib"))
    from srccode import code_of
    for name in ("pre-push", "commit-msg", "pre-commit"):
        code = code_of(os.path.join(REPO, "githooks", name))
        assert "devtools/lib/" in code, name
        assert not re.search(r"\$\{?(SKIP|NO_VERIFY|HUSKY|[A-Z_]*_SKIP)\b", code), name


def test_setup_dev_check_runs():
    """setup-dev --check starts and is read-only (rc 0 ready / 1 gaps found are both normal; 2+ = it is broken)."""
    r = subprocess.run([sys.executable, os.path.join(REPO, "devtools", "setup-dev"), "--check"],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode in (0, 1), r.stderr
    assert "setup-dev" in r.stdout
