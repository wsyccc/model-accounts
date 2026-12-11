# Machine gates for dev discipline: what each gate blocks, where its rules live, how to pass legitimately

> Every **machine-checkable part** of this repo's coding discipline (`REVIEW_GUIDE.md`) is implemented as code: rules
> in `devtools/lib/` (pure functions with unit tests), wiring in `.claude/settings.json` (Claude Code PreToolUse
> hooks), `githooks/` (git hooks) and `tests/` (lints, run in the pre-push full suite).
> This doc only covers "what is blocked / what the right path is / what is out of range"; for rule details read the
> module docstrings -- do not restate the rules here.
> Provenance: the `devtools/` of the local_llm repo (itself ported from dev harness; copied wholesale when this repo was
> created on 2026-11-30, package renamed to `model_accounts`, with only package-specific constants and this repo's
> knowledge-base area table changed). Each module docstring says what was ported and what was simplified; when syncing
> improvements between the two, compare via git history.

## 0. Get the environment ready first

```bash
devtools/setup-dev            # create .venv (python >= 3.12), install requirements-dev.txt, git config core.hooksPath githooks, self-check
devtools/setup-dev --check    # self-check only (rc 1 = gaps, listed one by one)
```

In a clone where setup-dev has never run, git hooks are inactive (hooksPath not pointed at them), and pre-push
rejects the push outright if it cannot find `.venv`.

## 1. Wiring overview

| Gate | Hooked in | Rules | Tests |
|---|---|---|---|
| Read gate | `.claude/settings.json` PreToolUse (Write / Edit / MultiEdit / NotebookEdit) -> `devtools/hooks/read_gate.py` | `devtools/lib/readgate.py` | `tests/test_devtools_read_gate.py` |
| Combined Bash gate (five checks) | `.claude/settings.json` PreToolUse `Bash` -> `devtools/hooks/bash_gate.py` | see §3 | `tests/test_devtools_bash_gate.py` etc. |
| pre-commit | `githooks/pre-commit` -> `devtools/lib/githookcli.py pre-commit` | same | `tests/test_devtools_githooks.py` |
| commit-msg (authoritative docs-sync) | `githooks/commit-msg` -> `devtools/lib/githookcli.py commit-msg` | `devtools/lib/docssync.py` + `commitview.py` | `tests/test_devtools_githooks.py` |
| pre-push | `githooks/pre-push` -> `devtools/lib/prepush.py` | same + `release.py` | `tests/test_devtools_githooks.py` |
| Repo lints | `tests/test_*.py` (run in the pre-push full suite) | see §5 | their own files |

Unit tests of the rule modules: `tests/test_devtools_{shelllex,gatebypass,pipeverdict,procident,shellprose,docssync,gitscan_childproc,mutate,wiring}.py`
(hook end-to-end: `test_devtools_read_gate.py` / `test_devtools_bash_gate.py` / `test_devtools_githooks.py`, with
real payloads / real git).

Hooks all start via `devtools/hooks/run` (uses the repo's `.venv` if present, otherwise falls back to `python3`; hooks
are stdlib only).
**Uniform failure direction**: if the gate itself breaks (unreadable payload / rules fail to import / internal
exception / no transcript) -> allow + one stderr trace line `[read-gate]` / `[bash-gate]` (a bug in the gate must never
lock the agent out of writing); **a positive judgment blocks** (the right path is always runnable and written in the
deny text).
git hooks are the opposite: **undecidable means blocked** (pre-push with no .venv / a test timeout / no `N passed`
found rejects the push) -- that is the last line of defense.

## 2. Read gate

- **Blocks**: writing any repo file before this session (this agent's own transcript) has fully read the repo's
  `AGENTS.md`; writing code (`src/` `bin/` `devtools/` `tests/` `deploy/` `githooks/` `.claude/` or `pyproject.toml`
  `pytest.ini` `requirements-dev.txt`, `.md` excluded; rule `kb.is_code`) additionally requires fully reading
  `REVIEW_GUIDE.md` + **the relevant knowledge-base docs** (decision: developer agents must know the knowledge base
  for what they change, enforced as a hard gate): the top-level index `docs/README.md` + the index of the area being
  changed `docs/pitfalls/<area>/README.md` + that area's design docs (`kb.required_docs`).
  A file's area = the first matching rule in `devtools/lib/kb.py::ROUTES`; a new file outside every area only needs
  the top-level index (lint `unrouted` in pre-push forces adding a rule).
  Writes outside the repo and non-write tools are ignored. To see which docs a path needs:
  `devtools/kb which <path>` (§7).
- **Read = fully read** (`readgate.read_covers_file` / `bash_full_reads`): the Read tool on that file with no
  offset / limit (or offset <= 1 and limit >= the line count); or a whole-file reader in Bash
  (`readgate.FULL_READERS`: cat / bat / nl / less / more / view) on it (absolute path / path relative to cwd / the
  same file via symlink).
  Merely **mentioning** the path in a command does not count: `grep x <file>`, `sed -i ... <file>`,
  `head -5 <file>` and a Read with a limit are not full reads (dev-harness card
  `read-gate-bash-mention-is-not-a-read`: a session writing gates is naturally full of "changed but not read"
  commands).
  Only tool_use counts; tool_result is never scanned -- the deny text prints the path, and scanning text would make
  the gate block only once.
- **Size**: every doc the read gate requires in full is under `doclayers` size governance
  (`doclayers.size_governed`) and fits in one Read; if over, split it down per `docs/design/doc-layers.md`.
- **Subagents**: scans `<session>/subagents/agent-<agent_id>.jsonl` (its own transcript), so subagents are neither
  wrongly blocked nor allowed to borrow the main session's reads.
- **Nested worktrees** (`.claude/worktrees/<name>`): reading that tree's own AGENTS.md / REVIEW_GUIDE.md also counts.
- **Right path**: Read first, then write. There is no other way out.

## 3. Combined Bash gate (each command goes through five checks; any hit -> exit 2, all messages listed)

| # | Blocks | Right path | Rules |
|---|---|---|---|
| ① | `--no-verify` (any git subcommand) / `git commit -n` / push·commit segments carrying env like `SKIP*` `*_SKIP` `*_WARN_ONLY` `NO_VERIFY` `HUSKY=0` `PYTEST_ADDOPTS` (segment prefix or `export` in the same string; blocked even when the value is a variable) / `git -c core.hooksPath=` / `git config core.hooksPath <not githooks>` or `--unset` | run the gate to completion; fix what is red | `gatebypass.py` |
| ② | `git push` `git commit` `pre-push` `setup-dev` not the last pipeline segment; `pytest` / `python -m pytest` / `mutate` piped directly into `head`; a `git rebase/merge/pull/...` pipeline followed by `&&` / an "or" operator, or used as an `if` condition | write to a file, then read `$?`; or `set -o pipefail` in the same string; or plain `if cmd; then` | `pipeverdict.py` |
| ③ | `pkill` (by name / `-f` substring), `killall`, `pgrep` inside an `until`/`while` condition | give child processes their own process group and reap by pgid; resident services go through pm2; a human picks the pid, then `kill <pid>` | `procident.py` |
| ④ | paired backticks in an expanding position (inside double quotes / an unquoted `<<EOF` body) whose content is not a command; always blocked when calling a prose-taking tool | single quotes, `git commit -F <file>`, `--instruction @<file>`, `<<'EOF'` | `shellprose.py` |
| ⑤ | docs-sync: a `git commit` into this repo that hits behavior-surface signals (added / deleted code files under `src/` `bin/` `devtools/` `githooks/`, a new `add_argument` flag, a new `add_parser` subcommand / `choices`, a new env key) without any `docs/**.md` (`docs/pitfalls/` does not count) | add the design doc in the same commit; or a whole-line `Docs-Sync: n/a — <real reason>` in the message (via `-m '...'` or `-F <existing file>`, so the gate can read it) | `docssync.py` + `commitview.py` |

Range (stated honestly; do not treat these as sealed): ① does not see git started from `python -c` or non-Bash
channels; ② only looks at the Bash command string, not pipes inside script files;
③ `kill $(pgrep -f X)` / `pgrep -f X | xargs kill` / `bash -c "pkill ..."` / `ssh h 'pkill ...'` have their command
word outside this string and are invisible (**out of range is not permission**); ④ `$(...)` is out of range, and a
first token of `$X` is allowed; ⑤ when the file set is undecidable (`cd $X`, variable paths, `git rm` failing) it is
not judged -- `githooks/commit-msg` backs it up.

## 4. git hooks

- **pre-commit**: detached HEAD -> rejected (the commit would not be on any branch and is lost on the next
  checkout); allowed while a rebase / merge / cherry-pick / revert / bisect is in progress. Right path:
  `git switch -c <branch>`.
- **commit-msg**: the **authoritative** docs-sync verdict -- at this moment the index is exactly what will be
  committed (for `git commit <path>` the temporary index git swaps in arrives via `GIT_INDEX_FILE` and the rules use
  it), and the message is that file (minus `#` comment lines). It cannot be judged in pre-commit: the message does not
  exist yet there, so the trailer is invisible.
- **pre-push**:
  1. Empty stdin (already up to date / non-fast-forward already rejected by git) or ref deletions only -> no tests
     run (nothing will be pushed).
  2. Pushing `refs/tags/v*`: it must be `vX.Y.Z`, equal to `src/model_accounts/__init__.py::__version__` in that
     commit, and that commit's `CHANGELOG.md` must have `## X.Y.Z` (rules in `release.py`); **and that commit must be
     on the remote `main` after this push** (`prepush.tag_on_main_problems`: uses main from the same push if present,
     otherwise asks live via `git ls-remote`; remote has no main / tag points at a commit not merged into main /
     undecidable -> push rejected. Pitfall card `docs/pitfalls/devtools/release-tag-must-be-on-remote-main.md`).
     Right path: `git push origin <branch>:main` and then push the tag, or both at once:
     `git push origin <branch>:main vX.Y.Z`.
  3. Each pushed commit is `git archive`d into a temp dir (`.venv` symlinked in) and
     `.venv/bin/python -m pytest -q -n 4` runs there; rc != 0 / timeout / no `N passed` in the output -> push
     rejected. Uncommitted changes and untracked files in the worktree cannot affect the verdict -- so **tests must
     not depend on `.git` or untracked files**.
  4. **No switches at all**: no env is read; the child env strips `PYTEST_*` `PYTHON*` `GIT_*`
     (`childproc.clean_env`); the interpreter is pinned to `.venv`.
  When red, there is only one right path: reproduce locally with `.venv/bin/python -m pytest -q -n 4`, fix until
  green, then push.

## 5. Repo lints (all part of the full suite, always run by pre-push)

| Lint | What it governs | Rules | Escape hatch |
|---|---|---|---|
| `tests/test_doc_flag_parity.py` | every `model-accounts …--x` in an `.md` must be accepted (full name) by the real parser at that subcommand level; CLIs like `devtools/mutate` are checked against the union of their add_argument calls | `docflags.py` | in a code block `# docflags: ok(<real reason>)` / trailing `<!-- docflags: ok(<real reason>) -->` |
| `tests/test_doc_default_parity.py` | CLI flag defaults / numeric module constants of `src/model_accounts` restated in docs must match the code; a line asserting a flag's default without a number must leave a pointer | `docdefaults.py` | same as above |
| `tests/test_test_hygiene.py` | C1 ledger fake green / C2 self-sufficiency / C3 module-level exit / C4 `dir=REPO` / C5 self-referential asserts / C6 raw source reads for asserts | `testhygiene.py` · `srccode.py` | file-top `# testhygiene: ok(<real reason>)`; C5 line-level `selfref-ok` |
| `tests/test_atomic_write.py` | files read by other processes must not be written directly (two legs: named list + vocabulary discovery) | `atomicwritelint.py` | on that line `# atomicio: ok(<real reason>)` |
| `tests/test_doc_layers.py` | size, line count and line length of AGENTS.md / REVIEW_GUIDE.md / doc-layers.md and the knowledge-base docs the read gate requires in full (`doclayers.size_governed`); line length of every .md | `doclayers.py` | none (move content down, see `docs/design/doc-layers.md`) |
| `tests/test_release.py` | `CHANGELOG.md` has a section for the current `__version__` | `release.py` | none |
| `tests/test_pitfalls_index.py` | every pitfall card in `docs/pitfalls/` has at least one `Lock: tests/<file>.py::<test_function>` line and that `def` really exists (AST); every `docs/pitfalls/<area>/<x>.md` named in `src/` / `docs/` exists | `pitfalls.py` | none (add a real lock; format in `docs/pitfalls/README.md`) |
| `tests/test_kb.py` | knowledge-base structure: cards live in some area's directory, `Also-in:` names real areas, areas stay under the caps (card count / total bytes to read), every design doc belongs to an area, every code file falls under a route, no dead routes, generated indexes are up to date | `kb.py` | none (split areas / add routes / `devtools/kb render`, §7) |
| `tests/test_md_tables.py` | table column counts in every .md (one extra bare pipe = that cell is silently dropped by parsers; ported from dev-harness) | `mdtables.py` | none (write literal pipes as `\|`) |

Every lint has a teeth test where "a planted bad example must be caught". **On a false hit** (false red) use the
escape hatch with a real reason; do not delete / weaken the lint.

## 6. Mutation probe `devtools/mutate`

It answers exactly one question: **does this lock have teeth?** (put the bug back; the named tests must turn red).
It always edits inside a copy of the repo (never the worktree).

```bash
devtools/mutate check --spec devtools/mutation-specs/locks.json          # validate anchors only
devtools/mutate run --spec devtools/mutation-specs/locks.json            # run everything
devtools/mutate run --spec devtools/mutation-specs/locks.json --only <label> --json
```

Spec shape, verdicts (`red` good / `no-teeth` bad / `expect-miss` bad / `error` did not run) and exit codes: see the
`devtools/lib/mutate.py` docstring.
The anchor (`old`) must occur **exactly once** in the file; each test command first runs a baseline, and if the
baseline is not green -> the whole group is `error`.
When writing a new lock: first write a spec proving it goes red, then commit. Example spec:
`devtools/mutation-specs/locks.json`; locks for pitfall cards (`docs/pitfalls/`):
`devtools/mutation-specs/pitfalls.json` (each `why` starts with the card name).

## 7. Knowledge base `devtools/kb` (structure rules in `devtools/lib/kb.py`; its docstring has the full table)

```bash
devtools/kb which src/model_accounts/cli.py             # which area this path belongs to and which docs the read gate requires first (--json for machines)
devtools/kb render                                  # regenerate docs/README.md and area indexes after changing cards / the area table (no write if unchanged)
devtools/kb check                                   # structure lint (= the load-bearing test in tests/test_kb.py; rc 1 lists findings)
```

- **Area** (`AREAS`): an area = its index `docs/pitfalls/<area>/README.md` (generated) + its design docs
  (`Area.docs`, which the read gate requires in full) + its pitfall cards.
- **Path -> area** (`ROUTES`): the first matching rule wins, so specific rules go first; a new code file not covered
  by any rule -> lint `unrouted`.
- **Indexes are generated**: the top-level and area indexes are computed from the area table + each card's title /
  `Also-in:` line (hand edits are flagged by `stale-render`); running render alone does not count as updating a
  design doc (`docs/README.md` is in `doclayers.NOT_FEATURE_DOC` and does not pass docs-sync).
- **Too many entries forces a split**: an area whose card count or "total bytes the read gate requires" exceeds
  `kb.MAX_AREA_CARDS` / `kb.MAX_AREA_READ_BYTES` (rationale in the docstring) -> split the area (one more line in
  `AREAS`, separate `ROUTES`, `git mv` the cards into the new directory, render). Do not raise the caps.
