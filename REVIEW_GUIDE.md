# REVIEW_GUIDE.md — read me before changing model_accounts code

> **Who should read this**: any agent about to **change code / add a feature / change flags / fix a bug / write tests** in this
> repo (read gate: before writing `src/` `bin/` `devtools/` `tests/` `deploy/` `githooks/` `.claude/`, this session must have read
> this file in full + the required knowledge-base docs — master index `docs/README.md` + the index of the area you touch +
> that area's design doc; `devtools/kb which <path>` lists them).
> **This file is a summary**: one paragraph + pointer per rule. The rules themselves live in code (`devtools/lib/`); the list of
> machine gates and legitimate ways through them is in `docs/design/dev-gates.md`. Size-capped (`tests/test_doc_layers.py`);
> read `docs/design/doc-layers.md` before adding anything here.

---

## Rule 1 — a decision that can be Python is never prose

Any decision that "could come out differently with another agent / another run" (which account, is the quota enough, when to
fail over, how many retries) becomes deterministic Python + tests; docs only **point to** the rule
(`rule: src/model_accounts/x.py::function`) and never restate it — a restatement is a second source of truth that will drift.
Bash is thin orchestration only (every `githooks/*` is a thin shell that just picks the interpreter; logic is in `devtools/lib/`).

## Rule 2 — change something, change its docs in the same commit

Adding / removing a code file, a new CLI flag, a new subcommand, a new env key → update that feature's design doc in the same
commit (`docs/design/<feature>.md`; create one if missing and assign it to an area in `devtools/lib/kb.py::AREAS`). A new entry
point gets **one line** in the matching `AGENTS.md` table (changing only AGENTS.md / REVIEW_GUIDE.md / CHANGELOG.md / README.md
does not count). Machine gate: docs-sync (`bash_gate` early warning + `githooks/commit-msg` authoritative); when docs are truly
not needed → a full-line trailer `Docs-Sync: n/a — <real reason, ≥4 chars>`. **No doc change = the change is not done.**

## Rule 3 — explicit values, no silent defaults

Selection decisions (which account, which engine, quota thresholds, cooldown length, fallback order) are explicit constants /
config in code; a config with a **missing key raises**, ⛔ never quietly filled with a default in code — "not declared" must
surface as red, not be swallowed by a default. Numbers in docs either match the code or point to it
(lint `tests/test_doc_default_parity.py`, rule `devtools/lib/docdefaults.py`). ⛔ Never write "depends / somewhere / a sensible default".

## Rule 4 — the pool has one source of truth; callers don't copy it

Accounts, quotas, rate-limit state, and failover rules live only in this package; dev-harness and Gideon install it by tag and
call its API. ⛔ Callers must not keep their own copy of rules or constants (that is exactly what the repo split removed).
Differences between the two callers (their own accounts, their own config locations) become **parameters** of this package's
API, not forked code.

## Rule 5 — reuse first

Before writing "new" logic, grep `src/model_accounts/_internal/` (atomic write `atomicio`, lock with timeout `flockwait`, host
.env reader `envfile`) and `devtools/lib/` (shell lexer `shelllex`, git command scanner `gitscan`, comment stripper `srccode`).
One problem, one rule.

## Rule 6 — reusable knowledge goes into this repo, not private memory

The next agent changing this repo is probably not you. Pitfalls → `docs/pitfalls/<area>/<topic>.md` (format and areas in
`docs/pitfalls/README.md`; each backed by a test lock that can go red, lint `tests/test_pitfalls_index.py`; then
`devtools/kb render`, lint `tests/test_kb.py`); feature behavior → design doc; why it is written this way → code comments.
Knowledge-base structure (areas, path → area, which docs the read gate requires, caps) lives only in `devtools/lib/kb.py`.

## Rule 7 — self-heal when possible; otherwise speak up, never stay silent

Whatever the program can look up / retry / refresh, it does itself (idempotent + bounded); every failure branch it can't handle
must end in an alert / non-zero exit + say "who is blocked / what was tried / what a human must do". Priority: remove the root
cause > self-heal > alert. "Can't tell" must never look like "pass" — especially in the pool: quota unreadable ≠ quota enough,
rate-limit state unreadable ≠ not rate-limited.

## Rule 8 — runtime is stdlib only

`dependencies = []` in `pyproject.toml` is a contract: installing this package by tag must never pull in a third-party
dependency. Dev / test dependencies go only in `requirements-dev.txt`.

## Rule 9 — never leak credentials

No token / API key / OAuth credential / password / session cookie may be printed, logged, put in exception messages, test
snapshots, doc examples, or git. Identify an account by its name or a sha256 prefix of its credential; the CLI has no path that
prints credentials and must never gain one; tests use throwaway fake credentials.

---

## ★ Test hygiene (lint `tests/test_test_hygiene.py`, rule `devtools/lib/testhygiene.py`)

1. **Bookkeeping `check()` must have teeth**: append-only without raising = pytest reports all green (C1). Use `assert` directly.
2. **Test files are self-contained**: each file inserts `src/` (and any `devtools/lib/` it needs) into `sys.path` itself (C2).
3. **No module-level `sys.exit`**: it crashes collection (C3).
4. **Temp dirs use `tmp_path` / the system TMPDIR**, ⛔ never `dir=REPO` (C4).
5. **Expected values must not be derived from the object under test** (`assert x == x`, building the expected string from the
   function's own inputs) (C5).
6. **Assert code, not comments**: textual assertions on this repo's source must go through `srccode.code_of` (strips comments
   and docstrings) (C6). Prefer asserting behavior over source text; prefer counting over mere presence.
7. **Tests stay offline**: the conftest network gate allows loopback / unix sockets only; ⛔ never touch real accounts or read
   real credential files on the machine.
8. **For every lock, first answer "which production change turns it red"**, and see it run both red and green:
   `devtools/mutate` (mutation probe, runs in a copy).
Lint false positive → `# testhygiene: ok(<real reason>)` within the first 50 lines of the file (for C5, line-level
`# testhygiene: selfref-ok(<real reason>)`); ⛔ don't delete / weaken the lint.

## ★ Commands and numbers in docs must be real

`model-accounts …--flag` written in a `.md` must be accepted by `model_accounts.cli.build_parser()` **at that subcommand level**
(full name, no prefix abbreviations; lint `tests/test_doc_flag_parity.py`); numeric defaults restated from code must match or
carry an anchor (`tests/test_doc_default_parity.py`). False positive: `# docflags: ok(<real reason>)` in the code block or
`<!-- docflags: ok(<real reason>) -->` at line end.

## ★ Long prose into the shell: single quotes or a file

Backticks inside double quotes are executed by the shell as command substitution and the text silently disappears. Use single
quotes, `git commit -F <file>`, or a heredoc with a quoted terminator (`<<'EOF'`). Hard gate `bash_gate`④.

## ★ Files read by another process are always written atomically

One process writes, another reads (pool state, quota ledger, …) → `model_accounts._internal.atomicio.write_text_atomic`;
⛔ no direct `open(p, "w")` (lint `tests/test_atomic_write.py`, list `devtools/lib/atomicwritelint.py::GUARDED`).

---

## Definition of Done for a change (self-check before committing)

- [ ] Read in full the required knowledge-base docs (master index + area index + area doc; the read gate enforces it) and
      checked each pitfall card in the area; reused everything reusable (Rule 5); decisions in Python, docs only point (Rule 1).
- [ ] Changed behavior / flags / env / subcommands / new files → design doc updated in the same commit; a new entry point got
      one line in AGENTS.md (Rule 2).
- [ ] No silent defaults; flags and numbers in docs match the code (Rule 3 + the two doc lints); callers keep no second copy
      of the rules (Rule 4).
- [ ] No third-party runtime dependency (Rule 8); no credential exit path (Rule 9).
- [ ] Every failure branch: self-heals where possible, speaks up otherwise; "can't tell" never looks like "pass" (Rule 7).
- [ ] Wrote / changed tests → they pass the eight test-hygiene rules; new locks proven to have teeth with `devtools/mutate`.
- [ ] Full suite `.venv/bin/python -m pytest -q -n 4` green (pre-push reruns it on the pushed content); no `--no-verify`, no
      gate disabled.
- [ ] Reusable pitfalls written to `docs/pitfalls/<area>/` and `devtools/kb render` run; for a release, CHANGELOG.md has
      `## X.Y.Z` matching `__version__` and says whether callers must re-pin; push main first, then the tag (pre-push checks).
