# -*- coding: utf-8 -*-
"""prepush -- all logic of `githooks/pre-push`: run the full test suite on **the content being pushed**, reject the
push if red; verify the version when a release tag is pushed.

Ported from the skeleton of dev-harness `githooks/pre-push` (645 lines there, also with receipts / narrow waivers for
knowledge cards / identity gate / push-hold, none of which this repo needs). Disciplines kept:
  - **never leave a skip hatch**: no env switch is read; the child env strips PYTEST_* / PYTHON* / GIT_*
    (`childproc.clean_env`), so `PYTEST_ADDOPTS=-k nothing git push` never reaches pytest. The interpreter is pinned
    to the repo's `.venv/bin/python` (PYTHON= is ignored).
  - **test the pushed content, not the dirty worktree**: each pushed commit is `git archive`d into a temp dir and run
    there (`.venv` symlinked in); uncommitted changes and untracked files in the worktree can neither help nor hurt
    the verdict.
  - **undecidable means blocked**: missing .venv / pytest-xdist, git archive failure, timeout, junit report unreadable
    or no tests ran -> push rejected with a clear reason.
  - the ref list git feeds into stdin must be drained (otherwise git's write side gets SIGPIPE and pushes fail
    randomly -> people start thinking about --no-verify).
  - empty stdin (remote moved ahead and git already rejected / already up to date) or deletes only -> nothing will be
    pushed -> no tests run.
Releases: pushing `refs/tags/vX.Y.Z` -> `src/model_accounts/__init__.py::__version__` in that commit must == X.Y.Z, and
that commit's CHANGELOG.md must have `## X.Y.Z` (rules in `release.py`); **and after this push that commit must be on
the remote `main`** (`tag_on_main_problems`, since 2026-10-25; pitfall card
`docs/pitfalls/devtools/release-tag-must-be-on-remote-main.md`): a remote without main has no default branch => a
caller's `pip install ...@vX.Y.Z` dies at `git rev-parse HEAD` after cloning; a tag pointing at a commit not merged
into main => the released version does not exist on the mainline. The remote main is taken from `refs/heads/main` in
the same push, otherwise asked live via `git ls-remote <remote> refs/heads/main` (the local `origin/main` tracking ref
is never trusted; it may be stale); undecidable -> blocked.
"""
from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile

_LIB_DIR = os.path.dirname(os.path.realpath(__file__))
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

import childproc  # noqa: E402
import release  # noqa: E402

ZERO = "0" * 40
#: Full test command (repo-root relative, run inside a copy of the pushed content). Parallelism 4: fast enough in
#: practice, and leaves cores for resident services on the same host.
TEST_ARGS = ("-m", "pytest", "-q", "-n", "4")
#: Upper bound for one full run (seconds). Exceeded = undecidable = push rejected (do not raise it to hide slow tests;
#: fix the slow tests).
TIMEOUT_S = 1800
REQUIRED_MODULES = ("pytest", "xdist", "pytest_timeout")


def parse_refs(text: str) -> list:
    """`<local ref> <local sha> <remote ref> <remote sha>` lines fed by git -> [dict]."""
    out = []
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) == 4:
            out.append({"local_ref": parts[0], "local_sha": parts[1], "remote_ref": parts[2],
                        "remote_sha": parts[3]})
    return out


def _git(repo: str, args: list, *, binary: bool = False):
    env = childproc.clean_env()
    p = subprocess.run(["git", "-C", repo, *args], capture_output=True, env=env, timeout=120,
                       stdin=subprocess.DEVNULL)
    if p.returncode != 0:
        return None
    return p.stdout if binary else p.stdout.decode("utf-8", "replace")


def _commit_of(repo: str, sha: str):
    out = _git(repo, ["rev-parse", "--verify", "-q", "%s^{commit}" % sha])
    return out.strip() if out else None


def release_problems(repo: str, refs: list) -> list:
    out = []
    for r in refs:
        if r["local_sha"] == ZERO or not r["remote_ref"].startswith("refs/tags/"):
            continue
        tag = r["remote_ref"][len("refs/tags/"):]
        if not release.TAG_LIKE_RE.match(tag):
            continue
        commit = _commit_of(repo, r["local_sha"])
        if not commit:
            out.append("tag %s does not point to a commit (or it cannot be resolved)" % tag)
            continue
        init = _git(repo, ["show", "%s:src/model_accounts/__init__.py" % commit])
        changelog = _git(repo, ["show", "%s:CHANGELOG.md" % commit])
        out += release.tag_problems(tag, release.version_from_init(init or ""), changelog)
    return out


def _release_tags(refs: list) -> list:
    """Release tags being pushed -> [(tag, commit sha)] (tag deletions / non-release tags excluded)."""
    out = []
    for r in refs:
        if r["local_sha"] == ZERO or not r["remote_ref"].startswith("refs/tags/"):
            continue
        tag = r["remote_ref"][len("refs/tags/"):]
        if release.TAG_RE.match(tag):
            out.append((tag, r["local_sha"]))
    return out


def remote_main(repo: str, refs: list, url) -> tuple:
    """Which commit the remote main will be after this push -> (sha or None, source). Uses main from the same push if
    present; otherwise asks the remote."""
    for r in refs:
        if r["remote_ref"] == "refs/heads/main" and r["local_sha"] != ZERO:
            return r["local_sha"], "main in the same push"
    if not url:
        return None, "remote URL unknown (git passed no pre-push arguments)"
    out = _git(repo, ["ls-remote", url, "refs/heads/main"])
    if out is None:
        return None, "git ls-remote %s failed" % url
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == "refs/heads/main":
            return parts[0], "the remote's current main"
    return None, "the remote has no refs/heads/main"


def _is_ancestor(repo: str, commit: str, tip: str):
    """commit is tip or an ancestor of it -> True / not -> False / undecidable (tip object missing locally) -> None."""
    env = childproc.clean_env()
    p = subprocess.run(["git", "-C", repo, "merge-base", "--is-ancestor", commit, tip], capture_output=True,
                       env=env, timeout=120, stdin=subprocess.DEVNULL)
    return True if p.returncode == 0 else (False if p.returncode == 1 else None)


def tag_on_main_problems(repo: str, refs: list, url) -> list:
    """Pushing a release tag: its commit must be on the remote main after this push (undecidable -> blocked)."""
    tags = _release_tags(refs)
    if not tags:
        return []
    tip, where = remote_main(repo, refs, url)
    if tip is None:
        return ["the remote must already have main before pushing %s (%s) -- without a default branch, callers "
                "installing by tag die at `git rev-parse HEAD` after cloning. Push main first (or in the same push: "
                "git push origin <branch>:main %s)" % (", ".join(t for t, _ in tags), where,
                                                                                " ".join(t for t, _ in tags))]
    out = []
    for tag, sha in tags:
        commit = _commit_of(repo, sha) or sha
        ok = _is_ancestor(repo, commit, tip)
        if ok is None:
            out.append("cannot tell whether %s is on the remote main (commit %s of %s missing locally) -> git fetch origin, then push" % (tag, where, tip[:12]))
        elif not ok:
            out.append("tag %s points to commit %s, which is not on %s (%s): merge it into main and push that first, then the tag" % (tag, commit[:12], where, tip[:12]))
    return out


def preflight(repo: str, python: str) -> list:
    if not os.access(python, os.X_OK):
        return ["%s missing -- run devtools/setup-dev first (creates .venv and installs requirements-dev.txt)" % python]
    miss = []
    for mod in REQUIRED_MODULES:
        r = childproc.run([python, "-c", "import %s" % mod], cwd=repo, timeout_s=60)
        if r["rc"] != 0:
            miss.append(mod)
    if miss:
        return ["%s lacks %s -- run devtools/setup-dev" % (python, ", ".join(miss))]
    return []


def export_tree(repo: str, commit: str, dest: str) -> None:
    """Export the content of `commit` (tracked files only) to dest."""
    blob = _git(repo, ["archive", "--format=tar", commit], binary=True)
    if blob is None:
        raise RuntimeError("git archive %s failed" % commit)
    with tarfile.open(fileobj=io.BytesIO(blob)) as tf:
        try:
            tf.extractall(dest, filter="data")
        except TypeError:          # old tarfile has no filter parameter
            tf.extractall(dest)


def junit_counts(path: str):
    """pytest `--junitxml` report -> {"tests","failures","errors","skipped"}; unreadable -> None (undecidable).
    Note: the verdict comes from the report, not the screen output: this repo's pytest.ini already has `-q`, and
    another `-q` = `-qq`, which does not even print the `N passed` line."""
    import xml.etree.ElementTree as ET  # noqa: PLC0415
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return None
    suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
    if not suites:
        return None
    out = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    for st in suites:
        for k in out:
            try:
                out[k] += int(st.get(k, "0"))
            except ValueError:
                return None
    return out


def judge_output(rc: int, counts, timed_out: bool) -> str:
    """-> "" = green; otherwise the reason for rejecting the push. rc==0 also requires the report to show tests actually
    ran with 0 failed / 0 error (undecidable is not a pass)."""
    if timed_out:
        return "full test run timed out (%ds) -- undecidable, so blocked. Fix the slow tests; do not raise the limit." % TIMEOUT_S
    if rc != 0:
        return "full test run is red (pytest rc=%d)" % rc
    if counts is None:
        return "pytest rc=0 but the junit report is unreadable -- undecidable, so blocked"
    if counts["tests"] <= 0 or counts["failures"] or counts["errors"]:
        return "pytest rc=0 but the report says %s -- undecidable, so blocked" % counts
    return ""


def check_commit(repo: str, commit: str, python: str, *, test_args=TEST_ARGS, timeout_s: float = TIMEOUT_S,
                log=print) -> str:
    """One pushed commit -> export + full run; -> "" green / reason to reject."""
    tmp = tempfile.mkdtemp(prefix="model-accounts-prepush-")
    report = tempfile.mkdtemp(prefix="model-accounts-prepush-report-")
    try:
        export_tree(repo, commit, tmp)
        venv = os.path.join(repo, ".venv")
        if os.path.isdir(venv) and not os.path.exists(os.path.join(tmp, ".venv")):
            os.symlink(venv, os.path.join(tmp, ".venv"))
        xml = os.path.join(report, "junit.xml")
        argv = [python, *test_args, "--junitxml=%s" % xml]
        log("▶ pre-push: full run on the content of %s (git archive -> %s): %s" % (commit[:12], tmp, " ".join(argv[:1 + len(test_args)])))
        r = childproc.run(argv, cwd=tmp, timeout_s=timeout_s)
        counts = junit_counts(xml)
        why = judge_output(r["rc"], counts, r["timed_out"])
        if why:
            log("\n".join(r["output"].rstrip().splitlines()[-40:]))
            return why
        log("✅ pre-push: %s —— %d passed, %d skipped" % (commit[:12], counts["tests"] - counts["skipped"],
                                                            counts["skipped"]))
        return ""
    except Exception as e:  # noqa: BLE001 -- undecidable means blocked
        return "export / run failed: %s: %s" % (type(e).__name__, e)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(report, ignore_errors=True)


def run(repo: str, refs_text: str, *, python=None, test_args=TEST_ARGS, timeout_s: float = TIMEOUT_S,
        log=print, remote_url=None) -> int:
    refs = parse_refs(refs_text)
    if not refs:
        log("▶ pre-push: git handed this gate no refs to update (up to date / non-fast-forward already rejected by git) -> skipping tests.")
        return 0
    content = [r for r in refs if r["local_sha"] != ZERO]
    if not content:
        log("▶ pre-push: this push only deletes remote refs, no content -> skipping tests.")
        return 0
    problems = release_problems(repo, content) or tag_on_main_problems(repo, content, remote_url)
    if problems:
        for p in problems:
            log("❌ pre-push (release): %s" % p)
        return 1
    python = python or os.path.join(repo, ".venv", "bin", "python")
    pre = preflight(repo, python)
    if pre:
        for p in pre:
            log("❌ pre-push: %s -> blocked (undecidable is never allowed)." % p)
        return 1
    commits = []
    for r in content:
        c = _commit_of(repo, r["local_sha"])
        if c is None:
            log("❌ pre-push: cannot resolve %s -> blocked." % r["local_sha"])
            return 1
        if c not in commits:
            commits.append(c)
    for c in commits:
        why = check_commit(repo, c, python, test_args=test_args, timeout_s=timeout_s, log=log)
        if why:
            log("❌ pre-push: %s -> push rejected. Fix until green, then push: .venv/bin/python -m pytest -q -n 4" % why)
            log("   ⛔ Do not --no-verify / disable the gate (hard rule in this repo); design doc docs/design/dev-gates.md.")
            return 1
    return 0


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    refs_text = sys.stdin.read()            # drain the ref list git feeds in (see module docstring)
    repo = os.path.dirname(os.path.dirname(_LIB_DIR))
    url = argv[1] if len(argv) > 1 else None   # git's pre-push args: <remote name> <remote url>
    return run(repo, refs_text, log=lambda s: print(s, file=sys.stderr, flush=True), remote_url=url)


if __name__ == "__main__":
    sys.exit(main())
