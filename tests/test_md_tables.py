# -*- coding: utf-8 -*-
"""lint: **column-count reconciliation** for tables in every .md in the repo (rules `devtools/lib/mdtables.py`, ported
from dev-harness).

An extra bare pipe / a literal pipe in prose / an unclosed code span swallowing a separator -> that cell is **silently
dropped** by every parser, and nothing looks wrong in the source. The knowledge-base indexes are generated
(`devtools/kb render`) and pipes in their cells are escaped by `kb._cell` -- this lint guards that too.
Each test's docstring says which production change turns it red; all expected values are hand-written, never computed
from the code under test.
"""
from __future__ import annotations

import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "devtools", "lib"))

import doclayers as DL  # noqa: E402
import mdtables as MT  # noqa: E402

SEP3 = "|---|---|---|"


def test_real_repo_tables_have_consistent_columns():
    """Load-bearing. Name the Break: a table row with one bare pipe too many / too few in any .md -> red."""
    bad = []
    for rel in DL.markdown_files(REPO):
        with open(os.path.join(REPO, rel), encoding="utf-8", errors="replace") as fh:
            for ln, want, got, pre in MT.column_mismatches(fh.read()):
                bad.append("  %s:%d table columns=%d this row=%d  %s" % (rel, ln, want, got, pre))
    assert not bad, ("these table rows do not match the header's cell count => extra cells get dropped by parsers:\n"
                     + "\n".join(bad)
                     + "\n  - write literal pipes in prose as `\\|`; for backticks inside a code span use double "
                       "backticks ``...``.")


def test_scan_reaches_the_generated_indexes():
    """If directory enumeration collapses, the test above is always green: the generated knowledge-base indexes (with
    tables) must be in scope."""
    mds = DL.markdown_files(REPO)
    for must in ("docs/README.md", "docs/pitfalls/accounts/README.md", "AGENTS.md"):
        assert must in mds, must


def test_pipe_inside_code_span_or_escaped_is_not_a_separator():
    """Break: no longer masking code spans / not honoring `\\|` escapes -> more cells."""
    assert MT.split_cells("| a | b | c |") == [" a ", " b ", " c "]
    assert len(MT.split_cells("| values `mock|local|gamma` | command | doc |")) == 3
    assert len(MT.split_cells("| a \\| b | c | d |")) == 3


def test_double_backtick_span_does_not_swallow_the_next_separator():
    """Break: `mask_code_spans` reverting to "shortest pair of single backticks" pairing -> 2 cells (naive answer 2,
    correct answer 3)."""
    row = "| form ``a ` b`` text | command `x` | doc |"
    assert len(MT.split_cells(row)) == 3, MT.split_cells(row)


def test_unclosed_code_span_does_not_eat_the_rest_of_the_line():
    """Break: "treat it as a code span even without an equal-length closer" -> 1 cell."""
    assert len(MT.split_cells("| this opens `unclosed | command | doc |")) == 3


def test_mismatch_reported_both_ways_with_line_numbers():
    """Break: ignoring the separator row's column count / only reporting too many, not too few -> red."""
    doc = "\n".join(["| A | B | C |", SEP3, "| 1 | 2 | 3 |", "| 1 | 2 | 3 | 4 |", "| 1 | 2 |"])
    assert [(b[0], b[1], b[2]) for b in MT.column_mismatches(doc)] == [(4, 3, 4), (5, 3, 2)]
