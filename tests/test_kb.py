# -*- coding: utf-8 -*-
"""lint: knowledge base (`docs/`) structure -- partitioning, path -> area, what the read gate requires, generated
indexes are current (rules in `devtools/lib/kb.py`).

The first test is load-bearing (the whole repo is clean); the rest are teeth: hand-written expectations (not taken
from kb itself) and a seeded broken knowledge base where every finding kind must fire on its own.
"""
from __future__ import annotations

import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "devtools", "lib"))

import doclayers as DL  # noqa: E402
import kb as KB  # noqa: E402
import mdtables as MT  # noqa: E402


def test_real_repo_knowledge_base_is_well_formed():
    """Load-bearing. Name the Break: a new code file without a route / a card in the wrong directory / a card changed
    without `devtools/kb render` / a design doc owned by no area / an overstuffed area -> red."""
    found = KB.scan(REPO)
    assert found == [], KB.deny_text(found)


def test_scan_sees_the_real_repo():
    """If enumeration collapsed to nothing, the test above would be always green -- check code files / cards / areas independently here."""
    files = KB.code_files(REPO)
    for must in ("src/model_accounts/cli.py", "tests/test_kb.py", "devtools/kb", "githooks/pre-push",
                 ".claude/settings.json", "pyproject.toml"):
        assert must in files, must
    assert not any(f.startswith((".venv/", ".git/")) or "/__pycache__/" in f for f in files)
    cards = {c["rel"] for c in KB.cards(REPO)}
    assert "docs/pitfalls/devtools/release-tag-must-be-on-remote-main.md" in cards and len(cards) >= 1
    assert {"accounts", "internal", "devtools"} <= set(KB.area_names())


def test_routing_first_match_wins_and_required_docs():
    """Name the Break: rule order broken (the `src/model_accounts/**` catch-all swallows `__init__.py` / `_internal`) /
    required_docs misses the area index or design doc / .md files also require the knowledge base -> red. All expected
    values are hand-written."""
    assert KB.route("src/model_accounts/__init__.py") == ("devtools",)
    assert KB.route("src/model_accounts/_internal/atomicio.py") == ("internal",)
    assert KB.route("src/model_accounts/pool/brand_new.py") == ("accounts",)
    assert KB.route("bin/model-accounts") == ("accounts",)
    assert KB.route("tests/test_kb.py") == ("devtools",)
    assert KB.route("deploy/brand_new.py") is None
    assert KB.required_docs("src/model_accounts/cli.py") == [
        "docs/README.md", "docs/pitfalls/accounts/README.md", "docs/design/accounts.md"]
    assert KB.required_docs("src/model_accounts/_internal/atomicio.py") == ["docs/README.md", "docs/pitfalls/internal/README.md"]
    assert KB.required_docs("deploy/brand_new.py") == ["docs/README.md"]
    assert KB.required_docs("docs/design/accounts.md") == [] and KB.required_docs("AGENTS.md") == []
    assert KB.required_docs("./tests/test_kb.py")[:2] == ["docs/README.md", "docs/pitfalls/devtools/README.md"]


def test_area_reading_cap_stays_within_two_full_reads():
    """Name the Break: someone raises "total reading per area" above two full Reads -> red (raising it removes the cap
    on what must be read before changing a piece of code)."""
    assert KB.MAX_AREA_READ_BYTES <= 2 * DL.MAX_BYTES
    assert KB.MAX_AREA_CARDS * 200 <= DL.MAX_BYTES        # one pitfall row ~200 bytes: the area index itself must fit in one Read


def test_secondary_and_title_parse():
    text = "# Title | with a pipe\n\nAlso-in: client, deploy\n\n## Symptom\nAlso-in: second-one-is-ignored\n"
    assert KB.card_title(text) == "Title | with a pipe"
    assert KB.secondary_areas(text) == ["client", "deploy"]
    assert KB.secondary_areas("# t\n> Also-in: a, b · c\n") == ["a", "b", "c"]
    assert KB.secondary_areas("# t\nThe body mentions Also-in as a word\n") == []


# ───────────────────────── seeding a knowledge base ─────────────────────────
def _small_tables(monkeypatch, **over):
    areas = (KB.Area("alpha", "Area alpha", ("docs/design/alpha.md",)), KB.Area("beta", "Area beta", ()))
    routes = (("src/pkg/alpha/**", ("alpha",)), ("src/pkg/**", ("beta",)), ("tests/test_alpha.py", ("alpha",)))
    monkeypatch.setattr(KB, "AREAS", over.get("areas", areas))
    monkeypatch.setattr(KB, "ROUTES", over.get("routes", routes))
    monkeypatch.setattr(KB, "REFERENCE_DOCS", ())


def _seed(tmp_path, files):
    for rel, body in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    return str(tmp_path)


GOOD = {
    "src/pkg/alpha/a.py": "x = 1\n",
    "src/pkg/b.py": "y = 2\n",
    "tests/test_alpha.py": "def test_a():\n    assert True\n",
    "docs/design/alpha.md": "# Area alpha design doc\n",
    "docs/pitfalls/README.md": "format guide\n",
    "docs/pitfalls/alpha/one.md": "# First pitfall | with a pipe\n\nAlso-in: beta\n",
    "docs/pitfalls/beta/two.md": "# Second pitfall\n",
}


def test_a_clean_seeded_kb_passes_after_render_and_hand_edits_go_stale(tmp_path, monkeypatch):
    """Name the Break: render is nondeterministic (two runs differ) / an area index is not written / the stale-render
    leg is removed -> red."""
    _small_tables(monkeypatch)
    repo = _seed(tmp_path, GOOD)
    assert sorted(KB.write(repo)) == ["docs/README.md", "docs/pitfalls/alpha/README.md", "docs/pitfalls/beta/README.md"]
    assert KB.write(repo) == [], "a second render must change nothing"
    assert KB.scan(repo) == []
    beta = (tmp_path / "docs/pitfalls/beta/README.md").read_text(encoding="utf-8")
    assert "[alpha/one.md](../alpha/one.md)" in beta, "a card with Also-in: beta must appear in the beta area index"
    alpha = (tmp_path / "docs/pitfalls/alpha/README.md").read_text(encoding="utf-8")
    assert "`docs/design/alpha.md`" in alpha and "`tests/test_alpha.py`" in alpha and "`src/pkg/alpha/**`" in alpha
    assert MT.column_mismatches(alpha) == [], "a pipe in the title must be escaped, otherwise the table gains a cell"
    (tmp_path / "docs/pitfalls/alpha/README.md").write_text(alpha + "a hand-edited line\n", encoding="utf-8")
    assert [(f["kind"], f["path"]) for f in KB.scan(repo)] == [("stale-render", "docs/pitfalls/alpha/README.md")]


def test_each_finding_fires_on_a_seeded_bad_kb(tmp_path, monkeypatch):
    """Name the Break: remove any leg (unknown-area-dir / unpartitioned / too-deep / bad-secondary / missing-doc /
    orphan-doc / unrouted / dead-route / unknown-route-area) -> that item is not caught -> red. Each defect commits
    exactly one error."""
    _small_tables(monkeypatch, routes=(("src/pkg/alpha/**", ("alpha",)), ("src/pkg/b.py", ("beta",)),
                                       ("tests/test_alpha.py", ("alpha",)), ("tests/test_gone.py", ("alpha",)),
                                       ("src/pkg/ghost/**", ("gamma",))))
    bad = dict(GOOD)
    bad.update({
        "docs/pitfalls/zeta/x.md": "# Nonexistent area\n",
        "docs/pitfalls/loose.md": "# Not in an area\n",
        "docs/pitfalls/alpha/deeper/y.md": "# Too deep\n",
        "docs/pitfalls/beta/self.md": "# Names its own area\nAlso-in: beta\n",
        "docs/pitfalls/beta/ghost-area.md": "# Names a missing area\nAlso-in: omega\n",
        "docs/design/stray.md": "# Owned by no area\n",
        "src/pkg/c.py": "z = 3\n",
        "src/pkg/ghost/g.py": "g = 1\n",
    })
    repo = _seed(tmp_path, bad)
    KB.write(repo)
    os.remove(os.path.join(repo, "docs/design/alpha.md"))
    got = sorted((f["kind"], f["path"]) for f in KB.scan(repo))
    assert got == sorted([
        ("unknown-area-dir", "docs/pitfalls/zeta"),
        ("unpartitioned", "docs/pitfalls/loose.md"),
        ("too-deep", "docs/pitfalls/alpha/deeper/y.md"),
        ("bad-secondary", "docs/pitfalls/beta/self.md"),
        ("bad-secondary", "docs/pitfalls/beta/ghost-area.md"),
        ("missing-doc", "docs/design/alpha.md"),
        ("orphan-doc", "docs/design/stray.md"),
        ("unrouted", "src/pkg/c.py"),
        ("dead-route", "tests/test_gone.py"),
        ("unknown-route-area", "src/pkg/ghost/**"),
    ]), got


def test_partition_caps_fire(tmp_path, monkeypatch):
    """"Too many entries forces a split". Name the Break: remove the area-too-many-cards / area-reading-too-big leg, or
    count other areas' Also-in cards as this area's -> red."""
    _small_tables(monkeypatch)
    files = dict(GOOD)
    files.update({"docs/pitfalls/alpha/c%d.md" % i: "# Card %d\n" % i for i in range(3)})
    repo = _seed(tmp_path, files)
    KB.write(repo)
    monkeypatch.setattr(KB, "MAX_AREA_CARDS", 4)                 # alpha has 4 cards (one + c0..c2): within the cap
    assert KB.scan(repo) == []
    monkeypatch.setattr(KB, "MAX_AREA_CARDS", 3)
    assert [(f["kind"], f["path"]) for f in KB.scan(repo)] == [("area-too-many-cards", "docs/pitfalls/alpha/README.md")]
    monkeypatch.setattr(KB, "MAX_AREA_CARDS", 1)                 # beta has 1 own card + alpha/one.md Also-in beta: Also-in cards do not count
    assert [(f["kind"], f["path"]) for f in KB.scan(repo)] == [("area-too-many-cards", "docs/pitfalls/alpha/README.md")]
    monkeypatch.setattr(KB, "MAX_AREA_CARDS", 20)
    (tmp_path / "docs/design/alpha.md").write_text("# Area alpha design doc\n" + "long " * 1800 + "\n", encoding="utf-8")
    alpha = len((tmp_path / "docs/pitfalls/alpha/README.md").read_bytes()) + len((tmp_path / "docs/design/alpha.md").read_bytes())
    beta = len((tmp_path / "docs/pitfalls/beta/README.md").read_bytes())
    assert beta < alpha - 1, (beta, alpha)
    monkeypatch.setattr(KB, "MAX_AREA_READ_BYTES", alpha - 1)        # an area's "total reading" = area index + area design docs
    kinds = [(f["kind"], f["path"]) for f in KB.scan(repo)]
    assert ("area-reading-too-big", "docs/pitfalls/alpha/README.md") in kinds
    assert ("area-reading-too-big", "docs/pitfalls/beta/README.md") not in kinds
