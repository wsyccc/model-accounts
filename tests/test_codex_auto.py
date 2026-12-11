# -*- coding: utf-8 -*-
"""The remaining half of `codexauto` (v0.6.1): account order, cooldown ledger, private state files, JSONL failure
parsing; the interactive relay / sessions / supervisor are removed.

Design doc `docs/design/codex.md` §3. Fake dirs, no codex started, no network; expectations hand-written. Each test
states which production change would turn it red (Break: ...).
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest


REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

import fakehost  # noqa: E402,F401 -- account-pool repo: fake host (the cooldown ledger's shadow write goes through a host slot; no DB in tests)
from model_accounts import codexauto as CA  # noqa: E402


def test_default_account_names_match_terminal_aliases(monkeypatch, tmp_path):
    # Break: the names / dirs of the default three accounts change (the owner's three terminal aliases codex / codex_a / codex_b).
    monkeypatch.delenv("CODEX_AUTO_ACCOUNTS", raising=False)
    got = CA.parse_accounts(home=str(tmp_path))
    assert [(a.name, Path(a.home).name) for a in got] == [
        ("codex", ".codex"), ("codex_a", ".codex_a"), ("codex_b", ".codex_b")
    ]


def test_explicit_accounts_keep_order_and_reject_bad_entries(tmp_path):
    # Break: comma / whitespace separators not accepted, order rearranged; bad entries (missing `=`, invalid name,
    # duplicate, empty path) silently swallowed instead of raising.
    got = CA.parse_accounts("b=%s, a='%s'" % (tmp_path / "b", tmp_path / "a dir"))
    assert [(a.name, a.home) for a in got] == [("b", str(tmp_path / "b")), ("a", str(tmp_path / "a dir"))]
    for raw in ("nohome", "bad name=/x", "a=/x a=/y", "a="):
        with pytest.raises(ValueError):
            CA.parse_accounts(raw)


def test_cooldown_ledger_is_private_and_expires(tmp_path, monkeypatch):
    # Break: the cooldown ledger / its directory is not 0600 / 0700 (it holds verbatim failure text); still cooling down
    # after expiry; clearing (until=0) has no effect.
    root = tmp_path / "state"
    now = time.time()
    CA.mark_limited("c1", until=now + 3600, reason="You've hit your usage limit", root=str(root))
    CA.mark_limited("c2", until=now - 1, reason="old", root=str(root))
    health = CA.load_health(str(root))
    assert CA._is_limited("c1", health, now) and not CA._is_limited("c2", health, now)
    assert not CA._is_limited("nobody", health, now)
    f = root / "accounts.json"
    assert stat.S_IMODE(f.stat().st_mode) == 0o600 and stat.S_IMODE(root.stat().st_mode) == 0o700
    CA.mark_limited("c1", until=0, root=str(root))
    assert not CA._is_limited("c1", CA.load_health(str(root)), now)


def test_surrogate_pairs_are_normalized_in_parsed_text_and_state(tmp_path):
    # Break: when codex writes a non-BMP character as `🧵`, lone surrogate code points remain in the parsed result /
    # cooldown ledger -> strict UTF-8 writes / prints blow up.
    line = '{"type": "item.completed", "item": {"type": "agent_message", "text": "thread \\ud83e\\uddf5"}}'
    res = CA.parse_codex_jsonl(line + "\n" + '{"type": "turn.completed"}\n', "", 0)
    assert res.ok and res.text == "thread \U0001F9F5"
    root = tmp_path / "state"
    CA.mark_limited("c1", until=1.0, reason="boom 🧵", root=str(root))
    saved = json.loads((root / "accounts.json").read_text(encoding="utf-8"))
    assert saved["accounts"]["c1"]["last_reason"].encode("utf-8")


def test_the_interactive_relay_and_its_supervisor_are_gone():
    # Break: someone moves "start a codex process / three-account relay / interactive terminal" back into the pool (that
    # half belongs to dev-harness `codexrun` + the `bin/codex_auto` thin shell); or the Node supervisor ships again.
    for name in ("execute_prompt", "run_codex", "build_command", "build_native_command", "build_supervised_commands",
                 "supervisor_config", "store_pull_command", "build_handoff_prompt", "load_session", "main"):
        assert not hasattr(CA, name), name
    from model_accounts import codexrejected as RJ
    assert not hasattr(RJ, "supervisor_settings")
    assert not (REPO / "src" / "model_accounts" / "codexauto_supervisor.mjs").exists()


def test_running_the_removed_cli_fails_loudly():
    # Break (dev-review v0.6.1): `python -m model_accounts.codexauto ...` (dev-harness's old forwarding layer lands here too)
    # exits silently with rc 0 -- old callers think it ran.
    env = dict(os.environ, PYTHONPATH=str(REPO / "src"))
    p = subprocess.run([sys.executable, "-m", "model_accounts.codexauto", "exec", "--help"], capture_output=True,
                       text=True, env=env, timeout=60)
    assert p.returncode == 2 and "v0.6.1" in p.stderr and p.stdout == ""
