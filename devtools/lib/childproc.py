# -*- coding: utf-8 -*-
"""childproc -- the single entry point for gates / probes to run child processes: own process group, the whole tree
reaped on timeout, full output written to disk, env scrubbed.

Why not reuse the process-tree helper from the package under test (local_llm's `_internal.proctree.run`; the same
applies to any similar helper this repo grows): it is **code under test**. If the pre-push / mutation-probe verdict
were produced through code under test, one commit that breaks it (e.g. rc always 0) would let the gate pass itself.
The gate's verdict chain may only depend on devtools/ and the standard library.
(Process-group reaping matches local_llm's proctree: new session + killpg TERM -> grace -> KILL; never kill by
process name.)
"""
from __future__ import annotations

import os
import signal
import subprocess
import tempfile
import time

TERM_GRACE_S = 5.0
#: Keys always stripped from the child env: ones that can change the test verdict (PYTEST_ADDOPTS -k / -p no:...,
#: PYTHONPATH swapping modules), and ones pointing git at the caller's repo (when called from a git hook, git sets
#: GIT_DIR / GIT_INDEX_FILE ..., which would misdirect temp repos in tests).
#: This is the "cannot be bypassed via env" half: nothing the caller sets reaches pytest.
STRIP_PREFIXES = ("PYTEST_", "GIT_", "COV_CORE_")
STRIP_KEYS = frozenset({"PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME", "PYTHONINSPECT", "PYTHONNOUSERSITE",
                        "PYTHONWARNINGS", "PYTHONSAFEPATH", "PYTHONUSERBASE", "PYTHONEXECUTABLE"})


def clean_env(base=None) -> dict:
    env = dict(os.environ if base is None else base)
    for k in list(env):
        if k in STRIP_KEYS or k.startswith(STRIP_PREFIXES):
            env.pop(k, None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    return env


def _killtree(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGTERM)
    except OSError:
        return
    end = time.monotonic() + TERM_GRACE_S
    while time.monotonic() < end:
        try:
            os.killpg(pid, 0)
        except OSError:
            return
        time.sleep(0.1)
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass


def run(argv, *, cwd: str, timeout_s: float, env=None) -> dict:
    """-> {"rc", "timed_out", "output"}. rc: process exit code; 127 if it cannot start; 124 on timeout (whole group
    reaped)."""
    with tempfile.TemporaryFile() as out:
        try:
            p = subprocess.Popen(list(argv), cwd=cwd, env=clean_env() if env is None else env,
                                 stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                 start_new_session=True)
        except OSError as e:
            return {"rc": 127, "timed_out": False, "output": "%s: %s" % (type(e).__name__, e)}
        timed_out = False
        try:
            p.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            _killtree(p.pid)
            p.wait()
        _killtree(p.pid)                 # also reap grandchildren left in the group (xdist workers etc.)
        out.seek(0)
        text = out.read().decode("utf-8", "replace")
    return {"rc": 124 if timed_out else p.returncode, "timed_out": timed_out, "output": text}
