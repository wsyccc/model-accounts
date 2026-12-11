# -*- coding: utf-8 -*-
"""devtools/lib/docssync (rules) + commitview (data): a behavior change must ship its design doc in the same commit."""
from __future__ import annotations

import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "devtools", "lib"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import commitview as CV  # noqa: E402
import devtools_kit as K  # noqa: E402
import docssync as DS  # noqa: E402

OLD_CLI = 'p.add_argument("--json", action="store_true")\n'


def test_signals_need_a_new_literal():
    """"New" = absent from the pre-change file / any scanned file -> pure moves do not trigger. Name the Break: drop
    the old-text comparison -> moves would require docs too."""
    added = ['p.add_argument("--json", action="store_true")', 'p.add_argument("--fresh-flag", type=int)']
    sigs = DS.file_signals("src/model_accounts/cli.py", added, OLD_CLI)
    assert [(s["kind"], s["detail"]) for s in sigs] == [(DS.SIG_CLI_FLAG, "--fresh-flag")]


def test_each_signal_family():
    cases = {
        "new-cli-flag": ['ap.add_argument(', '    "--multi-line-flag", default="")'],
        "new-verb": ['sub.add_parser("rotate")'],
        "new-env-key": ['x = os.environ.get("MODEL_ACCOUNTS_NEW_KNOB", "")'],
    }
    for kind, lines in cases.items():
        kinds = {s["kind"] for s in DS.file_signals("src/model_accounts/x.py", lines, "")}
        assert kind in kinds, (kind, kinds)
    # repo convention: env key names as *_ENV constants
    assert DS.file_signals("src/model_accounts/x.py", ['CACHE_ENV = "MODEL_ACCOUNTS_CACHE"'], "")[0]["kind"] == DS.SIG_ENV_KEY
    # new subcommand inside choices
    assert {s["detail"] for s in DS.file_signals("src/model_accounts/x.py",
                                                 ['p.add_argument("action", choices=("status", "purge"))'],
                                                 'choices=("status",)')} == {"purge"}


def test_python_continuation_lines_are_not_shell_verbs():
    """A trailing `xxx)` on a `.py` continuation line is not a shell case branch (dev-harness R1 must-fix: a pure
    refactor was flagged as a new verb)."""
    assert DS.file_signals("src/model_accounts/x.py", ["        wibble)"], "") == []
    assert DS.file_signals("githooks/pre-push", ["  rotate)"], "#!/bin/sh\n")[0]["detail"] == "rotate"


def test_decide_matrix():
    files_new = {"src/model_accounts/serve/new.py": "A"}
    assert DS.decide(files_new, {}, {}, "feat: x")["blocked"] is True
    assert DS.decide(dict(files_new, **{"docs/design/serve.md": "M"}), {}, {}, "feat")["reason"] == "docs-ok"
    v = DS.decide(dict(files_new, **{"AGENTS.md": "M", "CHANGELOG.md": "M"}), {}, {}, "feat")
    assert v["blocked"] and v["reason"] == "missing-feature-doc"
    assert DS.decide(dict(files_new, **{"docs/pitfalls/x.md": "A"}), {}, {}, "feat")["blocked"] is True
    ok = DS.decide(files_new, {}, {}, "feat\n\nDocs-Sync: n/a — internal refactor, external contract unchanged")
    assert ok["reason"] == "escape-valve"
    assert DS.decide({"tests/test_x.py": "A"}, {}, {}, "test")["reason"] == "no-signal"
    assert DS.decide({"src/model_accounts/x.py": "M"}, {"src/model_accounts/x.py": ["x = 1"]}, {}, "")["blocked"] is False


def test_escape_valve_needs_a_real_reason():
    for bad in ("Docs-Sync: n/a", "Docs-Sync: n/a — x", "Docs-Sync: n/a — todo", "Docs-Sync: yes — very good reason",
                "Docs-Sync: n/a — fix", "Docs-Sync: n/a — see above"):   # >= 4 chars, and not a placeholder
        assert DS.parse_escape(bad)["valid"] is False, bad
    assert DS.parse_escape("docs-sync: N/A - pure refactor")["valid"] is True
    assert DS.parse_escape("Docs-Sync: n/a — pure refactor, no contract change")["valid"] is True


def test_parse_added_lines_ignores_plus_content_lines():
    diff = ("diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1,2 @@\n+++ not a header\n+y = 2\n")
    assert DS.parse_added_lines(diff) == {"x.py": ["++ not a header", "y = 2"]}


# ── commitview: real git repo ─────────────────────────────────────────────────────
def _repo(tmp_path):
    env = K.git_env(str(tmp_path))
    repo = K.init_repo(str(tmp_path / "r"), env, {"src/model_accounts/cli.py": OLD_CLI, "docs/design/serve.md": "# s\n"})
    return repo, env


def test_index_view_sees_exactly_the_staged_set(tmp_path, monkeypatch):
    repo, env = _repo(tmp_path)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("GIT_INDEX_FILE", raising=False)
    K.write(repo, "src/model_accounts/new.py", "x = 1\n")
    K.write(repo, "src/model_accounts/cli.py", OLD_CLI + 'p.add_argument("--brand-new", default="")\n')
    K.git(repo, "add", "src/model_accounts/cli.py", env=env)
    view = CV.index_view(repo)
    assert view["files"] == {"src/model_accounts/cli.py": "M"}          # new.py not added -> not in this commit
    v = DS.decide(view["files"], view["added"], view["old"], "feat", extra_signals=view["extra"])
    assert [s["detail"] for s in v["signals"]] == ["--brand-new"] and v["blocked"]


def test_plan_and_predict_follow_git_add_and_commit_flags(tmp_path, monkeypatch):
    """PreToolUse prediction: what a `git add` in the same string adds (asks git --dry-run), `-a`, pathspec (--only),
    the -m / -F message."""
    repo, env = _repo(tmp_path)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    K.write(repo, "src/model_accounts/new.py", "x = 1\n")
    K.write(repo, "docs/design/serve.md", "# s\nmore\n")
    plans = CV.plan_commits("cd %s && git add src/model_accounts/new.py && git commit -m 'feat: new'" % repo, "/")
    view = CV.predict_view(plans[0], repo)
    assert view["files"] == {"src/model_accounts/new.py": "A"} and view["message"] == "feat: new"
    assert DS.decide(view["files"], view["added"], view["old"], view["message"])["blocked"]
    plans = CV.plan_commits("git add -A && git commit -m x", repo)
    view = CV.predict_view(plans[0], repo)
    assert set(view["files"]) == {"src/model_accounts/new.py", "docs/design/serve.md"}
    assert not DS.decide(view["files"], view["added"], view["old"], view["message"])["blocked"]
    # pathspec = --only: only these paths are committed; other staged files are not included
    K.git(repo, "add", "src/model_accounts/new.py", env=env)
    plans = CV.plan_commits("git commit -m x -- docs/design/serve.md", repo)
    assert CV.predict_view(plans[0], repo)["files"] == {"docs/design/serve.md": "M"}
    plans = CV.plan_commits("git commit -m x -i -- docs/design/serve.md", repo)
    assert set(CV.predict_view(plans[0], repo)["files"]) == {"docs/design/serve.md", "src/model_accounts/new.py"}
    # a trailer in a -F file is readable; -F - is not
    msg = K.write(str(tmp_path), "msg.txt", "feat\n\nDocs-Sync: n/a — internal implementation, no external contract\n")
    plans = CV.plan_commits("git add -A && git commit -F %s" % msg, repo)
    view = CV.predict_view(plans[0], repo)
    assert view["message_seen"] and DS.parse_escape(view["message"])["valid"]
    plans = CV.plan_commits("git add -A && git commit -F -", repo)
    assert CV.predict_view(plans[0], repo)["message_seen"] is False
    # cd $X -> directory undecidable -> no prediction
    assert CV.plan_commits("cd $X && git commit -m x", repo)[0]["dir"] is None


def test_commit_arg_clusters():
    r = CV.parse_commit_args(["-am", "msg"], "/r")
    assert r["all"] and r["messages"] == ["msg"]
    r = CV.parse_commit_args(["-mfix", "--", "a.py"], "/r")
    assert r["messages"] == ["fix"] and r["pathspecs"] == ["a.py"]
    r = CV.parse_commit_args(["--message=x", "--amend", "-C", "HEAD"], "/r")
    assert r["amend"] and r["msg_unknown"] and r["messages"] == ["x"]
