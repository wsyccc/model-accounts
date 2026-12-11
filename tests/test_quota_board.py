# -*- coding: utf-8 -*-
"""Quota board rules + window gate (`src/model_accounts/quotaboard.py` / `windowgate.py`; spec `docs/design/quota.md`;
design dev-harness `docs/design/model-accounts.md` §13.3 / §13.4). Pure functions, expected values written by hand. Each case names "which production change turns it red" (Break: ...).
"""
from __future__ import annotations

import os
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(_REPO, "src"), os.path.join(_REPO, "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from model_accounts import quotaboard as QB  # noqa: E402
from model_accounts import windowgate as WG  # noqa: E402

NOW = 1_900_000_000.0
H = 3600.0


def _r(source, pct, *, cap, resets=None, window="7d", account="claude:claude", reason="", caller="x", raw=None):
    return {"account": account, "window": window, "source": source, "used_pct": pct, "null_reason": reason,
            "resets_at": resets, "captured_at": cap, "host": "h-" + source, "caller": caller, "raw": raw or {}}


# Break: a reading from an old window (reset time a whole window earlier) shown because its capture time is newer / "newest wins" no longer holds / the fallback not shown when newer than the primary.
def test_newest_wins_after_dropping_the_previous_window():
    rows = [_r("C2", 42.0, cap=NOW - 60, resets=NOW + 3 * 86400),
            _r("C4", 99.0, cap=NOW - 10, resets=NOW + 3 * 86400 - 7 * 86400 + 60)]    # from the previous weekly window (statusline not refreshed yet)
    x = QB.select(rows, now=NOW, primary="C2", collector_run_at=NOW - 30)
    assert (x["used_pct"], x["source"]) == (42.0, "C2")
    rows = [_r("C2", 42.0, cap=NOW - 60, resets=NOW + 3 * 86400), _r("C4", 43.5, cap=NOW - 5, resets=NOW + 3 * 86400)]
    x = QB.select(rows, now=NOW, primary="C2", collector_run_at=NOW - 30)
    assert (x["used_pct"], x["source"], x["primary_stale"], x["stale"]) == (43.5, "C4", False, False)


# Break: the old percentage still shown after the reset time (or guessed as 0) / the old value not kept in before_reset.
def test_past_reset_clears_the_percentage_and_keeps_it_as_before_reset():
    x = QB.select([_r("C2", 80.0, cap=NOW - 600, resets=NOW - 60, window="5h")], now=NOW, primary="C2")
    assert x["used_pct"] is None and x["before_reset"] == 80.0 and "reset" in x["null_reason"]


# Break: a silent primary source not flagged (looks fresh on HA but is old) / judged by "is the C2 reading fresh" (real probes while picking are also C2 and would hide a dead collector) /
# the collector's error missing from the reason / a deliberate window-gate skip flagged as silent / too-old not flagged "no newer data since".
def test_primary_stale_and_no_new_data():
    stale_after = QB.PRIMARY_PERIOD_S * QB.PRIMARY_STALE_CYCLES
    x = QB.select([_r("C4", 10.0, cap=NOW - 30, resets=NOW + H)], now=NOW, primary="C2",
                  primary_note="collector server:claude-probe failed: x")
    assert x["used_pct"] == 10.0 and x["primary_stale"] is True and "never ran" in x["stale_reason"]
    assert "failed: x" in x["stale_reason"] and x["stale"] is False
    pick_probe = _r("C2", 10.0, cap=NOW - 20, resets=NOW + H, caller="balance._probe_quota")
    x = QB.select([pick_probe], now=NOW, primary="C2", collector_run_at=NOW - stale_after - 61)
    assert x["primary_stale"] is True and "not run for 7 minutes" in x["stale_reason"]          # the C2 reading is fresh, but the collector is down
    x = QB.select([_r("C2", 10.0, cap=NOW - stale_after - 61, resets=NOW + H)], now=NOW, primary="C2",
                  collector_run_at=NOW - 30)
    assert x["primary_stale"] is True and "no reading for 7 minutes" in x["stale_reason"]
    x = QB.select([_r("C2", 10.0, cap=NOW - stale_after - 61, resets=NOW + H)], now=NOW, primary="C2",
                  collector_run_at=NOW - 30, gate_skipped=True, primary_note="window gate: unused since")
    assert x["primary_stale"] is False and x["note"] == "window gate: unused since"
    x = QB.select([_r("C2", 10.0, cap=NOW - stale_after + 1, resets=NOW + H)], now=NOW, primary="C2",
                  collector_run_at=NOW - 30)
    assert x["primary_stale"] is False and x["stale_reason"] is None
    x = QB.select([_r("C2", 10.0, cap=NOW - QB.NO_DATA_AFTER_S - 1, resets=NOW + 3 * 86400)], now=NOW, primary="C2",
                  collector_run_at=NOW - 30)
    assert x["stale"] is True and "no newer data since" in x["stale_reason"]


# Break: a window the server does not report (the 5-hour window of a Max account) written as 0 / its reason lost.
def test_missing_window_keeps_its_reason_not_zero():
    x = QB.select([_r("C2", None, cap=NOW - 30, window="5h", reason="server did not return this window (not in the quota headers)")], now=NOW,
                  primary="C2")
    assert x["used_pct"] is None and x["null_reason"] == "server did not return this window (not in the quota headers)"


# Break: an unrecognized window length (agy's `7d@gemini`) disables the "window rolled over" step.
def test_window_seconds_understands_suffixed_names():
    assert QB.window_seconds("7d@gemini") == 7 * 86400 and QB.window_seconds("5h") == 5 * 3600
    assert QB.window_seconds("300m@codex_other") == 18000 and QB.window_seconds("all") is None


# Break: the board does not carry the API-key credit verdict (incl. face value / used / remaining / next grant / source and time) / expired limits still shown / collector status lost.
def test_board_assembles_accounts_limits_credits_and_collectors():
    raw = {"quota": [_r("X1", 55.0, cap=NOW - 30, resets=NOW + H, window="5h", account="codex:codex")],
           "limits": [{"account": "codex:codex", "scope": "all", "state": "rate_limited", "until_at": NOW + 600},
                      {"account": "codex:codex", "scope": "host:x", "state": "not_logged_in", "until_at": NOW - 1}],
           "collectors": [{"name": "server:codex-read", "ok": True, "error": "", "last_run_at": NOW - 30,
                           "last_ok_at": NOW - 30, "host": "server", "detail": {}}],
           "credits": [{"account": "codex-api:codex_a", "lot": "g", "credit_kind": "gift", "status": "active",
                        "currency": "USD", "balance": 40.0, "amount": 50.0, "expires_at": NOW + 2 * 86400,
                        "reported_at": NOW - 600}]}
    b = QB.board(raw, now=NOW)
    assert b["accounts"]["codex:codex"]["windows"]["5h"]["used_pct"] == 55.0
    assert [x["state"] for x in b["accounts"]["codex:codex"]["limits"]] == ["rate_limited"]
    est = b["accounts"]["codex-api:codex_a"]["credit_est"]
    assert est["promote"] is True and est["lots"][0]["est"] == 40.0
    lot = est["lots"][0]                                        # n4 item 3: the numbers HA needs, with source and time
    assert (lot["face"], lot["remaining"], lot["used"], lot["remaining_basis"]) == (50.0, 40.0, 10.0, "reported")
    assert (lot["expires_at"], lot["reported_at"], lot["next_grant_at"]) == (NOW + 2 * 86400, NOW - 600, None)
    assert set(QB.CREDIT_LOT_KEYS) <= set(lot)
    assert b["collectors"]["server:codex-read"]["ok"] is True


# ───────────────────────── window gate ─────────────────────────
def _gate(readings, evidence=(), last=None, rejected=None):
    return WG.decide(readings=readings, evidence_at=evidence, last_probe_at=last, rejected_until=rejected, now=NOW)


# Break: not probing periodically while all windows are open / not probing when the period has elapsed / probing before it has.
def test_open_windows_probe_on_the_period():
    rs = [{"window": "5h", "resets_at": NOW + H}, {"window": "7d", "resets_at": NOW + 86400}]
    assert _gate(rs)["probe"] is True
    assert _gate(rs, last=NOW - WG.PROBE_PERIOD_S + 1)["probe"] is False
    assert _gate(rs, last=NOW - WG.PROBE_PERIOD_S)["probe"] is True


# Break: probing a window past its reset with no use since (opening a window on the owner's behalf) / not probing after use was seen / counting evidence from before the reset.
def test_closed_window_needs_usage_after_the_reset():
    rs = [{"window": "5h", "resets_at": NOW - 600}, {"window": "7d", "resets_at": NOW + 86400}]
    g = _gate(rs, evidence=[NOW - 900])
    assert (g["probe"], g["eligible"]) == (False, False) and "unused since" in g["reason"]
    assert _gate(rs, evidence=[NOW - 900, NOW - 60])["probe"] is True


# Break: probing every 2 minutes while at the limit (wasting requests) / no longer probing at the limit (early recovery would be missed).
def test_rejected_slows_down_to_the_rejected_period():
    rs = [{"window": "7d", "resets_at": NOW + 86400}]
    assert _gate(rs, last=NOW - WG.PROBE_PERIOD_S, rejected=NOW + 86400)["probe"] is False
    assert _gate(rs, last=NOW - WG.PROBE_REJECTED_S, rejected=NOW + 86400)["probe"] is True


# Break: probing with no readings and no usage (the probe opens a window) / a window the server does not report (no reset time) treated as "window closed".
def test_nothing_known_means_no_probe_and_missing_windows_do_not_count():
    assert _gate([])["probe"] is False
    assert _gate([], evidence=[NOW - 10])["probe"] is True
    assert _gate([{"window": "5h", "resets_at": None}, {"window": "7d", "resets_at": NOW + 86400}])["probe"] is True


# Break: one account's failed read flags the whole provider's accounts as "primary source silent" / a limited Claude account probed every 15 minutes by the window gate flagged silent by the 6-minute threshold.
def test_staleness_is_per_cell_and_uses_the_accounts_own_period():
    cols = [{"name": "server:codex-read", "ok": False, "error": "codex_b unreadable", "last_run_at": NOW - 30,
             "last_ok_at": NOW - 3 * H, "detail": {"accounts": {"codex:codex": {"ok": True},
                                                                   "codex:codex_b": {"ok": False}}}},
            {"name": "server:claude-probe", "ok": True, "error": "", "last_run_at": NOW - 30, "last_ok_at": NOW - 30,
             "detail": {"accounts": {"claude:claude_all": {"probe": False, "eligible": True, "interval": 900,
                                                             "reason": "at the limit"}}}}]
    raw = {"quota": [_r("X1", 20.0, cap=NOW - 60, resets=NOW + H, window="5h", account="codex:codex"),
                     _r("X1", 20.0, cap=NOW - 3 * H, resets=NOW + H, window="5h", account="codex:codex_b"),
                     _r("C2", 100.0, cap=NOW - 600, resets=NOW + 86400, account="claude:claude_all")],
           "collectors": cols}
    b = QB.board(raw, now=NOW)
    assert b["accounts"]["codex:codex"]["windows"]["5h"]["primary_stale"] is False
    acct_b = b["accounts"]["codex:codex_b"]["windows"]["5h"]
    assert acct_b["primary_stale"] is True and "failed for this account" in acct_b["stale_reason"]
    assert b["accounts"]["claude:claude_all"]["windows"]["7d"]["primary_stale"] is False      # 10 minutes < 3 x 15 minutes


# Break: "someone used it" from a month ago opens the gate (probing without readings = opening a window on the owner's behalf).
def test_old_evidence_does_not_open_the_gate():
    assert _gate([], evidence=[NOW - WG.EVIDENCE_MAX_AGE_S - 1])["probe"] is False
    assert _gate([], evidence=[NOW - WG.EVIDENCE_MAX_AGE_S + 60])["probe"] is True



# Break (2026-12-05 server board: each of the three codex accounts showed an "all -- (unreadable: failed to fetch …)" cell while 5h/7d kept reading fine afterwards,
# turning into a false "no newer data since" alert on HA after 6 hours): the account-wide unreadable cell still shown after a later successful read /
# hidden even when no read ever succeeded afterwards (real faults invisible) / the window name written differs from the one the board recognizes.
def test_account_wide_error_cell_is_dropped_once_a_later_read_succeeds():
    from model_accounts import ledgermirror as M
    (err,) = M.codex_quota("codex_a", None, ok=False, error="failed to fetch codex rate limits", read_at=NOW - 30 * H,
                           caller="collect.codex")
    assert err["window"] == "all"
    err = dict(err, captured_at=NOW - 30 * H, account="codex:codex_a", window=err["window"])
    ok5 = _r("X1", 3.0, cap=NOW - 60, resets=NOW + 2 * H, window="5h", account="codex:codex_a")
    cols = [{"name": "server:codex-read", "last_run_at": NOW - 60, "ok": True, "error": "", "detail": {}}]
    b = QB.board({"quota": [err, ok5], "collectors": cols}, now=NOW)
    assert sorted(b["accounts"]["codex:codex_a"]["windows"]) == ["5h"]
    old5 = dict(ok5, captured_at=NOW - 31 * H)
    b = QB.board({"quota": [err, old5], "collectors": cols}, now=NOW)
    cell = b["accounts"]["codex:codex_a"]["windows"]["all"]
    assert cell["used_pct"] is None and "failed to fetch" in cell["null_reason"] and cell["stale"] is True
