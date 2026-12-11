# -*- coding: utf-8 -*-
"""devtools/lib/procident: killing by process name / cmdline substring kills everyone's processes (the host runs
resident engines)."""
from __future__ import annotations

import os
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "devtools", "lib"))

import procident as PI  # noqa: E402

MUST_CATCH = {
    "pkill -f pytest": "kill",
    "pkill mlx_vlm": "kill",
    "sudo pkill -9 -f 'model_accounts serve'": "kill",
    "killall python3": "kill",
    "cd /tmp && killall -9 node": "kill",
    "until ! pgrep -f prepush; do sleep 1; done": "loop_query",
    "while pgrep -f mutate >/dev/null; do sleep 2; done": "loop_query",
}

MUST_PASS = [
    "pkill -P 4242",                # by parent pid = identity
    "pkill -g 4242",
    "pkill 12345",                  # purely numeric pattern
    "pgrep -fl mlx",                # one-off diagnostics
    "kill 4242",
    "kill -TERM -- -4242",
    "while pgrep -P $$ >/dev/null; do sleep 1; done",   # wait for own children
    "echo 'pkill -f x'",
]


@pytest.mark.parametrize("cmd,kind", sorted(MUST_CATCH.items()))
def test_kill_by_name_is_caught(cmd, kind):
    assert kind in [h["kind"] for h in PI.bare_kill_by_substring(cmd)], cmd


@pytest.mark.parametrize("cmd", MUST_PASS)
def test_identity_based_kills_pass(cmd):
    assert PI.bare_kill_by_substring(cmd) == [], cmd


def test_remedy_points_to_pm2_and_process_groups():
    assert "pm2" in PI.DENY_REMEDY and "killpg" in PI.DENY_REMEDY
