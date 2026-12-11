# -*- coding: utf-8 -*-
"""model_accounts.childenv -- the predicate for "parent-session leaked variables" to strip before starting a claude subprocess (the single copy).

Before extraction it lived in `lib/podspawn.py`; `tokenhealth` / `tokencli` need it but must not depend on the pod module, so it moved down here,
and `podspawn` now imports from here (`podspawn.STRIP_EXACT` / `STRIP_PREFIX` / `should_strip` are the same objects as here).
"""
from __future__ import annotations

import types

#: Names stripped exactly.
#: `CLAUDE_PID` (added 2026-11-01): the "parent claude's pid" that Claude Code injects into its own tool subprocesses.
#:   Inherited = tools started by a child claude first see **someone else's** pid (the child overwrites it afterwards, harmless); frozen into a pm2 daemon = a
#:   long-dead session pid stays attached to the daemon forever (observed on friday's local-llm-* processes).
STRIP_EXACT = ("CLAUDE_CONFIG_DIR", "CLAUDECODE", "AI_AGENT", "CLAUDE_EFFORT", "CLAUDE_PID")
#: Prefix strip (including bare `CLAUDE_CODE` itself).
STRIP_PREFIX = "CLAUDE_CODE"
#: Auth and marker keys injected by the third-tier API leg (`model_accounts.apileg`, added 2026-10-22): **injected fresh only by `apileg.overlay` in API mode**;
#: inherited ones are always stripped. Measured: in `claude -p`, `ANTHROPIC_API_KEY` overrides `CLAUDE_CODE_OAUTH_TOKEN` (friday, claude 2.1.306) --
#: not stripping = subprocesses keep paying per-use after the subscription recovers (API leg sticks); leaked marker keys = SessionEnd records subscription sessions as API spend.
#: Strip by **exact name** (the single source of the names is apileg); do not go back to the `HARNESS_CLAUDE_API_` prefix: the state-location override `HARNESS_CLAUDE_API_LEG_STATE`
#:    shares the prefix, and prefix stripping would remove it from subprocesses => subprocesses in sandboxes / tests write the real state file (caught by a live test on 2026-10-22).
from model_accounts.apileg import ENV_KEY as _API_KEY, MARK_KEYS as _API_MARKS  # noqa: E402 -- apileg imports only the stdlib at top level
#: Same for the agy leg's marker keys (`model_accounts.agyleg`, added 2026-11-30): injected fresh only by `apileg.overlay(prefer_agy=True)` / `agyleg.route`,
#: inherited ones are always stripped (not stripping = grandchildren keep being rerouted to agy after the subscription recovers; leaked `REAL_CLAUDE_ENV` = the shim falls back to someone else's claude).
from model_accounts.agyleg import MARK_KEYS as _AGY_MARKS  # noqa: E402 -- agyleg imports only the stdlib at top level
STRIP_API_EXACT = (_API_KEY,) + tuple(_API_MARKS) + tuple(_AGY_MARKS)


def should_strip(name: str) -> bool:
    """Is this env name a leaked variable to strip (pure function)."""
    return name in STRIP_EXACT or name.startswith(STRIP_PREFIX) or name in STRIP_API_EXACT


# ── env **injected fresh** into unattended (headless) child sessions (added 2026-11-14) ──────────────────────────────
# `CLAUDE_CODE_DISABLE_AGENT_PROGRESS_SUMMARIES=1` (recognized since Claude Code 2.1.318): turns off sub-agent progress summaries and the requests that write them.
# Summaries are for the interactive UI; nobody watches unattended sessions = pure quota cost. Decision: **set only at headless spawn sites**; the owner's own interactive sessions
# (pod-resume interactive takeover / `--fresh`, cc:mac / cc:rusty) are never touched -- sub-agent progress is used there.
#   - the value must be the literal `"1"` (2.1.325 binary: the settings / host-forwarding layer drops it on `c!=="1"`);
#   - the name starts with `CLAUDE_CODE` => inherited copies are stripped by `should_strip` => every headless helper injects it fresh **after stripping**
#     (`headless_overlay`); do not rely on inheriting it from the parent;
#   - which spawn sites are headless vs interactive: declared per site in `accounts.spawnsites.SUMMARIES` (locked by tests/test_agent_progress_summaries.py).
#   - to inject further keys uniformly into headless child sessions later (e.g. `CLAUDE_CODE_SUBAGENT_EFFORT`, once its level is decided) -> add them to
#     `HEADLESS_EXPORT`, and every helper picks them up automatically.
#   Live findings and how to test: spec `docs/design/claude-auth-token.md` §2.1.
AGENT_SUMMARIES_OFF_KEY = "CLAUDE_CODE_DISABLE_AGENT_PROGRESS_SUMMARIES"
#: All key/values injected fresh into headless child sessions (read-only view; do not copy the literal elsewhere in callers).
HEADLESS_EXPORT = types.MappingProxyType({AGENT_SUMMARIES_OFF_KEY: "1"})


def headless_overlay(env) -> dict:
    """Add `HEADLESS_EXPORT` to the env of an **unattended** child session (pure function, does not mutate its input, returns a new dict).
    Do not call it for the owner's interactive sessions (see the comment above)."""
    out = dict(env or {})
    out.update(HEADLESS_EXPORT)
    return out


def headless_sh() -> str:
    """Shell side: after `eval`, the current shell carries `HEADLESS_EXPORT` (for `hermes/scripts/pick_claude_account.sh`)."""
    import shlex  # noqa: PLC0415

    return "\n".join("export %s=%s" % (k, shlex.quote(v)) for k, v in HEADLESS_EXPORT.items())


# ── the pm2 side (2026-11-01) ─────────────────────────────────────────────────
# The pm2 CLI freezes the **caller's entire env** into the app (on first start / startOrReload / restart --update-env); running pm2 once from a Claude session
# (or a script it started) leaves `CLAUDECODE` / `CLAUDE_CODE_SESSION_ID` / `CLAUDE_CODE_MESSAGING_TOKEN` ... attached to the
# daemon forever (and written in plaintext into dump.pm2). Which names to strip **is exactly the table above** (do not start a separate one for pm2):
#   - Python-side env for pm2: `podstate.pm2.child_env` (`brainsync.fleet.pm2_child_env` delegates to it);
#   - shell-side `pm2/restart-fleet.sh`: starts with `eval "$(python3 -m model_accounts.childenv unset-sh)"`;
#   - `filter_env` of each app in `pm2/ecosystem.config.js`: `SESSION_FILTER_ENV` in JS, reconciled item by item with `PM2_FILTER_TOKENS` by
#     `tests/test_pm2_session_env.py` (node actually evaluates the ecosystem).
#: Names stripped **only at the pm2 boundary** (2026-11-01): the dispatch-session marker `HARNESS_AUTODEV_DISPATCH`
#:   (single source `autodevdispatch.paths.ENV_DISPATCH_ID`; the card scheduler uses the same key as its "no nesting" gate `cardorch.decide.ENV_DISPATCH_GUARD`).
#:   - **kept** for claude subprocesses (`should_strip` does not match it): child claudes / tools started inside a dispatch session that try to dispatch again are blocked by it;
#:   - **stripped** for pm2 daemons: a daemon is never a dispatch session. Starting / `--update-env`-restarting a daemon from a dispatch session = freezing the marker in
#:     => the card scheduler / expert-sweep etc. think they are "inside a dispatch session" and refuse to dispatch (friday's local-llm-* were found with same-family keys frozen in).
#:   Literal here, no import: this package may only depend on the stdlib + itself (`tests/test_agentkit_boundary.py`); the two-way reconciliation is locked in
#:     `tests/test_pm2_session_env.py`.
#: `HARNESS_PM2_DETACHED_COPY` (single source `pm2dupes.DETACHED_COPY_ENV`, reconciliation lock
#:   `tests/test_pm2_dupes.py::test_detached_copy_mark_is_stripped_at_the_pm2_boundary`): the marker on copies a pm2 app detaches itself;
#:   `pm2-dupes`' orphan leg does not claim copies carrying it. Frozen into a daemon = **every** instance of that app carries it => cannot tell which is the copy; kept for subprocesses (the copy's own).
PM2_ONLY_EXACT = ("HARNESS_AUTODEV_DISPATCH", "HARNESS_PM2_DETACHED_COPY")


def should_strip_pm2(name: str) -> bool:
    """Should this name be stripped from env handed to pm2 (pure function) = the session family (`should_strip`) ∪ names stripped only at the pm2 boundary (`PM2_ONLY_EXACT`)."""
    return should_strip(name) or name in PM2_ONLY_EXACT


#: Token list for pm2 `filter_env`. pm2 filters by **substring** (`key.includes(token)`), a superset of this table's prefix / exact semantics -- over-filters, never under-filters
#: (`HARNESS_AUTODEV_DISPATCH` also filters `HARNESS_AUTODEV_DISPATCH_DIR`, the override key for tests / relocation: it should not be frozen from the caller into daemons either).
PM2_FILTER_TOKENS = STRIP_EXACT + (STRIP_PREFIX,) + STRIP_API_EXACT + PM2_ONLY_EXACT


def session_keys(env) -> list:
    """Which keys in this env **must be stripped at the pm2 boundary** (session family + `PM2_ONLY_EXACT`) -- a sorted list of key names (pure function; names only, never values:
    they contain tokens). All consumers are at the pm2 boundary (`unset_sh` -> restart-fleet, `pm2envwash.drain_exit`); for claude subprocesses use `should_strip`."""
    try:
        return sorted(str(k) for k in (env or {}) if should_strip_pm2(str(k)))
    except TypeError:
        return []


def unset_sh(env) -> str:
    """Shell side: the line that `unset`s every session-family key in `env` (for `eval`); none -> `":"` (no-op)."""
    import shlex  # noqa: PLC0415

    keys = session_keys(env)
    return ("unset " + " ".join(shlex.quote(k) for k in keys)) if keys else ":"


if __name__ == "__main__":   # `python3 -m model_accounts.childenv unset-sh|headless-sh` (PYTHONPATH=<repo>/lib)
    import os as _os
    import sys as _sys

    if _sys.argv[1:] == ["headless-sh"]:
        print(headless_sh())
        _sys.exit(0)
    if _sys.argv[1:] != ["unset-sh"]:
        _sys.stderr.write("usage: python3 -m model_accounts.childenv unset-sh|headless-sh\n")
        _sys.exit(2)
    print(unset_sh(_os.environ))

