# -*- coding: utf-8 -*-
"""pipeverdict -- rules for "this pipeline swallows the **exit code** => a failure gets reported as success" (pure
functions, no IO).

Ported from dev-harness `lib/pipeverdict.py`. The problem: the rc of `cmd | tail -40` is the **last segment's** (tail
is always 0) => a red earlier in the pipe is invisible. dev-harness hit this five times, and each produced a wrong
conclusion in a report ("push succeeded" when pre-push had rejected it; "all green" when it was red).

Three families (this repo's semantics; every hit requires the segment to be in a pipeline and not last, with no
`set -o pipefail` in the same string):
| Family | Who | When it hits |
|---|---|---|
| rc is the only verdict | `git push` · `git commit` (pre-commit / commit-msg verdict) · `pre-push` (githooks/pre-push) · `setup-dev` | whenever not the last segment |
| verdict printed at the end of output | `pytest` · `python -m pytest` · `mutate` (devtools/mutate) | only if the sink is `head` directly after it (`tail` keeps the verdict line) |
| rc decides whether the next step runs | `git rebase|merge|cherry-pick|pull|revert|am` | the pipeline is followed by `&&`/`||`, or is an `if`/`while` condition |
Allowed: `... | grep -q` (predicate form), `... 2>&1 | tee <file>` (output kept on disk; does not apply to family 3),
`--help`/`--version`.
Failure direction: unlexable -> empty list (allow). The correct path is always runnable (write to a file then take
`$?` / `set -o pipefail` / `if cmd`).
"""
from __future__ import annotations

import os
import sys

_LIB_DIR = os.path.dirname(os.path.realpath(__file__))
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

import shelllex as _SL  # noqa: E402

_RC_ONLY_NAMES = frozenset({"pre-push", "setup-dev"})
_RC_ONLY_GIT_SUBS = frozenset({"push", "commit"})
_TAIL_VERDICT_NAMES = frozenset({"pytest", "py.test", "mutate"})
_TAIL_VERDICT_PY_MODULES = frozenset({"pytest"})
TRUNCATING_SINKS = frozenset({"head"})
_GATES_NEXT_GIT_SUBS = frozenset({"rebase", "merge", "cherry-pick", "pull", "revert", "am"})
_GATING_OPS = frozenset({"&&", "||"})
_COND_KEYWORDS = frozenset({"if", "elif", "while", "until"})
_PIPE_OPS = frozenset({"|", "|&"})
_NOT_A_VERDICT_OPTS = frozenset({"--help", "-h", "--version", "-V"})
#: git top-level options that take a value (the `<dir>` in `git -C <dir> push` is not a subcommand).
_GIT_TOP_VALUE_OPTS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path",
                                 "--super-prefix", "--config-env"})


def _is_python(name: str) -> bool:
    return name == "python" or (name.startswith("python") and name[6:].replace(".", "").isdigit())


def has_pipefail(cmd: str) -> bool:
    """The same command string really executes `set -o pipefail` / `set -euo pipefail`."""
    for seg in _SL.segments(cmd or "") or []:
        toks = _SL.strip_prefix(list(seg))
        if not toks or os.path.basename(toks[0]) != "set":
            continue
        rest = toks[1:]
        for i, t in enumerate(rest):
            if t.startswith("-") and not t.startswith("--") and "o" in t[1:] \
                    and i + 1 < len(rest) and rest[i + 1] == "pipefail":
                return True
    return False


def _first_subcommand(args: list) -> str:
    i = 0
    while i < len(args):
        t = args[i]
        if t in _GIT_TOP_VALUE_OPTS:
            i += 2
            continue
        if t.startswith("-"):
            i += 1
            continue
        return t
    return ""


def _head_of(toks: list) -> tuple:
    """Segment command word -> (readable name, family); not a verdict command -> ("", "")."""
    if not toks:
        return "", ""
    name = os.path.basename(toks[0])
    args = [t for t in toks[1:] if t not in ("(", ")")]
    if any(a in _NOT_A_VERDICT_OPTS for a in args):
        return "", ""
    if name in _RC_ONLY_NAMES:
        return name, "rc_only"
    if name in _TAIL_VERDICT_NAMES:
        return name, "tail_verdict"
    if _is_python(name):
        for i, t in enumerate(args):
            if t == "-m" and i + 1 < len(args) and args[i + 1] in _TAIL_VERDICT_PY_MODULES:
                return "python -m %s" % args[i + 1], "tail_verdict"
        return "", ""
    if name == "git":
        sub = _first_subcommand(args)
        if sub in _RC_ONLY_GIT_SUBS:
            return "git %s" % sub, "rc_only"
        if sub in _GATES_NEXT_GIT_SUBS:
            return "git %s" % sub, "gates_next"
    return "", ""


def _is_predicate_sink(toks: list) -> bool:
    if not toks or os.path.basename(toks[0]) not in ("grep", "egrep", "fgrep", "rg"):
        return False
    return any(t in ("-q", "--quiet") or (t.startswith("-") and not t.startswith("--") and "q" in t[1:])
               for t in toks[1:])


def _is_tee_to_file(toks: list) -> bool:
    if not toks or os.path.basename(toks[0]) != "tee":
        return False
    return any(not t.startswith("-") for t in _SL.strip_redirs(list(toks[1:])))


def _pipelines(cmd: str):
    """-> [(segment list, whether this pipeline's rc decides whether the next step runs), ...]."""
    stream = _SL.segment_stream(cmd or "")
    if not stream:
        return []
    out, cur, prev_pipe, closing = [], [], False, False

    def _cond(pipe) -> bool:
        first = pipe[0] if pipe else []
        return bool(first) and first[0] in _COND_KEYWORDS

    for kind, val in stream:
        if kind == "seg":
            closing = False
            if prev_pipe and cur:
                cur.append(list(val))
            else:
                if cur:
                    out.append((cur, _cond(cur)))
                cur = [list(val)]
            prev_pipe = False
            continue
        prev_pipe = val in _PIPE_OPS
        if prev_pipe:
            continue
        if cur:
            if val == ")":
                closing = True
                out.append((cur, _cond(cur)))
                cur = []
                continue
            out.append((cur, _cond(cur) or val in _GATING_OPS))
            cur = []
            continue
        if closing and out:
            if val == ")":
                continue
            if val in _GATING_OPS:
                out[-1] = (out[-1][0], True)
            closing = False
    if cur:
        out.append((cur, _cond(cur)))
    return out


def swallowed_rc(cmd: str) -> list:
    """-> "rc swallowed by the pipeline" hits `[{head, family, position, of, sink}]` (empty = allow)."""
    if not cmd or not cmd.strip() or "|" not in cmd:
        return []
    try:
        if has_pipefail(cmd):
            return []
        hits = []
        for pipe, gates_next in _pipelines(cmd):
            if len(pipe) < 2:
                continue
            last = _SL.strip_prefix(list(pipe[-1]))
            if _is_predicate_sink(last):
                continue
            tee = _is_tee_to_file(last)
            sink = os.path.basename(last[0]) if last else "?"
            for i, seg in enumerate(pipe[:-1]):
                head, family = _head_of(_SL.strip_prefix(list(seg)))
                if not head:
                    continue
                if family == "gates_next":
                    if gates_next:
                        hits.append({"head": head, "family": family, "position": i + 1,
                                     "of": len(pipe), "sink": sink})
                    continue
                if tee:
                    continue
                if family == "tail_verdict" and (sink not in TRUNCATING_SINKS or len(pipe) != 2):
                    continue
                hits.append({"head": head, "family": family, "position": i + 1, "of": len(pipe),
                             "sink": sink})
        return hits
    except Exception:  # noqa: BLE001
        return []


def describe(hits: list) -> str:
    lines = []
    for h in hits:
        if h["family"] == "gates_next":
            lines.append("  - `%s` is segment %d/%d of the pipeline, and the pipeline's rc decides **whether the next "
                         "step runs** -- that rc belongs to `%s`: `%s` can stop halfway on a conflict and the next "
                         "step still runs." % (h["head"], h["position"], h["of"], h["sink"], h["head"]))
        elif h["family"] == "tail_verdict":
            lines.append("  - `%s` is segment %d/%d of the pipeline; the last segment `%s` cuts off **the verdict "
                         "line** (`N passed/failed`), and the rc is `%s`'s too => no verdict." % (h["head"], h["position"], h["of"], h["sink"], h["sink"]))
        else:
            lines.append("  - `%s` is segment %d/%d of the pipeline -- the command's exit code comes from the last "
                         "segment `%s` (almost always 0), so if `%s` fails you **will not see it**." % (h["head"], h["position"], h["of"], h["sink"], h["head"]))
    return "\n".join(lines)


DENY_HEAD = "⛔ This pipeline swallows the **verdict** (exit code) -- a failure would be reported as success."
DENY_REMEDY = """
## The right way (pick one)
1. Write to a file, then take rc and the tail separately:
   `git push origin x > /tmp/push.log 2>&1; rc=$?; tail -40 /tmp/push.log; echo rc=$rc`
2. Start the same command string with `set -o pipefail;` (this gate recognizes it).
3. Only need pass / fail -> use it as a condition: `if .venv/bin/python -m pytest -q; then echo GREEN; fi`; the
   predicate form `... | grep -q` is allowed.
Do not rely on "I can see rejected in the output" -- the verdict must be machine-checked. Design doc:
docs/design/dev-gates.md.
"""
