# -*- coding: utf-8 -*-
"""Single source of truth for the Codex "account out of quota" criterion (`src/model_accounts/codexquota.py` +
`codex_quota_markers.json`) (hit for real on 2026-10-04).

Incident: the dev-review cross-family leg failed on `~/.codex` with the text `Your workspace is out of credits. ...`;
`codexauto.is_rate_limited_failure` returned False (the Python word list lacked "out of credits"; the Node supervisor's
copy at the time had it) -> no account switch, and the whole leg fell back to same-family claude. Since v0.6.1 process
start / relay live in dev-harness (`codexrun` + `codexpool.report`); this file locks the criterion itself.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from model_accounts import codexauto as CA  # noqa: E402
from model_accounts import codexquota as Q  # noqa: E402

#: Verbatim incident text from 2026-10-04 18:01 PDT on the mac (copied by hand from cross-family.json's fallback_reason).
EVIDENCE = ("error\nYour workspace is out of credits. Ask your workspace owner to refill in order to continue.\n"
            "turn.failed\nYour workspace is out of credits. Ask your workspace owner to refill in order to continue.")
CREDITS_MSG = "Your workspace is out of credits. Ask your workspace owner to refill in order to continue."

# ── The criterion itself ──────────────────────────────────────────────────────

def test_evidence_text_is_a_quota_failure():
    """Break: removing "out of credits" from the word list (back to before 2026-10-04) -> red."""
    assert CA.is_codex_quota_text(EVIDENCE) is True
    assert CA.is_rate_limited_failure(CA.CodexResult(returncode=1, failure_text=EVIDENCE)) is True


def test_ordinary_failure_and_successful_prose_are_not_quota():
    """Break: the criterion degrades to "any failure counts" or ignores ok -- neither an ordinary tool error nor a
    successful output mentioning out of credits may switch accounts."""
    assert CA.is_codex_quota_text("tool crashed: exit status 2") is False
    ok = CA.CodexResult(returncode=0, completed=True, messages=["the workspace is out of credits, FYI"],
                        stdout="the workspace is out of credits, FYI")
    assert ok.ok and CA.is_rate_limited_failure(ok) is False


def test_every_marker_in_the_file_is_a_quota_hit():
    """Break: the criterion inlines its own word list (even one word off) / is case-sensitive. The expectation reads the
    file directly, not through the code under test."""
    markers = json.loads((REPO / "src" / "model_accounts" / "codex_quota_markers.json").read_text(encoding="utf-8"))["markers"]
    assert markers and all(CA.is_codex_quota_text("xx " + m.upper() + " yy") for m in markers)


def test_the_field_shape_of_a_failed_run_classifies_as_quota():
    """Break: `parse_codex_jsonl` drops `error` / `turn.failed` events, or `failure_kind` does not check quota first ->
    the incident failure does not switch accounts. Input = the incident's event shape (error + turn.failed, exit code
    1), hand-written."""
    stdout = "\n".join(json.dumps(e) for e in ({"type": "error", "message": CREDITS_MSG},
                                                {"type": "turn.failed", "error": {"message": CREDITS_MSG}})) + "\n"
    res = CA.parse_codex_jsonl(stdout, "", 1)
    assert CA.is_rate_limited_failure(res) is True and CA.failure_kind(res) == Q.FAIL_QUOTA
