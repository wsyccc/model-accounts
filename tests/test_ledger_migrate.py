# -*- coding: utf-8 -*-
"""`ledger migrate-local`: entries in local state files that have **not yet expired** are collected into the ledger, expired ones are dropped (`ledgermigrate.py`; spec `docs/design/ledger.md` §2 / §6).

Each case names "which production change turns it red" (Break: ...). State files are all written in this test's own temp directory (conftest pins each location env there); expected values written by hand.
"""
from __future__ import annotations

import json
import os
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(_REPO, "src"), os.path.join(_REPO, "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import ledgerkit  # noqa: E402
from model_accounts import ledgermigrate as MG  # noqa: E402

NOW = 1_900_000_000.0
_FIX = os.path.join(_REPO, "tests", "fixtures", "quota_headers")


def _write(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh)


def _seed(tmp_path):
    """Each state file gets one unexpired and one expired entry."""
    env = os.environ
    _write(env["HARNESS_CLAUDE_API_LEG_STATE"], {
        "marks": {"claude": {"at": NOW - 60, "reset_at": NOW + 3600, "recheck_at": NOW + 60, "why": "weekly", "src": "banner"},
                  "claude_all": {"at": NOW - 9000, "reset_at": NOW - 10, "recheck_at": NOW - 5, "why": "old", "src": "banner"},
                  "claude_x": {"at": NOW - 60, "reset_at": NOW + 3600, "recheck_at": NOW + 60, "why": "95%", "src": "probe"},
                  # written before v0.3.0 (no src): inferred from the raw why -- banner is collected, probe is not
                  # (the two `why` values below are legacy state data matched verbatim by `apileg.LEGACY_WHY_SRC`, so they stay Chinese)
                  "claude_old": {"at": NOW - 60, "reset_at": NOW + 1800, "recheck_at": NOW + 60, "why": "撞订阅额度 banner"},
                  "claude_oldp": {"at": NOW - 60, "reset_at": NOW + 1800, "recheck_at": NOW + 60, "why": "切号探针探到没额度"}},
        "api_limit": {"key_sha": "ab12cd34", "first_at": NOW - 100, "last_at": NOW - 100, "retry_at": NOW + 500,
                      "why": "credit balance is too low", "hits": 1}})
    _write(env["HARNESS_AGY_CLAUDE_LEG_STATE"], {
        "exhausted": {"at": NOW - 7200, "until": NOW - 3600, "why": "old"},
        "catalog": {"ok": False, "why": "not_logged_in", "models": [], "bin": "/b", "at": NOW - 60}})
    _write(os.path.join(env["CODEX_AUTO_STATE_DIR"], "accounts.json"), {"version": 1, "accounts": {
        "codex_a": {"limited_until": NOW + 900, "last_reason": "usage limit", "updated_at": NOW - 30},
        "codex_b": {"limited_until": NOW - 900, "last_reason": "usage limit", "updated_at": NOW - 2000}}})
    win = lambda used, reset: {"limit_id": "codex", "name": "primary", "used_pct": used,  # noqa: E731
                               "resets_at": reset, "window_mins": 300}
    _write(os.path.join(env["CODEX_AUTO_STATE_DIR"], "quota-snapshot.json"), {"version": 1, "accounts": {
        "codex": {"home": "/h", "read_at": NOW - 50, "error": "",
                  "parsed": {"ordinary_allowed": True, "reached": None, "spend_reached": False,
                             "windows": [win(40.0, NOW + 100)]}},
        "codex_b": {"home": "/h2", "read_at": NOW - 50, "error": "",
                       "parsed": {"ordinary_allowed": True, "reached": None, "spend_reached": False,
                                  "windows": [win(90.0, NOW - 100)]}}}})
    return None


# Break: expired entries collected too (blocking accounts that recovered long ago) / unexpired ones missed / a source not wired up / marks without src from before v0.3.0 silently dropped (found in review)
# or threshold-judged probe marks collected as limits.
def test_collect_keeps_only_what_is_still_live(tmp_path):
    _seed(tmp_path)
    res = MG.collect(now=NOW)
    got = sorted((r["kind"], r["account"], r.get("state") or r.get("window") or r.get("evidence"), r.get("until"))
                 for r in res["records"])
    assert got == [
        ("limit", "agy:google", "not_logged_in", None),
        ("limit", "claude-api:claude", "account_limit", NOW + 500),
        ("limit", "claude:claude", "rate_limited", NOW + 3600),
        ("limit", "claude:claude_old", "rate_limited", NOW + 1800),
        ("limit", "codex:codex_a", "rate_limited", NOW + 900),
        ("quota", "codex:codex", "5h", None),
    ]
    assert {k: v["error"] for k, v in res["by_source"].items()} == {
        "apileg": "", "agy": "", "codex_health": "", "codex_quota": "", "claude_cache": ""}


# Break: legacy marks with an unrecognized source quietly not collected while the result says "no problems" (iron rule 7).
def test_marks_of_unknown_origin_are_reported_not_silently_dropped(tmp_path):
    _seed(tmp_path)
    path = os.environ["HARNESS_CLAUDE_API_LEG_STATE"]
    st = json.load(open(path, encoding="utf-8"))
    st["marks"]["claude_q"] = {"at": NOW - 60, "reset_at": NOW + 600, "recheck_at": NOW + 60, "why": "who wrote this?"}
    _write(path, st)
    b = MG.collect(now=NOW)["by_source"]["apileg"]
    assert "claude_q" in b["error"] and b["kept"] == 3


# Break: one source blowing up stops the whole migrate (other sources not collected either) / blows up without being reported.
def test_one_broken_source_does_not_stop_the_others(tmp_path, monkeypatch):
    _seed(tmp_path)
    monkeypatch.setattr(MG, "collect_agy", lambda now: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(MG, "SOURCES", tuple((n, MG.collect_agy if n == "agy" else f) for n, f in MG.SOURCES))
    res = MG.collect(now=NOW)
    assert res["by_source"]["agy"]["error"].startswith("RuntimeError: boom")
    assert res["by_source"]["apileg"]["kept"] == 3


# Break: read-only (the default) still writes into the outbox.
def test_dry_run_writes_nothing(tmp_path, capsys):
    from model_accounts import cli
    _seed(tmp_path)
    assert cli.main(["ledger", "migrate-local"]) == 0
    assert "read-only" in capsys.readouterr().out
    assert ledgerkit.outbox_records() == []
