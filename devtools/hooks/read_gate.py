#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PreToolUse(Write|Edit|MultiEdit|NotebookEdit) read gate: no repo file may be written before AGENTS.md is read;
writing code also requires REVIEW_GUIDE.md.

Contract (Claude Code PreToolUse): stdin JSON {tool_name, tool_input:{file_path...}, transcript_path, cwd, agent_id?}.
Allow = exit 0; block = exit 2 + stderr (fed back to the agent). All rules live in `devtools/lib/readgate.py`; this
shell only does IO.
Failure direction: hook exception / no transcript -> allow + one stderr trace line (a bug in the gate itself must never
lock the agent out of writing).
Repo root = three levels up from this file (devtools/hooks/x.py -> repo root). Strip one level too few = import
failure = the gate never fires.
"""
import json
import os
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))


def _trace(msg: str) -> None:
    sys.stderr.write("[read-gate] %s\n" % msg)


def main() -> int:
    try:
        data = json.loads(sys.stdin.read(4_000_000) or "{}")
    except Exception as e:  # noqa: BLE001
        _trace("unreadable payload (%s) -> allow" % e)
        return 0
    try:
        sys.path.insert(0, os.path.join(_REPO, "devtools", "lib"))
        import readgate  # noqa: PLC0415
        res = readgate.decide(data, _REPO)
    except Exception as e:  # noqa: BLE001
        _trace("rule error (%s: %s) -> allow" % (type(e).__name__, e))
        return 0
    if res.get("allow"):
        if res.get("why") == "no-transcript":
            _trace("no transcript available -> allow")
        return 0
    sys.stderr.write(readgate.deny_text(res, _REPO))
    return 2


if __name__ == "__main__":
    sys.exit(main())
