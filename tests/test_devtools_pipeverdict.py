# -*- coding: utf-8 -*-
"""devtools/lib/pipeverdict: a pipeline swallowing the verdict (failure reported as success)."""
from __future__ import annotations

import os
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "devtools", "lib"))

import pipeverdict as P  # noqa: E402

MUST_CATCH = {
    "git push origin x 2>&1 | tail -40": "git push",
    "git -C /tmp/r push origin x | tail": "git push",
    "git commit -m x | cat": "git commit",
    "githooks/pre-push origin url < refs | tail": "pre-push",
    "devtools/setup-dev | tail -3": "setup-dev",
    ".venv/bin/python -m pytest -q | head -50": "python -m pytest",
    "pytest -q tests/test_x.py | head": "pytest",
    "devtools/mutate run --spec s.json | head": "mutate",
    "git rebase origin/main | tail -1 && git push": "git rebase",
    "if git pull --rebase | tail -1; then echo ok; fi": "git pull",
}

MUST_PASS = [
    "git push origin x",
    "set -o pipefail; git push origin x | tail",
    "set -euo pipefail; .venv/bin/python -m pytest -q | head",
    ".venv/bin/python -m pytest -q | tail -5",          # verdict line survives
    ".venv/bin/python -m pytest -q | grep -E '^E ' | head",  # author deliberately selects lines
    "git push origin x 2>&1 | grep -q rejected",        # predicate form
    "git push origin x 2>&1 | tee /tmp/push.log",       # output kept on disk
    "git log --oneline | head",
    "git rebase origin/main | tail -1; git status",     # next step does not look at rc anyway
    "pytest --help | head",
]


@pytest.mark.parametrize("cmd,head", sorted(MUST_CATCH.items()))
def test_swallowed_verdicts_are_caught(cmd, head):
    """Name the Break: removing any family (rc is the verdict / verdict at the end / rc gates the next step) -> the
    matching case goes red."""
    heads = [h["head"] for h in P.swallowed_rc(cmd)]
    assert head in heads, (cmd, heads)


@pytest.mark.parametrize("cmd", MUST_PASS)
def test_legit_pipelines_pass(cmd):
    assert P.swallowed_rc(cmd) == [], cmd


def test_describe_names_the_real_rc_source():
    text = P.describe(P.swallowed_rc("git push origin x | tail -3"))
    assert "`tail`" in text and "git push" in text
