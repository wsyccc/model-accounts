# -*- coding: utf-8 -*-
"""model_accounts.agyauto — Antigravity (`agy`) stream-json parser + quota / auth classifier (the agy leg's half).

Pure-function core (zero network/process side effects): `parse_output` / `classify_result` / marker table
`agy_quota_markers.json` / `agy_binary`. Migration step 1 (2026-11-30, design model-accounts.md §5.1 "split") moved only **the pool half**
(quota / auth classification and marker tables, used by the agy leg `agyleg` and the shim `agyshim`); the engine=agy pod half (`build_command` / effort table /
`should_handoff_to_claude` / `plan_handoff_to_claude` / `preflight_check`) is engine selection and stays in dev-harness.
Manual: `docs/design/legs.md`.
"""
from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple


#: Failure classes for AGY turns (aligned with Codex handoff contract).
FAIL_NONE = ""
FAIL_QUOTA = "quota_exhausted"
FAIL_AUTH = "auth_failed"
FAIL_TOOL_429 = "tool_429"
FAIL_MAX_INVOCATIONS = "max_invocations"
FAIL_TIMEOUT = "timeout"
FAIL_CANCELED = "user_canceled"
FAIL_ERROR = "error"


_MARKERS_PATH = os.path.join(os.path.dirname(os.path.realpath(__file__)), "agy_quota_markers.json")


def load_markers() -> Dict[str, Tuple[str, ...]]:
    with open(_MARKERS_PATH, encoding="utf-8") as fh:
        raw = json.load(fh)
    return {
        "quota": tuple(str(x).lower() for x in (raw.get("quota_markers") or ())),
        "auth": tuple(str(x).lower() for x in (raw.get("auth_markers") or ())),
        "tool_429": tuple(str(x).lower() for x in (raw.get("tool_429_markers") or ())),
    }


def agy_binary(explicit: str = "") -> str:
    """Locate the `agy` CLI binary."""
    for cand in (
        explicit,
        os.environ.get("AGY_AUTO_BIN") or "",
        shutil.which("agy") or "",
        os.path.expanduser("~/.local/bin/agy"),
    ):
        if cand and os.access(cand, os.X_OK):
            return cand
    return ""


@dataclass
class AgyResult:
    ok: bool
    rc: int
    conversation_id: str = ""
    text: str = ""
    termination_reason: str = ""
    failure_kind: str = FAIL_NONE
    errors: List[str] = field(default_factory=list)
    model: str = ""


def parse_output(stdout: str) -> Dict[str, Any]:
    """Parse `agy -p --output-format json|stream-json` stdout into normalized fields."""
    text_parts: List[str] = []
    conv_id = ""
    term_reason = ""
    model = ""
    is_error = False
    errors: List[str] = []

    raw = (stdout or "").strip()
    if not raw:
        return {
            "conversation_id": "",
            "text": "",
            "termination_reason": "",
            "model": "",
            "is_error": False,
            "errors": [],
        }

    # Try single JSON object first (`--output-format json`)
    objs: List[Dict[str, Any]] = []
    if raw.startswith("{"):
        try:
            one = json.loads(raw)
            if isinstance(one, dict):
                objs = [one]
        except ValueError:
            pass
    if not objs:
        for line in raw.splitlines():
            s = line.strip()
            if not s.startswith("{"):
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    objs.append(obj)
            except ValueError:
                continue

    for raw_obj in objs:
        # `agy --output-format stream-json` nests final fields under `{"event":"result","result":{...}}`.
        obj = raw_obj.get("result") if isinstance(raw_obj.get("result"), dict) else raw_obj
        cid = obj.get("conversationId") or obj.get("conversation_id") or obj.get("session_id") or raw_obj.get("conversation_id")
        if isinstance(cid, str) and cid.strip():
            conv_id = cid.strip()
        m = obj.get("modelName") or obj.get("model")
        if isinstance(m, str) and m.strip():
            model = m.strip()
        tr = obj.get("terminationReason") or obj.get("termination_reason") or obj.get("finished_reason")
        if isinstance(tr, str) and tr.strip():
            term_reason = tr.strip()
        if obj.get("is_error") or obj.get("isError") or str(obj.get("status") or "").upper() == "ERROR":
            is_error = True
        if isinstance(obj.get("error"), str) and obj["error"].strip():
            errors.append(obj["error"].strip())
            is_error = True
        if isinstance(obj.get("errors"), list):
            for e in obj["errors"]:
                if isinstance(e, str) and e.strip():
                    errors.append(e.strip())
        for key in ("result", "text", "content", "response"):
            val = obj.get(key)
            if isinstance(val, str) and val:
                text_parts.append(val)
                break

    return {
        "conversation_id": conv_id,
        "text": "\n".join(text_parts).strip(),
        "termination_reason": term_reason,
        "model": model,
        "is_error": is_error,
        "errors": errors,
    }


def classify_result(rc: int, stdout: str, stderr: str, *, timed_out: bool = False) -> AgyResult:
    """Classify an AGY turn outcome and decide whether it is a genuine server quota exhaustion."""
    parsed = parse_output(stdout)
    res = AgyResult(
        ok=(rc == 0 and not parsed["is_error"] and not timed_out),
        rc=rc,
        conversation_id=parsed["conversation_id"],
        text=parsed["text"],
        termination_reason=parsed["termination_reason"],
        errors=list(parsed["errors"]),
        model=parsed["model"],
    )
    if timed_out:
        res.ok = False
        res.failure_kind = FAIL_TIMEOUT
        return res
    if res.termination_reason in ("USER_CANCELED",):
        res.ok = False
        res.failure_kind = FAIL_CANCELED
        return res
    if res.termination_reason in ("MAX_INVOCATIONS", "MAX_FORCED_INVOCATIONS"):
        res.ok = False
        res.failure_kind = FAIL_MAX_INVOCATIONS
        return res
    if res.ok:
        return res

    markers = load_markers()
    diag = "\n".join([stderr or "", "\n".join(res.errors), res.text[-800:]]).lower()
    if any(m in diag for m in markers["auth"]):
        res.failure_kind = FAIL_AUTH
        return res
    if any(m in diag for m in markers["quota"]):
        # Distinguish third-party tool HTTP 429 from AGY model quota exhaustion.
        if "429" in diag and any(t in diag for t in markers["tool_429"]):
            res.failure_kind = FAIL_TOOL_429
            return res
        res.failure_kind = FAIL_QUOTA
        return res
    res.failure_kind = FAIL_ERROR
    return res


