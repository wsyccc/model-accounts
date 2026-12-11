# Account pool skeleton (model_accounts) -- scope, module map, host injection point, how callers integrate

> This area's spec (the `accounts` area in `devtools/lib/kb.py::AREAS`; the read gate requires reading it in full before changing `host.py` `paths.py` `cli.py` `envout.py` `childenv.py`
> `authalert.py` `credguide.py` `identity.py` `bin/**`). Other areas have their own specs, see `docs/README.md`.

## 1. What it covers

The account pool is the **single source of truth** for "which account to use right now, how much quota it has left, and which one to switch to after a rate limit":

- Claude accounts (subscription accounts / setup-tokens), codex accounts, agy (Antigravity) accounts, each provider's API keys;
- each account's quota / rate-limit state / recovery time;
- the rules for picking and switching accounts (who goes first, who to switch to on a rate limit, what to do when everything is exhausted).

Callers: the dev-harness work side (account switching for dispatch / pods / expert sessions) and the Gideon personal side (decided 2026-11-30: split the pool into its own private repo,
shared by dev-harness and Gideon). **Which model to use does not belong to the pool** (each project manages its own tier table, decided 2026-11-03); the test is "if a different project asked this,
would the answer change? No -> it belongs to the pool" (design doc dev-harness `docs/design/model-accounts.md` §1).

## 2. Status: move step 1 (2026-11-30), step 2, step 3 (2026-12-01)

The dev-harness design doc `docs/design/model-accounts.md` was approved (§12); per §9.2 step 1, the account-pool part of dev-harness `lib/agentkit/`
was moved **verbatim** into this package (dev-harness main `8d97f71d`), module names unchanged (`agentkit.<name>` -> `model_accounts.<name>`), behavior unchanged,
per-machine state file locations unchanged. Only these changes were made (each forced by "the package leaving the dev-harness repo"):

| What changed | Why | Where |
|---|---|---|
| Host root no longer derived by counting up from `__file__` | inside site-packages / a pinned copy, counting up is not any host's root; now provided by the host (env or slot `host_root`), raises if neither | `paths.py` |
| `import machineid` -> slot `machine_name` | `machineid` is a dev-harness module (also tied to `brainsync.plan`) | `token.py::_machine` |
| `tiertable` not moved, fetched via slot `tiertable` | model tiers do not belong to the pool (design §5.1: stays in dev-harness); fetched when used, import time never touches the host | `balance` `tokenhealth` `agyleg` (`codexauto` too before v0.6.1) |
| `agyauto` only half moved | design §5.1 "split": agy output parsing and quota / auth classification belong to the pool; the engine=agy pod half (agy argv, podstate patch handing over claude, install preflight) stays in dev-harness | `agyauto.py` header |
| `atomicio` / `flockwait` / `envfile` moved into `_internal` | three small helpers previously borrowed from dev-harness `lib/` (same implementation) | `_internal/` |

**Step 2 (ledger, shadow writes) is done too** (v0.3.0): every observation also goes into the local pending queue of the NAS ledger, while local files remain the only basis for decisions -- area `ledger`,
spec `docs/design/ledger.md` (including `deploy/ledger/admin.sql`, which the owner runs).
**Step 3 (v0.4.0)**: codex pooling (`codexpool`, `docs/design/codex.md` §7), paid API key registration and entry (`apikeys`),
using gifted credit early (`credit`; both in `docs/design/legs.md` §6–7), ledger schema v2 (`credit` / `collector` tables), quota reporting
(area `quota`, `docs/design/quota.md`).
`codexauto`'s interactive relay / Node supervisor were removed in v0.6.1 (dev-harness switched to a thin wrapper and moved `run_codex` to `lib/codexrun.py`; `docs/design/codex.md` §3).
**Not done yet** (later steps, design §9.2): switching to read the ledger first (after a week of shadow reconciliation), Gideon integration (step 4), removing the dev-harness forwarding layer (step 5). `credguide.py` was also moved whole (by design the Figma
guide will eventually stay in dev-harness; it only assembles text and imports no Figma code).

## 3. Host injection point (`model_accounts.host`) and host root (`model_accounts.paths`)

The pool depends only on the standard library and itself; anything needing a host capability goes through `host.get(<slot>)` (or `host.Lazy(<slot>)`, fetched when used). **The single source of truth for the slot list
= `host.SLOTS`** (each slot's contract for the host is written there); `get` without injection -> `HostMissing` (an `ImportError` subclass), caught by the call site's existing
"import failed" fallback -- so **the host must inject them all**; do not rely on the fallback to silently change the decision logic. Slots added / removed in the move (relative to dev-harness `agentkit.host`):

- **Added** `host_root` (host root), `machine_name` (this machine's name), `tiertable` (the host's tier logic module);
  step 2 added `project_name` (every ledger row records "who saw it": dev-harness / gideon; not injected -> a conspicuous placeholder in the ledger, `ledger.project`);
- step 3 added `secret_put` (the owner's API key entry command `model-accounts api put-key` writes into the host's secret store; dev-harness injects `servicekeys.store_put`);
- **Removed** `model_tiers` (only `tiertable.resolve` used it, and `tiertable` stayed in the host);
- the other slots are unchanged (`pgcli` `sqltext` `notifier` `transient_model_error` `project_dir_name` `ledger_path` `model_route` (unused in the pool since v0.6.1, name kept)
  `reauth_link` `secret_fetch` `quota_observed` `api_ledger` `unreachable_is_failure` `transcript_flow` `text_redact` `fleet_run`).
  The ones design §4.3 marks "remove / rename" (`pgcli` / `secret_fetch` / `api_ledger` / `quota_observed` ...) **stay as they are** in step 2 (the ledger connects via `pgcli` /
  `sqltext`; `api_ledger` / `quota_observed` are still called, the ledger is written separately), until the switch-to-read step.

Host root (where `.env`, `state/`, `bin/account-token` live): env `AGENTKIT_HOST_ROOT` first, then slot `host_root`; neither -> raises
`paths.HostRootUnset` (predicate `paths.py::host_root`; not an `ImportError`, so the "import failed" fallback cannot catch it).
The places that read switches / DB identity (`token.fallback_on`, `tokenstore.switch_on` / `pg_user`, `codexauth.switch_on`) compute the host root outside the try,
and never swallow it as ".env unreadable = off". dev-harness injects its repo root => state file locations are unchanged.
Lock: `tests/test_host_slots.py` (slot list, the three host-root paths, `machine_name`, no module touches the host at import time).

## 4. Module map (each area's spec has the details)

| Area | Modules | Spec |
|---|---|---|
| accounts | `host` `paths` `cli` `poolcli` (implementation of the `codex` / `agy` / `api` / `credit` / `quota` subcommand groups) `envout` (new env handed over only via a 0600 file) `childenv` (strips parent-session leaked variables before starting claude) `authalert` (single auth-alert outlet) `credguide` (step-by-step guide for expiring credentials) `identity` (required login email per account) | this doc |
| claude | `token` `tokenstore` `tokensync` `tokenhealth` `tokencli` `creds` (local 0600 copy of the read-only NAS source of truth) | `docs/design/claude-token.md` |
| codex | `codexauth` `codexstore` `codexsync` `codexrefresh` `codexrejected` `codexcli` `codexquota` `codexauto` `codexpool` + two marker-list json files | `docs/design/codex.md` |
| failover | `ratelimit` `sessionstate` `quotahdr` `probe` `balance` `failover` `carryover` `status` | `docs/design/failover.md` |
| legs | `apileg` `agyleg` `agyshim` `agyauto` (half) `enginecarry` `apikeys` `credit` `agypool` | `docs/design/legs.md` |
| quota | `quotaboard` `windowgate` `voucher` `collect` `statusline` | `docs/design/quota.md` |
| pick | `pool` (the single caller entry: `pick` / `report` / `pick_for` / `finish`) `claudepool` (generic Claude account picking) `taskcost` (enough to finish? estimates, in-flight reservations, samples) `modelorder` (a tool's model order definition) `pickcli` (the `task` / `order` subcommand groups) `plans` (plan and price registry) `taskcalib` (daily calibration summary, correction factors) `calibgate` (hard gate: read the summary before estimating) | `docs/design/pick.md` · `docs/design/pick-calibration.md` |
| ledger | `ledger` (shadow writes + local pending queue) `ledgermirror` (observation -> record) `ledgerdb` (tables, merge, flush, view) `ledgermigrate` `ledgercli` | `docs/design/ledger.md` |
| internal | `_internal/atomicio` `flockwait` `envfile` | each file's header |

`docs/design/<x>.md` files named in code headers that this repo does not have (`account-failover.md` `claude-auth-token.md` `codex-auth-store.md` ...) refer to
the copies in the **dev-harness repo** (the verbatim move kept the original pointers; incident history, measurements and the original decisions live there). This repo's code is authoritative.

## 5. Command line

```bash
bin/model-accounts version          # print this package's version
bin/model-accounts version --json   # {"version": "X.Y.Z"} (callers use it to check the pin)
bin/model-accounts ledger status    # local pending queue of the NAS ledger (step 2; full group in docs/design/ledger.md §7)
bin/model-accounts codex pick --caller owner/codex_auto --print-home   # pick a codex account (step 3; full group in docs/design/codex.md §7)
bin/model-accounts api key-status   # paid keys present? / first 8 of sha (entry via put-key; docs/design/legs.md §6)
bin/model-accounts credit list      # credit per key and "use early or not" (set / clear / sync; docs/design/legs.md §7)
bin/model-accounts task estimate --site dev-harness/pod-launch --category feature --meter claude/subscription --model claude-opus-5-5 --effort high
bin/model-accounts order show --file lib/modelorders.json --site dev-harness/pod-launch   # a tool's model order (task pick / finish, order set: docs/design/pick.md §8)
```

Single source of truth for the entry point: `src/model_accounts/cli.py::build_parser`; adding a subcommand = updating this section in the same commit (docs-sync gate). The pool's operational commands
(`account-token` / `claude-api-leg` / `account-failover status` ...) are, at this step, still dev-harness `bin/` entry points forwarding into this package's modules
(`tokencli.main` / `codexcli.main` / the `main` of `python3 -m model_accounts.balance|ratelimit|probe|childenv`; `codexauto`'s command line was removed in v0.6.1, running it with `-m` = rc 2 + stderr says where to go);
the subcommand groups planned in design §4.2: `ledger` was added in step 2 (the DB-touching ones must run inside a host, `docs/design/ledger.md` §7); step 3 added `codex` (pick / report / status),
`agy` (pick / report, `docs/design/legs.md` §8), `api` (key-status / put-key / clear-limit), `credit` (list / set / clear / sync),
`quota` (board / collect / statusline / statusline-install, `docs/design/quota.md`);
v0.5.0 added `task` (pick / finish / estimate: pick accounts by a tool's model order and judge whether there is enough to finish) and `order` (show / set: a tool's model order definition),
`docs/design/pick.md` §8; v0.6.0 added seed / calibrate / calib-gate / plans under `task` (cold-start seeds, daily calibration summary, the hard gate to read the summary before estimating, plans and prices),
`docs/design/pick-calibration.md`; Claude account views and the token group come in later steps, each recorded in this section when added. Anything needing the host (fetching / entering keys, DB access, local ledgers under the host root) runs from the host's entry point;
host root unknown -> rc 1 with a message to run it inside a host (no stack trace).
Note: run modules as `-m model_accounts.<name>`; never run them by file path or start python inside `src/model_accounts/`: `token.py` would shadow
the standard library `token` (`tokenize` / `inspect` / `traceback` all break with it).

## 6. How callers integrate

- **dev-harness** (decision §12 item 1: a pinned read-only copy): drops a tag's `src/model_accounts/` into its own repo as is, with a lint checking it matches the tag
  byte for byte; `lib/agentkit/<name>.py` become forwarding shims (`sys.modules` pointing to this package's same module objects); `lib/accounts/harnesshost.py` injects all slots per §3.
  Itemized checklist: `docs/integration/dev-harness.md`.
- **Gideon** (step 4): installs the package by tag and writes its own injection. The pin line (same shape as local_llm):

```
model-accounts @ git+ssh://git@github.com/your-github/model_accounts.git@vX.Y.Z  # import: model_accounts
```

- Upgrading = replacing the copy / changing the tag on the pin line; every version has a section in `CHANGELOG.md` stating "what callers need to do".
- Release rules (single source of truth for the version `model_accounts.__version__`, a CHANGELOG section, the tag must be on remote main): `docs/design/dev-gates.md` §4.

## 7. Runtime constraints

- **Standard library only** (`dependencies = []` in `pyproject.toml`); package data (`*.json` marker lists; v0.6.1 removed `codexauto_supervisor.mjs`) ships with the package --
  via `[tool.setuptools.package-data]` in `pyproject.toml` (not registered = not in the wheel; pitfall card `docs/pitfalls/accounts/package-data-must-be-listed.md`,
  locked by `tests/test_package_data.py`).
- **Sources must parse on python 3.9**: dev-harness's account entry points use `python3` on PATH (rusty has system 3.9), and the pinned copy runs on it
  (`requires-python` in `pyproject.toml` governs Gideon, which installs the package). Locked by `tests/test_py_floor.py` (syntax level; it cannot detect 3.10+ stdlib APIs,
  dev-harness's `pyfloor` checks the copy again).
- Decision logic of this area's modules: `envout.py` (env handover), `childenv.py` (`STRIP_EXACT` / `STRIP_PREFIX` / `should_strip`),
  `authalert.py` (dedup location, `deliver`), `credguide.py` (the six `SECTIONS`), `identity.py` (`EXPECTED`) -- their headers are the full text.
