# -*- coding: utf-8 -*-
"""model_accounts.calibgate -- hard gate: any agent that "estimates task size / quota" must first read the latest
calibration summary in full before submitting an estimate (design decision 2026-12-06).

Spec `docs/design/pick-calibration.md` §8 (area `pick`). Wired as a Claude Code PreToolUse hook (each caller installs it in
its own settings.json):

    model-accounts task calib-gate --dir <calibration dir> --match '<regex of the estimate-submitting command>' [--match ...]

stdin = the hook JSON. Decision (`decide`, pure function + transcript reading):
- This tool call is **not** an estimate submission (neither the Bash command nor the Write/Edit file path matches any
  `--match`) -> allow;
- It is an estimate submission: the latest summary in the calibration dir (`taskcalib.latest_md`) was **read in full** in
  this session (a subagent scans its own transcript) -> allow; not read -> exit 2, with the right path in the message:
  "Read <its absolute path> first". One summary per day with the date in the file name => a new day's summary must be
  read again.
- Calibration dir missing / not given -> exit 2 (miswiring must be loud, never a pass); dir exists but holds no summary
  yet -> also exit 2, telling you to run `task calibrate --from-ledger` once (with a source it publishes even with zero
  samples; with no source at all it refuses to publish): an unmounted mount point is just an empty directory, and "empty =
  cold-start pass" would disable the gate forever (review round 2, must 3);
  index present but broken (unparseable / points to a missing md / md present but index gone) -> exit 2 (broken never
  counts as cold start, review M2).
- "Read in full" = a Read tool call without offset / limit (or offset <= 1 and limit >= line count) **with a successful
  result** (a tool_result with the matching id, not is_error; calls without a result -- denied, not yet run, or this very
  call -- do not count, review round 2, must 4);
  or a Bash command with cat / bat / nl / less / more / view in command position reading it, with no pipe / redirect
  truncation (`cat x | head` does not count), and **not conditional** (after `||`, or in an `&&` chain preceded by
  `false` / `!` / `exit` / `test` / `[` and the like -- `false && cat x` never reads it, #1).
- **Read after write**: the tool_result time of that read (each transcript record's `timestamp`) is not earlier than the
  summary md's mtime (allowing `READ_SKEW_S` seconds of clock skew) -- re-running `task calibrate` the same day overwrites
  the md under the same name, and a morning read does not count for the afternoon version (#2). A record without a time
  does not count (undecidable is never "read").
- **A stale summary also blocks**: `generated_at` in `calibration.json` older than `taskcalib.MAX_AGE_S` (or missing) ->
  exit 2, telling you to fix the scheduled job that writes calibrations (if the server's calibrate stops for weeks and the
  old summary keeps passing, self-learning has silently stopped, #5; the estimator likewise stops applying factors,
  `taskcalib.load_factors`).
  Only genuine tool_use entries count (never scan text inside tool_result: the deny message itself prints the path, so
  scanning text would make the gate block only once).
- The hook itself is broken (stdin not JSON, transcript unreadable, `--match` not a valid regex, an exception while
  deciding) -> block (exit 2 + reason): the gate guards "read before estimating", and if it cannot tell whether you read,
  it does not fail open (review M3).
"""
from __future__ import annotations

import json
import os
import re
import shlex
import sys
import time
from typing import Iterable, List, Mapping, Optional, Sequence, Tuple

FULL_READERS = frozenset({"cat", "bat", "nl", "less", "more", "view"})
WRITE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
#: Allowed clock skew (seconds) between the read time (transcript timestamp, local clock) and the summary md mtime
#: (possibly the NAS / server clock).
READ_SKEW_S = 120
#: A segment of an `&&` chain starting with one of these -> later reads are conditional (not a full read):
#: `false && cat x` / `test -z 1 && cat x`.
GUARD_WORDS = frozenset({"false", "!", "exit", "return", "test", "[", "[["})


def resolve_transcript(data: Mapping) -> str:
    """This agent's own transcript (subagent -> `<session>/subagents/agent-<id>.jsonl`; id containing path characters ->
    empty = undecidable). If the subagent's own file is missing, **never fall back** to the main session's (main session
    read != subagent read, review round 2 #29): return its path; unreadable -> block."""
    tp = str(data.get("transcript_path") or "")
    aid = str(data.get("agent_id") or data.get("agentId") or "")
    if not aid:
        return tp
    if ({"/", "\\"} & set(aid)) or ".." in aid or not tp.endswith(".jsonl"):
        return ""
    return os.path.join(tp[:-len(".jsonl")], "subagents", "agent-%s.jsonl" % aid)


def _same(a: str, b: str, cwd: str) -> bool:
    try:
        pa = a if os.path.isabs(a) else os.path.join(cwd or "", a)
        return os.path.realpath(os.path.expanduser(pa)) == os.path.realpath(b)
    except (TypeError, ValueError):
        return False


def _int(v) -> Optional[int]:
    return int(v) if isinstance(v, int) and not isinstance(v, bool) else None


def _lines(path: str) -> int:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return sum(1 for _ in fh)
    except OSError:
        return 0


def _ts(v) -> Optional[float]:
    """Transcript record `timestamp` (`2026-12-06T08:23:40.993Z` / with offset) -> epoch seconds; unrecognised -> None.
    Pure function (runs on 3.9 too)."""
    import datetime as _dt  # noqa: PLC0415
    m = re.match(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)?$", str(v or "").strip())
    if not m:
        return None
    try:
        base = _dt.datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None
    tz = m.group(3) or "Z"
    off = 0 if tz == "Z" else (1 if tz[0] == "+" else -1) * (int(tz[1:3]) * 3600 + int(tz[4:6]) * 60)
    frac = float("0." + m.group(2)) if m.group(2) else 0.0
    return base.replace(tzinfo=_dt.timezone.utc).timestamp() - off + frac


def _tool_uses(transcript: str) -> Iterable[Tuple[str, Mapping, str, Optional[float]]]:
    """Each genuine tool_use in the transcript **with a successful result** -> `(tool name, input, cwd, result time)`
    (needs a tool_result with the matching id that is not is_error: calls denied by a hook, still running, or this very
    call read nothing, review #2 / round 2 must 4; time = that tool_result record's `timestamp`, missing = None).
    Unreadable -> OSError propagates (the caller blocks)."""
    uses: List[Tuple[str, str, Mapping, str]] = []
    done: dict = {}
    with open(transcript, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            msg = rec.get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            if not isinstance(content, list):
                continue
            for c in content:
                if not isinstance(c, dict):
                    continue
                if c.get("type") == "tool_use" and isinstance(c.get("input"), dict):
                    uses.append((str(c.get("id") or ""), str(c.get("name") or ""), c["input"], str(rec.get("cwd") or "")))
                elif c.get("type") == "tool_result" and c.get("tool_use_id") and not c.get("is_error"):
                    done[str(c["tool_use_id"])] = _ts(rec.get("timestamp"))
    for uid, name, inp, cwd in uses:
        if uid and uid in done:
            yield name, inp, cwd, done[uid]


#: Command separators (the next word is in command position again); pipes / redirects (what is read gets truncated or
#: diverted).
_SEPS = frozenset({";", "&&", "||", "&"})
_CUTS = frozenset({"|", "|&", ">", ">>", "<", "2>", "&>"})


def _bash_reads_fully(command: str, target: str, cwd: str) -> bool:
    """Whether a Bash command has a segment "cat-like reader in command position + target file, with no pipe / redirect
    on that segment" (review #34)."""
    words: List[str] = []
    for line in command.splitlines():          # newlines also separate commands (shlex swallows them as whitespace)
        try:
            lex = shlex.shlex(line, posix=True, punctuation_chars=";&|<>")
            lex.whitespace_split = True
            words += list(lex) + [";"]
        except ValueError:
            return False
    seg: List[str] = []
    segs: List[Tuple[List[str], bool, bool]] = []
    cut = False
    cond = False                       # this segment runs conditionally (after `||` / guard earlier in an `&&` chain)
    guarded = False                    # a guard or `||` already appeared in the current `&&` / `||` chain
    for w in words + [";"]:
        if w in _SEPS:
            first = _cmd_word(seg)
            segs.append((seg, cut, cond))
            if w in (";", "&"):
                guarded, cond = False, False
            else:
                guarded = guarded or w == "||" or first in GUARD_WORDS
                cond = guarded
            seg, cut = [], False
        elif w in _CUTS or w.startswith((">", "<")):
            cut = True
            seg.append(w)
        else:
            seg.append(w)
    for seg, cut, cond in segs:
        i = 0
        while i < len(seg) and "=" in seg[i] and not seg[i].startswith("-"):
            i += 1                     # leading VAR=value
        if cut or cond or i >= len(seg) or os.path.basename(seg[i]) not in FULL_READERS:
            continue
        if any(_same(x, target, cwd) for x in seg[i + 1:] if not x.startswith("-")):
            return True
    return False


def _cmd_word(seg: Sequence[str]) -> str:
    """The command word of a segment (skipping leading VAR=value)."""
    i = 0
    while i < len(seg) and "=" in seg[i] and not seg[i].startswith("-"):
        i += 1
    return seg[i] if i < len(seg) else ""


def read_fully(transcript: str, target: str, *, not_before: Optional[float] = None) -> bool:
    """Whether this session read `target` in full (rules in the module docstring). `not_before` = the file's mtime: a
    read result earlier than it (allowing `READ_SKEW_S`) / without a time -> does not count (it read an old version, #2)."""
    n = None
    for name, inp, cwd, at in _tool_uses(transcript):
        if not_before is not None and (at is None or at < not_before - READ_SKEW_S):
            continue
        if name == "Read" and _same(str(inp.get("file_path") or ""), target, cwd):
            off, lim = _int(inp.get("offset")), _int(inp.get("limit"))
            if off is not None and not 0 <= off <= 1:
                continue
            if lim is not None:
                n = _lines(target) if n is None else n
                if lim < n:
                    continue
            return True
        if name == "Bash" and _bash_reads_fully(str(inp.get("command") or ""), target, cwd):
            return True
    return False


def is_estimate(data: Mapping, patterns: Sequence[str]) -> bool:
    """Whether this tool call submits an estimate: the Bash command, or a write tool's file path, matches any of
    `patterns` (`re.search`)."""
    tool = str(data.get("tool_name") or "")
    inp = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
    if tool == "Bash":
        subject = str(inp.get("command") or "")
    elif tool in WRITE_TOOLS:
        subject = str(inp.get("file_path") or inp.get("notebook_path") or "")
    else:
        return False
    return any((p.search(subject) if hasattr(p, "search") else re.search(p, subject)) for p in patterns)


def decide(data: Mapping, *, calib_dir: str, patterns: Sequence[str]) -> Tuple[int, str]:
    """-> `(exit code, message)`: 0 allow (message may be a note for stderr) / 2 block."""
    from model_accounts import taskcalib as CAL  # noqa: PLC0415
    if not patterns:
        return 2, "[calib-gate] no --match given: cannot tell which calls submit an estimate (miswired)"
    if not is_estimate(data, patterns):
        return 0, ""
    if not calib_dir or not os.path.isdir(calib_dir):
        return 2, ("[calib-gate] calibration dir %r does not exist: the gate is miswired (--dir must point to the directory "
                    "written by `model-accounts task calibrate --out-dir`)"
                   % (calib_dir,))
    state, md, index = CAL.latest(calib_dir)
    if state == "none":
        return 2, ("[calib-gate] %s: first run `model-accounts task calibrate --from-ledger --out-dir %s` once on the "
                   "machine that writes calibrations (server) (it needs a source: `--from-ledger` / `--state <in-flight "
                   "ledger>` / this machine's default in-flight ledger; with none it refuses to publish; a source with no "
                   "samples still publishes one), or check whether this directory is an unmounted mount point -- an "
                   "empty directory never passes as a cold start" % (md, calib_dir))
    if state != "ok":
        return 2, ("[calib-gate] calibration summary is broken: %s. Broken never passes as a cold start -- re-run "
                   "`model-accounts task calibrate --from-ledger --out-dir %s` (or fix the directory), then submit the "
                   "estimate" % (md, calib_dir))
    old = CAL.stale_reason(index, now=time.time())          # the same index read just now (#17)
    if old:
        return 2, ("[calib-gate] calibration summary too old: %s -- the scheduled calibration job (the server's daily "
                   "`model-accounts task calibrate --from-ledger --out-dir %s`) has stopped, and self-learning with it; fix "
                   "it and submit the estimate once a new summary is out (an old summary never counts as the latest)"
                   % (old, calib_dir))
    tp = resolve_transcript(data)
    try:
        ok = bool(tp) and read_fully(tp, md, not_before=os.path.getmtime(md))
    except OSError as e:
        return 2, ("[calib-gate] cannot read this session's transcript (%s): cannot tell whether you read the "
                   "calibration summary; Read %s first, then submit the estimate") % (
            type(e).__name__, md)
    if ok:
        return 0, ""
    return 2, ("⛔ [calib-gate] before submitting an estimate (task size / quota), read the latest estimate calibration "
               "summary in full (after its most recent write):\n  Read %s\n"
               "(no offset / limit; see whether your category has recently been over- or under-estimated and why, then "
               "estimate. Spec: docs/design/pick-calibration.md §8)" % md)


def main(calib_dir: str, patterns: Sequence[str], stdin=None, err=None) -> int:
    stdin = sys.stdin if stdin is None else stdin
    err = sys.stderr if err is None else err
    try:
        data = json.loads(stdin.read() or "")
    except ValueError:
        err.write("[calib-gate] hook stdin is not JSON: undecidable, blocked\n")
        return 2
    if not isinstance(data, dict):
        err.write("[calib-gate] hook stdin is not an object: undecidable, blocked\n")
        return 2
    try:
        compiled = [re.compile(p) for p in patterns]
    except re.error as e:
        err.write("[calib-gate] --match is not a valid regex (%s): cannot tell which calls submit an estimate, blocked "
                  "(fix the hook wiring)\n" % e)
        return 2
    try:
        rc, msg = decide(data, calib_dir=os.path.abspath(os.path.expanduser(calib_dir)) if calib_dir else "",
                         patterns=compiled)
    except Exception as e:  # noqa: BLE001
        err.write("[calib-gate] error while deciding (%s): undecidable, blocked\n" % type(e).__name__)
        return 2
    if msg:
        err.write(msg + "\n")
    return rc


__all__: List[str] = ["decide", "is_estimate", "read_fully", "resolve_transcript", "main"]
