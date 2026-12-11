# -*- coding: utf-8 -*-
"""Regression locks for failover tier 3: both subscription accounts judged exhausted → use the claude account's Anthropic API key.

Manual: dev-harness repo docs/design/account-failover.md §5.8 (in this repo docs/design/legs.md); spec in src/model_accounts/apileg.py.
The `Break:` on each test = which production change turns it red. Expected values are always hand-written (key / token literals, hand-computed token totals); never read from the module under test.
Pool repo (moved 2026-11-30): key fetching / the notification sink are host slots (`fakehost`); the half testing how dev-harness wires this tier (`podspawn` spawn env,
watcher pausing, `bin/account-failover pod-retry` / `bin/claude-api-leg` CLI, SessionEnd hook, DM audit `dmledger` / `dmaudit`) stays in dev-harness.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(REPO, "src")
for _p in (LIB,):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import fakehost  # noqa: E402 —— pool repo: fake host (in dev-harness this is `import accounts`, which injects the real host)
from model_accounts import apileg as AL  # noqa: E402
from model_accounts import balance as B  # noqa: E402
from model_accounts import failover as F  # noqa: E402

KEY = "sk-" "ant-api03-testkey-0123456789abcdefghijklmnopqrstuvwxyz-AAAA"
BANNER = "You've hit your session limit · resets 5pm (America/Los_Angeles)"
TOKENS = {"claude": "tok-claude-0001", "claude_all": "tok-claude-all-0002"}


@pytest.fixture()
def world(monkeypatch, tmp_path):
    """Two subscription accounts (both with a setup-token), switch on, state file / DMs / alerts / key fetching all wired to local stubs."""
    home = tmp_path / "home"
    for acct, tok in TOKENS.items():
        d = home / (".%s" % acct)
        d.mkdir(parents=True)
        (d / ".oauth-token").write_text(tok + "\n")
    monkeypatch.setenv("ACCOUNT_FAILOVER", "1")
    monkeypatch.setenv("CLAUDE_API_FALLBACK", "1")
    monkeypatch.setenv(AL.ENV_STATE, str(tmp_path / "api-leg.json"))
    monkeypatch.setattr(B, "logged_in_accounts", lambda order, home=None: ["claude_all", "claude"])
    monkeypatch.setattr(B, "env_order", lambda: ["claude_all", "claude"])
    w = {"home": str(home), "state": str(tmp_path / "api-leg.json"), "dms": [], "alerts": [], "key": KEY,
         "fetches": 0, "notifier": fakehost.FakeNotifier()}

    def _fetch(name):
        w["fetches"] += 1
        assert name == "anthropic-api:claude"
        return w["key"]
    fakehost.provide(monkeypatch, secret_fetch=_fetch, notifier=w["notifier"])
    monkeypatch.setattr(AL, "_deliver", lambda title, md, send=None: (w["dms"].append((title, md)), True)[1])
    monkeypatch.setattr(AL, "_alert", lambda kind, title, md, notify=None: (w["alerts"].append((kind, title, md)),
                                                                             True)[1])
    AL.forget_key()
    yield w
    AL.forget_key()


# Reset day = "the day after tomorrow": a hard-coded date (originally Oct 27) becomes a past time once that day passes, reset_from_text returns None ⇒ false red
_WEEKLY_RESET_DAY = time.strftime("%b %d", time.localtime(time.time() + 2 * 86400)).replace(" 0", " ")


def _exhausted(reply="You've hit your weekly limit · resets %s at 6am (America/Los_Angeles)" % _WEEKLY_RESET_DAY):
    return {"ok": False, "usable": False, "reason": "rate-limit message hit", "reply_probe": True, "reply_tail": reply}


def _available():
    return {"usable": True, "reason": "usage unknown", "reply_probe": True}


# Break: `failover_once` no longer asks tier 3 after "switching is impossible" (the after_no_switch block removed) → with both accounts exhausted it just waits.
def test_both_subscriptions_exhausted_switches_to_the_api_key_without_moving_the_session(world):
    st = {"account": "claude_all", "session_id": "sid-9", "config_dir": world["home"] + "/.claude_all"}
    d = F.failover_once(st, BANNER, probe_fn=lambda a: _exhausted(), home=world["home"])
    assert d["switched"] is True and d["state"] == "api"
    assert d["env"]["ANTHROPIC_API_KEY"] == KEY
    assert d["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == ""          # empty = delete the key (left in place the key would override OAuth anyway, but do not leave it)
    assert st["account"] == "claude_all" and st["session_id"] == "sid-9", "the API leg does not switch account or move the session"
    env = F.apply_env({"CLAUDE_CODE_OAUTH_TOKEN": TOKENS["claude_all"], "PATH": "/bin"}, d["env"])
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env and env["ANTHROPIC_API_KEY"] == KEY
    rows = _enter_rows(world)
    assert world["dms"] == [] and len(rows) == 1 and "API key" in rows[0]["text"]
    assert KEY not in rows[0]["text"], "the raw key must not appear in the digest"


# (2026-11-19 incident): the watcher first classified it as rate_limit and quoted this line verbatim, yet the next line
# tier 3 said "not a subscription quota exhaustion this time (no `You've hit your … limit` pattern)" — the narrow banner spec `\w+` did not recognize `5-hour`.
# Break: `ratelimit.RATE_LIMIT_BANNER_RE` reverts to `your\s+\w+\s+limit` (real banners with a hyphen / no word in between are missed again).
@pytest.mark.parametrize("banner", [
    "You've hit your 5-hour limit · resets 7:20am (America/Los_Angeles)",
    "You've hit your limit · resets 6am",
    "You’ve hit your session limit · resets 4pm (America/Los_Angeles)",
])
def test_real_subscription_banner_variants_reach_the_api_leg(world, banner):
    assert AL.is_subscription_limit(banner) is True
    st = {"account": "claude_all"}
    d = F.failover_once(st, banner, probe_fn=lambda a: _exhausted(), home=world["home"])
    assert d["state"] == "api", (banner, d)


# Break: spec widened to "any sentence containing limit" (agent prose / code symbol names taken as subscription exhaustion).
@pytest.mark.parametrize("prose", [
    "we hit your rate limiter config in the PR",
    "you've hit your head on the limit of reason",
])
def test_prose_that_mentions_limit_is_not_a_subscription_banner(prose):
    assert AL.is_subscription_limit(prose) is False


# Break: tier 3 jumps ahead of switching between subscriptions (or uses the API while another account still has quota).
def test_another_subscription_with_room_is_always_preferred(world):
    st = {"account": "claude_all"}
    d = F.failover_once(st, BANNER, probe_fn=lambda a: _available(), home=world["home"])
    assert d["state"] == "switched" and d["account"] == "claude"
    assert d["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == TOKENS["claude"]
    assert d["env"]["ANTHROPIC_API_KEY"] == "", "switching to a subscription account must delete the previous period's API key (it overrides OAuth)"
    assert world["dms"] == [] and world["fetches"] == 0


# Break: `is_subscription_limit` widened to any 429 / auth failure (the API's own 429 taken as subscription exhaustion → spinning in place).
def test_api_rate_limit_or_auth_failure_never_engages_the_api_leg(world):
    for out in ("API Error: 429 {\"type\":\"rate_limit_error\"}", "Invalid API key · Fix external API key"):
        st = {"account": "claude_all"}
        r = {"probed": {"claude": {"state": "exhausted", "reply": ""}}}
        nx = F.after_no_switch(st, r, out, probe_fn=lambda a: _exhausted(), home=world["home"])
        assert nx["kind"] == "wait", (out, nx)
    assert world["fetches"] == 0


# Break: silent when the key cannot be fetched (no alert), or returns the API env anyway.
def test_key_missing_alerts_owner_and_falls_back_to_waiting(world):
    world["key"] = ""
    st = {"account": "claude_all"}
    d = F.failover_once(st, BANNER, probe_fn=lambda a: _exhausted(), home=world["home"])
    assert d["switched"] is False and d["env"] is None
    assert [a[0] for a in world["alerts"]] == ["key-missing"]
    assert "put-key" in world["alerts"][0][2]


def _enter_rows(world):
    return [r for r in world["notifier"].digests if r.get("event") == AL.ENTER_DIGEST_EVENT]


# (DM audit 2026-12-05): switching to the API key automatically is successful self-healing, only the billing state changed, no human decision → daily digest only.
# Break: `_activate` reverts to "DM on entering the API" ⇒ an extra 🔑 in dms → red; not in the digest / wrong level name / wrong source → red;
# `claim_dm("enter")` always lets it through (digest spammed within one exhaustion period) → red.
def test_entering_the_api_leg_is_one_digest_line_per_exhaustion_period_not_a_dm(world):
    for _ in range(3):
        st = {"account": "claude_all"}
        assert F.failover_once(st, BANNER, probe_fn=lambda a: _exhausted(), home=world["home"])["state"] == "api"
    assert world["dms"] == []
    rows = _enter_rows(world)
    assert [(r["event"], r["source"]) for r in rows] == [("account_switched", "claude-api")]
    assert "switched to" in rows[0]["text"] and "sha256" in rows[0]["text"] and KEY not in rows[0]["text"]
    # An exhaustion period can outlast DM_GAP_S (weekly quota): gap elapsed but the period not over → still not recorded again
    AL.update(lambda s: s["dm"].update(enter_at=time.time() - 3 * 24 * 3600), path=world["state"])
    st = {"account": "claude_all"}
    assert F.failover_once(st, BANNER, probe_fn=lambda a: _exhausted(), home=world["home"])["state"] == "api"
    assert len(_enter_rows(world)) == 1 and world["dms"] == []


# Break: silent when the digest cannot be written (rule 8: must fall back to a DM) / fallback DM not throttled (spam within a period) / slot swallowed when the DM also fails (permanent silence).
def test_entering_falls_back_to_one_dm_when_the_digest_fails(world, monkeypatch):
    monkeypatch.setattr(AL, "_record_enter_digest", lambda text, digest=None: False)
    ok = [False]
    monkeypatch.setattr(AL, "_deliver", lambda title, md, send=None: (world["dms"].append((title, md)), ok[0])[1])
    st = {"account": "claude_all"}
    assert F.failover_once(st, BANNER, probe_fn=lambda a: _exhausted(), home=world["home"])["state"] == "api"
    assert len(world["dms"]) == 1                   # attempted, not delivered
    ok[0] = True
    for _ in range(2):
        st = {"account": "claude_all"}
        assert F.failover_once(st, BANNER, probe_fn=lambda a: _exhausted(), home=world["home"])["state"] == "api"
    assert [t for t, _ in world["dms"]] == ["🔑 Both claude subscription accounts exhausted → switched to API key"] * 2


# Break: this repo grows its own spend limit again (by design the spend limit is configured on the Anthropic side; not our concern).
def test_there_is_no_harness_side_spend_cap(world, monkeypatch):
    monkeypatch.setenv("CLAUDE_API_DAILY_CAP_USD", "0")
    for _ in range(2):
        st = {"account": "claude_all"}
        assert F.failover_once(st, BANNER, probe_fn=lambda a: _exhausted(), home=world["home"])["state"] == "api"
    assert not any(k.startswith("cap") for k, _t, _m in world["alerts"])


# ── Anthropic account-side limits (added later) ──────────────────────────────────────
#: Hand-written corpus: the first two = verbatim text from the local claude 2.1.306 binary (raw API text / CLI display), the third = the binary's bundled billing_error sample,
#: the fourth = the public error text of the console spend limit.
LIMIT_TEXTS = [
    "API Error: 400 {\"type\":\"error\",\"error\":{\"type\":\"invalid_request_error\",\"message\":\"Your credit balance is too low "
    "to access the Anthropic API. Please go to Plans & Billing to upgrade or purchase credits.\"}}",
    "Credit balance is too low",
    "{\"type\":\"error\",\"error\":{\"type\":\"billing_error\",\"message\":\"spend limit reached (daily; resets 2026-08-08 "
    "00:00 UTC)\"}}",
    "You have reached your specified API usage limits. You will regain access on 2026-11-01 at 00:00 UTC.",
]
NOT_LIMIT = [
    "API Error: 429 {\"type\":\"error\",\"error\":{\"type\":\"rate_limit_error\"}}",
    "API Error: 400 prompt is too long: 1201422 tokens > 1000000 maximum",
    BANNER,
    "Invalid API key · Fix external API key",
    "API Error: 529 Overloaded",
]


# Break: the marker list loses a real message / widened to a bare 400 or the API's own 429.
@pytest.mark.parametrize("text", LIMIT_TEXTS)
def test_account_limit_texts_are_recognized(text):
    assert AL.is_api_account_limit(text) is True


@pytest.mark.parametrize("text", NOT_LIMIT)
def test_other_failures_are_not_account_limits(text):
    assert AL.is_api_account_limit(text) is False


# Break: the structured 402 (official billing_error) signal not recognized / recovery date extracted wrong. Expected value hand-computed: 2026-11-01T00:00Z = 1793491200.
def test_status_402_and_regain_date():
    assert AL.is_api_account_limit("", status=402) is True and AL.is_api_account_limit("", status=400) is False
    assert AL.limit_until(LIMIT_TEXTS[3]) == 1793491200.0
    assert AL.limit_until(LIMIT_TEXTS[0]) is None


def _api_env():
    return {AL.MARK_ENV: "api-ep", AL.KEYSHA_ENV: AL.sha8(KEY), AL.SITE_ENV: "t", AL.SINCE_ENV: "1",
            "ACCOUNT_FAILOVER": "1", "CLAUDE_API_FALLBACK": "1", "PATH": "/x"}


# Break: retrying the API after hitting the account limit / one DM per hit / not recorded (next spawn injects the key again).
def test_account_limit_stops_the_api_leg_and_tells_owner_once(world):
    _mark_both(world["state"], recheck_in=600)
    for _ in range(3):
        d = F.failover_once({"account": "claude_all"}, LIMIT_TEXTS[0], env=_api_env(), home=world["home"],
                            probe_fn=lambda a: _exhausted())
        assert d["switched"] is False and d["env"] is None
    assert [k for k, _t, _m in world["alerts"] if k.startswith("api-limit")] and \
        len([k for k, _t, _m in world["alerts"] if k.startswith("api-limit")]) == 1
    assert "API limit reached" in world["alerts"][-1][1]
    assert AL.overlay({"PATH": "/x"}, where="w", path=world["state"]) is None, "limit recorded → no more key injection"


# Break: never retrying the API even after the recheck time (or the recheck time not taken from the date in the error).
def test_account_limit_retries_once_after_its_time_and_a_good_session_clears_it(world, tmp_path):
    _mark_both(world["state"], recheck_in=600)
    AL.mark_api_limit(LIMIT_TEXTS[1], key_sha=AL.sha8(KEY), path=world["state"])
    assert AL.overlay({"PATH": "/x"}, where="w", path=world["state"]) is None
    AL.update(lambda s: s["api_limit"].update(retry_at=time.time() - 1), path=world["state"])
    assert AL.overlay({"PATH": "/x"}, where="w", path=world["state"])["ANTHROPIC_API_KEY"] == KEY
    # Hit again: same period, no more DMs; a successful API session → cleared
    AL.mark_api_limit(LIMIT_TEXTS[1], key_sha=AL.sha8(KEY), path=world["state"])
    assert len([k for k, _t, _m in world["alerts"] if k.startswith("api-limit")]) == 1
    since = time.time() - 60
    path = _transcript(tmp_path, since)
    lines = [ln for ln in open(path).read().splitlines() if "isApiErrorMessage" not in ln]
    open(path, "w").write("\n".join(lines) + "\n")
    env = dict(_api_env(), **{AL.SINCE_ENV: str(int(since))})
    AL.record_session_end({"session_id": "sid-1", "transcript_path": path}, env=env, writer=lambda d, u: None,
                          path=world["state"])
    assert "api_limit" not in AL.read(world["state"])


# Break: SessionEnd fails to recognize the account limit in the transcript (402 / billing_error synthetic record).
def test_session_end_marks_an_account_limit_from_the_transcript(world, tmp_path):
    p = tmp_path / "t.jsonl"
    p.write_text(json.dumps({"type": "assistant", "timestamp": "2099-01-01T00:00:00.000Z", "isApiErrorMessage": True,
                             "apiErrorStatus": 402, "error": "billing_error",
                             "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "Credit balance is too low"}]}})
                 + "\n")
    doc = AL.record_session_end({"session_id": "s9", "transcript_path": str(p)}, env=_api_env(),
                                writer=lambda d, u: None, path=world["state"])
    assert doc["api_error_status"] == 402
    assert AL.read(world["state"])["api_limit"]["key_sha"] == AL.sha8(KEY)
    assert [k for k, _t, _m in world["alerts"] if k.startswith("api-limit")]


# Break: dispatch supervision classifies the account limit as FATAL (dispatch marked blocked) or TRANSIENT (short wait then retry = hammering).
def test_dispatch_transcript_state_calls_an_account_limit_limited():
    from model_accounts import sessionstate as SS
    rec = {"type": "assistant", "timestamp": "2026-10-23T00:00:00.000Z", "isApiErrorMessage": True,
           "apiErrorStatus": 400, "error": "invalid_request",
           "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "Credit balance is too low"}]}}
    assert SS.classify_record(rec).state == SS.LIMITED


def _mark_both(path, *, recheck_in):
    now = time.time()

    def _f(s):
        for a in ("claude", "claude_all"):
            AL.mark(s, a, now=now, reset_at=None, why="test")
            s["marks"][a]["recheck_at"] = now + recheck_in
    AL.update(_f, path=path)


def _back_to_subscription(world):
    """Entered the API once (DMed "enter") → at recheck time the claude account answers → one overlay pass (switch back to subscription)."""
    _mark_both(world["state"], recheck_in=-1)
    assert AL.overlay({"PATH": "/x"}, where="w", probe_fn=lambda a: _exhausted(""), path=world["state"]) is not None
    AL.update(lambda s: [s["marks"][a].update(recheck_at=time.time() - 1) for a in s["marks"]] and None,
              path=world["state"])
    AL.update(lambda s: s.setdefault("probe", {}).clear(), path=world["state"])
    return AL.overlay({"PATH": "/x"}, where="w", path=world["state"],
                      probe_fn=lambda a: _available() if a == "claude" else _exhausted(""))


# (2026-11-24 server 23:30Z "✅ claude subscription quota recovered → switched back to subscription"): switching back is successful self-healing, daily digest only.
# Break: `recheck` reverts to "DM on switching back" ⇒ an extra ✅ in dms → red; not in the digest → nobody can see the API period ended → red.
def test_switching_back_is_a_digest_line_not_a_dm(world):
    assert _back_to_subscription(world) is None
    assert world["dms"] == []
    rows = [r for r in world["notifier"].digests if r.get("source") == "claude-api"]
    assert [r["event"] for r in rows] == ["account_switched", "fault_recovered"]
    assert "switched back to subscription" in rows[1]["text"] and "claude" in rows[1]["text"]


# Break: silent when the digest cannot be written (rule 8: must fall back) / DMs "exit" even though "enter" was never **DMed**.
def test_switching_back_falls_back_to_a_dm_only_when_the_digest_fails_and_enter_was_dmed(world, monkeypatch):
    monkeypatch.setattr(AL, "_record_exit_digest", lambda text, digest=None: False)
    # "enter" went into the digest (no DM) → "exit" digest fails → still no DM (the digest showed the enter; do not DM a lone "exit")
    assert _back_to_subscription(world) is None
    assert world["dms"] == []
    # "enter" also failed and fell back to a DM → "exit" falls back to a DM when the digest fails
    monkeypatch.setattr(AL, "_record_enter_digest", lambda text, digest=None: False)
    AL.update(lambda s: s.update(episode=None) or s["dm"].clear(), path=world["state"])
    assert _back_to_subscription(world) is None
    assert [t[:1] for t, _ in world["dms"]] == ["🔑", "✅"]
    # this period's "enter" was never DMed (swallowed by DM_GAP_S) → digest also fails → still no "exit" DM
    world["dms"].clear()
    AL.update(lambda s: s.update(episode=None) or s["dm"].clear(), path=world["state"])
    AL.update(lambda s: s["dm"].update(enter_dm_at=time.time()), path=world["state"])
    assert _back_to_subscription(world) is None
    assert world["dms"] == []


# (2026-11-24 server): 22:58Z enter → 23:30Z exit → 03:35Z enter again; 297 minutes later the same "switched to API key" DM arrived again.
# Break: DM_GAP_S reverts to 2h → the second period DMs again → red.
def test_reentering_the_api_leg_hours_later_is_not_a_second_dm(world, monkeypatch, tmp_path):
    monkeypatch.setenv("NOTIFY_DIGEST_LEDGER", str(tmp_path / "digest.jsonl"))
    monkeypatch.setattr(AL, "_record_enter_digest", lambda text, digest=None: False)   # only the DM fallback path is governed by DM_GAP_S
    assert _back_to_subscription(world) is None
    # the previous "enter" DM belongs to an **earlier period** (the real 22:58Z one; period ids are second-resolution timestamps, so a new period opened in the same second collides with the same id —
    # without this entry the second period is rejected by claim_dm as "the same period" and this lock no longer tests DM_GAP_S: brain-mutate measured expect-miss)
    AL.update(lambda s: s["dm"].update(enter_dm_at=time.time() - 297 * 60, enter_dm_episode="api-20261124T225844Z",
                                       enter_episode="api-20261124T225844Z"), path=world["state"])
    st = {"account": "claude_all"}
    assert F.failover_once(st, BANNER, probe_fn=lambda a: _exhausted(), home=world["home"])["state"] == "api"
    assert len(world["dms"]) == 1, [t for t, _ in world["dms"]]


# Break: recheck probe not run / mark not cleared when it answers (API leg sticks).
def test_recheck_probe_that_answers_switches_back(world):
    _mark_both(world["state"], recheck_in=-1)
    # entered the API once (DMed "enter"), then reach the recheck time
    assert AL.overlay({"PATH": "/x"}, where="w", probe_fn=lambda a: _exhausted(""), path=world["state"]) is not None
    AL.update(lambda s: [s["marks"][a].update(recheck_at=time.time() - 1) for a in s["marks"]] and None,
              path=world["state"])
    AL.update(lambda s: s.setdefault("probe", {}).clear(), path=world["state"])
    calls = []
    ov = AL.overlay({"PATH": "/x"}, where="w", path=world["state"],
                    probe_fn=lambda a: (calls.append(a), _available() if a == "claude" else _exhausted(""))[1])
    assert ov is None, "an account recovered → use the subscription this time"
    assert "claude" in calls
    st = AL.read(world["state"])
    assert "claude" not in st["marks"]
    assert st["episode"]["ended_at"] and st["episode"]["recovered"] == "claude"


# Break: recheck probe says still exhausted but the reset time is lost / it is taken as recovered.
def test_recheck_probe_still_limited_keeps_the_api_leg(world):
    _mark_both(world["state"], recheck_in=-1)
    ov = AL.overlay({"PATH": "/x"}, where="w", path=world["state"], probe_fn=lambda a: _exhausted())
    assert ov is not None and ov["ANTHROPIC_API_KEY"] == KEY
    m = AL.read(world["state"])["marks"]
    assert m["claude"]["reset_at"] is not None and m["claude"]["recheck_at"] > time.time()


# Break: the account probe inherits `ANTHROPIC_API_KEY` (it probes the API, not the subscription → "has the subscription recovered" always answers yes).
def test_account_probe_env_never_carries_the_api_key(world):
    env = B.probe_env("claude", base={"PATH": "/x", "ANTHROPIC_API_KEY": "sk-x", "HARNESS_CLAUDE_API_LEG": "e"},
                      home=world["home"])
    assert "ANTHROPIC_API_KEY" not in env and "HARNESS_CLAUDE_API_LEG" not in env
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == TOKENS["claude"]


def _transcript(tmp_path, since):
    old = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(since - 3600))
    new = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(since + 5))

    def a(ts, model, i, o, cr, cc, rid):
        return json.dumps({"type": "assistant", "timestamp": ts, "requestId": rid,
                           "message": {"model": model, "usage": {"input_tokens": i, "output_tokens": o,
                                                                 "cache_read_input_tokens": cr,
                                                                 "cache_creation_input_tokens": cc}}})
    lines = [a(old, "claude-opus-5-5", 1000, 1000, 1000, 1000, "r0"),         # before the spawn (the subscription part) does not count
             a(new, "claude-opus-5-5", 10, 200, 3000, 400, "r1"),
             a(new, "claude-opus-5-5", 10, 200, 3000, 400, "r1"),             # second content block of the same request, not double-counted
             a(new, "claude-haiku-5-5", 5, 7, 0, 0, "r2"),
             json.dumps({"type": "assistant", "timestamp": new, "isApiErrorMessage": True, "apiErrorStatus": 401,
                         "message": {"model": "<synthetic>", "usage": {"input_tokens": 0}}})]
    p = tmp_path / "proj" / "sid-1.jsonl"
    p.parent.mkdir(parents=True)
    p.write_text("\n".join(lines) + "\n")
    sub = tmp_path / "proj" / "sid-1" / "subagents"
    sub.mkdir(parents=True)
    (sub / "agent-a.jsonl").write_text(a(new, "claude-sonnet-5-5", 1, 2, 3, 4, "r3") + "\n")
    return str(p)


# Break: SessionEnd accounting counts tokens from before the spawn / duplicate content blocks, misses subagents, or a 401 does not mark the key bad.
def test_session_end_records_tokens_of_this_run_and_marks_a_401_key_bad(world, tmp_path):
    since = time.time() - 60
    path = _transcript(tmp_path, since)
    rows = []
    env = {AL.MARK_ENV: "api-ep1", AL.SINCE_ENV: str(int(since)), AL.SITE_ENV: "pod-watcher p3",
           AL.KEYSHA_ENV: "abcd1234"}
    doc = AL.record_session_end({"session_id": "sid-1", "transcript_path": path, "cwd": "/w", "reason": "other"},
                                env=env, writer=lambda d, u: rows.append((u, d)), path=world["state"])
    assert doc["tokens"] == {"input": 16, "output": 209, "cache_read": 3003, "cache_creation": 404}
    assert set(doc["models"]) == {"claude-opus-5-5", "claude-haiku-5-5", "claude-sonnet-5-5"}
    assert doc["site"] == "pod-watcher p3" and doc["episode"] == "api-ep1" and doc["api_error_status"] == 401
    assert rows and rows[0][0].startswith("session-sid-1-")
    assert AL.read(world["state"])["key"]["bad_sha"] == "abcd1234"
    assert world["alerts"] and world["alerts"][-1][0] == "key-bad-abcd1234"


# Break: subscription sessions (no marker keys) also recorded as API calls.
def test_session_end_ignores_subscription_sessions(tmp_path):
    rows = []
    assert AL.record_session_end({"session_id": "s", "transcript_path": ""}, env={"PATH": "/x"},
                                 writer=lambda d, u: rows.append(d)) is None
    assert rows == []


# Break: a key judged bad is injected into the child process anyway.
def test_a_key_judged_bad_is_not_used_until_it_changes(world):
    _mark_both(world["state"], recheck_in=600)
    AL.update(lambda s: s.setdefault("key", {}).update(bad_sha=AL.sha8(KEY)), path=world["state"])
    assert AL.overlay({"PATH": "/x"}, where="w", path=world["state"]) is None
    world["key"] = KEY + "-rotated"
    AL.forget_key()
    assert AL.overlay({"PATH": "/x"}, where="w", path=world["state"])["ANTHROPIC_API_KEY"] == KEY + "-rotated"




# Break (dev-review v0.6.1 #14): in pre-upgrade state files `enter_*` is a really-DMed "enter" — if the upgrade ignores it: when this period's digest fails
# "exit" does not fall back to a DM and `DM_GAP_S` ignores that DM.
def test_pre_upgrade_enter_dm_state_still_counts_as_a_dm():
    st = {"dm": {"enter_episode": "api-1", "enter_at": 1000.0}}
    assert AL.claim_dm(st, "enter_dm", 1000.0 + 60, "api-2") is False          # throttle honours the pre-upgrade DM
    assert AL.claim_dm(st, "exit", 1000.0 + 120, "api-1") is True               # "enter" was DMed → "exit" may fall back to a DM
    fresh = {"dm": {}}
    assert AL.claim_dm(fresh, "enter", 5.0, "api-9") is True and fresh["dm"].get("enter_dm_episode") is None


# Break (#13): the digest fails and then writing state (claiming the DM fallback slot) blows up → the "enter" slot stays claimed = this period is never announced again.
def test_state_write_failure_during_the_dm_fallback_releases_the_claim(world, monkeypatch):
    monkeypatch.setattr(AL, "_record_enter_digest", lambda text, digest=None: False)
    real = AL.update
    calls = {"n": 0}

    def flaky(fn, path=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("disk full")
        return real(fn, path=path)
    AL.update(lambda s: s.setdefault("dm", {}).update(enter_episode="api-x", enter_at=1.0, v=2), path=world["state"])
    monkeypatch.setattr(AL, "update", flaky)
    AL._tell_enter("t", "api-x", now=time.time(), path=world["state"], send=None)
    assert world["dms"] == [] and AL.read(world["state"])["dm"].get("enter_episode") is None
