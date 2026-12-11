# -*- coding: utf-8 -*-
"""docssync -- single source of truth for "a behavior change must update the design doc in the same commit" (pure
functions, no side effects).

Ported from dev-harness `lib/docssync/__init__.py` (tier-B rules; the three parts are kept verbatim):
  (1) trigger signals (docs are required only if one hits; pure refactors / comment edits / test-only changes always
      pass, no busywork):
       - new-code-file / deleted-code-file  a behavior-surface code file added / deleted (`src/` `bin/` `devtools/`
                                            `githooks/`, or any .py/.sh; `tests/` and .md excluded)
       - new-cli-flag   a **new** CLI flag definition in added lines (`add_argument("--x"` / multi-line form / shell
                        case branch)
       - new-env-key    a **new** env key in added lines (`os.environ.get("K")` / `os.getenv` / `${K:-...}` / this
                        repo's `XXX_ENV = "K"` constant convention)
       - new-verb       a **new** subcommand in added lines (`add_parser("v")` / literals inside `choices=(...)`)
     "New" = the literal is not found in the pre-change file (or any scanned file) -> pure moves do not trigger.
  (2) on a hit: this commit must change at least one **design doc** (`doclayers.is_feature_doc`: `docs/**.md`,
      excluding `docs/pitfalls/`). Changing only AGENTS.md / REVIEW_GUIDE.md / CHANGELOG.md / README.md does not count.
  (3) escape hatch: the commit message carries the trailer `Docs-Sync: n/a — <real reason>` (>= 4 chars, not a
      placeholder; one notch stricter than dev-harness -- a three-character reason cannot say what was refactored).
Wiring: PreToolUse `devtools/hooks/bash_gate.py` (before git commit, early warning for the agent) +
`githooks/commit-msg` (authoritative: the index git will really commit + the real message). Design doc:
docs/design/dev-gates.md.
"""
from __future__ import annotations

import os
import re
import sys

_LIB_DIR = os.path.dirname(os.path.realpath(__file__))
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

import doclayers as _DL  # noqa: E402

TEST_DIR_PREFIXES = ("tests/",)
CODE_DIR_PREFIXES = ("src/", "bin/", "devtools/", "githooks/")
CODE_EXTS = (".py", ".sh")
ESCAPE_KEY = "Docs-Sync"
ESCAPE_MIN_REASON = 4
ESCAPE_PLACEHOLDERS = {"n/a", "na", "none", "no", "-", "reason", "todo", "tbd", "xxx", "x", "skip", "whatever",
                       "see above", "same", "same as above", "ditto", "n.a."}

SIG_NEW_FILE = "new-code-file"
SIG_DEL_FILE = "deleted-code-file"
SIG_CLI_FLAG = "new-cli-flag"
SIG_ENV_KEY = "new-env-key"
SIG_VERB = "new-verb"
SIG_UNVERIFIED = "unverified"

_FLAG_DEF_HINTS = ("add_argument(", "add_parser(", "add_mutually_exclusive_group")
_FLAG_RE = re.compile(r"--[A-Za-z][A-Za-z0-9-]{1,40}")
_SH_CASE_FLAG_RE = re.compile(r"^\s*\(?\s*(?:[^)\s]*\|)*(--?[A-Za-z][A-Za-z0-9-]*)\s*\)")
_SH_CASE_VERB_RE = re.compile(r"^\s*\(?\s*(?:[a-z0-9_-]+\|)*([a-z][a-z0-9_-]{1,30})\s*\)")
_ADD_PARSER_RE = re.compile(r"add_parser\(\s*[\"']([A-Za-z][A-Za-z0-9_-]{0,40})[\"']")
_BLOB_FLAG_RE = re.compile(r"add_argument\(\s*[\"']?(--[A-Za-z][A-Za-z0-9-]{1,40})")
_BLOB_PARSER_RE = re.compile(r"add_parser\(\s*[\"']([A-Za-z][A-Za-z0-9_-]{0,40})[\"']")
_CHOICES_RE = re.compile(r"choices\s*=\s*[\[(]([^\])]*)[\])]")
_CHOICE_ITEM_RE = re.compile(r"[\"']([A-Za-z][A-Za-z0-9_-]{1,40})[\"']")
_ENV_PY_RE = re.compile(
    r"(?:os\.environ(?:\.get)?\s*[\[(]\s*|os\.getenv\s*\(\s*|(?<![A-Za-z_])getenv\s*\(\s*"
    r"|environ\.get\s*\(\s*|environ\.setdefault\s*\(\s*)[\"']([A-Z][A-Z0-9_]{2,})[\"']")
_ENV_SH_RE = re.compile(r"\$\{([A-Z][A-Z0-9_]{2,})\s*(?::?[-=+?]|\})")
#: This repo's convention: env key names are constants `CONFIG_ENV = "MODEL_ACCOUNTS_DEPLOY"`, read via
#: `os.environ.get(D.CONFIG_ENV)`.
_ENV_CONST_RE = re.compile(r"^\s*[A-Z][A-Z0-9_]*ENV[A-Z0-9_]*\s*(?::[^=]+)?=\s*[\"']([A-Z][A-Z0-9_]{2,})[\"']")
_TRAILER_RE = re.compile(r"^[ \t>]*" + ESCAPE_KEY + r"[ \t]*:[ \t]*(.*)$", re.IGNORECASE)
_ESCAPE_VALUE_RE = re.compile(r"^(n\s*/\s*a|na)\b(.*)$", re.IGNORECASE)
_SEP_CHARS = " \t—–-:,;.。、·|>()（）\"'“”"
_LEAD_DOTSLASH = re.compile(r"^(?:\./)+")
_NON_SHELL_EXTS = (".py", ".js", ".mjs", ".cjs", ".ts", ".json", ".yaml", ".yml", ".md", ".toml", ".ini",
                   ".txt", ".cfg")


def _norm(relpath: str) -> str:
    """Strip only leading `./` (never lstrip("./"): it would turn `.claude/` into `claude/`)."""
    return _LEAD_DOTSLASH.sub("", (relpath or "").replace("\\", "/"))


def is_doc_file(relpath: str) -> bool:
    return _norm(relpath).lower().endswith(".md")


def is_test_path(relpath: str) -> bool:
    rp = _norm(relpath)
    return any(rp == p.rstrip("/") or rp.startswith(p) for p in TEST_DIR_PREFIXES)


def is_code_file(relpath: str) -> bool:
    """Behavior-surface code file: .md never; tests/ never; any file under a code dir, or any .py/.sh."""
    rp = _norm(relpath)
    if rp.lower().endswith(".md") or is_test_path(rp):
        return False
    if any(rp.startswith(p) for p in CODE_DIR_PREFIXES):
        return True
    return rp.endswith(CODE_EXTS)


def doc_changes(files) -> list:
    return sorted({_norm(f) for f in (files or []) if is_doc_file(f)})


def feature_doc_changes(files) -> list:
    return [f for f in doc_changes(files) if _DL.is_feature_doc(f)]


def is_shell_file(relpath: str, text: str = "") -> bool:
    """Treat as shell (enables the case-branch regex): .sh yes; known non-shell extensions no; no extension -> shebang."""
    rp = _norm(relpath).lower()
    if rp.endswith(".sh"):
        return True
    if rp.endswith(_NON_SHELL_EXTS) or "." in rp.rsplit("/", 1)[-1]:
        return False
    first = (text or "").lstrip().splitlines()[0] if (text or "").strip() else ""
    if first.startswith("#!") and any(x in first.lower() for x in ("python", "node", "ruby", "perl")):
        return False
    return True


def _flags_in_line(line: str, shellish: bool) -> list:
    if any(h in line for h in _FLAG_DEF_HINTS):
        return _FLAG_RE.findall(line)
    if not shellish:
        return []
    m = _SH_CASE_FLAG_RE.match(line)
    return [m.group(1)] if m else []


def _verbs_in_line(line: str, shellish: bool) -> list:
    out = _ADD_PARSER_RE.findall(line)
    if out or not shellish:
        return out
    if _SH_CASE_FLAG_RE.match(line):
        return []
    m = _SH_CASE_VERB_RE.match(line)
    if m and "(" not in line.split(")")[0]:
        return [m.group(1)]
    return []


def _env_keys_in_line(line: str) -> list:
    return _ENV_PY_RE.findall(line) + _ENV_SH_RE.findall(line) + _ENV_CONST_RE.findall(line)


def file_signals(relpath: str, added_lines, old_text: str, old_all: str = "") -> list:
    """Signals in a **modification of an existing file**. `old_all` = pre-change text of every scanned file in this
    change (moving code across files is not new)."""
    old = old_text or ""
    shellish = is_shell_file(relpath, old)
    out, seen = [], set()

    def _add(kind, detail):
        if detail in old or (old_all and detail in old_all):
            return
        if (kind, detail) in seen:
            return
        seen.add((kind, detail))
        out.append({"kind": kind, "path": _norm(relpath), "detail": detail})

    for raw in added_lines or []:
        line = raw.rstrip("\n")
        for f in _flags_in_line(line, shellish):
            _add(SIG_CLI_FLAG, f)
        for k in _env_keys_in_line(line):
            _add(SIG_ENV_KEY, k)
        for v in _verbs_in_line(line, shellish):
            _add(SIG_VERB, v)
    blob = " ".join(r.rstrip("\n").strip() for r in (added_lines or []))
    for f in _BLOB_FLAG_RE.findall(blob):
        _add(SIG_CLI_FLAG, f)
    for v in _BLOB_PARSER_RE.findall(blob):
        _add(SIG_VERB, v)
    for grp in _CHOICES_RE.findall(blob):
        for item in _CHOICE_ITEM_RE.findall(grp):
            _add(SIG_VERB, item)
    return out


def collect_signals(files, added_lines_by_file, old_text_by_file) -> list:
    """files = {relpath: status(A/D/M...)} -> all signals (sorted by path)."""
    sigs = []
    old_all = "\n".join(v for v in (old_text_by_file or {}).values() if v)
    for rel, status in sorted((files or {}).items()):
        if not is_code_file(rel):
            continue
        st = (status or "M").upper()[:1]
        if st == "A":
            sigs.append({"kind": SIG_NEW_FILE, "path": _norm(rel), "detail": _norm(rel)})
            continue
        if st == "D":
            sigs.append({"kind": SIG_DEL_FILE, "path": _norm(rel), "detail": _norm(rel)})
            continue
        sigs.extend(file_signals(rel, (added_lines_by_file or {}).get(rel) or [],
                                 (old_text_by_file or {}).get(rel) or "", old_all))
    return sigs


def parse_added_lines(diff_text: str) -> dict:
    """unified diff -> {relpath: [added lines...]}. Only a `+++ ` right after `diff --git` / `--- ` is a file header."""
    out: dict = {}
    cur, prev_was_header = None, False
    for line in (diff_text or "").splitlines():
        if line.startswith("+++ ") and prev_was_header:
            p = line[4:].strip()
            if p.startswith("b/"):
                p = p[2:]
            cur = None if p == "/dev/null" else _norm(p)
            prev_was_header = False
            continue
        if line.startswith("--- ") or line.startswith("diff --git"):
            prev_was_header = True
            continue
        prev_was_header = False
        if line.startswith("@@"):
            continue
        if cur and line.startswith("+"):
            out.setdefault(cur, []).append(line[1:])
    return out


def merge_added_lines(*maps) -> dict:
    out: dict = {}
    for m in maps:
        for p, lines in (m or {}).items():
            out.setdefault(p, []).extend(lines)
    return out


def parse_escape(commit_msg: str) -> dict:
    """`Docs-Sync: n/a — <reason>` -> {"present","valid","reason","why"}. The trailer must be a single whole line."""
    res = {"present": False, "valid": False, "reason": "", "why": ""}
    for line in (commit_msg or "").splitlines():
        m = _TRAILER_RE.match(line)
        if not m:
            continue
        res["present"] = True
        val = (m.group(1) or "").strip()
        vm = _ESCAPE_VALUE_RE.match(val)
        if not vm:
            res["why"] = res["why"] or "value must be n/a (got %r)" % val
            continue
        reason = (vm.group(2) or "").strip(_SEP_CHARS).strip()
        if len(reason) < ESCAPE_MIN_REASON or reason.lower() in ESCAPE_PLACEHOLDERS:
            res["why"] = "missing reason (`Docs-Sync: n/a` must be followed by a real reason, >= %d chars)" % ESCAPE_MIN_REASON
            continue
        res.update(valid=True, reason=reason, why="")
        return res
    return res


def decide(files, added_lines_by_file, old_text_by_file, commit_msg, extra_signals=None) -> dict:
    """The single decision entry point -> {"blocked","reason","signals","docs","feature_docs","escape"}.
    reason ∈ no-signal | escape-valve | docs-ok | missing-feature-doc | missing-doc。"""
    sigs = list(extra_signals or []) + collect_signals(files, added_lines_by_file, old_text_by_file)
    docs = doc_changes(files)
    esc = parse_escape(commit_msg)
    out = {"blocked": False, "reason": "no-signal", "signals": sigs, "docs": docs, "feature_docs": [],
           "escape": esc}
    if not sigs:
        return out
    if esc["valid"]:
        out["reason"] = "escape-valve"
        return out
    out["feature_docs"] = feature_doc_changes(files)
    if out["feature_docs"]:
        out["reason"] = "docs-ok"
        return out
    out["blocked"] = True
    out["reason"] = "missing-doc" if not docs else "missing-feature-doc"
    return out


def deny_text(v: dict, *, message_seen: bool = True) -> str:
    sig_lines = "".join("  - [%s] %s:%s\n" % (s["kind"], s["path"], s["detail"]) for s in v["signals"][:10])
    more = "  ... (%d signals in total)\n" % len(v["signals"]) if len(v["signals"]) > 10 else ""
    miss = ("no .md changed in this commit at all" if v["reason"] == "missing-doc"
            else "only .md files that do not count as design docs changed (AGENTS.md / REVIEW_GUIDE.md / CHANGELOG.md / "
                 "README.md / docs/pitfalls/)")
    note = ("  ↳ `Docs-Sync:` present but invalid: %s\n" % v["escape"]["why"]) if v["escape"]["present"] else ""
    if not message_seen:
        note += ("  ↳ ⚠ the gate cannot read this commit message (`-F -` / editor / file not yet written) -- a trailer "
                 "would be invisible;\n"
                 "     use `-m '...'` or write the message to a file first and pass `-F <file>`.\n")
    return ("⛔ This commit hits **behavior-surface change signals** without updating a design doc "
            "(REVIEW_GUIDE rule 2):\n"
            + sig_lines + more + "Missing: %s.\n" % miss + note +
            "Way forward (pick one; do not bypass the gate):\n"
            "  1) add docs, then commit -- update the feature's design doc (docs/design/<feature>.md, "
            "docs/models/<model>.md ...; create one if none exists)\n"
            "     in **this same** commit; for a new entry point also add **one line** to AGENTS.md (changing only "
            "AGENTS.md does not pass the gate).\n"
            "  2) docs truly not needed (pure refactor / internal change with no external contract change) -> add a "
            "whole-line trailer to the commit message:\n"
            "     `Docs-Sync: n/a — <one real sentence of reason>` (>= 4 chars, may be audited).\n"
            "Rules: devtools/lib/docssync.py; design doc: docs/design/dev-gates.md.\n")
