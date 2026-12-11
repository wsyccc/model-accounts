# -*- coding: utf-8 -*-
"""Regression locks for **not losing session context** when switching accounts (design direction set 2026-08-12).

## What it fixes
`accounts.failover.apply_switch` used to **always clear `session_id`** on a switch, because "sessions are stored per config directory;
`--resume` cannot cross directories". The question was "can we save the session first, like Raycast, and pick it up after switching?", and a
controlled experiment on rusty showed: **copy the transcript JSONL into the same-named projects directory of the new config dir and `--resume` picks it up fully**
(not copied -> `No conversation found with session ID`; copied -> it recalls a passphrase said only in a **different** config dir).
=> that reason **only holds if no files are moved**. Now `apply_switch(cwd=...)` first carries the transcript and keeps the sid if that succeeds.

## Load-bearing invariants locked by this file (each maps to a real way it breaks)
1. **The destination directory name must use realpath.** On mac `/tmp` is a symlink to `/private/tmp`, on rusty `~/code` is a symlink to
   `~/Work/acme/code` -- the first experiment computed from the symlinked path and could not find the directory.
   Wrong name = the new account's `--resume` cannot find it = **the whole feature silently does nothing** (while the log still says "carried").
2. **The sidecar directory `<sid>/` moves too** (measured to hold `tool-results/*.txt` = large tool outputs offloaded from the body,
   and `subagents/agent-*.jsonl`). Leaving it behind = things the body references go missing.
3. **A failed carry must never break the switch**: any failure -> fall back to the previous behavior (clear sid + `dropped_session=True`),
   **the switch itself still succeeds**. Switching matters more than keeping context (losing it only means rereading TASK.md; failing to switch stalls the whole pod).
4. **Every watcher call site must pass `cwd` down**: a leg that forgets silently falls back to "switching drops context".

Note: never touches real accounts or pods: fake HOME + temp cwd + temp config dir; not a single byte is written into a real `~/.claude*`.
"""
from __future__ import annotations

import ast
import os
import sys

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(_REPO, "src"),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from model_accounts import carryover as C  # noqa: E402
from model_accounts import failover as F  # noqa: E402

_SID = "d4b827a7-f205-49f0-ac75-9de1fd2945e8"
_RL = "Claude usage limit reached. Your limit will reset at 5:02am (UTC)."


def _mk_session(config_dir, cwd, sid=_SID, *, body="{\"type\":\"user\"}\n", sidecar=True):
    """Create a session transcript (+ sidecar) in `config_dir` using the **realpath encoding**; return the jsonl path."""
    d = os.path.join(config_dir, "projects", C.project_dir_name(os.path.realpath(cwd)))
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, sid + ".jsonl")
    with open(p, "w", encoding="utf-8") as f:
        f.write(body)
    if sidecar:
        os.makedirs(os.path.join(d, sid, "tool-results"), exist_ok=True)
        with open(os.path.join(d, sid, "tool-results", "big.txt"), "w", encoding="utf-8") as f:
            f.write("BIG-TOOL-OUTPUT")
    return p


def _symlinked_cwd(tmp_path):
    """-> `(symlinked spelling, real path)`, **guaranteed different** -- built specifically to exercise the realpath pitfall."""
    real = tmp_path / "real" / "p9"
    real.mkdir(parents=True)
    link = tmp_path / "link"
    os.symlink(str(tmp_path / "real"), str(link))
    via_link = str(link / "p9")
    assert via_link != os.path.realpath(via_link), "precondition of this case: the two spellings must differ"
    return via_link, os.path.realpath(via_link)


# ── (1) pure rules ──────────────────────────────────────────────────────────
def test_dest_dir_is_the_realpath_encoding(tmp_path):
    """Load-bearing (targets the pitfall hit in the first experiment): the **write destination** uses only the realpath encoding.

    Mutation verified: removing `_realpath(...)` from `dest_dir_name` -> this case goes red.
    """
    via_link, real = _symlinked_cwd(tmp_path)
    assert C.dest_dir_name(via_link) == C.project_dir_name(real)
    assert C.dest_dir_name(via_link) != C.project_dir_name(via_link), \
        "a directory name computed from the symlinked spelling does not exist on disk -- the new account's --resume cannot find it"


def test_source_is_looked_up_under_both_writings(tmp_path):
    """**Finding the source** must try both spellings: some machines still have old dirs/symlinks created under the symlinked name (rusty was measured to have two)."""
    via_link, real = _symlinked_cwd(tmp_path)
    names = C.cwd_dir_names(via_link)
    assert C.project_dir_name(real) in names and C.project_dir_name(via_link) in names
    assert names[0] == C.project_dir_name(real), "realpath first (that is where claude writes now)"

    cfg = tmp_path / "cfg"
    # transcript only in the **symlinked-spelling** directory -> must still be found
    d = cfg / "projects" / C.project_dir_name(via_link)
    d.mkdir(parents=True)
    (d / (_SID + ".jsonl")).write_text("x", encoding="utf-8")
    assert C.find_source(str(cfg), via_link, _SID) == str(d / (_SID + ".jsonl"))


@pytest.mark.parametrize("val", ["", "0", "-3", "abc", None])
def test_max_bytes_never_degrades_to_zero(val):
    """Note: a malformed size cap -> back to the default. **Must never become 0** (that would mean "never carry" = the feature silently switched off)."""
    env = {} if val is None else {C.MAX_MB_ENV: val}
    assert C.max_bytes(env) == C.DEFAULT_MAX_MB * 1024 * 1024


# ── (2) the carry itself ────────────────────────────────────────────────────
def test_carry_moves_transcript_and_sidecar_into_the_realpath_dir(tmp_path):
    """Load-bearing: body + sidecar land under the new account's **realpath-encoded** directory, byte-for-byte identical."""
    old, new = str(tmp_path / "old"), str(tmp_path / "new")
    via_link, real = _symlinked_cwd(tmp_path)
    _mk_session(old, via_link, body="LINE-1\n")

    r = C.carry(old_config_dir=old, new_config_dir=new, cwd=via_link, session_id=_SID)
    assert r["carried"] is True, r

    want = os.path.join(new, "projects", C.project_dir_name(real), _SID + ".jsonl")
    assert r["dst"] == want and os.path.isfile(want)
    assert open(want, encoding="utf-8").read() == "LINE-1\n"
    side = os.path.join(new, "projects", C.project_dir_name(real), _SID, "tool-results", "big.txt")
    assert os.path.isfile(side), "the sidecar (tool-results/subagents) must move too; leaving it behind loses things the body references"
    assert open(side, encoding="utf-8").read() == "BIG-TOOL-OUTPUT"


def test_carried_transcript_keeps_its_private_permissions(tmp_path):
    """Note: the transcript is a private `0600` file; after carrying it must **not** become `0644` (that would expose session content to other users on the machine).

    Observed on a real machine on 2026-08-12: `shutil.copyfile` created `-rw-r--r--` per umask, unlike the source's `-rw-------`.
    Mutation verified: changing `copy2` back to `copyfile` -> this case goes red.
    """
    old, new = str(tmp_path / "old"), str(tmp_path / "new")
    cwd = str(tmp_path / "pod")
    os.makedirs(cwd)
    src = _mk_session(old, cwd)
    os.chmod(src, 0o600)

    r = C.carry(old_config_dir=old, new_config_dir=new, cwd=cwd, session_id=_SID)
    assert r["carried"] is True
    assert oct(os.stat(r["dst"]).st_mode & 0o777) == oct(0o600), \
        "permissions of the carried transcript were loosened: %s" % oct(os.stat(r["dst"]).st_mode & 0o777)


def test_small_transcripts_are_not_reported_as_zero(tmp_path):
    """Note: a 28KB session logged as `carried 0.0MB` reads as "nothing was carried" (that is exactly what the first real run looked like)."""
    old, new = str(tmp_path / "old"), str(tmp_path / "new")
    cwd = str(tmp_path / "pod")
    os.makedirs(cwd)
    _mk_session(old, cwd, body="x" * 28000, sidecar=False)
    r = C.carry(old_config_dir=old, new_config_dir=new, cwd=cwd, session_id=_SID)
    assert r["carried"] is True and "KB" in r["why"] and "0.0MB" not in r["why"], r


def test_missing_source_is_not_carried(tmp_path):
    r = C.carry(old_config_dir=str(tmp_path / "old"), new_config_dir=str(tmp_path / "new"),
                cwd=str(tmp_path), session_id=_SID)
    assert r["carried"] is False and "not found" in r["why"]


def test_no_cwd_means_no_carry(tmp_path):
    """Call site gave no cwd (the one-shot process half) -> cannot compute the directory name, so honestly do not carry."""
    r = C.carry(old_config_dir=str(tmp_path / "old"), new_config_dir=str(tmp_path / "new"),
                cwd="", session_id=_SID)
    assert r["carried"] is False and "cwd" in r["why"]


def test_copy_failure_reports_failure_and_leaves_no_half_file(tmp_path, monkeypatch):
    """Load-bearing: the copy blows up -> `carried=False`, and **no partial file is ever left in the new account's projects**
    (leaving one = the new account resumes a truncated transcript, much worse than losing context)."""
    old, new = str(tmp_path / "old"), str(tmp_path / "new")
    cwd = str(tmp_path / "pod")
    os.makedirs(cwd)
    _mk_session(old, cwd)

    import shutil as _sh

    def _boom(src, dst, *a, **k):
        with open(dst, "w", encoding="utf-8") as f:      # write a partial file first, then blow up (worst timing)
            f.write("HALF")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(_sh, "copyfile", _boom)
    r = C.carry(old_config_dir=old, new_config_dir=new, cwd=cwd, session_id=_SID)
    assert r["carried"] is False and "carry failed" in r["why"]
    dst_dir = os.path.join(new, "projects", C.project_dir_name(os.path.realpath(cwd)))
    leftovers = [f for f in os.listdir(dst_dir) if f.endswith(".jsonl") or ".tmp" in f]
    assert leftovers == [], "partial jsonl / tmp file left in the new account's directory: %r" % (leftovers,)


def test_oversize_transcript_is_refused_and_the_cap_really_bites(tmp_path):
    """Note: the size safety valve **really has teeth**: over the cap -> not carried (fall back to dropping the session), and the reason says how to tune the cap.

    Measured (2026-08-12, read-only ls): rusty pod transcript jsonl p50≈3.1MB / p90≈8.6MB, jsonl+sidecar
    worst≈78MB, so the default 256MB does **not** trigger on the real distribution -- it only guards against pathological growth.
    """
    old = str(tmp_path / "old")
    cwd = str(tmp_path / "pod")
    os.makedirs(cwd)
    _mk_session(old, cwd, body="x" * (2 * 1024 * 1024), sidecar=False)   # 2MB

    r = C.carry(old_config_dir=old, new_config_dir=str(tmp_path / "new1"), cwd=cwd,
                session_id=_SID, env={C.MAX_MB_ENV: "1"})
    assert r["carried"] is False and "too large" in r["why"] and C.MAX_MB_ENV in r["why"], r
    assert not os.path.exists(os.path.join(str(tmp_path / "new1"), "projects")), \
        "a refused carry must not write a single byte"

    # same transcript, carried normally under the default cap (256MB) -- proves the red above came from the **cap**, not something else.
    r2 = C.carry(old_config_dir=old, new_config_dir=str(tmp_path / "new2"), cwd=cwd,
                 session_id=_SID, env={})
    assert r2["carried"] is True and r2["bytes"] > 2 * 1024 * 1024 - 10, r2

    # malformed cap (empty/0/negative/garbage) -> back to the default; **never** degrade to "never carry" (that silently switches the feature off).
    r3 = C.carry(old_config_dir=old, new_config_dir=str(tmp_path / "new3"), cwd=cwd,
                 session_id=_SID, env={C.MAX_MB_ENV: "abc"})
    assert r3["carried"] is True, "a malformed cap must not switch the feature off (that is a silent failure)"


def test_switch_off_is_distinguishable_from_a_failure(tmp_path):
    """Note: switched off (`ACCOUNT_SESSION_CARRYOVER=0`) must be distinguishable from "could not carry" -- merging them into one message is again
    "broken looks the same as fine" (same lesson as `_OFF_NOTE` vs `_UNKNOWN_NOTE`)."""
    old, new = str(tmp_path / "old"), str(tmp_path / "new")
    cwd = str(tmp_path / "pod")
    os.makedirs(cwd)
    _mk_session(old, cwd)
    r = C.carry(old_config_dir=old, new_config_dir=new, cwd=cwd, session_id=_SID,
                env={C.ENABLED_ENV: "0"})
    assert r["carried"] is False and "switched off" in r["why"] and "failed" not in r["why"]


def test_sidecar_failure_is_degraded_not_fatal(tmp_path, monkeypatch):
    """A sidecar that cannot be carried != a session that cannot be carried: if the body can resume it counts as carried, but it **must leave a trace** (no silent degradation)."""
    old, new = str(tmp_path / "old"), str(tmp_path / "new")
    cwd = str(tmp_path / "pod")
    os.makedirs(cwd)
    _mk_session(old, cwd)
    import shutil as _sh
    monkeypatch.setattr(_sh, "copytree", lambda *a, **k: (_ for _ in ()).throw(OSError("nope")))
    r = C.carry(old_config_dir=old, new_config_dir=new, cwd=cwd, session_id=_SID)
    assert r["carried"] is True and "sidecar" in r["why"]


# ── (3) apply_switch: keep the sid on success, fall back to the old behavior otherwise ──
def _home_with_two_accounts(tmp_path):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude_all").mkdir(parents=True)
    return str(home)


def test_apply_switch_keeps_the_session_id_when_the_transcript_moves(tmp_path):
    """Load-bearing (the core of this change): carried -> **keep session_id**, `dropped_session=False`.

    Mutation verified: remove the carry block from `apply_switch` (or make it always `carried=False`) -> this case goes red.
    """
    home = _home_with_two_accounts(tmp_path)
    cwd = str(tmp_path / "pod")
    os.makedirs(cwd)
    _mk_session(os.path.join(home, ".claude"), cwd)

    st = {"account": "claude", "config_dir": os.path.join(home, ".claude"), "session_id": _SID}
    d = F.apply_switch(st, "claude_all", home=home, cwd=cwd)

    assert st["session_id"] == _SID, "carried but the sid was cleared = wasted carry"
    assert d["carried_session"] is True and d["dropped_session"] is False
    assert st["account"] == "claude_all" and st["config_dir"] == os.path.join(home, ".claude_all")
    assert os.path.isfile(os.path.join(home, ".claude_all", "projects",
                                       C.project_dir_name(os.path.realpath(cwd)), _SID + ".jsonl"))


def test_apply_switch_falls_back_to_todays_behaviour_when_the_move_fails(tmp_path):
    """Load-bearing: could not carry -> clear sid + `dropped_session=True`, while **the switch itself still succeeds**.

    Mutation verified: making "keep session_id even on failure" -> this case goes red.
    """
    home = _home_with_two_accounts(tmp_path)
    cwd = str(tmp_path / "pod")
    os.makedirs(cwd)                                     # deliberately **no** transcript = cannot carry

    st = {"account": "claude", "config_dir": os.path.join(home, ".claude"), "session_id": _SID}
    d = F.apply_switch(st, "claude_all", home=home, cwd=cwd)

    assert st["session_id"] == "" and d["dropped_session"] is True and d["carried_session"] is False
    assert st["account"] == "claude_all", "switching matters more than context: it must switch even when the carry fails"
    assert st["config_dir"] == os.path.join(home, ".claude_all")
    assert st["account_tried"], "the anti-ping-pong bookkeeping must not be lost on this leg"


def test_a_broken_carryover_module_cannot_break_the_switch(tmp_path, monkeypatch):
    """Note: the whole carry blows up (broken import / implementation raises) -> the switch still succeeds, it just goes back to "drop the session"."""
    home = _home_with_two_accounts(tmp_path)
    cwd = str(tmp_path / "pod")
    os.makedirs(cwd)
    _mk_session(os.path.join(home, ".claude"), cwd)
    monkeypatch.setattr(C, "carry", lambda **kw: (_ for _ in ()).throw(RuntimeError("boom")))

    st = {"account": "claude", "config_dir": os.path.join(home, ".claude"), "session_id": _SID}
    d = F.apply_switch(st, "claude_all", home=home, cwd=cwd)
    assert st["account"] == "claude_all" and st["session_id"] == ""
    assert d["dropped_session"] is True and "RuntimeError" in d["carry_why"]


def test_apply_switch_without_cwd_is_exactly_the_old_behaviour(tmp_path):
    """No cwd given (the one-shot process half) -> the old behavior verbatim: clear the sid."""
    home = _home_with_two_accounts(tmp_path)
    st = {"account": "claude", "config_dir": os.path.join(home, ".claude"), "session_id": _SID}
    d = F.apply_switch(st, "claude_all", home=home)
    assert st["session_id"] == "" and d["dropped_session"] is True and d["carried_session"] is False


# ── (4) wiring: every watcher call site must pass cwd down ──────────────────
def _calls_to(path, func):
    """AST-collects every `func(...)` call (**not grep**: same-named text in comments/strings cannot make it pass)."""
    tree = ast.parse(open(path, encoding="utf-8").read())
    out = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)
        if name == func:
            out.append(node)
    return out


