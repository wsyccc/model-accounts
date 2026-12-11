# -*- coding: utf-8 -*-
"""Plan and price registry (`src/model_accounts/plans.py`; spec `docs/design/pick-calibration.md` §2).

Pure functions, hand-written expectations (numbers copied from the official pricing pages, not read from the table under
test). Each test states which production change turns it red (Break: ...).
"""
from __future__ import annotations

import os
import sys

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if os.path.join(_REPO, "src") not in sys.path:
    sys.path.insert(0, os.path.join(_REPO, "src"))

from model_accounts import plans as PL  # noqa: E402


def test_usd_prices_reasoning_as_output_and_cache_at_their_own_rates():
    # Break: reasoning tokens priced as input (5x underestimate) / cache reads priced as input (20x overestimate for long
    # sessions) / price transcribed wrong.
    assert PL.usd("claude-opus-5-5", {"input": 1e6, "output": 1e6, "reasoning": 1e6, "cache_read": 1e6,
                                      "cache_write": 1e6}) == pytest.approx(4 + 20 + 20 + 0.2 + 5)
    assert PL.usd("gpt-5.5", {"input": 1e6, "cache_read": 1e6, "output": 1e6}) == pytest.approx(5 + 0.5 + 30)
    assert PL.usd("gemini-4-neon", {"reasoning": 1e6}) == pytest.approx(15)
    assert PL.usd("claude-unknown-9", {"input": 1e6}) is None and PL.usd("claude-opus-5-5", {}) is None


def test_tokens_of_rejects_misspelled_kinds_and_negatives():
    # Break: a misspelled key is silently swallowed (those tokens count as 0, estimates shrink as they learn).
    assert PL.tokens_of({"output": 3, "cache_read": 0}) == {"output": 3.0, "cache_read": 0.0}
    for bad in ({"outputs": 1}, {"input": -1}, {"input": True}):
        with pytest.raises(ValueError):
            PL.tokens_of(bad)


def test_registry_is_sourced_and_unknown_plans_stay_unknown():
    # Break: price / plan without a source / account mapped to a nonexistent plan / an unmeasurable Claude account guessed
    # into some plan (measured facts win).
    for row in list(PL.PRICES.values()) + list(PL.PLANS.values()):
        assert PL.SOURCES[row["src"]].startswith("https://")
    for acc, row in PL.ACCOUNT_PLANS.items():
        assert row["plan"] is None or row["plan"] in PL.PLANS, acc
        assert len(row["evidence"]) > 10 and "sk-" not in row["evidence"], acc
    assert all(p["published_tokens"] is None for p in PL.PLANS.values())     # no vendor publishes a token quota
    assert PL.plan_of("claude:nobody") is None and PL.scale_of("claude:nobody") is None
    assert PL.scale_of("codex:codex_a") == 1.0 and PL.plan_of("agy:google") == "google-ai-pro"


def test_claude_accounts_follow_reported_plans_and_ultra_5h_has_no_published_scale():
    # Break: the plans reported on 2026-12-05 are missing / swapped; Ultra (formerly Max 20x) scaled by the 20 in its name,
    # or the 7d 10x applied to the 5h window (official page: 10 x Pro per week, no 5-hour limit for verified accounts --
    # the 5h multiple is not published; do not invent it).
    assert PL.plan_of("claude:claude") == "claude-ultra" and PL.plan_of("claude:claude_all") == "claude-max"
    assert "2026-12-05" in PL.ACCOUNT_PLANS["claude:claude"]["evidence"]
    assert PL.scale_of("claude:claude", "7d") == 10.0 and PL.scale_of("claude:claude") == 10.0
    assert PL.scale_of("claude:claude", "5h") is None
    assert PL.scale_of("claude:claude_all", "5h") == 5.0 and PL.scale_of("claude:claude_all", "7d") == 5.0
    assert PL.plan_scale("google-ai-pro", "7d@gemini") is None and PL.plan_scale("chatgpt-plus", "primary") == 1.0
