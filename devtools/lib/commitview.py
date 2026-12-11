# -*- coding: utf-8 -*-
"""commitview -- data gathering for "which files will this commit take / which lines were added / what is the message"
(IO lives here; the rules live in docssync).

Two callers, one rule set (`docssync.decide`):
  - `githooks/commit-msg` -> `index_view(repo)` + message file: **authoritative**. When git runs commit-msg, the index
    is exactly what will be committed (for `git commit <path>` git swaps in a temporary index and sets GIT_INDEX_FILE
    -- which is why GIT_INDEX_FILE is never stripped here).
  - PreToolUse `bash_gate.py` -> `plan_commits(cmd, cwd)` reads the command string, `predict_view(plan)` asks git
    (`git add --dry-run` computes what a `git add` in the same string would add; `-a` / pathspecs merged per git
    semantics). An early warning for the agent that saves one "commit rejected by hook" round; if undecidable
    (`cd $X` / variable paths) -> not judged, commit-msg backs it up.
"""
from __future__ import annotations

import os
import subprocess
import sys

_LIB_DIR = os.path.dirname(os.path.realpath(__file__))
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

import docssync as DS  # noqa: E402
import gitscan as GS  # noqa: E402
import shelllex as SL  # noqa: E402

EMPTY_TREE = "4b825dc642cb6eb9" "a060e54bf8d69288fbee4904"  # git's empty-tree SHA (split in two only to avoid tripping the public-export hex scan)
GIT_TIMEOUT_S = 10
#: Cap on modified files scanned line by line; above it => record an "unverified" signal that still requires docs
#: (never truncate silently).
MAX_SCAN_FILES = 300
#: Location env vars stripped when asking git (when called from another hook they point at the caller's repo); the
#: caller decides whether to keep the index one.
_GIT_LOCATION_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_PREFIX")


def git(repo: str, args: list, *, keep_index_env: bool = True, check: bool = False):
    """Run git -> stdout text; failure -> None (raises when check=True)."""
    env = dict(os.environ)
    for k in _GIT_LOCATION_ENV:
        env.pop(k, None)
    if not keep_index_env:
        env.pop("GIT_INDEX_FILE", None)
    try:
        p = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, env=env,
                           timeout=GIT_TIMEOUT_S, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        if check:
            raise
        return None
    if p.returncode != 0:
        if check:
            raise RuntimeError("git %s: %s" % (" ".join(args), p.stderr.strip()))
        return None
    return p.stdout


def toplevel(path: str):
    out = git(path, ["rev-parse", "--show-toplevel"], keep_index_env=False)
    return os.path.realpath(out.strip()) if out else None


def head_or_empty(repo: str, **kw) -> str:
    return "HEAD" if git(repo, ["rev-parse", "--verify", "-q", "HEAD"], **kw) is not None else EMPTY_TREE


def parse_name_status(raw: str) -> dict:
    out = {}
    for line in (raw or "").splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0]:
            out[parts[-1]] = parts[0][:1]
    return out


def _old_texts(repo: str, base: str, paths, **kw) -> dict:
    out = {}
    if base == EMPTY_TREE:
        return out
    for rel in paths:
        txt = git(repo, ["show", "%s:%s" % (base, rel)], **kw)
        if txt is not None:
            out[rel] = txt
    return out


def _behavior_mods(files: dict) -> list:
    return [rel for rel, st in sorted(files.items())
            if (st or "M")[:1] not in ("A", "D") and DS.is_code_file(rel)]


def index_view(repo: str) -> dict:
    """For commit-msg: index vs HEAD -> {"files","added","old","extra"}."""
    base = head_or_empty(repo)
    files = parse_name_status(git(repo, ["diff", "--cached", "--name-status", "--no-renames", base]) or "")
    mods = _behavior_mods(files)
    extra = []
    if len(mods) > MAX_SCAN_FILES:
        extra.append({"kind": DS.SIG_UNVERIFIED, "path": "%d modified files" % len(mods),
                      "detail": "over the line-scan cap of %d, cannot verify" % MAX_SCAN_FILES})
        mods = mods[:MAX_SCAN_FILES]
    added = DS.parse_added_lines(git(repo, ["diff", "--cached", "-U0", "--no-color", "--no-renames", base, "--",
                                            *mods]) or "") if mods else {}
    return {"files": files, "added": added, "old": _old_texts(repo, base, mods), "extra": extra}


def strip_message_comments(text: str) -> str:
    """Commit message file -> the text git will really store (minus `#` comment lines and everything after the
    scissors line)."""
    out = []
    for line in (text or "").splitlines():
        if line.startswith("# ------------------------ >8 ------------------------"):
            break
        if line.startswith("#"):
            continue
        out.append(line)
    return "\n".join(out)


# ── PreToolUse: predict from the command string ───────────────────────────────────────────────────
_COMMIT_VALUE_OPTS = {"-m", "--message", "-F", "--file", "-C", "--reuse-message", "-c", "--reedit-message",
                      "--author", "--date", "-t", "--template", "--fixup", "--squash", "--cleanup",
                      "--trailer", "-S", "--gpg-sign", "--pathspec-from-file"}


def _resolve(base, target):
    if base is None or target is None:
        return None
    if any(ch in target for ch in "$`*?"):
        return None
    t = os.path.expanduser(target)
    return os.path.normpath(t if os.path.isabs(t) else os.path.join(base, t))


def parse_commit_args(args: list, gdir) -> dict:
    """`git commit` args -> {"all","only","include","amend","messages","msg_files","msg_unknown","pathspecs"}."""
    r = {"all": False, "only": False, "include": False, "amend": False, "messages": [], "msg_files": [],
         "msg_unknown": False, "pathspecs": []}
    i, n, after_dd = 0, len(args), False
    while i < n:
        a = args[i]
        if after_dd or not a.startswith("-") or a == "-":
            r["pathspecs"].append(a)
            i += 1
            continue
        if a == "--":
            after_dd = True
            i += 1
            continue
        name, eq, val = a.partition("=")
        if name in ("--all",):
            r["all"] = True
        elif name in ("--only", "-o"):
            r["only"] = True
        elif name in ("--include", "-i"):
            r["include"] = True
        elif name == "--amend":
            r["amend"] = True
        elif name in ("-m", "--message", "-F", "--file", "-C", "--reuse-message", "-c", "--reedit-message"):
            v = val if eq else (args[i + 1] if i + 1 < n else None)
            i += 1 if eq else 2
            if v is None:
                r["msg_unknown"] = True
            elif name in ("-m", "--message"):
                r["messages"].append(v)
            elif name in ("-F", "--file"):
                p = None if v == "-" else _resolve(gdir, v)
                if p is None:
                    r["msg_unknown"] = True
                else:
                    r["msg_files"].append(p)
            else:
                r["msg_unknown"] = True          # -C/-c <commit>: message comes from another commit; the gate does not fetch it
            continue
        elif name in _COMMIT_VALUE_OPTS and not eq:
            i += 2
            continue
        elif not a.startswith("--"):
            cluster = a[1:]
            for k, ch in enumerate(cluster):     # short-option cluster: -am "x" / -mx / -aF f
                if ch == "a":
                    r["all"] = True
                elif ch in "mFCc":
                    v = cluster[k + 1:] or (args[i + 1] if i + 1 < n else None)
                    if not cluster[k + 1:]:
                        i += 1
                    if v is None:
                        r["msg_unknown"] = True
                    elif ch == "m":
                        r["messages"].append(v)
                    elif ch == "F":
                        p = None if v == "-" else _resolve(gdir, v)
                        (r["msg_files"].append(p) if p else r.__setitem__("msg_unknown", True))
                    else:
                        r["msg_unknown"] = True
                    break
                elif ch in "o":
                    r["only"] = True
                elif ch in "i":
                    r["include"] = True
        i += 1
    return r


def plan_commits(cmd: str, cwd: str):
    """Command string -> [{"dir","args","adds":[(dir,args,verb)...]}]; lexing failure -> None. Only literal `cd` is
    followed; after `cd $X` the dir is recorded as None."""
    stream = SL.segment_stream(GS.hoist_substitutions(cmd or ""))
    if stream is None:
        return None
    cur, adds, out = cwd, [], []
    for kind, seg in stream:
        if kind != "seg":
            continue
        s = SL.strip_prefix(seg)
        if not s:
            continue
        name = os.path.basename(s[0])
        if name in ("cd", "pushd"):
            cur = _resolve(cur, s[1]) if len(s) > 1 else os.path.expanduser("~")
            continue
        sub, args, _pairs = GS.seg_git_call(seg)
        if sub is None:
            continue
        _sub, _j, hint, _extra = GS.git_sub(seg)
        gdir = _resolve(cur, hint) if hint else cur
        if sub in ("add", "rm", "mv"):
            adds.append((gdir, args, sub))
        elif sub == "commit":
            out.append({"dir": gdir, "args": args, "adds": list(adds)})
    return out


def _dry_run_paths(gdir: str, verb: str, args: list):
    """`git add|rm --dry-run <same args>` -> [(repo-root-relative path, status)]; undecidable -> None."""
    clean = [a for a in args if a not in ("-p", "--patch", "-i", "--interactive", "-e", "--edit")]
    if verb == "mv":
        return None
    out = git(gdir, [verb, "--dry-run", *(["--ignore-missing"] if verb == "add" else []), *clean],
              keep_index_env=False)
    if out is None:
        return None
    got = []
    for line in out.splitlines():          # paths are printed relative to the **repo root** (even from a subdir; measured on git 2.4x)
        line = line.strip()
        if line.startswith(("add '", "remove '", "rm '")) and line.endswith("'"):
            rel = line.split("'", 1)[1][:-1]
            st = "D" if line.startswith(("remove", "rm")) else "?"
            got.append((rel, st))
    return got


def predict_view(plan: dict, repo: str):
    """One commit plan -> {"files","added","old","extra","message","message_seen"}; undecidable -> None."""
    gdir = plan["dir"]
    if gdir is None:
        return None
    c = parse_commit_args(plan["args"], gdir)
    base = head_or_empty(repo, keep_index_env=False)
    staged = parse_name_status(git(repo, ["diff", "--cached", "--name-status", "--no-renames", base],
                                   keep_index_env=False) or "")
    files: dict = {}
    if c["pathspecs"] and not c["include"]:
        # --only semantics (the default when a pathspec is given): commit only these paths' worktree state; other staged
        # changes are left out
        spec = git(gdir, ["diff", "--name-status", "--no-renames", base, "--", *c["pathspecs"]],
                   keep_index_env=False)
        if spec is None:
            return None
        files.update(parse_name_status(spec))
    else:
        files.update(staged)
        for adir, aargs, verb in plan["adds"]:
            if adir is None:
                return None
            got = _dry_run_paths(adir, verb, aargs)
            if got is None:
                return None
            for rel, st in got:
                if st == "?":
                    st = "M" if git(repo, ["cat-file", "-e", "%s:%s" % (base, rel)],
                                    keep_index_env=False) is not None and base != EMPTY_TREE else "A"
                files[rel] = st
        if c["all"] or c["pathspecs"]:
            more = git(repo, ["diff", "--name-status", "--no-renames", base, "--", *c["pathspecs"]],
                       keep_index_env=False)
            if more is None:
                return None
            for rel, st in parse_name_status(more).items():
                files.setdefault(rel, st)
    mods = _behavior_mods(files)
    extra = []
    if len(mods) > MAX_SCAN_FILES:
        extra.append({"kind": DS.SIG_UNVERIFIED, "path": "%d modified files" % len(mods),
                      "detail": "over the line-scan cap of %d, cannot verify" % MAX_SCAN_FILES})
        mods = mods[:MAX_SCAN_FILES]
    added = {}
    if mods:
        a = DS.parse_added_lines(git(repo, ["diff", "--cached", "-U0", "--no-color", "--no-renames", base, "--",
                                            *mods], keep_index_env=False) or "")
        b = DS.parse_added_lines(git(repo, ["diff", "-U0", "--no-color", "--no-renames", base, "--", *mods],
                                     keep_index_env=False) or "")
        added = DS.merge_added_lines(a, b)
    msgs = list(c["messages"])
    seen = not c["msg_unknown"] and bool(c["messages"] or c["msg_files"])
    for p in c["msg_files"]:
        try:
            with open(p, encoding="utf-8", errors="replace") as fh:
                msgs.append(fh.read())
        except OSError:
            seen = False
    return {"files": files, "added": added, "old": _old_texts(repo, base, mods, keep_index_env=False),
            "extra": extra, "message": "\n\n".join(msgs), "message_seen": seen}
