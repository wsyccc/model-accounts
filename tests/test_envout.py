# -*- coding: utf-8 -*-
"""`model_accounts.envout`: how the new env from failover / account picking is handed over -- secrets never go to stdout.

Incident (2026-11-19, rusty main session): running `account-failover pod-preflight --pod-dir ~/code/pods/p2` by hand
put a whole `CLAUDE_CODE_OAUTH_TOKEN=<plaintext>` line on stdout into the session transcript. This file locks the pure functions and the file-writing step;
CLI / glue end-to-end is in `tests/test_pod_entry_failover.py`, `tests/test_account_failover_callsites.py`.
"""
from __future__ import annotations

import io
import os
import stat
import sys
import threading

import pytest

_LIB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

from model_accounts import envout as EO  # noqa: E402

#: Hand-written "real-shaped" token: 13-char prefix + 60-char middle + 4-char tail = 77 chars. All expected values are hand-computed literals.
_MID = "Mid" * 20
TOKEN = "sk-ant-oat01-" + _MID + "wxyz"


# Break: `mask` reveals more (e.g. the first 16 chars) / drops the prefix / does not reveal the last 4 -> literals don't match.
def test_mask_keeps_only_the_known_prefix_and_the_last_four():
    assert EO.mask(TOKEN) == "sk-ant-oat01-…wxyz (77 chars)"
    # no 6 consecutive chars of the middle may appear in the redacted result
    got = EO.mask(TOKEN)
    assert not any(_MID[i:i + 6] in got for i in range(len(_MID) - 5))


# Break: short values also reveal the last 4 chars (revealing 4 of a 10-char token = revealing almost half).
def test_short_values_show_only_their_length():
    assert EO.mask("tok-claude") == "… (10 chars)"
    assert EO.mask("sk-ant-api03-short") == "sk-ant-api03-… (18 chars)"


# Break: guessing secrets by key name (new key `SOME_NEW_KEY` not in a list is shown as is) / paths get redacted too / empty values don't say "unset".
def test_display_masks_everything_except_absolute_paths():
    env = {"CLAUDE_CONFIG_DIR": "/h/.claude", "CLAUDE_CODE_OAUTH_TOKEN": TOKEN,
           "ANTHROPIC_API_KEY": "", "SOME_NEW_KEY": "plain-value-0123456789-abcdefghij"}
    assert EO.display_lines(env) == [
        "ANTHROPIC_API_KEY=(unset this key)",
        "CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-…wxyz (77 chars)",
        "CLAUDE_CONFIG_DIR=/h/.claude",
        "SOME_NEW_KEY=…ghij (33 chars)",
    ]


# Break: remove `fchmod` -> a 0644 file pre-created by someone else is still 0644 after writing; remove `O_TRUNC` -> leftover lines from last time remain.
def test_write_env_file_is_0600_and_rewrites_the_whole_file(tmp_path):
    d = str(tmp_path)
    p = os.path.join(d, "env")
    with open(p, "w", encoding="utf-8") as f:
        f.write("STALE_KEY=from-last-time-and-much-longer-than-the-new-content\n")
    os.chmod(p, 0o644)
    EO.write_env_file(p, {"CLAUDE_CONFIG_DIR": "/h/.claude", "CLAUDE_CODE_OAUTH_TOKEN": TOKEN, "X": ""})
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    with open(p, encoding="utf-8") as f:
        assert f.read() == ("CLAUDE_CODE_OAUTH_TOKEN=" + TOKEN + "\n"
                            "CLAUDE_CONFIG_DIR=/h/.claude\nX=\n")
    EO.write_env_file(p, {})                       # "if given, always rewritten": no env this time = empty file
    assert os.path.getsize(p) == 0


# Break: remove `O_NOFOLLOW` -> follows the symlink and writes credentials into the file it points to.
def test_refuses_a_symlink(tmp_path):
    d = str(tmp_path)
    target = os.path.join(d, "elsewhere")
    with open(target, "w", encoding="utf-8") as f:
        f.write("untouched\n")
    link = os.path.join(d, "env")
    os.symlink(target, link)
    with pytest.raises(EO.EnvFileError):
        EO.write_env_file(link, {"CLAUDE_CODE_OAUTH_TOKEN": TOKEN})
    with open(target, encoding="utf-8") as f:
        assert f.read() == "untouched\n"


# Break: remove "regular files only" -> `--env-file /dev/ttysNNN` spits plaintext onto the terminal (original ticket: refuse when a tty is detected).
def test_refuses_a_terminal():
    master, slave = os.openpty()
    try:
        with pytest.raises(EO.EnvFileError):
            EO.write_env_file(os.ttyname(slave), {"CLAUDE_CODE_OAUTH_TOKEN": TOKEN})
        os.set_blocking(master, False)
        try:
            leaked = os.read(master, 4096)
        except (BlockingIOError, OSError):
            leaked = b""
        assert TOKEN.encode() not in leaked
    finally:
        os.close(master)
        os.close(slave)


# Break: remove "regular files only" -> a FIFO with a reader is written anyway (`--env-file >(cat)` has this shape).
def test_refuses_a_pipe_with_a_reader(tmp_path):
    d = str(tmp_path)
    fifo = os.path.join(d, "fifo")
    os.mkfifo(fifo)
    rfd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    try:
        with pytest.raises(EO.EnvFileError):
            EO.write_env_file(fifo, {"CLAUDE_CODE_OAUTH_TOKEN": TOKEN})
        try:
            leaked = os.read(rfd, 4096)
        except (BlockingIOError, OSError):
            leaked = b""
        assert TOKEN.encode() not in leaked
    finally:
        os.close(rfd)


# Break: remove `O_NONBLOCK` -> a FIFO with no reader hangs open forever (and the whole failover path with it).
def test_a_pipe_without_reader_fails_fast_instead_of_hanging(tmp_path):
    d = str(tmp_path)
    fifo = os.path.join(d, "fifo")
    os.mkfifo(fifo)
    box = {}

    def _go():
        try:
            EO.write_env_file(fifo, {"A": "1"})
            box["r"] = "wrote"
        except EO.EnvFileError:
            box["r"] = "refused"

    t = threading.Thread(target=_go, daemon=True)
    t.start()
    t.join(10)
    hung = t.is_alive()         # record first, then unblock: once unblocked it is refused by "regular files only" and the result is also refused (mutation test showed no-teeth)
    if hung:                    # unblock the hung open; don't leave the thread in the process
        os.close(os.open(fifo, os.O_RDONLY | os.O_NONBLOCK))
        t.join(5)
    assert not hung, "a FIFO with no reader hung the open"
    assert box.get("r") == "refused"


# Break: truncate before validating -> a value with a newline empties the file (or writes a file the glue misreads line by line).
def test_newline_in_a_value_is_refused_before_the_file_is_touched(tmp_path):
    d = str(tmp_path)
    p = os.path.join(d, "env")
    with open(p, "w", encoding="utf-8") as f:
        f.write("KEEP=1\n")
    with pytest.raises(EO.EnvFileError):
        EO.write_env_file(p, {"CLAUDE_CODE_OAUTH_TOKEN": "abc\nEVIL=1"})
    with pytest.raises(EO.EnvFileError):
        EO.write_env_file(p, {"BAD KEY": "x"})
    with open(p, encoding="utf-8") as f:
        assert f.read() == "KEEP=1\n"


# Break: `deliver` writes the full values to err (or anywhere else) when no file is given.
def test_deliver_without_a_file_only_shows_the_masked_form():
    err = io.StringIO()
    EO.deliver({"CLAUDE_CODE_OAUTH_TOKEN": TOKEN}, "", tag="[t]", err=err)
    out = err.getvalue()
    assert TOKEN not in out and "sk-ant-oat01-…wxyz (77 chars)" in out
    assert "--env-file" in out                     # tells the human how to get the full values


# Break: `deliver` does not raise when writing the file fails (the caller would then claim "switched").
def test_deliver_raises_when_the_file_cannot_be_written(tmp_path):
    d = str(tmp_path)
    with pytest.raises(EO.EnvFileError):
        EO.deliver({"CLAUDE_CODE_OAUTH_TOKEN": TOKEN}, d, tag="[t]", err=io.StringIO())  # a directory, not a file
