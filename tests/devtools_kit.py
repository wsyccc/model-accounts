# -*- coding: utf-8 -*-
"""Small shared helpers for devtools tests (explicitly imported and called, no fixture magic): a sealed git
environment + temp repos + running hooks.

Sealed: ignores the host's ~/.gitconfig (which may set commit.gpgsign / core.hooksPath / another identity) and the
caller's GIT_* (when called from a git hook, git sets GIT_DIR / GIT_INDEX_FILE, which would misdirect temp repos).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(REPO, "devtools", "lib")
HOOKS = os.path.join(REPO, "devtools", "hooks")
for _p in (LIB, os.path.join(REPO, "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def git_env(home: str) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    cfg = os.path.join(home, ".gitconfig-empty")
    if not os.path.exists(cfg):
        with open(cfg, "w", encoding="utf-8") as fh:
            fh.write("")
    env.update(GIT_CONFIG_GLOBAL=cfg, GIT_CONFIG_NOSYSTEM="1", HOME=home,
               GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    env.pop("PYTEST_ADDOPTS", None)
    return env


def git(repo: str, *args, env: dict, check: bool = True, **kw):
    r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, env=env,
                       stdin=subprocess.DEVNULL, **kw)
    if check and r.returncode != 0:
        raise AssertionError("git %s failed: %s%s" % (" ".join(args), r.stdout, r.stderr))
    return r


def write(root: str, rel: str, text: str) -> str:
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as fh:
        fh.write(text)
    return p


def init_repo(path: str, env: dict, files: dict) -> str:
    os.makedirs(path, exist_ok=True)
    git(path, "init", "-q", "-b", "main", env=env)
    for rel, text in files.items():
        write(path, rel, text)
    git(path, "add", "-A", env=env)
    git(path, "commit", "-q", "-m", "init", env=env)
    return path


def copy_devtools(dest: str) -> None:
    """Copy this repo's devtools/lib + devtools/hooks + githooks into a temp repo (for that hook copy, "this repo" is
    the temp repo)."""
    for sub in ("devtools/lib", "devtools/hooks", "githooks"):
        shutil.copytree(os.path.join(REPO, sub), os.path.join(dest, sub),
                        ignore=shutil.ignore_patterns("__pycache__"), dirs_exist_ok=True)


def run_hook(script: str, payload: dict, *, env=None, timeout: int = 60):
    """Run a hook script with the current interpreter, payload via stdin -> (rc, stderr)."""
    r = subprocess.run([sys.executable, script], input=json.dumps(payload), capture_output=True, text=True,
                       env=env, timeout=timeout)
    return r.returncode, r.stderr


def bash_payload(cmd: str, cwd: str = REPO) -> dict:
    return {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": cwd, "session_id": "s-test",
            "hook_event_name": "PreToolUse"}
