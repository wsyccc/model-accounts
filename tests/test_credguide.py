# -*- coding: utf-8 -*-
"""Step-by-step Lark guide when a credential is about to expire / has expired (added 2026-10-25).

Under test: `model_accounts/credguide.py` (text), `guide` in `model_accounts/authalert.deliver/notify` (channel), wiring at the alert sites
(`tokencli.run_check` / `codexauth.alert`). Expected values are hand-written; all outbound sends are injected fake bark / fake send; the host outlet is `fakehost.FakeNotifier`
(fleet repo-root table = `FLEET` below). Pool repo (moved 2026-11-30): the Figma alert site (`figmax.cli._notify`) and `figmax`'s commands
belong to dev-harness, so those two locks stay there; "commands in the guide are real verbs" is now checked against the pool's own `tokencli` / `codexcli` parsers.
Each test states which production change turns it red.
"""
from __future__ import annotations

import os
import sys

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_LIB = os.path.join(_REPO, "src")
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

from model_accounts import authalert as AA  # noqa: E402
from model_accounts import codexauth as A  # noqa: E402
from model_accounts import token as T  # noqa: E402
from model_accounts import tokencli as C  # noqa: E402
from model_accounts import tokenhealth as H  # noqa: E402
from model_accounts import tokenstore as S  # noqa: E402
from model_accounts import credguide as CG  # noqa: E402
from model_accounts import codexcli as CC  # noqa: E402
import fakehost  # noqa: E402

FLEET = {"mac": "/fake/mac/agent-dev-harness", "server": "/fake/server/agent-dev-harness", "rusty": "/fake/rusty/agent-dev-harness"}
#: The six sections, hand-written (as required: which credential, which machine detected it, where to get a new one, which command on which machine, where to paste, what happens after pasting)
T0 = 1_800_000_000.0
SIX = ("Which credential", "Detected on", "Where to get a new one", "Which command on which machine", "Where to paste", "What happens after pasting")


@pytest.fixture(autouse=True)
def _iso(monkeypatch, tmp_path):
    monkeypatch.setenv(T.ENV_FALLBACK, "off")
    monkeypatch.setenv(T.ENV_ALERT_STATE, str(tmp_path / "alerts.json"))
    monkeypatch.delenv(S.ENV_SWITCH, raising=False)
    monkeypatch.delenv("HARNESS_PROBE_SANDBOX", raising=False)
    fakehost.provide(monkeypatch, notifier=fakehost.FakeNotifier(fleet=FLEET))


class _Bark:
    def __init__(self, ok=True):
        self.ok, self.calls = ok, []

    def __call__(self, title, body, *, group):
        self.calls.append({"title": title, "body": body, "group": group})
        return {"ok": True} if self.ok else {"ok": False, "reason": "bark-server rejected (test)"}


def _six_in_order(text):
    pos = [text.find("%d) **%s**" % (i + 1, t)) for i, t in enumerate(SIX)]
    assert all(p >= 0 for p in pos) and pos == sorted(pos), (pos, text)


# ───────────────────────── Text ─────────────────────────
@pytest.mark.parametrize("make", [
    lambda: CG.claude_guide(["claude_all"], machine="server", state="daily health check judged the credential invalid"),
    lambda: CG.codex_guide(["codex_a"], machine="rusty", state="the NAS copy is invalid"),
    lambda: CG.figma_guide(machine="server", state="Figma token expires within 7 days", steps=["open some page", "tick scope"],
                           cmd="bin/figmax token put --expires-days 90"),
])
def test_every_guide_has_the_six_sections_in_order(make):
    """Break: a required section is missing / out of order."""
    _six_in_order(make())


def test_claude_guide_names_account_machine_command_and_where_to_paste():
    """Break: command not on mac (needs a browser) / no cd to repo root / does not say which account to authorize with / does not say where to paste / only one command for several accounts."""
    g = CG.claude_guide(["claude", "claude_all"], machine="server", state="daily health check judged the credential invalid")
    assert "account claude / claude_all" in g and "server" in g
    assert "mac terminal (paste and run): `cd /fake/mac/agent-dev-harness && bin/account-token mint claude`" in g
    assert "`cd /fake/mac/agent-dev-harness && bin/account-token mint claude_all`" in g
    assert "alex@example.com" in g and "alex@acme.example" in g          # accounts required by model_accounts.identity (hand-written)
    assert "paste it and press Enter" in g and "write it to the NAS" in g and "pull it automatically on their next tick" in g


def test_codex_guide_says_no_paste_and_gives_the_device_auth_way():
    g = CG.codex_guide(["codex_a"], machine="rusty", state="the NAS copy is invalid")
    assert "`cd /fake/mac/agent-dev-harness && bin/account-token codex login codex_a`" in g
    assert "No pasting needed" in g and "bin/account-token codex login codex_a --device-auth" in g
    assert "alex.personal@example.com" in g and "verifies the login email" in g


def test_guide_refuses_unknown_kind_and_missing_account():
    with pytest.raises(ValueError):
        CG.guide("nope", machine="m", state="s", paste_line=lambda c, on=None: c)
    with pytest.raises(ValueError):
        CG.guide(CG.KIND_CLAUDE, accounts=[], machine="m", state="s", paste_line=lambda c, on=None: c)


@pytest.mark.parametrize("argv", [
    ["bin/account-token", "mint", "claude_all"],
    ["bin/account-token", "put", "claude_all"],
    ["bin/account-token", "codex", "login", "codex_a"],
    ["bin/account-token", "codex", "login", "codex_a", "--device-auth"],
])
def test_commands_in_the_guides_are_real_verbs(argv):
    """Every command in the guides is really accepted by the CLI (the host's `bin/account-token` forwards to this package's `tokencli.main`, the `codex` group to `codexcli`;
    here both parsers are used to parse only, not execute). Break: a verb / flag is renamed but the guide still shows the old one (the owner copies it -> error). Expected commands are hand-written in the parameter table."""
    rest = argv[1:]
    if rest[0] == "codex":
        CC.build_parser().parse_args(rest[1:])
    else:
        C.build_parser().parse_args(rest)


def test_guides_use_exactly_those_commands():
    assert CG.CMD_CLAUDE_MINT.format(acct="x") == "bin/account-token mint x"
    assert CG.CMD_CLAUDE_PUT.format(acct="x") == "bin/account-token put x"
    assert CG.CMD_CODEX_LOGIN.format(acct="x") == "bin/account-token codex login x"
    assert CG.CMD_CODEX_LOGIN_DEVICE.format(acct="x") == "bin/account-token codex login x --device-auth"


# ───────────────────────── Channel ─────────────────────────
def test_deliver_with_guide_pushes_bark_and_sends_the_guide_to_lark_once():
    """Break: no guide sent once Bark succeeds (the owner wants the Lark guide) / the Lark message repeats the alert body / Bark does not point to Lark."""
    bark, sent = _Bark(), []
    res = AA.deliver("T", "alert body", send=sent.append, bark=bark, guide="GUIDE-TEXT")
    assert res["ok"] and res["via"] == "bark+lark"
    assert len(bark.calls) == 1 and AA.GUIDE_POINTER in bark.calls[0]["body"]
    assert sent == ["T\n\nGUIDE-TEXT"]


def test_deliver_with_guide_when_bark_fails_is_one_lark_message():
    """Break: two Lark messages when Bark failed (one alert, one guide) / guide lost."""
    bark, sent = _Bark(ok=False), []
    res = AA.deliver("T", "alert body", send=sent.append, bark=bark, guide="GUIDE-TEXT")
    assert res["ok"] and res["via"] == "lark" and len(sent) == 1
    assert "alert body" in sent[0] and "GUIDE-TEXT" in sent[0] and "Bark push failed" in sent[0]


def test_deliver_without_guide_is_unchanged():
    bark, sent = _Bark(), []
    assert AA.deliver("T", "x", send=sent.append, bark=bark)["via"] == "bark" and sent == []
    assert AA.GUIDE_POINTER not in bark.calls[0]["body"]


def test_guide_lark_failing_after_bark_still_counts_as_delivered():
    """Alert reached the phone = delivered (never resend the whole alert as a failure); a failed guide only leaves a stderr line."""
    def boom(_text):
        raise RuntimeError("lark down")
    res = AA.deliver("T", "x", send=boom, bark=_Bark(), guide="G")
    assert res["ok"] and res["via"] == "bark" and "guide not sent" in res["reason"]


def test_notify_throttles_the_guide_with_the_alert(tmp_path):
    """Second time for the same key within the throttle: neither Bark nor guide is sent. Break: the guide spams on its own."""
    bark, sent = _Bark(), []
    p = str(tmp_path / "st.json")
    assert AA.notify("k1", "T", "x", send=sent.append, bark=bark, guide="G", path=p, now=T0)
    assert not AA.notify("k1", "T", "x", send=sent.append, bark=bark, guide="G", path=p, now=T0 + 1)
    assert len(bark.calls) == 1 and sent == ["T\n\nG"]


# ───────────────────────── Wiring at the three alert sites ─────────────────────────
def test_codex_relogin_alert_carries_the_guide_and_others_do_not():
    """The re-login kinds (RELOGIN_KINDS) carry a guide; local expiry (fixable by pull) does not. Break: wiring missing / telling the owner to log in for something pull can fix."""
    bark, sent = _Bark(), []
    dead = A.CodexAuthMissing("codex", "refresh rejected", machine="server", where="codex-auth-refresh", kind="store_dead",
                              store_dead=True)
    assert A.alert(dead, send=sent.append, bark=bark, now=T0)
    assert len(sent) == 1 and "Step-by-step guide · codex account (account codex)" in sent[0] and "codex login codex" in sent[0]
    bark2, sent2 = _Bark(), []
    exp = A.CodexAuthMissing("codex_a", "local copy expired", machine="rusty", where="codex-auth-pull", kind="expired")
    assert A.alert(exp, send=sent2.append, bark=bark2, now=T0 + 10)
    assert sent2 == [] and len(bark2.calls) == 1

