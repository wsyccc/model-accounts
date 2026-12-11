# -*- coding: utf-8 -*-
"""Statusline fallback push (C4) + installer (`src/model_accounts/statusline.py`; spec `docs/design/quota.md` §8).

Fake token (throwaway string), temp config directories; never starts claude, never touches the network. Expected values written by hand. Each case names "which production change turns it red" (Break: ...).
"""
from __future__ import annotations

import io
import json
import os
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(_REPO, "src"), os.path.join(_REPO, "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import ledgerkit  # noqa: E402
from model_accounts import statusline as S  # noqa: E402
from model_accounts import token as T  # noqa: E402

NOW = 1_900_000_000.0
TOK = "sk-ant-oat01-" + "Zq" * 40          # throwaway fake setup-token
PAYLOAD = {"model": {"display_name": "Opus"},
           "rate_limits": {"five_hour": {"used_percentage": 12.5, "resets_at": NOW + 3600},
                           "seven_day": {"used_percentage": 42, "resets_at": "2030-03-20T00:00:00Z"}}}


# Break: the reader accepts non-finite / out-of-range numbers (the exporter would crash converting times) / ISO times unparseable / our own line is not "[model] 5h N% | 7d M%".
def test_clean_limits_and_own_line():
    got = S.clean_limits(PAYLOAD["rate_limits"])
    assert got == {"five_hour": {"used_percentage": 12.5, "resets_at": NOW + 3600},
                   "seven_day": {"used_percentage": 42.0, "resets_at": 1_900_195_200.0}}
    assert S.clean_limits({"five_hour": {"used_percentage": float("nan")}, "seven_day": {"used_percentage": 2000}}) == {}
    assert S.clean_limits({"seven_day": {"used_percentage": 1, "resets_at": 1e99}}) == {
        "seven_day": {"used_percentage": 1.0, "resets_at": None}}
    assert S.own_line(PAYLOAD) == "[Opus] 5h 12% | 7d 42%"
    assert S.own_line({}) == "[Claude]"


# Break: a session with a setup-token identified by directory / login identity (it spends the token account's quota, design §13.4) / an API-key session counted as a subscription account /
# guessing an account when unrecognized.
def test_identify_prefers_the_token_and_never_guesses():
    fps = {T.fingerprint(TOK): "claude"}
    assert S.identify({"CLAUDE_CODE_OAUTH_TOKEN": TOK}, token_accounts=fps, login_email=lambda: "alex@acme.example") == (
        "claude", "token:" + T.fingerprint(TOK)[:8], "")
    name, _p, why = S.identify({"CLAUDE_CODE_OAUTH_TOKEN": TOK + "x"}, token_accounts=fps, login_email=lambda: "")
    assert name == "" and "belongs to no account on this machine" in why
    assert S.identify({"ANTHROPIC_API_KEY": "k"}, token_accounts=fps, login_email=lambda: "")[0] == ""
    assert S.identify({}, token_accounts=fps, login_email=lambda: "Alex@Acme.example") == (
        "claude_all", "login:alex@acme.example", "")
    assert S.identify({}, token_accounts=fps, login_email=lambda: "nobody@x.io")[0] == ""
    assert S.identify({}, token_accounts=fps, login_email=lambda: "")[0] == ""


# Break: appends a record on every render (the statusline floods the queue) / changed numbers not recorded / source not C4 / wrong account id.
def test_ship_records_c4_only_when_due(tmp_path):
    env = {"CLAUDE_CONFIG_DIR": str(tmp_path / ".claude_all"), "CLAUDE_CODE_OAUTH_TOKEN": TOK}
    ident = lambda: ("claude", "token:abcd1234", "")       # noqa: E731
    assert S.ship(PAYLOAD, env, now=NOW, ident=ident) == "recorded"
    recs = ledgerkit.outbox_records()
    assert [(r["account"], r["window"], r["source"], r["used_pct"], r["caller"]) for r in recs] == [
        ("claude:claude", "5h", "C4", 12.5, "statusline"), ("claude:claude", "7d", "C4", 42.0, "statusline")]
    assert TOK not in json.dumps(recs)
    assert S.ship(PAYLOAD, env, now=NOW + 10, ident=ident) == "not_due"
    moved = json.loads(json.dumps(PAYLOAD))
    moved["rate_limits"]["five_hour"]["used_percentage"] = 13
    assert S.ship(moved, env, now=NOW + 20, ident=ident) == "recorded"
    assert S.ship(moved, env, now=NOW + 20 + S.KEEPALIVE_S, ident=ident) == "recorded"     # unchanged, but a periodic record is added
    assert S.ship(moved, env, now=NOW + 5, ident=ident) == "not_due"                       # a late, older render
    assert S.ship({"model": {}}, env, now=NOW + 999, ident=ident) == "no_rate_limits"
    assert S.ship(PAYLOAD, dict(env, CLAUDE_CODE_OAUTH_TOKEN="other"), now=NOW + 30,
                  ident=lambda: ("", "", "unrecognized")) == "unidentified"
    assert len(ledgerkit.outbox_records()) == 6


# Break: the original command's output not shown verbatim / statusline blank when the original command fails / a recording exception breaks the statusline / rc not 0.
def test_main_shows_inner_output_and_never_breaks(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / ".claude"))
    out = io.StringIO()
    rc = S.main(["--inner", "cat >/dev/null; printf 'inner-line'"], stdin=io.StringIO(json.dumps(PAYLOAD)), stdout=out,
                env={"CLAUDE_CONFIG_DIR": str(tmp_path / ".claude")}, clock=lambda: NOW)
    assert rc == 0 and out.getvalue() == "inner-line"
    out = io.StringIO()
    assert S.main(["--inner", "exit 3"], stdin=io.StringIO(json.dumps(PAYLOAD)), stdout=out, env={}, clock=lambda: NOW) == 0
    assert out.getvalue() == "[Opus] 5h 12% | 7d 42%\n"

    def boom(*a, **kw):
        raise RuntimeError("ledger down")
    monkeypatch.setattr(S, "ship", boom)
    out = io.StringIO()
    assert S.main([], stdin=io.StringIO("not json"), stdout=out, env={}, clock=lambda: NOW) == 0
    assert out.getvalue() == "[Claude]\n"


# Break: install not idempotent (re-run wraps twice) / original command lost / uninstall does not restore the original command / changes without a backup / Gideon's push not recognized (--unwrap-gideon).
def test_install_wraps_is_idempotent_backs_up_and_uninstalls(tmp_path):
    cfg = tmp_path / ".claude_all"
    cfg.mkdir()
    (cfg / "settings.json").write_text(json.dumps({"model": "x", "statusLine": {"type": "command",
                                                                              "command": "bash ~/usage-wrapper.sh"}}))
    cmd = "/r/bin/model-accounts quota statusline"
    got = S.install(str(cfg), cmd, now=NOW)
    assert got["changed"] and got["backup"].startswith(str(cfg / "settings.json.bak-model-accounts-"))
    want = "/r/bin/model-accounts quota statusline --inner 'bash ~/usage-wrapper.sh'"
    assert json.loads((cfg / "settings.json").read_text())["statusLine"]["command"] == want
    assert json.loads((cfg / "settings.json").read_text())["model"] == "x"
    assert S.install(str(cfg), cmd, now=NOW + 1)["changed"] is False
    back = S.install(str(cfg), cmd, uninstall=True, now=NOW + 2)
    assert back["changed"] and json.loads((cfg / "settings.json").read_text())["statusLine"]["command"] == \
        "bash ~/usage-wrapper.sh"
    gid = "python3 /g/claude_statusline.py --host mac --ship ssh:server --inner 'bash ~/usage-wrapper.sh'"
    new, info = S.plan_settings({"statusLine": {"type": "command", "command": gid}}, cmd)
    assert info["after"] == cmd + " --inner " + "'" + gid.replace("'", "'\"'\"'") + "'"      # out of the box: the whole Gideon command is wrapped as the original command
    new, info = S.plan_settings({"statusLine": {"type": "command", "command": gid}}, cmd, unwrap_gideon=True)
    assert info["after"] == want
    assert S.install(str(tmp_path / "missing"), cmd)["problem"] == "no such config directory"
    fresh = tmp_path / ".claude"
    fresh.mkdir()
    assert S.install(str(fresh), cmd, now=NOW)["changed"] and json.loads((fresh / "settings.json").read_text()) == {
        "statusLine": {"type": "command", "command": cmd}}


# Break: after we were installed first (wrapping Gideon's push), `--unwrap-gideon` cannot remove the Gideon layer (the migration path in the docs would not work).
def test_unwrap_gideon_after_ours_is_installed():
    cmd = "/r/bin/model-accounts quota statusline"
    gid = "python3 /g/claude_statusline.py --host mac --ship ssh:server --inner 'bash ~/usage-wrapper.sh'"
    new, info = S.plan_settings({"statusLine": {"type": "command", "command": gid}}, cmd)
    new2, info2 = S.plan_settings(new, cmd, unwrap_gideon=True)
    assert info2["changed"] and info2["after"] == cmd + " --inner 'bash ~/usage-wrapper.sh'"

