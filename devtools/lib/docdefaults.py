# -*- coding: utf-8 -*-
"""docdefaults -- pure-function check for "docs restating numeric defaults that live in code"
(lint `tests/test_doc_default_parity.py`).

Ported from dev-harness `lib/docdefaults.py`. Origin: the default lived in code and was correct, but the several
docs explaining it each said something different, and readers trusted whichever they read first. Prose can say four
things at once without failing; a parity lock cannot. This repo has two kinds of "numbers that live in code", and the
registry is **always read from code**:
  - CLI flag defaults: every `--flag` with a numeric default anywhere in the `model_accounts.cli.build_parser()` tree
    (if several subcommands disagree on the default, the flag is not registered);
  - module-level numeric constants: top-level `NAME = <numeric literal>` in `src/model_accounts/**.py` (ast scan, never
    imported). If a same-named constant has different values in different modules, only qualified spellings count
    (`config.ENGINE_SLOTS` / `serve/config.py::ENGINE_SLOTS`); the bare name is not checked.
Two legs:
  C `stale-default`: a doc line from which a "key -> value" claim can be extracted (`ENGINE_SLOTS = 1` /
    `ENGINE_SLOTS`(1) / `--days` (default 7) / `--days 7` (default)) must state a value **equal** to the code (numeric
    comparison; a unit suffix is stripped, never converted -- code 900 (seconds) documented as "15 min" is red; the
    correct form is "default 900 s (= 15 min)").
  B `restated-default-without-pointer` (CLI flags only): the line asserts a flag's default (the word "default" within
    80 chars of it) but no value can be extracted ("defaults to a week") -> within the next 3 lines it must name the
    single source of truth (`cli.py` / `build_parser` / `--help`).
Escape hatch: `docflags: ok(<real reason>)` inside the window (the same marker docflags uses).
Known limits: only the adjacent shapes above are recognized; tables / multi-value strings are not checked (a miss is
better than a false red -- this lint runs in pre-push).
"""
from __future__ import annotations

import argparse
import ast
import os
import re
import sys
from typing import NamedTuple

_LIB_DIR = os.path.dirname(os.path.realpath(__file__))
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

from docflags import exemption_reason  # noqa: E402


class Spec(NamedTuple):
    name: str                  # key name shown in errors
    source: str                # where the single source of truth lives (for humans)
    tokens: tuple              # spellings that mean "this line is about it" (whole-word match)
    value: str                 # value in code (number as string)
    pointers: tuple            # anchors for leg B
    kind: str                  # "flag" | "const"


class Violation(NamedTuple):
    path: str
    lineno: int
    key: str
    kind: str
    detail: str
    line: str


NEAR_CHARS = 80
POINTER_WINDOW = 3
CLI_POINTERS = ("cli.py", "build_parser", "--help", "model_accounts.cli")
_NUM = r"-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_UNIT = r"[A-Za-z%]*"


# ── registry ────────────────────────────────────────────────────────────────
def _walk_parsers(p: argparse.ArgumentParser, path=()):
    yield path, p
    for a in p._actions:  # noqa: SLF001
        if isinstance(a, argparse._SubParsersAction):  # noqa: SLF001
            for name, sp in a.choices.items():
                yield from _walk_parsers(sp, path + (name,))


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _fmt(v) -> str:
    return repr(v) if isinstance(v, float) else str(v)


def flag_specs(parser: argparse.ArgumentParser) -> dict:
    found: dict = {}
    for path, p in _walk_parsers(parser):
        for a in p._actions:  # noqa: SLF001
            if not _is_number(a.default):
                continue
            for opt in a.option_strings:
                if opt.startswith("--"):
                    found.setdefault(opt, {"vals": set(), "paths": []})
                    found[opt]["vals"].add(float(a.default))
                    found[opt]["paths"].append(" ".join(("model-accounts",) + path))
    out = {}
    for opt, info in found.items():
        if len(info["vals"]) != 1:
            continue                              # subcommands disagree on the default -> ambiguous, not registered
        v = next(iter(info["vals"]))
        out["model-accounts " + opt] = Spec("model-accounts " + opt, "src/model_accounts/cli.py::build_parser(%s)"
                                       % ", ".join(info["paths"]), (opt,), _fmt(int(v) if v.is_integer() else v),
                                       CLI_POINTERS, "flag")
    return out


def module_constants(relpath: str, src: str) -> list:
    """Module top-level `NAME = <numeric literal>` (negatives included) -> [(NAME, value string, lineno)]."""
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return []
    out = []
    for node in tree.body:
        targets, value = [], None
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        if isinstance(value, ast.UnaryOp) and isinstance(value.op, ast.USub) and isinstance(value.operand, ast.Constant):
            num = -value.operand.value if _is_number(value.operand.value) else None
        elif isinstance(value, ast.Constant):
            num = value.value if _is_number(value.value) else None
        else:
            num = None
        if num is None:
            continue
        for t in targets:
            if isinstance(t, ast.Name) and re.match(r"^[A-Z][A-Z0-9_]*$", t.id) and "_" in t.id:
                out.append((t.id, _fmt(num), node.lineno))
    return out


def const_specs(sources: dict) -> dict:
    """{repo-relative path: source} (src/model_accounts/**.py) -> specs."""
    by_name: dict = {}
    for rel, src in sorted(sources.items()):
        for name, val, ln in module_constants(rel, src):
            by_name.setdefault(name, []).append((rel, val, ln))
    out = {}
    stems = {}
    for rel in sources:
        stem = os.path.splitext(os.path.basename(rel))[0]
        stems[stem] = stems.get(stem, 0) + 1
    for name, sites in by_name.items():
        uniform = len({float(v) for _r, v, _l in sites}) == 1
        for rel, val, ln in sites:
            sub = rel[len("src/"):] if rel.startswith("src/") else rel
            stem = os.path.splitext(os.path.basename(rel))[0]
            dotted = sub[:-3].replace("/", ".")
            tokens = ["%s::%s" % (sub, name), "%s::%s" % (rel, name), "%s.%s" % (dotted, name)]
            if stems.get(stem) == 1:
                tokens += ["%s.%s" % (stem, name), "%s.py::%s" % (stem, name)]
            if uniform:
                tokens.append(name)
            key = name if uniform else "%s::%s" % (sub, name)
            if key in out:
                continue
            out[key] = Spec(key, "%s:%d" % (rel, ln), tuple(dict.fromkeys(tokens)), val, (rel, stem), "const")
    return out


def repo_sources(repo: str, root: str = "src/model_accounts") -> dict:
    """{repo-relative path: source} (every .py under `root`) -- input for the constant registry (read-only, never imported)."""
    out = {}
    base = os.path.join(repo, root)
    for dp, dns, fns in os.walk(base):
        dns[:] = sorted(d for d in dns if d != "__pycache__")
        for fn in sorted(fns):
            if fn.endswith(".py"):
                p = os.path.join(dp, fn)
                with open(p, encoding="utf-8", errors="replace") as fh:
                    out[os.path.relpath(p, repo).replace(os.sep, "/")] = fh.read()
    return out


def build_registry(parser: argparse.ArgumentParser, sources: dict) -> dict:
    reg = const_specs(sources)
    reg.update(flag_specs(parser))
    return reg


# ── claim extraction ────────────────────────────────────────────────────────────
_KEYLIKE = re.compile(r"\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b|(?<![\w-])--[a-z][a-z0-9-]*")
#: "default": "no default", "without a default", "non-default" are not claims.
_DEFAULT_WORD = re.compile(r"(?<![Nn]o )(?<![Nn]on-)(?<!without )(?<!without a )(?<!not a )(?<!not the )\b[Dd]efaults?\b")
#: value + optional unit (stripped, never converted); followed by arithmetic like `* 1024` -> not a single value,
#: not a claim.
_VALU = r"(?P<val>%s)(?!\s*[*/×x+]\s*\d)\s*%s" % (_NUM, _UNIT)
_CLAIM_AFTER_DEFAULT = re.compile(r"^[Dd]efaults?(?:\s+value)?(?:\s*[:=]|\s+(?:is|to|of|=))?\s*[`*]*\s*%s" % _VALU)
_KV = re.compile(r"^[`*]*\s*(?:=|:)\s*[`*]*\s*%s(?![\w.])" % _VALU)
_PAREN = re.compile(r"^[`*]*\s*\(\s*(?:[Dd]efault\s*[:=]?\s*)?%s\s*[);,]" % _VALU)
_VAL_THEN_DEFAULT = re.compile(r"%s\s*[`*]*\s*\(\s*[Dd]efault\s*\)" % _VALU)
_FLAG_VALUE_DEFAULT = re.compile(r"^[`*]*\s*(?:=|\s)\s*%s\s*[`*]*\s*\(\s*[Dd]efault\s*\)" % _VALU)


def _tok_iter(text: str, tok: str):
    return re.finditer(r"(?<![\w-])%s(?![\w-])" % re.escape(tok), text)


def claim(line: str, spec: Spec, others=()) -> tuple:
    """-> (value this line claims | None, whether this line asserts its default). Looks ahead only up to the next
    key-like word."""
    text = line or ""
    for tok in spec.tokens:
        for m in _tok_iter(text, tok):
            start = m.end()
            cut = start + NEAR_CHARS
            km = _KEYLIKE.search(text, start)
            if km and km.start() > start:
                cut = min(cut, km.start())
            seg = text[start:cut]
            for rx in ((_KV, _PAREN) if spec.kind == "const" else (_PAREN, _FLAG_VALUE_DEFAULT)):
                v = rx.match(seg)
                if v and (spec.kind == "const" or rx is not _PAREN or _DEFAULT_WORD.search(seg[:v.end()])):
                    return v.group("val"), True
            d = _DEFAULT_WORD.search(seg)
            if not d:
                continue
            vd = _VAL_THEN_DEFAULT.search(seg)
            if vd and vd.end() >= d.start() and vd.start() <= d.start():
                return vd.group("val"), True
            c = _CLAIM_AFTER_DEFAULT.match(seg[d.start():])
            if c:
                return c.group("val"), True
            return None, True
    return None, False


def _num(s: str):
    try:
        return float((s or "").replace(",", ""))
    except ValueError:
        return None


def scan_text(path: str, text: str, registry: dict) -> list:
    lines = (text or "").splitlines()
    cands = [s for s in registry.values() if any(t in (text or "") for t in s.tokens)]
    out = []
    for i, line in enumerate(lines):
        for spec in cands:
            if not any(t in line for t in spec.tokens):
                continue
            window = "\n".join(lines[i:i + 1 + POINTER_WINDOW])
            if exemption_reason(window):
                continue
            val, asserts = claim(line, spec)
            if val is not None:
                a, b = _num(val), _num(spec.value)
                if a is None or b is None or a != b:
                    out.append(Violation(path, i + 1, spec.name, "stale-default",
                                         "doc says `%s`, code says `%s` (single source of truth: %s)" % (val, spec.value, spec.source),
                                         line.strip()))
                continue
            if asserts and spec.kind == "flag" and not any(p in window for p in spec.pointers):
                out.append(Violation(path, i + 1, spec.name, "restated-default-without-pointer",
                                     "asserts the default of %s but no value can be extracted -- code default is `%s`; either write the number or leave a pointer: %s"
                                     % (spec.name, spec.value, " / ".join(spec.pointers[:3])), line.strip()))
    return out


def format_violation(v: Violation) -> str:
    return "%s:%d [%s] %s — %s\n      at: %s" % (v.path, v.lineno, v.kind, v.key, v.detail, v.line[:160])
