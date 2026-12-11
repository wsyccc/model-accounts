# -*- coding: utf-8 -*-
"""model_accounts.envout -- how the "env the child claude must switch to" computed by failover / account picking is handed over: **secrets never go to stdout**.

## What it fixes
`bin/account-failover switch|pod-retry|pod-preflight` and `python3 -m accounts.balance env` used to print the new env line by line as
`KEY=value` to stdout (for bash glue to `export`), including plaintext `CLAUDE_CODE_OAUTH_TOKEN` / `ANTHROPIC_API_KEY`.
A human or agent running it once by hand in a terminal / Bash tool put the credential into the session transcript and logs (2026-11-19 incident in rusty's main session:
`account-failover pod-preflight --pod-dir ~/code/pods/p2`).
Note: "refuse only when a tty is detected" does not stop this shape: the stdout an agent's Bash tool gets is a **pipe**, not a tty.
=> The root fix = the full env **never goes to stdout at all**, not "depending on the situation".
The sibling `python3 -m podspawn child-env` (env for starting a child claude, used by five entry points) follows the same contract: its whole output is a block
of sh for the entry point to `.`-source (`unset ... / export K='v'`), not `KEY=value` lines => it only borrows the writing half `write_private_file`
+ the redaction half `display_lines`.

## Contract (callers follow this; spec `docs/design/account-failover.md` §5.9)
- The full env is written only to the env file the caller provides (CLI argument `--env-file <path>`): **0600**, **regular files** only (terminal / pipe / device /
  symlink are all refused, `EnvFileError`), one `KEY=value` per line (empty value = unset that key). **If given, it is always rewritten** (truncated to empty
  even if there is no env this time) => the file content always equals "this run's" result, never leftovers from the previous run.
  bash glue: `mktemp` the file (mktemp itself is 0600) -> pass the path -> read it with `done < file` -> `rm -f`.
- stdout **never has env lines** (only control lines like ACTION / ACCOUNT / SESSION_ID remain).
  Do not put the redacted `KEY=<redacted>` back on stdout: glue exports `KEY=value` line by line, and any glue that hasn't been updated (old functions already
  sourced into memory in a running watchdog shell) would export the redacted string as a token -- account switched, credential broken. No env lines on stdout =>
  old glue at worst "fails to switch" (both keys unchanged, still a consistent old account), never half new half old.
- The redacted version is only for humans and goes to stderr (`display_lines`): **absolute paths shown as is, every other non-empty value redacted** (only known prefix + last 4 chars + length).
  Deliberately does not guess "which is a secret" by key name: redact by default, only paths pass => a new env key added later cannot leak plaintext even if nobody registers it.

agentkit imports only the stdlib (`docs/design/agentkit.md`) -- so this does not reuse `redactshapes`' key-name table,
and instead uses the "redact by default" rule above (which is more conservative than guessing by name anyway).
"""
from __future__ import annotations

import os
import re
import stat
from typing import List, Mapping, Optional, TextIO

#: "Known prefix" kept when redacting: the type segment of Anthropic OAuth tokens / API keys (`sk-ant-oat01-` / `sk-ant-api03-`);
#: not secret, yet the most useful part for troubleshooting (OAuth or API key?). Other values have no prefix to keep.
KNOWN_PREFIX = re.compile(r"sk-ant-[a-z]+\d*-|sk-")
#: Only reveal the last 4 chars if at least this many chars remain after removing the prefix (revealing 4 of a short value = revealing a big chunk; show length only).
TAIL_MIN_HIDDEN = 20
#: How "this key will be unset" (empty value) is displayed.
UNSET_SHOWN = "(unset this key)"

_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


class EnvFileError(Exception):
    """The env file cannot be written / must not be written there. Callers must then **not** claim "switched" (the new account's env was not handed over)."""


def mask(value: str) -> str:
    """Pure function: a value -> its redacted form (only known prefix + last 4 chars + length)."""
    v = str(value)
    m = KNOWN_PREFIX.match(v)
    head = m.group(0) if m else ""
    if len(v) - len(head) >= TAIL_MIN_HIDDEN + 4:
        return "%s…%s (%d chars)" % (head, v[-4:], len(v))
    return "%s… (%d chars)" % (head, len(v))


def shown(value) -> str:
    """Pure function: the value as shown to humans. Empty = to be unset; absolute paths as is; everything else redacted (see "redact by default" in the header)."""
    v = "" if value is None else str(value)
    if not v:
        return UNSET_SHOWN
    if os.path.isabs(v) and "\n" not in v:
        return v
    return mask(v)


def display_lines(env: Optional[Mapping[str, str]]) -> List[str]:
    """Pure function: env -> human-readable `KEY=<shown>` lines (sorted by key). Only ever write these to stderr (header: never back to stdout)."""
    return ["%s=%s" % (k, shown(v)) for k, v in sorted((env or {}).items())]


def file_text(env: Optional[Mapping[str, str]]) -> str:
    """Pure function: env -> full env file text (`KEY=value\\n` per line, sorted by key).

    Key not a valid shell variable name, or value containing newline / NUL -> `EnvFileError`: glue reads **line by line**, so a value with a newline would have its
    second half exported as another `KEY=value` line. Better not to deliver this time than to write a file that will be misread.
    """
    lines = []
    for k, v in sorted((env or {}).items()):
        k = str(k)
        v = "" if v is None else str(v)
        if not _KEY_RE.match(k):
            raise EnvFileError("key %r is not a valid shell variable name" % k)
        if any(c in v for c in ("\n", "\r", "\0")):
            raise EnvFileError("value of %s contains newline / NUL (glue reads line by line and would misread it)" % k)
        lines.append("%s=%s\n" % (k, v))
    return "".join(lines)


def write_env_file(path: str, env: Optional[Mapping[str, str]]) -> None:
    """IO: write the full env text to `path` (0600, regular files only, truncate and rewrite). All failures -> `EnvFileError`.

    Computes the full text before touching the file: if `file_text` refuses, not a single byte is changed; the write-side defenses are in `write_private_file`.
    """
    write_private_file(path, file_text(env))


def write_private_file(path: str, text: str) -> None:
    """IO: write a **ready-made text containing secrets** to `path` (0600, regular files only, truncate and rewrite). All failures -> `EnvFileError`.

    The writing half of `write_env_file`; callers whose text is not `KEY=value` lines use it directly -- e.g. `python3 -m podspawn child-env
    --env-file` (the text is a block of sh `unset ... / export K='v'` for the entry point to `.`-source).
    - `O_NOFOLLOW`: the path itself is a symlink -> refuse (do not follow a symlink and write credentials elsewhere);
    - `O_NONBLOCK`: if the path is a FIFO with no reader, fail immediately instead of hanging the whole failover path;
    - after opening, `fstat` checks for a **regular file**: terminal (`/dev/tty`) / pipe / device are all refused -- also closes the "plaintext to the terminal" path from the file side;
    - `fchmod(0o600)`: if someone pre-created the file with wide permissions, tighten it before writing.
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as e:
        raise EnvFileError("cannot open %s (%s)" % (path, e)) from e
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise EnvFileError("%s is not a regular file (terminal / pipe / device) -- the full env is not written there" % path)
        os.fchmod(fd, 0o600)
        view = memoryview(text.encode("utf-8"))
        while view:
            n = os.write(fd, view)
            view = view[n:]
    except OSError as e:
        raise EnvFileError("cannot write %s (%s)" % (path, e)) from e
    finally:
        os.close(fd)


def deliver(env: Optional[Mapping[str, str]], env_file: str, *, tag: str, err: TextIO) -> None:
    """Hand over this run's env: `env_file` given -> write the full text there (truncate and rewrite); print the redacted version to stderr for humans.

    Write fails -> `EnvFileError` (callers must treat it as "the new account's env was not handed over"). `env_file` not given = run by hand / just looking:
    the full values go nowhere; stderr only says how to get them.
    """
    if env_file:
        write_env_file(env_file, env)
    lines = display_lines(env)
    if not lines:
        return
    err.write("%s new env (redacted; %s):\n" % (
        tag, "full values written to %s (0600)" % env_file if env_file
        else "full values are never printed to stdout -- to hand them to bash use --env-file <file created by mktemp>"))
    for ln in lines:
        err.write("%s   %s\n" % (tag, ln))
