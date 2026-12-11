# -*- coding: utf-8 -*-
"""lint: every `model-accounts ... --flag` written in a `.md` must be accepted (full name) by the real parser **at that
subcommand level**; devtools CLIs are checked against the union of their add_argument calls.

Why (ported from dev-harness): a doc taught `safe-push.sh --repo` while the script wanted `--repo-dir` -- everyone who
copied the doc burned an extra round. This repo's docs are the single source of truth for agents; a mismatch is drift.
Rules in `devtools/lib/docflags.py`. False red -> `# docflags: ok(<real reason>)` in the code block or a trailing
`<!-- docflags: ok(<real reason>) -->`; do not delete the lint.
"""
from __future__ import annotations

import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "devtools", "lib"))
sys.path.insert(0, os.path.join(REPO, "src"))

import argparse  # noqa: E402

import docflags as DF  # noqa: E402
import doclayers as DL  # noqa: E402
from model_accounts.cli import build_parser  # noqa: E402

DEVTOOLS_CLIS = ("devtools/mutate", "devtools/setup-dev")


def _registry():
    entries = []
    for rel in DEVTOOLS_CLIS:
        with open(os.path.join(REPO, rel), encoding="utf-8") as fh:
            entries.append((rel, fh.read()))
    return DF.build_registry(entries)


def _scan(md: str, parser=None):
    return DF.violations(md, parser or build_parser(), _registry())


def _planted_parser() -> argparse.ArgumentParser:
    """Fake CLI tree for the teeth tests (independent of the real CLI: while the repo is a skeleton the real CLI only
    has `version`, which cannot carry subcommand-level counterexamples)."""
    p = argparse.ArgumentParser(prog="model-accounts")
    sub = p.add_subparsers(dest="cmd")
    pool = sub.add_parser("pool").add_subparsers(dest="verb")
    u = pool.add_parser("usage")
    u.add_argument("--config")
    u.add_argument("--days", type=int, default=7)
    pool.add_parser("check").add_argument("--json", action="store_true")
    sw = sub.add_parser("switch")
    sw.add_argument("--max-tokens")
    sub.add_parser("health").add_argument("--base-url")
    return p


def test_real_repo_docs_only_teach_flags_the_tools_accept():
    """Load-bearing: scan every .md in the repo, zero violations."""
    bad = []
    for rel in DL.markdown_files(REPO):
        with open(os.path.join(REPO, rel), encoding="utf-8", errors="replace") as fh:
            for v in _scan(fh.read()):
                bad.append("%s: `%s %s` -- %s\n      at: %s" % (rel, v["tool"], v["flag"], v["why"], v["segment"][:140]))
    assert not bad, "docs show flags / subcommands the tools do not accept:\n" + "\n".join(bad)


def test_the_lint_covers_something():
    """If the scope collapses to nothing the test above is always green -- this guards it: it must really find usages
    of this repo's CLI."""
    seen = 0
    for rel in DL.markdown_files(REPO):
        with open(os.path.join(REPO, rel), encoding="utf-8", errors="replace") as fh:
            seen += sum(1 for t, _r, _s in DF.doc_invocations(fh.read()) if t == "model-accounts")
    assert seen >= 2, seen          # skeleton CLI only has `version`: AGENTS.md and docs/design/accounts.md each teach it once
    assert _registry()["mutate"]["checkable"] and "--spec" in _registry()["mutate"]["flags"]


def test_lint_has_teeth_on_planted_violations():
    """Name the Break: subcommand-level check degrading to a union / allowing prefix abbreviations / not recognizing
    `python -m model_accounts` / not stripping blockquotes -> something goes red."""
    md = ("```bash\n"
          "model-accounts pool usage --config F --days 3\n"          # valid
          "model-accounts pool usage --config F --dayz 3\n"          # typo
          "model-accounts pool check --days 3\n"                     # flag of another subcommand
          "model-accounts switch --max-tok 9\n"                      # prefix abbreviation
          "python3 -m model_accounts pool frobnicate\n"              # nonexistent subcommand
          "devtools/mutate run --spec s.json --spek x\n"             # devtools CLI
          "```\n"
          "> ```bash\n> bin/model-accounts health --base-url U --verbose\n> ```\n")
    got = {(v["tool"], v["flag"]) for v in _scan(md, _planted_parser())}
    assert got == {("model-accounts pool usage", "--dayz"), ("model-accounts pool check", "--days"),
                   ("model-accounts switch", "--max-tok"), ("model-accounts pool", "frobnicate"),
                   ("mutate", "--spek"), ("model-accounts health", "--verbose")}, got
    real = {(v["tool"], v["flag"]) for v in _scan("`model-accounts version --jsno`\n")}
    assert real == {("model-accounts version", "--jsno")}, real


def test_prose_counterexamples_placeholders_and_waivers_pass():
    md = ("Just mentioning --dayz in passing.\n"
          "Don't `model-accounts pool check --bogus`; correct: `model-accounts pool check --json`\n"
          "Deprecated: `model-accounts pool check --old`, never use `model-accounts switch --nope`\n"
          "`model-accounts pool <verb> --whatever`\n"
          "`model-accounts pool usage|check --config F`\n"
          "`model-accounts pool usage --config F [--days N | --json] [--out F]`\n"
          "`model-accounts pool check --old-flag` <!-- docflags: ok(historical proposal, kept verbatim) -->\n"
          "```bash\n# docflags: ok(this block is a different CLI version)\nmodel-accounts pool check --legacy\n```\n")
    assert _scan(md, _planted_parser()) == []
    assert DF.line_exemption_reason("<!-- docflags: ok(x) -->") is None, "a placeholder reason is not a waiver"
