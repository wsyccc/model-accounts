# -*- coding: utf-8 -*-
"""lint: do the `tests/` have teeth under pytest (rules `devtools/lib/testhygiene.py` + `srccode.py`; discipline in
REVIEW_GUIDE "test hygiene").

C1 ledger fake green · C2 self-sufficient · C3 module-level exit · C4 `dir=REPO` · C5 self-referential asserts ·
C6 raw source reads for text asserts (assert code, not comments).
False hit -> `# testhygiene: ok(<real reason>)` within the top 50 lines of the file (C1/C2/C6); C5 is line-level
`# testhygiene: selfref-ok(<real reason>)`.
"""
from __future__ import annotations

import glob
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "devtools", "lib"))

import srccode  # noqa: E402
import testhygiene as TH  # noqa: E402

TESTS = os.path.join(REPO, "tests")
#: C2: these top-level names require the test file to insert sys.path itself (conftest does too, but the convention
#: is "test files are self-sufficient", see the conftest docstring).
LIB_MODULES = {"model_accounts"} | {os.path.splitext(os.path.basename(p))[0]
                               for p in glob.glob(os.path.join(REPO, "devtools", "lib", "*.py"))}


def _files():
    for p in sorted(glob.glob(os.path.join(TESTS, "test_*.py"))):
        with open(p, encoding="utf-8", errors="replace") as fh:
            yield os.path.basename(p), fh.read()


def test_real_tests_have_teeth():
    """Load-bearing: every test file passes all six legs (files with a valid escape hatch count as waived)."""
    bad = []
    for name, src in _files():
        state, _reason = TH.pragma_state(src)
        waived = state == "ok"
        if state == "bad":
            bad.append("%s: `# testhygiene: ok(...)` reason is invalid (needs a real reason, >= 4 chars)" % name)
        if TH.ledger_fake_green(src) and not waived:
            bad.append("%s: C1 ledger-style check() never raises and no test asserts on the ledger -> pytest fake green" % name)
        hit = TH.needs_syspath(src, LIB_MODULES)
        if hit and not waived:
            bad.append("%s: C2 imports %s without inserting sys.path itself" % (name, hit))
        for ln in TH.import_time_exits(src):
            bad.append("%s:%d C3 module-level sys.exit / SystemExit" % (name, ln))
        for ln in TH.repo_root_tempdirs(src):
            bad.append("%s:%d C4 temp dir created under the repo root (use tmp_path)" % (name, ln))
        for ln, why in TH.self_referential_asserts(src):
            bad.append("%s:%d C5 %s" % (name, ln, why))
        if not waived:
            for ln in TH.raw_source_reads(src):
                bad.append("%s:%d C6 raw read of repo source for asserts -> use srccode.code_of (strips comments and docstrings)" % (name, ln))
    assert not bad, "test hygiene:\n" + "\n".join(bad)


def test_the_lint_sees_the_test_files():
    names = [n for n, _ in _files()]
    assert len(names) >= 10 and "test_test_hygiene.py" in names
    assert {"model_accounts", "shelllex", "docssync"} <= LIB_MODULES


# ── teeth for each leg (planted bad examples must be caught; good ones must pass) ──────────────────────────
def test_c1_ledger_fake_green():
    bad = ("_fails = []\n\ndef check(cond, msg):\n    if not cond:\n        _fails.append(msg)\n\n"
           "def test_a():\n    check(1 == 2, 'x')\n")
    assert TH.ledger_fake_green(bad)["helpers"] == ["check"]
    raising = bad.replace("_fails.append(msg)", "_fails.append(msg)\n        raise AssertionError(msg)")
    assert TH.ledger_fake_green(raising) == {}
    validated = bad.replace("def check(cond, msg):\n", "def check(cond, msg):\n    if msg is None:\n"
                                                        "        raise TypeError('msg')\n")
    assert TH.ledger_fake_green(validated), "a raise for argument validation is not a failure-path tooth"
    asserted = bad + "\ndef test_ledger():\n    assert not _fails\n"
    assert TH.ledger_fake_green(asserted) == {}


def test_c2_self_sufficiency():
    assert TH.needs_syspath("from model_accounts import cli\n", {"model_accounts"}) == ["model_accounts"]
    assert TH.needs_syspath("import sys\nsys.path.insert(0, 'src')\nfrom model_accounts import cli\n", {"model_accounts"}) == []
    assert TH.needs_syspath("import json\n", {"model_accounts"}) == []


def test_c3_import_time_exit():
    assert TH.import_time_exits("import sys\nsys.exit(1)\n") == [2]
    assert TH.import_time_exits("raise SystemExit(0)\n") == [1]
    assert TH.import_time_exits("import sys\nif __name__ == '__main__':\n    sys.exit(1)\n") == []
    assert TH.import_time_exits("import sys\ndef main():\n    sys.exit(1)\n") == []


def test_c4_repo_root_tempdir():
    assert TH.repo_root_tempdirs("import tempfile\nREPO='x'\nd = tempfile.mkdtemp(dir=REPO)\n") == [3]
    assert TH.repo_root_tempdirs("import tempfile\nd = tempfile.mkdtemp()\n") == []


def test_c5_self_referential():
    assert TH.self_referential_asserts("def test():\n    x = f()\n    assert x == x\n")
    assert TH.self_referential_asserts("def test():\n    assert render(name) == f'hello {name}'\n")
    assert TH.self_referential_asserts("def test():\n    assert render(name) == 'hello bob'\n") == []
    assert TH.self_referential_asserts("def test():\n    assert len(set(x)) == len(x)\n") == []
    waived = "def test():\n    assert x == x  # testhygiene: selfref-ok(reverse lock: NaN is not equal to itself)\n"
    assert TH.self_referential_asserts(waived) == []


def test_c6_raw_source_reads_and_code_of():
    """Assert code, not comments. Name the Break: code_of no longer strips comments / C6 no longer recognizes
    open(<.py>) -> red."""
    bad = ("import os\nREPO = '.'\n\ndef test():\n"
           "    src = open(os.path.join(REPO, 'src', 'model_accounts', 'cli.py')).read()\n"
           "    assert 'add_argument' in src\n")
    assert TH.raw_source_reads(bad) == [5]
    assert TH.raw_source_reads(bad.replace("open(", "code_of(").replace("import os", "import os\nfrom srccode import code_of")) == []
    assert TH.raw_source_reads("p = 'deploy/friday/serve.json'\nopen(p).read()\n") == [], "a data file is not source"
    assert TH.raw_source_reads("open(os.path.join(REPO, 'bin', 'model-accounts')).read()\n") == [1]
    assert TH.raw_source_reads("open(os.path.join(REPO, 'x.py'), 'w')\n") == [], "a write is not a read"
    assert TH.raw_source_reads("open(os.path.join(tmp, 'pkg', 'calc.py')).read()\n") == [], "a fixture file is not repo source"
    py = "x = 1  # we deliberately do NOT call os.replace here\n'''os.replace in a docstring'''\n"
    assert "os.replace" not in srccode.python_code(py) and "x = 1" in srccode.python_code(py)
    sh = "echo '# kept'  # gone\n"
    assert srccode.shell_code(sh).startswith("echo '# kept'") and "gone" not in srccode.shell_code(sh)


def test_pragma_states():
    assert TH.pragma_state("# testhygiene: ok(path inserted centrally by conftest, see its docstring)\n")[0] == "ok"
    assert TH.pragma_state("# testhygiene: ok(x)\n")[0] == "bad"
    assert TH.pragma_state('"""a docstring saying testhygiene: ok(this does not count) """\n')[0] == "none"
