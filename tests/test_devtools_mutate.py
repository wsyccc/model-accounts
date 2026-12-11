# -*- coding: utf-8 -*-
"""Mutation probe `devtools/mutate`: rules (anchors / attribution / verdicts) + temp-repo end to end (red / no-teeth /
error must all be producible)."""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "devtools", "lib"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import devtools_kit as K  # noqa: E402
import mutate as M  # noqa: E402

CLI = os.path.join(REPO, "devtools", "mutate")


def test_anchor_state_handles_nesting():
    assert M.anchor_state("x = 1\n", "x = 1", "# x = 1") == M.ANCHOR_OK          # old ⊂ new
    assert M.anchor_state("return a and b\n", "return a and b", "return a") == M.ANCHOR_OK   # new ⊂ old
    assert M.anchor_state("f()\nf()\n", "f()", "g()") == M.ANCHOR_AMBIGUOUS
    assert M.anchor_state("f()\ng()\n", "f()", "g()") == M.ANCHOR_NEW_PRESENT
    assert M.anchor_state("h()\n", "f()", "g()") == M.ANCHOR_MISSING


def test_failed_cases_and_matching():
    out = ("FAILED tests/test_x.py::test_a - AssertionError: assert 1 == 2\n"
           "FAILED tests/test_x.py::test_p[cd $D && git commit] - boom\n"
           "FAILED to connect to the database\n")
    got = M.failed_cases(out)
    assert got == {"tests/test_x.py::test_a", "tests/test_x.py::test_p[cd $D && git commit]"}
    assert M.case_matches("tests/test_x.py::test_a", "test_a")
    assert not M.case_matches("tests/test_x.py::test_abc", "test_a")     # no substring matching
    assert M.case_matches("tests/test_x.py::test_p[x]", "tests/test_x.py::test_p")
    assert M.verdict(0, set(), []) == M.V_NO_TEETH
    assert M.verdict(1, {"tests/t.py::test_b"}, ["test_a"]) == M.V_EXPECT_MISS
    assert M.verdict(1, {"tests/t.py::test_a"}, ["test_a"]) == M.V_RED
    assert M.exit_code([{"verdict": M.V_RED}, {"verdict": M.V_NO_TEETH}]) == 1
    assert M.exit_code([{"verdict": M.V_RED}, {"verdict": M.V_ERROR}]) == 2


def test_spec_validation():
    with pytest.raises(M.SpecError):
        M.load_spec({"mutations": [{"file": "a.py", "old": "x", "new": "x", "tests": ["t"]}]})
    with pytest.raises(M.SpecError):
        M.load_spec({"mutations": [{"file": "a.py", "old": "x", "new": "y"}]})       # no command
    pts = M.load_spec({"mutations": [{"file": "a.py", "old": "x", "new": "y", "tests": ["tests/t.py"]}]})
    assert pts[0]["cmd"][:3] == [".venv/bin/python", "-m", "pytest"] and pts[0]["cmd"][-1] == "tests/t.py"


@pytest.mark.timeout(600)
def test_end_to_end_red_no_teeth_and_error(tmp_path):
    """Real CLI run: a locked mutation -> red; an unlocked one -> no-teeth (rc 1); missing anchor -> error; the
    worktree is not changed by a single byte."""
    env = K.git_env(str(tmp_path))
    repo = str(tmp_path / "r")
    files = {
        "pkg/calc.py": "def add(a, b):\n    return a + b\n\n\ndef unused(a):\n    return a * 2\n",
        "tests/test_calc.py": ("import os, sys\nsys.path.insert(0, os.path.dirname(os.path.dirname("
                               "os.path.abspath(__file__))))\nfrom pkg.calc import add\n\n\n"
                               "def test_add():\n    assert add(2, 3) == 5\n"),
    }
    K.init_repo(repo, env, files)
    os.symlink(os.path.join(REPO, ".venv"), os.path.join(repo, ".venv"))
    spec = {"mutations": [
        {"label": "add-minus", "file": "pkg/calc.py", "old": "return a + b", "new": "return a - b",
         "tests": ["tests/test_calc.py"], "expect_red": ["test_add"]},
        {"label": "unused-x3", "file": "pkg/calc.py", "old": "return a * 2", "new": "return a * 3",
         "tests": ["tests/test_calc.py"]},
        {"label": "gone", "file": "pkg/calc.py", "old": "return nothing", "new": "x",
         "tests": ["tests/test_calc.py"]},
    ]}
    sp = K.write(str(tmp_path), "spec.json", json.dumps(spec))
    before = open(os.path.join(repo, "pkg/calc.py"), encoding="utf-8").read()
    r = subprocess.run([sys.executable, CLI, "run", "--spec", sp, "--repo", repo, "--json"],
                       capture_output=True, text=True, timeout=600)
    got = {x["label"]: x for x in json.loads(r.stdout)}
    assert got["add-minus"]["verdict"] == "red" and got["add-minus"]["caught"] == ["tests/test_calc.py::test_add"]
    assert got["unused-x3"]["verdict"] == "no-teeth"
    assert got["gone"]["verdict"] == "error" and "missing" in got["gone"]["note"]
    assert r.returncode == 1, r.stderr
    assert open(os.path.join(repo, "pkg/calc.py"), encoding="utf-8").read() == before, "the probe touched the worktree"
    r = subprocess.run([sys.executable, CLI, "check", "--spec", sp, "--repo", repo], capture_output=True, text=True)
    assert r.returncode == 2 and "missing" in r.stdout
