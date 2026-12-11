# -*- coding: utf-8 -*-
"""agy family account picking (`src/model_accounts/agypool.py`; manual `docs/design/legs.md` §8). Fake `/usage` results, throwaway fake keys; never starts agy, no network.
Expected values are hand-written. Each test states which production change would turn it red (Break: …).
"""
from __future__ import annotations

import json
import os
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(_REPO, "src"), os.path.join(_REPO, "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from model_accounts import agypool as G  # noqa: E402
from model_accounts import apikeys as K  # noqa: E402
from model_accounts import codexpool as P  # noqa: E402

NOW = 1_900_000_000.0
FAKE = "AIza" + "Kq4" * 12
NO_MIRROR = {"ok": False, "lots": [], "spends": [], "age_s": None, "why": "test"}


def _usage(gemini_week=40.0, gemini_5h=10.0, claude_week=100.0, reset=NOW + 3600):
    return {"ok": True, "error": "", "readings": [
        {"window": "7d@gemini", "used_pct": gemini_week, "resets_at": reset + 86400},
        {"window": "5h@gemini", "used_pct": gemini_5h, "resets_at": reset},
        {"window": "7d@claude_gpt", "used_pct": claude_week, "resets_at": reset}]}


def _pick(usage, **kw):
    kw.setdefault("allow_paid", True)
    return G.pick(caller="t", now=NOW, usage=usage, key_fetch=lambda row: kw.pop("_key", FAKE),
                  key_state=kw.pop("key_state", {}), mirror=kw.pop("mirror", NO_MIRROR), **kw)


# Break: uses the key while the Gemini group is not full (wasted money) / treats unreadable quota as exhausted and uses the key / looks only at the Claude group (that is agy's bundled Opus, not handled here).
def test_login_first_unless_the_gemini_group_is_full():
    c = _pick(_usage())
    assert (c.account, c.tier, c.env) == ("agy:google", P.TIER_SUB, {"GEMINI_API_KEY": ""})
    c = _pick({"ok": False, "readings": [], "error": "agy not installed"})
    assert c.tier == P.TIER_SUB and "unreadable" in c.why
    c = _pick(_usage(gemini_5h=100.0))
    assert (c.account, c.tier) == ("agy-api:gemini", P.TIER_PAID)
    assert c.full_env() == {"GEMINI_API_KEY": FAKE} and FAKE not in json.dumps(c.public())


# Break: uses the key when paid usage is not allowed / waits until a time other than the Gemini group's reset / does not say how to store a missing key.
def test_wait_when_login_is_full_and_paid_is_not_allowed():
    w = _pick(_usage(gemini_week=100.0), allow_paid=False)
    assert isinstance(w, P.Wait) and w.until == NOW + 3600 + 86400 and w.reasons["agy-api:gemini"] == "caller does not allow paid usage"
    w = G.pick(caller="t", now=NOW, usage=_usage(gemini_5h=100.0), allow_paid=True, key_fetch=lambda row: "",
               key_state={}, mirror=NO_MIRROR)
    assert isinstance(w, P.Wait) and "put-key" in w.reasons["agy-api:gemini"]


# Break: soon-to-expire gift credit is not ranked ahead of login / `no_keys` has no effect.
def test_promoted_gift_goes_before_login():
    lot = {"account": "agy-api:gemini", "lot": "g", "credit_kind": "gift", "status": "active", "currency": "USD",
           "balance": 100.0, "amount": 300.0, "expires_at": NOW + 5 * 86400, "starts_at": NOW - 85 * 86400,
           "reported_at": NOW - 3600}
    mirror = {"ok": True, "lots": [lot], "spends": [], "age_s": 1, "why": ""}
    c = _pick(_usage(), mirror=mirror, allow_paid=False)
    assert c.tier == P.TIER_PAID and c.promoted
    assert _pick(_usage(), mirror=mirror, no_keys=True).tier == P.TIER_SUB


# Break: an out-of-money key is not recorded (the next run hits it again) / a login-slot failure is charged to the key.
def test_report_marks_only_the_key(tmp_path, monkeypatch):
    monkeypatch.setenv(K.STATE_ENV, str(tmp_path / "k.json"))
    assert G.report("agy:google", "limited", now=NOW)["action"] == "none"
    got = G.report("agy-api:gemini", "limited", text="HTTP 402 Payment Required", now=NOW, key_fetch=lambda r: FAKE)
    assert got["action"] == K.ST_ACCOUNT_LIMIT
    assert "limit reached" in K.blocked("agy-api:gemini", now=NOW + 1, state=K.load())
    assert G.report("agy-api:gemini", "ok", now=NOW + 2, key_fetch=lambda r: FAKE)["action"] == "cleared"


# Break: passes GEMINI_API_KEY from env to agy when reading the login quota (agy then runs under the key identity and `/usage` exits 2 — pitfall agy-usage-exits-2-under-gemini-api-key).
def test_read_usage_strips_the_gemini_key(monkeypatch):
    from model_accounts import agyauto
    monkeypatch.setattr(agyauto, "agy_binary", lambda explicit="": "/bin/agy")
    monkeypatch.setenv("GEMINI_API_KEY", FAKE)
    seen = []

    def runner(argv, env):
        seen.append((list(argv), dict(env)))
        return {"rc": 2, "stdout": "", "stderr": "x"}
    got = G.read_usage(runner=runner)
    assert got["ok"] is False and seen[0][0][1:3] == ["-p", "/usage"] and "GEMINI_API_KEY" not in seen[0][1]

