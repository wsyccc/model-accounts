#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PreToolUse(Bash) combined gate: each command goes through five checks in turn; any hit -> exit 2 (all messages
listed).

  (1) skipping / selectively disabling checks (`--no-verify` / `git commit -n` / `SKIP_*=1` / `HUSKY=0` /
      `-c core.hooksPath=` / `git config core.hooksPath ...`)                 rules: devtools/lib/gatebypass.py
  (2) pipeline swallowing the exit code (git push|commit / pytest / pre-push piped into `| tail` ...)
                                                                              rules: devtools/lib/pipeverdict.py
  (3) killing by process name / cmdline substring (`pkill -f` / `killall` / `pgrep` in a loop condition)
                                                                              rules: devtools/lib/procident.py
  (4) backticks inside long double-quoted prose get eaten by the shell        rules: devtools/lib/shellprose.py
  (5) docs-sync: a `git commit` hitting behavior-surface signals without a design doc / valid trailer
                                                                              rules: devtools/lib/docssync.py
      (only commits into **this repo**; target / file set undecidable -> not judged, `githooks/commit-msg` backs it up)
Contract: stdin JSON {tool_name, tool_input:{command}, cwd}. Allow = exit 0; block = exit 2 + stderr.
Failure direction: **infrastructure fails open** (unreadable payload / a check fails to import or raises -> that check
allows + stderr trace, the others still run); **judgments fail closed** (a hit blocks; the correct path is in the
message and always runnable). Design doc: docs/design/dev-gates.md.
"""
import json
import os
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
_LIB = os.path.join(_REPO, "devtools", "lib")


def _trace(msg: str) -> None:
    sys.stderr.write("[bash-gate] %s\n" % msg)


def _gate_bypass(cmd: str, cwd: str):
    import gatebypass as G  # noqa: PLC0415
    hits = G.bypass_hits(cmd)
    return G.DENY_HEAD + "\n" + G.describe(hits) + "\n" + G.DENY_REMEDY if hits else ""


def _pipe_verdict(cmd: str, cwd: str):
    if "|" not in cmd:
        return ""
    import pipeverdict as P  # noqa: PLC0415
    hits = P.swallowed_rc(cmd)
    return P.DENY_HEAD + "\n" + P.describe(hits) + "\n" + P.DENY_REMEDY if hits else ""


def _process_identity(cmd: str, cwd: str):
    if not any(w in cmd for w in ("pkill", "killall", "pgrep")):
        return ""
    import procident as P  # noqa: PLC0415
    hits = P.bare_kill_by_substring(cmd)
    return P.DENY_HEAD + "\n" + P.describe(hits) + "\n" + P.DENY_REMEDY if hits else ""


def _safe_prose(cmd: str, cwd: str):
    if "`" not in cmd:
        return ""
    import shellprose as S  # noqa: PLC0415
    hits = S.suspicious_backticks(cmd)
    return S.explain(hits, S.prose_sinks_invoked(cmd)) if hits else ""


def _same_repo(path: str, repo: str) -> bool:
    import commitview as CV  # noqa: PLC0415
    a = CV.git(path, ["rev-parse", "--path-format=absolute", "--git-common-dir"], keep_index_env=False)
    b = CV.git(repo, ["rev-parse", "--path-format=absolute", "--git-common-dir"], keep_index_env=False)
    return bool(a and b) and os.path.realpath(a.strip()) == os.path.realpath(b.strip())


def _docs_sync(cmd: str, cwd: str):
    if "commit" not in cmd or "git" not in cmd:
        return ""
    import commitview as CV  # noqa: PLC0415
    import docssync as DS  # noqa: PLC0415
    plans = CV.plan_commits(cmd, cwd or _REPO)
    out = []
    for plan in plans or []:
        if plan["dir"] is None or not os.path.isdir(plan["dir"]) or not _same_repo(plan["dir"], _REPO):
            continue
        repo = CV.toplevel(plan["dir"])
        if not repo:
            continue
        view = CV.predict_view(plan, repo)
        if view is None:
            _trace("docs-sync: file set of this commit is undecidable -> not judged (githooks/commit-msg backs it up)")
            continue
        v = DS.decide(view["files"], view["added"], view["old"], view["message"], extra_signals=view["extra"])
        if v["blocked"]:
            out.append(DS.deny_text(v, message_seen=view["message_seen"]))
    return "\n".join(out)


CHECKS = (("gate-bypass", _gate_bypass), ("pipe-verdict", _pipe_verdict),
          ("process-identity", _process_identity), ("safe-prose", _safe_prose), ("docs-sync", _docs_sync))


def main() -> int:
    try:
        data = json.loads(sys.stdin.read(4_000_000) or "{}")
    except Exception as e:  # noqa: BLE001
        _trace("unreadable payload (%s) -> allow" % e)
        return 0
    if not isinstance(data, dict) or data.get("tool_name") != "Bash":
        return 0
    cmd = (data.get("tool_input") or {}).get("command") or ""
    if not isinstance(cmd, str) or not cmd.strip():
        return 0
    cwd = str(data.get("cwd") or "")
    if _LIB not in sys.path:
        sys.path.insert(0, _LIB)
    denials = []
    for name, fn in CHECKS:
        try:
            msg = fn(cmd, cwd)
        except Exception as e:  # noqa: BLE001 -- a broken check only disables itself
            _trace("%s rule error (%s: %s) -> this check allows" % (name, type(e).__name__, e))
            continue
        if msg:
            denials.append("[%s]\n%s" % (name, msg.rstrip("\n")))
    if not denials:
        return 0
    sys.stderr.write("\n\n".join(denials) + "\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
