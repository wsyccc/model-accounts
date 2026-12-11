# -*- coding: utf-8 -*-
"""Atomic write: temp file in the same directory + `os.replace` (readers always see either the complete old version or the complete new one).

Why: `open(path, "w")` truncates first and writes in chunks, so another process reading mid-way sees an empty / partial file (measured: direct writes 44% bad JSON reads, atomic 0).
Every file in this repo that "one process writes and another reads on a schedule" (pool state, quota ledgers) goes through here; lint `tests/test_atomic_write.py`.
Temp file name `.<name>.<pid>.<thread>.tmp`: same directory (replace across filesystems is not atomic), leading dot + .tmp suffix (does not look like a real artifact),
carries the pid **and the thread id** (two writers never clobber each other: with only the pid, two threads of one process collide on one temp name and one's replace publishes the other's half-written file).
Does not swallow exceptions: if the write fails it raises (it only guarantees the temp file is cleaned up).
"""
from __future__ import annotations

import json
import os
import threading
from typing import Optional


def tmp_name_for(path: str, *, pid: Optional[int] = None, tid: Optional[int] = None) -> str:
    d, name = os.path.split(os.fspath(path))
    return os.path.join(d, ".%s.%d.%d.tmp" % (name, os.getpid() if pid is None else pid,
                                               threading.get_ident() if tid is None else tid))


def write_bytes_atomic(path: str, data: bytes, *, mode: Optional[int] = None, fsync: bool = False) -> str:
    """`mode` omitted = inherit the target's existing permissions (for a 600 private target, not inheriting would be a silent permission downgrade); new targets follow umask."""
    p = os.fspath(path)
    parent = os.path.dirname(p)
    if parent:
        os.makedirs(parent, exist_ok=True)
    if mode is None:
        try:
            mode = os.stat(p).st_mode & 0o7777
        except OSError:
            mode = None
    tmp = tmp_name_for(p)
    try:
        # Target missing and no mode -> 0o666 filtered by umask (= the permissions of `open(p, "w")`, same as dev-harness `lib/atomicio.py`: after the pool move,
        # writers that pass no mode still get 0644; writers needing privacy pass mode=0o600 explicitly).
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o666 if mode is None else mode)
        try:
            os.write(fd, data)
            if fsync:
                os.fsync(fd)
        finally:
            os.close(fd)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return p


def write_text_atomic(path: str, text: str, *, mode: Optional[int] = None, encoding: str = "utf-8",
                      fsync: bool = False) -> str:
    return write_bytes_atomic(path, (text or "").encode(encoding), mode=mode, fsync=fsync)


def write_json_atomic(path: str, obj, *, indent: Optional[int] = 2, ensure_ascii: bool = False,
                      trailing_newline: bool = False, encoding: str = "utf-8", fsync: bool = False,
                      mode: Optional[int] = None, **dumps_kwargs) -> str:
    """JSON variant (ported from dev-harness `lib/atomicio.py`, pool move step 1: all pool state files are written through it).
    `indent` / `ensure_ascii` / `trailing_newline` reproduce the original call sites' byte format **verbatim** (switching to atomic writes must not change the output format --
    downstream code compares / dedupes by bytes)."""
    payload = json.dumps(obj, indent=indent, ensure_ascii=ensure_ascii, **dumps_kwargs)
    if trailing_newline:
        payload += "\n"
    return write_text_atomic(path, payload, mode=mode, encoding=encoding, fsync=fsync)
