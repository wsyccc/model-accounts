# -*- coding: utf-8 -*-
"""Paid API key registry / local "usable or not" state / failure classification (`src/model_accounts/apikeys.py`; spec `docs/design/legs.md` §6).
Fake keys are throwaway strings; no DB, no network. Expected values are hand-written. Each test states which production change turns it red (Break: ...).
"""
from __future__ import annotations

import json
import os
import sys

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(_REPO, "src"), os.path.join(_REPO, "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import fakehost  # noqa: E402
import ledgerkit  # noqa: E402
from model_accounts import apileg  # noqa: E402
from model_accounts import apikeys as K  # noqa: E402

NOW = 1_900_000_000.0
FAKE = "AIza" + "Xy9" * 12                 # throwaway fake key (shaped like a Google key, nobody's real key)


@pytest.fixture(autouse=True)
def _state(monkeypatch, tmp_path):
    monkeypatch.setenv(K.STATE_ENV, str(tmp_path / "keys.json"))
    K.forget()
    yield
    K.forget()


# Break: agy's key gets attached to the Claude family (decision V4: an AI Studio key can only run Gemini) / codex's key changes env key /
# Claude's key and apileg's row name diverge (two sources of truth).
def test_registry_matches_the_owner_decisions():
    assert [k.account for k in K.keys_of("claude")] == ["claude-api:claude"]
    assert [k.account for k in K.keys_of("codex")] == ["codex-api:codex_a"]
    assert [k.account for k in K.keys_of("agy")] == ["agy-api:gemini"]
    assert K.spec("claude-api:claude").row == apileg.KEY_ROW
    assert (K.spec("codex-api:codex_a").row, K.spec("codex-api:codex_a").env) == ("openai-api:codex_a",
                                                                                          "CODEX_API_KEY")
    assert (K.spec("agy-api:gemini").vendor, K.spec("agy-api:gemini").env) == ("google", "GEMINI_API_KEY")
    with pytest.raises(KeyError):
        K.spec("claude-api:nope")


# Break: out of credit / limit reached classified as some other failure (not marked unusable, hit again next time) / rejected key classified as out of credit (waits 6 hours instead of asking for a new key).
def test_classify_failure_per_vendor():
    assert K.classify_failure("codex-api:codex_a", "429 insufficient_quota: You exceeded your current quota") == \
        K.ST_ACCOUNT_LIMIT
    assert K.classify_failure("codex-api:codex_a", "401 invalid_api_key") == K.ST_KEY_INVALID
    assert K.classify_failure("agy-api:gemini", "HTTP 402 Payment Required") == K.ST_ACCOUNT_LIMIT
    assert K.classify_failure("agy-api:gemini", "429 RESOURCE_EXHAUSTED: Quota exceeded for requests per minute") == ""
    assert K.classify_failure("agy-api:gemini", "API key not valid. Please pass a valid API key.") == K.ST_KEY_INVALID
    assert K.classify_failure("claude-api:claude", "Your credit balance is too low") == K.ST_ACCOUNT_LIMIT
    assert K.classify_failure("codex-api:codex_a", "context length exceeded") == ""


# Break: account limit has no expiry (blocked forever) / without a given time it is not "retry after 6 hours" / bad key not recorded by sha (still blocked after replacing the key) / raw key persisted.
def test_mark_blocked_and_clear(tmp_path):
    row = K.mark("agy-api:gemini", K.ST_ACCOUNT_LIMIT, key_sha=K.sha8(FAKE), why="402 for key " + FAKE, now=NOW)
    assert row["limit_until"] == NOW + K.LIMIT_RECHECK_S
    raw = (tmp_path / "keys.json").read_text()
    assert FAKE not in raw
    st = K.load()
    assert "limit reached" in K.blocked("agy-api:gemini", now=NOW + 1, state=st)
    assert K.blocked("agy-api:gemini", now=NOW + K.LIMIT_RECHECK_S + 1, state=st) == ""
    assert K.clear_limit("agy-api:gemini", now=NOW + 2) is True
    assert K.blocked("agy-api:gemini", now=NOW + 3, state=K.load()) == ""
    K.mark("agy-api:gemini", K.ST_KEY_INVALID, key_sha=K.sha8(FAKE), why="API_KEY_INVALID", now=NOW + 4)
    st = K.load()
    assert "invalid" in K.blocked("agy-api:gemini", key_sha=K.sha8(FAKE), now=NOW + 5, state=st)
    assert K.blocked("agy-api:gemini", key_sha=K.sha8("another-key-" + "z" * 20), now=NOW + 5, state=st) == ""
    recs = ledgerkit.outbox_records()
    assert [(r["kind"], r.get("state"), r.get("scope") or r.get("scopes")) for r in recs] == [
        ("limit", K.ST_ACCOUNT_LIMIT, "all"), ("clear", None, ["all"]),
        ("limit", K.ST_KEY_INVALID, "key:" + K.sha8(FAKE))]
    assert FAKE not in json.dumps(recs)
    with pytest.raises(ValueError):
        K.mark("agy-api:gemini", K.ST_KEY_INVALID, key_sha=FAKE, why="x", now=NOW)      # passed the key itself instead of its sha


# Break: put does not reject short keys / keys with whitespace; the in-process cache still holds the old key after put.
def test_put_validates_and_forgets_the_cache(monkeypatch):
    fakehost.provide(monkeypatch, secret_fetch=lambda row: "old-key-" + "o" * 20)
    assert K.fetch("agy-api:gemini", now=NOW).startswith("old-key-")
    stored = {}
    fakehost.provide(monkeypatch, secret_put=lambda row, secret: stored.setdefault(row, secret) and {"rev": 1})
    with pytest.raises(ValueError):
        K.put("agy-api:gemini", "short")
    with pytest.raises(ValueError):
        K.put("agy-api:gemini", "a" * 30 + " b")
    meta = K.put("agy-api:gemini", FAKE)
    assert meta == {"account": "agy-api:gemini", "row": "gemini-api:agy", "sha8": K.sha8(FAKE), "rev": 1}
    fakehost.provide(monkeypatch, secret_fetch=lambda row: stored[row])
    assert K.fetch("agy-api:gemini", now=NOW + 1) == FAKE


# Break: with unreadable local state, mark / clear_limit overwrites it with a fresh one-account state (silently unblocking other blocked keys).
def test_mark_and_clear_refuse_to_overwrite_an_unreadable_state(tmp_path):
    (tmp_path / "keys.json").write_text("{half")
    with pytest.raises(K.StateUnreadable):
        K.mark("agy-api:gemini", K.ST_ACCOUNT_LIMIT, key_sha=K.sha8(FAKE), why="x", now=NOW)
    with pytest.raises(K.StateUnreadable):
        K.clear_limit("codex-api:codex_a", now=NOW)
    assert (tmp_path / "keys.json").read_text() == "{half"
    assert K.blocked("codex-api:codex_a", now=NOW, state=K.load()) != ""

