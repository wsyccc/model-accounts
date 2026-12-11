# -*- coding: utf-8 -*-
"""Host injection point and host root (the places changed in pool move step 1, `docs/design/accounts.md` §2 / §3).

Each test states which production change turns it red (Break: ...). Expected values are hand-written, never taken live from the module under test.
"""
from __future__ import annotations

import os
import subprocess
import sys

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SRC = os.path.join(_REPO, "src")
_TESTS = os.path.join(_REPO, "tests")
for _p in (_SRC, _TESTS):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import fakehost  # noqa: E402
from model_accounts import enginecarry as EC  # noqa: E402
from model_accounts import host  # noqa: E402
from model_accounts import paths  # noqa: E402
from model_accounts import token as T  # noqa: E402


# Break: the slot list was changed wrongly in the move (host_root / machine_name / tiertable not added, or model_tiers not removed; step 2 added project_name) -- the host still injecting
# model_tiers would KeyError at provide time, and the host would not know to inject missing slots. List written by hand (= docs/design/accounts.md §3).
def test_slot_list_is_the_one_the_design_doc_and_the_integration_list_name():
    want = {"pgcli", "sqltext", "notifier", "transient_model_error", "project_dir_name", "ledger_path", "model_route",
            "reauth_link", "secret_fetch", "quota_observed", "api_ledger", "unreachable_is_failure", "transcript_flow",
            "text_redact", "fleet_run", "tiertable", "host_root", "machine_name", "project_name", "secret_put"}
    assert set(host.SLOTS) == want
    with pytest.raises(KeyError):
        host.provide("model_tiers", lambda: None)


# Break: host root falls back to the silent "count levels up from this file" default (after installing into site-packages, state files go elsewhere) / env no longer wins.
def test_host_root_is_env_then_slot_then_loud(monkeypatch, tmp_path):
    monkeypatch.setattr(host, "_loaders", {})
    with pytest.raises(paths.HostRootUnset):
        paths.host_root({})
    assert not isinstance(paths.HostRootUnset("x"), ImportError), "do not let the \"import failed\" fallback swallow it"
    host.provide("host_root", lambda: (lambda: str(tmp_path / "from-slot")))
    assert paths.host_root({}) == str(tmp_path / "from-slot")
    assert paths.host_root({"AGENTKIT_HOST_ROOT": str(tmp_path / "from-env")}) == str(tmp_path / "from-env")
    host.provide("host_root", lambda: (lambda: ""))
    with pytest.raises(paths.HostRootUnset):
        paths.host_root({})


# Break: `token._machine` imports a host module directly again (before the move: dev-harness's machineid), or no longer returns the fallback phrase when the slot is missing / raises.
def test_machine_name_comes_from_the_host_slot_and_falls_back_in_words(monkeypatch):
    assert T._machine() == "fake-machine"
    monkeypatch.setattr(host, "_loaders", {})
    assert T._machine() == "unknown machine"
    host.provide("machine_name", lambda: (lambda: (_ for _ in ()).throw(RuntimeError("boom"))))
    assert T._machine() == "unknown machine"


# Break: some module touches the host at import time (a `Lazy` attribute evaluated at module top level / in a default argument) -- when the host has not injected yet (Gideon cold start,
# a dev-harness entry point importing the pool before importing accounts) the whole module fails to import. In a clean subprocess with no slots injected, import each one.
def test_every_module_imports_with_no_host_injected():
    code = ("import importlib, pkgutil, sys\n"
            "import model_accounts\n"
            "from model_accounts import host\n"
            "names = [m.name for m in pkgutil.iter_modules(model_accounts.__path__) if m.name != '__main__']\n"
            "for n in names:\n"
            "    importlib.import_module('model_accounts.' + n)\n"
            "assert host.provided() == frozenset(), host.provided()\n"
            "print(len(names))\n")
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, cwd=_REPO,
                       env={**os.environ, "PYTHONPATH": _SRC})
    assert p.returncode == 0, p.stderr[-2000:]
    assert int(p.stdout.strip()) >= 35      # 36 modules when move step 1 landed (hand-counted: accounts 9 + claude 5 + codex 8 + failover 8 + legs 5 + besides __main__)


# Break: tier logic copied into the pool again (`from model_accounts import tiertable`) / silently falls back to a built-in table when the host did not inject `tiertable`.
def test_tier_resolution_goes_through_the_host_slot(monkeypatch):
    # Since v0.6.1 codex's `codexauto.model_of` moved back to dev-harness; in the pool, tier parsing is done by claude's quota request (`balance`).
    from model_accounts import balance as B
    from model_accounts import quotahdr as Q
    seen = []
    monkeypatch.setattr(Q, "request", lambda token, model, timeout: seen.append(model) or {})
    B._quota_request("claude", "tok", model="high", timeout=5)
    B._quota_request("claude", "tok", model="claude-custom-9", timeout=5)
    assert seen == ["claude-opus-5-5", "claude-custom-9"]           # fakehost.FakeTiers' fake table; concrete model names pass through
    monkeypatch.setattr(host, "_loaders", {})
    with pytest.raises(host.HostMissing):
        B._quota_request("claude", "tok", model="high", timeout=5)


# Break: sending the original text out when the host did not inject the redaction slot (switching engines with context reverting to "carry it unredacted"; `enginecarry`'s header says "never fall back to sending the original").
# On the agy side the pool calls `text_redact` itself (on the claude side redaction happens in the host's transcript parser).
def test_engine_carry_refuses_to_carry_without_the_redact_slot(monkeypatch, tmp_path):
    secret = "sk-ant-api03-" + "Q" * 40
    logs = tmp_path / "home" / ".gemini" / "antigravity-cli" / "brain" / "conv-r1" / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    (logs / "transcript_full.jsonl").write_text(
        '{"step_index":0,"type":"USER_INPUT","status":"DONE","content":"<USER_REQUEST>\\nOPEN-R1\\n</USER_REQUEST>"}\n'
        '{"step_index":1,"type":"PLANNER_RESPONSE","status":"DONE","content":"key is %s"}\n' % secret)
    home = str(tmp_path / "home")
    ok = EC.agy_carry("conv-r1", env={}, home=home)
    assert "OPEN-R1" in ok["text"] and secret not in ok["text"]
    loaders = dict(host._loaders)
    del loaders["text_redact"]
    monkeypatch.setattr(host, "_loaders", loaders)
    off = EC.agy_carry("conv-r1", env={}, home=home)
    assert off["text"] == "" and secret not in off["why"]


# Break: fakehost's default slots miss the host root (tests would write state into this repo / a real host repo root).
def test_fake_host_root_is_a_per_test_temp_dir():
    root = paths.host_root()
    assert os.path.isdir(root) and not root.startswith(_REPO)
    assert fakehost.MACHINE == T._machine()


# Break (dev-review 1f93aa9 B1): the functions that read switches / DB identity swallow "host root unknown" into ".env unreadable = off" -- if the host forgets to inject the root,
# the NAS store is **silently** switched off (for codex = every machine refreshes its own refresh_token and they kick each other out) instead of failing loudly. Before the move `_repo()` never raised; this came with the move.
def test_switch_readers_do_not_swallow_an_unknown_host_root(monkeypatch):
    from model_accounts import codexauth as CA
    from model_accounts import tokenstore as S
    for key in (T.ENV_FALLBACK, S.ENV_SWITCH, S.ENV_USER, CA.ENV_SWITCH):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(host, "_loaders", {})
    for call in (lambda: T.fallback_on(), lambda: S.switch_on(), lambda: S.pg_user(), lambda: CA.switch_on()):
        with pytest.raises(paths.HostRootUnset):
            call()
    # callers that pass an explicit repo root / explicitly skip .env still never touch the host root
    assert T.fallback_on(repo="") is False
    assert S.switch_on(env={}) is False
