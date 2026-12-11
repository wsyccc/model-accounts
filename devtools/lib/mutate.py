# -*- coding: utf-8 -*-
"""mutate -- mutation probe: "does the lock I added actually have teeth?" Put the bug back; the named tests must turn
red. CLI = `devtools/mutate`.

Ported from dev-harness `lib/brainmutate/` (rule half nearly verbatim: anchor states / red cases / verdicts; execution
half simplified). The key simplification: **always mutate inside a copy of the repo** (`build_sandbox`: copies tracked
+ untracked source files, `.venv` symlinked in) and never touch the worktree => dev-harness's "restore self-proof /
journal / singleton lock / self-healing after SIGKILL" machinery is not needed at all (those are pitfalls of editing
source in someone else's worktree). Each mutation is still restored and its sha checked afterwards (no bleed into
the next one even inside the copy).

spec (JSON):
    {"test_cmd": "optional, top-level default command (string or array)",
     "mutations": [{"label": "m1", "file": "src/.../x.py", "old": "original", "new": "mutated",
                    "tests": ["tests/test_x.py::test_a"],          # without test_cmd: .venv/bin/python -m pytest -q -x <tests>
                    "test_cmd": "optional override", "expect_red": ["test_a"], "why": "what this lock guards"}]}
Verdicts: `red` (good: tests went red after mutating) / `no-teeth` (bad: still all green) / `expect-miss` (bad: what
went red is not the named case) / `error` (probe did not run: anchor not unique / not found / baseline already red /
timeout). Exit code: any no-teeth|expect-miss -> 1; otherwise any error -> 2; all red -> 0.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import sys
import tempfile

_LIB_DIR = os.path.dirname(os.path.realpath(__file__))
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

import childproc  # noqa: E402

DEFAULT_TIMEOUT_S = 600
DEFAULT_PYTEST = (".venv/bin/python", "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider")
V_RED, V_NO_TEETH, V_EXPECT_MISS, V_ERROR = "red", "no-teeth", "expect-miss", "error"
FAIL_VERDICTS = frozenset({V_NO_TEETH, V_EXPECT_MISS})
SANDBOX_SKIP = frozenset({".git", ".venv", "venv", "__pycache__", ".pytest_cache", "node_modules", "build", "dist"})


class SpecError(ValueError):
    pass


def normalize_cmd(value, *, where: str) -> list:
    if isinstance(value, str):
        cmd = shlex.split(value)
    elif isinstance(value, list) and all(isinstance(x, str) for x in value):
        cmd = list(value)
    else:
        raise SpecError("%s must be a string or an array of strings" % where)
    if not cmd:
        raise SpecError("%s is empty" % where)
    return cmd


def load_spec(data) -> list:
    if not isinstance(data, dict):
        raise SpecError("spec top level must be a JSON object")
    raw = data.get("mutations")
    if not isinstance(raw, list) or not raw:
        raise SpecError("spec.mutations must be a non-empty array")
    default_cmd = data.get("test_cmd")
    points, labels = [], set()
    for idx, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise SpecError("mutations[%d] must be an object" % idx)
        label = str(item.get("label") or "m%d" % idx).strip()
        if label in labels:
            raise SpecError("duplicate label: %s" % label)
        labels.add(label)
        path, old, new = item.get("file"), item.get("old"), item.get("new")
        if not isinstance(path, str) or not path.strip():
            raise SpecError("%s: file missing" % label)
        if not isinstance(old, str) or not old:
            raise SpecError("%s: old must be a non-empty string" % label)
        if not isinstance(new, str):
            raise SpecError("%s: new must be a string" % label)
        if old == new:
            raise SpecError("%s: old and new are identical = no mutation" % label)
        tests = item.get("tests") or []
        if isinstance(tests, str):
            tests = [tests]
        cmd_value = item.get("test_cmd", default_cmd)
        if cmd_value is not None:
            cmd = normalize_cmd(cmd_value, where="%s.test_cmd" % label)
        elif tests:
            cmd = list(DEFAULT_PYTEST) + list(tests)
        else:
            raise SpecError("%s: neither test_cmd nor tests" % label)
        expect = item.get("expect_red") or []
        if isinstance(expect, str):
            expect = [expect]
        points.append({"label": label, "file": path.strip(), "old": old, "new": new, "cmd": cmd,
                       "expect_red": [x for x in expect if isinstance(x, str) and x.strip()],
                       "why": str(item.get("why") or "").strip()})
    return points


# ── anchors ────────────────────────────────────────────────────────────────────
ANCHOR_OK, ANCHOR_MISSING, ANCHOR_AMBIGUOUS, ANCHOR_NEW_PRESENT = "ok", "missing", "ambiguous", "new-present"


def anchor_state(src: str, old: str, new: str) -> str:
    """The anchor must occur **exactly once** (otherwise the edit may hit a lookalike function); `new` already present
    = indistinguishable after mutating. Nesting is discounted: `x = 1` -> `# x = 1` (old ⊂ new) and `a and b` -> `a`
    (new ⊂ old) are both common."""
    old_n = src.count(old)
    new_n = src.count(new) if new else 0
    eff_old = old_n - (new_n if (new and old in new) else 0)
    eff_new = new_n - (old_n if (new and new in old) else 0)
    if eff_old > 1:
        return ANCHOR_AMBIGUOUS
    if eff_old == 1:
        return ANCHOR_OK if eff_new <= 0 else ANCHOR_NEW_PRESENT
    return ANCHOR_MISSING


# ── test output -> which cases are red ─────────────────────────────────────────────────────────
_SUMMARY_RE = re.compile(r"^(?:FAILED|ERROR)[ \t]+(.*)$", re.M)
_CASE_RE = re.compile(r"^[\w./\\+@-]+\.py(::.+)?$")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def node_id_from_summary(rest: str) -> str:
    """Text after `FAILED ` -> node id (drops ` - error message`; tracks bracket depth so spaces inside parametrized
    ids do not cut it)."""
    depth = 0
    for i, ch in enumerate(rest):
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth = max(0, depth - 1)
        elif depth == 0 and ch.isspace():
            return rest[:i]
    if depth:
        return rest.split(None, 1)[0] if rest.split() else ""
    return rest


def failed_cases(output: str) -> set:
    text = _ANSI_RE.sub("", output or "")
    found = (node_id_from_summary(m.group(1).rstrip()) for m in _SUMMARY_RE.finditer(text))
    return {c for c in found if _CASE_RE.match(c)}


def case_matches(caught: str, want: str) -> bool:
    """Three forms: exact / case name only / file only; never substring matching (`test_a` must not hit `test_abc`).
    The parametrize suffix is stripped from the caught side."""
    def _m(c):
        return c == want or c.endswith("::" + want) or c.startswith(want + "::")
    if _m(caught):
        return True
    head, sep, tail = caught.rpartition("::")
    cut = tail.find("[")
    return cut > 0 and _m(head + sep + tail[:cut])


def missing_expected(caught: set, expect_red: list) -> list:
    return [w for w in expect_red if not any(case_matches(c, w) for c in caught)]


def verdict(rc: int, caught: set, expect_red: list) -> str:
    if rc == 0:
        return V_NO_TEETH
    if caught and expect_red and missing_expected(caught, expect_red):
        return V_EXPECT_MISS
    return V_RED


def exit_code(results: list) -> int:
    if any(r["verdict"] in FAIL_VERDICTS for r in results):
        return 1
    if any(r["verdict"] == V_ERROR for r in results):
        return 2
    return 0


# ── execution ────────────────────────────────────────────────────────────────────
def build_sandbox(repo: str, dest=None) -> str:
    """A copy of the repo (skips .git / .venv / caches; `.venv` symlinked back to the original)."""
    dest = dest or tempfile.mkdtemp(prefix="model-accounts-mutate-")

    def _ignore(_d, names):
        return [n for n in names if n in SANDBOX_SKIP or n.endswith(".pyc")]

    shutil.copytree(repo, dest, ignore=_ignore, symlinks=True, dirs_exist_ok=True)
    venv = os.path.join(repo, ".venv")
    if os.path.isdir(venv):
        os.symlink(venv, os.path.join(dest, ".venv"))
    return dest


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _resolve(root: str, rel: str) -> str:
    p = os.path.realpath(os.path.join(root, rel))
    if not p.startswith(os.path.realpath(root) + os.sep) or not os.path.isfile(p):
        raise SpecError("mutation target outside the repo / missing: %s" % rel)
    return p


def run_points(points: list, *, repo: str, timeout_s: float = DEFAULT_TIMEOUT_S, log=print, keep: bool = False) -> list:
    sandbox = build_sandbox(repo)
    results = []
    try:
        baseline = {}
        for p in points:
            key = tuple(p["cmd"])
            if key not in baseline:
                r = childproc.run(p["cmd"], cwd=sandbox, timeout_s=timeout_s)
                baseline[key] = r
                log("▶ baseline %s -> rc=%d" % (" ".join(key), r["rc"]))
        for p in points:
            res = {"label": p["label"], "file": p["file"], "why": p["why"], "caught": [], "verdict": V_ERROR,
                   "note": ""}
            results.append(res)
            base = baseline[tuple(p["cmd"])]
            if base["rc"] != 0:
                res["note"] = "baseline (unmutated) is not green rc=%d -- a red proves nothing; fix the baseline first" % base["rc"]
                continue
            try:
                path = _resolve(sandbox, p["file"])
            except SpecError as e:
                res["note"] = str(e)
                continue
            with open(path, "rb") as fh:
                orig = fh.read()
            src = orig.decode("utf-8", "replace")
            st = anchor_state(src, p["old"], p["new"])
            if st != ANCHOR_OK:
                res["note"] = "anchor %s (must occur exactly once, with the mutated string absent)" % st
                continue
            mutated = src.replace(p["old"], p["new"], 1).encode("utf-8")
            try:
                with open(path, "wb") as fh:
                    fh.write(mutated)
                r = childproc.run(p["cmd"], cwd=sandbox, timeout_s=timeout_s)
            finally:
                with open(path, "wb") as fh:
                    fh.write(orig)
            with open(path, "rb") as fh:
                if _sha(fh.read()) != _sha(orig):
                    raise RuntimeError("sha mismatch after restore: %s (copy %s)" % (p["file"], sandbox))
            if r["timed_out"]:
                res["note"] = "test command timed out (%ds)" % timeout_s
                continue
            caught = failed_cases(r["output"])
            res["caught"] = sorted(caught)
            res["verdict"] = verdict(r["rc"], caught, p["expect_red"])
            if res["verdict"] == V_RED and not caught:
                res["note"] = "red but no case names could be extracted (collection crash / non-pytest command) -- check the output yourself"
            elif res["verdict"] == V_EXPECT_MISS:
                res["note"] = "named cases did not go red: %s" % ", ".join(missing_expected(caught, p["expect_red"]))
            elif res["verdict"] == V_NO_TEETH:
                res["note"] = "tests still all green after mutating -- this lock has no teeth"
            log("  %-12s %-28s %s" % (res["verdict"], res["label"], ", ".join(res["caught"][:3]) or res["note"]))
    finally:
        if keep:
            log("copy kept: %s" % sandbox)
        else:
            shutil.rmtree(sandbox, ignore_errors=True)
    return results


def report(results: list) -> str:
    lines = ["%-12s %-28s %s" % ("verdict", "label", "caught / note")]
    for r in results:
        lines.append("%-12s %-28s %s" % (r["verdict"], r["label"],
                                         ", ".join(r["caught"]) if r["caught"] else r["note"]))
    n = {v: sum(1 for r in results if r["verdict"] == v) for v in (V_RED, V_NO_TEETH, V_EXPECT_MISS, V_ERROR)}
    lines.append("--- %d total: red %d / no-teeth %d / expect-miss %d / error %d" % (
        len(results), n[V_RED], n[V_NO_TEETH], n[V_EXPECT_MISS], n[V_ERROR]))
    return "\n".join(lines)


def load_spec_file(path: str) -> list:
    with open(path, encoding="utf-8") as fh:
        try:
            data = json.load(fh)
        except ValueError as e:
            raise SpecError("spec is not valid JSON: %s" % e) from None
    return load_spec(data)
