# -*- coding: utf-8 -*-
"""The package installed by tag must contain the account pool's non-.py files (`docs/design/accounts.md` §7).

Why: the failure-classification marker lists (`*_markers.json`) are read at runtime next to `__file__`; setuptools
does not put them in the wheel unless listed in `[tool.setuptools.package-data]` of `pyproject.toml` (measured 2026-11-30: 40 .py, 0 .json)
=> a caller installing by tag (Gideon) hits FileNotFoundError on the first marker read. Building a real wheel needs network to fetch setuptools, so this checks offline that "every non-.py file
is covered by some package-data glob". Break: that section is deleted / narrowed, or a new extension is added to the package without being registered.
"""
from __future__ import annotations

import fnmatch
import os
import tomllib

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PKG = os.path.join(_REPO, "src", "model_accounts")


def _data_files():
    out = []
    for dp, dns, fns in os.walk(_PKG):
        dns[:] = [d for d in dns if d != "__pycache__"]
        for fn in fns:
            if not fn.endswith((".py", ".pyc")) and fn != ".DS_Store":
                out.append(os.path.relpath(os.path.join(dp, fn), _PKG))
    return sorted(out)


def test_every_non_python_file_in_the_package_is_shipped():
    with open(os.path.join(_REPO, "pyproject.toml"), "rb") as fh:
        cfg = tomllib.load(fh)
    globs = cfg["tool"]["setuptools"]["package-data"]["model_accounts"]
    files = _data_files()
    # Hand-counted: two codex marker lists + one agy marker list (v0.6.1 removed codex_auto's Node supervisor `.mjs`)
    assert files == ["agy_quota_markers.json", "codex_auth_markers.json", "codex_quota_markers.json"]
    missing = [f for f in files if not any(fnmatch.fnmatch(f, g) for g in globs)]
    assert not missing, "these files will not ship in the wheel: %s (register them in package-data in pyproject.toml)" % missing
