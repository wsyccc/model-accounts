# -*- coding: utf-8 -*-
"""CLI entry point `model-accounts` (`src/model_accounts/cli.py`; spec `docs/design/accounts.md` §3). Expected values are hand-written."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "src"))
sys.path.insert(0, os.path.join(REPO, "devtools", "lib"))

from model_accounts import cli  # noqa: E402
from srccode import code_of  # noqa: E402


def test_version_json_is_the_package_version(capsys):
    """Name the Break: `version --json` does not print `__init__.__version__` (callers pin-check against it) / renamed key / rc not 0 -> red.
    The expected value is read from the code of `__init__.py` (independent of the cli module's import chain; comments stripped via `code_of`)."""
    want = re.search(r'^__version__ = "([^"]+)"', code_of(os.path.join(REPO, "src", "model_accounts", "__init__.py")),
                     re.M).group(1)
    assert cli.main(["version", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"version": want}


def test_no_subcommand_is_a_usage_error(capsys):
    """Name the Break: rc 0 without a subcommand (caller thinks it ran) -> red."""
    assert cli.main([]) == 2
    assert "model-accounts" in capsys.readouterr().err


def test_bin_wrapper_runs_from_the_checkout():
    """Name the Break: `bin/model-accounts` inserts the wrong sys.path / loses its executable bit -> cannot run from a checkout -> red."""
    exe = os.path.join(REPO, "bin", "model-accounts")
    assert os.access(exe, os.X_OK)
    p = subprocess.run([sys.executable, exe, "version"], capture_output=True, text=True, timeout=60,
                       stdin=subprocess.DEVNULL)
    assert p.returncode == 0 and p.stdout.strip().count(".") == 2, (p.returncode, p.stdout, p.stderr)
