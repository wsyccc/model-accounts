# -*- coding: utf-8 -*-
"""devtools/lib/gatebypass: bans --no-verify and selectively disabled checks (hard rule). Real bypasses must be
caught; legitimate commands must pass."""
from __future__ import annotations

import os
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "devtools", "lib"))

import gatebypass as G  # noqa: E402

MUST_CATCH = {
    "git push --no-verify origin x": "no_verify",
    "git commit --no-verify -m x": "no_verify",
    "git commit -n -m x": "no_verify",
    "git commit -an -m x": "no_verify",
    "git merge --no-verify feature/1": "no_verify",
    "git -C /tmp/r push --no-verify": "no_verify",
    "bash -lc 'git push --no-verify'": "no_verify",
    "ssh friday 'cd ~/model_accounts && git push --no-verify'": "no_verify",
    "SKIP_TESTS=1 git push": "env",
    "SKIP=lint git commit -m x": "env",
    "DOCS_SYNC_SKIP=1 git commit -m x": "env",
    "LINT_WARN_ONLY=1 git push": "env",
    "HUSKY=0 git push": "env",
    "PYTEST_ADDOPTS='-k nothing' git push": "env",
    "export SKIP_PREPUSH=1 && git push": "env",
    "SKIP_TESTS=$X git push": "env",
    "git -c core.hooksPath=/dev/null push": "hooks_path",
    "git -c core.hooksPath=/tmp/empty commit -m x": "hooks_path",
    "git config core.hooksPath /dev/null": "hooks_path_config",
    "git config --local core.hooksPath .git/hooks && git push": "hooks_path_config",
    "git config --unset core.hooksPath": "hooks_path_config",
}

MUST_PASS = [
    "git push origin bug/1",
    "git push -n origin x",                         # push's -n is --dry-run
    "git commit -am 'msg'",
    "git commit -m 'mention --no-verify in the message'",
    "git commit -mfix-n",                           # the n is inside -m's attached value, not -n
    "git config --get core.hooksPath",
    "git config core.hooksPath",                    # no value = read
    "git config core.hooksPath githooks",           # exactly what setup-dev writes
    "SKIP_TESTS=0 git push",                        # neutral value = unset
    "SKIP_TESTS=1 .venv/bin/python -m pytest -q",   # no push / commit: a diagnostic run
    "echo 'git push --no-verify'",
    "grep -rn -- --no-verify docs/",
    "cat > notes.md <<'EOF'\ngit push --no-verify\nEOF",
    "HUSKY=1 git push",
]


@pytest.mark.parametrize("cmd,kind", sorted(MUST_CATCH.items()))
def test_bypasses_are_caught(cmd, kind):
    """Name the Break: removing any leg (--no-verify / env shapes / -c hooksPath / git config / inner script) -> the
    matching case goes red."""
    kinds = [h["kind"] for h in G.bypass_hits(cmd)]
    assert kind in kinds, (cmd, kinds)


@pytest.mark.parametrize("cmd", MUST_PASS)
def test_legit_commands_pass(cmd):
    assert G.bypass_hits(cmd) == [], cmd


def test_uncertain_value_counts_as_disabling():
    """A non-literal value -> None (consumers treat it strictly). Collapsing to False = bypass by using a variable."""
    assert G.env_disables_a_gate("SKIP_TESTS", "$X") is None
    assert G.env_disables_a_gate("HUSKY", "0") is True
    assert G.env_disables_a_gate("HUSKY", "1") is False
    assert G.env_disables_a_gate("PATH", "/x") is False


def test_deny_text_names_the_way_out():
    hits = G.bypass_hits("git push --no-verify")
    text = G.DENY_HEAD + G.describe(hits) + G.DENY_REMEDY
    assert "--no-verify" in G.describe(hits)
    assert "pytest -q -n 4" in text and "Docs-Sync: n/a" in text
