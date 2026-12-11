# -*- coding: utf-8 -*-
"""docflags -- pure-function check for "do the tools actually accept the command-line flags the docs show"
(lint `tests/test_doc_flag_parity.py`).

Ported from dev-harness `lib/docflags.py`. Origin: a doc taught `safe-push.sh --repo` while the script wanted
`--repo-dir`, so everyone who copied the doc burned an extra round. The doc-side extraction rules are kept verbatim:
  - only look in **command context** (fenced code blocks / inline code spans, including those inside blockquotes
    `> ````); a `--x` in prose is ignored;
  - an inline span immediately preceded by a negation ("don't", "never", "retired", "deprecated", ...) is a
    counterexample, not a command being taught;
  - escape hatch: `# docflags: ok(<real reason>)` inside a code block exempts the block; a trailing
    `<!-- docflags: ok(<real reason>) -->` exempts the line.
On the tool side this repo is one notch stricter than dev-harness (which can only check against the union of all
subparsers):
  - `model-accounts` / `bin/model-accounts` / `python -m model_accounts` -> walk the **real parser**
    (`model_accounts.cli.build_parser()`) along the subcommand path: every `--flag` must be accepted by the parser
    **at its own level** (full name; argparse prefix abbreviations do not count -- add another flag with the same
    prefix at that level and the doc line becomes ambiguous). A nonexistent subcommand in subcommand position is also
    reported.
  - argparse CLIs under `devtools/` (mutate / setup-dev) -> union of all add_argument calls, as in dev-harness.
Lenient when unsure: if the command word cannot be resolved statically, or the subcommand position is a placeholder
(`<...>` `a|b` `...`), the rest of that segment is not checked (a false red is more dangerous than a miss).
"""
from __future__ import annotations

import argparse
import os
import re
from typing import Iterable, Optional

_FENCE = re.compile(r"^\s*(```|~~~)")
_INLINE = re.compile(r"`([^`\n]+)`")
_BLOCKQUOTE = re.compile(r"^(\s*>+\s?)+")
_NEGATORS = r"don['’]?t|do not|never|must not|no longer|not|avoid"
_NEG_VERBS = r"use|type|run|write|call|pass|add|invoke|copy|manually|directly"
_NEG_NOUNS = r"retired|deprecated|counterexample|anti-pattern|wrong"
_COUNTEREXAMPLE_RE = re.compile(
    r"(?:⛔\s*)?\b(?:(?:%s)(?:\s+(?:%s))?|%s)\s*:?\s*$" % (_NEGATORS, _NEG_VERBS, _NEG_NOUNS), re.IGNORECASE)
COUNTEREXAMPLE_WINDOW = 24


def strip_blockquote(line: str) -> str:
    return _BLOCKQUOTE.sub("", line, count=1)


def is_counterexample_context(text_before: str) -> bool:
    """The text **immediately before** the span is a negation / counterexample marker (anchored at the end -- do not
    loosen this to "appears somewhere in the window", that would exempt the correct usage too)."""
    return bool(text_before) and bool(_COUNTEREXAMPLE_RE.search(text_before[-COUNTEREXAMPLE_WINDOW:]))


_OK_MARK = re.compile(r"docflags:\s*ok\(([^)]*)\)")
_LINE_OK_MARK = re.compile(r"<!--\s*(docflags:\s*ok\([^)]*\))\s*-->")
_PLACEHOLDER_REASONS = {"todo", "x", "skip", "n/a", "na", "fixme", "later", "tbd", "none"}


def exemption_reason(text: str) -> Optional[str]:
    """`docflags: ok(<reason>)` with a valid reason (>= 4 chars, not a placeholder) -> the reason; otherwise None."""
    m = _OK_MARK.search(text or "")
    if not m:
        return None
    reason = m.group(1).strip()
    if not reason or reason.lower() in _PLACEHOLDER_REASONS:
        return None
    return reason if len(reason) >= 4 else None


def line_exemption_reason(line: str) -> Optional[str]:
    """A whole-line waiver only counts in HTML-comment form `<!-- docflags: ok(<reason>) -->` (mentioning the marker in
    prose does not count)."""
    m = _LINE_OK_MARK.search(line or "")
    return exemption_reason(m.group(1)) if m else None


def command_chunks(md_text: str) -> list:
    """md -> command-context chunks (fenced block bodies + inline code spans)."""
    chunks, in_fence, buf = [], False, []
    for raw in (md_text or "").splitlines():
        line = strip_blockquote(raw)
        if _FENCE.match(line):
            if in_fence:
                chunks.append("\n".join(buf))
                buf = []
            in_fence = not in_fence
            continue
        if in_fence:
            buf.append(line)
            continue
        if line_exemption_reason(line):
            continue
        for m in _INLINE.finditer(line):
            if not is_counterexample_context(line[:m.start()]):
                chunks.append(m.group(1))
    if buf:
        chunks.append("\n".join(buf))
    return chunks


_SEG_SPLIT = re.compile(r"\n|&&|\|\||[|;]")


def command_segments(chunk: str) -> list:
    joined = re.sub(r"\\\s*\n", " ", chunk)
    return [s.strip() for s in _SEG_SPLIT.split(joined) if s.strip() and not s.strip().startswith("#")]


_WRAPPERS = {"sudo", "env", "time", "nice", "exec", "command", "builtin", "$"}
_INTERPRETERS = {"python", "python3", "bash", "sh", "zsh", "node"}
FLAG_RE = re.compile(r"^--[A-Za-z0-9][A-Za-z0-9-]*$")
_VAR_LIKE = re.compile(r"[$\"'`{}*?()\[\]<>]")
#: Names of this repo's CLI (command-word basename / module name for `python -m`).
MODEL_ACCOUNTS_NAMES = ("model-accounts",)
MODEL_ACCOUNTS_MODULE = "model_accounts"


def parse_invocation(segment: str):
    """Command segment -> (tool name, tokens after the tool); unparseable -> (None, []).
    `python -m model_accounts ...` normalizes to `model-accounts`; other interpreter prefixes pass through to the
    script (`python3 devtools/mutate`)."""
    toks = segment.split()
    i = 0
    while i < len(toks) and (toks[i] in _WRAPPERS or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", toks[i] or "")):
        i += 1
    if i < len(toks):
        base = os.path.basename(toks[i])
        if base in _INTERPRETERS or re.match(r"^python3(\.\d+)?$", base):
            i += 1
            if i + 1 < len(toks) and toks[i] == "-m":
                if toks[i + 1] == MODEL_ACCOUNTS_MODULE:
                    return "model-accounts", toks[i + 2:]
                return None, []
            if i < len(toks) and toks[i].startswith("-"):
                return None, []                    # e.g. `bash -lc '...'`: what follows is script text
    if i >= len(toks):
        return None, []
    cmd = toks[i]
    if _VAR_LIKE.search(cmd):
        return None, []
    return os.path.basename(cmd), toks[i + 1:]


def doc_invocations(md_text: str) -> list:
    """md -> [(tool name, following tokens, source segment)]; blocks / segments with a valid waiver are skipped."""
    out = []
    for chunk in command_chunks(md_text):
        if exemption_reason(chunk):
            continue
        for seg in command_segments(chunk):
            if exemption_reason(seg):
                continue
            tool, rest = parse_invocation(seg)
            if tool:
                out.append((tool, rest, seg))
    return out


_EDGE = "[](){},;:。,;"


def clean_token(tok: str) -> str:
    return tok.strip(_EDGE)


def _flag_of(tok: str) -> Optional[str]:
    t = clean_token(tok)
    if not t.startswith("--"):
        return None
    name = t.split("=", 1)[0]
    return name if FLAG_RE.match(name) else None


# ── this repo's CLI: check level by level along the real parser's subcommand tree ─────────────────────────────────
UNIVERSAL_FLAGS = frozenset({"--help", "--version"})
_PLAIN_WORD = re.compile(r"^[a-z][a-z0-9-]*$")


def _subparsers(p: argparse.ArgumentParser):
    for a in p._actions:                      # noqa: SLF001 -- argparse has no public tree-walk API
        if isinstance(a, argparse._SubParsersAction):  # noqa: SLF001
            return a
    return None


def _takes_value(action) -> bool:
    return action.nargs != 0


def check_parser_invocation(tokens: list, parser: argparse.ArgumentParser) -> list:
    """Tokens after `model-accounts` -> violations [{"flag"|"subcommand", "path", "why"}]."""
    bad, p, path, i, n = [], parser, [], 0, len(tokens)
    while i < n:
        raw = tokens[i]
        flag = _flag_of(raw)
        if flag:
            if flag in UNIVERSAL_FLAGS:
                i += 1
                continue
            act = p._option_string_actions.get(flag)  # noqa: SLF001
            if act is None:
                cands = sorted(o for o in p._option_string_actions if o.startswith(flag))  # noqa: SLF001
                why = ("is a prefix abbreviation, docs must use the full name: %s" % ", ".join(cands)) if cands else \
                    "not accepted at this level (accepted: %s)" % ", ".join(sorted(o for o in p._option_string_actions  # noqa: SLF001
                                                              if o.startswith("--")))
                bad.append({"kind": "flag", "flag": flag, "path": " ".join(path), "why": why})
                return bad                        # unknown flag may or may not take a value -> the rest is undecidable, stop (a false red costs more than a miss)
            i += 1 if ("=" in clean_token(raw) or not _takes_value(act)) else 2
            continue
        t = clean_token(raw)
        if t.startswith("-"):
            i += 1
            continue
        sub = _subparsers(p)
        if sub is not None:
            if t in sub.choices:
                p = sub.choices[t]
                path.append(t)
                i += 1
                continue
            if _PLAIN_WORD.match(t):
                bad.append({"kind": "subcommand", "flag": t, "path": " ".join(path),
                            "why": "no such subcommand (accepted: %s)" % ", ".join(sorted(sub.choices))})
            return bad                            # subcommand position is a placeholder / typo -> the rest is undecidable, stop
        i += 1                                    # positional argument
    return bad


# ── devtools argparse CLIs: union of all add_argument calls (dev-harness semantics) ────────
_ADD_ARG = re.compile(r"add_argument\(\s*((?:[\"'][^\"']+[\"']\s*,\s*)*[\"'][^\"']+[\"'])")
_STR_LIT = re.compile(r"[\"']([^\"']+)[\"']")


def argparse_flag_surface(src: str):
    """Source -> (set of long flags, whether it is checkable). No ArgumentParser / uses parse_known_args / nothing
    extracted -> not checkable."""
    flags = set()
    for m in _ADD_ARG.finditer(src or ""):
        for s in _STR_LIT.findall(m.group(1)):
            if s.startswith("--"):
                flags.add(s)
    checkable = ("ArgumentParser" in (src or "")) and ("parse_known_args" not in (src or "")) and bool(flags)
    return flags, checkable


def build_registry(entries: Iterable) -> dict:
    """[(tool path, source)] -> {name: {"path","flags","checkable"}}; two files with the same name -> that name is not
    checked at all."""
    reg: dict = {}
    for path, src in entries:
        flags, checkable = argparse_flag_surface(src)
        base = os.path.basename(path)
        for name in {base, base.rsplit(".", 1)[0]}:
            if name in reg and reg[name]["path"] != path:
                reg[name] = dict(reg[name], checkable=False)
                continue
            reg[name] = {"path": path, "flags": flags, "checkable": checkable}
    return reg


def violations(md_text: str, parser: argparse.ArgumentParser, registry: dict) -> list:
    """One .md -> violations [{"tool","flag","why","segment"}]."""
    out = []
    for tool, rest, seg in doc_invocations(md_text):
        if tool in MODEL_ACCOUNTS_NAMES:
            for b in check_parser_invocation(rest, parser):
                out.append({"tool": "model-accounts" + (" " + b["path"] if b["path"] else ""), "flag": b["flag"],
                            "why": b["why"], "segment": seg})
            continue
        entry = registry.get(tool)
        if not entry or not entry["checkable"]:
            continue
        for tok in rest:
            f = _flag_of(tok)
            if f and f not in UNIVERSAL_FLAGS and f not in entry["flags"]:
                out.append({"tool": tool, "flag": f, "segment": seg,
                            "why": "%s does not accept it (accepted: %s)" % (entry["path"], ", ".join(sorted(entry["flags"])))})
    return out
