# AGENTS.md — model_accounts navigation for AI agents

> **You are an agent about to change something in this repo or use one of its features.** This file is **navigation only**:
> which design doc to read for each feature, which hard gates apply. Details live in the design docs; this file keeps one line
> per item. The rules live in code; docs only point to them (ground rules in `REVIEW_GUIDE.md`).
> **★ No use before read**: before using a feature or changing a piece of code, **read its design doc in full** (table below).
> Acting without reading = editing from stale memory.
> **⛔ Read gate**: writing any file in this repo before this session has `Read` this file → blocked by a hook
> (`Must read AGENTS.md before write`); writing `src/` `bin/` `devtools/` `tests/` `deploy/` `githooks/` `.claude/` also requires
> reading `REVIEW_GUIDE.md` in full + the **knowledge base** (master index `docs/README.md` + the index of the area you touch +
> that area's design doc; `devtools/kb which <path>` tells you which ones).
> This file has size / line-count / line-length caps (lint `tests/test_doc_layers.py`, numbers in `devtools/lib/doclayers.py`);
> read `docs/design/doc-layers.md` before adding anything here.

---

## 0. What this repo is

**The account pool**: accounts, quotas and failover for Claude / codex / agy / API keys — split out of a dev harness into a
standalone private repo, shared by the dev-harness work side and the Gideon personal-assistant side (decided 2026-11-30).
Callers depend on this package pinned to a git tag; **the runtime is stdlib only**. Human entry point: `README.md`.
**2026-11-30, migration step 1**: the pool part of dev-harness `lib/agentkit/` was moved here verbatim (design: dev-harness
`docs/design/model-accounts.md` §9.2; current state and what changed: `docs/design/accounts.md` §2); host capabilities come
only through the injection point `model_accounts.host`; how dev-harness wires it up: `docs/integration/dev-harness.md`.
**Step 2 (NAS ledger, shadow writes)**: area `ledger`, design doc `docs/design/ledger.md`; the admin SQL to run once is
`deploy/ledger/admin.sql`.
**Step 3**: codex account picking `docs/design/codex.md` §7; API key / credit / agy picking `docs/design/legs.md` §6–8;
quota reporting area `quota` (`docs/design/quota.md`).
**v0.5.0**: per-task picking area `pick` (`pool.pick_for` / `finish`, `taskcost`, `modelorder`, `claudepool`; CLI `task` /
`order`), design doc `docs/design/pick.md`; credentials layer `creds`: `docs/design/claude-token.md` §6.
**v0.6.0**: plan registry `plans`, token-based estimates, daily calibration summary `taskcalib`, hard gate "read the summary
before estimating" `calibgate` (CLI `task seed|calibrate|calib-gate|plans`), design doc `docs/design/pick-calibration.md`.
**v0.6.1**: per-account reserve line `reserve` (at the line = not handed to automated tasks, e.g. `claude:claude` weekly quota
≥ 90%), design doc `docs/design/pick.md` §2a.

| Directory | What it is | Design doc |
|---|---|---|
| `src/model_accounts/` | The pool itself (areas accounts / claude / codex / failover / legs / ledger / quota / pick) + the single CLI entry `cli.py` | `docs/README.md` area table → each area's doc |
| `src/model_accounts/_internal/` | Shared in-package helpers (atomic write `atomicio`, lock with timeout `flockwait`, host .env reader `envfile`) | Each file's header comment |
| `deploy/ledger/` | `admin.sql`, run once as the database admin (not shipped with the package) | `docs/design/ledger.md` §2 |
| `devtools/` · `githooks/` · `.claude/settings.json` | Machine gates for coding discipline (not shipped with the package) | `docs/design/dev-gates.md` |
| `tests/` | Full test suite (network gate allows loopback only; pool-state env sealed + fake host `tests/fakehost.py`) | `REVIEW_GUIDE.md` "Test hygiene" |

## 1. Hard gates at a glance (blocked with exit 2: follow the fix in the deny message, ⛔ don't work around it)

| Gate | When it blocks / the right fix | Rule in code |
|---|---|---|
| Read gate `read_gate` | Writing this repo without reading AGENTS.md in full; writing code without reading REVIEW_GUIDE.md + knowledge base (master index + area index + area doc) in full → read first (`grep` / `head` / Read with a limit don't count) | `devtools/lib/readgate.py` · `kb.py` |
| Skipping / disabling checks `bash_gate`① | `--no-verify` / `commit -n` / `SKIP_*=1` / `HUSKY=0` / `-c core.hooksPath=` / changing hooksPath → run the gate to completion; if red, fix it | `devtools/lib/gatebypass.py` |
| Pipe swallows exit code `bash_gate`② | Output of `git push` / `git commit` / `pytest` / `pre-push` piped into `tail` etc. → write to a file and take `$?` / `set -o pipefail` | `devtools/lib/pipeverdict.py` |
| Kill by process name `bash_gate`③ | `pkill -f` / `killall` / `pgrep` in a loop condition → use pid / process group | `devtools/lib/procident.py` |
| Long prose in quotes `bash_gate`④ | Backticks in prose inside double quotes → single quotes / `-F file` / `@file` | `devtools/lib/shellprose.py` |
| docs-sync `bash_gate`⑤ + `githooks/commit-msg` | Behavior change without a `docs/**.md` change in the same commit → update the doc, or trailer `Docs-Sync: n/a — <real reason>` | `devtools/lib/docssync.py` |
| `githooks/pre-commit` | Committing on a detached HEAD → `git switch -c <branch>` first | `devtools/lib/githookcli.py` |
| `githooks/pre-push` | Full suite red on the pushed content / pushing `vX.Y.Z` with a mismatched version or CHANGELOG, or a commit not on remote main → fix to green, then push | `devtools/lib/prepush.py` · `release.py` |
| In-repo lints (run in the pre-push full suite) | Doc flag / default parity, test hygiene, atomic writes, doc size, table column counts, knowledge-base structure (areas / routes / indexes are generated), releases | `tests/test_doc_*.py` `test_kb.py` etc., see `docs/design/dev-gates.md` |

Wiring, exact rules, legitimate ways through, and known limits of each gate: `docs/design/dev-gates.md`.
**In a new environment run `devtools/setup-dev` first** (creates .venv, installs test deps, sets `core.hooksPath=githooks`).

## 2. I want to change X — what to read, what to run

**Read the knowledge-base master index `docs/README.md` first** (generated by `devtools/kb render`): per area it lists each
piece of code's design doc, pitfall cards, and the minimum tests to run after a change.
"Which area a path belongs to, which docs the read gate wants first" = `devtools/kb which <path>`; the area table and path
rules live only in `devtools/lib/kb.py` (⛔ don't copy them anywhere else).

- Changing a pool module: `devtools/kb which <file>` finds its area and doc; a new module gets a line in `kb.ROUTES` for its
  area (⛔ don't dump everything into the accounts fallback).
- A new pitfall → `docs/pitfalls/<area>/<topic>.md` (format and area rules: `docs/pitfalls/README.md`), then `devtools/kb render`.
- Release: add `## X.Y.Z` to `CHANGELOG.md` (state whether callers must re-pin), bump
  `src/model_accounts/__init__.py::__version__` → push main first, then the `vX.Y.Z` tag (pre-push checks all three).

## 3. Common commands

```bash
devtools/setup-dev                         # dev environment ready (idempotent); --check only self-checks
devtools/kb which src/model_accounts/cli.py   # which docs the read gate wants read before editing this file
devtools/kb render                         # regenerate knowledge-base indexes after changing pitfall cards / area table
.venv/bin/python -m pytest -q -n 4         # full suite (= what pre-push runs)
devtools/mutate run --spec devtools/mutation-specs/locks.json   # mutation probe: do the locks have teeth
bin/model-accounts version --json          # this repo's CLI (all subcommands: docs/design/accounts.md §5)
```

## 4. Hard rules (full text of each in `REVIEW_GUIDE.md`)

1. ⛔ No `--no-verify` and no targeted gate disabling; if a gate is red, fix it to green.
2. Changed behavior / flags / env / subcommands → update the design doc (`docs/`) **in the same commit**; a new entry point
   gets **one line** in this file.
3. Runtime is stdlib only; selection decisions take explicit values, ⛔ no silent defaults.
4. ⛔ No token / key / password / OAuth credential may be printed, logged, put in exception messages, test snapshots, or git.
5. Tests never touch real accounts / real quota APIs (network gate allows loopback only); temp dirs use `tmp_path`; assert
   behavior, not comments.
6. Reusable pitfalls go into `docs/pitfalls/<area>/` (not private memory; each backed by a test lock, lints
   `tests/test_pitfalls_index.py` + `tests/test_kb.py`); releases are written up in `CHANGELOG.md`.
7. Before changing code, read in full the knowledge-base docs it requires (the read gate enforces this).
