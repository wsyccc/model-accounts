# -*- coding: utf-8 -*-
"""gitscan -- rules for "which git calls / inner scripts does this shell command contain" (pure functions, no IO).

Ported from dev-harness `lib/gitcommitscan.py` (git_sub / seg_git_call / hoist_substitutions, rules verbatim) and
`lib/owneraskgate.py` (command_layers / inner_scripts). The dev-harness version is 2600 lines and also handles the
commit file set, target-repo detection and push ref expansion -- here the commit file set comes from `commitview.py`
asking git directly (more accurate, shorter).

  - `git_sub(seg)`        after stripping the prefix, if the command word is git -> (subcommand, index after it,
                          -C value, extra alias args). Maps `git -c alias.ci=commit ci` back to the real subcommand.
  - `seg_git_call(seg)`   -> (subcommand, args after it, leading env assignment pairs). The args **do not have
                          redirections stripped** (consumer gatebypass asks "is --no-verify present"; stripping
                          would swallow the flag).
  - `hoist_substitutions` lift unquoted `$(...)` / backtick bodies into standalone commands (so in
                          `git commit -m x $(...)` the substitution body no longer sticks to the outer segment).
                          Unrecognized / unbalanced -> returned unchanged.
  - `command_layers(cmd)` itself + inner scripts peeled layer by layer from `bash -c '<script>'` /
                          `ssh <host> '<script>'` (bounded depth).
"""
from __future__ import annotations

import os
import re
import sys

_LIB_DIR = os.path.dirname(os.path.realpath(__file__))
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

import shelllex as _SL  # noqa: E402

#: `git <these top-level options> <value>`: skip the value, do not treat it as the subcommand.
GIT_VAL_OPTS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--exec-path",
                "--config-env"}


def git_sub(seg):
    """-> `(subcommand|None, index after the subcommand, -C value|None, extra args from an alias)`."""
    s = _SL.strip_prefix(seg)
    if not s or os.path.basename(s[0]) != "git":
        return None, 0, None, []
    i, repo_hint, alias, alias_extra = 1, None, {}, {}
    while i < len(s):
        t = s[i]
        if t == "-C" and i + 1 < len(s):
            repo_hint = s[i + 1]
            i += 2
            continue
        if t in ("-c", "--config-env") and i + 1 < len(s):
            v = s[i + 1]
            if v.startswith("alias.") and "=" in v:
                k, real = v[len("alias."):].split("=", 1)
                parts = real.split()
                if k and parts:
                    alias[k] = parts[0]
                    if len(parts) > 1:
                        alias_extra.setdefault(k, []).extend(parts[1:])
            i += 2
            continue
        if t in GIT_VAL_OPTS and i + 1 < len(s):
            i += 2
            continue
        if t.startswith("-"):
            i += 1
            continue
        return alias.get(t, t), i + 1, repo_hint, alias_extra.get(t, [])
    return None, i, repo_hint, []


def lead_assigns(seg) -> list:
    """`NAME=value` tokens definitely visible at the segment start (through wrappers / brace groups / reserved words)."""
    seg = _SL.strip_keywords(seg or [])
    out, i, n = [], 0, len(seg)
    while i < n:
        t = seg[i]
        if _SL.ASSIGN.match(t):
            out.append(t)
            i += 1
            continue
        if t in _SL.GROUP_TOKENS or os.path.basename(t) in _SL.WRAPPERS:
            i += 1
            continue
        break
    return out


def seg_git_call(seg):
    """Segment -> `(subcommand|None, args after the subcommand (alias extras first), [(env name, env value)...])`."""
    s = _SL.strip_prefix(seg)
    sub, j, _hint, extra = git_sub(seg)
    args = (list(extra) + list(s[j:])) if sub is not None else []
    pairs = [(t.split("=", 1)[0], t.split("=", 1)[1]) for t in lead_assigns(seg)]
    return sub, args, pairs


def chain_assigns(cmd: str) -> list:
    """Every visible assignment in the command string `[(name, value)...]`: segment prefix `X=1 ...`, a bare `X=1`
    segment, `export X=1`. All values of the same name are kept (strict)."""
    segs = _SL.segments(cmd) or []
    out = []
    for seg in segs:
        for t in lead_assigns(seg):
            k, v = t.split("=", 1)
            out.append((k, v))
        s = _SL.strip_prefix(seg)
        if s and os.path.basename(s[0]) in ("export", "declare", "local", "typeset", "readonly"):
            for t in s[1:]:
                if _SL.ASSIGN.match(t):
                    k, v = t.split("=", 1)
                    out.append((k, v))
    return out


# ── hoisting command substitutions ──────────────────────────────────────────────────────────────
CMD_SUBST_MASK = "`\x01cmd-subst\x01`"
_LEAD_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_RAW_OP_CHARS = ";&|()"
_HOIST_MAX = 64


def _quoted_end(cmd: str, i: int):
    q, n = cmd[i], len(cmd)
    i += 1
    while i < n:
        c = cmd[i]
        if q == '"' and c == "\\":
            i += 2
            continue
        if c == q:
            return i + 1
        i += 1
    return None


def _subst_end(cmd: str, i: int):
    n = len(cmd)
    if cmd[i] == "`":
        j = i + 1
        while j < n:
            if cmd[j] == "\\":
                j += 2
                continue
            if cmd[j] == "`":
                return j + 1
            j += 1
        return None
    depth, j = 0, i + 1
    while j < n:
        c = cmd[j]
        if c == "\\":
            j += 2
            continue
        if c in "'\"":
            e = _quoted_end(cmd, j)
            if e is None:
                return None
            j = e
            continue
        if c == "(":
            depth += 1
            j += 1
            continue
        if c == ")":
            depth -= 1
            j += 1
            if depth == 0:
                return j
            continue
        j += 1
    return None


def _word_span(cmd: str, i: int):
    n, subs = len(cmd), []
    while i < n:
        c = cmd[i]
        if c.isspace() or c in _RAW_OP_CHARS:
            break
        if c == "\\":
            i += 2
            continue
        if c == "'":
            e = _quoted_end(cmd, i)
            if e is None:
                return None, []
            i = e
            continue
        if c == '"':
            j = i + 1
            while j < n and cmd[j] != '"':
                if cmd[j] == "\\":
                    j += 2
                    continue
                if cmd.startswith("$(", j) or cmd[j] == "`":
                    e = _subst_end(cmd, j)
                    if e is None:
                        return None, []
                    subs.append((j, e, True))
                    j = e
                    continue
                j += 1
            if j >= n:
                return None, []
            i = j + 1
            continue
        if cmd.startswith("$(", i) or c == "`":
            e = _subst_end(cmd, i)
            if e is None:
                return None, []
            subs.append((i, e, False))
            i = e
            continue
        i += 1
    return i, subs


def hoist_substitutions(cmd: str) -> str:
    """Unquoted command substitutions -> hoisted before their simple command as `( body ) ;`, replaced by a sentinel
    in the word. Unrecognized -> unchanged."""
    if not isinstance(cmd, str) or ("$(" not in cmd and "`" not in cmd):
        return cmd
    n, i, at_start, need_start, cmd_start = len(cmd), 0, True, True, 0
    plans, cur, hoisted = [], [], 0

    def _close():
        if cur:
            plans.append((cmd_start, list(cur)))
            del cur[:]

    while i < n:
        c = cmd[i]
        if c.isspace():
            if c == "\n":
                _close()
                at_start = need_start = True
            i += 1
            continue
        if c in _RAW_OP_CHARS:
            _close()
            at_start = need_start = True
            i += 1
            continue
        s = i
        e, subs = _word_span(cmd, i)
        if e is None or e <= s:
            return cmd
        if need_start:
            cmd_start, need_start = s, False
        w = cmd[s:e]
        if at_start and _LEAD_ASSIGN_RE.match(w):
            take = [(a, b) for a, b, _q in subs]
        elif at_start and (w in _SL.GROUP_TOKENS or w in _SL.SHELL_KEYWORDS or w in _SL.KW_WITH_NAME
                           or os.path.basename(w) in _SL.WRAPPERS):
            take = []
        else:
            take = [(a, b) for a, b, q in subs if not q]
            at_start = False
        hoisted += len(take)
        if hoisted > _HOIST_MAX:
            return cmd
        cur.extend(take)
        i = e
    _close()
    if not plans:
        return cmd
    out, last = [], 0
    for start, spans in plans:
        out.append(cmd[last:start])
        for a, b in spans:
            out.append("( " + (cmd[a + 2:b - 1] if cmd[a] == "$" else cmd[a + 1:b - 1]) + " ) ; ")
        prev = start
        for a, b in spans:
            out.append(cmd[prev:a])
            out.append(CMD_SUBST_MASK)
            prev = b
        last = prev
    out.append(cmd[last:])
    return "".join(out)


# ── inner scripts (bash -c / ssh) ──────────────────────────────────────────────────
_C_OPT_RE = re.compile(r"^-[A-Za-z]*c$")
#: ssh options that take a value (the value is not the host name).
_SSH_VALUE_OPTS = set("BbcDEeFIiJLlmOoPpQRSWw")
MAX_NEST_DEPTH = 3


def _ssh_remote_cmd(s: list) -> str:
    """`ssh [options] <host> <remote command...>` -> remote command string; none / unrecognized -> ""."""
    i, n = 1, len(s)
    while i < n:
        t = s[i]
        if t == "--":
            i += 1
            break
        if t.startswith("-") and len(t) > 1:
            flags = t[1:]
            if len(t) == 2 and flags in _SSH_VALUE_OPTS:
                i += 2                          # `-p 22` / `-o K=V`: consume the value
                continue
            if flags[0] not in _SSH_VALUE_OPTS and "N" in flags:
                return ""                       # `-N` / `-fN`: no remote command
            i += 1
            continue
        break
    if i >= n:
        return ""
    rest = s[i + 1:]                            # s[i] = host
    return " ".join(rest)


def inner_scripts(cmd: str) -> list:
    """One layer: substrings of this command handed to another shell (the script of `bash -c '...'` / ssh's remote
    command)."""
    out = []
    try:
        segs = _SL.segments(str(cmd or "")) or []
    except Exception:  # noqa: BLE001
        segs = []
    for seg in segs:
        try:
            s = [str(t) for t in _SL.strip_prefix(list(seg or []))]
        except Exception:  # noqa: BLE001
            continue
        if not s:
            continue
        name = os.path.basename(s[0])
        if name in _SL.SHELLS:
            for i in range(1, len(s) - 1):
                if _C_OPT_RE.match(s[i]):
                    out.append(s[i + 1])
                    break
        elif name == "ssh":
            rc = _ssh_remote_cmd(s)
            if rc:
                out.append(rc)
    return [x for x in out if x]


def command_layers(cmd, max_depth: int = MAX_NEST_DEPTH) -> list:
    """`cmd` itself + inner scripts peeled layer by layer (ordered, deduplicated, bounded depth -- the command string
    is external input)."""
    seen: list = []
    layer = [str(cmd or "")]
    for _ in range(max(0, int(max_depth)) + 1):
        nxt: list = []
        for c in layer:
            if c and c not in seen:
                seen.append(c)
                nxt.extend(inner_scripts(c))
        if not nxt:
            break
        layer = nxt
    return seen
