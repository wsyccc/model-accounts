# -*- coding: utf-8 -*-
"""Locks on the package's shared small helpers (`src/model_accounts/_internal/`, the three ported from dev-harness `lib/` in pool move step 1).

- `flockwait`: "wait for a flock with a timeout" -- the first five tests are ported verbatim from dev-harness `tests/test_flockwait.py` (the half about the shared helper itself;
  whether dev-harness's three consumers use it is locked in dev-harness). Only `BlockingIOError` is retried; real errors are not treated as "lock is held".
- `envfile`: read semantics of the host repo-root `.env` (hand-written fixtures, checked rule by rule against the semantics list in `envfile.py`'s header; the parity lock against dev-harness `_load-env.sh`
  lives in dev-harness and runs against the pinned copy).
- `atomicio.write_json_atomic`: byte format reproduces the original call sites verbatim; without mode, new files follow umask (= dev-harness behavior).
Each test states which production change turns it red.
"""
from __future__ import annotations

import fcntl
import json
import os
import stat
import sys
import time

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if os.path.join(_REPO, "src") not in sys.path:
    sys.path.insert(0, os.path.join(_REPO, "src"))

import pytest  # noqa: E402
from model_accounts._internal import atomicio as A  # noqa: E402
from model_accounts._internal import envfile as EF  # noqa: E402
from model_accounts._internal import flockwait as FW  # noqa: E402


# ── flockwait (ported) ──────────────────────────────────────────────────────────
def _held(tmp_path):
    """Open an fd that **already holds** LOCK_EX (the caller closes it)."""
    p = tmp_path / "x.lock"
    holder = open(p, "w")
    fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
    return p, holder


# ── (1) the shared helper itself ──────────────────────────────────────────────────
def test_uncontended_acquire_costs_nothing(tmp_path):
    """Uncontended: acquired on the first try -> no callback, no sleep.

    Break: move `on_wait` outside the `try` (called every time) -> red.
    """
    calls = []
    with open(tmp_path / "free.lock", "w") as f:
        t0 = time.monotonic()
        FW.acquire(f.fileno(), timeout=30, on_wait=lambda w: calls.append(w))
        assert calls == []
        assert time.monotonic() - t0 < 0.5


def test_timeout_uses_the_callers_error_class_and_wording(tmp_path):
    """On timeout it raises the **caller's** exception class + the caller's message (the shared helper must not invent one).

    Break: ignore `error=` / `timeout_message=` and always raise `FW.LockTimeout` -> red.
    (Real cost: `dev-review` once copied podstate's message and printed three false statements + an env name that has no effect there.)
    """
    class MyBusy(TimeoutError):
        pass

    p, holder = _held(tmp_path)
    try:
        with open(p, "w") as f:
            with pytest.raises(MyBusy) as ei:
                FW.acquire(f.fileno(), timeout=0.2, error=MyBusy,
                                  timeout_message=lambda w: "my own words waited=%.0f" % (w >= 0))
            assert "my own words" in str(ei.value)
    finally:
        holder.close()


def test_a_real_oserror_is_not_mistaken_for_a_busy_lock(tmp_path):
    """This is the **main payoff** of consolidating: `EBADF` must not be treated as "lock is held".

    Break: revert `except BlockingIOError` to a bare `except OSError` -> it spins until the deadline and raises
    `LockTimeout` => red (it must raise `OSError` immediately, and **not** an instance of `LockTimeout`).
    """
    f = open(tmp_path / "bad.lock", "w")
    bad_fd = f.fileno()
    f.close()                                   # fd already closed -> flock must fail with EBADF
    t0 = time.monotonic()
    with pytest.raises(OSError) as ei:
        FW.acquire(bad_fd, timeout=30, lock_path=str(tmp_path / "bad.lock"))
    assert not isinstance(ei.value, FW.LockTimeout), "a real error was treated as \"lock is held\""
    assert time.monotonic() - t0 < 1.0, "it spun -- real errors are still being retried as EAGAIN"


def test_diagnostics_failure_never_breaks_the_lock(tmp_path):
    """`on_wait` raising (it reads disk / runs ps) must not break lock acquisition itself.

    Break: remove the `try/except` around `on_wait` -> red (a RuntimeError would escape instead of a timeout).
    """
    def boom(_w):
        raise RuntimeError("describe_owner crashed")

    p, holder = _held(tmp_path)
    try:
        with open(p, "w") as f:
            with pytest.raises(FW.LockTimeout):
                FW.acquire(f.fileno(), timeout=0.2, on_wait=boom)
    finally:
        holder.close()


def test_backoff_grows_but_is_capped(tmp_path, monkeypatch):
    """Backoff grows exponentially and **is capped** -- without the cap = waiting a long time after the lock is already free.

    Break: remove the `min` in `min(delay * 2, max_delay)` -> red.
    """
    slept = []
    monkeypatch.setattr(FW.time, "sleep", lambda s: slept.append(s))
    p, holder = _held(tmp_path)
    try:
        with open(p, "w") as f:
            with pytest.raises(FW.LockTimeout):
                FW.acquire(f.fileno(), timeout=0.3, first_delay=0.01, max_delay=0.05)
    finally:
        holder.close()
    assert len(slept) >= 4, slept
    assert slept[0] == pytest.approx(0.01) and slept[1] == pytest.approx(0.02)
    assert max(slept) <= 0.05 + 1e-9, "backoff is not capped: %r" % slept[:12]



# ── envfile (hand-written fixtures) ──────────────────────────────────────────────────────────
# Break: `export ` not stripped / spaces in key not removed / unmatched quotes stripped / later duplicate overrides earlier / process env not preferred / raises when unreadable.
def test_envfile_parse_follows_the_loader_semantics(tmp_path):
    p = tmp_path / ".env"
    p.write_text("# comment\n\nexport A=1\nB C=2\nQ1=\"x y\"\nQ2='z'\nQ3=\"half\nDUP=\nDUP=second\nDUP=third\n"
                 "9BAD=1\nNOEQ\nCR=v\r\n", encoding="utf-8")
    got = EF.parse(str(p))
    assert got == {"A": "1", "BC": "2", "Q1": "x y", "Q2": "z", "Q3": "\"half", "DUP": "second", "CR": "v"}
    assert EF.parse(str(tmp_path / "nope")) == {}


def test_envfile_value_prefers_the_process_env(tmp_path):
    (tmp_path / ".env").write_text("K=from-file\n", encoding="utf-8")
    assert EF.value("K", env={"K": "from-env"}, repo=str(tmp_path)) == "from-env"
    assert EF.value("K", env={"K": "  "}, repo=str(tmp_path)) == "from-file"
    assert EF.value("K", env={}, repo="") == ""
    assert EF.value("MISSING", env={}, repo=str(tmp_path)) == ""


# ── atomicio (the two additions from the move) ────────────────────────────────────────────────────
# Break: `write_json_atomic` changes the byte format (downstream compares / dedupes by bytes) / `trailing_newline` stops working / new files become 0600 without mode
# (in dev-harness these files are 0644 and the move must not change behavior) or a given mode has no effect.
def test_write_json_atomic_keeps_the_byte_shape_and_modes(tmp_path):
    p = tmp_path / "s.json"
    A.write_json_atomic(str(p), {"b": "é", "a": 1})
    assert p.read_text(encoding="utf-8") == '{\n  "b": "é",\n  "a": 1\n}'
    A.write_json_atomic(str(p), {"a": 1}, indent=None, trailing_newline=True)
    assert p.read_text(encoding="utf-8") == '{"a": 1}\n'
    old = os.umask(0o022)
    try:
        q = tmp_path / "new.json"
        A.write_json_atomic(str(q), {})
        assert stat.S_IMODE(os.stat(q).st_mode) == 0o644
        r = tmp_path / "private.json"
        A.write_json_atomic(str(r), {}, mode=0o600)
        assert stat.S_IMODE(os.stat(r).st_mode) == 0o600
    finally:
        os.umask(old)
