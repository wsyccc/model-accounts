# -*- coding: utf-8 -*-
"""shelllex -- deterministic lexing / segmenting / stripping-to-the-command-word for shell command strings (pure
functions, no IO).

Ported from dev-harness `lib/shelllex.py` (2194 lines there; only the half the Bash gates need is kept, with the rules
verbatim):
  - `tokenize`      flat lexing with shlex (posix + punctuation_chars); first removes backslash continuations, then
                    splits "tokens merged from adjacent operators" (`&&;` -> `&&` `;`) -- both are real incident
                    shapes where a whole command became invisible to the gate.
  - `norm_newlines` strip heredoc bodies (bodies are data, not commands) + remove continuations + newlines outside
                    quotes -> `;`.
  - `segment_stream` / `segments`  split on operators (the former keeps operators, for `&&` / pipe / condition checks).
  - `strip_prefix`  strip leading `VAR=val` / wrappers (env sudo nohup timeout ...) / reserved words (then do ...) /
                    brace groups / leading redirections, exposing the real command word. One wrong table entry = the
                    gate goes silently blind; do not change casually.
  - `redir_span` / `strip_redirs`  redirection rules (a single copy). Consumers asking "is some flag in argv" must
                    **never** run `strip_redirs` first (`-m '>' --no-verify` would swallow the flag too).
  - `heredoc_regions` / `strip_heredocs`  heredoc body ranges (with `expands`: `<<EOF` substitutes, `<<'EOF'` does
                    not).
  - `strip_comments`  keep only code from shell source (used by the regression lock `srccode.code_of`).
Simplified away (present in dev-harness, not here): heredoc starts nested inside `$( ... )`, `write_targets`, history
expansion rules.
Failure direction: unlexable -> return None; callers always fail open (a miss is not a false block).
"""
from __future__ import annotations

import os
import re
import shlex

OPS = {";", "|", "||", "&", "&&", "(", ")", "|&", ";;", ";&", "\n"}
WRAPPERS = {"env", "command", "exec", "nohup", "builtin", "setsid", "time", "nice", "sudo", "timeout",
            "gtimeout", "stdbuf", "ionice", "caffeinate"}
#: Wrapper options that **take a value** (the value is the next token, not the command word). Checked one by one
#: against the man pages; one wrong entry = wrong command word.
WRAPPER_VALUE_OPTS = {
    "nice": frozenset({"-n", "--adjustment"}),
    "ionice": frozenset({"-c", "-n", "-p", "-P", "-u", "--class", "--classdata", "--pid", "--uid"}),
    "sudo": frozenset({"-u", "--user", "-g", "--group", "-p", "--prompt", "-C", "--close-from",
                       "-r", "--role", "-t", "--type", "-U", "--other-user", "-T", "--command-timeout",
                       "-D", "--chdir", "-R", "--chroot", "-a", "--auth-type"}),
    "stdbuf": frozenset({"-i", "--input", "-o", "--output", "-e", "--error"}),
    "timeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    "gtimeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    "env": frozenset({"-u", "--unset", "-S", "--split-string", "-C", "--chdir"}),
    "caffeinate": frozenset({"-t", "-w"}),
}
#: `env -S '<whole command>'`: the value itself is argv; split it and splice it back as the command word (not a
#: plain value).
WRAPPER_CMDLINE_OPTS = {"env": frozenset({"-S", "--split-string"})}
WRAPPER_POSITIONAL = {"timeout": 1, "gtimeout": 1}
_DURATION = re.compile(r"^\d+(?:\.\d+)?[smhd]?$")
ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "ash", "mksh"}
GROUP_TOKENS = {"{", "}", "!"}
#: Reserved words **directly followed by a command** (`then git push`). Do not add for/in/case/select: what follows
#: them is not a command.
SHELL_KEYWORDS = frozenset({"if", "then", "elif", "else", "while", "until", "do", "coproc"})
KW_WITH_NAME = frozenset({"function"})
_REDIR_NEEDS_OPERAND = re.compile(r"^\d*(?:>>?|>\||&>>?|<<?|<>)$")
_REDIR_FD_DUP = re.compile(r"^\d*[<>]&\d*-?$")
#: Command words whose heredoc body is **executed as commands** (bodies are never stripped for these shapes).
_HEREDOC_EXEC_CMDS = set(SHELLS) | {"ssh", "eval", "source", "."}
_HEREDOC_START = re.compile(r"<<(-?)\s*(?![<])(\\?)(['\"]?)([A-Za-z0-9_][A-Za-z0-9_.\-]*)\3")


class ArgDigits(str):
    """An all-digit token from `tokenize` that bash reads as an **argument**, not an fd number (the `2` in
    `--retry 2 > log`). Always test it with `is_arg_digits` (two copies of this module may be loaded in one process;
    isinstance across copies is always False)."""
    __slots__ = ()
    _shelllex_arg_digits = True


def is_arg_digits(tok) -> bool:
    return getattr(tok, "_shelllex_arg_digits", False) is True


def _fd_glued(src: str, pos: int, tok: str) -> bool:
    """Is the all-digit `tok` **immediately adjacent** to `<`/`>` in the source (= bash/zsh read it as an fd
    number)? `pos` = position after shlex emitted it."""
    end = pos - 1
    start = end - len(tok)
    if not (0 <= start and end < len(src) and src[start:end] == tok
            and (start == 0 or src[start - 1] not in "\\\"'")):
        return False
    return src[end] in "<>" or (src[end] == "&" and src[end + 1:end + 2] == ">")


def redir_span(toks, i: int) -> int:
    """Does a redirection start at `toks[i]`? Yes -> how many tokens it spans; no -> 0. This is the only copy of the
    rule."""
    n = len(toks or [])
    if i >= n:
        return 0
    j = i
    if (toks[j].isdigit() and not is_arg_digits(toks[j]) and j + 1 < n
            and (_REDIR_NEEDS_OPERAND.match(toks[j + 1]) or _REDIR_FD_DUP.match(toks[j + 1]))):
        j += 1
    t = toks[j]
    if _REDIR_FD_DUP.match(t):
        j += 1
        if t.endswith("&"):
            j += 1
        return min(j, n) - i
    if _REDIR_NEEDS_OPERAND.match(t):
        return min(j + 2, n) - i
    return 0


def strip_redirs(args):
    """Remove redirection operators and their operands from an argument list. Consumers asking "is flag X present"
    must not use this (see module docstring)."""
    out, i, n = [], 0, len(args or [])
    while i < n:
        span = redir_span(args, i)
        if span:
            i += span
            continue
        out.append(args[i])
        i += 1
    return out


# ── three quote states ────────────────────────────────────────────────────────────────
Q_OUT, Q_SINGLE, Q_DOUBLE = "", "'", '"'


def quote_step(state: str, cmd: str, i: int):
    """One quote-state transition -> (quote state of this char, state after, chars consumed)."""
    c = cmd[i]
    if state == Q_SINGLE:
        return Q_SINGLE, (Q_OUT if c == "'" else Q_SINGLE), 1
    if c == "\\" and i + 1 < len(cmd):
        return state, state, 2
    if state == Q_DOUBLE:
        return Q_DOUBLE, (Q_OUT if c == '"' else Q_DOUBLE), 1
    if c == "'":
        return Q_SINGLE, Q_SINGLE, 1
    if c == '"':
        return Q_DOUBLE, Q_DOUBLE, 1
    return Q_OUT, Q_OUT, 1


def _spans(cmd: str, skips=()):
    """-> (inq, com): whether each char is inside quotes / inside an unquoted `#` comment. `skips` = accepted heredoc
    body ranges, skipped whole (bodies are data; a stray apostrophe in them must not flip the outer quote state)."""
    n = len(cmd)
    inq, com = [False] * n, [False] * n
    jump = {int(s): int(e) for s, e in skips}
    state, incom, i = Q_OUT, False, 0
    while i < n:
        nxt = jump.get(i)
        if nxt is not None and nxt > i:
            i, incom = nxt, False
            continue
        c = cmd[i]
        if incom:
            com[i] = True
            if c == "\n":
                incom = False
                com[i] = False
            i += 1
            continue
        if state == Q_OUT and c == "#" and (i == 0 or cmd[i - 1].isspace() or cmd[i - 1] in ";&|()<>"):
            incom = True
            com[i] = True
            i += 1
            continue
        kind, state, step = quote_step(state, cmd, i)
        for j in range(i, min(i + step, n)):
            inq[j] = kind != Q_OUT
        i += step
    return inq, com


def strip_comments(cmd: str) -> str:
    """Blank out **unquoted `#` comments** in shell source with spaces (newlines kept, line / column numbers
    unchanged)."""
    _inq, com = _spans(cmd)
    return "".join(("\n" if ch == "\n" else " ") if com[i] else ch for i, ch in enumerate(cmd))


def _find_delim(cmd: str, start: int, delim: str, strip_tabs: bool):
    i, n = start, len(cmd)
    while i <= n:
        nl = cmd.find("\n", i)
        line = cmd[i:(nl if nl >= 0 else n)]
        if (line.lstrip("\t") if strip_tabs else line).rstrip("\r") == delim:
            return (nl + 1) if nl >= 0 else n
        if nl < 0:
            return None
        i = nl + 1
    return None


def _line_command_positions(line: str):
    toks = tokenize(line)
    if toks is None:
        return None
    segs, cur = [], []
    for t in toks:
        if t in OPS:
            if cur:
                segs.append(cur)
                cur = []
        else:
            cur.append(t)
    if cur:
        segs.append(cur)
    out = []
    for seg in segs:
        s = strip_prefix(seg)
        out.append((seg, s[0] if s else ""))
    return out


def heredoc_regions(cmd: str) -> list:
    """-> heredoc body ranges treated as **data** `[{"start","end","delim","expands"}]` (terminator line included).

    Not stripped (conservative; a wrong strip = hiding a real command): the body is executed as commands
    (`bash <<EOF` / `cat <<EOF | bash` / command word is `$X`); terminator not found; `<<` inside quotes or a comment.
    Several heredocs on one line consume bodies in order.
    """
    if not isinstance(cmd, str) or "<<" not in cmd:
        return []
    n = len(cmd)
    regions: list = []
    pos, guard = 0, 0
    while guard < 64:
        guard += 1
        inq, com = _spans(cmd, [(r["start"], r["end"]) for r in regions])
        m = next((c for c in _HEREDOC_START.finditer(cmd, pos)
                  if not inq[c.start()] and not com[c.start()]), None)
        if m is None:
            break
        ls = 0
        for j in range(m.start() - 1, -1, -1):
            if not inq[j] and cmd[j] == "\n":
                ls = j + 1
                break
        nl = n
        for j in range(m.start(), n):
            if not inq[j] and cmd[j] == "\n":
                nl = j
                break
        if nl >= n:
            break
        segs = _line_command_positions(cmd[ls:nl])
        if segs is None or any(("$" in nm or "`" in nm or os.path.basename(nm) in _HEREDOC_EXEC_CMDS)
                               for _t, nm in segs):
            pos = nl + 1
            continue
        end, ok, line_regions = nl + 1, True, []
        for c in _HEREDOC_START.finditer(cmd, max(ls, pos), nl):
            if inq[c.start()] or com[c.start()]:
                continue
            end2 = _find_delim(cmd, end, c.group(4), c.group(1) == "-")
            if end2 is None:
                ok = False
                break
            line_regions.append({"start": end, "end": end2, "delim": c.group(4),
                                 "expands": not (c.group(2) or c.group(3))})
            end = end2
        if ok and line_regions:
            regions.extend(line_regions)
            pos = end
        else:
            pos = nl + 1
    return regions


def strip_heredocs(cmd: str, keep_lines: bool = False) -> str:
    """Strip heredoc bodies (keep the `<<EOF` marker). With `keep_lines=True` bodies become as many empty lines (line
    numbers do not drift)."""
    regs = heredoc_regions(cmd)
    if not regs:
        return cmd
    out, pos = [], 0
    for r in regs:
        out.append(cmd[pos:r["start"]])
        if keep_lines:
            out.append("\n" * cmd.count("\n", r["start"], r["end"]))
        pos = r["end"]
    out.append(cmd[pos:])
    return "".join(out)


def strip_line_continuations(cmd: str) -> str:
    """Backslash line continuations (`\\`+newline) vanish in place. Not inside single quotes; yes inside double
    quotes; `\\\\`+newline / `\\ `+newline are not continuations."""
    out, sq, dq, i, n = [], False, False, 0, len(cmd or "")
    while i < n:
        c = cmd[i]
        if sq:
            out.append(c)
            if c == "'":
                sq = False
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            nxt = cmd[i + 1]
            if nxt == "\n":
                i += 2
                continue
            if nxt == "\r":
                i += 3 if (i + 2 < n and cmd[i + 2] == "\n") else 2
                continue
            out.append(c)
            out.append(nxt)
            i += 2
            continue
        if c == "'" and not dq:
            sq = True
        elif c == '"':
            dq = not dq
        out.append(c)
        i += 1
    return "".join(out)


def norm_newlines(cmd: str) -> str:
    """Strip heredoc bodies + remove continuations + newlines outside quotes -> `;` (newlines inside quotes are kept:
    multi-line messages)."""
    cmd = strip_line_continuations(strip_heredocs(cmd))
    out, sq, dq, i, n = [], False, False, 0, len(cmd)
    while i < n:
        c = cmd[i]
        if c == "\\" and not sq and i + 1 < n:
            out.append(c)
            out.append(cmd[i + 1])
            i += 2
            continue
        if sq:
            out.append(c)
            if c == "'":
                sq = False
            i += 1
            continue
        if dq:
            if c == '"':
                dq = False
            out.append(c)
            i += 1
            continue
        if c == "'":
            sq = True
        elif c == '"':
            dq = True
        out.append(";" if c in "\n\r" else c)
        i += 1
    return "".join(out)


_OP_CHARS = set(";&|()")
_OP_ALTS = sorted((o for o in OPS if o.strip() and set(o) <= _OP_CHARS), key=len, reverse=True)


def _split_merged_ops(toks):
    """Split adjacent operator tokens merged by shlex (`&&;`) back apart; if it does not split cleanly -> unchanged
    (never invent operators)."""
    out = []
    for t in toks:
        if t in OPS or not t or not set(t) <= _OP_CHARS:
            out.append(t)
            continue
        parts, i, ok = [], 0, True
        while i < len(t):
            for alt in _OP_ALTS:
                if t.startswith(alt, i):
                    parts.append(alt)
                    i += len(alt)
                    break
            else:
                ok = False
                break
        out.extend(parts if ok and parts else [t])
    return out


def tokenize(cmd: str):
    """Flat token list (operator tokens included); unbalanced quotes etc. -> None. Note: no newline normalization;
    call `norm_newlines` first if needed."""
    try:
        cmd = strip_line_continuations(cmd)
        lx = shlex.shlex(cmd, posix=True, punctuation_chars=True)
        lx.whitespace_split = True
        lx.commenters = ""
        toks = []
        while True:
            t = lx.get_token()
            if t == lx.eof:
                break
            if t.isdigit() and not _fd_glued(cmd, lx.instream.tell(), t):
                t = ArgDigits(t)
            toks.append(t)
        return _split_merged_ops(toks)
    except ValueError:
        return None


def segment_stream(cmd: str):
    """-> `[("seg", tokens) | ("op", operator), ...]` (order kept); lexing failure -> None."""
    toks = tokenize(norm_newlines(cmd or ""))
    if toks is None:
        return None
    out, cur = [], []
    for t in toks:
        if t in OPS:
            if cur:
                out.append(("seg", cur))
                cur = []
            out.append(("op", t))
        else:
            cur.append(t)
    if cur:
        out.append(("seg", cur))
    return out


def segments(cmd: str):
    stream = segment_stream(cmd)
    if stream is None:
        return None
    return [toks for kind, toks in stream if kind == "seg"]


def strip_keywords(seg):
    """Strip only leading reserved words (`then` / `do` / `function <name>`); assignments and wrappers untouched."""
    i, n = 0, len(seg or [])
    while i < n:
        t = seg[i]
        if t in SHELL_KEYWORDS:
            i += 1
            continue
        if t in KW_WITH_NAME:
            i += 2
            continue
        break
    return seg if i == 0 else seg[i:]


def _cmdline_opt_value(tok, cmd_opts, seg, i):
    if not cmd_opts:
        return None, None
    if tok.startswith("--"):
        name, sep, val = tok.partition("=")
        if name not in cmd_opts:
            return None, None
        if sep:
            return val, i + 1
        return (seg[i + 1], i + 2) if i + 1 < len(seg) else (None, i + 1)
    if tok[:2] not in cmd_opts:
        return None, None
    if len(tok) > 2:
        return tok[2:], i + 1
    return (seg[i + 1], i + 2) if i + 1 < len(seg) else (None, i + 1)


def strip_prefix(seg, *, _depth: int = 0):
    """Strip leading assignments / wrappers with their options and values / reserved words / brace groups / leading
    redirections -> token list starting at the real command word."""
    seg = list(seg or [])
    i, n = 0, len(seg)
    while i < n:
        t = seg[i]
        if t in SHELL_KEYWORDS:
            i += 1
            continue
        if t in KW_WITH_NAME:
            i += 2
            continue
        if t in GROUP_TOKENS or ASSIGN.match(t):
            i += 1
            continue
        span = redir_span(seg, i)
        if span:
            i += span
            continue
        w = os.path.basename(t)
        if w in WRAPPERS:
            i += 1
            val_opts, want_pos = WRAPPER_VALUE_OPTS.get(w, frozenset()), WRAPPER_POSITIONAL.get(w, 0)
            cmd_opts = WRAPPER_CMDLINE_OPTS.get(w, frozenset())
            while i < n:
                t2 = seg[i]
                if ASSIGN.match(t2):
                    i += 1
                    continue
                if t2.startswith("-"):
                    inner, after = _cmdline_opt_value(t2, cmd_opts, seg, i)
                    if after is not None:
                        toks = tokenize(inner) if inner else None
                        if toks and _depth < 4:
                            return strip_prefix(list(toks) + seg[after:], _depth=_depth + 1)
                        i = after
                        continue
                    i += 1
                    if "=" not in t2 and t2 in val_opts and i < n:
                        i += 1
                    continue
                if want_pos > 0 and _DURATION.match(t2):
                    want_pos -= 1
                    i += 1
                    continue
                span = redir_span(seg, i)
                if span:
                    i += span
                    continue
                break
            continue
        break
    return seg[i:]
