# -*- coding: utf-8 -*-
"""flockwait -- the **single** low-level implementation of "wait for an `fcntl.flock` with a timeout" (iron rule 5).

Ported verbatim from dev-harness `lib/flockwait.py` (2026-11-30 pool move step 1: the pool's locks -- API-leg state, auth-alert dedup,
codex refresh / rejected-mid-run -- all use it). The "Problem" section below refers to locations in the dev-harness repo, kept for provenance.

## Problem
The repo had three copies of the same lock-acquire loop, ~12 lines each, with different semantics and defaults, and the backoff constants had started to drift:

| Location | Backoff | On timeout | Retries only `BlockingIOError`? |
|---|---|---|---|
| `lib/podstate/store.py::_acquire`  | 0.02 →×2→ 0.5 | `podstate.LockTimeout` + progress line | **yes** |
| `lib/larkx/ledger.py::_acquire`    | 0.05 →×2→ 1.0 | bare `TimeoutError`               | no (bare `OSError`) |
| `lib/findings/lock.py::StoreLock`  | constant 0.05        | `findings.LockTimeout`          | no (bare `OSError`) |

The last column is not a style difference, it is a **real bug**: a bare `except OSError` treats **real errors** like `EBADF` / `ENOLCK` (no lock service on NFS)
as "lock is held", so it spins for the whole timeout and then reports a misleading "who holds the lock" --
while the lock was never held. The podstate copy was fixed for exactly this in 2026 (R1 S3); the other two never caught up.
The first payoff of consolidating is bringing that fix to the other two.

Note -- **honest scope** (added in dev-review; do not read "three places" as "the whole repo"): one more lock loop of the same shape
was **not** merged in -- `lib/findings/debt.py` (on 2026-09-05 only its bare `except OSError` was narrowed to
`BlockingIOError`; its control flow is "timeout -> degrade to lockless read-modify-write", unlike this module's "timeout -> raise", so it was not forced in).
`lib/prqa/infra.py::_lock_metadata_guard` **was merged in** on 2026-09-05:
it previously used a bare `except (BlockingIOError, OSError)` (= `except OSError`; the subclass is redundant),
so real errors were treated as "lock held", spinning a full 10s before printing a misleading `metadata guard timeout`.

## Where the line is drawn: **mechanism here, policy stays with callers**
Only the mechanism "LOCK_NB polling + deadline + exponential backoff + retry only on EAGAIN" is shared. **Not moved**:
  - `timeout<=0 = wait forever` -- that is an escape hatch documented in podstate's README; for other callers `0` means
    "try once then fail"; making it global semantics = silently giving larkx/findings a permanent hang path.
  - timeout **messages** -- each lock has a different troubleshooting path (`dev-review` once copied podstate's message
    and printed three false statements + an env name that has no effect there). So `timeout_message` comes from the caller.
  - exception **type** -- callers pass their own class via `error=`, so existing catch sites like `except podstate.LockTimeout`
    need no changes.
  - `.owner` / `.info` side files, `_held` reentrancy tables, stale-lock PID diagnostics -- each caller's own bookkeeping, hooked in via `on_wait`.

Note -- **zero regression when uncontended**: the first `LOCK_NB` succeeds -> no sleep, no `on_wait` call, no disk reads.
"""
from __future__ import annotations

import fcntl
import time
from typing import Callable, Optional

__all__ = ["LockTimeout", "acquire", "FIRST_DELAY_S", "MAX_DELAY_S"]

#: First backoff (seconds). Legitimate critical sections are millisecond-scale, so the first tick must be short.
FIRST_DELAY_S = 0.02
#: Backoff cap (seconds). Any longer and we would "still wait half a second after the lock is free".
MAX_DELAY_S = 0.5


class LockTimeout(TimeoutError):
    """Lock not acquired within the limit. Callers usually pass their own subclass / same-named class (`error=`)."""


def acquire(fd: int, *, timeout: float, lock_path: str = "",
            error: type = LockTimeout,
            timeout_message: Optional[Callable[[float], str]] = None,
            on_wait: Optional[Callable[[float], None]] = None,
            first_delay: float = FIRST_DELAY_S,
            max_delay: float = MAX_DELAY_S) -> None:
    """Poll `flock(fd, LOCK_EX|LOCK_NB)` non-blockingly until the lock is acquired or the timeout expires.

    - `timeout` in **seconds**; `<=0` = try once, no waiting (NOT "wait forever" -- that is caller policy;
      callers who want it do a blocking `fcntl.flock(fd, LOCK_EX)` themselves before calling).
    - `error` / `timeout_message`: on timeout `raise error(timeout_message(seconds_waited))`.
    - `on_wait(seconds_waited)`: called every time the lock is **not** acquired (diagnostics / progress line / stale-lock check).
      Any exception it raises is swallowed -- **diagnostics must never break lock acquisition itself**.

    Only `BlockingIOError` (= EAGAIN/EWOULDBLOCK, "lock is held") is retried. Do not go back to a bare `except OSError`:
      `EBADF` / `ENOLCK` are real errors; swallowing them = spinning the full timeout + a misleading error.
      `EINTR` needs no handling (PEP 475 retries automatically).
    """
    started = time.monotonic()
    deadline = started + timeout
    delay = first_delay
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            now = time.monotonic()
            waited = now - started
            if now >= deadline:
                msg = (timeout_message(waited) if timeout_message
                       else "timed out waiting for %s (%gs)" % (lock_path or "<lock>", timeout))
                raise error(msg)
            if on_wait is not None:
                try:
                    on_wait(waited)
                except Exception:      # noqa: BLE001 a failing diagnostic must never break lock acquisition
                    pass
            time.sleep(delay)
            delay = min(delay * 2, max_delay)
