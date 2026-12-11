# -*- coding: utf-8 -*-
"""Combined Bash gate `devtools/hooks/bash_gate.py`: real hook process + real payload, one red and one green per
check; docs-sync end to end in a temp repo."""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import devtools_kit as K  # noqa: E402

HOOK = os.path.join(REPO, "devtools", "hooks", "bash_gate.py")

RED = {
    "git push --no-verify origin main": ("gate-bypass", "--no-verify"),
    "SKIP_TESTS=1 git push origin main": ("gate-bypass", "SKIP_TESTS"),
    "git config core.hooksPath /dev/null": ("gate-bypass", "core.hooksPath"),
    "git push origin main 2>&1 | tail -20": ("pipe-verdict", "tail"),
    ".venv/bin/python -m pytest -q | head -30": ("pipe-verdict", "head"),
    "pkill -f pytest": ("process-identity", "pkill"),
    "killall python3": ("process-identity", "killall"),
    'git commit -m "fix `isSelf` handling"': ("safe-prose", "isSelf"),
}
GREEN = [
    "git push origin main",
    "git status && git log --oneline | head -5",
    ".venv/bin/python -m pytest -q -n 4",
    "pgrep -fl mlx",
    "git commit -m 'fix `isSelf` handling'",
    "ls -la",
]


@pytest.mark.parametrize("cmd,want", sorted(RED.items()))
def test_each_check_blocks(cmd, want):
    """Name the Break: removing any entry from CHECKS / a check's import failure being swallowed -> rc=0 -> red."""
    rc, err = K.run_hook(HOOK, K.bash_payload(cmd, "/tmp"))
    assert rc == 2, (cmd, err)
    assert "[%s]" % want[0] in err and want[1] in err, err


@pytest.mark.parametrize("cmd", GREEN)
def test_legit_commands_pass(cmd):
    rc, err = K.run_hook(HOOK, K.bash_payload(cmd, "/tmp"))
    assert rc == 0, (cmd, err)


def test_all_hits_are_listed_together():
    rc, err = K.run_hook(HOOK, K.bash_payload("git push --no-verify origin x | tail -3", "/tmp"))
    assert rc == 2 and "[gate-bypass]" in err and "[pipe-verdict]" in err


def test_fail_open_on_garbage_payload():
    r = subprocess.run([sys.executable, HOOK], input="{not json", capture_output=True, text=True)
    assert r.returncode == 0 and "[bash-gate]" in r.stderr
    rc, _err = K.run_hook(HOOK, {"tool_name": "Write", "tool_input": {"file_path": "/x"}})
    assert rc == 0


def test_hook_resolves_its_own_repo():
    """Repo root = three levels up from the hook; one level too few = rules fail to import = every check fails open,
    and the log looks just like an allow."""
    rc, err = K.run_hook(HOOK, K.bash_payload("git push --no-verify", "/tmp"))
    assert rc == 2 and "rule error" not in err


# ── docs-sync: hook copied into a temp repo (that hook's "this repo" = the temp repo), real git ──────────────
@pytest.fixture()
def sandbox(tmp_path):
    env = K.git_env(str(tmp_path))
    repo = str(tmp_path / "r")
    os.makedirs(repo)
    K.copy_devtools(repo)
    K.init_repo(repo, env, {"src/model_accounts/cli.py": 'p.add_argument("--json")\n', "docs/design/serve.md": "# s\n"})
    return repo, env, os.path.join(repo, "devtools", "hooks", "bash_gate.py")


def test_docs_sync_blocks_new_code_without_docs(sandbox):
    repo, env, hook = sandbox
    K.write(repo, "src/model_accounts/serve/rotate.py", "def rotate():\n    return 1\n")
    rc, err = K.run_hook(hook, K.bash_payload("git add src/model_accounts/serve/rotate.py && git commit -m 'feat: rotate'",
                                              repo), env=env)
    assert rc == 2 and "[docs-sync]" in err and "new-code-file" in err, err
    rc, err = K.run_hook(hook, K.bash_payload(
        "git add -A && git commit -m 'feat: rotate' -m 'Docs-Sync: n/a — internal helper only, no external entry point'", repo), env=env)
    assert rc == 0, err
    K.write(repo, "docs/design/serve.md", "# s\n\nrotate docs\n")
    rc, err = K.run_hook(hook, K.bash_payload("git add -A && git commit -m 'feat: rotate'", repo), env=env)
    assert rc == 0, err


def test_docs_sync_new_flag_and_agents_md_alone(sandbox):
    repo, env, hook = sandbox
    K.write(repo, "src/model_accounts/cli.py", 'p.add_argument("--json")\np.add_argument("--purge-all")\n')
    K.write(repo, "AGENTS.md", "# nav\n")
    # `-a` only takes tracked changes: AGENTS.md is new and not included -> no md at all
    rc, err = K.run_hook(hook, K.bash_payload("git commit -am 'feat: purge'", repo), env=env)
    assert rc == 2 and "--purge-all" in err and "no .md changed" in err, err
    # `git add -A` includes AGENTS.md, but it is a navigation doc, not a design doc
    rc, err = K.run_hook(hook, K.bash_payload("git add -A && git commit -m 'feat: purge'", repo), env=env)
    assert rc == 2 and "--purge-all" in err and "do not count as design docs" in err, err


def test_docs_sync_ignores_other_repos(sandbox, tmp_path):
    _repo, env, hook = sandbox
    other = K.init_repo(str(tmp_path / "other"), env, {"a.py": "x = 1\n"})
    K.write(other, "src/new.py", "y = 2\n")
    rc, err = K.run_hook(hook, K.bash_payload("git add -A && git commit -m x", other), env=env)
    assert rc == 0, err
