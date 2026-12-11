# -*- coding: utf-8 -*-
"""Regression locks for the agy leg of the claude pool (introduced 2026-11-30).

Manual: dev-harness docs/design/account-failover.md §5.11 (this repo: docs/design/legs.md); rules in src/model_accounts/agyleg.py,
shim in src/model_accounts/agyshim.py (dev-harness's bin/claude-agy launches it; here a same-shaped launcher written by `_shim` injects a fake host).
Pool repo (migrated 2026-11-30): the three tests of dev-harness wiring (watcher pause, `podspawn.plan_child_env`, the `accounts.spawnsites.AGY_LEG`
registry) stay in dev-harness.
`Break:` on each test = which production change turns it red. Expected values are always hand-written (model names / session ids / prompt literals), never taken from the module under test.
Tests that actually run the shim use a **fake agy / fake claude** (scripts in tmp); they never touch the real local agy (network + quota burn).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(REPO, "src")
TESTS = os.path.join(REPO, "tests")
for _p in (LIB, TESTS):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import fakehost  # noqa: E402 — pool repo: fake host (in dev-harness this is `import accounts`, injecting the real host)
from model_accounts import agyleg as L  # noqa: E402
from model_accounts import agyshim as SH  # noqa: E402
from model_accounts import apileg as AL  # noqa: E402
from model_accounts import balance as B  # noqa: E402
from model_accounts import childenv as CE  # noqa: E402
from model_accounts import failover as F  # noqa: E402

KEY = "sk-" "ant-api03-agyleg-test-0123456789abcdefghijklmnopqrstuvwxyz-BBBB"
BANNER = "You've hit your session limit · resets 5pm (America/Los_Angeles)"
TOKENS = {"claude": "tok-claude-0001", "claude_all": "tok-claude-all-0002"}
CATALOG = ["claude-opus-5-5-low", "claude-opus-5-5-medium", "claude-opus-5-5-high", "claude-sonnet-5-5-high",
           "gemini-4-neon-high"]
USABLE = {"ok": True, "why": "", "models": CATALOG, "bin": "/fake/agy", "until": None}

FAKE_AGY = r'''
import json, os, sys
args = sys.argv[1:]
mode = os.environ.get("FAKE_AGY_MODE", "ok")
stdin = "" if args[:1] == ["models"] else sys.stdin.read()
with open(os.environ["FAKE_AGY_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": args, "stdin": stdin}) + "\n")
if args[:1] == ["models"]:
    if mode == "signin":
        print("Fetching available models...\nError: Please sign in to view available models.")
        sys.exit(1)
    print("Fetching available models...\nclaude-opus-5-5-low\tClaude Opus 5.5 (Low)\n"
          "claude-opus-5-5-high\tClaude Opus 5.5 (High)\ngemini-4-neon-high\tGemini")
    sys.exit(0)
conv = "conv-fake-1"
def out(o):
    print(json.dumps(o)); sys.stdout.flush()
out({"event": "init", "conversation_id": conv, "init": {"model": "x", "cwd": "/w"}})
out({"event": "step_update", "step_update": {"conversation_id": conv, "step_index": 0, "state": "DONE",
                                             "step_type": "user_input"}})
if mode == "hang":   # stays alive after reporting the session id: simulates being killed mid-run by the caller's wall clock (waits at most 90s itself, no orphans)
    import time
    t0 = time.time()
    while time.time() - t0 < 90 and not os.path.exists(os.environ.get("FAKE_AGY_RELEASE", "/nonexistent")):
        time.sleep(0.2)
    sys.exit(0)
if mode == "quota":
    out({"event": "result", "result": {"conversation_id": conv, "status": "ERROR", "response": "",
                                       "error": "RESOURCE_EXHAUSTED: quota exceeded", "num_turns": 0, "usage": {}}})
    sys.exit(1)
out({"event": "step_update", "step_update": {"conversation_id": conv, "step_index": 2, "state": "ACTIVE",
                                             "step_type": "agent_response", "text_delta": "PO"}})
out({"event": "step_update", "step_update": {"conversation_id": conv, "step_index": 2, "state": "DONE",
                                             "step_type": "agent_response", "text_delta": "NG\n"}})
res = {"conversation_id": conv, "status": "SUCCESS", "response": "PONG\n", "num_turns": 1, "duration_seconds": 1.5,
       "usage": {"input_tokens": 11, "output_tokens": 2, "cache_read_tokens": 7}}
if "--json-schema" in args:
    res["structured_output"] = {"answer": "4"}
out({"event": "result", "result": res})
'''

FAKE_CLAUDE = r'''
import json, os, sys
with open(os.environ["FAKE_CLAUDE_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:], "stdin": sys.stdin.read(),
                         "leg": os.environ.get("HARNESS_CLAUDE_LEG", ""),
                         "carry": os.environ.get("HARNESS_AGY_CARRY_FROM", ""),
                         "key": os.environ.get("ANTHROPIC_API_KEY", "")}) + "\n")
print(json.dumps({"type": "result", "result": "from-claude", "session_id": "claude-sid-9"}))
'''


#: Same-shaped launcher as dev-harness's `bin/claude-agy`: inject the host first (here `fakehost`'s default three slots, host root = the test's temp dir), then run the shim.
SHIM_LAUNCHER = """#!%(py)s
import sys
sys.path[:0] = [%(src)r, %(tests)r]
import fakehost
from model_accounts import host
for _name, _value in fakehost.defaults(%(root)r).items():
    host.provide(_name, (lambda v=_value: v))
from model_accounts import agyshim
sys.exit(agyshim.main())
"""


def _shim(w):
    """Write a claude-agy launcher into the test's temp dir (idempotent) → path."""
    p = w["tmp"] / "shim-bin" / "claude-agy"
    if not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(SHIM_LAUNCHER % {"py": sys.executable, "src": LIB, "tests": TESTS, "root": str(w["tmp"] / "host")})
        p.chmod(0o755)
    return str(p)


def _exe(d, name, body):
    py = d / (name + ".py")
    py.write_text(body)
    sh = d / name
    sh.write_text("#!/bin/sh\nexec '%s' '%s' \"$@\"\n" % (sys.executable, py))
    sh.chmod(0o755)
    return str(sh)


@pytest.fixture()
def world(monkeypatch, tmp_path):
    home = tmp_path / "home"
    for acct, tok in TOKENS.items():
        d = home / (".%s" % acct)
        d.mkdir(parents=True)
        (d / ".oauth-token").write_text(tok + "\n")
    monkeypatch.setenv("ACCOUNT_FAILOVER", "1")
    monkeypatch.setenv("CLAUDE_API_FALLBACK", "1")
    monkeypatch.setenv(L.ENV_SWITCH, "1")
    monkeypatch.setenv(AL.ENV_STATE, str(tmp_path / "api-leg.json"))
    monkeypatch.setenv(L.ENV_STATE, str(tmp_path / "agy-leg.json"))
    monkeypatch.setattr(B, "logged_in_accounts", lambda order, home=None: ["claude_all", "claude"])
    monkeypatch.setattr(B, "env_order", lambda: ["claude_all", "claude"])
    w = {"home": str(home), "api": str(tmp_path / "api-leg.json"), "agy": str(tmp_path / "agy-leg.json"),
         "dms": [], "fetches": 0, "tmp": tmp_path}

    def _fetch(name):
        w["fetches"] += 1
        return KEY
    fakehost.provide(monkeypatch, secret_fetch=_fetch, notifier=fakehost.FakeNotifier())
    monkeypatch.setattr(AL, "_deliver", lambda title, md, send=None: (w["dms"].append(title), True)[1])
    monkeypatch.setattr(AL, "_alert", lambda kind, title, md, notify=None: True)
    AL.forget_key()
    yield w
    AL.forget_key()


def _exhausted():
    return {"ok": False, "usable": False, "reason": "hit rate limit (banner)", "reply_probe": True,
            "reply_tail": "You've hit your weekly limit · resets Dec 30 at 6am (America/Los_Angeles)"}


def _mark_all(w, now=None):
    import time
    now = now or time.time()
    AL.update(lambda s: [AL.mark(s, a, now=now, reset_at=now + 7200, why="t") for a in ("claude", "claude_all")],
              path=w["api"])


# ───────────────────────── Rules (pure functions) ─────────────────────────
# Break: `agy_model` picks a level not in the catalog (xhigh) / treats a model missing from the catalog (Fable) as usable.
def test_agy_model_bakes_effort_and_refuses_models_agy_does_not_have():
    assert L.agy_model("claude-opus-5-5", "xhigh", CATALOG) == "claude-opus-5-5-high"
    assert L.agy_model("claude-opus-5-5", "low", CATALOG) == "claude-opus-5-5-low"
    assert L.agy_model("claude-opus-5-5", "", CATALOG) == "claude-opus-5-5-high"
    assert L.agy_model("claude-sonnet-5-5", "low", CATALOG) == "claude-sonnet-5-5-high", "catalog only has high → take it"
    assert L.agy_model("claude-fable-5-2", "high", CATALOG) == ""
    assert L.agy_model("claude-haiku-5-5", "high", CATALOG) == ""


# Break: treats the "Please sign in" output as a catalog (or catalog lines as not logged in).
def test_parse_models_tells_signed_out_from_a_catalog():
    assert L.parse_models("Fetching available models...\nError: Please sign in to view available models.") == (False, [])
    ok, ids = L.parse_models("Fetching available models...\nclaude-opus-5-5-high\tClaude Opus 5.5 (High)\n")
    assert ok is True and ids == ["claude-opus-5-5-high"]
    assert L.parse_models("") == (None, [])


# Break: lets unreproducible flags through (MCP / tool allowlist / settings with hooks / dontAsk) — a read-only review becomes writable on agy,
#        and pr-qa loses its browser.
@pytest.mark.parametrize("extra", [
    ["--mcp-config", "/x.json"], ["--strict-mcp-config"], ["--allowedTools", "Read"],
    ["--permission-mode", "dontAsk"], ["--settings", '{"hooks": {"Stop": []}}'], ["--fork-session"],
    ["--some-new-flag"],
])
def test_translate_refuses_what_agy_cannot_reproduce(extra):
    d = L.translate(["claude", "-p", "--model", "claude-opus-5-5"] + extra + ["hi"])
    assert d["ok"] is False and d["why"]


# Break: harmless flags not dropped / skip-permissions not translated / the auto-memory settings rejected as hooks (doctor / backend-review could never use agy).
def test_translate_maps_the_flags_our_sites_use():
    d = L.translate(["claude", "-p", "--dangerously-skip-permissions", "--model", "claude-opus-5-5", "--effort", "max",
                     "--max-turns", "30", "--settings", '{"autoMemoryEnabled":false}', "--output-format", "json",
                     "--session-id", "sid-1", "--add-dir", "/w", "--json-schema", "{}", "body"])
    assert d["ok"] is True, d["why"]
    assert d["agy_flags"] == ["--dangerously-skip-permissions", "--add-dir", "/w", "--json-schema", "{}"]
    assert (d["fmt"], d["prompt"], d["session_key"], d["effort"]) == ("json", "body", "sid-1", "max")


# Break: a claude session's `--resume` translated into an agy session (resuming a nonexistent session) / fresh_ok does not drop it.
def test_claude_session_resume_only_drops_with_fresh_ok():
    argv = ["claude", "-p", "--resume", "claude-sid", "--model", "claude-opus-5-5", "x"]
    assert L.translate(argv)["ok"] is False
    d = L.translate(argv, fresh_ok=True)
    assert d["ok"] is True and d["dropped_resume"] is True and d["conv"] == ""
    d2 = L.translate(argv, conv_of=lambda k: "conv-7" if k == "claude-sid" else "")
    assert d2["ok"] is True and d2["conv"] == "conv-7" and d2["session_key"] == "claude-sid"
    assert "--resume" not in d2["claude_fresh"], "on fallback to claude, the agy session's --resume must be removed"


# Break: marker keys inherited further (grandchildren still rerouted after subscriptions recover).
def test_agy_marks_are_stripped_from_inherited_env():
    for k in (L.LEG_ENV, L.REAL_CLAUDE_ENV, L.SITE_ENV, L.FRESH_NOTE_ENV):
        assert CE.should_strip(k), k
    assert not CE.should_strip(L.ENV_STATE), "the state-location override key must not be stripped (sandboxed children would write the real state)"


# ───────────────────────── Ladder order ─────────────────────────
# Break: API activated before agy (fetching the key / DM "switched to API"); or the agy leg never asked when all subscriptions are exhausted.
def test_overlay_prefers_agy_before_activating_the_api_key(world):
    _mark_all(world)
    ov = AL.overlay({"PATH": "/x"}, where="t", path=world["api"], prefer_agy=True, agy_usable=lambda: USABLE)
    assert ov == {"HARNESS_CLAUDE_LEG": "agy"}
    assert world["fetches"] == 0 and world["dms"] == [], "no API action at all when going to agy"
    ov2 = AL.overlay({"PATH": "/x"}, where="t", path=world["api"])
    assert ov2["ANTHROPIC_API_KEY"] == KEY, "call sites not wired to the agy leg still go to API"


# Break: agy unavailable (not installed / not logged in / exhausted) does not fall back to API, leaving both sides empty.
def test_overlay_falls_back_to_api_when_agy_is_unusable(world):
    _mark_all(world)
    bad = {"ok": False, "why": "not_logged_in", "models": [], "bin": "", "until": None}
    ov = AL.overlay({"PATH": "/x"}, where="t", path=world["api"], prefer_agy=True, agy_usable=lambda: bad)
    assert ov["ANTHROPIC_API_KEY"] == KEY


# Break: agy jumps ahead while some subscription is not yet exhausted (ranked before subscriptions).
def test_agy_is_not_used_while_a_subscription_is_still_unmarked(world):
    import time
    now = time.time()
    AL.update(lambda s: AL.mark(s, "claude_all", now=now, reset_at=now + 7200), path=world["api"])
    assert AL.overlay({"PATH": "/x"}, where="t", path=world["api"], prefer_agy=True,
                      agy_usable=lambda: USABLE) is None


# Break: agy also disabled when the API leg switch is off (`off_reason` returning early swallows it) — the free option should be used first.
def test_agy_still_works_when_only_the_api_leg_is_switched_off(world, monkeypatch):
    monkeypatch.setenv("CLAUDE_API_FALLBACK", "0")
    _mark_all(world)
    assert AL.overlay({"PATH": "/x"}, where="t", path=world["api"], prefer_agy=True,
                      agy_usable=lambda: USABLE) == {"HARNESS_CLAUDE_LEG": "agy"}
    monkeypatch.setenv("ACCOUNT_FAILOVER", "0")
    assert AL.overlay({"PATH": "/x"}, where="t", path=world["api"], prefer_agy=True,
                      agy_usable=lambda: USABLE) is None, "master switch off = nothing changes"


# Break: the switching layer does not pass agy_ok down / one-shot call sites never get DEC_AGY (still go to API after a rate limit).
def test_failover_once_returns_agy_only_for_opted_in_callers(world, monkeypatch):
    monkeypatch.setattr(L, "usable", lambda **kw: USABLE)
    st = {"account": "claude_all"}
    d = F.failover_once(st, BANNER, probe_fn=lambda a: _exhausted(), home=world["home"], agy_ok=True)
    assert d["state"] == "agy" and d["switched"] is True
    assert d["env"] == {"HARNESS_CLAUDE_LEG": "agy"} and world["fetches"] == 0
    assert st["account"] == "claude_all", "account unchanged"
    d2 = F.failover_once({"account": "claude_all"}, BANNER, probe_fn=lambda a: _exhausted(), home=world["home"])
    assert d2["state"] == "api"


# ───────────────────────── route ─────────────────────────
# Break: reads the catalog / runs `agy models` when subscriptions have quota (no marker) (an extra subprocess on the hot path).
def test_route_is_a_noop_without_marker_or_affinity(world):
    calls = []
    argv = ["/usr/bin/claude", "-p", "--model", "claude-opus-5-5", "x"]
    out, env, info = L.route(argv, {"PATH": "/x"}, where="t", path=world["agy"],
                             run_models=lambda b: calls.append(b) or (0, ""), agy_bin="/fake/agy")
    assert out == argv and info["leg"] == "" and calls == []


# Break: with a marker and a translatable command, argv is not switched to the shim / the shim's fallback does not know where the real claude is.
def test_route_swaps_in_the_shim_when_marked(world):
    argv = ["/opt/claude", "-p", "--model", "claude-opus-5-5", "--output-format", "json", "x"]
    out, env, info = L.route(argv, {"PATH": "/x", "HARNESS_CLAUDE_LEG": "agy"}, where="t", path=world["agy"],
                             run_models=lambda b: (0, "\n".join(CATALOG)), agy_bin="/fake/agy")
    assert out[0].endswith("/bin/claude-agy") and out[1:] == argv[1:]
    assert env[L.REAL_CLAUDE_ENV] == "/opt/claude" and env[L.SITE_ENV] == "t" and L.LEG_ENV not in env
    assert info["leg"] == "agy"


# Break: an untranslatable command is not switched to API on the spot (the caller hits the rate limit with an exhausted subscription token).
def test_route_untranslatable_goes_to_the_api_leg_on_the_spot(world):
    argv = ["/opt/claude", "-p", "--mcp-config", "/m.json", "x"]
    out, env, info = L.route(argv, {"PATH": "/x", "HARNESS_CLAUDE_LEG": "agy", "CLAUDE_CODE_OAUTH_TOKEN": "t"},
                             where="t", path=world["agy"], run_models=lambda b: (0, "\n".join(CATALOG)),
                             agy_bin="/fake/agy",
                             overlay=lambda e, w: {"CLAUDE_CODE_OAUTH_TOKEN": "", "ANTHROPIC_API_KEY": KEY,
                                                   "HARNESS_CLAUDE_API_LEG": "ep1"})
    assert out == argv and env["ANTHROPIC_API_KEY"] == KEY and "CLAUDE_CODE_OAUTH_TOKEN" not in env
    assert L.LEG_ENV not in env and info["leg"] == "api"


# Break: session affinity lost (a continued agy session resumed as a claude session) / still forcing a resume on agy when agy is exhausted /
#        an unresumable session goes straight to bare claude (context lost) instead of via the shim's "straight back to claude" branch.
def test_route_keeps_agy_sessions_on_agy_and_drops_them_when_exhausted(world):
    L.record_conv("sid-1", "conv-1", where="t", path=world["agy"])
    argv = ["/opt/claude", "-p", "--resume", "sid-1", "--model", "claude-opus-5-5", "x"]
    out, _env, info = L.route(argv, {"PATH": "/x"}, where="t", path=world["agy"],
                              run_models=lambda b: (0, "\n".join(CATALOG)), agy_bin="/fake/agy")
    assert out[0].endswith("/bin/claude-agy") and info["leg"] == "agy"
    assert L.CARRY_FROM_ENV not in _env, "with agy usable the path is agy, not \"straight back to claude\""
    L.mark_exhausted("quota", path=world["agy"])
    out2, env2, info2 = L.route(argv, {"PATH": "/x"}, where="t", path=world["agy"],
                                overlay=lambda e, w: None, agy_bin="/fake/agy")
    assert out2[0].endswith("/bin/claude-agy") and out2[1:] == argv[1:], "cannot resume → new claude session via the shim (with context)"
    assert env2[L.CARRY_FROM_ENV] == "conv-1" and env2[L.REAL_CLAUDE_ENV] == "/opt/claude"
    assert info2["leg"] == "" and info2["carry"] == "conv-1"


# Break: agy leg switch turned off mid-session → `--resume <agy session>` handed to claude unchanged (No conversation found) instead of a new claude session + context /
#        with the switch off, ordinary calls without an agy session are rerouted too.
def test_route_with_the_leg_switched_off_still_hands_agy_sessions_back_with_context(world, monkeypatch):
    L.record_conv("sid-off", "conv-off", where="t", path=world["agy"])
    monkeypatch.setenv(L.ENV_SWITCH, "0")
    argv = ["/opt/claude", "-p", "--resume", "sid-off", "--model", "claude-opus-5-5", "x"]
    out, env, info = L.route(argv, {"PATH": "/x"}, where="t", path=world["agy"], overlay=lambda e, w: None,
                             run_models=lambda b: (_ for _ in ()).throw(AssertionError("must not run agy models while off")))
    assert out[0].endswith("/bin/claude-agy") and out[1:] == argv[1:]
    assert env[L.CARRY_FROM_ENV] == "conv-off" and info["carry"] == "conv-off"
    plain = ["/opt/claude", "-p", "--resume", "claude-sid-2", "--model", "claude-opus-5-5", "x"]
    out2, env2, info2 = L.route(plain, {"PATH": "/x"}, where="t", path=world["agy"])
    assert out2 == plain and L.CARRY_FROM_ENV not in env2 and info2["leg"] == ""


# ───────────────────────── Shim (actually runs bin/claude-agy) ─────────────────────────
def _shim_env(w, agy, claude, **extra):
    env = dict(os.environ, ACCOUNT_FAILOVER="1", AGY_CLAUDE_LEG="1", AGY_AUTO_BIN=agy,
               HARNESS_AGY_CLAUDE_LEG_STATE=w["agy"], HARNESS_CLAUDE_API_LEG_STATE=w["api"],
               CLAUDE_API_FALLBACK="0", FAKE_AGY_LOG=str(w["tmp"] / "agy.log"),
               FAKE_CLAUDE_LOG=str(w["tmp"] / "claude.log"),
               **{L.REAL_CLAUDE_ENV: claude, L.SITE_ENV: "shim-test"})
    env.update(extra)
    return env


def _log(w, name):
    p = w["tmp"] / name
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


# Break: the prompt goes into agy's argv (Linux 128KB) / output is not claude's JSON shape / session_id is not the one the caller knows /
#        session not registered (next --resume does not recognize it).
def test_shim_runs_agy_with_prompt_on_stdin_and_speaks_claude_json(world):
    agy = _exe(world["tmp"], "agy", FAKE_AGY)
    claude = _exe(world["tmp"], "claude", FAKE_CLAUDE)
    body = "PROMPT-BODY-" + "z" * 50
    p = subprocess.run([_shim(world), "-p", "--model", "claude-opus-5-5", "--effort", "high",
                        "--output-format", "json", "--session-id", "sid-42", "--json-schema", "{}"],
                       input=body, text=True, capture_output=True, env=_shim_env(world, agy, claude), timeout=120)
    assert p.returncode == 0, p.stderr
    out = json.loads(p.stdout)
    assert out["result"] == "PONG" and out["session_id"] == "sid-42" and out["is_error"] is False
    assert out["structured_output"] == {"answer": "4"} and out["total_cost_usd"] == 0.0
    assert list(out["modelUsage"]) == ["claude-opus-5-5"]
    runs = [r for r in _log(world, "agy.log") if r["argv"][:1] != ["models"]]
    assert len(runs) == 1
    assert body not in " ".join(runs[0]["argv"]), "the prompt must not go into argv"
    assert json.loads(runs[0]["stdin"]) == {"event": "user", "message": {"content": body}}
    assert "claude-opus-5-5-high" in runs[0]["argv"]
    assert L.conv_lookup("sid-42", path=world["agy"]) == "conv-fake-1"
    assert _log(world, "claude.log") == []
    # Second round of the same session: registry recognizes it → --conversation
    p2 = subprocess.run([_shim(world), "-p", "--model", "claude-opus-5-5",
                         "--resume", "sid-42", "again"], text=True, capture_output=True,
                        env=_shim_env(world, agy, claude), timeout=120, stdin=subprocess.DEVNULL)
    assert p2.returncode == 0 and p2.stdout.strip() == "PONG", p2.stderr
    runs = [r for r in _log(world, "agy.log") if r["argv"][:1] != ["models"]]
    assert runs[-1]["argv"][runs[-1]["argv"].index("--conversation") + 1] == "conv-fake-1"


# Break: no immediate fallback when agy quota is exhausted (the caller gets a failure) / "exhausted" not recorded (hit again next time) / marker keys leak to the real claude on fallback.
def test_shim_falls_back_to_claude_when_agy_quota_is_exhausted(world):
    agy = _exe(world["tmp"], "agy", FAKE_AGY)
    claude = _exe(world["tmp"], "claude", FAKE_CLAUDE)
    p = subprocess.run([_shim(world), "-p", "--model", "claude-opus-5-5",
                        "--output-format", "json"], input="BODY-Q", text=True, capture_output=True,
                       env=_shim_env(world, agy, claude, FAKE_AGY_MODE="quota"), timeout=120)
    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout)["result"] == "from-claude"
    calls = _log(world, "claude.log")
    assert len(calls) == 1 and calls[0]["stdin"] == "BODY-Q" and calls[0]["leg"] == ""
    st = L.read(world["agy"])
    assert L.exhausted_until(st, 0, "claude_gpt") is not None        # Opus ran → recorded in the Claude group
    assert L.exhausted_until(st, 0, "gemini") is None                 # must not block the Gemini group
    assert "quota" in L.exhausted_why(st, "claude_gpt").lower()


# Break: on a machine that is not logged in, the shim runs a real `agy -p` (which hangs waiting for browser authorization) instead of falling back directly.
def test_shim_on_a_signed_out_machine_never_runs_agy_print(world):
    agy = _exe(world["tmp"], "agy", FAKE_AGY)
    claude = _exe(world["tmp"], "claude", FAKE_CLAUDE)
    p = subprocess.run([_shim(world), "-p", "--model", "claude-opus-5-5", "x"],
                       text=True, capture_output=True, stdin=subprocess.DEVNULL,
                       env=_shim_env(world, agy, claude, FAKE_AGY_MODE="signin"), timeout=120)
    assert p.returncode == 0 and "from-claude" in p.stdout
    assert [r["argv"][:1] for r in _log(world, "agy.log")] == [["models"]]
    assert L.read(world["agy"])["catalog"]["why"] == "not_logged_in"


# ───────────────────────── Context carry-over on engine switch (rules in lib/agentkit/enginecarry.py) ─────────────────────────
CLAUDE_TRANSCRIPT = "\n".join(json.dumps(x) for x in (
    {"type": "user", "uuid": "u1", "message": {"role": "user", "content": "CARRY-OPENING-ALPHA do ticket 42"}},
    {"type": "assistant", "uuid": "a1", "message": {"id": "m1", "role": "assistant", "content": [
        {"type": "text", "text": "CARRY-LAST-OMEGA tests are green"}]}},
)) + "\n"
AGY_TRANSCRIPT = "\n".join(json.dumps(x) for x in (
    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "<USER_REQUEST>\nAGY-OPEN-1\n</USER_REQUEST>"},
    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "AGY-WORK-DONE-7 pushed bug/42"},
)) + "\n"


def _claude_cfg(w, sid):
    """Fake claude config dir; the transcript is deliberately in **another** projects subdir (must be found by session id even when the cwd encoding does not match)."""
    d = w["tmp"] / "cfg" / "projects" / "-not-the-shim-cwd"
    d.mkdir(parents=True, exist_ok=True)
    (d / (sid + ".jsonl")).write_text(CLAUDE_TRANSCRIPT)
    return str(w["tmp"] / "cfg")


def _agy_home(w, conv):
    logs = w["tmp"] / "home" / ".gemini" / "antigravity-cli" / "brain" / conv / ".system_generated" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "transcript_full.jsonl").write_text(AGY_TRANSCRIPT)
    return str(w["tmp"] / "home")


# Break: when all subscriptions are exhausted and the pod's claude session moves to agy, context is still lost (only the "where to re-read" line) / excerpt not sent via stdin / prompt displaced by the excerpt.
def test_shim_carries_the_claude_session_into_the_new_agy_session(world):
    agy = _exe(world["tmp"], "agy", FAKE_AGY)
    claude = _exe(world["tmp"], "claude", FAKE_CLAUDE)
    env = _shim_env(world, agy, claude, CLAUDE_CONFIG_DIR=_claude_cfg(world, "sid-claude-1"),
                    **{L.FRESH_NOTE_ENV: "NOTE-REREAD-TASK "})
    p = subprocess.run([_shim(world), "-p", "--resume", "sid-claude-1", "--model",
                        "claude-opus-5-5", "--output-format", "json"], input="TURN-PROMPT keep going", text=True,
                       capture_output=True, env=env, timeout=120, cwd=str(world["tmp"]))
    assert p.returncode == 0, p.stderr
    runs = [r for r in _log(world, "agy.log") if r["argv"][:1] != ["models"]]
    assert len(runs) == 1 and "--conversation" not in runs[0]["argv"]
    body = json.loads(runs[0]["stdin"])["message"]["content"]
    assert "CARRY-OPENING-ALPHA" in body and "CARRY-LAST-OMEGA" in body and "sid-claude-1" in body
    assert body.endswith("TURN-PROMPT keep going") and "NOTE-REREAD-TASK" not in body
    assert _log(world, "claude.log") == []


# Break: when the claude transcript cannot be found, no fallback to old behavior (the "where to re-read" line missing / the shim blows up).
def test_shim_falls_back_to_the_reread_note_when_the_claude_transcript_is_missing(world):
    agy = _exe(world["tmp"], "agy", FAKE_AGY)
    claude = _exe(world["tmp"], "claude", FAKE_CLAUDE)
    (world["tmp"] / "empty-home").mkdir()      # home dir must exist (`agy models` runs under ~), just without any transcripts
    env = _shim_env(world, agy, claude, CLAUDE_CONFIG_DIR=str(world["tmp"] / "empty-cfg"),
                    HOME=str(world["tmp"] / "empty-home"), **{L.FRESH_NOTE_ENV: "NOTE-REREAD-TASK "})
    p = subprocess.run([_shim(world), "-p", "--resume", "sid-gone", "--model",
                        "claude-opus-5-5"], input="TURN-PROMPT", text=True, capture_output=True, env=env, timeout=120)
    assert p.returncode == 0, p.stderr
    runs = [r for r in _log(world, "agy.log") if r["argv"][:1] != ["models"]]
    assert len(runs) == 1, p.stderr
    assert json.loads(runs[0]["stdin"])["message"]["content"] == "NOTE-REREAD-TASK TURN-PROMPT"


# Break: after route decided "agy session cannot be resumed", the new claude session lacks the agy session's context / the prompt or `--resume <agy>` is still in argv /
#        the shim touches agy again / marker keys leak to the real claude.
def test_shim_carry_from_leg_opens_claude_with_the_agy_context_on_stdin(world):
    agy = _exe(world["tmp"], "agy", FAKE_AGY)
    claude = _exe(world["tmp"], "claude", FAKE_CLAUDE)
    env = _shim_env(world, agy, claude, HOME=_agy_home(world, "conv-7"), **{L.CARRY_FROM_ENV: "conv-7"})
    p = subprocess.run([_shim(world), "-p", "--resume", "sid-7", "--model",
                        "claude-opus-5-5", "--output-format", "json", "POSITIONAL PROMPT BODY here"],
                       text=True, capture_output=True, env=env, timeout=120, stdin=subprocess.DEVNULL)
    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout)["result"] == "from-claude"
    calls = _log(world, "claude.log")
    assert len(calls) == 1
    assert calls[0]["argv"] == ["-p", "--model", "claude-opus-5-5", "--output-format", "json"]
    assert "AGY-WORK-DONE-7" in calls[0]["stdin"] and "conv-7" in calls[0]["stdin"]
    assert calls[0]["stdin"].endswith("POSITIONAL PROMPT BODY here")
    assert calls[0]["carry"] == "" and calls[0]["leg"] == ""
    assert _log(world, "agy.log") == []


# Break: when agy hits its quota on the spot and falls back to claude (resuming an agy session), context is lost / `--resume <agy session>` is still sent to claude.
def test_shim_quota_fallback_on_an_agy_session_carries_its_context(world):
    agy = _exe(world["tmp"], "agy", FAKE_AGY)
    claude = _exe(world["tmp"], "claude", FAKE_CLAUDE)
    L.record_conv("sid-q", "conv-7", where="t", path=world["agy"])
    env = _shim_env(world, agy, claude, HOME=_agy_home(world, "conv-7"), FAKE_AGY_MODE="quota")
    p = subprocess.run([_shim(world), "-p", "--resume", "sid-q", "--model",
                        "claude-opus-5-5"], input="B2-PROMPT body", text=True, capture_output=True, env=env,
                       timeout=120)
    assert p.returncode == 0, p.stderr
    calls = _log(world, "claude.log")
    assert len(calls) == 1 and "--resume" not in calls[0]["argv"]
    assert "AGY-WORK-DONE-7" in calls[0]["stdin"] and calls[0]["stdin"].endswith("B2-PROMPT body")


# Break: session registration moved back to "record after completion" — agy has no turn cap, so if this round is killed by the caller's wall clock nothing is registered,
#        and the caller's next `--resume` of its id cannot continue that agy session (added after a full-suite failure on landing; the premise for the `--max-turns` exemption).
def test_shim_registers_the_agy_session_before_the_turn_finishes(world):
    import signal
    import time
    agy = _exe(world["tmp"], "agy", FAKE_AGY)
    claude = _exe(world["tmp"], "claude", FAKE_CLAUDE)
    release = world["tmp"] / "release"
    p = subprocess.Popen([_shim(world), "-p", "--model", "claude-opus-5-5",
                          "--session-id", "sid-hang", "x"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True,
                         env=_shim_env(world, agy, claude, FAKE_AGY_MODE="hang", FAKE_AGY_RELEASE=str(release)))
    try:
        deadline = time.time() + 60
        while time.time() < deadline and not L.conv_lookup("sid-hang", path=world["agy"]) and p.poll() is None:
            time.sleep(0.2)
        assert p.poll() is None, "fake agy should still be running after reporting the session (this test needs \"mid-run\")"
        assert L.conv_lookup("sid-hang", path=world["agy"]) == "conv-fake-1"
    finally:
        release.write_text("go")
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        p.wait(timeout=30)


# Break: a stream-json caller (watcher) does not get the init / assistant / result parts (the line carrying session_id is missing).
def test_claude_stream_shape_for_stream_json_callers():
    lines = []
    cs = SH.ClaudeStream("stream-json", session_key="", model="claude-opus-5-5", write=lines.append)
    for ev in ({"event": "init", "conversation_id": "c1", "init": {"cwd": "/w"}},
               {"event": "step_update", "step_update": {"conversation_id": "c1", "step_index": 0, "state": "DONE",
                                                        "step_type": "user_input"}},
               {"event": "step_update", "step_update": {"conversation_id": "c1", "step_index": 1, "state": "DONE",
                                                        "step_type": "agent_response", "text_delta": "hi"}},
               {"event": "result", "result": {"conversation_id": "c1", "status": "SUCCESS", "response": "hi"}}):
        cs.feed(json.dumps(ev))
    from model_accounts import agyauto
    cs.finish(agyauto.AgyResult(ok=True, rc=0), "claude-opus-5-5-high")
    objs = [json.loads(x) for x in lines]
    assert [o["type"] for o in objs] == ["system", "assistant", "result"]
    assert all(o["session_id"] == "c1" for o in objs)
    assert objs[1]["message"]["content"] == [{"type": "text", "text": "hi"}]


