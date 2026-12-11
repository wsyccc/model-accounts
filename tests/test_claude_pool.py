# -*- coding: utf-8 -*-
"""Generic Claude-family pick / report (`src/model_accounts/claudepool.py`; specs `docs/design/pick.md`, `docs/design/failover.md`).

Fake tokens (throwaway fake strings, injected via `token_source={name: token}`), fake probe (`probe_fn`), fake key (`key_fetch`), fake agy catalog (`agy_usable`);
no claude, no DB, no network. Expected values hand-written. Each test states which production change would turn it red (Break: ...).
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

import ledgerkit  # noqa: E402
from model_accounts import apikeys as K  # noqa: E402
from model_accounts import claudepool as CP  # noqa: E402
from model_accounts import token as T  # noqa: E402

NOW = 1_900_000_000.0
TOK = {"claude": "sk-ant-oat01-" + "Aa1" * 20, "claude_all": "sk-ant-oat01-" + "Bb2" * 20}
FAKE_KEY = "sk-ant-api03-" + "Zq9" * 20
MODEL = "claude-opus-5-5"


def avail(s, w):
    return {"usable": True, "session_pct": s, "week_pct": w, "reason": "usable",
            "resets": {"5h": NOW + 3600, "7d": NOW + 86400 * 3}}


def exhausted(until):
    return {"usable": False, "session_pct": 100, "week_pct": 40, "reset_at": until, "reason": "rate limited"}


UNKNOWN = {"usable": False, "quota_unknown": True, "reason": "quota request did not complete: timeout"}


def _pick(tmp_path, probes, **kw):
    base = dict(caller="test/pool", model=MODEL, allow_paid=False, token_source=dict(TOK),
                config_dir=lambda n: str(tmp_path / n), order=["claude", "claude_all"], now=NOW,
                probe_fn=lambda n, _t: probes[n], state={"cooldowns": {}, "backoff": {}}, mirror={"ok": False},
                key_state={})
    base.update(kw)
    return CP.pick(**base)


def test_subscription_picks_most_headroom_and_strips_api_key_env(tmp_path):
    # Break: not picking by headroom / subscription tier not stripping ANTHROPIC_API_KEY (it overrides the subscription token) / token leaks into public().
    c = _pick(tmp_path, {"claude": avail(80, 50), "claude_all": avail(10, 20)})
    assert (c.account, c.tier, c.blind) == ("claude:claude_all", CP.TIER_SUB, False)
    assert c.env[CP.API_KEY_ENV] == "" and c.full_env()[CP.OAUTH_ENV] == TOK["claude_all"]
    assert c.evidence["resets"] == {"5h": NOW + 3600, "7d": NOW + 86400 * 3}
    assert TOK["claude_all"] not in json.dumps(c.public())


def test_unknown_probe_is_blind_and_exhausted_gives_wait_with_reset(tmp_path):
    # Break: unprobeable treated as available (blind not set) / probed-exhausted still given / Wait without earliest reset time.
    c = _pick(tmp_path, {"claude": UNKNOWN, "claude_all": exhausted(NOW + 7200)})
    assert c.account == "claude:claude" and c.blind
    w = _pick(tmp_path, {"claude": exhausted(NOW + 9000), "claude_all": exhausted(NOW + 7200)})
    assert isinstance(w, CP.Wait) and w.until == NOW + 7200


def test_tiers_restrict_the_ladder_and_record_false_writes_no_pick_event(tmp_path, monkeypatch):
    # Break: `tiers` ignored (asked only for paid but got a subscription account) / `record=False` still writes a pick event (dashboard thinks the account was used).
    monkeypatch.setenv("ACCOUNT_FAILOVER", "1")
    monkeypatch.setenv("CLAUDE_API_FALLBACK", "1")
    c = _pick(tmp_path, {"claude": avail(1, 1), "claude_all": avail(1, 1)}, tiers=("paid",), allow_paid=True,
              key_fetch=lambda _n: FAKE_KEY, record=False)
    assert (c.account, c.tier, c.key_sha) == (CP.API_ACCOUNT, CP.TIER_PAID, K.sha8(FAKE_KEY))
    assert c.env[CP.OAUTH_ENV] == "" and FAKE_KEY not in json.dumps(c.public())
    assert not [r for r in ledgerkit.outbox_records() if r.get("name") == "pick"]
    w = _pick(tmp_path, {"claude": avail(1, 1), "claude_all": avail(1, 1)}, tiers=("agy",))
    assert isinstance(w, CP.Wait) and "argv" in w.reasons[CP.AGY_ACCOUNT]


def test_agy_tier_needs_model_in_catalog_and_rewrites_argv(tmp_path, monkeypatch):
    # Break: given even though the agy catalog lacks this model (would run a different model) / argv not replaced by this package's shim.
    monkeypatch.setenv("ACCOUNT_FAILOVER", "1")
    monkeypatch.setenv("AGY_CLAUDE_LEG", "1")
    argv = ["claude", "-p", "--model", MODEL, "--effort", "high", "hi"]
    ok = lambda: {"ok": True, "models": ["claude-opus-5-5-high", "gemini-4-neon-high"]}  # noqa: E731
    c = _pick(tmp_path, {}, tiers=("agy",), argv=argv, agy_usable=ok)
    assert (c.account, c.evidence["agy_model"]) == (CP.AGY_ACCOUNT, "claude-opus-5-5-high")
    assert c.argv[1:3] == ["-m", "model_accounts.agyshim"]
    w = _pick(tmp_path, {}, tiers=("agy",), argv=argv, agy_usable=lambda: {"ok": True, "models": ["gemini-4-neon-high"]})
    assert isinstance(w, CP.Wait) and "has no" in w.reasons[CP.AGY_ACCOUNT]


def test_report_limited_cools_down_to_reset_and_ok_clears(tmp_path):
    # Break: rate limit not cooled down / cooldown ignores structured until / success does not clear cooldown.
    p = str(tmp_path / "cd.json")
    r = CP.report("claude", "limited", until=NOW + 5000, now=NOW, path=p)
    assert (r["action"], r["until"]) == ("cooldown", NOW + 5000)
    st = CP.load(p)
    assert CP.active(st, "claude:claude", now=NOW)["until"] == NOW + 5000
    c = _pick(tmp_path, {"claude": avail(1, 1), "claude_all": avail(50, 50)}, state=st)
    assert c.account == "claude:claude_all" and "cooling down until" in c.skipped["claude:claude"]
    assert CP.report("claude:claude", "ok", now=NOW + 10, path=p)["action"] == "cleared"
    assert CP.active(CP.load(p), "claude:claude", now=NOW + 10) is None


def test_auth_cooldown_voids_when_token_changes(tmp_path):
    # Break: auth failure recorded a cooldown that still blames a replaced token (Gideon's rule).
    p = str(tmp_path / "cd.json")
    fp_old = T.fingerprint(TOK["claude"])
    r = CP.report("claude", "auth_failed", token_fp=fp_old, now=NOW, path=p, alert=False)
    assert r["action"] == "cooldown"
    st = CP.load(p)
    assert CP.active(st, "claude:claude", token_fp=fp_old, now=NOW + 1) is not None
    assert CP.active(st, "claude:claude", token_fp=T.fingerprint("sk-ant-oat01-new"), now=NOW + 1) is None
    new = dict(TOK, claude="sk-ant-oat01-" + "Nn7" * 20)
    r2 = CP.report("claude", "auth_failed", token_fp=fp_old, token_source=new, config_dir=lambda n: str(tmp_path / n),
                   now=NOW, path=str(tmp_path / "cd2.json"), alert=False)
    assert r2["action"] == "token_changed"


@pytest.mark.parametrize("text,rc,want", [
    ("API Error: 403 <title>Attention Required! | Cloudflare</title> Failed to authenticate", 1, "transient"),
    ("Failed to authenticate. API Error: 401 invalid bearer token", 1, "auth_failed"),
    ("You've hit your session limit · resets 3pm", 1, "limited"),
    ("all good", 0, "ok"),
    ("some tool crashed", 1, "failed"),
])
def test_classify_output(text, rc, want):
    # Break: Cloudflare block page classified as auth failure (cools a good account + alerts) / rate-limit banner not recognized.
    assert CP.classify_output(text, rc=rc)["outcome"] == want


def test_usage_errors_are_loud(tmp_path):
    # Break: missing config_dir / unknown tier silently falls back to a default (iron rule 3).
    with pytest.raises(ValueError):
        _pick(tmp_path, {}, config_dir=None)
    with pytest.raises(ValueError):
        _pick(tmp_path, {}, tiers=("free",))


def test_session_without_conclusion_is_not_success_and_ok_clear_is_scoped(tmp_path):
    # Break: no transcript / unfinished run treated as success (clears cooldowns, fake samples) / late success erases cooldowns or model-family cooldowns recorded during the run.
    from model_accounts import sessionstate as S  # noqa: PLC0415
    assert CP.classify_session(S.SessionState(S.EMPTY))["outcome"] == "failed"
    assert CP.classify_session(S.SessionState(S.ACTIVE))["outcome"] == "failed"
    p = str(tmp_path / "cd.json")
    CP.report("claude", "limited", until=NOW + 9000, now=NOW + 100, path=p)
    CP.report("claude", "limited", until=NOW + 9000, scope="family:fable", now=NOW, path=p)
    assert CP.report("claude", "ok", since=NOW + 50, now=NOW + 200, path=p)["action"] == "none"
    assert CP.report("claude", "ok", since=NOW + 150, now=NOW + 200, path=p)["action"] == "cleared"
    st = CP.load(p)
    assert CP.active(st, "claude:claude", now=NOW + 201) is None
    assert CP.active(st, "claude:claude", family="fable", now=NOW + 201) is not None


def test_cloudflare_header_alone_does_not_mask_real_auth_failure_or_limit():
    # Break: a real 401 response carrying a cf-ray header classified as transient (never alerts to re-login) / a real rate limit grabbed by the overload branch.
    t401 = "Failed to authenticate. API Error: 401 {\"type\":\"authentication_error\"} cf-ray: 8f00aa11bb22cc33-HKG"
    assert CP.classify_output(t401, rc=1)["outcome"] == "auth_failed"
    lim = "You've hit your session limit · resets 3pm. Overloaded, try again later. Just a moment..."
    assert CP.classify_output(lim, rc=1)["outcome"] == "limited"


def test_agy_choice_argv_runs_in_a_fresh_process_without_host(tmp_path, monkeypatch):
    # Break (review M1): the returned fresh `python -m model_accounts.agyshim` process has no host injected -> tier table / host root lookup crashes -> takes the "no fallback" failure path;
    #        agy state path / agy binary not passed via env. Actually spawns a fresh child running Choice.argv (only PATH / HOME / PYTHONPATH + Choice's env).
    import subprocess  # noqa: PLC0415
    from test_claude_agy_leg import FAKE_AGY, _exe  # noqa: PLC0415
    from model_accounts import agyleg as AG  # noqa: PLC0415
    agy = _exe(tmp_path, "agy", FAKE_AGY)
    monkeypatch.setenv("ACCOUNT_FAILOVER", "1")
    monkeypatch.setenv("AGY_CLAUDE_LEG", "1")
    monkeypatch.setenv(AG.BIN_ENV, agy)
    monkeypatch.setenv(AG.ENV_STATE, str(tmp_path / "agy-leg.json"))
    monkeypatch.setenv("FAKE_AGY_LOG", str(tmp_path / "agy.log"))
    argv = ["claude", "-p", "--model", MODEL, "--effort", "high", "--output-format", "json"]
    c = _pick(tmp_path, {}, tiers=("agy",), argv=argv)
    assert c.account == CP.AGY_ACCOUNT, getattr(c, "reasons", c)
    src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path), "PYTHONPATH": src,
           "FAKE_AGY_LOG": str(tmp_path / "agy.log")}
    env.update(c.full_env())
    assert "AGENTKIT_HOST_ROOT" not in env
    p = subprocess.run(c.argv, input="BODY-FRESH", text=True, capture_output=True, env=env, timeout=120)
    assert p.returncode == 0, p.stdout + p.stderr
    assert json.loads(p.stdout)["result"] == "PONG"
    runs = [json.loads(x) for x in (tmp_path / "agy.log").read_text().splitlines()]
    assert any("claude-opus-5-5-high" in r["argv"] for r in runs if r["argv"][:1] != ["models"])


def test_late_success_does_not_clear_agy_exhausted_or_key_limit_marked_during_the_run(tmp_path, monkeypatch):
    # Break (review M4): an agy "exhausted" / API key "at limit" recorded by another process during the run is erased by this late success (and immediately hit again).
    from model_accounts import agyleg as AG  # noqa: PLC0415
    monkeypatch.setenv(AG.ENV_STATE, str(tmp_path / "agy.json"))
    AG.mark_exhausted("quota", now=NOW + 100)
    assert CP.report(CP.AGY_ACCOUNT, "ok", since=NOW + 50, now=NOW + 200)["action"] == "none"
    assert AG.read()["exhausted"]["at"] == NOW + 100
    assert CP.report(CP.AGY_ACCOUNT, "ok", since=NOW + 150, now=NOW + 200)["action"] == "cleared"
    assert "exhausted" not in AG.read()
    K.mark(CP.API_ACCOUNT, K.ST_ACCOUNT_LIMIT, key_sha=K.sha8(FAKE_KEY), why="limit", now=NOW + 100, caller="t")
    r = CP.report(CP.API_ACCOUNT, "ok", key_sha=K.sha8(FAKE_KEY), since=NOW + 50, now=NOW + 200)
    assert r["action"] == "none" and K.blocked(CP.API_ACCOUNT, now=NOW + 200, state=K.load())
    r = CP.report(CP.API_ACCOUNT, "ok", key_sha=K.sha8(FAKE_KEY), since=NOW + 150, now=NOW + 200)
    assert r["action"] == "cleared"


def _agy_world(tmp_path, monkeypatch, models=("claude-opus-5-5-high", "gemini-4-neon-high")):
    """agy leg local state in a temp file, catalog cache fresh (no `agy models` run); fake agy binary only so `agy_binary` can find it."""
    from model_accounts import agyleg as AG  # noqa: PLC0415
    monkeypatch.setenv("ACCOUNT_FAILOVER", "1")
    monkeypatch.setenv("AGY_CLAUDE_LEG", "1")
    monkeypatch.setenv("CLAUDE_API_FALLBACK", "1")
    st = str(tmp_path / "agy-leg.json")
    monkeypatch.setenv(AG.ENV_STATE, st)
    b = tmp_path / "agy-bin"
    b.write_text("#!/bin/sh\nexit 0\n")
    b.chmod(0o755)
    monkeypatch.setenv(AG.BIN_ENV, str(b))
    AG.update(lambda s: s.__setitem__("catalog", {"ok": True, "why": "", "models": list(models), "bin": str(b),
                                                  "at": NOW}), path=st)
    return AG, st


AGY_SID = "d3c0b4ea-84a0-44a1-8a23-334a2669918e"


def test_gemini_group_exhausted_does_not_block_agy_hosted_opus(tmp_path, monkeypatch):
    # Break: agy "exhausted" recorded / judged for the whole leg -- Gemini weekly quota full (2026-12-08) also blocked agy-hosted Opus;
    #        Claude group truly exhausted but not blocked, Wait without a time.
    AG, st = _agy_world(tmp_path, monkeypatch)
    AG.mark_exhausted("Individual quota reached. Resets in 96h", now=NOW - 60, path=st, group="gemini")
    argv = ["claude", "-p", "--model", MODEL, "--effort", "high", "hi"]
    c = _pick(tmp_path, {}, tiers=("agy",), argv=argv)
    assert (c.account, c.evidence["agy_model"]) == (CP.AGY_ACCOUNT, "claude-opus-5-5-high"), getattr(c, "reasons", c)
    AG.mark_exhausted("quota exceeded", now=NOW - 60, path=st, group="claude_gpt")
    w = _pick(tmp_path, {}, tiers=("agy",), argv=argv)
    assert isinstance(w, CP.Wait) and w.until == NOW - 60 + AG.EXHAUSTED_RECHECK_S
    # A success only clears the Claude group: the Gemini group stays marked (one group succeeding says nothing about the other's quota)
    CP.report(CP.AGY_ACCOUNT, "ok", since=NOW, now=NOW + 1)
    assert AG.exhausted_until(AG.read(st), NOW, "claude_gpt") is None
    assert AG.exhausted_until(AG.read(st), NOW, "gemini") == NOW - 60 + AG.EXHAUSTED_RECHECK_S


def test_agy_session_resumes_only_on_the_agy_tier(tmp_path, monkeypatch):
    # Break: when `--resume` targets an agy session (present in the registry) --
    #   1) agy tier rejects it as "a claude session cannot resume on agy" (conv_of hard-coded empty);
    #   2) subscription / paid tiers still given (real claude `--resume <agy session>` = No conversation found; paid tier transcript migration must fail -> pod stuck).
    AG, st = _agy_world(tmp_path, monkeypatch)
    AG.record_conv(AGY_SID, AGY_SID, where="dev-harness/pod-watcher", now=NOW - 60, path=st)
    argv = ["claude", "-p", "--resume", AGY_SID, "--model", MODEL, "--effort", "high", "go on"]
    c = _pick(tmp_path, {"claude": avail(5, 5), "claude_all": avail(5, 5)}, argv=argv, allow_paid=True,
              key_fetch=lambda _n: FAKE_KEY)
    assert (c.account, c.tier, c.evidence["conv"]) == (CP.AGY_ACCOUNT, CP.TIER_AGY, AGY_SID), getattr(c, "reasons", c)
    assert "--resume" in c.argv and AGY_SID in c.argv
    for tiers in (("subscription",), ("paid",)):
        w = _pick(tmp_path, {"claude": avail(5, 5), "claude_all": avail(5, 5)}, argv=argv, allow_paid=True,
                  key_fetch=lambda _n: FAKE_KEY, tiers=tiers)
        assert isinstance(w, CP.Wait) and w.until is None, (tiers, w)
        assert "agy session" in w.reasons["session"] and "drop --resume" in w.reasons["session"]
    # Unregistered session (a real claude session) as before: subscription tier still given
    c2 = _pick(tmp_path, {"claude": avail(5, 5), "claude_all": avail(50, 50)},
               argv=["claude", "-p", "--resume", "0f0e0d0c-aaaa-bbbb-cccc-000000000000", "--model", MODEL, "x"])
    assert c2.account == "claude:claude"


def test_claude_session_stays_on_the_account_that_holds_its_transcript(tmp_path):
    # Break ("resume on the original account when usable"): transcript is in claude_all's dir and claude_all has quota, yet claude is picked for "more headroom"
    #        (pointless transcript migration, stuck if it fails); transcript in both account dirs (shared dir) biased to the first.
    sid = "5a5a5a5a-1111-2222-3333-444444444444"
    d = tmp_path / "claude_all" / "projects" / "-work-repo"
    d.mkdir(parents=True)
    (d / (sid + ".jsonl")).write_text("{}\n")
    argv = ["claude", "-p", "--resume", sid, "--model", MODEL, "x"]
    probes = {"claude": avail(5, 5), "claude_all": avail(60, 60)}
    c = _pick(tmp_path, probes, argv=argv)
    assert c.account == "claude:claude_all" and "stay on the original account" in c.why
    # Original account out of quota -> pick another as usual (caller migrates the transcript)
    c2 = _pick(tmp_path, {"claude": avail(5, 5), "claude_all": exhausted(NOW + 600)}, argv=argv)
    assert c2.account == "claude:claude"
    # Present in both account dirs = can't tell where it lives -> by headroom
    d2 = tmp_path / "claude" / "projects" / "-work-repo"
    d2.mkdir(parents=True)
    (d2 / (sid + ".jsonl")).write_text("{}\n")
    assert _pick(tmp_path, probes, argv=argv).account == "claude:claude"
