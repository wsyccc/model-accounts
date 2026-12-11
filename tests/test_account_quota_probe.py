# -*- coding: utf-8 -*-
"""Regression locks for the quota-header probe: session / weekly quota is now read from the `anthropic-ratelimit-unified-*` response headers of `POST /v1/messages`.

What it fixes: with an injected setup-token, `claude -p /usage` does not render the panel -> `session_pct` / `week_pct` always None ->
balancing degraded to "in order + rate limited or not" (an account with 1% left was still picked). Now one `max_tokens=1` request both judges rate limits and reads remaining quota.

Fixtures `tests/fixtures/quota_headers/*.json` = **response headers** in the shape recorded from two real accounts on rusty 2026-10-27 (never request headers / tokens).
Each case states "which change turns it red" in the first sentence of its docstring.

How to run (repo root): bin/harness-python -m pytest tests/test_account_quota_probe.py -q
"""
from __future__ import annotations

import json
import os
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_REPO, "src"))

import fakehost  # account-pool repo: fake host (in dev-harness this is `import accounts`, which injects the real host)
from model_accounts import apileg as AL  # noqa: E402
from model_accounts import balance as B  # noqa: E402
from model_accounts import failover as F  # noqa: E402
from model_accounts import quotahdr as Q  # noqa: E402

_FIX = os.path.join(_REPO, "tests", "fixtures", "quota_headers")
TOKEN = "sk-ant-oat01-" + "Q" * 60          # fake token: long enough, right shape, never goes on the network (see conftest + `_test_refusal`)


def _fixture(name):
    with open(os.path.join(_FIX, name), encoding="utf-8") as f:
        return json.load(f)


OK200 = _fixture("sample-claude-200-allowed_warning.json")
REJ429 = _fixture("sample-claude_all-429-rejected.json")


def _decide(fx, **kw):
    return Q.decide(http_status=fx["status"], headers=fx["headers"], session_max=kw.get("session_max", 95),
                    week_max=kw.get("week_max", 97))


# ── (1) recorded real response headers -> two axes + three states ──────────────
def test_recorded_200_headers_give_both_axes_and_count_as_usage_evidence():
    """Red: breaking header names / the usage conversion (0.27 -> 27) / making `evidence` ignore quota headers -- picking is back to "not a single number read"."""
    d = _decide(OK200)
    assert (d["session_pct"], d["week_pct"]) == (27, 86), d       # fixture raw values "0.27" / "0.86"
    assert d["usable"] is True and "allowed_warning" in d["reason"], d
    ev = F.evidence(d)
    assert ev["state"] == F.QUOTA_AVAILABLE and ev["basis"] == F.EV_USAGE, ev
    assert B.headroom(d["session_pct"], d["week_pct"]) == 14      # 100 - max(27, 86)


def test_recorded_429_rejected_is_exhausted_and_carries_the_reset_instant():
    """Red: 429 / `unified-status=rejected` not recognized as no quota, or `reset_at` not taken from the overall `-reset` (1793120400)."""
    d = _decide(REJ429)
    assert d["usable"] is False and d["week_pct"] == 100 and d["session_pct"] == 0, d
    assert d["reset_at"] == 1793120400.0, d
    assert F.quota_state(d) == F.QUOTA_EXHAUSTED, d
    assert "rejected" in d["reason"] and "7d" in d["reason"], d["reason"]


def test_rejected_status_on_http_200_is_still_exhausted():
    """Red: looking only at HTTP 429 and not `unified-status` (when the server lets this request through but has marked rejected, it would be misjudged as usable)."""
    h = dict(OK200["headers"], **{"anthropic-ratelimit-unified-status": "rejected",
                                  "anthropic-ratelimit-unified-5h-utilization": "0.5"})
    d = Q.decide(http_status=200, headers=h, session_max=95, week_max=97)
    assert d["usable"] is False and F.quota_state(d) == F.QUOTA_EXHAUSTED, d


def test_threshold_breach_uses_the_same_wording_as_the_panel_path():
    """Red: the threshold rule deleted / reworded (`failover` treats the `> 9` text as negative evidence; drifting wording would misjudge)."""
    h = dict(OK200["headers"], **{"anthropic-ratelimit-unified-5h-utilization": "0.96",
                                  "anthropic-ratelimit-unified-status": "allowed"})
    d = Q.decide(http_status=200, headers=h, session_max=95, week_max=97)
    assert d["usable"] is False and d["reason"] == "current session 96% > 95%", d
    assert d["reset_at"] == 1793102400.0, "over the threshold must also say when this axis resets"


# ── (2) unreadable != usable ────────────────────────────────────────────────
def test_http_200_without_quota_headers_is_unknown_not_available():
    """Red: treating "replied but reported no quota" as usable (exactly the "usable on zero evidence" this change eliminates)."""
    d = Q.decide(http_status=200, headers={"content-type": "application/json"}, session_max=95, week_max=97)
    assert d["quota_unknown"] is True and d["usable"] is False, d
    d["reply_probe"] = True                       # really sent, and the server replied -- still does not count as having quota
    assert F.quota_state(d) == F.QUOTA_UNKNOWN, d
    assert F.evidence(d)["basis"] == F.EV_NONE


def test_unknown_does_not_win_over_a_known_usable_account_but_beats_known_exhausted():
    """Red: `pick_most_headroom` lumps unreadable accounts together with confirmed-exhausted ones (comparing headroom), or lets them beat a confirmed-usable account."""
    unknown = dict(Q.decide(http_status=200, headers={}, session_max=95, week_max=97), account="a")
    usable = dict(_decide(OK200), account="b")
    exhausted = dict(_decide(REJ429), account="c")
    assert B.pick_most_headroom([unknown, usable])["account"] == "b"
    r = B.pick_most_headroom([exhausted, unknown])
    assert r["account"] == "a" and r["degraded"] is True and "unknown ≠ usable" in r["reason"], r


def test_failover_blind_tries_an_unknown_account_instead_of_switching_on_evidence():
    """Red: `quota_state` ignores `quota_unknown` -> an unreadable account is switched to as if it "has quota" (instead of a bounded blind try)."""
    st = {"account": "claude_all"}
    dec = dict(Q.decide(http_status=200, headers={}, session_max=95, week_max=97), reply_probe=True)
    orig = B.logged_in_accounts
    try:
        B.logged_in_accounts = lambda order, home=None, **kw: ["claude_all", "claude"]
        r = F.pick_failover(st, probe_fn=lambda a: dec, order=["claude_all", "claude"], home="/h", now=1000.0)
    finally:
        B.logged_in_accounts = orig
    assert r["account"] == "claude" and r["blind"] is True and r["label"] == F.LABEL_BLIND, r


def test_auth_network_and_upstream_failures_each_get_their_own_honest_state():
    """Red: 401 lands in "unreadable" (nobody re-mints the token), or unreachable / 5xx treated as no quota (needlessly not switching)."""
    a = Q.decide(http_status=401, headers={}, body='{"error":{"type":"authentication_error","message":"x"}}',
                 session_max=95, week_max=97)
    assert a["auth_failed"] is True and F.quota_state(a) == F.QUOTA_EXHAUSTED, a
    n = Q.decide(http_status=None, headers={}, error="URLError: timed out", session_max=95, week_max=97)
    assert F.quota_state(n) == F.QUOTA_UNKNOWN and "probe call failed" in n["reason"], n
    u = Q.decide(http_status=529, headers={}, body="overloaded", session_max=95, week_max=97)
    assert F.quota_state(u) == F.QUOTA_UNKNOWN, u


# ── (3) the request itself: same identity + never leak credentials + never on the network in tests ──
def test_request_uses_the_oauth_identity_and_returns_only_quota_headers():
    """Red: missing `anthropic-beta: oauth-2025-04-20` (the API rejects setup-tokens) / `[1m]` not stripped / request headers or token leak into the return value."""
    seen = {}

    def _t(url, headers, data, timeout):
        seen.update(url=url, headers=dict(headers), body=json.loads(data.decode("utf-8")))
        return 429, dict(REJ429["headers"], **{"request-id": "req_x", "set-cookie": "a=b"}), \
            '{"error":{"type":"rate_limit_error","message":"token %s leaked?"}}' % TOKEN

    r = Q.request(TOKEN, model="claude-opus-5-5[1m]", timeout=5, transport=_t, env={})
    assert seen["headers"]["Authorization"] == "Bearer " + TOKEN
    assert seen["headers"]["anthropic-beta"] == "oauth-2025-04-20"
    assert seen["body"]["model"] == "claude-opus-5-5" and seen["body"]["max_tokens"] == 1, seen["body"]
    assert seen["url"] == "https://api.anthropic.com/v1/messages"
    assert r["http_status"] == 429 and set(r["headers"]) == set(REJ429["headers"]), r["headers"]
    assert TOKEN not in json.dumps(r), "credential leaked into the return value (would end up in cache / logs)"


def test_transport_exception_with_token_in_message_is_scrubbed():
    """Red: the raw network exception text (may contain URL / headers) goes into `error` without redaction."""
    def _t(*a):
        raise OSError("boom Bearer %s" % TOKEN)
    r = Q.request(TOKEN, model="m", timeout=5, transport=_t, env={})
    assert r["http_status"] is None and TOKEN not in r["error"], r


def test_test_processes_and_their_children_never_send_for_real(monkeypatch):
    """Red: deleting `_test_refusal` -- a CLI subprocess started by a test would hit api.anthropic.com for real with the fixture token (real incident 2026-10-27, got 401)."""
    def _boom(*a, **k):
        raise AssertionError("a test really went on the network")
    monkeypatch.setattr(Q, "urllib_transport", _boom)
    r = Q.request(TOKEN, model="m", timeout=5, env={"PYTEST_CURRENT_TEST": "x"})
    assert r["http_status"] is None and Q.FAKE_ENV in r["error"], r


def test_the_session_seal_covers_children_that_only_carry_the_sealed_baseline(monkeypatch):
    """Red: deleting the conftest line that pins `AGENTKIT_QUOTA_FAKE` -- a subprocess that only gets the sealed baseline without `PYTEST_CURRENT_TEST`
    (that is how `test_pod_entry_failover._env` builds it) would hit api.anthropic.com for real with the fixture token (real incident 2026-10-27, got 401)."""
    import conftest as cf
    monkeypatch.setattr(Q, "urllib_transport", lambda *a: (_ for _ in ()).throw(AssertionError("went on the network for real")))
    env = {k: os.environ[k] for k in cf.SEALED_ENV if os.environ.get(k) is not None}
    assert "PYTEST_CURRENT_TEST" not in env
    r = Q.request(TOKEN, model="m", timeout=5, env=env)
    assert r["http_status"] is None and "test session seal" in r["error"], r


def test_fake_env_replays_per_token_fingerprint(tmp_path):
    """Red: the replay not keyed per account by token fingerprint (two accounts get the same headers) / the raw token used as key (credential appears in the fixture)."""
    from model_accounts import token as T
    other = "sk-ant-oat01-" + "Z" * 60
    p = tmp_path / "fake.json"
    p.write_text(json.dumps({T.fingerprint(TOKEN): {"status": 200, "headers": OK200["headers"]},
                             "*": {"status": 429, "headers": REJ429["headers"]}}), encoding="utf-8")
    env = {Q.FAKE_ENV: str(p), "PYTEST_CURRENT_TEST": "x"}
    assert Q.request(TOKEN, model="m", timeout=5, env=env)["http_status"] == 200
    assert Q.request(other, model="m", timeout=5, env=env)["http_status"] == 429
    assert TOKEN not in p.read_text(encoding="utf-8")


# ── (4) wiring: accounts with a token use quota headers; the cache stores only quota headers ──
def _home(tmp_path, accounts=("claude_all", "claude")):
    home = tmp_path / "home"
    for i, a in enumerate(accounts):
        (home / ("." + a)).mkdir(parents=True)
        (home / ("." + a) / ".oauth-token").write_text("sk-ant-oat01-%s%s\n" % (a, "K" * 50), encoding="utf-8")
    return str(home)


def test_probe_account_reads_headers_and_never_spawns_claude_for_token_accounts(monkeypatch, tmp_path):
    """Red: accounts with a token routed back to `claude -p /usage` (the structurally blind old path), or the reset time not carried out."""
    home = _home(tmp_path)
    monkeypatch.setattr(B, "_run_claude", lambda *a, **k: (_ for _ in ()).throw(AssertionError("started claude -p")))
    calls = []

    def _qr(account, token, **kw):
        calls.append((account, kw.get("model")))
        assert token.startswith("sk-" "ant-oat01-claude_all")
        return {"http_status": 429, "headers": REJ429["headers"], "body": "", "error": ""}
    monkeypatch.setattr(B, "_quota_request", _qr)
    v = B.probe_account("claude_all", reply_probe=True, session_max=95, week_max=97, model="high[1m]",
                        timeout=5, home=home, usage_cache=None, ttl=0, now=0)
    assert calls == [("claude_all", "high[1m]")], calls
    assert v["reply_probe"] is True and v["cached"] is False and v["reset_at"] == 1793120400.0, v
    assert F.quota_state(v) == F.QUOTA_EXHAUSTED


def test_balance_caches_quota_headers_and_reply_probe_bypasses_the_cache(monkeypatch, tmp_path):
    """Red: cache not written / not read (cc-launch probes fresh every time) / `reply_probe=True` served from cache (switching on stale data) / token appears in the cache."""
    home = _home(tmp_path)
    cpath = tmp_path / "cache.json"
    monkeypatch.setenv("ACCOUNT_USAGE_CACHE", str(cpath))
    calls = []

    def _qr(account, token, **kw):
        calls.append(account)
        fx = OK200 if account == "claude" else REJ429
        return {"http_status": fx["status"], "headers": fx["headers"], "body": "", "error": ""}
    monkeypatch.setattr(B, "_quota_request", _qr)
    kw = dict(order=["claude_all", "claude"], home=home, session_max=95, week_max=97, model="high[1m]",
              timeout=5, ttl=90, now=5000.0)
    r1 = B.balance(reply_probe=False, **kw)
    # 14 = 100 − 86; claude has a weekly reserve line of 90 registered (decided 2026-12-05) -> headroom for automated tasks is measured to the line = 90 − 86 = 4
    assert r1["account"] == "claude" and r1["headroom"] == 4, r1
    assert sorted(calls) == ["claude", "claude_all"]
    blob = cpath.read_text(encoding="utf-8")
    assert "sk-ant" not in blob and "unified" in blob, blob
    calls.clear()
    r2 = B.balance(reply_probe=False, **dict(kw, now=5060.0))      # within TTL: no new request
    assert calls == [] and r2["account"] == "claude", (calls, r2)
    B.balance(reply_probe=True, **dict(kw, now=5061.0))           # switching / pick-account: must probe fresh
    assert sorted(calls) == ["claude", "claude_all"], calls


def test_unknown_results_are_not_cached(monkeypatch, tmp_path):
    """Red: writing "unreadable" into the cache -- for 90 seconds every reader gets the same "unreadable", while the next request might have read it."""
    home = _home(tmp_path)
    cpath = tmp_path / "cache.json"
    monkeypatch.setenv("ACCOUNT_USAGE_CACHE", str(cpath))
    monkeypatch.setattr(B, "_quota_request",
                        lambda a, t, **k: {"http_status": 200, "headers": {}, "body": "", "error": ""})
    B.balance(reply_probe=False, order=["claude_all", "claude"], home=home, session_max=95, week_max=97,
              model="high[1m]", timeout=5, ttl=90, now=1.0)
    assert not cpath.exists() or json.loads(cpath.read_text(encoding="utf-8")) == {}


# ── (5) exhausted until when: the third-tier API leg uses the time from the quota headers ──
def test_api_leg_marks_exhaustion_until_the_header_reset_not_the_banner():
    """Red: `apileg` only extracts the reset time from banner text -- the quota-header probe has no banner, so "exhausted until when" becomes "unreadable"."""
    ra = 1793120400.0
    assert AL._probe_reset({"reset_at": ra, "reply": ""}, now=ra - 3600) == ra
    assert AL._probe_reset({"reset_at": ra - 7200, "reply": ""}, now=ra - 3600) is None, "a time in the past does not count"


def test_pick_failover_hands_the_reset_instant_to_the_api_leg():
    """Red: `pick_failover` drops `reset_at` when recording `probed` (the third tier cannot get the time from the quota headers)."""
    st = {"account": "claude_all"}
    dec = dict(_decide(REJ429), reply_probe=True)
    orig = B.logged_in_accounts
    try:
        B.logged_in_accounts = lambda order, home=None, **kw: ["claude_all", "claude"]
        r = F.pick_failover(st, probe_fn=lambda a: dec, order=["claude_all", "claude"], home="/h", now=1000.0)
    finally:
        B.logged_in_accounts = orig
    assert r["account"] is None and r["probed"]["claude"]["reset_at"] == 1793120400.0, r


# ── (6) the read-only status report understands the new cache format ──────────
def test_status_report_shows_cached_quota_headers_as_cache_not_as_now():
    """Red: `account-failover status` does not read the new cache format (all numbers become "unknown") or labels cached numbers as "probed just now"."""
    from model_accounts import status as S
    r = S.account_row(account="claude", logged_in=True, has_token=True, usage_age_s=40,
                      cached_unified=OK200["headers"])
    assert (r["session"], r["week_all"]) == ("27% used", "86% used"), r
    assert r["source"] == S.SRC_CACHE and r["age"] == "40 s ago", r
