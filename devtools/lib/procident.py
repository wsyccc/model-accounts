# -*- coding: utf-8 -*-
"""procident -- rules for "this command finds other people's processes **by cmdline substring / process name**"
(pure functions, no IO).

Ported from family 1 (select by substring / name) of dev-harness `lib/procident.py`. The problem (real dev-harness
incidents): on a shared host `pkill -f pytest` killed a co-resident agent's full pytest run with exit 144;
`pkill -f playwright` reaped a process that had been running for 22 hours; `until ! pgrep -f X` never terminates (the
looping shell's own cmdline contains X). This repo's host also runs resident engines (engine / proxy managed by pm2)
-- one `pkill -f mlx` / `killall python3` takes the live service down.

Three tiers:
  (1) `pkill`: unless it selects by pid-type identity (`-P <ppid>` / `-g` / `-s` / purely numeric pattern) -> hit
      (`-f substring` and bare names both count);
  (2) `killall <name>` -> hit;
  (3) `pgrep`: one-off diagnostics are allowed; only a hit **inside an `until` / `while` condition** (a wait that
      never ends).
Not ported: dev-harness family 2 (killing by literal pid but leaving orphans / hitting someone else's process; needs a
live process table + session ownership).
Known gaps (command word not in this string): `kill $(pgrep -f X)`, `pgrep -f X | xargs kill`, `bash -c "pkill -f X"`,
`ssh h 'pkill ...'`.
Failure direction: unlexable -> empty list (allow).
"""
from __future__ import annotations

import os
import sys

_LIB_DIR = os.path.dirname(os.path.realpath(__file__))
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

import shelllex as _SL  # noqa: E402

KILL_CMDS = frozenset({"pkill", "killall"})
QUERY_CMDS = frozenset({"pgrep"})
LOOP_KEYWORDS = frozenset({"until", "while"})
_PID_VALUE_OPTS = frozenset({"-P", "--parent", "-s", "--session", "-g", "--pgroup"})


def _selects_by_pid(args: list) -> bool:
    pats = []
    for a in args:
        if a in _PID_VALUE_OPTS:
            return True
        if a.startswith("--") and "=" in a and a.split("=", 1)[0] in _PID_VALUE_OPTS:
            return True
        if a.startswith("-"):
            continue
        pats.append(a)
    return bool(pats) and all(p.isdigit() for p in pats)


def _patterns(args: list) -> list:
    return [a for a in args if not a.startswith("-")]


def bare_kill_by_substring(cmd: str) -> list:
    """-> hits `[{kind, cmd, patterns, why}]` (empty = allow)."""
    try:
        stream = _SL.segment_stream(cmd or "")
    except Exception:  # noqa: BLE001
        return []
    hits = []
    for kind, val in stream or []:
        if kind != "seg":
            continue
        seg = list(val)
        stripped = _SL.strip_prefix(seg)
        if not stripped:
            continue
        name = os.path.basename(stripped[0])
        head = seg[:len(seg) - len(stripped)]
        args = _SL.strip_redirs(list(stripped[1:]))
        if name in KILL_CMDS:
            if _selects_by_pid(args):
                continue
            pats = _patterns(args)
            if not pats:
                continue
            hits.append({"kind": "kill", "cmd": name, "patterns": pats,
                         "why": ("`-f <substring>`" if "-f" in args else "a process name") + " selects **everyone's** "
                                "processes"})
        elif name in QUERY_CMDS:
            if not any(t in LOOP_KEYWORDS for t in head) or _selects_by_pid(args):
                continue
            hits.append({"kind": "loop_query", "cmd": name, "patterns": _patterns(args),
                         "why": "`pgrep` inside an `until`/`while` condition -- the looping shell's own cmdline "
                                "contains that substring => the condition never changes and the loop spins forever"})
    return hits


def describe(hits: list) -> str:
    return "\n".join("  - `%s` pattern %s -- %s" % (h["cmd"], " ".join("`%s`" % p for p in h["patterns"]) or "(none)",
                                                h["why"]) for h in hits)


DENY_HEAD = ("⛔ Do not find processes **by cmdline substring / process name** -- that selects **everyone's** processes "
             "(resident engines / proxies on the same host, other agents' tests), not just the ones you started.")
DENY_REMEDY = """
## The right way
1. Child processes you started: give them their own process group at start
   (`subprocess.Popen(..., start_new_session=True)`) and reap with `os.killpg(proc.pid, signal.SIGTERM)`; a ready-made
   helper in this repo's devtools: `devtools/lib/childproc.py`.
2. Resident services (engine / proxy): go through pm2 (`pm2 restart <app name>`; the app name is in the `pm2` block of
   deploy/<host>/serve.json). Do not kill the process directly.
3. If you really must reap exactly one: look with `pgrep -fl '<substring>'` (one-off diagnostics are allowed) -> **a
   human picks** the pid that is really yours -> `kill <pid>`.
   Do not write `kill $(pgrep -f ...)` / `pgrep -f ... | xargs kill` (the same substring match, spelled differently).
To wait for something to finish: run it in the foreground, or wait for a file / receipt to appear -- not
`until ! pgrep ...`. Design doc: docs/design/dev-gates.md.
"""
