# The agy shim command line the pool hands back runs in a brand-new process: no host is injected there, so tier-table / host-root lookups blow up
Also-in: pick

## Symptom
- `pool.pick_for` / `claudepool.pick` picks agy-hosted Claude (account id `agy:google`) and hands back
  `Choice.argv = [python, -m, model_accounts.agyshim, …]`. The caller starts that process -> right away the shim's
  `agyleg.claude_model_of` looks up host slot `tiertable` (`HostMissing`) and `agyleg.state_path` looks for the host
  root (`HostRootUnset`), lands in `except`, and because the env from the pool carries `NO_FALLBACK_ENV=1`, it prints a
  `[claude-agy no-fallback] unavailable: …` line (the shim could not decide on its own) and fails on the spot.
- Unit tests were all green: the test process had a fake host injected by `conftest`, and `Choice.argv` was never
  actually started. Hosts without a tier table, such as Gideon, failed every time.

## Root cause
dev-harness's `bin/claude-agy` launcher injects the host before running the shim; the pool's own
`python -m model_accounts.agyshim` has no such step, while the shim's rules assume "the host is there". Things the
picking process could compute (state-file location, agy binary path) were not passed to the child via env.

## Rule
- When picking an agy-style account, compute the state location `agyleg.ENV_STATE` and the agy binary
  `agyleg.BIN_ENV` in the picking process and put them into `Choice.env` (`claudepool._agy_choice`).
- `agyleg.claude_model_of`: when the host has **not** injected `tiertable`, a concrete model id (`claude-…`) is
  returned as-is and anything else returns "" (no guessing); with it injected, the tier table is consulted as before
  (dev-harness behavior unchanged).
- Any "command line for the caller to start" the pool hands back counts as tested only after it has really been run
  in a **fresh child process without an injected host**.

## Locks
- Lock: tests/test_claude_pool.py::test_agy_choice_argv_runs_in_a_fresh_process_without_host

## Source
- 2026-12-06, found in code review round 2; before the fix, both `HostMissing` and `HostRootUnset` were reproduced in a
  fresh child process.
