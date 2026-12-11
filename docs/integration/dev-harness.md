# How dev-harness plugs into the pool (per-step wiring checklist, for harness-dev)

> Caller wiring notes (this repo's `devtools/lib/kb.py::REFERENCE_DOCS`; not required by the read gate). What the pool side did:
> `docs/design/accounts.md` §2; design: dev-harness `docs/design/model-accounts.md` §9.2 step 1, §12 item 1 (pinned read-only copy).
> **This lists only what dev-harness needs to change**; whether and how is up to harness-dev; ⛔ the pool side does not edit
> dev-harness files.

## 1. Which version to pin, and where to put it

- Pin `v0.2.0` (the first tag with pool code; ⚠ the dev-harness design §9.2 step 1 says "pin v0.1.0" — that is an empty shell,
  don't copy it). Per the "pinned read-only copy" decision: put this tag's `src/model_accounts/` **whole directory verbatim** into
  dev-harness (including the `*.json` word lists (before v0.6.1 also `codexauto_supervisor.mjs`) and `_internal/`); a lint checks it
  is byte-identical to the tag; upgrading = replace the copy + change the version line. The copy's `__version__` is the pinned version.
- **Put it in `lib/model_accounts/`** (suggested): `lib` is already on `sys.path` for every account-related entry point, so
  `import model_accounts` needs no extra path; the source-based module scanners (`_SEARCH` in `lib/alertcopy.py`) and the `pyfloor`
  scan roots already cover `lib/`. Putting it elsewhere means changing all of these too.
- The copy must be importable by `python3` on PATH (system 3.9 on rusty): the pool source is guaranteed to parse on 3.9 (locked here
  by `tests/test_py_floor.py`), and dev-harness's `pyfloor` checks stdlib APIs on the copy again.

## 2. Forwarding layer (same approach as the 2026-10-18 `accounts` → `agentkit` move)

Turn `lib/agentkit/<name>.py` into: `sys.modules["agentkit.<name>"]` points at **the same module object** as
`model_accounts.<name>`; under `__main__`, first `import accounts` (injects the host), then
`runpy.run_module("model_accounts.<name>", run_name="__main__")`. The list:

`host` `paths` `token` `tokenstore` `tokensync` `tokenhealth` `tokencli` `codexauth` `codexstore` `codexsync` `codexrefresh`
`codexrejected` `codexcli` `codexquota` `codexauto` `ratelimit` `sessionstate` `quotahdr` `probe` `balance` `failover` `carryover`
`apileg` `status` `envout` `childenv` `authalert` `credguide` `identity` `agyleg` `agyshim` `enginecarry`.

The two that are **not** forwarded whole:

| File | What is in the pool | What dev-harness keeps |
|---|---|---|
| `agyauto` | `FAIL_*` `load_markers` `agy_binary` `AgyResult` `parse_output` `classify_result` (+ `agy_quota_markers.json`) | `build_command` `VALID_EFFORTS` `DEFAULT_EFFORT` `_BAKED_EFFORT_SUFFIXES` `should_handoff_to_claude` `plan_handoff_to_claude` `preflight_check` (engine=agy pods; imports the classifier from the pool half). ⚠ dev-harness's `agentkit.agyauto` thus becomes a **mixed module** (no longer an alias of the pool module): patching it doesn't reach `agyleg` / `agyshim`; to patch the classifier, patch `model_accounts.agyauto` |
| `tiertable` | Nothing (model tiers don't belong to the pool) | Stays whole in dev-harness (design §5.1 suggests moving it back to `lib/modeltiers/`); the pool uses it via the `tiertable` slot |

The older forwarding layers `lib/accounts/<name>.py` (17 of them), `lib/codexauto.py`, `lib/codexquota.py` can keep pointing at
`agentkit.*` as-is (both forwarding levels resolve to the same module object), or point directly at `model_accounts.*`.

## 3. Host injection (`lib/accounts/harnesshost.py`)

Change `install()` to inject into `model_accounts.host` (going through the `agentkit.host` forwarder also works — same object).
Slot list = `model_accounts.host.SLOTS`:

- **Remove** the `model_tiers` line (the pool no longer has this slot; `provide` raises `KeyError`). The `tiertable.resolve` that
  dev-harness keeps used to get `modeltiers.resolve.concrete` via `agentkit.host.get("model_tiers")`; change it to call that
  directly (the built-in-table leg when nothing is injected stays as it is).
  ⚠ Removing only the loader without changing `tiertable.resolve` = every resolution takes the "host not injected" leg → **tiers
  silently fall back to the built-in table** (only one stderr line `[model-tiers] ⚠ … model_tiers not injected`), not a loud
  failure — this is the easiest one to miss.
- **Add** `host_root`: value = the dev-harness repo root (= the directory three levels above the old `lib/agentkit/paths.py`; so
  state file locations stay exactly the same). Don't compute it separately: use the existing single source
  (`datastore.ledgers.HARNESS_REPO`, or derive it from `harnesshost.__file__`); dev-harness's existing
  `test_host_root_default_and_env_override` locks this value. Inject it like the other callable slots:
  `"host_root": lambda: _host_root`. Not injected and env `AGENTKIT_HOST_ROOT` unset → `paths.HostRootUnset` (⛔ no guessing; the
  switch readers no longer swallow it either, locked here by
  `tests/test_host_slots.py::test_switch_readers_do_not_swallow_an_unknown_host_root`).
- **Add** `machine_name`: write a **named function** in `harnesshost.py` (it does `import machineid` in its body and returns
  `machineid.role_name() or machineid.hostname()`, = how the old `agentkit.token._machine` did it), inject
  `"machine_name": lambda: machine_name`.
  ⚠ Don't write a bare lambda referencing a `machineid` that `harnesshost` never imported: the `NameError` gets swallowed by
  `token._machine` as "unknown machine", and the boundary lock checks by object identity so it won't notice; add a lock that checks
  `host.get("machine_name")()` equals the `machineid` result.
- **Add** `tiertable`: the loader returns dev-harness's tier-rule **module** (the pool uses `resolve` `parse_spec` `model_family`
  `BUILTIN_DEFAULT_TIER` `CLAUDE_FAMILIES` `CELLS` `ENGINE_CLAUDE` `ENGINE_CODEX`).
- Other slots unchanged. `test_agentkit_boundary`'s "every slot injected, each with the original implementation" still applies;
  have it read the slot list from `model_accounts.host.SLOTS`.

## 4. Other places you will touch

- **Three small helpers moved**: the pool uses `model_accounts._internal.atomicio` / `flockwait` / `envfile` and no longer imports
  dev-harness's `lib/atomicio.py` etc. dev-harness tests that patch `atomicio` to influence pool behavior (e.g. the
  `import atomicio` in `test_codex_auth_rejected.py`) must patch `model_accounts._internal.atomicio` instead. dev-harness's own
  `lib/atomicio.py` etc. stay as they are.
- **Registries keyed by file path**: entries that say `lib/agentkit/<file>` in `lib/codexspawnsites.py`, `lib/accounts/spawnsites.py`,
  `lib/modelroute/sites.py`, `lib/faultdecl/declared.py`, `lib/codexprobe/*`, `lib/modeltiers/lint.py`, `lib/datastore/*` etc. must
  follow the implementation into the copy; same for anchors in `tests/mutation-specs/*.json` (mutations must target the copy).
- **Entry points that `from agentkit import …` without `import accounts` first**: slots not injected → `HostMissing` /
  `HostRootUnset`. Easiest fix: `import accounts` first in the forwarder `lib/agentkit/__init__.py`.
- **Scanners that find implementations by source file**: `harnesshost.real_module()` maps old names to `agentkit.<name>`, and
  `lib/alertcopy.py` then opens `lib/agentkit/<name>.py` — after the move that is a forwarder with no function bodies, so the alert-text
  scan **finds nothing and still passes**. Map `real_module` to `model_accounts.<name>` (the real implementation in the copy); the
  "pool imports only stdlib + itself" scan in `test_agentkit_boundary` should also scan the copy.
- **`.env` reading parity lock**: dev-harness `test_hook_env_dump.py`'s `envfile` ↔ `_load-env.sh` reconciliation only tests
  dev-harness's own `lib/envfile.py`; the pool uses `_internal/envfile.py` in the copy (same implementation), so that parity must
  also run against the copy, or drift between the two goes unnoticed.
- ⚠ Pool modules run with `-m`; ⛔ don't start python inside the copy directory (`token.py` would shadow the stdlib `token`).

## 5. How tests are split

The design §10.1 batch of "tests of the pool itself" moved here with the code (this repo's `tests/`, run against this repo's code,
with the fake host `tests/fakehost.py`); dev-harness's same-named tests may stay (testing the same code through the forwarder) until
step 5 wraps up and removes them. The table below is the half that **was not moved and can only stay in dev-harness** (they test
dev-harness modules or wiring; by function name):

| dev-harness test file | Cases that stay in dev-harness |
|---|---|
| `test_account_failover_status` | The four `test_cli_*` (actually run `bin/account-failover status`) |
| `test_account_failover` | Six watcher call-site cases (`test_blind_try_at_the_watcher_callsite_*`, `test_watcher_log_*`, `test_transient_overload_*`, `test_real_rate_limit_*`, `test_rate_limit_without_alternative_*`, `test_session_id_is_explicitly_in_updates_*`) |
| `test_account_carryover` | `test_every_watcher_callsite_passes_cwd`, the two `test_limit_pause_updates_*` |
| `test_rate_limit_parse` | The nine clamp / backoff cases of `_rate_limit_wait_until` + `test_pod_watcher_delegates_*` (the parsing half moved and runs against `ratelimit.parse_reset_instant`) |
| `test_codex_quota_markers` | The three for the `modelcall` / reviewer / doctor callers |
| `test_codex_auth_rejected` | `test_ask_timeout_covers_the_refresher_notify_leg` (⚠ compares the pool's timeout constants with dev-harness's `barkpush` / `reauth` constants, only checkable in dev-harness), `test_run_host_cli_*` (`brainpods.remote`), the two `test_modelcall_*` |
| `test_token_check_bark` · `test_auth_alert_bark` | `barkpush`'s own cases (config reading, relayed push) and the `alertexits` scans |
| `test_credguide` | `test_figma_token_problem_*` (`figmax`); the `bin/figmax` cell in "commands are real verbs" |
| `test_claude_api_leg` | Four `podspawn` child-env cases, two watcher cases, the `pod-retry` CLI, two SessionEnd hook and `bin/claude-api-leg` CLI cases, two `dmledger` / `dmaudit` cases |
| `test_claude_agy_leg` | The three for watcher, `podspawn.plan_child_env`, and the `accounts.spawnsites.AGY_LEG` registry |
| `test_engine_carry` | Two `podwatcher.agyrunner` handoff cases + the watcher `_agent_run` case |
| Not moved at all | `test_codex_auth_store_pg` / `test_claude_token_store_pg` (need `pgdocker`; this repo builds PG test infrastructure in step 2), `test_agentkit_boundary` (dev-harness-side boundary lock, change it to check `model_accounts.host.SLOTS`), `test_childenv` (tests dev-harness's own `lib/childenv.py`, same name as the pool's `childenv` but a different thing) |

Mutation specs (`claude_api_leg` etc. in dev-harness `tests/mutation-specs/`) have not moved here: once their anchors point at the
pinned copy they keep running in dev-harness; the specs for the locks added here in this step are in
`devtools/mutation-specs/accounts_move.json`.

## 6. Step 2 (v0.3.0, NAS ledger shadow writes): what dev-harness changes

What the pool side did: `docs/design/ledger.md` (every observation is also written to a local pending queue, `ledger flush` sends it
to the NAS; decisions still read only local files). On the dev-harness side:

1. **Bump the pin**: `bin/model-accounts-pin sync --tag v0.3.0` (the copy gains five `ledger*.py` modules; `deploy/` is not shipped,
   admin.sql is run by the database admin from this repo).
2. **Inject one more slot** `project_name`: `"project_name": lambda: (lambda: "dev-harness")`. The slot list is still defined by
   `model_accounts.host.SLOTS`; dev-harness's boundary lock (every slot injected) goes red without this line. ⚠ Missing it doesn't
   crash in production, but every ledger row's "who saw it" becomes the placeholder `(host did not inject project_name)`.
3. **Test sealing**: add `MODEL_ACCOUNTS_LEDGER_DIR` to the pool env sealing in dev-harness `tests/conftest.py` (pointing into each
   test's own temp dir). Without it, when dev-harness tests run pool code through the forwarder, shadow writes land in
   `state/model-accounts-ledger/` under the dev-harness repo root (this repo's conftest does the same, see `SEALED_ENV`).
4. **CLI entry point in the host**: the database commands (`flush` / `show` / `migrate-local --execute` / `db …`) need the host to
   inject `pgcli` / `sqltext` (`tokenstore.cli_for`, as `harness_token`). Suggestion: dev-harness adds `bin/model-accounts`: first
   `import accounts` (inject the host), then `sys.exit(model_accounts.cli.main(sys.argv[1:]))`, with `#!/usr/bin/env python3` (the
   pinned copy also runs on the python3 on PATH).
5. **`.gitignore`**: add `state/model-accounts-ledger/` (the local pending queue lives under the host root; dev-harness lists state
   entries one by one, so without it the main checkout always has untracked files, and brain-sync stops on a dirty tree).
6. **After the admin has run `deploy/ledger/admin.sql`** (command in `docs/design/ledger.md` §2): run
   `bin/model-accounts ledger db init --execute` once on server or rusty (prints `db status` for checking, rc 1 on problems), then on
   each machine look at `bin/model-accounts ledger migrate-local` → `--execute` (rc 1 naming the source if a source wasn't fully
   imported; pod `state.json` `account_reset_at` is not imported, reason in `docs/design/ledger.md` §2).
7. **Flush timer** (register **after** item 6 is done; before that every tick is `not_initialized` rc 1): register
   `bin/model-accounts ledger flush` in `pm2/datastore-timers.json` (always-on machines server / rusty / friday; every few minutes,
   no hurry during the shadow phase; when two flushes collide on one machine the later returns `busy` rc 0).
   ⛔ No new timers on the MacBook (placement gate `require-placement`): run it once at a convenient existing hook on the mac
   (session-end hook / brain-sync, etc.); when it's away and can't connect, rc 0 (decided by the `unreachable_is_failure` slot),
   and records stay in the local queue for the next flush.
8. **Inspect**: `bin/model-accounts ledger status` (local queue; rc 1 if there are rejected records / it is full; after fixing
   rejected ones, `ledger flush --requeue-rejected`) · `ledger show` (read-only view of the NAS copy). For a dashboard,
   `harness_ro` can read `model_accounts.limit_state` / `quota_reading` / `schema_version`.
9. Step 2 in this repo built PG test infrastructure (`tests/pgtmp.py` + `tests/ledgerkit.py`): the "not moved at all"
   `test_codex_auth_store_pg` / `test_claude_token_store_pg` from the §5 table can later move here and run against it (not part of
   this step).

## 7. Step 3 (v0.4.0: codex joins the pool + API key / credit + quota reporting): what dev-harness changes

What the pool side did: `docs/design/codex.md` §7 (`codexpool`), `docs/design/legs.md` §6–8 (`apikeys` / `credit` / `agypool`),
`docs/design/quota.md` (board, collector, reset vouchers, status line), `docs/design/ledger.md` §4 (schema v2). **The upgrade itself
changes no existing behavior** (`codexauto` is still there as-is; the new pieces only take effect once dev-harness wires them).
On the dev-harness side, item by item:

1. **Bump the pin**: `bin/model-accounts-pin sync --tag v0.4.0` (the copy gains `apikeys` `credit` `codexpool` `agypool` `poolcli`
   `quotaboard` `windowgate` `voucher` `collect` `statusline`).
2. **Inject one more slot** `secret_put`: `callable(name, secret) -> dict`, = `servicekeys.store_put(servicekeys.store_cli(), secret,
   machine_name=<this machine>, name=name)` (returns the row without the plaintext; exception text goes through
   `servicekeys._scrub`). The boundary lock (every slot injected) goes red without it.
3. **Test sealing**: add `MODEL_ACCOUNTS_KEY_STATE` `MODEL_ACCOUNTS_COLLECT_STATE` `MODEL_ACCOUNTS_CODEX_API_HOME` to the pool env
   sealing in dev-harness `tests/conftest.py` (all pointing into each test's own temp dir).
4. **`.gitignore`**: add `state/model-accounts-keys.json` `state/model-accounts-collect.json` `state/codex-api-home/`
   (the credit mirror `credit-mirror.json` and status-line throttle `statusline-*.json` live in the already-ignored
   `state/model-accounts-ledger/`).
5. **Ledger schema v2**: after the admin has run `deploy/ledger/admin.sql`, run `bin/model-accounts ledger db init --execute` once
   (if step 2 never ran it, this builds straight to v2; if it did, rerunning adds the `credit` / `collector` tables). Until upgraded,
   credit / collector records are held locally in `held.jsonl` (everything else is sent as usual; flush returns `schema_outdated`
   rc 1); after the upgrade the next flush moves them back and sends them, nothing is lost.
6. **The codex leg calls the pool** (codex leg in `lib/modelcall.py`): pick with `codexpool.pick(caller="dev-harness/modelcall",
   allow_paid=<dev-harness decides; design §2.4 allows it for dev-harness>, avoid=<accounts already tried for this job>)`; when
   `Choice.tier == "paid"` start `codex exec` with `Choice.full_env()` (includes `CODEX_API_KEY` and a dedicated `CODEX_HOME`);
   afterwards `codexpool.report(choice.account, "ok"|"limited"|"auth_failed", text=<raw failure text>, key_sha=choice.key_sha)`
   (classification can use `codexpool.classify`; pass `key_sha` for the paid tier so a late failure doesn't blame a key that was
   just replaced). `avoid` takes account ids (`codex:codex_a` / `codex-api:codex_a`). Delete `_default_cooldown` / `_auth_cooldown`
   (cooldown rules live only in the pool). `Wait` → take the existing "fall back to Opus" path (`Wait.until` / `reasons` can go
   into the receipt).
   ⚠ In the subscription tier's `Choice.env`, `CODEX_API_KEY` / `OPENAI_API_KEY` are empty = strip them; don't leak a key inherited
   from the parent process into the child.
7. **Move `run_codex`**: move `run_codex` / `build_command` / `parse_codex_jsonl` / sandbox profiles / `DEFAULT_MODEL` / `model_of`
   from `model_accounts.codexauto` into dev-harness `lib/codexrun.py` (design §5.1; model tiers and "run codex once" don't belong to
   the pool), accepting extra env (the paid-tier key) at spawn time. Once moved and `bin/codex_auto` is a thin shell, tell the pool;
   the next pool release deletes `codexauto`'s interactive relay / handoff prompts / Node supervisor.
   (dev-harness has done this; the pool deleted them in **v0.6.1**; what dev-harness must remove when upgrading to v0.6.1 is in §10.)
8. **Make `bin/codex_auto` a thin shell** (decision #3: keep it, used manually on the MacBook; other machines don't matter):
   ```sh
   #!/bin/sh
   home="$("$(dirname "$(realpath "$0")")/model-accounts" codex pick --caller owner/codex_auto --print-home)" || exit $?
   CODEX_HOME="$home" exec codex "$@"
   ```
   `--print-home` only returns the subscription tier (interactive codex can't use an API key); all full → rc 75 + stderr states the
   earliest time and why for each account.
9. **engine=agy pods** (around `lib/podwatcher/agyrunner.py`): before starting agy run
   `bin/model-accounts agy pick --caller dev-harness/agyrunner --env-file <f>` (or `agypool.pick`) and set env per the result (the
   login tier strips `GEMINI_API_KEY`; the key tier injects the key); if the key tier hits out-of-money / key rejected →
   `agypool.report("agy-api:gemini", …)`.
10. **Quota reporting timer** (server only; ⛔ Gideon does not start another): register `bin/model-accounts quota collect` in
    `pm2/datastore-timers.json`, every 2 minutes (after item 5; first run it by hand with `--dry-run`). It DMs the owner
    "reset voucher redeemed / redemption failed" (tier name `collect.NOTIFY_KIND` = `codex_voucher_redeemed`) and credit reminders
    (`collect.CREDIT_NOTIFY_KIND` = `credit_reminder`); if dev-harness `notifytier` has a registry, add both (DM tier).
    If the DM can't be sent, that collector tick records a failure (rc 1). If a voucher redemption for an account ever failed → the
    pool stops touching it until the owner reviews and releases it with `bin/model-accounts quota voucher-release <account>`.
    "Work is waiting" relies on the `pick.wait` shadow-written to the database whenever a machine's `codex pick` returns "wait until
    X": keep each machine's flush interval no longer than `voucher.WAITING_WINDOW_S`.
11. **Status line** (installed on all four machines, including friday):
    `bin/model-accounts quota statusline-install --command "<repo root>/bin/model-accounts quota statusline"
    --config-dir ~/.claude --config-dir ~/.claude_all` (first `--dry-run`). The original status-line command (including Gideon's push
    script) is wrapped whole as `--inner`, display unchanged. No timer on the MacBook: run `bin/model-accounts ledger flush` once at
    its existing convenient hooks (SessionEnd hook / brain-sync).
12. **Credit billing-page reader** (friday; ego is a dev-harness capability, so the reader lives in dev-harness): once a day, use the
    logged-in ego on friday to open the three providers' billing pages (`apikeys.KEYS[*].console`), read each lot's balance /
    granted vs. purchased / expiry date → `bin/model-accounts credit set <account id> --balance … --kind …
    --expires … [--amount …] [--cycle-day …] --source billing_page`; unreadable / login expired → DM the owner "log in again to the
    <provider> console on friday, or fill in by hand: <pasteable credit set command>". The pool only accepts `credit set` (⛔ don't
    write ledger tables directly).
    Also: after a key hits "insufficient balance / limit reached" (pool `apikeys.mark(account_limit)`), **re-read that provider's
    billing page right away** (design §13.3).
13. **Entering API keys**: `bin/model-accounts api put-key codex-api:codex_a` / `agy-api:gemini` (available once item 2 injects the
    slot; reads stdin, no echo). `bin/claude-api-leg put-key` still manages `anthropic-api:claude`.

## 8. v0.5.0 (per-task picking + generic Claude picking + credentials layer + Cloudflare rule): what dev-harness changes

What the pool side did: `docs/design/pick.md` (`pool.pick_for` / `finish`, `taskcost`, `modelorder`, `claudepool`; CLI `task` /
`order`), `docs/design/claude-token.md` §6 (`creds`), `docs/design/failover.md` §1 (Cloudflare).

1. **Bump the pin**: `bin/model-accounts-pin sync --tag v0.5.0` (the copy gains `pool` `claudepool` `creds` `taskcost` `modelorder`
   `pickcli`).
   ⚠ **The only change to existing behavior**: on a Cloudflare block page (block-page wording, or `cf-ray` and the like with 403)
   `ratelimit.is_auth_failure` returns False and `is_transient_overload` returns True, and `sessionstate`
   classifies such transcript records as `TRANSIENT` (previously `AUTH`) ⇒ this output no longer cools down the account / alerts for
   re-login, but retries the same account as transient. dev-harness tests that assert "403 + Failed to authenticate → auth failure"
   will go red if they include Cloudflare wording; update the expectation to the new rule. Other existing APIs (`balance` /
   `failover` / old parameters of `codexpool.pick` / `agypool.pick`) behave the same (`codexpool.pick` / `agypool.pick` only gain
   optional `tiers` / `record`).
2. **Test sealing**: add `MODEL_ACCOUNTS_CLAUDE_STATE` `MODEL_ACCOUNTS_CREDS_CACHE` `MODEL_ACCOUNTS_TASKCOST_STATE` to the pool env
   sealing in dev-harness `tests/conftest.py` (all pointing into each test's own temp dir).
3. **`.gitignore`**: add `state/model-accounts-claude.json*` `state/model-accounts-creds.json` `state/model-accounts-taskcost.json*`
   (the `*` covers `.lock`).
4. **Not upgrading is fine too**: the new APIs only take effect once dev-harness wires them; upgrading without wiring = only the
   Cloudflare change from item 1.
5. **Wiring (dispatched separately to harness-dev, decisions n1 / n2 / n3)**: per `docs/design/pick.md` §7 — create
   `lib/modelorders.json` (exported once from the tier table; code-writing category = `claude-opus-5-5 high` → `gemini-4-neon high`),
   switch each spawn point to `pick_for` / `finish` (shell points use `bin/model-accounts task pick|finish`), delete the
   "switch to agy / switch to API" branches that the babysitter shell and watcher arrange themselves (now in the pool), and route
   `Undefined` through the podstate owner-ask flow.

6. **Credit billing-page reader (`lib/creditbilling`, decisions n4 / n5)**: fill in **both start and end dates** for every lot on
   the billing page (`credit set … --starts <start> --expires <end> --amount <face value> --balance <balance> --source billing_page`).
   The pool infers "monthly grant" from the start/end dates (same account, one calendar month apart → granted monthly on that day;
   measured for Claude: 11-28 → 12-28); the early-use window and next grant date are computed by the pool (`docs/design/legs.md` §7);
   the reader ⛔ doesn't decide "monthly" itself and doesn't hard-code the 28th; if the start date can't be read, fill only `--expires`
   (that lot is treated as a one-off grant). Keys with no registered credit are still used as post-paid (n5). Face value / used /
   remaining / next period for the board / HA come from `quota board`.

## 9. v0.6.0 (decisions of 2026-12-06 on pick §9: plans, D1 live probe, token basis, self-learning estimates): what dev-harness changes

What the pool side did: `docs/design/pick-calibration.md` (`plans` `taskcalib` `calibgate`; live D1 probe in `pool.pick_for` and
dollar-based judgment for paid keys; CLI `task seed|calibrate|calib-gate|plans`).

1. **Bump the pin**: `bin/model-accounts-pin sync --tag v0.6.0` (the copy gains `plans` `taskcalib` `calibgate`). Old APIs behave the
   same; for points already wired to `pick_for`: when a reading can't be obtained there is one extra live probe (one very short
   request per Claude subscription account), and paid keys are judged by estimated dollars when "token samples exist + credit is
   registered".
2. **Test sealing**: dev-harness `tests/conftest.py` removes env `MODEL_ACCOUNTS_CALIBRATION_DIR` for every test (if set on the
   machine, estimates get multiplied by real correction factors).
3. **Wiring (dispatched separately to harness-dev)**:
   - Each `finish` point reports token usage: Claude's `--output-format json` output is read automatically when passed to
     `task finish --output-file`; codex / agy points count it themselves and pass
     `--usage-json '{"input": …, "output": …, "reasoning": …, "cache_read": …}'` (`pool.finish(usage=…)`). Not passing it = only
     window percentages are learned.
   - **Cold-start seed** (D2): export JSON lines from the `account-quota` ledger × round index (`carddispatch.calibrate` already
     aligns them into segments) (one `kind=rate` line per segment, dollars on the `model_accounts.plans.usd` basis; rows that can be
     matched to a task by call site become `kind=task`), then run
     `bin/model-accounts task seed --file … --source dev-harness/account-quota@<date>` (first `--dry-run`). Row shape: design doc §5.
   - **Daily calibration**: server once a day runs `bin/model-accounts task calibrate --from-ledger --out-dir <NAS shared dir>/model-accounts/calibration
     --narrator-cmd '<local_llm client: stdin in, stdout out>'` (a local model is recommended for the narrative; server only,
     ⛔ no other machine runs its own).
   - **Each machine** sets env `MODEL_ACCOUNTS_CALIBRATION_DIR` to that directory's mount point / local synced copy (unset =
     estimates are not multiplied by correction factors; note "not wired" in the ticket).
   - **Hard gate**: in dev-harness's settings.json (each expert session / pod) install a PreToolUse hook (matchers `Bash` and
     `Write|Edit|MultiEdit|NotebookEdit`):
     `bin/model-accounts task calib-gate --dir <calibration dir> --match '<regex for dev-harness commands / files that submit estimates>'`
     (e.g. the dispatch command that writes the size, `task pick .*--size`). What goes into `--match` is up to dev-harness (only the
     caller knows what counts as "submitting an estimate"). When the gate can't decide it always blocks (bad regex, broken
     calibration index, unreadable transcript), design doc §8.
     **Run calibrate on server once before installing** (no summary in the directory yet = blocked, ⛔ an empty directory is not a
     cold start); use absolute paths and wrap it so any non-zero exit becomes 2 (last item of §8).
   - **Which machine gets the seed**: `kind=task` goes into the in-flight ledger of each machine that picks accounts (samples are
     per machine); `kind=rate` only needs to go into server's copy (server's `rates` are merged by every machine via
     `calibration.json`).

## 10. v0.6.1 (wrapping up pool v0.6.x: reserve line, Claude plans, calibration cleanup, API leg into the digest, removal of codexauto's interactive relay): what dev-harness changes

What the pool side did: `CHANGELOG.md` 0.6.1 (reserve line `reserve`: `docs/design/pick.md` §2a; what codexauto removed:
`docs/design/codex.md` §3).

1. **Bump the pin**: `bin/model-accounts-pin sync --tag v0.6.1` (the copy gains `reserve.py` and loses `codexauto_supervisor.mjs`).
   Items 2–4 below must be done **in the same change**, otherwise the dev-harness full suite goes red (removed names still
   referenced, the reserve line changes the old balancer's numbers); the `pick-account.sh` spot from item 8 must also change in the
   same go (after the upgrade the balancer may return rc 75, and the old script would fall back to the first logged-in account =
   possibly exactly the account at the line).
2. **codex upgrade probe**: remove from `lib/codexprobe/shapes.py` the old shape families of the pool copy's `codexauto` — the owner's
   manual entry `exec.owner.*`, `tui.remote.*`, `tui.native.*`, `exec.resume.*`, `app_server.listen` (in `catalog` the
   yolo × net × sandbox loop over `CA.build_command` / `build_supervised_commands` / `build_native_command`,
   `from agentkit import codexauto as CA`, `_CODEXAUTO`, and that sentence in the header comment); delete these families' rows
   from `lib/codexprobe/baseline.json` too.
3. **Spawn-site registries**: delete the two entries `lib/model_accounts/codexauto.py` and `lib/model_accounts/codexauto_supervisor.mjs`
   from `lib/codexspawnsites.py` and `lib/modelroute/sites.py` (align the coverage lock in `tests/test_codex_upgrade_probe.py`),
   then **regenerate** the model-route call-site list (the generated table in `model-route.md`, otherwise its consistency lock goes red).
4. **Tests** (they reference removed names and go red on upgrade):
   - `tests/test_codex_auto.py`: delete the Node supervisor cases + those using `execute_prompt` / `run_codex` / `build_command` /
     `build_native_command` / `build_supervised_commands` / sessions (`session_path` `load_session` `context_id` `resolve_context`) /
     `status_payload` / `main` / `portable_context_text` / `_read_interactive_prompt` / `EX_TEMPFAIL` / `WRITABLE_TASK_TYPE` (account
     order / cooldown cases can stay);
   - `tests/test_codex_auth_rejected.py`: the Node supervisor cases, the `supervisor_config` / `codexrejected.supervisor_settings`
     case, the three headless-relay (`execute_prompt`) reporting cases; `tests/test_codex_auth_store.py`: the two supervisor live-pull
     cases + the `store_pull_command` case;
   - `tests/test_codex_quota_markers.py`: the Node word-list comparison + the two relay / budget cases (`execute_prompt` `EX_TEMPFAIL`
     `RELAY_MIN_ATTEMPT_SECONDS`);
   - `tests/test_agentkit_boundary.py`: the two assertions on `codexauto.store_pull_command` / `codexauto.model_of`, the
     `("codexauto.execute_prompt", …)` line, `codexauto.execute_prompt and codexauto.READ_ONLY_FLAGS` in the new-process import case
     (replace with names that still exist, e.g. `parse_accounts` / `failure_kind`), and the `-m codexauto exec --help` line in
     `test_dash_m_entry_points_still_work` (now rc 2 + stderr saying the entry point was removed);
   - `tests/test_modelroute.py` (`test_writable_codex_only_for_owner_entry` / `test_writable_problem_by_hand`) and
     `tests/test_modeltiers.py` (`codexauto.DEFAULT_MODEL` / `build_command` / `model_of`): point at dev-harness's own `codexrun`, or delete;
   - entries in `tests/mutation-specs/*.json` whose `file` points at `lib/model_accounts/codexauto.py` / `codexauto_supervisor.mjs`:
     delete those anchored in removed functions (`codex_auth_rejected` `codex_auth_store_p34` `codex_auto_read_only_cli`
     `codex_quota_markers` `model_tiers` `modelroute_phase1` `review_a2_codex401_20261020` `reviewer_multi_repo`
     `tier_review_20261026` each have a few; those anchored on `failure_kind` / `parse_codex_jsonl` / `Account` are still valid);
     also, in `quota_probe_bk13edb10b.json` the entry anchored on `balance.probe_account`'s `    if tv.ok:\n        return _probe_quota(`
     needs a new anchor (v0.6.1 wraps it in `_RV.apply(_cid(account), …)`, see item 8). ⛔ Don't filter only by `file` being
     codexauto: entries anchored in other pool files but landing on code v0.6.1 removed / changed are dead too (e.g.
     `supervisor_settings` in `codexrejected.py`, the fallback line in `balance.py`) — for **every** entry whose `file` is under
     `lib/model_accounts/`, check "`old` occurs exactly once in the new copy";
   - the reserve line (item 8) changes the old balancer's numbers: the `headroom == 18` case in `tests/test_account_quota_probe.py`
     (claude weekly 82% → now computed against the line = 8; the pool's own copy is already updated), the cases in
     `tests/test_account_balance.py` that use `claude` as the account name yet expect headroom computed against 100 / it being picked
     as fallback (around L37 / L51 / L68: either, like the pool's copy, give the whole file an autouse fixture that patches
     `reserve.RESERVES` to `{}`, or change the expectations), and the case around L200 in `tests/test_account_failover.py` (a `claude`
     with no weekly reading in its verdict is now "can't tell": pass `honor_reserve=False` to `probe_account` or provide a reading);
   - the API leg's "enter" is now recorded in the digest (item 7): the cases in `tests/test_claude_api_leg.py` asserting that "enter"
     sent a DM (the one at L85, `test_enter_dm_is_sent_once_per_exhaustion_period`, `test_switching_back_is_a_digest_line_not_a_dm`,
     `test_reentering_the_api_leg_hours_later_is_not_a_second_dm`, plus `test_enter_dm_gap_matches_the_dm_audit_duplicate_window` /
     `test_enter_dm_says_what_wdev_harness_tried_in_words_the_dm_audit_reads` if they assert a DM) should assert the digest line
     instead (copy the pool's version in `tests/test_claude_api_leg.py`), and the mutation entries referencing them
     (`claude_api_leg.json` / `dmaudit_q_20261129.json`) follow; the API-leg "enter" declaration in `lib/faultdecl/declared.py`
     becomes "recorded in the daily digest; falls back to a DM only if recording fails".
5. **Forwarding layer**: the `python -m` branch of `lib/codexauto.py` / `lib/agentkit/codexauto.py` is now a dead end
   (`model_accounts.codexauto` no longer has a CLI entry point) and can be deleted; `import codexauto` still works (remaining names:
   `Account` `parse_accounts` `ensure_store_auth` `state_dir` `load_health` `mark_limited` `CodexResult` `parse_codex_jsonl`
   `failure_kind` `is_rate_limited_failure` `is_codex_quota_text` `NO_ACCOUNT_ERROR`).
6. **`~/.codex_auto` can't be deleted wholesale yet**: it holds the cooldown ledger `accounts.json` (`codexpool` still writes it),
   quota snapshots, the rejection ledger, and the refresher's private directory; only the `sessions/` and
   `runtime/<per-run supervisor>/` (`supervisor.json`, logs) subdirectories are no longer read (delete them or not).
   The whole directory is reconsidered once pool cooldowns switch to reading the NAS ledger.
   **Obsolete env** (no longer read by the pool): `CODEX_AUTO_NODE_BIN` `CODEX_AUTO_YOLO` `CODEX_AUTO_NETWORK` `CODEX_AUTO_SANDBOX`
   `CODEX_AUTO_TIMEOUT_SECONDS` `CODEX_AUTO_CONTEXT_CHARS` `CODEX_AUTO_MAX_SWITCHES` (`CODEX_AUTO_MODEL` / `CODEX_AUTO_REASONING_EFFORT`
   are no longer read by the pool either; keep them if dev-harness's own `codexrun` / dev-review cross-family leg still reads them);
   still read: `CODEX_AUTO_ACCOUNTS` `CODEX_AUTO_STATE_DIR` `CODEX_AUTO_COOLDOWN_SECONDS` `CODEX_AUTO_CODEX_BIN`. dev-harness's
   `.env.example` / `deploy_todos.yaml` (the entry installing Node for the supervisor) / comments mentioning `codexauto_supervisor.mjs`
   in `bin/deploy-check` and `lib/fleetrestart.py`, and dev-harness design docs that still describe the supervisor's "report a
   mid-session 401 in place / live pull within the session" as a current capability (the codex auth / codex_auto ones), should be
   cleaned up under dev-harness's own rules (the pool's account is in `docs/design/codex.md` §3).
7. **Notifications**: the API leg's "both subscription accounts exhausted → switched to the API key" is now recorded in the daily
   digest (`notifier.digest`, event `account_switched`, source `claude-api`), falling back to a DM only if recording fails —
   dev-harness's `notifydigest` already recognizes this event, ⛔ no change needed; to confirm, check that a day's digest has the line.
8. **Reserve line** (`reserve`, decided 2026-12-05; `docs/design/pick.md` §2a): `claude:claude` weekly quota ≥ 90% is unavailable to
   automated tasks — applied automatically through the old `balance.probe_account` / `balance.balance` APIs (pick-account / failover /
   `account-failover status`); verdicts gain `reserved` and the reason starts with "at reserve line". Three places dev-harness must follow:
   - `pods/bin/pick-account.sh`: `python -m accounts.balance` may now return **rc 75 + empty stdout** (no account can be given to
     automated tasks; the only fallback left is an account at the line) → ⛔ don't fall back to "first logged-in account" anymore
     (that may be exactly the account at the line); treat it as "no account" (wait / report);
   - **the owner's own interactive sessions**: **if** any place in dev-harness picks an account through the balancer on behalf of the
     owner's interactive session (the pool side can't check this; dev-harness checks it), pass `--owner-session`
     (`honor_reserve=False`) there: the slice above the line is reserved precisely for it; without it = treated like an automated
     task (fail-safe). Failover (`account-failover`) only serves automated tasks, ⛔ it has no such switch;
   - where card dispatch judges "enough" with `balance.headroom(session%, weekly%)` (the line building `headroom` in
     `lib/carddispatch/world.py`), pass the account name too: `headroom(s, w, account)` computes headroom against the line (without
     it = against 100, which dispatches the slice right below the line too).
