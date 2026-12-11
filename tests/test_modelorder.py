# -*- coding: utf-8 -*-
"""Tool model-order definitions (`src/model_accounts/modelorder.py`; spec `docs/design/pick.md` §1 / §7) + the `order` CLI.

Definition files go to `tmp_path`; expectations are hand-written. Each test states which production change turns it
red (Break: ...).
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

from model_accounts import cli  # noqa: E402
from model_accounts import modelorder as MO  # noqa: E402


def test_owner_reply_parses_into_model_effort_chain_with_family_tiers():
    # Break: shorthand not recognised / wrong family (Gemini taken as Claude) / in-entry account order is not
    # subscription -> agy -> key.
    c = MO.parse_chain("opus 5.5 high -> gemini-4-neon high")
    assert [(x.model, x.effort, x.family) for x in c] == [("claude-opus-5-5", "high", "claude"),
                                                          ("gemini-4-neon", "high", "agy")]
    assert c[0].tier_list() == ("subscription", "agy", "paid")
    assert c[1].tier_list() == ("subscription", "paid")
    assert MO.parse_entry("gpt 5.5 xhigh [subscription]").tier_list() == ("subscription",)
    assert MO.parse_entry("local:qwen3 medium").family == "local"


@pytest.mark.parametrize("text", ["neo 4 high", "opus 5.5", "claude-opus-5-5 turbo", "opus 5.5 high -> opus 5.5 high",
                                  "gpt-5.5 high [agy]", ""])
def test_unrecognised_or_malformed_chains_are_rejected_not_guessed(text):
    # Break: unknown model guessed into some id / accepted without effort / duplicates accepted / a tier the family lacks
    # accepted.
    with pytest.raises(MO.OrderError):
        MO.parse_chain(text)


def test_resolve_prefers_category_row_and_undefined_is_none(tmp_path):
    # Break: a default order returned when undefined / the category row ignored.
    p = str(tmp_path / "orders.json")
    assert MO.resolve(MO.load(p), "dev-harness/pod-launch") is None
    MO.set_chain(p, "dev-harness/pod-launch", "opus 5.5 high -> gemini-4-neon high", by="owner", now=0)
    MO.set_chain(p, "dev-harness/pod-launch#review", "gpt 5.5 high", by="owner", now=0)
    t = MO.load(p)
    assert [c.model for c in MO.resolve(t, "dev-harness/pod-launch", "feature")] == ["claude-opus-5-5", "gemini-4-neon"]
    assert [c.model for c in MO.resolve(t, "dev-harness/pod-launch", "review")] == ["gpt-5.5"]
    assert MO.resolve(t, "dev-harness/brain-ask") is None
    assert json.loads(open(p, encoding="utf-8").read())["sites"]["dev-harness/pod-launch"]["chain"] == [
        "claude-opus-5-5 high", "gemini-4-neon high"]


def test_order_cli_show_undefined_rc_and_set_rejects_unknown(tmp_path, capsys):
    # Break: rc 0 when undefined (caller would not know to ask the owner) / an unrecognised reply still written to the file.
    p = str(tmp_path / "orders.json")
    assert cli.main(["order", "show", "--file", p, "--site", "gideon/runner"]) == 78
    assert cli.main(["order", "set", "--file", p, "--site", "gideon/runner", "--chain", "neo 4 high",
                     "--by", "owner"]) == 1
    assert not os.path.exists(p)
    assert cli.main(["order", "set", "--file", p, "--site", "gideon/runner", "--chain", "opus 5.5 high",
                     "--by", "owner"]) == 0
    capsys.readouterr()
    assert cli.main(["order", "show", "--file", p, "--site", "gideon/runner", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["chain"] == ["claude-opus-5-5 high"]


def test_tier_restriction_with_commas_round_trips_through_set(tmp_path):
    # Break: the comma in `[subscription,paid]` treated as a separator -> the documented syntax cannot be written /
    # text() output does not read back.
    p = str(tmp_path / "orders.json")
    MO.set_chain(p, "x/y", "opus 5.5 high [subscription,paid] -> gemini-4-neon high", by="owner", now=0)
    c = MO.resolve(MO.load(p), "x/y")
    assert c[0].tiers == ("subscription", "paid") and c[1].model == "gemini-4-neon"
