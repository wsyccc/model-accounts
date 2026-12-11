# -*- coding: utf-8 -*-
"""envfile.py -- the **python-side reader** of the host repo root `.env` (twin implementation of dev-harness `bin/_load-env.sh`).

Ported from dev-harness `lib/envfile.py` (2026-11-30 pool move step 1): only `parse` / `value`, which the pool uses, were moved (verbatim);
`injected_keys` is dev-harness test infrastructure and stays there. The `bin/_load-env.sh` / parity lock mentioned below live in the dev-harness repo.

## Why it exists

On the bash side `bin/_load-env.sh` is the single source for "repo-root `.env` -> process env"; every `bin/` entry point sources it before `exec`.
**The python side had no counterpart** -- so any "python not started via a bin entry point" (most typically a **PreToolUse hook** started directly by
Claude Code) could not see the keys in `.env` at all: the hook process's env is decided by Claude Code, and `.env` was never loaded into it.
By design (2026-09-03) switches may live in `.env` (a pod's `.env` is not tracked by git anyway) => switches go through `.env` =>
hooks must be able to read it themselves.

**Do not write a separate "simple .env parser" in each consumer** -- that creates two interpretations: `_load-env.sh` accepts `export KEY=v`,
accepts matched quotes, strips spaces inside `key`, and **gives precedence to a non-empty same-named variable already in the environment**; an ad-hoc `line.split("=")`
handles none of the four. Parity lock `tests/test_hook_env_dump.py::test_python_reader_matches_the_bash_loader`
feeds the same tricky fixture to both sides and compares.

## Semantics (aligned rule by rule with `_load-env.sh`)

- Blank lines / lines starting with `#` -> skipped; lines without `=` -> skipped.
- Strip the `export ` prefix; **remove all** spaces in the key (`_load-env.sh` uses `${key// /}`).
- The key must start with `[A-Za-z_]`, otherwise skipped.
- One layer of **matched** `"` or `'` around the value is stripped (unmatched quotes are left alone).
- Trailing `\r` tolerated (`.env` saved by Windows editors).
- **Duplicate keys: the first occurrence** (precisely, **the first non-empty value**) **wins**. This was measured, not assumed:
  `_load-env.sh` `export`s each line as it reads it, and its leading `[ -n "${!key:-}" ] && continue` checks
  the value *currently in the process* -- the first line was already exported, so the second line is blocked by it. If the first value is an **empty string**,
  `-n` fails => a later non-empty value still gets written. Do not write it as "later overrides earlier" (the first version did,
  and the parity lock went red immediately: for `ZZTEST_DUP` python gave `second`, bash gave `first`).
- File missing / unreadable -> empty dict (**never raises**: callers are mostly gates and must not crash just because there is no `.env`).
"""
from __future__ import annotations

import os
import re

#: Upper bound for reading `.env`. It should be a few KB; actually reading a huge file most likely means a wrong path,
#: and an unbounded read would drag it along on **every Bash call** (the hook is on the hottest path).
MAX_BYTES = 256 * 1024

_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def parse(path: str) -> dict:
    """`.env` file -> `{KEY: value}`. Unreadable / missing -> `{}` (does not raise)."""
    try:
        if os.path.getsize(path) > MAX_BYTES:
            return {}
        with open(path, encoding="utf-8", errors="replace") as fh:
            raw = fh.read()
    except OSError:
        return {}
    out: dict = {}
    for line in raw.splitlines():
        line = line.rstrip("\r")
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, _, val = line.partition("=")
        if key.startswith("export "):
            key = key[len("export "):]
        key = key.replace(" ", "")
        if not _KEY_RE.match(key):
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        # The first **non-empty** value wins (verbatim replica of `_load-env.sh`'s `[ -n "${!key:-}" ] && continue`:
        # it checks "a non-empty value is already in the process", and it exports each line as read => with duplicates in the file the first non-empty one wins).
        if not out.get(key):
            out[key] = val
    return out


def value(key: str, *, env=None, repo: str = "", path: str = "") -> str:
    """Get one key: **a non-empty same-named value in the process env wins**, otherwise fall back to the repo-root `.env`; neither -> `""`.

    Precedence matches `_load-env.sh` ("already-exported / inline-on-command-line variables win, `.env` is only the fallback") --
    do not reverse it: reversed, the troubleshooting path "temporarily turn a switch off via env" stops working immediately.
    """
    env = os.environ if env is None else env
    got = str(env.get(key) or "").strip()
    if got:
        return got
    p = path or (os.path.join(repo, ".env") if repo else "")
    if not p:
        return ""
    return str(parse(p).get(key) or "").strip()
