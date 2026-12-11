# -*- coding: utf-8 -*-
"""mdtables -- **column-count reconciliation** for markdown tables (pure functions, stdlib-only; rule 1).

Ported from dev-harness `lib/mdtables.py` (moved verbatim on 2026-10-25, only this paragraph added; lint
`tests/test_md_tables.py` scans **every .md in the repo** here).

**Why it exists**: in a 3-column table in `AGENTS.md`, several rows had an extra **bare pipe** --
the extra cell is **dropped** by every table parser / renderer, and nothing looks wrong in the source.
Both causes really happen:
  - prose containing a **literal** pipe like `a|b` (enumerated values `mock|local|gamma`) -- should be `\\|`;
  - an extra separator pipe typed in a row, splitting long text that belongs to the previous cell into a new cell.

The hard part is "which pipes are not separators", and there is only one right answer: **those inside code spans**.
  Do not dig out code spans with ``re.sub(r"`[^`]*`", ...)`` -- `AGENTS.md` really contains ```` ``...`` ````
  double-backtick spans (3 of them), and "shortest pair of single backticks" pairing **misaligns** and swallows a
  **real** separator after it => a 3-cell row is counted as 2 = **false report** (hit on 2026-08-31: the
  `require-safe-prose-quoting` row was flagged as missing a column although it was fine). This follows CommonMark:
  **an opening span is N consecutive backticks, and the closing one must be exactly N as well**.
"""
from __future__ import annotations

import re
from typing import List, Tuple

_TICKS = re.compile(r"`+")
#: Table separator row: `|---|:--:|---|` (leading / trailing pipes optional)
_SEP = re.compile(r"^\s*\|?[\s:|-]*-[\s:|-]*\|[\s:|-]*$")


def mask_code_spans(line: str) -> str:
    """Replace chars inside code spans (**including the fence backticks**) with `\\x00`, byte length unchanged.

    CommonMark pairing: an opening run of N backticks -> the next run of **exactly N** closes it;
    no closing run -> it is not a code span and is left alone (pipes inside still count as separators).
    """
    runs = [(m.start(), len(m.group(0))) for m in _TICKS.finditer(line)]
    out = list(line)
    i = 0
    while i < len(runs):
        start, n = runs[i]
        j = i + 1
        while j < len(runs) and runs[j][1] != n:
            j += 1
        if j >= len(runs):                      # no equal-length closer -> not a code span
            i += 1
            continue
        end = runs[j][0] + n
        for k in range(start, end):
            out[k] = "\x00"
        i = j + 1
    return "".join(out)


def split_cells(line: str) -> List[str]:
    """One table row -> list of cells. Leading / trailing pipes optional; pipes inside code spans and escaped `\\|`
    are not separators."""
    masked = mask_code_spans(line).replace("\\|", "\x01\x01")
    s = masked.strip()
    raw = line.strip()
    # strip leading / trailing pipes aligned with masked
    lead = 1 if s.startswith("|") else 0
    trail = 1 if len(s) > lead and s.endswith("|") else 0
    body_mask = s[lead:len(s) - trail if trail else len(s)]
    body_raw = raw[lead:len(raw) - trail if trail else len(raw)]
    cells, prev = [], 0
    for idx, ch in enumerate(body_mask):
        if ch == "|":
            cells.append(body_raw[prev:idx])
            prev = idx + 1
    cells.append(body_raw[prev:])
    return cells


def column_mismatches(text: str) -> List[Tuple[int, int, int, str]]:
    """Scan the whole text -> `[(1-based line number, table columns, cells in this row, first 90 chars), ...]`.

    The column count comes from the **separator row** (the table's own declaration). The separator row itself is not
    checked.
    """
    lines = text.splitlines()
    bad: List[Tuple[int, int, int, str]] = []
    i = 0
    while i < len(lines):
        cur = lines[i].lstrip()
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if cur.startswith("|") and _SEP.match(nxt):
            want = len(split_cells(nxt))
            j = i
            while j < len(lines) and lines[j].lstrip().startswith("|"):
                if j != i + 1:
                    got = len(split_cells(lines[j]))
                    if got != want:
                        bad.append((j + 1, want, got, lines[j][:90]))
                j += 1
            i = j
        else:
            i += 1
    return bad
