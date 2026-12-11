# -*- coding: utf-8 -*-
"""testhygiene -- pure-function scanner for "do the test files have teeth under pytest" (AST, zero IO; lint
`tests/test_test_hygiene.py`).

Ported from dev-harness `lib/testhygiene.py` (1558 lines; the six legs relevant to this repo are kept, with rules and
escape-hatch semantics verbatim):
  C1 `ledger_fake_green`   a ledger-style `check()` only appends to a module-level ledger and never raises, and no
                           test_* asserts on the ledger -> pytest reports all green while real failures are swallowed
                           (real dev-harness incident: two red asserts went unnoticed for a week).
  C2 `needs_syspath`       imports `model_accounts` / a module from devtools/lib without the file touching sys.path
                           -> collect ERROR when run alone; the full run only "happens" to work because another file
                           inserted the path first (real failures masked by import errors).
  C3 `import_time_exits`   module-level `sys.exit` / `raise SystemExit` -> collection crashes (xdist workers die).
  C4 `repo_root_tempdirs`  `tempfile.mkdtemp(dir=REPO)` -> leftovers dirty the worktree; temp dirs always go to the
                           system TMPDIR / tmp_path.
  C5 `self_referential_asserts` expected value taken from the asserted object itself (`assert x == x` / expected
                           string built from the tested function's own arguments) -> always green.
  C6 `raw_source_reads`    a test reads this repo's source (.py / .sh / bin / githooks) for text asserts without
                           `srccode.code_of` -> asserts collide with comments: false green (code deleted, comment
                           remains) or false red (a comment saying "deliberately not using X").
Escape hatch: `# testhygiene: ok(<real reason>)` within the top 50 lines of the file (covers C1 / C2 / C6); C5 is
line-level `# testhygiene: selfref-ok(<real reason>)`; C3 / C4 are narrow enough that a hit is a real problem, so
there is no way out.
Positioning: AST shape checks, not real runs -- the authoritative check is always mutation testing
(`devtools/mutate`). A false red costs more than a miss (this runs in pre-push), so every leg allows when undecidable.
"""
from __future__ import annotations

import ast
import io
import re
import tokenize

CHECK_HELPER_NAMES = ("check", "ck", "_check", "_ck", "expect", "_expect")
SOFT_LEDGER_NAMES = {"warns", "warnings", "notes", "soft", "hints", "infos"}
REPO_ROOT_NAMES = {"REPO", "REPO_ROOT", "ROOT", "_REPO", "_ROOT"}
#: C6: reading these counts as "reading this repo's source" -- these dirs appear in the path pieces, or it ends with
#: these extensions.
SOURCE_DIRS = ("src", "bin", "devtools", "githooks")
SOURCE_EXTS = (".py", ".sh")
_DEF_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


def _parse(src: str):
    try:
        return ast.parse(src or "")
    except SyntaxError:
        return None


# ── escape hatch ──────────────────────────────────────────────────────────────────
_PRAGMA_RE = re.compile(r"testhygiene:\s*ok\s*\(")
_SELFREF_PRAGMA_RE = re.compile(r"testhygiene:\s*selfref-ok\s*\(")
_PLACEHOLDER = {"x", "xx", "tbd", "todo", "fixme", "n/a", "na", "?", "??", "...", "…", "placeholder",
                "skip", "whatever", "ignore", "later", "none"}
PRAGMA_MAX_LINES = 50


def _comments(src: str):
    try:
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type == tokenize.COMMENT:
                yield tok.start[0], tok.string
    except (tokenize.TokenError, IndentationError, SyntaxError, ValueError):
        return


def _payload(comment: str, rx) -> str:
    m = rx.search(comment)
    if not m:
        return ""
    depth, out = 1, []
    for ch in comment[m.end():]:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                break
        out.append(ch)
    return "".join(out).strip().strip("\"'")


def reason_ok(reason: str) -> bool:
    reason = (reason or "").strip()
    if not reason or reason.lower() in _PLACEHOLDER:
        return False
    return len(reason) >= 4


def pragma_state(src: str) -> tuple:
    """File-top escape hatch -> ("none"|"bad"|"ok", reason). Only real comments count (tokenize); a mention in a
    docstring does not."""
    for ln, text in _comments(src):
        if ln > PRAGMA_MAX_LINES:
            break
        if _PRAGMA_RE.search(text):
            reason = _payload(text, _PRAGMA_RE)
            return ("ok", reason) if reason_ok(reason) else ("bad", reason or None)
    return ("none", None)


def _selfref_waived_lines(src: str) -> set:
    return {ln for ln, text in _comments(src)
            if _SELFREF_PRAGMA_RE.search(text) and reason_ok(_payload(text, _SELFREF_PRAGMA_RE))}


# ── shared primitives ─────────────────────────────────────────────────────────────────
def _is_main_guard(node) -> bool:
    if not isinstance(node, ast.If):
        return False
    t = node.test
    if not (isinstance(t, ast.Compare) and len(t.ops) == 1 and isinstance(t.ops[0], ast.Eq)):
        return False
    sides = [t.left, t.comparators[0]]
    return (any(isinstance(x, ast.Name) and x.id == "__name__" for x in sides)
            and any(isinstance(x, ast.Constant) and x.value == "__main__" for x in sides))


def _walk_pruned(node, stop=None):
    """Like ast.walk, but prunes function / lambda bodies (definitions only, not executed at import) and subtrees where
    `stop(n)` is true."""
    stack, first = [node], True
    while stack:
        n = stack.pop()
        if not first and (isinstance(n, _DEF_NODES) or (stop is not None and stop(n))):
            continue
        first = False
        stack.extend(ast.iter_child_nodes(n))
        yield n


def _is_exit_call(node) -> bool:
    return (isinstance(node, ast.Call)
            and ((isinstance(node.func, ast.Name) and node.func.id in ("exit", "quit"))
                 or (isinstance(node.func, ast.Attribute) and node.func.attr in ("exit", "_exit")
                     and isinstance(node.func.value, ast.Name) and node.func.value.id in ("sys", "os"))))


def _is_abort_stmt(st) -> bool:
    if isinstance(st, (ast.Raise, ast.Assert)):
        return True
    if isinstance(st, ast.Expr) and isinstance(st.value, ast.Call):
        f = st.value.func
        if isinstance(f, ast.Attribute) and f.attr == "fail":
            return True
        if _is_exit_call(st.value):
            return True
    return False


# ── C1 ledger-style fake green ────────────────────────────────────────────────────────────
def _module_ledgers(tree) -> set:
    out = set()
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets, value = [node.target], node.value
        else:
            continue
        if isinstance(value, ast.List) and not value.elts:
            out.update(t.id for t in targets if isinstance(t, ast.Name) and t.id.lstrip("_") not in SOFT_LEDGER_NAMES)
    return out


def _appends_to(node, names: set) -> bool:
    return any(isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "append"
               and isinstance(n.func.value, ast.Name) and n.func.value.id in names for n in ast.walk(node))


def _raises_on_failure(func, ledgers: set) -> bool:
    """The helper really aborts **on the failure path**: `raise` / `assert` / `*.fail()` / `sys.exit()` in the same
    branch as the append. (A raise for argument validation / in dead code does not count -- dev-harness round 3 MF-G
    showed both counterexamples get certified as "has teeth" by a mere "there is a raise in the body".)"""
    def _scan(stmts):
        if any(_appends_to(st, ledgers) for st in stmts) and any(_is_abort_stmt(st) for st in stmts):
            return True
        for st in stmts:
            for attr in ("body", "orelse", "finalbody"):
                sub = getattr(st, attr, None)
                if isinstance(sub, list) and _scan(sub):
                    return True
            for h in getattr(st, "handlers", []) or []:
                if _scan(h.body):
                    return True
        return False
    return _scan(func.body)


def ledger_fake_green(src: str) -> dict:
    """-> {} fine; otherwise {"helpers": [...], "ledgers": [...]} (ledger helpers never raise, and no test_* asserts
    on the ledger)."""
    tree = _parse(src)
    if tree is None:
        return {}
    ledgers = _module_ledgers(tree)
    if not ledgers:
        return {}
    toothless = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and n.name in CHECK_HELPER_NAMES and _appends_to(n, ledgers) and not _raises_on_failure(n, ledgers)]
    if not toothless:
        return {}
    for n in tree.body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test"):
            for a in ast.walk(n):
                if isinstance(a, ast.Assert) and any(isinstance(x, ast.Name) and x.id in ledgers
                                                     for x in ast.walk(a.test)):
                    return {}
    return {"helpers": [h.name for h in toothless], "ledgers": sorted(ledgers)}


# ── C2 self-sufficiency ────────────────────────────────────────────────────────────────
def needs_syspath(src: str, lib_modules: set) -> list:
    """Imports a top-level name from `lib_modules` without touching sys.path anywhere in the file -> the hit module
    names (sorted)."""
    tree = _parse(src)
    if tree is None:
        return []
    imported = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            imported.update(a.name.split(".")[0] for a in n.names)
        elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
            imported.add(n.module.split(".")[0])
    hit = imported & set(lib_modules)
    if not hit:
        return []

    def _is_sys_path(node):
        return (isinstance(node, ast.Attribute) and node.attr == "path"
                and isinstance(node.value, ast.Name) and node.value.id == "sys")

    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
            if n.func.attr in ("insert", "append", "extend") and _is_sys_path(n.func.value):
                return []
            if n.func.attr == "addsitedir":
                return []
        elif isinstance(n, ast.AugAssign) and _is_sys_path(n.target):
            return []
        elif isinstance(n, ast.Assign) and any(isinstance(t, ast.Subscript) and _is_sys_path(t.value)
                                               for t in n.targets):
            return []
    return sorted(hit)


# ── C3 module-level exit ────────────────────────────────────────────────────────────
def import_time_exits(src: str) -> list:
    tree = _parse(src)
    if tree is None:
        return []
    out = []
    for node in [n for n in tree.body if not (isinstance(n, _DEF_NODES) or _is_main_guard(n))]:
        for n in _walk_pruned(node, stop=_is_main_guard):
            if isinstance(n, ast.Raise):
                exc = n.exc
                nm = exc.func if isinstance(exc, ast.Call) else exc
                if isinstance(nm, ast.Name) and nm.id == "SystemExit":
                    out.append(n.lineno)
            elif _is_exit_call(n):
                out.append(n.lineno)
    return sorted(set(out))


# ── C4 temp dirs created under the repo root ──────────────────────────────────────────────────────
def repo_root_tempdirs(src: str) -> list:
    tree = _parse(src)
    if tree is None:
        return []
    out = []
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        name = n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
        if name not in ("mkdtemp", "mkstemp", "TemporaryDirectory", "NamedTemporaryFile"):
            continue
        for kw in n.keywords:
            if kw.arg == "dir" and isinstance(kw.value, ast.Name) and kw.value.id in REPO_ROOT_NAMES:
                out.append(n.lineno)
    return sorted(set(out))


# ── C5 self-referential asserts ──────────────────────────────────────────────────────────────
SELFREF_ADAPTORS = {
    "len", "set", "list", "sorted", "tuple", "dict", "frozenset", "str", "int", "float", "bool", "repr", "type",
    "sum", "abs", "round", "reversed", "enumerate", "zip", "min", "max", "any", "all", "bytes", "id", "hash",
    "json.loads", "json.dumps", "os.path.join", "os.path.basename", "os.path.dirname", "os.path.abspath",
    "os.path.realpath", "os.path.normpath", "Path", "pathlib.Path",
}


def _dotted_name(node):
    bits = []
    while isinstance(node, ast.Attribute):
        bits.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        bits.append(node.id)
        return ".".join(reversed(bits))
    return None


def _single_assign_map(scope) -> dict:
    seen, val = {}, {}
    for sub in ast.walk(scope):
        if isinstance(sub, ast.Assign) and len(sub.targets) == 1 and isinstance(sub.targets[0], ast.Name):
            n = sub.targets[0].id
            seen[n] = seen.get(n, 0) + 1
            val[n] = sub.value
    return {n: v for n, v in val.items() if seen.get(n) == 1}


def _spliced_string(node) -> bool:
    if isinstance(node, ast.JoinedStr):
        return True
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Mod, ast.Add)):
        return any(isinstance(s, ast.Constant) and isinstance(s.value, str) for s in ast.walk(node))
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("format", "join") and isinstance(node.func.value, ast.Constant)
            and isinstance(node.func.value.value, str))


def self_referential_asserts(src: str) -> list:
    """-> [(lineno, why)]. Both sides textually identical (no calls, not literals) / expected string built from the
    tested function's own arguments."""
    tree = _parse(src)
    if tree is None:
        return []
    waived = _selfref_waived_lines(src)
    funcs = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    hits = []
    for scope in [tree] + funcs:
        amap = _single_assign_map(scope)
        for cmp_ in ast.walk(scope):
            if not (isinstance(cmp_, ast.Compare) and len(cmp_.ops) == 1
                    and isinstance(cmp_.ops[0], (ast.Eq, ast.NotEq))):
                continue
            ln = cmp_.lineno
            if ln in waived:
                continue
            if isinstance(scope, ast.Module) and any(f.lineno <= ln <= (f.end_lineno or f.lineno) for f in funcs):
                continue
            left, right = cmp_.left, cmp_.comparators[0]
            if (ast.dump(left) == ast.dump(right) and not isinstance(left, ast.Constant)
                    and not any(isinstance(s, ast.Call) for s in ast.walk(left))):
                hits.append((ln, "both sides textually identical (`%s`) -> always %s" % (
                    ast.unparse(left), "true" if isinstance(cmp_.ops[0], ast.Eq) else "false")))
                continue
            for actual, expected in ((left, right), (right, left)):
                if not _spliced_string(expected):
                    continue
                call = actual if isinstance(actual, ast.Call) else \
                    (amap.get(actual.id) if isinstance(actual, ast.Name) else None)
                if not isinstance(call, ast.Call):
                    continue
                callee = _dotted_name(call.func)
                if callee is None or callee in SELFREF_ADAPTORS:
                    continue
                args = {ast.dump(a): a for a in list(call.args) + [k.value for k in call.keywords if k.arg]
                        if not isinstance(a, (ast.Constant, ast.Starred))}
                shared = set(args) & {ast.dump(s) for s in ast.walk(expected)
                                      if isinstance(s, (ast.Name, ast.Attribute, ast.Subscript, ast.Call))}
                if shared:
                    hits.append((ln, "expected value is built from %s()'s own argument `%s`"
                                 % (callee, ast.unparse(args[sorted(shared)[0]]))))
                    break
    return sorted(set(hits))


# ── C6 raw source reads for text asserts ────────────────────────────────────────────────────
def _path_pieces(node) -> list:
    """String pieces statically visible in a path expression (`os.path.join(REPO, "src", "x.py")` /
    `REPO / "bin" / "x"` / f-string)."""
    return [n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def _anchored_at_repo(node, pieces: list) -> bool:
    """The path is anchored at **this repo**: the expression has a repo-root variable (`REPO` / `ROOT` ...) or
    `__file__`, or is a relative path starting with src/ bin/ ... (anything anchored at `tmp_path` / a fixture repo
    variable is a file the test created itself, not this repo's source)."""
    names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
    if names & (REPO_ROOT_NAMES | {"__file__"}):
        return True
    first = pieces[0].replace("\\", "/").lstrip("./").split("/")[0] if pieces else ""
    return first in SOURCE_DIRS


def _is_source_path(pieces: list) -> bool:
    parts = []
    for p in pieces:
        parts += [x for x in p.replace("\\", "/").split("/") if x]
    if not parts:
        return False
    if parts[-1].endswith(SOURCE_EXTS):
        return True
    return any(x in ("bin", "githooks") for x in parts[:-1]) and "." not in parts[-1]


_READ_METHODS = {"read_text", "read_bytes"}


def raw_source_reads(src: str) -> list:
    """Line numbers in a test file that read this repo's source **without code_of** (`open(<source path>)` /
    `Path(<source path>).read_text()`). If the file uses any of `code_of` / `code_lines` / `python_code` /
    `shell_code` -> it is taken to use the shared rule, and the whole file passes."""
    tree = _parse(src)
    if tree is None:
        return []
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | \
            {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    if names & {"code_of", "code_lines", "python_code", "shell_code"}:
        return []
    amap = _single_assign_map(tree)
    out = []
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        target = None
        if isinstance(n.func, ast.Name) and n.func.id == "open" and n.args:
            mode = n.args[1] if len(n.args) > 1 else next((k.value for k in n.keywords if k.arg == "mode"), None)
            if isinstance(mode, ast.Constant) and isinstance(mode.value, str) and any(c in mode.value for c in "wax"):
                continue
            target = n.args[0]
        elif isinstance(n.func, ast.Attribute) and n.func.attr in _READ_METHODS:
            target = n.func.value
        if target is None:
            continue
        expr = amap[target.id] if isinstance(target, ast.Name) and target.id in amap else target
        pieces = _path_pieces(expr)
        if _is_source_path(pieces) and _anchored_at_repo(expr, pieces):
            out.append(n.lineno)
    return sorted(set(out))
