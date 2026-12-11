# -*- coding: utf-8 -*-
"""Shadow writes: at the same moment each observation point writes local state, the same fact also goes into the ledger outbox, recording the right facts (spec `docs/design/ledger.md` §3).

Each case names "which production change turns it red" (Break: ...). Expected values written by hand; everything outbound is fake (quota requests stubbed, fake notification exit).
The outbox lives in this test's own temp directory (conftest pins `MODEL_ACCOUNTS_LEDGER_DIR`).
"""
from __future__ import annotations

import json
import os
import sys
import time

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(_REPO, "src"), os.path.join(_REPO, "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import fakehost  # noqa: E402
import ledgerkit  # noqa: E402
from model_accounts import agyleg as AG  # noqa: E402
from model_accounts import apileg as AL  # noqa: E402
from model_accounts import authalert as AA  # noqa: E402
from model_accounts import balance as B  # noqa: E402
from model_accounts import codexauto as CA  # noqa: E402
from model_accounts import codexquota as CQ  # noqa: E402
from model_accounts import failover as F  # noqa: E402
from model_accounts import ledger as L  # noqa: E402
from model_accounts import ledgermirror as M  # noqa: E402
from model_accounts import token as T  # noqa: E402

_FIX = os.path.join(_REPO, "tests", "fixtures", "quota_headers")
TOKEN = "sk-ant-oat01-" + "Z" * 60          # fake token, never goes on the network
FUT = 2_000_000_000.0                       # year 2033, always in the future


def _fx(name):
    with open(os.path.join(_FIX, name), encoding="utf-8") as fh:
        return json.load(fh)


REJ = _fx("sample-claude_all-429-rejected.json")
OK = _fx("sample-claude-200-allowed_warning.json")


def _kinds(recs):
    return [(r["kind"], r["account"], r.get("state") or r.get("window") or r.get("evidence") or r.get("name"))
            for r in recs]


# ───────────────────────── Claude quota-header probe ─────────────────────────
# Break: the probe really sent a request but did not shadow-write / the raw token written into the ledger / a cache hit also recorded (that is not a new observation).
def test_balance_probe_records_readings_and_the_server_verdict_without_the_token(monkeypatch):
    monkeypatch.setattr(B, "_quota_request", lambda account, token, **kw: {
        "http_status": 429, "headers": REJ["headers"], "body": "", "error": ""})
    B._probe_quota("claude_all", TOKEN, reply_probe=True, session_max=95, week_max=97, model="high", timeout=5,
                   usage_cache=None, ttl=0, now=0)
    recs = ledgerkit.outbox_records()
    assert sorted(_kinds(recs)) == [("limit", "claude:claude_all", "rate_limited"),
                                    ("quota", "claude:claude_all", "5h"), ("quota", "claude:claude_all", "7d")]
    lim = [r for r in recs if r["kind"] == "limit"][0]
    assert lim["fp"] == T.fingerprint(TOKEN)[:8] and lim["caller"] == "balance._probe_quota"
    blob = open(os.path.join(os.environ["MODEL_ACCOUNTS_LEDGER_DIR"], "outbox.jsonl"), encoding="utf-8").read()
    assert TOKEN not in blob and "sk-ant" not in blob
    cache = {"claude_all": {"unified": REJ["headers"], "http_status": 429, "ts": 100.0}}
    B._probe_quota("claude_all", TOKEN, reply_probe=False, session_max=95, week_max=97, model="high", timeout=5,
                   usage_cache=cache, ttl=60, now=130.0)
    assert len(ledgerkit.outbox_records()) == 3


# Break: wrong translation -- a server refusal recorded as allowed (or vice versa), until not taken from the quota-header reset time, 401 not recorded as auth failure, unreadable treated as allowed.
def test_claude_probe_translation():
    rej = M.claude_probe("claude_all", {"http_status": 429, "headers": REJ["headers"]}, token_fp="abcdef0123456789",
                         now=1793100000.0, caller="t")
    lim = [r for r in rej if r["kind"] == "limit"]
    assert [(r["state"], r["until"], r["until_source"], r["fp"]) for r in lim] == [
        ("rate_limited", 1793120400.0, "header", "abcdef01")]
    q = {r["window"]: r for r in rej if r["kind"] == "quota"}
    assert (q["7d"]["used_pct"], q["7d"]["resets_at"], q["5h"]["used_pct"]) == (100.0, 1793120400.0, 0.0)
    ok = M.claude_probe("claude", {"http_status": 200, "headers": OK["headers"]}, token_fp="", now=1793100000.0,
                        caller="t")
    assert [(r["kind"], r.get("evidence")) for r in ok if r["kind"] != "quota"] == [("clear", "probe")]
    assert M.claude_probe("claude", {"http_status": 401, "headers": {}}, token_fp="ab12cd34", now=1.0e9,
                          caller="t")[0]["state"] == "auth_failed"
    assert M.claude_probe("claude", {"http_status": None, "headers": {}}, token_fp="", now=1.0e9, caller="t") == []
    assert M.claude_probe("claude", {"http_status": 500, "headers": {}}, token_fp="", now=1.0e9, caller="t") == []
    odd = M.claude_probe("claude", {"http_status": 503, "headers": OK["headers"]}, token_fp="", now=1.0e9, caller="t")
    assert [r["kind"] for r in odd if r["kind"] != "quota"] == []          # non-2xx without refusal: undecidable, never treated as allowed


# Break: when the server does not return the 5h window for a Max account, that cell is written as 0 (design §13.3: record "no such window").
def test_a_window_the_server_does_not_send_is_recorded_as_unreadable_not_zero():
    hdr = {k: v for k, v in OK["headers"].items() if "-5h-" not in k}
    q = {r["window"]: r for r in M.claude_probe("claude", {"http_status": 200, "headers": hdr}, token_fp="",
                                                 now=1.0e9, caller="t") if r["kind"] == "quota"}
    assert q["5h"]["used_pct"] is None and q["5h"]["null_reason"] == M.NO_WINDOW_REASON


# ───────────────────────── rate-limit banner ─────────────────────────
# Break: a real run hit a rate limit without a shadow write; or a reset time is invented when unparseable (should be "until unknown").
def test_note_reset_records_the_banner_limit():
    st = {}
    F.note_reset(st, "claude", FUT, now=FUT - 600)
    F.note_reset(st, "claude_all", None, now=FUT - 600)
    got = [(r["account"], r["state"], r["until"], r["until_source"]) for r in ledgerkit.outbox_records()]
    assert got == [("claude:claude", "rate_limited", FUT, "banner"), ("claude:claude_all", "rate_limited", None, "")]


# Break: a recording failure raises into the switch path / changes the result of the local ledger (shadow writes must have zero behavior change).
def test_a_broken_outbox_never_changes_the_hot_path(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(L, "_warned", set())          # "say it once" is tracked per process: do not inherit earlier cases in the same worker
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    monkeypatch.setenv("MODEL_ACCOUNTS_LEDGER_DIR", str(blocker / "sub"))
    st = {}
    assert F.note_reset(st, "claude", FUT, now=FUT - 600) is True
    assert F.note_reset(st, "claude", FUT, now=FUT - 600) is True
    assert st[F.RESET_KEY] == {"claude": FUT}
    assert capsys.readouterr().err.count("ledger shadow write not persisted") == 1


# ───────────────────────── API-leg / agy-leg local state ─────────────────────────
# Break: apileg state read-modify-write no longer shadow-writes; or no clear recorded when a mark / cap is removed; or unchanged state recorded again;
# or exhaustion judged by caller thresholds in the probe (src=probe / recheck) also written as a limit (review M1: that is policy, not fact).
def test_apileg_state_changes_are_mirrored(tmp_path):
    p = str(tmp_path / "api.json")
    now = time.time()
    AL.update(lambda s: AL.mark(s, "claude", now=now, reset_at=now + 3600, why="weekly limit", src=AL.MARK_SRC_BANNER),
              path=p)
    AL.update(lambda s: AL.mark(s, "claude_all", now=now, reset_at=now + 600, why="95% > 90%", src=AL.MARK_SRC_PROBE),
              path=p)
    AL.update(lambda s: AL.note_api_limit(s, key_sha="ab12cd34", why="credit balance is too low", now=now), path=p)
    AL.update(lambda s: s.setdefault("probe", {}).update(claude=now), path=p)          # a change unrelated to the ledger: not recorded
    AL.update(lambda s: AL.clear(s, "claude"), path=p)
    AL.update(lambda s: s.pop("api_limit", None), path=p)
    got = [(r["kind"], r["account"], r.get("state") or r.get("evidence"), r.get("until"), r.get("fp"))
           for r in ledgerkit.outbox_records()]
    assert got == [("limit", "claude:claude", "rate_limited", now + 3600, ""),
                   ("limit", "claude-api:claude", "account_limit", now + AL.API_LIMIT_RECHECK_S, "ab12cd34"),
                   ("clear", "claude:claude", "recheck", None, None),
                   ("clear", "claude-api:claude", "recheck", None, None)]


# Break: a bad key not recorded as key_invalid / the key itself written as the fingerprint / sharing one cell with the account cap (clearing the cap would also clear the bad key; found in review).
def test_bad_key_is_recorded_in_its_own_scope(tmp_path, monkeypatch):
    monkeypatch.setattr(AL, "_alert", lambda *a, **k: False)
    p = str(tmp_path / "api.json")
    AL.mark_key_bad("ab12cd34", "Invalid API key", path=p)
    AL.update(lambda s: AL.note_api_limit(s, key_sha="ab12cd34", why="credit balance is too low", now=time.time()), path=p)
    AL.update(lambda s: s.pop("api_limit", None), path=p)
    AL.mark_key_bad("ef56ab78", "Invalid API key", path=p)
    got = [(r["kind"], r.get("scope") or r.get("scopes"), r.get("state") or r.get("evidence")) for r in ledgerkit.outbox_records()]
    assert got == [("limit", "key:ab12cd34", "key_invalid"), ("limit", "all", "account_limit"), ("clear", ["all"], "recheck"),
                   ("clear", ["key:ab12cd34"], "recheck"), ("limit", "key:ef56ab78", "key_invalid")]


# Break: agy-leg exhaustion / not-logged-in not recorded, or "not logged in" blocking the whole account (it is per machine), or logged-in not clearing this machine's cell.
def test_agy_state_changes_are_mirrored(tmp_path):
    p = str(tmp_path / "agy.json")
    until = AG.mark_exhausted("quota exceeded", path=p)
    AG.mark_not_logged_in("Please sign in", path=p)
    AG.update(lambda s: s.__setitem__("catalog", {"ok": True, "why": "", "models": ["x"], "bin": "/b", "at": time.time() + 1}),
              path=p)
    AG.clear_exhausted(path=p)
    got = [(r["kind"], r["account"], r.get("scope") or r.get("scopes"), r.get("state") or r.get("evidence"), r.get("until"))
           for r in ledgerkit.outbox_records()]
    assert got == [("limit", "agy:google", "all", "quota_exhausted", until),
                   ("limit", "agy:google", "host:fake-machine", "not_logged_in", None),
                   ("clear", "agy:google", ["host:fake-machine"], "catalog", None),
                   ("clear", "agy:google", ["all"], "recheck", None)]


# Break: per-group exhaustion not recorded / recorded as the whole-account (`all`) record -- the Gemini group hitting its cap would block agy-hosted Opus in the ledger;
#        one group succeeding clears the other groups' records too.
def test_agy_group_exhaustion_is_mirrored_with_family_scope(tmp_path):
    p = str(tmp_path / "agy.json")
    ug = AG.mark_exhausted("Individual quota reached", path=p, group="gemini")
    uc = AG.mark_exhausted("quota exceeded", path=p, group="claude_gpt")
    AG.clear_exhausted(path=p, group="claude_gpt")
    got = [(r["kind"], r["account"], r.get("scope") or r.get("scopes"), r.get("state") or r.get("evidence"), r.get("until"))
           for r in ledgerkit.outbox_records()]
    assert got == [("limit", "agy:google", "family:gemini", "quota_exhausted", ug),
                   ("limit", "agy:google", "family:claude_gpt", "quota_exhausted", uc),
                   ("clear", "agy:google", ["family:claude_gpt"], "recheck", None)]
    assert AG.exhausted_until(AG.read(p), time.time(), "gemini") == ug


# ───────────────────────── codex ─────────────────────────
# Break: codex cooldown / release not recorded; auth-type cooldown recorded as rate limit.
def test_codex_health_is_mirrored(tmp_path):
    root = str(tmp_path / "cx")
    now = time.time()
    CA._update_health("codex_a", limited_until=now + 600, reason="usage limit reached", root=root)
    CA._update_health("codex_b", limited_until=now + 600, reason="401 Unauthorized", root=root)
    CA._update_health("codex_a", limited_until=0, root=root)
    got = [(r["kind"], r["account"], r.get("state") or r.get("evidence"), r.get("until_source")) for r in ledgerkit.outbox_records()]
    assert got == [("limit", "codex:codex_a", "rate_limited", "cooldown"),
                   ("limit", "codex:codex_b", "auth_failed", "cooldown"),
                   ("clear", "codex:codex_a", "reply", None)]


# Break: zero-token quota reads not recorded / cache hits also recorded / unreadable written as 0 instead of "unreadable + reason" / window names not 5h / 7d.
def test_codex_quota_readings_are_mirrored(tmp_path):
    result = {"rateLimits": {"limitId": "codex", "primary": {"usedPercent": 12.5, "windowDurationMins": 300,
                                                              "resetsAt": FUT},
                             "secondary": {"usedPercent": 52, "windowDurationMins": 10080, "resetsAt": FUT + 1}}}
    reader = lambda home: {"ok": home.endswith("a"), "result": result, "error": "app-server timeout"}  # noqa: E731
    CQ.snapshot([("codex", "/h/a"), ("codex_b", "/h/b")], ttl=60, root=str(tmp_path), reader=reader)
    CQ.snapshot([("codex", "/h/a")], ttl=60, root=str(tmp_path), reader=reader)            # cache hit: not recorded
    got = sorted((r["account"], r["window"], r["used_pct"], r["null_reason"][:17]) for r in ledgerkit.outbox_records())
    assert got == [("codex:codex", "5h", 12.5, ""), ("codex:codex", "7d", 52.0, ""),
                   ("codex:codex_b", "all", None, "quota unreadable:")]


# ───────────────────────── usage / alerts ─────────────────────────
# Break: API-leg usage only goes into the host's old ledger, not the pool ledger (or a different uid, so replays are recorded twice).
def test_api_usage_is_mirrored_with_the_same_uid():
    assert AL.ledger_append({"kind": "cost", "usd": 0.12}, "api-uid-1", writer=lambda d, u: None) is True
    (r,) = ledgerkit.outbox_records()
    assert (r["kind"], r["account"], r["uid"], r["doc"]) == ("usage", "claude-api:claude", "api-uid-1",
                                                             {"kind": "cost", "usd": 0.12})


# Break: an alert actually sent leaves no event; or one not sent (throttled / send failed) is recorded as "sent".
def test_auth_alert_sent_is_an_event_only_when_delivered(tmp_path, monkeypatch):
    fakehost.provide(monkeypatch, notifier=fakehost.FakeNotifier())
    p = str(tmp_path / "alerts.json")
    assert AA.notify("k1", "claude account token invalid", "md", bark=lambda t, b, group: {"ok": True}, send=lambda t: True,
                     path=p, now=1.0e9) is True
    assert AA.notify("k1", "claude account token invalid", "md", bark=lambda t, b, group: {"ok": True}, send=lambda t: True,
                     path=p, now=1.0e9 + 1) is False
    assert AA.notify("k2", "x", "md", bark=lambda t, b, group: {"ok": False, "reason": "x"}, send=lambda t: False,
                     path=p, now=1.0e9) is False
    assert [(r["kind"], r["name"], r["detail"]["key"]) for r in ledgerkit.outbox_records()] == [
        ("event", "auth_alert.sent", "k1")]


# Break: truncating before redacting (the cut lands inside a key, the remaining body no longer looks like a key and enters the ledger verbatim -- found in review).
def test_a_key_cut_in_half_by_truncation_is_still_scrubbed(tmp_path):
    seg = "Ab3dEf7hJk9m" * 2                                      # 24-char segment: only the `sk-` rule recognizes it, the long-run rule does not
    key = "sk-ant-api03-" + "-".join([seg] * 8)
    # cut right after the last char of `sk-ant-api03-` (truncate-then-redact leaves a hyphenated body that no rule recognizes -> leak)
    CA._update_health("codex", limited_until=time.time() + 600, reason="x" * 50 + " " + key, root=str(tmp_path / "cx"))
    body = "Q9x" * 100
    AG.mark_exhausted("y" * 10 + " sk-ant-api03-" + body, path=str(tmp_path / "agy.json"))    # local state truncated to [-300:] first: the prefix is gone
    st = json.load(open(str(tmp_path / "agy.json"), encoding="utf-8"))
    assert "sk-ant" not in st["exhausted"]["why"]                     # precondition: the local copy already holds only the body
    blob = open(os.path.join(os.environ["MODEL_ACCOUNTS_LEDGER_DIR"], "outbox.jsonl"), encoding="utf-8").read()
    assert seg not in blob and "Q9xQ9xQ9xQ9xQ9xQ9xQ9xQ9xQ9xQ9xQ9" not in blob


def test_translators_ignore_nonsense_without_raising():
    """Break: the translation raises on bad input (the call site has `shadow` as a safety net, but that turns a real observation into stderr noise)."""
    assert M.claude_banner("", None, now=1.0e9, caller="t") == []
    assert M.codex_health("x", "abc", "", now=1.0e9, caller="t") == []
