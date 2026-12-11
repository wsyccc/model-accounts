# -*- coding: utf-8 -*-
"""The account-pool sources must **parse** on python 3.9 (`docs/design/accounts.md` §7).

Why: by design dev-harness keeps a pinned read-only copy, and its account entry points use `python3` on PATH (rusty has system 3.9.6);
all green on mac (3.13) but a SyntaxError on rusty = account selection / switching before starting claude fails entirely on that machine.
Scope: **syntax** only (`ast.parse(feature_version=)`); 3.10+ stdlib APIs (`datetime.UTC` etc.) are not detected -- dev-harness's `pyfloor`
checks the copy again. Break: `src/model_accounts/` uses a match statement / parenthesized multiple with / `except*` or other syntax 3.9 rejects.
"""
from __future__ import annotations

import ast
import os

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PKG = os.path.join(_REPO, "src", "model_accounts")
FLOOR = (3, 9)


def _sources():
    for dp, dns, fns in os.walk(_PKG):
        dns[:] = [d for d in dns if d != "__pycache__"]
        for fn in sorted(fns):
            if fn.endswith(".py"):
                yield os.path.join(dp, fn)


def test_every_source_file_parses_on_the_floor_version():
    bad = []
    files = list(_sources())
    assert len(files) >= 39       # move step 1: 36 modules + 4 in _internal (hand-counted); guards against a no-op that scans zero files
    for p in files:
        with open(p, encoding="utf-8") as fh:
            src = fh.read()
        try:
            ast.parse(src, filename=p, feature_version=FLOOR)
        except SyntaxError as e:
            bad.append("%s:%s %s" % (os.path.relpath(p, _REPO), e.lineno, e.msg))
    assert not bad, bad


def test_the_floor_check_has_teeth():
    """A match statement (3.10) must be rejected under floor=3.9 -- otherwise the test above is always green."""
    try:
        ast.parse("match x:\n    case 1:\n        pass\n", feature_version=FLOOR)
    except SyntaxError:
        return
    raise AssertionError("feature_version=(3, 9) did not reject the match statement")
