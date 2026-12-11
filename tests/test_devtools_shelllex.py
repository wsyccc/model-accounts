# -*- coding: utf-8 -*-
"""Locks for devtools/lib/shelllex: every Bash gate relies on it to find the command word; a bug here = all five
gates go silently blind."""
from __future__ import annotations

import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "devtools", "lib"))

import shelllex as SL  # noqa: E402


def _heads(cmd):
    return [SL.strip_prefix(s)[0] for s in SL.segments(cmd) if SL.strip_prefix(s)]


def test_command_position_survives_prefixes():
    """Name the Break: strip_prefix failing to strip any prefix kind (assignment / wrapper and its value / reserved
    word / brace / leading redirection) -> red."""
    cases = {
        "FOO=1 git push": "git",
        "env -u git git commit -m x": "git",
        "sudo -u alex git push": "git",
        "nice -n 5 git push": "git",
        "timeout 30 git push": "git",
        "if true; then git push; fi": "git",
        "{ git add -A && git commit -m x; }": "git",
        ">/dev/null git commit -m x": "git",
        "2>&1 git push": "git",
        "env -S 'git push origin x'": "git",
    }
    for cmd, want in cases.items():
        assert want in _heads(cmd), (cmd, _heads(cmd))


def test_merged_operators_and_line_continuations_split():
    """Name the Break: `&&`+newline merged by shlex into `&&;`, or a continuation turned into a separator -> the second
    half of the command becomes invisible to the gate."""
    assert "git" in _heads("cd x &&\n git push")
    segs = SL.segments("git add a.py \\\n  b.py && git commit -m x")
    assert segs[0] == ["git", "add", "a.py", "b.py"], segs


def test_heredoc_body_is_data_unless_executed():
    """Bodies are data: a git push inside `cat <<'EOF'` is not a command; the body of `bash <<EOF` is a command and
    must not be stripped."""
    data = "cat > f.md <<'EOF'\ngit push --no-verify\nEOF"
    assert "git" not in _heads(data)
    run = "bash <<EOF\ngit push --no-verify\nEOF"
    assert "git" in _heads(run)
    regs = SL.heredoc_regions("cat <<EOF\nx\nEOF\ncat <<'Q'\ny\nQ")
    assert [r["expands"] for r in regs] == [True, False]


def test_heredoc_without_terminator_is_not_stripped():
    """Missing terminator -> no strip (a wrong strip = hiding the real rest of the command)."""
    cmd = "cat <<EOF\ngit push --no-verify"
    assert SL.strip_heredocs(cmd) == cmd


def test_redirects_and_arg_digits():
    """The 2 in `--retry 2 > log` is an argument; the 2 in `2>/dev/null` is an fd."""
    toks = SL.tokenize("cmd --retry 2 > log")
    assert SL.strip_redirs(toks[1:]) == ["--retry", "2"]
    toks = SL.tokenize("cmd a 2>/dev/null")
    assert SL.strip_redirs(toks[1:]) == ["a"]


def test_strip_comments_keeps_quoted_hash_and_positions():
    src = "echo '# not a comment' # real comment\nx=1\n"
    out = SL.strip_comments(src)
    assert "# not a comment" in out and "real comment" not in out
    assert len(out) == len(src) and out.count("\n") == src.count("\n")


def test_unbalanced_quotes_fail_open():
    assert SL.segments("echo 'unterminated") is None
