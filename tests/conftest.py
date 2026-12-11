# -*- coding: utf-8 -*-
"""Shared fixtures for the whole test suite.

- Insert `src/` into sys.path (each test file also inserts it itself: test files are self-contained).
- **Outbound seal**: the test process may only connect to loopback (127.0.0.0/8, ::1) and unix sockets; any other address raises `OSError` on the spot (tests never touch real services --
  the account pool deals with real accounts / real quota endpoints, and one test with a wrong address would touch a real account). Predicate `outbound_allowed` (pure function), locked by tests/test_conftest_seal.py.
"""
from __future__ import annotations

import ipaddress
import os
import socket
import sys

import pytest

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
TESTS = os.path.dirname(os.path.abspath(__file__))
for p in (SRC, TESTS):
    if p not in sys.path:
        sys.path.insert(0, p)


def outbound_allowed(family: int, address) -> bool:
    """Whether the test process may connect to this address (pure function): unix socket / loopback -> yes; everything else -> no."""
    if family == getattr(socket, "AF_UNIX", None):
        return True
    host = address[0] if isinstance(address, tuple) and address else address
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(str(host).split("%")[0]).is_loopback
    except ValueError:
        return False


_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex


def _sealed_connect(self, address):
    if not outbound_allowed(self.family, address):
        raise OSError("test outbound seal: connecting to %r is not allowed (loopback only)" % (address,))
    return _real_connect(self, address)


def _sealed_connect_ex(self, address):
    if not outbound_allowed(self.family, address):
        raise OSError("test outbound seal: connecting to %r is not allowed (loopback only)" % (address,))
    return _real_connect_ex(self, address)


@pytest.fixture(autouse=True)
def _outbound_seal(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", _sealed_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _sealed_connect_ex)
    yield


#: Account-pool state / credential env vars pinned in every test (ported from the same-named seal in dev-harness `tests/conftest.py`, 2026-11-30 account-pool move step 1).
#: Value = a literal, or `None` = a path inside this test's own temp dir. Do not remove: without pinning, tests read/write this machine's **real** state / credentials --
#:   - `HOME`: account -> config dir is `~/.<account>`, the setup-token lives there; the codex state dir and agy / claude binaries are also found via `~`;
#:   - `CODEX_AUTO_STATE_DIR`: a test that marks an account as cooling down would make real dispatch on this machine skip that account;
#:   - `AGENTKIT_QUOTA_FAKE`: the quota probe sends `POST /v1/messages` directly with the setup-token, and this file's outbound seal cannot reach **subprocesses** (dev-harness 2026-10-27
#:     incident: a subprocess hit api.anthropic.com for real with a fixture token) -- pinned to a "refuse every send" replay; tests that need readings point to their own replay;
#:   - the three legs / two store switches are pinned off: when on they fetch keys from the NAS, run the machine's real `agy models`, write host-root state/; tests that need them monkeypatch;
#:   - fallback valve pinned off: a dev machine's `.env` enabling it must not silently turn green the tests where "missing token must raise".
#:   - account-failover master switch pinned off (same as dev-harness): tests of failover setenv ACCOUNT_FAILOVER=1 themselves.
#:   - `MODEL_ACCOUNTS_LEDGER_DIR`: every pool observation is shadow-written into the local pending queue (step-2 ledger); it goes into this test's own temp dir,
#:     tests use it to check "was this entry recorded"; never the host root / the machine's real queue.
#:   - `MODEL_ACCOUNTS_CLAUDE_STATE` / `_CREDS_CACHE` / `_TASKCOST_STATE`: Claude cooldown ledger, credential copy (contains tokens!), in-flight tickets and samples,
#:     all go into this test's own temp dir (never read/write the real ones under host-root state/).
SEALED_ENV = {
    "HOME": None,
    "CODEX_AUTO_STATE_DIR": None,
    "ACCOUNT_USAGE_CACHE": None,
    "HARNESS_CLAUDE_AUTH_ALERT_STATE": None,
    "HARNESS_CLAUDE_API_LEG_STATE": None,
    "HARNESS_AGY_CLAUDE_LEG_STATE": None,
    "AGENTKIT_QUOTA_FAKE": os.path.join(TESTS, "fixtures", "quota_headers", "refuse-real-send.json"),
    "HARNESS_CLAUDE_LOGIN_FALLBACK": "off",
    "CLAUDE_API_FALLBACK": "0",
    "AGY_CLAUDE_LEG": "0",
    "HARNESS_CODEX_AUTH_STORE": "off",
    "HARNESS_CLAUDE_TOKEN_STORE": "off",
    "ACCOUNT_FAILOVER": "0",
    "MODEL_ACCOUNTS_LEDGER_DIR": None,
    "MODEL_ACCOUNTS_CLAUDE_STATE": None,
    "MODEL_ACCOUNTS_CREDS_CACHE": None,
    "MODEL_ACCOUNTS_TASKCOST_STATE": None,
}
#: These keys inherited from outside are removed in every test (inside a session / pod they point at real account config dirs / credentials; tests that need them setenv).
#: `MODEL_ACCOUNTS_CALIBRATION_DIR`: the estimator's correction-factor dir (if set on this machine, estimates are multiplied by real factors and expected values break).
UNSET_ENV = ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "CODEX_HOME", "ACCOUNT_ORDER",
             "MODEL_ACCOUNTS_CALIBRATION_DIR")


@pytest.fixture(autouse=True)
def _fake_host(monkeypatch, tmp_path_factory):
    """The account pool's host slots (`model_accounts.host`) start every test from a clean injection table, pre-injecting only the side-effect-free ones (`fakehost.defaults`:
    host root = this test's own temp dir, machine name, fake tier table, fake transcript parser / redactor); restored afterwards. Other slots are injected by the test via `fakehost.provide` -- notifier etc. are deliberately not pre-injected,
    forgetting to inject must yield `HostMissing`. env `AGENTKIT_HOST_ROOT` is removed too: the host root is only the temp dir this fixture provides, never this repo / a real host repo root.
    `SEALED_ENV` is pinned at the same time (locked by `tests/test_conftest_seal.py`)."""
    import fakehost  # noqa: PLC0415 -- tests/ is on sys.path (top of this file)
    sandbox = tmp_path_factory.mktemp("seal")
    monkeypatch.delenv("AGENTKIT_HOST_ROOT", raising=False)
    for key in UNSET_ENV:
        monkeypatch.delenv(key, raising=False)
    for key, value in SEALED_ENV.items():
        if value is None:
            value = str(sandbox / key.lower())
            if key == "HOME":
                os.makedirs(value, exist_ok=True)
        monkeypatch.setenv(key, value)
    fakehost.reset(monkeypatch, str(tmp_path_factory.mktemp("host-root")))
    yield
