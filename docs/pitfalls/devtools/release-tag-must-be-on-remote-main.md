# A release tag must sit on the remote main: in a repo where only the tag was pushed, callers' pip install by tag dies at `git rev-parse HEAD`

> Carried over unchanged from the local_llm repo when this repo was created (2026-11-30): same pre-push, same gate.
> The symptom below happened in local_llm.

## Symptom
- 2026-10-25 on friday, local_llm v0.1.0: `pip install "local-llm @ git+ssh://git@github.com/your-github/local_llm.git@v0.1.0"` ->
  `× git rev-parse HEAD did not run successfully … fatal: ambiguous argument 'HEAD': unknown revision` -> `Failed to build 'local-llm'`.
- `git ls-remote` showed `refs/tags/v0.1.0`, but the remote had no branch at all (pushing main was blocked by a gate
  on the caller's side at the time, so only the tag was pushed).

## Root cause
pip first runs `git clone <url>` (without `--branch`) and then `git checkout <tag>`; with no default branch on the
remote the clone has no HEAD, and pip's `rev-parse HEAD` before the checkout fails. GitHub's default branch is the
first branch pushed, so a new repo that only receives a tag always hits this.
The other half of the same shape: a tag pointing at a commit not merged into main means the version callers pin does
not exist on the main line, and the next release from main will "drop" its changes.

## Rule
- Before pushing `vX.Y.Z`, that commit must already be on the remote `main` (or push main in the same push:
  `git push origin <branch>:main vX.Y.Z`).
  Machine gate `devtools/lib/prepush.py::tag_on_main_problems`: the remote main is taken from `refs/heads/main` in the
  same push, otherwise from a live `git ls-remote` (the local `origin/main` is not trusted; it may be stale); if it
  cannot be decided, the push is blocked.
- The other two release rules (tag == `__version__`, CHANGELOG has that section) stay in `release.py`.
- Whether callers must update their pin: write it in the "what callers must do" part of that CHANGELOG section.

## Locks
- Lock: tests/test_devtools_githooks.py::test_pre_push_release_tag_must_be_on_remote_main

## Source
- dev-harness knowledge card `pip-git-tag-install-needs-a-remote-default-branch` (verified 2026-10-25 on friday).
- Since 2026-10-25 the gate on pushing local_llm main has been lifted (dev-harness), and local_llm's own pre-push turned
  "main first, then tag" into a hard gate; this repo inherited it unchanged on 2026-11-30 (dev-harness lifted the gate
  on pushing model_accounts main).
