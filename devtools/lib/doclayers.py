# -*- coding: utf-8 -*-
"""doclayers -- rules for "navigation docs meant for agents can be read in **a single Read**" + "which .md files count
as design docs".

Ported from dev-harness `lib/doclayers.py` (dev-harness's AGENTS.md grew to 1MB with a 49,000-char longest line; an
agent physically could not read it, and the read gate could only prove "opened", not "read"). Lint =
`tests/test_doc_layers.py`; policy = `docs/design/doc-layers.md`.

## Where the numbers come from (measured by dev-harness on 2026-09-29 against the Claude Code Read tool)
- Chinese-heavy mixed docs ≈ 2.13 bytes / token; one Read is capped at 25,000 tokens => about 53KB fits.
  `MAX_BYTES = 40_000` (≈ 18.8k tokens) leaves ~25% headroom for denser content.
- Read truncates lines over 2000 chars => `MAX_LINE_CHARS = 2_000`.
- Read without a limit reads only the first 2000 lines => `MAX_LINES = 1_500` (a third leg added in this repo, 25%
  headroom).
Simplified away (present in dev-harness): SessionStart injection length, frozen snapshot pages -- this repo has none
of those layers.
Since 2026-10-25 (decision: "if it cannot be read in one go, split it and add an index"): **every doc the read gate
requires to be fully read** (knowledge-base index, area indexes, area design docs; list `kb.size_governed`) is also
under the size + line-count + line-length caps -- anything the read gate demands be read in full must fit in one Read.
The counterpart of the "orphaned moved-out page check" is `kb.scan`'s `orphan-doc` (every design doc must belong to
an area).
"""
from __future__ import annotations

import fnmatch
import os
from typing import Dict, List

READ_TOKEN_CAP = 25_000
MEASURED_BYTES_PER_TOKEN = 2.13
READ_DEFAULT_LINES = 2_000
MAX_BYTES = 40_000
MAX_LINE_CHARS = 2_000
MAX_LINES = 1_500

GUIDE = "docs/design/doc-layers.md"
#: Navigation docs governed by size + line count + line length (the ones every session reads in full). For the
#: knowledge-base docs see `size_governed`.
SIZE_GOVERNED = ("AGENTS.md", "REVIEW_GUIDE.md", GUIDE)
#: Navigation layer = .md files that do not count as design docs (changing only these does not pass docs-sync).
NAV_LAYER = ("AGENTS.md", "REVIEW_GUIDE.md", "CHANGELOG.md", "README.md")
#: Design docs are only .md under `docs/`; `docs/pitfalls/` (reusable pitfalls = knowledge cards) are not design docs.
FEATURE_DOC_ROOT = "docs/"
#: The knowledge-base index is generated navigation (`devtools/kb render`), not a design doc -- running render alone
#: must not pass docs-sync.
NOT_FEATURE_DOC = ("docs/pitfalls/**", "docs/README.md")
#: Directories skipped when scanning .md (runtime / dependencies / build output).
SKIP_DIRS = frozenset({".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", "build", "dist",
                       ".claude"})


def _norm(relpath: str) -> str:
    rp = os.path.normpath(relpath or "").replace(os.sep, "/")
    return rp[2:] if rp.startswith("./") else rp


def _seg_match(pattern: str, relpath: str) -> bool:
    """Glob match by path segment (`*` does not cross `/`; `**` = zero or more segments; a trailing `**` consumes at
    least one)."""
    ps, rs = pattern.split("/"), relpath.split("/")

    def m(i: int, j: int) -> bool:
        if i == len(ps):
            return j == len(rs)
        if ps[i] == "**":
            lo = 1 if i == len(ps) - 1 else 0
            return any(m(i + 1, k) for k in range(j + lo, len(rs) + 1))
        return j < len(rs) and fnmatch.fnmatchcase(rs[j], ps[i]) and m(i + 1, j + 1)

    return m(0, 0)


def is_feature_doc(relpath: str) -> bool:
    """A .md that counts as "design doc updated": `docs/**.md` and not in `NOT_FEATURE_DOC`."""
    rp = _norm(relpath)
    if not rp.endswith(".md") or not rp.startswith(FEATURE_DOC_ROOT):
        return False
    return not any(_seg_match(p, rp) for p in NOT_FEATURE_DOC)


def markdown_files(repo: str) -> List[str]:
    """Every .md in the repo (relative paths, sorted). Does not rely on git: pre-push runs inside a `git archive` copy,
    which has no .git."""
    out = []
    for dp, dns, fns in os.walk(repo):
        dns[:] = sorted(d for d in dns if d not in SKIP_DIRS)
        for fn in fns:
            if fn.endswith(".md"):
                out.append(_norm(os.path.relpath(os.path.join(dp, fn), repo)))
    return sorted(out)


def file_findings(rel: str, text: str, *, size: bool) -> List[Dict]:
    """Findings for one file. `size=False` only checks line length (design docs: no size cap, but no lines that Read
    would truncate)."""
    out = []
    if size:
        n = len(text.encode("utf-8"))
        if n > MAX_BYTES:
            out.append({"path": rel, "kind": "too-big", "actual": n, "limit": MAX_BYTES, "line": 0})
        lines = text.count("\n") + (0 if text.endswith("\n") or not text else 1)
        if lines > MAX_LINES:
            out.append({"path": rel, "kind": "too-many-lines", "actual": lines, "limit": MAX_LINES, "line": 0})
    for i, line in enumerate(text.split("\n"), 1):
        if len(line) > MAX_LINE_CHARS:
            out.append({"path": rel, "kind": "line-too-long", "actual": len(line), "limit": MAX_LINE_CHARS,
                        "line": i})
    return out


def size_governed(repo: str) -> List[str]:
    """Every file governed by size + line count + line length: navigation layer `SIZE_GOVERNED` ∪ knowledge-base docs
    the read gate requires to be fully read (`kb.size_governed`)."""
    import kb  # noqa: PLC0415 -- kb imports this module's caps too; imported here to avoid a cycle
    out = list(SIZE_GOVERNED)
    out += [r for r in kb.size_governed(repo) if r not in out]
    return out


def scan(repo: str) -> List[Dict]:
    """Whole-repo scan: navigation layer + knowledge base get size + line count + line length; other .md files only line
    length. A governed file that is missing -> `missing`."""
    out = []
    governed = size_governed(repo)
    for rel in governed:
        p = os.path.join(repo, rel)
        if not os.path.isfile(p):
            out.append({"path": rel, "kind": "missing", "actual": 0, "limit": 0, "line": 0})
            continue
        with open(p, encoding="utf-8") as fh:
            out += file_findings(rel, fh.read(), size=True)
    for rel in markdown_files(repo):
        if rel in governed:
            continue
        with open(os.path.join(repo, rel), encoding="utf-8", errors="replace") as fh:
            out += file_findings(rel, fh.read(), size=False)
    return out


_WHY = {
    "too-big": "over the size cap (bytes) -- an agent cannot read it in one Read",
    "too-many-lines": "over the line cap -- Read without a limit only reads the first 2000 lines",
    "line-too-long": "a line over 2000 chars -- Read truncates it",
    "missing": "navigation file missing",
}


def deny_text(findings: List[Dict]) -> str:
    lines = ["⛔ Docs exceed the \"an agent can read it in one go\" caps:"]
    for f in findings[:30]:
        where = "%s:%d" % (f["path"], f["line"]) if f["line"] else f["path"]
        lines.append("  - %s  %s (actual %s > cap %s)" % (where, _WHY.get(f["kind"], f["kind"]), f["actual"], f["limit"]))
    if len(findings) > 30:
        lines.append("  ... %d in total" % len(findings))
    lines.append("Fix: read `%s` -- details / history / measurements go into the design doc "
                 "(docs/design/<feature>.md); AGENTS.md / REVIEW_GUIDE.md keep only a one-line pointer; break long "
                 "lines at sentence ends. Do not raise the caps or delete this lint." % GUIDE)
    return "\n".join(lines)
