# -*- coding: utf-8 -*-
"""gatebypass -- rules for "is this git command **skipping / selectively disabling** deterministic checks" (pure
functions, no IO).

Ported from dev-harness `lib/gatebypass.py`. The problem (a real dev-harness incident, 2026-08-29): once `--no-verify`
was gated, it was replaced with "turn off just one of them" (`SKIP_X=1 git push`): everything else green, no literal
prohibition broken, and the requirement "the gates pass cleanly" was bypassed. Policy: commit / push gates must never
be skipped; when a gate fails, fix the failure yourself and then commit.

Four legs (this repo's semantics):
  (1) `--no-verify`: blocked on **any** git subcommand (commit / push / merge / am / rebase / ... -- in git it only
      ever means "skip hooks"); plus `git commit -n` (= --no-verify). Note: `git push -n` is `--dry-run`, not blocked.
  (2) env vars that disable checks (segment prefix / `export` in the same string), only on push / commit segments:
      closed table `GATE_ENVS` + shapes `SKIP` / `SKIP_*` / `*_SKIP` / `*_WARN_ONLY` / `NO_VERIFY`. A value that is not
      a literal (`$X`) -> treated strictly, blocked.
  (3) `git -c core.hooksPath=...` / `--config-env=core.hooksPath=...` (push / commit segments): points the hook
      directory elsewhere.
  (4) persistent config changes: `git config [--local|--global|...] core.hooksPath <not githooks>` /
      `--unset core.hooksPath` (any segment) -- this repo's hook directory is pinned to `githooks` (set by
      `devtools/setup-dev`); pointing it elsewhere disables every git gate at once. `git config --get core.hooksPath`
      (a read) is allowed.
Deliberately no env escape hatch: an "if all else fails, set X" left in a rule becomes everyone's default path.
Failure direction: unlexable -> not judged (allow); once a hit is found, block (the correct path is always available:
drop those words and let the gate run).
"""
from __future__ import annotations

import os
import re
import sys
from typing import Any, Dict, List

_LIB_DIR = os.path.dirname(os.path.realpath(__file__))
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

import gitscan as _GS  # noqa: E402
import shelllex as _SL  # noqa: E402

#: (2) env is only checked on these two subcommands -- they are the moment the gate runs or not.
GATED_VERBS = frozenset({"push", "commit"})
NEUTRAL_VALUES = frozenset({"", "0", "false", "no", "off"})
#: Closed table: key -> which check it disables (goes into the deny text). `falsy` = 0/false disables (HUSKY is
#: inverted).
GATE_ENVS: Dict[str, Dict[str, str]] = {
    "HUSKY": {"disabling": "falsy", "gate": "every git hook installed by husky"},
    "HUSKY_SKIP_HOOKS": {"disabling": "truthy", "gate": "every git hook installed by husky"},
    "PYTEST_ADDOPTS": {"disabling": "any", "gate": "pytest args of the pre-push full test run (pre-push strips it, but "
                                                   "writing it means trying to change the verdict)"},
    "PRE_COMMIT_ALLOW_NO_CONFIG": {"disabling": "truthy", "gate": "the pre-commit framework's config check"},
}
#: Shapes: `SKIP` / `SKIP_X` / `X_SKIP` / `X_WARN_ONLY` / `NO_VERIFY` -- the name itself says "disable a check".
_SKIP_SHAPE = re.compile(r"^(?:SKIP(?:_[A-Z0-9_]+)?|[A-Z0-9_]+_SKIP|[A-Z0-9_]+_WARN_ONLY|NO_VERIFY|[A-Z0-9_]+_NO_VERIFY)$")
HOOKS_PATH_KEY = "core.hookspath"
#: The only correct hook directory for this repo (what `devtools/setup-dev` sets).
EXPECTED_HOOKS_PATH = "githooks"
_NONLITERAL = ("$", "`")


def env_disables_a_gate(name: str, value: str):
    """Does `NAME=value` disable a check -> True / False / None (value undecidable; consumers treat it strictly)."""
    name = (name or "").strip()
    spec = GATE_ENVS.get(name)
    if spec is None and not _SKIP_SHAPE.match(name):
        return False
    v = (value or "").strip().strip("'\"")
    if any(ch in v for ch in _NONLITERAL):
        return None
    low = v.lower()
    mode = spec["disabling"] if spec else "truthy"
    if mode == "any":
        return bool(v)
    if mode == "falsy":
        return low in NEUTRAL_VALUES
    return low not in NEUTRAL_VALUES


def gate_name(name: str) -> str:
    spec = GATE_ENVS.get(name)
    return spec["gate"] if spec else "the check its name says to skip / downgrade"


def _no_verify_hit(verb: str, args: List[str]):
    """The "skip verification" flag among args -> that literal or None. Note: `-n` only means that for commit (push's
    -n is dry-run)."""
    for a in args:
        if a == "--no-verify":
            return a
        if verb == "commit" and a.startswith("-") and not a.startswith("--") and len(a) > 1:
            for ch in a[1:]:                  # walk a short-option cluster the way git does: a value-taking option eats the rest
                if ch == "n":
                    return a                  # `-n` / `-an`
                if ch in "mFCctSu":
                    break                     # `-mfix-n...`: the rest is -m's value, not options
    return None


def _hooks_path_hit(seg) -> bool:
    """`git -c core.hooksPath=<x> ...` / `--config-env=core.hooksPath=<VAR>`. Only the assignment form counts (reading
    config is not blocked)."""
    toks = list(seg or [])
    for i, t in enumerate(toks):
        if t in ("-c", "--config-env") and i + 1 < len(toks):
            nxt = toks[i + 1]
            if "=" in nxt and nxt.split("=", 1)[0].strip().lower() == HOOKS_PATH_KEY:
                return True
        if t.startswith("--config-env=") and t[len("--config-env="):].split("=", 1)[0].lower() == HOOKS_PATH_KEY:
            return True
    return False


#: Read-only `git config` actions (present = not a write).
_CONFIG_READ_OPTS = frozenset({"--get", "--get-all", "--get-regexp", "--list", "-l", "--show-origin",
                               "--show-scope", "--get-urlmatch", "get", "list"})
#: `git config` options that take a value (the value is not the key).
_CONFIG_VALUE_OPTS = frozenset({"--file", "-f", "--blob", "--type", "--default", "--comment"})


def config_hooks_path_write(args: List[str]):
    """Do the `git config ...` args **write** core.hooksPath to something other than `githooks` / unset it ->
    description or None."""
    if any(a in _CONFIG_READ_OPTS for a in args):
        return None
    unset = any(a in ("--unset", "--unset-all", "unset") for a in args)
    pos, i = [], 0
    while i < len(args):
        a = args[i]
        if a in _CONFIG_VALUE_OPTS:
            i += 2
            continue
        if a.startswith("-") or a in ("set", "unset"):
            i += 1
            continue
        pos.append(a)
        i += 1
    if not pos or pos[0].lower() != HOOKS_PATH_KEY:
        return None
    if unset:
        return "--unset core.hooksPath"
    if len(pos) < 2:
        return None                           # `git config core.hooksPath` = read
    val = pos[1]
    if val.rstrip("/") == EXPECTED_HOOKS_PATH:
        return None
    return "core.hooksPath=%s" % val


def _layer_hits(cmd: str, layer: int) -> List[Dict[str, Any]]:
    stream = _SL.segment_stream(_GS.hoist_substitutions(cmd))
    if stream is None:
        stream = _SL.segment_stream(cmd)
    if stream is None:
        return []
    segs = [seg for kind, seg in stream if kind == "seg"]
    calls = []
    for seg in segs:
        sub, args, pairs = _GS.seg_git_call(seg)
        if sub is not None:
            calls.append((seg, sub, args, pairs))
    if not calls:
        return []
    chain = None
    hits: List[Dict[str, Any]] = []
    for seg, verb, args, pairs in calls:
        nv = _no_verify_hit(verb, args)
        if nv:
            hits.append({"kind": "no_verify", "verb": verb, "layer": layer, "flag": nv,
                         "gate": "every git hook of this repo (pre-commit / commit-msg / pre-push)"})
        if verb == "config":
            what = config_hooks_path_write(args)
            if what:
                hits.append({"kind": "hooks_path_config", "verb": verb, "layer": layer, "what": what,
                             "gate": "every git hook of this repo (the hook directory must be `githooks`)"})
            continue
        if verb not in GATED_VERBS:
            continue
        if chain is None:
            chain = _GS.chain_assigns(cmd)
        seen = set()
        for name, value in list(pairs) + chain:
            verdict = env_disables_a_gate(name, value)
            if verdict is False or name in seen:
                continue
            seen.add(name)
            hits.append({"kind": "env", "verb": verb, "layer": layer, "name": name, "value": value,
                         "certain": bool(verdict), "gate": gate_name(name)})
        if _hooks_path_hit(_SL.strip_prefix(seg)):
            hits.append({"kind": "hooks_path", "verb": verb, "layer": layer,
                         "gate": "every git hook of this repo"})
    return hits


def bypass_hits(cmd: Any) -> List[Dict[str, Any]]:
    """Command string -> list of hits (empty = no bypass found). Checked layer by layer (the command inside
    `bash -c '...'` / `ssh host '...'` counts too)."""
    if not isinstance(cmd, str) or not cmd.strip():
        return []
    out: List[Dict[str, Any]] = []
    try:
        layers = _GS.command_layers(cmd)
    except Exception:  # noqa: BLE001
        layers = [cmd]
    for i, layer in enumerate(layers or [cmd]):
        try:
            out.extend(_layer_hits(layer, i))
        except Exception:  # noqa: BLE001
            continue
    return out


def describe(hits: List[Dict[str, Any]]) -> str:
    lines = []
    for h in hits:
        if h["kind"] == "env":
            v = "" if h.get("value") in (None, "") else "=%s" % h["value"]
            certain = "" if h.get("certain") else " (value not statically known -- but the only reason this env exists is to disable it)"
            lines.append("  - `%s%s` -> disables **%s**%s" % (h["name"], v, h["gate"], certain))
        elif h["kind"] == "no_verify":
            lines.append("  - `%s` (git %s) -> skips **%s**" % (h["flag"], h["verb"], h["gate"]))
        elif h["kind"] == "hooks_path_config":
            lines.append("  - `git config %s` -> disables **%s**" % (h["what"], h["gate"]))
        else:
            lines.append("  - `git -c core.hooksPath=...` (git %s) -> disables **%s**" % (h["verb"], h["gate"]))
    return "\n".join(lines)


DENY_HEAD = ("⛔ This command commits / pushes after **skipping / selectively disabling** deterministic checks -- not "
             "allowed in this repo (hard rule: no --no-verify, ever).")
DENY_REMEDY = """
## The only way forward: run the gate to completion; if it is red, fix it
  - pre-push red = a test in the full suite is red: reproduce locally with `.venv/bin/python -m pytest -q -n 4`, fix
    until green, then push. A red you did not cause is still yours to fix (the gate stops everyone).
  - commit-msg red = docs-sync: update the design doc (docs/), or if truly not needed add the trailer
    `Docs-Sync: n/a — <real reason>`.
  - the hook itself is broken (no .venv / missing dependency) -> `devtools/setup-dev`.
⛔ Do not retry with a different spelling: `--no-verify` / `-n` / `SKIP_*=1` / `HUSKY=0` / `-c core.hooksPath=` /
   `git config core.hooksPath ...` are all the same thing, and this gate recognizes them all. Design doc:
   docs/design/dev-gates.md.
"""
