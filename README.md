# model-accounts

A shared **account pool for LLM coding agents**. It manages Claude subscriptions, Codex (ChatGPT) logins, Gemini and
hosted Opus via the Antigravity `agy` CLI, and paid API keys. For every call it decides **which account runs which
model**. It tracks quota windows, cooldowns, reserve lines and credentials, and estimates from history whether an
account has enough quota left to *finish* the task. When a rate limit hits, it fails over to the next account and
takes the conversation with it.

Two separate systems consume it, each pinning a git tag: a multi-agent **dev harness** (headless coding "pods",
review loops, PR automation) and a **personal assistant** (home automation, calendar, NAS). Both run unattended on
several machines and share the same handful of accounts. Before this package existed, each had its own copy of
"switch account / fall back to API" logic. Now one governed implementation does the job: ~22k lines of
standard-library Python, ~890 tests and a PostgreSQL ledger.

> Names, emails, hosts and quota numbers in this public copy are placeholders.

## At a glance

| | |
|---|---|
| Language | Python (65 package modules, 74 test files, ~29 dev-tool scripts); POSIX `sh` for thin git-hook shims; one SQL admin script |
| Size | ~22.5k lines in `src/model_accounts/`, ~14k lines of tests, ~5.8k lines of dev tooling, ~2.8k lines of design docs |
| Tests | ~890 collected (739 `def test_` functions plus parametrization), run with `pytest -n 4` |
| Mutation specs | 192 recorded mutations in `devtools/mutation-specs/*.json` |
| Runtime dependencies | **none**: standard library only (`dependencies = []` in `pyproject.toml`) |
| Dev dependencies | `pytest`, `pytest-xdist`, `pytest-timeout` |
| Python | developed on 3.12+; runtime sources must still **parse on 3.9** (one host runs an old system Python, locked by `tests/test_py_floor.py`) |
| Platforms | macOS and Linux hosts; state in local files plus a PostgreSQL ledger on a NAS |
| Version | `0.6.2` (`src/model_accounts/__init__.py`), released by tag, with notes in `CHANGELOG.md` |

## The problem

Autonomous coding agents running around the clock on a few subscription accounts fail in quiet ways:

- **Rate limits look like every other failure.** A real 5h/7d quota hit, a transient 529 "overloaded", an expired
  OAuth token and a Cloudflare 403 block page can all show up as "the CLI exited non-zero". Treat them the same and
  you either cool down a healthy account over a transient error, or loop forever on a dead one.
- **"Has quota" is not a boolean.** Probes fail. If "could not read" collapses into "0% used", the scheduler gives
  a nearly exhausted account a 2-hour task, and the task dies halfway.
- **Switching accounts loses work** unless the session transcript moves too.
- **Several machines and two systems compete** for the same accounts. They must not ping-pong or double-book.
- **The owner keeps some quota for personal use.** For example, automation must stop using the main account once
  its weekly usage reaches 90%.
- **Paid API keys come last.** The exception is promotional credit that is about to expire: spend it first.

## Architecture

```mermaid
flowchart LR
    subgraph Callers["Callers (pin a git tag)"]
      H[dev harness<br/>pods / reviewer / watcher]
      G[personal assistant<br/>runner]
    end
    H & G -->|"Task + model order"| P[pool.pick_for]
    P --> MO[modelorder<br/>model order per call site]
    P --> TC[taskcost<br/>estimate need from history]
    P --> RS[reserve<br/>owner's reserve lines]
    P --> CP[claudepool]
    P --> XP[codexpool]
    P --> AP[agypool]
    P --> KEY[apikeys + credit<br/>paid tier]
    CP --> APL[apileg / agyleg + agyshim]
    CP & XP & AP --> PR[quotahdr / codexquota / probe<br/>read live quota windows]
    CP & XP & AP --> RL[ratelimit / sessionstate<br/>classify failures]
    P -->|"Ticket / Wait / Undefined / External"| H & G
    H & G -->|"finish(ticket, outcome, usage)"| F[pool.finish]
    F --> TC
    F --> LG[(ledger outbox → PostgreSQL)]
    COL[collect / windowgate / voucher<br/>scheduled quota tick] --> LG
    LG --> QB[quotaboard / statusline]
```

```mermaid
flowchart TB
    subgraph pkg["model_accounts (stdlib only)"]
      HOST[host<br/>named injection slots]
      CORE[pool · modelorder · taskcost · reserve · plans · credit]
      FAM[claudepool · codexpool · agypool · apileg · agyleg]
      CLS[ratelimit · sessionstate · failover · carryover · enginecarry]
      CRED[tokenstore · codexstore · codexrefresh · identity · authalert · envout]
      LED[ledger · ledgermirror · ledgerdb · ledgermigrate]
    end
    DH[dev harness host impl] -->|register slots| HOST
    GA[assistant host impl] -->|register slots| HOST
    TF[tests/fakehost.py] -->|register slots| HOST
    HOST -.->|pgcli / sqltext / notifier / secret_fetch / ...| CORE & FAM & CRED & LED
```

**Host injection instead of imports.** The package never imports its callers. Everything host-specific goes through
one injection point, `model_accounts.host`, which has a fixed list of named slots (`SLOTS`, locked by
`tests/test_host_slots.py`). That covers the PostgreSQL client, the notifier, the secret store, the host root, the
redaction function and the transient-error predicate. Each caller registers its implementations at startup, and the
tests register `tests/fakehost.py`. Calling a slot that was never injected raises `HostMissing` instead of guessing.

### The life of a request

The caller declares *which models, in which order* for each call site. The pool decides *which account* serves each
model:

```python
task   = pool.Task(site="harness/pod-launch", category="feature", size="M", id="1234")
order  = modelorder.resolve(modelorder.load(defs_file), task.site, task.category)
ticket = pool.pick_for(task, order, caller=task.site, claude={...})
# Ticket    -> run it (env handed over via a 0600 file, never argv/stdout)
# Wait      -> nothing fits; .until = earliest reset, .reasons = why each account was rejected
# Undefined -> this call site has no model order: ask the owner, never guess a default
# External  -> this slot is a local model; the caller runs it itself
pool.finish(ticket, pool.classify_output(tail, rc=rc, account=...), usage={...})
```

1. **Resolve the order.** `modelorder` maps the call site and category to an ordered list of `Candidate(model,
   effort, tiers)`. The family comes from the model-id prefix (`claude-`, `gpt-`/`codex-`, `gemini-`, `local:`), and
   an unknown prefix is an error.
2. **Walk the tiers.** `FAMILY_TIERS` defines the ladder for one model. For Claude: subscription, then agy-hosted
   copy of the same model, then paid key. For Codex: subscription, then paid key.
3. **Hard filters.** The family picker drops accounts that are cooling down, rate-limited, missing a token, logged
   out, disabled, or past their reserve line.
4. **Quota fit.** The pool reads live windows, subtracts the estimated claims of tasks already in flight, and
   compares the rest with this task's estimated `need` (see below).
5. **Hand out.** The result is a `Ticket` (env written to a 0600 file by `envout`) or a `Wait` that gives the reason
   each account was rejected.
6. **Finish.** `finish` reports the outcome to the account's family (cooldown, evidence, key accounting) and re-reads
   the windows. The before/after delta becomes a sample that calibrates future estimates. Every observation is also
   shadow-written to the ledger.

Callers never write their own "switch account / fall back to API" branches. On a rate limit they call `finish` with
the outcome, then call `pick_for` again with the same task id, and the pool continues down the same order.

## Data model

| Concept | Where | Notes |
|---|---|---|
| **Account** | `(family, name)`, e.g. `claude:claude`, `claude:claude_all`, `codex:codex_a`, agy logins, `claude-api:claude` | Families: Claude subscription, Codex login, agy (Gemini plus hosted Opus), paid API key |
| **Candidate** | `modelorder.Candidate(model, effort, tiers)` | One concrete model plus reasoning effort |
| **Tier ladder** | `modelorder.FAMILY_TIERS` | `claude: subscription → agy → paid`; `codex: subscription → paid` |
| **Quota window** | `5h`, `7d`, per-model `7d_<model>`, Codex limit groups, agy quota groups | Read from `anthropic-ratelimit-unified-*` headers, Codex `account/rateLimits/read`, agy `/usage` |
| **Quota state** | `has quota` / `exhausted` / `unknown` | Three states, never collapsed into a bool. Unknown is displayed as "unknown", never as 0 or 100 |
| **Cooldown** | per account, until a reset instant | Server-given `resetsAt` first. Banners are parsed in their own timezone. Backoff only when nothing is readable |
| **Reserve line** | `reserve.RESERVES`: account → window → % | At or above the line, automation cannot use the account. The owner's interactive session can opt out |
| **Plan / price** | `plans.PLANS`, `plans.PRICES` | Plan multipliers and official list prices, so token counts convert into "API-equivalent USD" |
| **Credit lot** | ledger table `credit`, `credit.judge` | Balance per paid-key lot, gift vs. paid, expiry |
| **Sample** | `taskcost` state | A finished task's before/after window readings plus tokens, keyed by site × category × size × meter × model × effort |
| **In-flight claim** | local `taskcost` state | Estimated usage of tasks still running, subtracted before judging the next one |
| **Ledger rows** | `ledgerdb.init_sql` | `limit_obs`, `limit_state`, `quota_reading`, `usage`, `event`, `credit`, `collector`, `schema_version` |

## The picking algorithm (`pool.pick_for`)

For each slot in the caller's model order:

1. No order gives `Undefined`. A `local:` slot gives `External`.
2. For each account tier of that model, the family picker (`claudepool` / `codexpool` / `agypool`) applies the hard
   filters.
3. For the chosen account, the pool reads its **metered windows**, subtracts the estimated claims of other in-flight
   tasks, and compares what is left with this task's estimated `need`:
   - `need` comes from history (`taskcost.estimate`). The estimator walks the hierarchy site×category×size →
     site×category → site → any site, always for the same meter×model×effort, and stops at the first level with
     `MIN_SAMPLES`. It takes the 0.8 quantile (`QUANTILE`) and raises it to the size of any *truncated* sample (a
     task that died halfway used *at least* that much). With sparse data it uses the maximum observed. With no data,
     only windows that are already full block the task.
   - Time to reset counts. Only the part of `need` spent *before* the window resets has to fit
     (`front = need × min(1, ttr / duration)`).
   - If any window provably cannot fit `need`, the account is not enough. If a window has an estimate but no
     reading, the result is **undecidable**.
4. If the account is not enough, the pool records the reason (e.g. "5h has 12% left, estimate 30% (P80 of 6 similar
   tasks)"), skips the account, and tries the next account, then the next tier, then the next model.
5. If the result is undecidable, the pool sends one **fresh probe** (a minimal request). If the answer is still
   unknown, it notes the account and keeps walking. It hands out that account (`blind=True`) only if nothing
   decidable fits. **Paid keys are never chosen ahead of an undecidable subscription account**, because a flaky probe
   must not cost money.
6. Paid keys have no windows. They pass a credit/budget gate instead, with the token estimate converted to dollars.
   Promotional credit close to expiry is moved ahead of subscriptions.
7. If nothing fits, the result is `Wait(until=earliest cooldown end or window reset, reasons=…)`. The pool never
   silently downgrades the model or the effort.

Two extra rules apply to resumed sessions (`claudepool.session_of`). An agy session can only resume on agy. A Claude
session whose transcript exists under only one subscription account goes to that account first, when it has quota.

## Failover invariants (`failover`, `ratelimit`, `carryover`, `enginecarry`)

1. **A real limit, a transient overload and an auth failure are three separate verdicts.** `ratelimit` has
   `is_rate_limited`, `is_transient_overload` (529/503: wait, *do not switch*), `is_auth_failure` and
   `is_cloudflare_block`. A Cloudflare 403 page counts as transient and is checked *before* the auth rules
   (`docs/pitfalls/failover/cloudflare-403-is-not-auth-failure.md`). `should_failover` is deliberately equal to
   `is_rate_limited` only.
2. **Quota is three-state**, and the wording matches how strong the evidence is (`status`).
3. **No ping-pong.** An account that was just switched away from is not switched back to before its window resets.
   `apply_switch` enforces this in code.
4. **Switching keeps context.** The JSONL transcript is copied into the new account's config dir under the
   realpath-encoded project dir, so `--resume` continues. This was verified by experiment: the resumed session
   remembered a passphrase said under the other account. If the copy fails, the switch still happens. Between engines
   (Claude ↔ agy) a transcript can't be copied, because agy stores sessions as schema-less protobuf in SQLite.
   Instead, `enginecarry` renders a digest (the opening task or last compaction summary, plus recent exchanges) into
   the new session.
5. **Reset times come from the server first.** `sessionstate` reads `quotaLimits.resetsAt` from the synthetic
   rate-limit record that Claude Code writes into its transcript. Only when that is missing does it parse the banner
   clock time, in the banner's own timezone. Waiting therefore costs zero probe requests.

## Tech stack

| Technology | How it is used here |
|---|---|
| **Python, standard library only** | All runtime code. No third-party runtime dependencies, so callers that install by tag never pull in transitive packages. Marker tables ship as package data (`*.json`, locked by `tests/test_package_data.py`) |
| **setuptools + git tags** | `pyproject.toml` packaging with a dynamic `__version__`. Consumers install `model-accounts @ git+ssh://…@vX.Y.Z`. Pre-push checks that the tag matches `__version__` and `CHANGELOG.md` and sits on remote `main` |
| **PostgreSQL** | The ledger (schema `model_accounts`). Observations are append-only, current state is recomputed under a transaction-level advisory lock, upserts use `ON CONFLICT … GREATEST(...)`, and there is an additive schema-version table. The DB is reached through a host-injected `psql` client (`pgcli` slot). `deploy/ledger/admin.sql` is the idempotent one-time admin step (schema, owner, `REVOKE … FROM PUBLIC`, read-only role grant) |
| **JSONL local outbox** | `ledger.shadow(...)` appends every observation to `outbox.jsonl`. A timer runs `ledger flush` into PostgreSQL, so the hot path never opens a DB connection. Records the DB schema can't accept yet are parked in `held.jsonl`, not dropped |
| **Anthropic Messages API headers** | `quotahdr` sends one `max_tokens=1` request and reads `anthropic-ratelimit-unified-5h/7d-*` (utilization, status, reset). Success and 429 responses both carry them |
| **Claude Code CLI** | Child-process env stripping (`childenv`), transcript parsing (`sessionstate`), transcript carry-over (`carryover`), setup-token storage, health checks and per-machine sync (`tokenstore`, `tokenhealth`, `tokensync`) |
| **Codex CLI / `codex app-server`** | Zero-token quota reads over stdio JSON-RPC (`account/rateLimits/read`), reset-voucher redemption (`voucher`), one refresher per account holding a lease on the refresh token (`codexstore`, `codexrefresh`), self-healing after a runtime 401 (`codexrejected`) |
| **Antigravity `agy` CLI (Gemini + hosted Opus)** | `agyleg` routes Claude-shaped calls to agy. `agyshim` is a claude-shaped shim that translates argv and stream-json both ways. `agyauto` classifies quota and auth failures from JSON marker tables. Exhaustion is tracked per quota group |
| **Claude Code hooks** | `.claude/settings.json` wires `PreToolUse` hooks (`devtools/hooks/read_gate.py`, `bash_gate.py`). `calibgate` is a hook that callers install to force estimating agents to read the calibration summary first |
| **git hooks** | `githooks/pre-commit`, `commit-msg`, `pre-push`: thin `sh` shims that dispatch to `devtools/lib/githookcli.py` |
| **pytest + pytest-xdist + pytest-timeout** | Parallel suite (`-n 4`) with a network seal in `conftest.py`, replay fixtures (`tests/fixtures/quota_headers/`) and an opt-in throwaway PostgreSQL cluster (`tests/pgtmp.py`) |
| **Mutation testing (in-house)** | `devtools/mutate` copies the repo into a sandbox, re-injects each recorded bug, and requires the named tests to go red |
| **Bark push** | `authalert` is the single outlet for auth alerts to the owner's phone, with copy-pasteable fix commands (`credguide`) |

## Highlights

### Shared AI tooling platform

- **One pool, two consumers, zero forks.** REVIEW_GUIDE Rule 4 says accounts, quotas, rate-limit state and failover
  rules live only in this package. The dev harness and the assistant install it by tag (`docs/integration/
  dev-harness.md`, `docs/integration/gideon.md`), and where they differ, the difference is an API parameter, not
  forked code.
- **Host injection boundary** (`src/model_accounts/host.py`). The pool knows nothing about where its callers keep
  state, how they alert or how they reach the DB, so the same wheel runs under both systems and under a fake host
  in tests.
- **Uniform caller contract** (`src/model_accounts/pool.py`). `pick_for` / `finish` / `classify_output`, with four
  typed outcomes (`Ticket`, `Wait`, `Undefined`, `External`). A call site with no declared model order gets
  `Undefined`, which makes it ask the owner instead of silently using some default model.
- **Cross-engine legs.** `apileg` (paid Claude API), `agyleg` + `agyshim` (agy-hosted models behind a claude-shaped
  CLI) and `enginecarry` let a caller that only knows how to run `claude` move across engines without changing its
  parsing or rate-limit logic.

### Cost governance and data-informed decisions

- **Reserve lines** (`src/model_accounts/reserve.py`). Example: when any weekly axis of the main account reaches 90%,
  automation stops using it and the rest is kept for the owner. A second subscription has no line and may be used up.
- **Paid key last** (`pool.pick_for`, decision D1). The tier ladder puts keys after subscriptions, and an undecidable
  subscription account is tried before any key. A flaky quota probe never turns into spend.
- **Spend expiring gifts first** (`src/model_accounts/credit.py`). A gifted credit lot near expiry (monthly < 7 days,
  yearly < 30 days) that, at the last two weeks' usage rate, would still have money left at expiry moves ahead of
  subscriptions. Early spending stops once only max(10% of the lot, $2) remains. It is also disabled when the local
  balance mirror is stale, because "undecidable" must not look like "yes".
- **Reset vouchers** (`src/model_accounts/voucher.py`). A redeemed Codex voucher restarts both windows from the
  moment of redemption, so it is worth the most when usage is highest. `voucher.decide` redeems when the account is at
  its limit, past the reserve line, or about to lose the voucher, then verifies by re-reading the quota and notifies
  the owner.
- **Task-aware estimation that calibrates itself** (`taskcost`, `taskcalib`, `calibgate`). Samples store
  before/after window readings and tokens. `plans.PRICES` folds models and token kinds into one "API-equivalent USD"
  unit. A daily summary pairs estimates with actual use and tags why they missed. A Claude Code hook (`calibgate`)
  blocks any agent from submitting an estimate until it has read the latest summary in full.
- **Quota telemetry without burning quota.** `collect` runs a 2-minute tick. Codex is read with zero tokens via
  JSON-RPC, agy `/usage` is checked to have `num_turns == 0`, and Claude is probed only when `windowgate` allows it,
  because a probe could *open* a window the owner did not want opened. The results feed `quotaboard` and
  `statusline`.
- **PostgreSQL ledger with order-independent merges** (`ledgerdb.py`, `tests/test_ledger_pg.py`). Several machines
  flush in any order. `limit_state` is recomputed from the full observation log (newest clear wins over older
  limits, a credential change voids old state, the latest "until" wins), so the result depends only on the *set* of
  observations. The pitfall that forced this design is recorded in `docs/pitfalls/ledger/limit-state-must-not-merge-
  in-place.md`.

### LLMs in production

- **Provider-specific window realities.** Claude 5h/7d plus per-model weekly axes, read from response headers
  (`quotahdr`). Max accounts may have no 5h window, which is recorded as "unreadable + reason", never as 0. Codex has
  multiple limit groups. agy has separate quota groups (`claude_gpt` vs. `gemini`): hitting the Gemini limit must not
  block hosted Opus (`docs/pitfalls/legs/agy-quota-groups-are-separate.md`).
- **Error classification learned from incidents** (`src/model_accounts/ratelimit.py`). A missed `529 Overloaded` once
  counted as a real failed round five times in a row. Bare words like "429" or "overloaded" in agent-written prose are
  *not* treated as limits. The structured transcript record beats the banner text.
- **Failover that keeps the conversation** (`carryover`, `enginecarry`, `failover`). See the invariants above.
- **Credential lifecycle.** Codex has a single refresher per account (lease in the credential store) and an immediate
  forced refresh when a 401 shows up at runtime (`codexrejected`). `identity` checks the login email of each account,
  after an incident where two "different" accounts were logged into the same identity and switching between them
  changed nothing.
- **Secrets never reach stdout** (`src/model_accounts/envout.py`). Child env goes into a 0600 file. An agent's Bash
  tool reads a pipe, not a tty, so "refuse when a tty is attached" would not have protected the transcript. Key
  plaintext lives only in memory and in the child's env. Logs and ledger rows show only the first 8 hex characters of
  its sha256 (`apikeys`).

### Guardrails, enforced in code

- **Read gate** (`devtools/hooks/read_gate.py`, rules in `devtools/lib/readgate.py` and `kb.py`). Before an agent
  writes to `src/`, `tests/`, `devtools/` etc., it must have read in full `REVIEW_GUIDE.md`, the knowledge-base index,
  the index of the area it is touching, and that area's design doc. `head` or `grep` do not count as reading.
- **Bash gate** (`devtools/hooks/bash_gate.py`, built on a real shell lexer `devtools/lib/shelllex.py`). It refuses
  `--no-verify` and other hook bypasses (`gatebypass.py`), test output piped into a command that eats the exit code
  (`pipeverdict.py`), killing processes by name (`procident.py`), and backticks in prose (`shellprose.py`).
- **Git hooks.** Pre-push runs the full suite against the *pushed tree* (a `git archive` copy, not the worktree) and
  blocks when it can't decide (e.g. `.venv` missing). Commit-msg enforces "behaviour change ⇒ design doc change", with
  an explicit `Docs-Sync: n/a — <reason>` trailer as the only exception.
- **Network-sealed tests** (`tests/conftest.py`). Every outbound socket except loopback and unix sockets raises.
  Real account env vars are stripped, and every quota request is pointed at a "refuse" fixture.

### Standards and documentation

- **Rules as code.** Rule 1 of `REVIEW_GUIDE.md` says any decision that "could come out differently on another run"
  becomes deterministic Python plus tests, and docs only point to it. Rule 3 says a missing config key raises instead
  of falling back to a silent default.
- **Doc/code parity lints.** CLI flags and defaults in `docs/` must match `argparse` and the constants
  (`tests/test_doc_flag_parity.py`, `tests/test_doc_default_parity.py`). Doc layers have size caps
  (`tests/test_doc_layers.py`). The generated knowledge-base index must not be stale (`tests/test_kb.py`).
- **Pitfall cards** (`docs/pitfalls/<area>/*.md`). Each one names the test that locks it (`tests/test_pitfalls_index.py`).
- **"Name the Break" tests.** Lock tests say in their docstring which regression turns them red, and the mutation
  specs prove it.

## Engineering practices

- **Testing.** ~890 tests across 74 files. Pure-function cores (`decide`, `judge`, `estimate`) are tested directly,
  and IO is pushed to the edges. Quota-header behaviour is replayed from recorded fixtures. Real-SQL ledger tests
  start a throwaway local PostgreSQL cluster on a unix socket (`tests/pgtmp.py`) when `MODEL_ACCOUNTS_PG_TESTS=1` and
  skip otherwise.
- **Mutation testing.** `devtools/mutate <spec>` gives each mutation one of four verdicts: `red` (good), `no-teeth`,
  `expect-miss` or `error`. It always mutates a sandbox copy, never the worktree.
- **Python floor.** Runtime sources must parse with `ast.parse(feature_version=(3, 9))`.
- **Atomic, locked state.** Shared helpers in `src/model_accounts/_internal/`: atomic writes (`atomicio`, plus a lint
  in `devtools/lib/atomicwritelint.py`), lock acquisition with a timeout (`flockwait`), and the host `.env` reader.
- **Releases.** Every `vX.Y.Z` tag needs a matching `CHANGELOG.md` section that says what callers must do (re-pin,
  config changes), checked by `tests/test_release.py` and by pre-push.

## Repo map

```
src/model_accounts/   the package: pool, modelorder, taskcost, reserve, credit, claude/codex/agy pools, legs, failover, ledger, CLI
src/model_accounts/_internal/   atomic writes, lock with timeout, .env reader
bin/model-accounts    CLI entry point, runs straight from a checkout
tests/                full suite + fake host + replay fixtures + throwaway PostgreSQL helper
docs/design/          one design doc per area (accounts, pick, pick-calibration, failover, quota, ledger, legs, codex, claude-token, dev-gates, doc-layers)
docs/pitfalls/        reusable pitfall cards, each locked by a test
docs/integration/     how the dev harness and the assistant wire the pool in
devtools/             agent hooks (read/bash gates), lints, knowledge-base renderer, mutation testing, dev setup
githooks/             pre-commit / commit-msg / pre-push shims
deploy/ledger/        one-time admin SQL for the ledger schema
```

## Getting started

Runs offline. The test suite needs no accounts, network or database:

```bash
python3.12 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt   # or: devtools/setup-dev
PYTHONPATH=src .venv/bin/python -m pytest -q -n 4
bin/model-accounts version --json
bin/model-accounts task estimate --site harness/pod-launch --category feature \
    --meter claude/subscription --model claude-opus-5-5 --effort high
```

Use it as a library (stdlib only, no third-party dependencies), pinned by git tag:

```bash
pip install "model-accounts @ git+https://github.com/wsyccc/model-accounts.git@v0.6.2"   # import model_accounts
```

Installing by tag over https only works while the GitHub repo is public; if it is still private you need read access
to it (a GitHub account with access and a credential helper or token), otherwise pip fails at `git clone`.

Hook tests that build a throwaway repo expect the `.venv` that `devtools/setup-dev` creates. To include the
real-SQL ledger tests, set `MODEL_ACCOUNTS_PG_TESTS=1` with a local PostgreSQL install available.

Needs real infrastructure: anything that probes accounts, reads credentials, or flushes the ledger needs a host to
inject its slots (credential store, PostgreSQL client, state root, notifier). Run standalone, those commands say
what is missing and exit 1.

## Design decisions and trade-offs

- **Host injection over a plugin framework.** A flat dict of named slots is less elegant than interfaces, but it is
  stdlib-only, grep-able, and fails loudly (`HostMissing`) at the first call that needs a missing slot.
- **Three-state quota instead of a bool.** "Unknown" leads to a fresh probe or a deferred `blind` hand-out, never to
  "enough". The cost is more branches. The benefit is that a broken probe can't send a 2-hour task to an exhausted
  account, or spend money on a key.
- **Quantile estimates from history, not a model.** A P80 over similar tasks, a hierarchy that backs off from
  specific to general, and truncated samples as lower bounds are simple and explainable: the `Wait.reasons` string
  quotes the evidence. A daily calibration loop corrects the bias, at the cost of a cold start where only full windows
  block.
- **Shadow-write ledger with a local outbox.** The hot path stays on local files and the DB can be down. Choosing an
  append-only observation log with recomputation over in-place merges costs storage and pruning logic, and buys
  order-independence across machines.
- **No silent downgrade.** When nothing fits, the pool returns `Wait` with a time instead of quietly switching to a
  cheaper model or a lower effort. Callers get slower but predictable behaviour.
- **Gates in code, not prose.** Agent-facing rules (read before writing, never skip hooks, docs move with behaviour)
  are hooks and lints with explicit escape hatches. They are maintained like any other code and tested, including
  under mutation.

## Related repos

- [gideon-assistant](https://github.com/wsyccc/gideon-assistant): the personal assistant, which consumes
  model-accounts and local-llm.
- [agent-dev-harness](https://github.com/wsyccc/agent-dev-harness): the generic extraction of the dev pipeline (pods,
  dispatch, review loops), the other consumer of this pool. Its ideas also run Gideon's own dispatch.
- [model-accounts](https://github.com/wsyccc/model-accounts): this repo.
- [local-llm](https://github.com/wsyccc/local-llm): the local model service and client that the assistant uses next to
  the cloud accounts managed here.
