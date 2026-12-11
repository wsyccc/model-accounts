# -*- coding: utf-8 -*-
"""model_accounts -- the account pool: Claude / codex / agy / API key accounts, quotas, and switching (shared by the dev-harness work side and the Gideon personal side).

2026-11-30, account-pool move step 1 (dev-harness repo `docs/design/model-accounts.md` §9.2): the account-pool part of dev-harness `lib/agentkit/` was moved
**verbatim** into this package with module names unchanged (`agentkit.<name>` -> `model_accounts.<name>`), behavior unchanged, per-machine state file locations unchanged (the host root comes from the host,
`model_accounts.paths`). Anything that needs a host capability goes through the injection point `model_accounts.host`; this package depends only on the standard library and itself.
Callers depend on this package pinned by git tag. Navigation: `AGENTS.md` at the repo root; read `REVIEW_GUIDE.md` before changing code; write `CHANGELOG.md` for every release.
Module areas and specs: `docs/README.md` (knowledge-base index).

## Legacy import paths (dev-harness side)
dev-harness's `lib/agentkit/<name>.py`, `lib/accounts/<name>.py`, `lib/codexauto.py`, `lib/codexquota.py` are forwarding shims: they point the old names in `sys.modules`
at **the same module objects** of this package => monkeypatching still hits the real implementation. The shims are maintained by dev-harness (not this repo).
"""
__version__ = "0.6.2"
