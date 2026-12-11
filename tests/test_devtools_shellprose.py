# -*- coding: utf-8 -*-
"""devtools/lib/shellprose: backticks in long double-quoted prose get eaten by the shell as command substitution."""
from __future__ import annotations

import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "devtools", "lib"))
sys.path.insert(0, os.path.join(REPO, "src"))

import shellprose as S  # noqa: E402

_KNOWN = {"date", "git", "pwd", "ls"}


def _is_cmd(tok):
    return tok in _KNOWN


def test_prose_backticks_in_double_quotes_are_caught():
    """Name the Break: _expandable_mask treating double quotes as "no expansion" -> red (the shape of two real
    dev-harness incidents)."""
    assert S.suspicious_backticks('git commit -m "fix `isSelf` and `pw_login`"', _is_cmd) == ["isSelf", "pw_login"]


def test_single_quotes_escapes_and_real_substitution_pass():
    assert S.suspicious_backticks("git commit -m 'fix `isSelf`'", _is_cmd) == []
    assert S.suspicious_backticks('git commit -m "fix \\`isSelf\\`"', _is_cmd) == []
    assert S.suspicious_backticks('echo "built at `date +%s`"', _is_cmd) == []


def test_heredoc_two_tiers():
    """A `<<EOF` body is still substituted (scan it); a `<<'EOF'` body is literal (skip)."""
    assert S.suspicious_backticks("cat > f.md <<EOF\nsee `isSelf` here\nEOF", _is_cmd) == ["isSelf"]
    assert S.suspicious_backticks("cat > f.md <<'EOF'\nsee `isSelf` here\nEOF", _is_cmd) == []


def test_prose_sink_is_strict(monkeypatch):
    """With a prose-taking tool present, command-like backticks are blocked too (prose quoting a command contains a
    command). This repo's CLI has no prose-taking argument yet (`PROSE_SINKS` is empty), so a fake tool is registered
    to lock the rule. Name the Break: the strict leg / command-position rule / `python -m` leg degrading -> red."""
    monkeypatch.setattr(S, "PROSE_SINKS", frozenset({"demo-tool", "demo_tool"}))
    cmd = 'demo-tool ask --instruction "explain `git status` output" --caller c'
    assert S.suspicious_backticks(cmd, _is_cmd) == ["git status"]
    assert S.prose_sinks_invoked("python3 -m demo_tool ask --instruction x") == {"demo_tool"}
    assert S.prose_sinks_invoked("grep demo-tool notes.md") == frozenset()
    assert S.suspicious_backticks('git commit -m "explain `git status` output"', _is_cmd) == [], "no prose-taking tool -> not strict"


def test_prose_sinks_really_offer_the_at_file_way_out():
    """Membership criterion for PROSE_SINKS = it offers the `@file` way out. This repo's CLI has no prose-taking
    argument yet => the registry must be empty. Name the Break: someone registers `model-accounts` without adding
    `@file` to its argument (the deny text would teach a way out that does not work) -> red (at that point change this
    test to lock "it really accepts @file")."""
    assert S.PROSE_SINKS == frozenset()
    assert "@<file>" in S.explain(["x"], {"demo-tool"}) and "model-accounts" not in S.explain(["x"])
