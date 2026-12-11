# model-accounts

A shared **account pool for LLM coding agents**: Claude subscriptions, Codex (ChatGPT) logins, Gemini via the
`agy` CLI, and paid API keys. It tracks quota windows, cooldowns, reserve lines and credentials, estimates whether
an account has enough quota left to *finish* a given task, picks the account, and fails over to the next one when a
rate limit hits, carrying the conversation along.

It is a standard-library-only Python package (no runtime dependencies), consumed by two independent systems that
pin it by git tag: a multi-agent **dev harness** (headless coding "pods", review loops, PR automation) and a
**personal assistant** (home automation / calendar / NAS). Both run unattended on several machines and share the
same handful of accounts.

> Names, emails, hosts and quota numbers in this public copy are placeholders.

## The problem

Running autonomous coding agents around the clock on a few subscription accounts goes wrong in quiet ways:

- **Rate limits look like everything else.** A real 5h/7d quota hit, a transient 529 "overloaded", an expired
  OAuth token and a Cloudflare 403 block page can all surface as "the CLI exited non-zero". Treating them the same
  either burns a healthy account (cooldown on a transient error) or loops forever on a dead one.
- **"Has quota" is not a boolean.** Probes fail. If "could not read" collapses into "0% used", the scheduler hands
  a nearly-exhausted account a 2-hour task that dies halfway.
- **Switching accounts loses work** unless the session transcript moves with it.
- **Several machines and two systems compete** for the same accounts; they must not ping-pong or double-book.
- **The owner keeps some quota for their own use** (e.g. no automated use of the main account above 90% weekly usage).
- **Paid API keys are the last resort**, except promotional credit that is about to expire (use that first).

## Design at a glance

```mermaid
flowchart LR
    subgraph Callers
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
    P --> KEY[apikeys + credit]
    CP & XP & AP --> PR[probe / quotahdr<br/>read live quota windows]
    CP & XP & AP --> RL[ratelimit / sessionstate<br/>classify failures]
    P -->|"Ticket / Wait / Undefined / External"| H & G
    H & G -->|"finish(ticket, outcome, usage)"| F[pool.finish]
    F --> TC
    F --> LG[(ledger<br/>Postgres, shadow-write via local outbox)]
    QB[quotaboard / collect] --> LG
```

**Host injection instead of imports.** The package never imports its callers. Anything host-specific (where state
lives, how to send an alert, the model-tier table, the DB client) goes through a single injection point,
`model_accounts.host`, with named slots. Each caller registers its implementation at startup; tests use
`tests/fakehost.py`.

**Caller contract (three calls).** A tool declares *which models, in which order* for each call site; the pool
decides *which account* to use for each model:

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

Callers never write their own "switch account / fall back to API" branches. On a rate limit they call `finish`
with the outcome and call `pick_for` again with the same task id; the pool continues down the same order.

## Data model

| Concept | Where | Notes |
|---|---|---|
| **Account** | `(family, name)`, e.g. `claude:claude`, `claude:claude_all`, `codex:codex`, `codex:codex_a`, `codex:codex_b`, agy logins, API keys | Families: Claude subscription, Codex login, agy (Gemini + hosted Opus), paid API key |
| **Candidate** | `modelorder.Candidate(model, effort, tiers)` | One *concrete* model + reasoning effort. Family is derived from the model id prefix (`claude-`, `gpt-`/`codex-`, `gemini-`, `local:`); an unknown prefix is an error, not a guess |
| **Tier ladder** | `modelorder.FAMILY_TIERS` | Within one model: subscription → agy-hosted same model → API key (Claude); subscription → key (Codex) |
| **Quota window** | `5h`, `7d`, per-model `7d_<model>`, Codex limit groups | Read from response headers (`anthropic-ratelimit-unified-*`), the Codex rate-limit endpoint, agy `/usage` |
| **Quota state** | `has quota` / `exhausted` / `unknown` | Three states, never collapsed to a bool; unknown is shown as "unknown", never 0 or 100 |
| **Cooldown** | per account, until a reset instant | Prefers the server-given `resetsAt`; parses banners *in their own timezone*; backs off only when nothing is readable |
| **Reserve line** | `reserve.RESERVES`: account → window → % | At or above the line the account is unavailable *to automation*; the owner's interactive session can opt out |
| **Plan / price** | `plans` | Subscription multipliers and list prices, so token estimates convert across accounts |
| **Sample** | `taskcost` state | One finished task: before/after window readings + tokens actually used, keyed by site × category × size × meter × model × effort |
| **In-flight claim** | local `taskcost` state | Estimated usage of running tasks, subtracted before judging the next one |
| **Ledger rows** | `ledgerdb.init_sql` | `limit_state`, `quota_reading`, decision shadow rows; merge rules make flush order irrelevant |

## The picking algorithm (`pool.pick_for`)

For each slot in the caller's model order:

1. No order → `Undefined`. A `local:` slot → `External`.
2. For each account tier of that model, the family picker (`claudepool` / `codexpool` / `agypool`) applies the hard
   filters: cooldown, rate limit, missing token, not logged in, key disabled, reserve line reached.
3. For the chosen account, read its **metered windows** now, subtract other in-flight tasks' estimated claims, and
   compare with this task's estimated `need`:
   - `need` comes from history (`taskcost.estimate`): the first level of the hierarchy with enough samples
     (site×category×size → site×category → site → any site, always for the same meter×model×effort), taking a
     quantile, floored by *truncated* samples (a task that died halfway spent *at least* that much).
     Sparse data falls back to the maximum observed; with no data at all, only windows that are already full block.
   - Time to reset matters: only the share of `need` consumed *before* the window resets has to fit
     (`front = need × min(1, ttr / duration)`).
   - Any window that is provably insufficient → not enough. Otherwise, a window with an estimate but no reading
     → **undecidable**.
4. Not enough → record the reason ("5h has 12% left, estimate 30% (P80 of 6 similar tasks)"), avoid this account,
   try the next account, then the next tier, then the next model.
5. Undecidable → **probe fresh** once (a minimal request). Still unknown → remember it and keep walking; hand it out
   (`blind=True`) only if nothing decidable fits. Paid keys are never chosen ahead of an undecidable subscription
   account (a flaky probe must not cost money).
6. Paid keys have no windows: they pass a credit/budget gate, with the token estimate converted to dollars.
   Promotional credit that expires soon is promoted ahead of subscriptions.
7. Nothing fits → `Wait(until=earliest cooldown end or window reset, reasons=…)`. No silent downgrade of model or
   effort, ever.

`finish` reports the outcome to the family (cooldown, evidence, key accounting), reads the windows again and stores
the delta as a sample, so estimates calibrate themselves. A daily calibration summary (`taskcalib`) is generated,
and a hook gate (`calibgate`) makes an agent session read it before it may produce estimates.

## Failover invariants (`failover`, `ratelimit`, `carryover`)

1. **Real limit ≠ transient overload ≠ auth failure.** Three separate verdicts; a Cloudflare 403 block page is
   transient and is checked *before* the auth rules.
2. **Three-state quota**, with wording that matches the strength of the evidence.
3. **No ping-pong**: an account that was just switched away from is not switched back to before its window resets.
4. **Switching keeps context**: the session transcript is moved into the new account's config dir (using the
   realpath-encoded project dir, a real-world pitfall), so `--resume` continues. If moving fails, the switch still
   happens.
5. **Reset time from the server** first; banner clock times are parsed in the banner's own timezone.

## Other pieces

- **Credentials**: Claude setup-tokens and Codex auth stored centrally, pulled by each machine, with a single
  refresher per Codex account; a daily health check; alerts with copy-pasteable fix commands
  (`tokencli`, `codexcli`, `codexrefresh`, `authalert`, `credguide`). Login identity is checked against an expected
  email per account (`identity`), so two "different" accounts can't silently share one quota.
- **Quota board** (`quotaboard`, `collect`, `statusline`): one JSON board per account/window with staleness, reserve
  markers, and a status-line fallback reporter.
- **Ledger** (`ledger`, `ledgerdb`, `ledgermirror`): every observation is shadow-written to a local outbox; a timer
  flushes it to Postgres. The DB is never touched on the hot path. Merge rules are order-independent.
- **Engine carry-over** (`enginecarry`): when a session moves between Claude and agy, a transcript excerpt goes along.

## Testing and engineering gates

- **~880 tests** (`pytest -n 4`), ~22k lines of package code and ~14k lines of tests.
- **Network-sealed tests**: `tests/conftest.py` blocks every outbound socket except loopback, strips real account
  env vars, and points every quota request at a "refuse" fixture. Tests that need readings opt in to their own
  replay fixtures. Real-SQL ledger tests start a throwaway local Postgres cluster (`tests/pgtmp.py`, unix socket
  only) when `MODEL_ACCOUNTS_PG_TESTS=1`, and skip otherwise.
- **"Name the Break" tests**: lock tests state in their docstring which regression turns them red; mutation specs in
  `devtools/mutation-specs/*.json` + `devtools/mutate` re-inject those bugs to prove the tests have teeth.
- **Doc/code parity lints**: CLI flags and defaults documented in `docs/` must match `argparse`; doc size limits;
  the generated knowledge-base index must not be stale; every pitfall card must name a locking test.
- **Agent guardrails** (`.claude/settings.json` → `devtools/hooks/`): a read gate (an agent must have read
  `AGENTS.md`, `REVIEW_GUIDE.md` and the relevant design doc before writing), and a bash gate that refuses
  `--no-verify`, hook bypasses, piping test output into `tail` (which hides the exit code), and `pkill -f`.
- **Git hooks** (`githooks/`): pre-push runs the full suite on the *pushed tree* (a `git archive` copy) and checks
  release tags against `__version__` and `CHANGELOG.md`; commit-msg enforces "behaviour change ⇒ docs change".
- Runtime code must parse on Python 3.9 (`tests/test_py_floor.py`), because one host runs an old system Python.

## Running

```bash
python3.12 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt   # or: devtools/setup-dev
PYTHONPATH=src .venv/bin/python -m pytest -q -n 4
bin/model-accounts version --json
bin/model-accounts task estimate --site harness/pod-launch --category feature \
    --meter claude/subscription --model claude-opus-5-5 --effort high
```

Commands that need a host (credential store, DB, state root) say so and exit 1 when run standalone.

## Layout

```
src/model_accounts/   the package (pool, claudepool, codexpool, agypool, taskcost, reserve, ratelimit, failover, ledger…)
tests/                full test suite + fake host + replay fixtures
docs/design/          one design doc per area (pick, failover, quota, ledger, legs, codex, accounts…)
docs/pitfalls/        reusable pitfalls, each locked by a test
docs/integration/     how the dev harness and the assistant wire the pool in
devtools/, githooks/  agent guardrails, lints, mutation testing, release checks
deploy/ledger/        one-time admin SQL for the ledger schema
```
