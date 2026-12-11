# -*- coding: utf-8 -*-
"""atomicwritelint -- pure-function rules for "should this file write be atomic" (lint `tests/test_atomic_write.py`).

Ported from dev-harness `lib/atomicwritelint.py`. The problem: `open(path, "w")` truncates first and then writes in
chunks, so another process can read an empty / half-written file in between (dev-harness measured 36%~74% of reads
seeing broken JSON with direct writes, 0 with atomic writes). Files in this repo that "one process writes and another
reads on its own schedule" (the caller key hash cache -- the proxy reads it on every request and
`serve keys set-hash` rotates it without restarting the proxy; the pf render bundle -- applied by an operator via
sudo) always go through `model_accounts._internal.atomicio` (temp file in the same dir + os.replace).
Two legs (both required):
  A `guarded_findings`  named list `GUARDED`: no direct write at all inside these function bodies (the target variable
                        is usually just p / path, invisible to the vocabulary leg).
                        **Add a line here for every new write point read by another process.**
  B `dropoff_findings`  vocabulary discovery: repo-wide scan; a direct write whose target path expression (after
                        resolving one assignment) hits `DROPOFF_TOKENS` -> red. New files / functions cannot escape,
                        no reliance on someone remembering to update the list.
Direct write = `open(p, "w...")` / `Path.write_text|write_bytes` / `shutil.copy|copy2|copyfile|copyfileobj` (dst).
Append mode (`"a"`) does not count: single-line O_APPEND writes are this repo's convention for usage logs.
Escape hatch: `# atomicio: ok(<real reason, >= 4 chars>)` on that line or the line above.
"""
from __future__ import annotations

import ast
import os
import re
from typing import Iterable, NamedTuple


class Finding(NamedTuple):
    relpath: str
    lineno: int
    func: str
    form: str
    target: str
    context: str


#: Named write functions (repo-relative path -> set of function names): not a single direct write is allowed inside
#: them. Step 1 of the account-pool migration (2026-11-30) registered the writers of "state / credentials / ledgers
#: read by other processes" (all already use `_internal.atomicio`; registered = reverting to a direct write goes red).
#: For each new writer of that kind add a line here (and update the independently written expectation in
#: tests/test_atomic_write.py).
#: Two unregistered sites (moved verbatim, already "temp file + os.replace"): `balance.py::save_cache` (fixed temp
#: name `<path>.tmp`) and `carryover.py::carry` (copy2 to a pid temp name, then replace) -- see
#: `docs/design/failover.md` §3.
GUARDED: dict = {
    "src/model_accounts/authalert.py": frozenset({"update_state"}),
    "src/model_accounts/apileg.py": frozenset({"update"}),
    "src/model_accounts/codexauto.py": frozenset({"_save_private_json"}),
    "src/model_accounts/codexquota.py": frozenset({"snapshot"}),
    "src/model_accounts/codexsync.py": frozenset({"write_auth_file"}),
    "src/model_accounts/codexrejected.py": frozenset({"_write_ledger", "record_unstarted", "_take_legacy"}),
    "src/model_accounts/codexrefresh.py": frozenset({"_write_private_json", "_materialize"}),
    "src/model_accounts/tokensync.py": frozenset({"write_origin", "write_token_file"}),
    # step-2 ledger: flush writes back the unsent batch and the last flush result (`ledger status` reads it in another
    # process)
    "src/model_accounts/ledgerdb.py": frozenset({"_settle", "_write_last"}),
}
DROPOFF_TOKENS: tuple = ("key_dir", "hash_file", "sha256", "handoff", "bundle", "pf_dir")
SCAN_ROOTS: tuple = ("src", "bin", "devtools", "githooks")
ESCAPE_RE = re.compile(r"#\s*atomicio:\s*ok\(\s*(?P<why>[^)]{4,})\)")
_SHUTIL_COPY = frozenset({"copy", "copy2", "copyfile", "copyfileobj"})


def _escaped(lines: list, lineno: int) -> bool:
    return any(0 <= i < len(lines) and ESCAPE_RE.search(lines[i]) for i in (lineno - 1, lineno - 2))


def _mode_is_write(node: ast.Call) -> bool:
    m = node.args[1] if len(node.args) >= 2 else None
    for kw in node.keywords:
        if kw.arg == "mode":
            m = kw.value
    return isinstance(m, ast.Constant) and isinstance(m.value, str) and m.value.startswith("w")


def _resolve_target(assigns: dict, seg: str, lineno: int, depth: int = 3) -> str:
    """Resolve a bare name to the expression of its latest assignment (`path = os.path.join(key_dir, ...)`; a loose
    approximation, at most 3 levels)."""
    seen, cur = set(), (seg or "").strip()
    for _ in range(depth):
        name = cur.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or name in seen:
            break
        seen.add(name)
        prior = [(ln, s) for ln, s in assigns.get(name, []) if ln <= lineno]
        if not prior:
            break
        cur = prior[-1][1]
        seg = seg + " ⇐ " + cur
    return seg


def raw_writes(src: str, relpath: str) -> list:
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return []
    lines = src.splitlines()
    owner: dict = {id(tree): "<module>"}

    def walk(node, fname):
        for child in ast.iter_child_nodes(node):
            nf = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else fname
            owner[id(child)] = nf
            walk(child, nf)

    walk(tree, "<module>")
    assigns: dict = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        seg = (ast.get_source_segment(src, value) or "").strip()
        for t in targets:
            if isinstance(t, ast.Name):
                assigns.setdefault(t.id, []).append((node.lineno, seg))
    for v in assigns.values():
        v.sort()
    out = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        form, target = "", None
        if isinstance(node.func, ast.Name) and node.func.id == "open" and _mode_is_write(node):
            form, target = "open-w", (node.args[0] if node.args else None)
        elif isinstance(node.func, ast.Attribute) and node.func.attr in ("write_text", "write_bytes"):
            form, target = node.func.attr, node.func.value
        elif (isinstance(node.func, ast.Attribute) and node.func.attr in _SHUTIL_COPY
              and isinstance(node.func.value, ast.Name) and node.func.value.id == "shutil"):
            form, target = "shutil-" + node.func.attr, (node.args[1] if len(node.args) >= 2 else None)
        if not form or _escaped(lines, node.lineno):
            continue
        seg = (ast.get_source_segment(src, target) or "").strip() if target is not None else ""
        out.append(Finding(relpath, node.lineno, owner.get(id(node), "<module>"), form, seg[:120],
                           _resolve_target(assigns, seg, node.lineno)[:300]))
    return out


def guarded_findings(relpath: str, src: str) -> list:
    names = GUARDED.get(relpath.replace("\\", "/"))
    if not names:
        return []
    return [f for f in raw_writes(src, relpath) if f.func in names]


def dropoff_findings(relpath: str, src: str) -> list:
    return [f for f in raw_writes(src, relpath) if any(t in f.context.lower() for t in DROPOFF_TOKENS)]


def _is_python_source(path: str) -> bool:
    if path.endswith(".py"):
        return True
    if os.path.splitext(path)[1]:
        return False
    try:
        with open(path, "rb") as fh:
            first = fh.readline(200)
    except OSError:
        return False
    return first.startswith(b"#!") and b"python" in first


def iter_repo_sources(repo: str, roots: Iterable = SCAN_ROOTS):
    skip = {"__pycache__", "node_modules", ".venv", "venv", ".git"}
    for root in roots:
        base = os.path.join(repo, root)
        if not os.path.isdir(base):
            continue
        for dp, dns, fns in os.walk(base):
            dns[:] = sorted(d for d in dns if d not in skip)
            for fn in sorted(fns):
                p = os.path.join(dp, fn)
                if not _is_python_source(p):
                    continue
                try:
                    with open(p, encoding="utf-8", errors="replace") as fh:
                        yield os.path.relpath(p, repo).replace(os.sep, "/"), fh.read()
                except OSError:
                    continue
