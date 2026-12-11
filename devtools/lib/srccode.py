# -*- coding: utf-8 -*-
"""srccode -- keep **only code** from source (strip comments and docstrings). Regression locks that assert on source
shape must go through it (linted in testhygiene).

Ported from dev-harness `lib/srccode.py` (dev-harness tripped on this 9 times on 2026-08-05): regression locks
asserting on **source text** collided with comments, in both directions --
  - false green: a mutation deleted the code but a comment still had the same words -> `assert "x" in src` still
    passes (a toothless lock);
  - false red: a comment says "we deliberately do not use X" and the assert is `"X" not in src` -> red although the
    code is correct.
Root cause: asserting on text, not code. Companion discipline: assert behavior rather than text when you can; count
rather than just check presence when you can.

Usage:
    from srccode import code_of
    assert "os.replace" in code_of(os.path.join(REPO, "src/model_accounts/_internal/atomicio.py"))
"""
from __future__ import annotations

import io
import os
import sys
import tokenize

_LIB_DIR = os.path.dirname(os.path.realpath(__file__))
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

__all__ = ["python_code", "shell_code", "code_of", "code_lines"]


def python_code(text: str) -> str:
    """Python source -> comments and docstrings blanked with spaces (line / column numbers unchanged). Uses tokenize,
    so a `#` inside a string is not hit."""
    src = text if isinstance(text, str) else ""
    if not src:
        return ""
    out = list(src)
    lines = src.splitlines(keepends=True)
    offs, acc = [], 0
    for ln in lines:
        offs.append(acc)
        acc += len(ln)

    def _blank(srow, scol, erow, ecol):
        for r in range(srow, erow + 1):
            if r - 1 >= len(offs):
                break
            base = offs[r - 1]
            a = base + (scol if r == srow else 0)
            b = base + (ecol if r == erow else len(lines[r - 1]))
            for i in range(a, min(b, len(out))):
                if out[i] != "\n":
                    out[i] = " "

    prev = tokenize.INDENT
    try:
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type == tokenize.COMMENT:
                _blank(tok.start[0], tok.start[1], tok.end[0], tok.end[1])
            elif tok.type == tokenize.STRING and prev in (tokenize.INDENT, tokenize.DEDENT, tokenize.NEWLINE,
                                                          tokenize.NL):
                _blank(tok.start[0], tok.start[1], tok.end[0], tok.end[1])
            if tok.type not in (tokenize.NL, tokenize.COMMENT):
                prev = tok.type
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return src
    return "".join(out)


def shell_code(text: str) -> str:
    """Shell source -> code only (reuses shelllex's quote-aware stripping instead of a second copy)."""
    from shelllex import strip_comments  # noqa: PLC0415
    return strip_comments(text if isinstance(text, str) else "")


def code_of(path: str) -> str:
    """Read a file -> code only. Stripper chosen by extension / shebang; neither recognized -> unchanged."""
    with open(path, encoding="utf-8", errors="replace") as fh:
        src = fh.read()
    ext = os.path.splitext(path)[1].lower()
    if ext == ".py":
        return python_code(src)
    if ext in (".sh", ".bash"):
        return shell_code(src)
    first = src.split("\n", 1)[0] if src.startswith("#!") else ""
    if "python" in first:
        return python_code(src)
    if first and any(x in first for x in ("bash", "/sh", "env sh", "zsh")):
        return shell_code(src)
    return src


def code_lines(path: str) -> list:
    """`code_of` + drop blank lines (window-style asserts are not diluted by blanks left from comments)."""
    return [ln for ln in code_of(path).splitlines() if ln.strip()]
