# -*- coding: utf-8 -*-
"""lint: every pitfall in `docs/pitfalls/` has a machine lock that **really runs** (rules in `devtools/lib/pitfalls.py`;
format in `docs/pitfalls/README.md`).

The first test is load-bearing (the whole repo is clean); the others are teeth: seed a broken card directory and every
leg must fire on its own.
"""
from __future__ import annotations

import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "devtools", "lib"))

import pitfalls as PF  # noqa: E402

GOOD_TESTS = '''\
def test_real():
    assert True


def helper():
    return 1


class TestBox:
    def test_inside(self):
        assert True


def test_outer():
    def test_nested():
        pass
    # test_in_comment
    s = "def test_in_string(): pass"
    assert s
'''


def _seed(tmp_path, cards, *, readme="format guide\n", tests=None, extra=None):
    """Seed a minimal "repo" in tmp_path: `docs/pitfalls/<area>/<card>` (keys of `cards` include the area directory),
    `tests/<file>`, and other files."""
    files = {"docs/pitfalls/README.md": readme, "docs/pitfalls/serve/README.md": "area index\n",
             "tests/test_a.py": GOOD_TESTS}
    files.update({"docs/pitfalls/" + k: v for k, v in cards.items()})
    files.update(tests or {})
    files.update(extra or {})
    for rel, body in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    return str(tmp_path)


def test_real_repo_pitfalls_are_all_locked():
    """Load-bearing. Name the Break: a new card without a lock / the locked test deleted or renamed / a card named in a
    code comment never written -> red."""
    found = PF.scan(REPO)
    assert found == [], PF.deny_text(found)


def test_scan_sees_the_real_pitfalls():
    """If directory enumeration collapsed, the test above would be always green -- cards that really exist on disk are
    listed independently here (at repo creation there was only the one carried over from local_llm)."""
    files = PF.pitfall_files(REPO)
    for must in ("devtools/release-tag-must-be-on-remote-main.md",):
        assert must in files, must
    assert not any(f.endswith("README.md") for f in files) and len(files) >= 1


def test_each_leg_fires_on_a_seeded_bad_pitfall_dir(tmp_path):
    """Name the Break: remove any leg (bad-name / no-lock / lock-line-without-ref / missing-test-file / unparsable-test-file /
    missing-test-function / not-a-test / dangling-mention) -> that item is not caught -> red. Each bad card commits
    exactly one error."""
    ok = "Lock: tests/test_a.py::test_real\n"
    cards = {
        "serve/good.md": "# Good\n\n## Locks\n- Lock: tests/test_a.py::test_real -- what it guards\n"
                         "- Lock: tests/test_a.py::TestBox::test_inside\n",
        "serve/Bad_Name.md": ok,
        "serve/no-lock.md": "# Prose only\n\n## Locks\nSee tests/test_a.py::test_real (this line does not start with "
                            "\"Lock:\", so it does not count)\n",
        "serve/prose-lock.md": ok + "Lock: none, rely on this card\n",
        "serve/missing-file.md": "Lock: tests/test_nope.py::test_x\n",
        "serve/missing-func.md": "Lock: tests/test_a.py::test_gone\n",
        "serve/not-a-test.md": "Lock: tests/test_a.py::helper\n",
        "serve/unparsable.md": "Lock: tests/test_broken.py::test_x\n",
    }
    repo = _seed(tmp_path, cards, tests={"tests/test_broken.py": "def test_x(:\n"},
                 extra={"src/mod.py": "# see docs/pitfalls/serve/ghost.md; old form docs/pitfalls/good.md also dangles; "
                                      "placeholder docs/pitfalls/<area>/<topic>.md is not checked; "
                                      "docs/pitfalls/serve/good.md exists\n",
                        "AGENTS.md": "see docs/pitfalls/README.md and docs/pitfalls/serve/README.md\n"})
    got = sorted((f["kind"], f["path"]) for f in PF.scan(repo))
    assert got == sorted([
        ("bad-name", "docs/pitfalls/serve/Bad_Name.md"),
        ("no-lock", "docs/pitfalls/serve/no-lock.md"),
        ("lock-line-without-ref", "docs/pitfalls/serve/prose-lock.md"),
        ("missing-test-file", "docs/pitfalls/serve/missing-file.md"),
        ("missing-test-function", "docs/pitfalls/serve/missing-func.md"),
        ("not-a-test", "docs/pitfalls/serve/not-a-test.md"),
        ("unparsable-test-file", "docs/pitfalls/serve/unparsable.md"),
        ("dangling-mention", "src/mod.py"),
        ("dangling-mention", "src/mod.py"),
    ]), got
    txt = PF.deny_text(PF.scan(repo))
    assert "serve/ghost.md" in txt and "docs/pitfalls/good.md" in txt


def test_lock_refs_are_matched_by_ast_not_by_substring(tmp_path):
    """A test name that only appears in a comment / a string / nested inside another test function (pytest cannot
    collect it) is not a lock. Name the Break: finding the def by substring -> red."""
    cards = {"comment.md": "Lock: tests/test_a.py::test_in_comment\n", "string.md": "Lock: tests/test_a.py::test_in_string\n",
             "nested.md": "Lock: tests/test_a.py::test_nested\n", "lock.md": "Lock: tests/test_a.py::test_real\n",
             "class-free.md": "Lock: tests/test_a.py::test_inside\n"}
    repo = _seed(tmp_path, {}, extra={"docs/pitfalls/client/" + k: v for k, v in cards.items()})
    got = sorted((f["kind"], f["path"]) for f in PF.scan(repo))
    assert got == [("missing-test-function", "docs/pitfalls/client/class-free.md"),
                   ("missing-test-function", "docs/pitfalls/client/comment.md"),
                   ("missing-test-function", "docs/pitfalls/client/nested.md"),
                   ("missing-test-function", "docs/pitfalls/client/string.md")], got


def test_a_clean_seeded_dir_passes_and_one_line_may_carry_several_locks(tmp_path):
    """Name the Break: only the first of two locks on a line counts / the class-method form is not recognized / no
    space after the colon is not accepted / naming an area index is flagged as dangling -> this clean directory goes red."""
    cards = {"docs/pitfalls/agent/two-on-a-line.md": "- Lock: tests/test_a.py::test_real · tests/test_a.py::TestBox::test_inside\n",
             "docs/pitfalls/agent/no-space.md": "Lock:tests/test_a.py::test_outer\n"}
    repo = _seed(tmp_path, {}, extra=dict(cards, **{
        "docs/design/x.md": "card docs/pitfalls/agent/two-on-a-line.md; area index docs/pitfalls/serve/README.md\n"}))
    assert PF.scan(repo) == []
    assert [len(refs) for _ln, _line, refs in PF.lock_lines(cards["docs/pitfalls/agent/two-on-a-line.md"])] == [2]
