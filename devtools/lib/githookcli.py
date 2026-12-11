# -*- coding: utf-8 -*-
"""githookcli -- logic for `githooks/pre-commit` and `githooks/commit-msg` (the shell shims only pick the interpreter
and exec here).

  pre-commit   refuse commits on a detached HEAD (the commit would dangle with no branch pointing at it and be lost
               on the next checkout); allowed while a rebase / merge / cherry-pick / revert / bisect is in progress
               (those legitimately sit on a detached HEAD).
  commit-msg   docs-sync (rules `docssync.decide`): git's index at this moment is exactly what will be committed (for
               `git commit <path>` git swaps in a temporary index and sets GIT_INDEX_FILE), and the message is the
               file `$1` -- the only moment where both "which files are committed" and "the trailer" are visible, so
               the authoritative docs-sync verdict is here (not in pre-commit: the message does not exist yet there,
               and the `Docs-Sync: n/a — ...` escape hatch would be invisible).
No env switches at all. If a gate blocks you: follow the fix in stderr; never --no-verify. Design doc:
docs/design/dev-gates.md.
"""
from __future__ import annotations

import os
import sys

_LIB_DIR = os.path.dirname(os.path.realpath(__file__))
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

import commitview as CV  # noqa: E402
import docssync as DS  # noqa: E402

_IN_PROGRESS = ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG")


def _git_dir(repo: str):
    out = CV.git(repo, ["rev-parse", "--absolute-git-dir"])
    return out.strip() if out else None


def pre_commit(repo: str) -> int:
    if CV.git(repo, ["symbolic-ref", "-q", "HEAD"]) is not None:
        return 0
    gd = _git_dir(repo)
    if gd and any(os.path.exists(os.path.join(gd, x)) for x in _IN_PROGRESS):
        return 0
    sys.stderr.write("⛔ pre-commit: HEAD is detached -- this commit would not land on any branch (lost on the next "
                     "checkout).\n"
                     "   Fix: `git switch -c <branch>` (or `git switch <existing branch>`) first, then commit.\n")
    return 1


def commit_msg(repo: str, msg_file: str) -> int:
    gd = _git_dir(repo)
    if gd and os.path.exists(os.path.join(gd, "MERGE_HEAD")):
        # merge commit: the index-vs-HEAD diff = commits on the merged line that **already passed the gate one by one**;
        # judging again would only force people to document someone else's changes.
        sys.stderr.write("[commit-msg] merge commit: changes come from commits that already passed docs-sync, not "
                         "re-checked\n")
        return 0
    try:
        with open(msg_file, encoding="utf-8", errors="replace") as fh:
            msg = CV.strip_message_comments(fh.read())
    except OSError as e:
        sys.stderr.write("⛔ commit-msg: cannot read message file %s (%s) -> undecidable, so blocked\n" % (msg_file, e))
        return 1
    view = CV.index_view(repo)
    v = DS.decide(view["files"], view["added"], view["old"], msg, extra_signals=view["extra"])
    if not v["blocked"]:
        return 0
    sys.stderr.write(DS.deny_text(v))
    return 1


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    repo = CV.toplevel(os.getcwd()) or os.getcwd()
    if argv[:1] == ["pre-commit"]:
        return pre_commit(repo)
    if argv[:1] == ["commit-msg"] and len(argv) >= 2:
        return commit_msg(repo, argv[1])
    sys.stderr.write("usage: githookcli.py pre-commit | commit-msg <message file>\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
