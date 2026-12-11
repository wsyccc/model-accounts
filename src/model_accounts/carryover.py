# -*- coding: utf-8 -*-
"""accounts.carryover -- **carry the session context along** when switching accounts (design direction set 2026-08-12).

## What it fixes
`accounts.failover.apply_switch` used to **always clear `session_id`**, for the reason stated in its own docstring:
"sessions are stored per config directory; `--resume` cannot cross directories". **That only holds if no files are moved.**

The question was "can we save the session first, like Raycast does, and pick it up again after switching?". A controlled experiment on rusty
(reproducible verbatim; for the `/tmp` run the location was `-private-tmp-…`):

    control (not copied)  → No conversation found with session ID: …
    treatment (copied)    → ALPHA7        ← remembers a passphrase said in a **different** config dir

=> a transcript is just a plain JSONL file: **copy it into the matching directory of the new config dir and `--resume` picks up the full context**.
This module is that step: locate the old account's transcript -> copy it into the same-named directory of the new account -> let `apply_switch` keep `session_id`.

## Three hard constraints (each has a regression lock; do not regress)

1. **`<cwd encoding>` must use realpath.** On macOS `/tmp` is a symlink to `/private/tmp`, and on rusty `~/code` is a symlink to
   `~/Work/acme/code` -- a directory name computed from the symlinked path **does not exist on disk** (the very first attempt hit this).
   Evidence (seen with `ls -la` on rusty, 2026-08-12): `~/.claude_all/projects/-Users-rusty-code-pods-p4`
   is a **symlink** pointing at the real `-Users-rusty-Work-acme-code-pods-p4` -- i.e. claude always writes using the realpath encoding.
   Hence: **finding the source** tries both spellings (some machines still have symlink-named dirs), **writing the destination uses only the realpath encoding** (wrong name = the new account's
   `--resume` cannot find it = the copy was wasted). Regression lock `test_dest_dir_is_the_realpath_encoding`.

2. **The same-named sidecar directory must move too.** Next to `<sid>.jsonl` there is a `<sid>/`; measured (mac + rusty) it holds:
     · `tool-results/*.txt` -- **large tool outputs offloaded from the transcript body** (the transcript is only complete with them);
     · `subagents/agent-<id>.jsonl` + `.meta.json` -- subagent transcripts.
   Measured sizes: mac pod sidecar p50 ≈ 390KB; rusty pod sidecar p50 ≈ 720KB, **max 67.7MB**
   (a 1.3MB body with 14 subagents + 7 tool-results attached). Leaving it behind loses things the body references, so **move it too**.
   Note: ordering is load-bearing: **sidecar first, the jsonl is atomically placed last** -- so "jsonl present" always implies "the sidecar copy was already attempted",
   and there is no intermediate state of "body present, offloaded results missing".

3. **A failed carry must never break the switch.** Any failure (source missing / copy blew up / disk full / over the size cap) -> return
   `carried=False`, and `apply_switch` **falls back to the previous behavior** (clear `session_id` + `dropped_session=True`);
   **the switch itself still succeeds**. By design, switching matters more than keeping context -- losing context only means rereading TASK.md,
   failing to switch stalls the whole pod. Hence this module **never raises on any path**; it only returns `{"carried": False, "why": …}`.

## Size and quota cost (measured 2026-08-12; do not change the caps on a hunch)
· **Size** (real distribution measured with read-only `ls`): mac pod transcript jsonl p50 ≈ 0.6–1.7MB / p90 ≈ 2.8–3.1MB / max 10MB;
  **rusty pod jsonl p50 ≈ 3.1MB / p90 ≈ 8.6MB / max 11.5MB**, jsonl+sidecar worst case ≈ 78MB.
  Copying itself is **not slow**: measured on rusty, `cp` of 12MB (jsonl+sidecar) takes **45ms** -- no "long IO under a lock" problem,
  so no small cap for performance; `MAX_MB` is only a **safety valve** against pathological growth (default 256MB, far above the worst observed).
· **Quota** (rusty, `claude_all`, `opus[1m]`, single-turn `-p`, measured):
    new session                          → cache_creation **16,405** tok, $0.164
    resume a real 9.0MB transcript       → cache_creation **497,232** tok, $4.98, wall clock 9s
  => the first turn of resuming a large transcript really does consume ~0.5M input tokens. **But this is not an extra cost introduced by switching**:
  that measurement was **the same account resuming its own 12-day-old session**, with cache_read only 9,703 -- so the cost comes from
  **the prompt cache having long expired** (usage says `ephemeral_1h`, TTL one hour), not from "a different account". A rate-limited pod
  waits hours per the banner, **so the cache is certainly cold by the time it can run** -- i.e. for the same context, switching or not,
  the next turn pays again. The real trade-off is "**pay the 0.5M to keep context** vs **start a new session from TASK.md**",
  not "pay twice". Hence the default is **on**, and both the switch and the size cap are left tunable.
"""
from __future__ import annotations

import os
import re
import shutil

__all__ = ["enabled", "project_dir_name", "cwd_dir_names", "dest_dir_name",
           "find_source", "tree_bytes", "max_bytes", "carry",
           "ENABLED_ENV", "MAX_MB_ENV", "DEFAULT_MAX_MB"]

#: Master switch (`0/off/false/no` = off). Off = back to the old "switching always drops the session" behavior, never a silent half-carry.
ENABLED_ENV = "ACCOUNT_SESSION_CARRYOVER"
#: Size safety valve (jsonl + sidecar combined, MB). The default is far above the measured worst case (≈78MB); it only guards against pathological growth.
MAX_MB_ENV = "ACCOUNT_SESSION_CARRYOVER_MAX_MB"
DEFAULT_MAX_MB = 256

_OFF = ("0", "off", "false", "no")


def enabled(env=None) -> bool:
    """Carry master switch (default on). When off, `apply_switch` goes back verbatim to "switching clears session_id"."""
    env = os.environ if env is None else env
    return (env.get(ENABLED_ENV) or "").strip().lower() not in _OFF


def max_bytes(env=None) -> int:
    """Size cap (bytes). Not a positive integer -> use the default (**never** become 0 = never carry just because the env value is malformed)."""
    env = os.environ if env is None else env
    try:
        mb = int(str(env.get(MAX_MB_ENV, "")).strip() or DEFAULT_MAX_MB)
    except (TypeError, ValueError):
        mb = DEFAULT_MAX_MB
    if mb <= 0:
        mb = DEFAULT_MAX_MB
    return mb * 1024 * 1024


def project_dir_name(abs_workdir: str) -> str:
    """cwd -> claude's projects subdirectory name. **Reuses the one in `lib/cclaunch/build.py`** (iron rule 5: that is the single source of truth
    for this encoding, **every** non-alphanumeric such as `/`·`_`·`.` becomes `-`). Not importable -> use the same regex locally,
    **never a second set of semantics** (same handling as `lib/findings/podnudge.py`)."""
    try:
        from model_accounts import host as _host  # noqa: PLC0415 -- dev-harness injects cclaunch.build.project_dir_name
        return _host.get("project_dir_name")(abs_workdir or "")
    except Exception:  # noqa: BLE001
        return re.sub(r"[^A-Za-z0-9]", "-", abs_workdir or "")


def _realpath(p: str) -> str:
    try:
        return os.path.realpath(p)
    except Exception:  # noqa: BLE001
        return p


def dest_dir_name(cwd: str) -> str:
    """Directory name for the **write destination** = encoding of `realpath(cwd)`. See constraint 1 in the module header: claude always writes using realpath;
    the symlinked spelling = the new account's `--resume` cannot find it = the whole feature silently does nothing."""
    return project_dir_name(_realpath(cwd or ""))


def cwd_dir_names(cwd: str) -> list:
    """Candidate directory names for **finding the source** (realpath first, then the spelling as given; deduplicated, order preserved).

    Why try both: realpath is where claude writes now, but some machines still have **old dirs/symlinks** created under the symlinked name
    (rusty was measured to have two `-Users-rusty-code-pods-p*` symlinks). Trying only one = always a miss on exactly the machine that needs it.
    """
    out = []
    for cand in (_realpath(cwd or ""), cwd or ""):
        name = project_dir_name(cand)
        if name and name not in out:
            out.append(name)
    return out


def find_source(config_dir: str, cwd: str, session_id: str, *, isfile=os.path.isfile):
    """-> path of this session's transcript under the old account (not found -> None). `isfile` is injectable for pure tests."""
    if not (config_dir and cwd and session_id):
        return None
    for name in cwd_dir_names(cwd):
        p = os.path.join(config_dir, "projects", name, "%s.jsonl" % session_id)
        if isfile(p):
            return p
    return None


def tree_bytes(path: str) -> int:
    """Byte size of a file/directory (entries that cannot be measured count as 0; **never raises** -- it is only an input to the size cap)."""
    total = 0
    try:
        if os.path.isfile(path):
            return os.path.getsize(path)
        for root, _dirs, files in os.walk(path):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
    except Exception:  # noqa: BLE001
        return total
    return total


def _human(n: int) -> str:
    """Bytes -> human-readable size (small transcripts read `28.1KB`, not always `0.0MB` -- in a log that looks like "nothing was carried")."""
    return "%.1fMB" % (n / 1048576.0) if n >= 1048576 else "%.1fKB" % (n / 1024.0)


def _copy_sidecar(src_dir: str, dst_dir: str) -> str:
    """Copy `<sid>/` (tool-results + subagents). -> empty string = fine; non-empty = an honest degradation note.

    Note: failure is **not fatal**: the body (jsonl) is what `--resume` actually needs; a missing sidecar only means offloaded large
      tool outputs / subagent records are incomplete. But it **must leave a trace**; no silent degradation.
    """
    if not os.path.isdir(src_dir):
        return ""
    try:
        shutil.copytree(src_dir, dst_dir, dirs_exist_ok=True)
        return ""
    except Exception as e:  # noqa: BLE001
        return "sidecar not fully carried (%s: %s)" % (type(e).__name__, e)


def carry(*, old_config_dir: str, new_config_dir: str, cwd: str, session_id: str, env=None) -> dict:
    """Carry the transcript of `session_id` from the old account to the new one. -> `{"carried": bool, "why": str, "bytes": int, "dst": str}`.

    **Never raises** (see constraint 3 in the module header): the caller `apply_switch` only looks at `carried`; False means fall back to the old behavior.
    """
    why, dst = "", ""
    try:
        if not enabled(env):
            return {"carried": False, "why": "session carry is switched off (%s=0)" % ENABLED_ENV, "bytes": 0, "dst": ""}
        if not session_id:
            return {"carried": False, "why": "there is no session to carry", "bytes": 0, "dst": ""}
        if not cwd:
            # The call site did not tell us which cwd this session ran in -> cannot compute the projects subdirectory, so do not carry.
            return {"carried": False, "why": "call site gave no cwd, cannot compute the transcript directory", "bytes": 0, "dst": ""}
        if not (old_config_dir and new_config_dir):
            return {"carried": False, "why": "config directories incomplete, not carrying", "bytes": 0, "dst": ""}
        if os.path.normpath(old_config_dir) == os.path.normpath(new_config_dir):
            return {"carried": True, "why": "same config directory, nothing to carry", "bytes": 0, "dst": ""}

        src = find_source(old_config_dir, cwd, session_id)
        if not src:
            return {"carried": False, "why": "transcript for this session not found under the old account", "bytes": 0, "dst": ""}
        src_side = src[:-len(".jsonl")]

        size = tree_bytes(src) + tree_bytes(src_side)
        cap = max_bytes(env)
        if size > cap:
            return {"carried": False, "bytes": size, "dst": "",
                    "why": "transcript too large (%.1fMB > cap %.0fMB, tunable via %s)" % (size / 1048576.0, cap / 1048576.0, MAX_MB_ENV)}

        dst_dir = os.path.join(new_config_dir, "projects", dest_dir_name(cwd))
        dst = os.path.join(dst_dir, "%s.jsonl" % session_id)
        os.makedirs(dst_dir, exist_ok=True)

        # Note: sidecar first, jsonl placed atomically last (see "ordering is load-bearing" in constraint 2 of the module header).
        why = _copy_sidecar(src_side, os.path.join(dst_dir, session_id))
        tmp = "%s.carry-%d.tmp" % (dst, os.getpid())
        try:
            # Note: `copy2`, not `copyfile`: permissions must **move too**. Transcripts are written as `0600` (private);
            #   `copyfile` would create `0644` per umask = expose session content to other users on the machine (observed on a real machine).
            shutil.copy2(src, tmp)
            os.replace(tmp, dst)                 # rename within the same directory = atomic: either absent or complete
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)               # never leave a partial file in the new account's projects
                except OSError:
                    pass
        return {"carried": True, "bytes": size, "dst": dst,
                "why": ("carried %s" % _human(size)) + ("; " + why if why else "")}
    except Exception as e:  # noqa: BLE001 -- see constraint 3: if it cannot be carried it is not carried; never let the switch blow up with it
        return {"carried": False, "why": "carry failed (%s: %s)" % (type(e).__name__, e), "bytes": 0, "dst": dst}
