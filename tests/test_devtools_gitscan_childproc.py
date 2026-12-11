# -*- coding: utf-8 -*-
"""devtools/lib/gitscan (recognizing git calls / inner scripts) + childproc (gate child processes: scrubbed env,
whole group reaped on timeout)."""
from __future__ import annotations

import os
import sys
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "devtools", "lib"))

import childproc as CP  # noqa: E402
import gitscan as GS  # noqa: E402
import shelllex as SL  # noqa: E402


def _call(cmd):
    return [GS.seg_git_call(s) for s in SL.segments(cmd)]


def test_git_sub_skips_value_options_and_expands_aliases():
    assert _call("git -C /tmp/r -c user.name=x push origin main")[0][0] == "push"
    sub, args, _pairs = _call("git -c alias.ci='commit -n' ci -m x")[0]
    assert sub == "commit" and args[:1] == ["-n"], "alias args come first (git's real expansion order)"
    assert _call("GIT_DIR=x git status")[0][2] == [("GIT_DIR", "x")]
    assert _call("echo git push")[0][0] is None


def test_hoist_substitutions_separates_the_body():
    out = GS.hoist_substitutions("git commit -m x $(git push --no-verify)")
    heads = [GS.seg_git_call(s)[0] for s in SL.segments(out)]
    assert "push" in heads and "commit" in heads
    assert GS.hoist_substitutions("git commit -m \"$(date)\"") == "git commit -m \"$(date)\"", "quoted substitutions are left alone"
    assert GS.hoist_substitutions("echo $(unbalanced") == "echo $(unbalanced"


def test_command_layers_peel_shell_c_and_ssh():
    layers = GS.command_layers("ssh -p 22 friday 'bash -lc \"git push --no-verify\"'")
    assert any("git push --no-verify" == x.strip() for x in layers), layers
    assert GS.command_layers("ssh -N -L 1:x:2 friday") == ["ssh -N -L 1:x:2 friday"]
    assert len(GS.command_layers("bash -c 'bash -c \"bash -c \\\"bash -c x\\\"\"'", max_depth=1)) <= 2


def test_chain_assigns_sees_exports_and_prefixes():
    got = GS.chain_assigns("export A=1; B=2 make; C=3")
    assert ("A", "1") in got and ("B", "2") in got and ("C", "3") in got


def test_clean_env_strips_everything_that_can_change_a_verdict():
    """Name the Break: clean_env missing PYTEST_ADDOPTS / PYTHONPATH / GIT_DIR -> the pre-push verdict could be
    rewritten via env."""
    env = CP.clean_env({"PYTEST_ADDOPTS": "-k x", "PYTEST_PLUGINS": "y", "PYTHONPATH": "/evil", "GIT_DIR": "/x",
                        "GIT_INDEX_FILE": "/i", "PATH": "/usr/bin", "HOME": "/h"})
    assert set(env) == {"PATH", "HOME", "PYTHONDONTWRITEBYTECODE", "PYTHONUNBUFFERED"}


def test_run_captures_output_and_kills_the_whole_group_on_timeout(tmp_path):
    r = CP.run([sys.executable, "-c", "print('hi'); import sys; sys.exit(3)"], cwd=str(tmp_path), timeout_s=30)
    assert r["rc"] == 3 and "hi" in r["output"] and not r["timed_out"]
    marker = tmp_path / "grandchild.pid"
    code = ("import subprocess, sys, time\n"
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "open(%r, 'w').write(str(p.pid))\n"
            "time.sleep(60)\n" % str(marker))
    t0 = time.monotonic()
    r = CP.run([sys.executable, "-c", code], cwd=str(tmp_path), timeout_s=2)
    assert r["timed_out"] and r["rc"] == 124 and time.monotonic() - t0 < 20
    pid = int(marker.read_text())
    deadline = time.monotonic() + 5
    alive = True
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except OSError:
            alive = False
            break
        time.sleep(0.1)
    assert not alive, "grandchild not reaped: killing only the direct child on timeout leaves orphans"
    assert CP.run(["/nonexistent/binary"], cwd=str(tmp_path), timeout_s=5)["rc"] == 127
