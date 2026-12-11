# -*- coding: utf-8 -*-
"""Lock on the outbound-network seal itself. Name the Break: `outbound_allowed` lets a non-loopback address through (or the seal is not installed) -> red here."""
from __future__ import annotations

import os
import socket
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
import conftest  # noqa: E402


def test_only_loopback_is_allowed():
    assert conftest.outbound_allowed(socket.AF_INET, ("127.0.0.1", 80))
    assert conftest.outbound_allowed(socket.AF_INET6, ("::1", 80, 0, 0))
    assert not conftest.outbound_allowed(socket.AF_INET, ("10.0.0.9", 18080))
    assert not conftest.outbound_allowed(socket.AF_INET, ("example.com", 443))


def test_the_seal_is_live_in_every_test():
    s = socket.socket()
    try:
        with pytest.raises(OSError, match="outbound seal"):
            s.connect(("10.0.0.9", 18080))
    finally:
        s.close()


# Break: conftest's account-pool seal (`SEALED_ENV`) misses a key / HOME is not swapped for a temp dir -- tests (and subprocesses they spawn) would read/write this machine's **real**
# `~/.<account>/.oauth-token`, codex state dir, the two legs' state files, or send real quota requests. Expected values are hand-written.
def test_account_state_env_is_sealed_into_temp_dirs_in_every_test():
    import pwd
    real_home = pwd.getpwuid(os.getuid()).pw_dir
    assert os.environ["HOME"] != real_home and os.path.isdir(os.environ["HOME"])
    for key in ("CODEX_AUTO_STATE_DIR", "ACCOUNT_USAGE_CACHE", "HARNESS_CLAUDE_AUTH_ALERT_STATE",
                "HARNESS_CLAUDE_API_LEG_STATE", "HARNESS_AGY_CLAUDE_LEG_STATE"):
        assert not os.environ[key].startswith(real_home + os.sep + "."), key
    assert os.environ["AGENTKIT_QUOTA_FAKE"].endswith("refuse-real-send.json")
    assert os.path.isfile(os.environ["AGENTKIT_QUOTA_FAKE"])
    for key, off in (("HARNESS_CLAUDE_LOGIN_FALLBACK", "off"), ("CLAUDE_API_FALLBACK", "0"), ("AGY_CLAUDE_LEG", "0"),
                     ("HARNESS_CODEX_AUTH_STORE", "off"), ("HARNESS_CLAUDE_TOKEN_STORE", "off")):
        assert os.environ[key] == off, key
    assert "AGENTKIT_HOST_ROOT" not in os.environ
    assert os.environ["ACCOUNT_FAILOVER"] == "0"
    for key in ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "CODEX_HOME", "ACCOUNT_ORDER",
                "MODEL_ACCOUNTS_CALIBRATION_DIR"):
        assert key not in os.environ, key
