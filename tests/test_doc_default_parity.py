# -*- coding: utf-8 -*-
"""lint: docs restating numeric defaults that live in code (CLI flag defaults / numeric module constants in
`src/model_accounts`) must match the code, or leave a pointer.

Why (ported from dev-harness): the default lives in code and is correct, yet the several .md files explaining it each
say something different -- prose can say four things at once without failing, a parity lock cannot. The registry is
always read from code (`build_parser()` + ast scan of constants), so changing a constant moves the expected value too.
Rules in `devtools/lib/docdefaults.py`; the escape hatch is the same marker as docflags: `docflags: ok(<real reason>)`.
"""
from __future__ import annotations

import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "devtools", "lib"))
sys.path.insert(0, os.path.join(REPO, "src"))

import argparse  # noqa: E402

import docdefaults as DD  # noqa: E402
import doclayers as DL  # noqa: E402
from model_accounts.cli import build_parser  # noqa: E402


def _registry():
    return DD.build_registry(build_parser(), DD.repo_sources(REPO))


def test_real_repo_docs_restate_defaults_correctly():
    """Load-bearing: every extractable default claim in the repo's .md files equals the code; claims about a flag's
    default without an extractable value leave a pointer."""
    reg = _registry()
    bad = []
    for rel in DL.markdown_files(REPO):
        with open(os.path.join(REPO, rel), encoding="utf-8", errors="replace") as fh:
            bad += DD.scan_text(rel, fh.read(), reg)
    assert not bad, "docs restate defaults that do not match the code:\n" + "\n".join(DD.format_violation(v) for v in bad)


def test_registry_is_read_from_code():
    """If the scope collapses, the test above is always green -- guard both halves: (1) this repo's sources are really
    read (the real registry may be empty while the skeleton has no numeric constants / defaults, but the source walk
    must not collapse); (2) registry construction (numeric CLI defaults + module constants + qualified-only for
    same-name-different-value) really works on independent hand-written fake input."""
    srcs = DD.repo_sources(REPO)
    assert "src/model_accounts/cli.py" in srcs and "src/model_accounts/__init__.py" in srcs, sorted(srcs)
    p = argparse.ArgumentParser(prog="model-accounts")
    pool = p.add_subparsers(dest="cmd").add_parser("pool").add_subparsers(dest="verb").add_parser("usage")
    pool.add_argument("--days", type=int, default=7)
    fake = {"src/model_accounts/a.py": "KEEP_DAYS = 30\nCONNECT_TIMEOUT_S = 5\n",
            "src/model_accounts/b.py": "CONNECT_TIMEOUT_S = 9\n"}
    reg = DD.build_registry(p, fake)
    assert reg["model-accounts --days"].value == "7" and reg["KEEP_DAYS"].value == "30"
    amb = [k for k in reg if k.endswith("::CONNECT_TIMEOUT_S")]
    assert len(amb) == 2 and "CONNECT_TIMEOUT_S" not in reg, "same-named constants with different values only match qualified spellings"


def _spec(**kw):
    base = dict(name="K", source="src/x.py:1", tokens=("K_VALUE",), value="7", pointers=("x.py",), kind="const")
    base.update(kw)
    return DD.Spec(**base)


def test_lint_has_teeth_on_planted_violations():
    """Name the Break: if any claim shape (`=` / `(n)` / default n / n (default)) is not extracted, or the comparison
    is not numeric -> red."""
    reg = {"K": _spec(), "model-accounts --days": _spec(name="model-accounts --days", tokens=("--days",), value="7",
                                                     pointers=DD.CLI_POINTERS, kind="flag")}
    text = ("- `K_VALUE = 8`\n"
            "- `K_VALUE`(9)\n"
            "- `--days` (default 30)\n"
            "- `--days 14` (default)\n"
            "- `--days` defaults to one week\n")
    got = [(v.lineno, v.kind) for v in DD.scan_text("x.md", text, reg)]
    assert got == [(1, "stale-default"), (2, "stale-default"), (3, "stale-default"), (4, "stale-default"),
                   (5, "restated-default-without-pointer")], got


def test_matching_values_anchors_and_non_claims_pass():
    reg = {"K": _spec(value="900.0"),
           "model-accounts --days": _spec(name="model-accounts --days", tokens=("--days",), value="7",
                                     pointers=DD.CLI_POINTERS, kind="flag")}
    text = ("- `K_VALUE = 900` (seconds)\n"               # 900 == 900.0
            "- `K_VALUE` = 900 s (= 15 min)\n"
            "- `--days` (default 7)\n"
            "- `--days 30` for a month\n"                  # not a default claim
            "- `--max-tokens N` (required, no default)\n"
            "- `--days` defaults to a week (exact value: `bin/model-accounts serve usage --help`)\n"
            "- `K_VALUE = 1` <!-- docflags: ok(deliberately wrong counterexample for the demo) -->\n")
    assert DD.scan_text("x.md", text, reg) == []
    assert DD.scan_text("x.md", "- `K_VALUE` = 15 min\n", reg)[0].kind == "stale-default", "units are stripped, never converted"
    # "no default" is not a claim (otherwise it would be forced to leave a pointer) -- tested alone so a pointer on
    # another line cannot mask it
    assert DD.scan_text("x.md", "- `--days`: this subcommand has no default, pass it explicitly\n", reg) == []
