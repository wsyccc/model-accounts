# codex accounts (area `codex`) -- auth, storage, pull, single refresh point, runtime rejection, zero-token quota read, account order and cooldown, picking

> Design doc for this area (the `codex` area in `devtools/lib/kb.py::AREAS`; read it in full before changing `src/model_accounts/codex*`).
> The code was moved verbatim from dev-harness `lib/agentkit/` on 2026-11-30 (move step 1, `docs/design/accounts.md` §2); measured evidence,
> table structure and the rollout checklist live in the **dev-harness repo** `docs/design/codex-auth-store.md` / `codex-auto.md` / `model-call.md`
> (the "design doc" in code docstrings refers to those).

## 1. Three load-bearing rules (do not change)

1. **The single source of truth for credentials = the NAS PG** (`harness_secret.codex_auth`, one row per account; the `codexstore.py`
   docstring describes the table). Every machine always receives **the copy without a refresh_token**
   (`codexauth.client_projection`): codex on that machine physically cannot initiate a refresh; on a 401 it only re-reads from disk.
2. **Refresh happens in exactly one place**: the scheduled job on `codexrefresh.REFRESHER_MACHINE`, which first takes the **lease**
   (`codexstore.claim_lease`, rev unchanged + nobody holds it) before touching the refresh_token; the refresh is done by codex
   app-server itself (`account/read {refreshToken: true}`); we never call the OAuth endpoint ourselves.
   Two places each refreshing once = the second gets `refresh_token_reused` (mutual kick-out) -- so integrating Gideon must not add
   another refresh job either (last line of design §5.2).
3. **Three quota states** (`codexquota`): `available` / `exhausted` (positive evidence) / `unknown` (unreadable; never collapsed
   into "has quota" or "has none").

## 2. Modules

| Module | Responsibility | Criteria / entry point |
|---|---|---|
| `codexauth` | Auth criteria: read / judge auth.json, refresh or not, client projection, which host is the refresher | `codexauth.py` (`needs_refresh` `client_projection` ...) |
| `codexstore` | NAS storage + lease / CAS | `codexstore.py`; DB access via `tokenstore.cli_for` (host slots `pgcli` / `sqltext`) |
| `codexsync` | Each machine pulls from the NAS into `<CODEX_HOME>/auth.json` by fingerprint (0600, atomic write, fsync); NAS copy expired while the local one still works -> no overwrite | `codexsync.py::plan_pull` |
| `codexrefresh` | Single refresh point (lease -> app-server refresh -> positive receipt `judge` -> CAS write-back); also the only app-server JSON-RPC transport | `codexrefresh.py` |
| `codexrejected` | 401 at runtime -> ask the refresher to force-refresh this account **immediately** (local subprocess if this machine is the refresher, otherwise via host slot `fleet_run`) | `codexrejected.py` (this module never writes NAS state) |
| `codexquota` | Zero-token read of the real quota (`account/rateLimits/read`) + failure-classification word lists | `codexquota.py`; word lists `codex_quota_markers.json` / `codex_auth_markers.json` |
| `codexcli` | Implementation of `bin/account-token codex <verb>` (status / pull / refresh / rejected / login / store-init ...) | `codexcli.py::main` |
| `codexauto` | Account order and account -> CODEX_HOME, usability, NAS credential check before starting codex, state dir, local cooldown ledger, classifying a failed codex call (§3) | `codexauto.py` (`parse_accounts` `state_dir` `mark_limited` `load_health` `parse_codex_jsonl` `failure_kind`) |
| `codexpool` | **Step 3, codex joins the pool**: picking (subscription tier -> codex_a's paid API-key tier), reporting (quota hit cools down until the server reset time), inspecting accounts | `codexpool.py::pick` / `report` / `status`; CLI `model-accounts codex ...` (§7) |

## 3. `codexauto` now keeps only the pool half (v0.6.1)

Move step 1 moved it whole (behavior unchanged); the split in design §5.1 was completed in v0.6.1:
- **Stays in the pool**: account order `parse_accounts` (env `CODEX_AUTO_ACCOUNTS`), `Account.logged_in`, `ensure_store_auth`, the state
  dir `state_dir`, the local cooldown ledger `accounts.json` (`load_health` / `mark_limited` / `_update_health`, shadow-written to the
  ledger in the same step), failure classification (`parse_codex_jsonl` -> `CodexResult` -> `failure_kind` / `is_rate_limited_failure`;
  used by the dev-harness `modelcall` codex leg and the codex upgrade probe).
  The other codex modules (`codexquota` `codexrefresh` `codexrejected` `codexsync` `codexpool`) borrow its state dir and account order.
- **Moved back to dev-harness** (after v0.4.0, dev-harness `lib/codexrun.py`): "run codex once with a given account" (`run_codex`
  `build_command`, sandbox profiles read-only / automation shape, `writable_problem`) and codex model profiles (`DEFAULT_MODEL` `model_of`).
- **Removed** (v0.6.1): the headless three-account relay `execute_prompt`, cross-account handoff prompts, session files
  (`~/.codex_auto/sessions/`), the interactive terminal / command-line entry point (`main`), the Node supervisor
  `codexauto_supervisor.mjs` (with its `supervisor_config` / `store_pull_command` / `codexrejected.supervisor_settings`).
  The owner's manual `bin/codex_auto` is now a thin shell over the pool (last item of §7). Do not grow "start a codex process" code in
  the pool again. `python -m model_accounts.codexauto ...` now exits rc 2 with stderr saying the entry point is gone (never a silent
  rc 0, or old callers would think it ran).
  Two things that went away with the supervisor and are **accepted** losses: reporting a 401 **mid-session** in an interactive codex
  session to the refresher on the spot (`codexrejected`), and pulling the NAS copy by fingerprint inside a session -- now covered by
  each machine's scheduled pull (`codexsync`) and the headless legs' own 401 reports (removal approved 2026-12-05).
- The whole `~/.codex_auto` directory **cannot be deleted yet**: it holds the cooldown ledger, quota snapshots, the runtime-rejection
  ledger and the refresher's private directory; revisit once cooldowns switch to reading the NAS ledger.

## 4. Locations and switches

- codex_auto state dir: `~/.codex_auto` (env `CODEX_AUTO_STATE_DIR`; single source of truth `codexauto.state_dir`): cooldowns, quota
  snapshots, the runtime-rejection ledger, the refresher's private directory `refresher/<account>/` (on the refresher only).
- Account order and account -> CODEX_HOME: `codexauto.parse_accounts` (env `CODEX_AUTO_ACCOUNTS`; when unset, the three accounts
  `codex` / `codex_a` / `codex_b`).
- Other env vars: see each module's `ENV_*` constants / docstrings (`CODEX_AUTO_*`, `CODEX_QUOTA_RESERVE_PCT`, `CODEX_QUOTA_SNAPSHOT_TTL`,
  `HARNESS_CODEX_AUTH_STORE`).
- `bin/account-token` under the host root: used by `codexrejected` to start child processes (host root `paths.host_root`; since v0.6.1
  `codexauto` no longer starts child processes).
- Since step 2 (v0.3.0), cooldowns / clears (`codexauto._update_health`) and quota actually read with zero tokens (`codexquota.snapshot`,
  cache hits excluded) are **shadow-written** to the NAS ledger; cooldowns are still read from the local `accounts.json`. What gets
  recorded: `docs/design/ledger.md` §3.

## 5. Host slots used

`pgcli` `sqltext` · `notifier` (via `authalert`) · `reauth_link` · `fleet_run` (to reach the refresher) · `machine_name` (via `token._machine`).
(Since v0.6.1 `model_route` / `tiertable` are no longer used by the codex area: process start and model profiles are in dev-harness. The
`model_route` slot name is kept, so hosts can still inject it without errors.)

## 6. Tests

`tests/test_codex_pool.py` (picking ladder, dedicated paid-tier dir and no key leaks, early use of granted credit, reporting cools down
until the server reset time, CLI) · `tests/test_codex_auth_store.py` (criteria / projection / pull / refresh receipt; pure functions +
temp dirs) · `tests/test_codex_quota_markers.py` (word lists and classification) · `tests/test_codex_auth_rejected.py` (runtime
rejection -> ask the refresher, fake `fleet_run`) · `tests/test_codex_auto.py` (account order, cooldown ledger, JSONL failure parsing,
lock that the interactive relay stays removed). The `test_codex_auth_store_pg` step against a real PG stays in dev-harness (needs `pgdocker`).

## 7. Step 3: codex joins the pool (`codexpool`, v0.4.0)

Requirement (2026-11-30): automation should "see an account is out of quota and automatically use codex, codex_a or codex_b". Decision:
`bin/codex_auto` is **kept**, as a thin shell over the pool (used manually by the owner on the MacBook). All criteria are in the
`codexpool.py` docstring (the ladder, reporting, why the paid tier needs a dedicated CODEX_HOME); this section only covers usage.
Since v0.5.0 `codexpool.pick` has two optional parameters (omitted = previous behavior): `tiers` (only some of `subscription` / `paid`;
`pool.pick_for` asks tier by tier) and `record=False` (do not write the `pick` / `pick.wait` ledger events; `pool.pick_for` records the
one finally handed out). Task-based picking: `docs/design/pick.md`.

```bash
model-accounts codex pick --caller dev-harness/modelcall --env-file "$f" --json   # pick: the full env (paid tier includes the key) only goes into a 0600 file
model-accounts codex pick --caller owner/codex_auto --print-home              # subscription tier only; stdout prints only CODEX_HOME
model-accounts codex report codex_a --limited --text-file "$err"           # quota hit: cool down until the server reset time (one fresh read, 0 tokens)
model-accounts codex report codex-api:codex_a --auth-failed                # key rejected: marked bad by sha, cleared automatically when the key changes
model-accounts codex status --json                                            # current state of each account (uses the quota cache)
```

- Nothing usable -> rc 75 (`poolcli.EX_WAIT`); stderr gives the earliest time an account frees up + why each account is unusable; with
  `--json`, stdout is `{"kind": "wait", ...}`.
- `--print-home` only returns the subscription tier: codex only honors env `CODEX_API_KEY` in `codex exec`; interactive `codex` cannot
  use an API key.
- The paid tier's CODEX_HOME is `state/codex-api-home` under the host root (env `MODEL_ACCOUNTS_CODEX_API_HOME` overrides;
  `codexpool.api_home`), **not** codex_a's account directory (design V6: writing the key there would overwrite that account's
  subscription login). The measurement of one real `codex exec` run with a real key (V6) waits until the owner has stored the key.
- Each account handed out shadow-writes a ledger event `pick` (a record that "someone is using this account"; the window gate currently
  only covers Claude, the codex event is kept for the dashboard / audit); when nothing is usable it writes `pick.wait` (used by the
  reset-voucher criterion "all three accounts at their limit and work is waiting", `docs/design/quota.md` §5).
- Cooldowns are still recorded locally in `~/.codex_auto/accounts.json` (shadow-written to the ledger in the same step); **the quota
  itself is the server's copy**: an account exhausted on another machine is skipped here after one zero-token read at pick time, without
  relying on the local cooldown ledger. Switching to "read the ledger first" comes after reconciliation (`docs/design/ledger.md` §1).
- The `bin/codex_auto` thin shell (changed on the dev-harness side, MacBook):
  `home="$(bin/model-accounts codex pick --caller owner/codex_auto --print-home)" || exit $?`
  -> `CODEX_HOME="$home" exec codex "$@"` (dev-harness has switched). The interactive relay / handoff prompts / Node supervisor were
  removed from this package in v0.6.1 (§3; what dev-harness must remove when upgrading: `CHANGELOG.md` 0.6.1).
