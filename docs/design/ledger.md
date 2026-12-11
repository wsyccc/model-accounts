# NAS ledger (area `ledger`) -- step 2: shadow writes, local outbox, tables and merge rules, flush, migrate-local

> Spec for this area (the `ledger` area in `devtools/lib/kb.py::AREAS`; read it in full before changing `src/model_accounts/ledger*.py` or `deploy/ledger/**`).
> Design doc: dev-harness `docs/design/model-accounts.md` §3 (ledger), §9.2 step 2, §9.3 (coexisting without conflict), §13.5 (multiple quota reading sources);
> decision 2026-11-30, item 4: the ledger lives in a new schema `model_accounts` in the NAS harness database; the owner runs the admin SQL once.
> All rules live in code (each module's header comment is the full text); this doc only covers "what, where, how to roll out" and does not restate the rules.

## 1. How far this step goes (2026-11-30)

| Done | Not done (later steps by design) |
|---|---|
| At the **same moment** the pool records something in the local state file, the same fact is written as a ledger record into the local outbox (shadow write) | Reading the ledger to decide "who is unusable until when": the local file remains the only source of truth. From step 3 a few **new** things are read from the ledger: credit (local mirror, used for picking), the board, the collectors' window gate / voucher claims (`docs/design/quota.md`) -- they have no local counterpart to reconcile against, so this is not the "read flip" |
| `ledger flush` sends the queue to the NAS (all merge rules are in SQL) | Reconciliation (compare "until" after a week of shadowing), flipping to read the ledger first, demoting the local file to a mirror |
| DB writes always go "local queue first, scheduled flush"; step 3 exception: claim-type events from the server collectors (vouchers `voucher:` / `voucher-done:` / `voucher-failed:`, reminder dedup) are written synchronously (`ledgerdb.claim`), because they are inherently "whoever writes first does it" | Design §3.3's "write events such as rate limits to the DB immediately": the ledger is not read during the shadow period, so immediate writes buy nothing except a DB connection on the hot path; added with the read flip |
| Tables: `schema_version` `limit_obs` `limit_state` `quota_reading` `usage` `event`; step 3 (schema v2) adds `credit` `collector` | `account` (account registry: the account list still lives in code constants -- `codexauto.parse_accounts`, `apikeys.KEYS`) |
| `migrate-local`: collects unexpired entries from local legacy state (ready; run `--execute` after the owner has run admin.sql) | Deleting legacy state files (after the read flip); pod `state.json` `account_reset_at` is not collected (§2 item 3) |
| Shadow writes cover the pool's own state files | dev-harness's own cooldowns (`modeltiers.quotacool` Fable cooldown, `modelcall`'s `claude-cooldowns.json`) and records of codex runs being rejected: not written by the pool, so not shadowed in this step; do not expect them in the ledger when reconciling |
| New host slot `project_name` (each ledger row records "who saw it") | A built-in psql client in the pool (design §4.3 removes the `pgcli` / `sqltext` slots; this step still connects through them) |

## 2. Rollout: the owner runs the admin SQL once, then the tables are created

1. **Owner** (as DB admin, NAS harness database `10.0.0.5:5433`): run `deploy/ledger/admin.sql` (creates schema `model_accounts` owned by `harness_token`,
   revokes PUBLIC privileges, grants `harness_ro` USAGE on the schema; idempotent). Prerequisite: v0.3.0 of this repo is on remote main (the file is taken from remote main, the working tree is not touched).
   On the MacBook (any directory):

   ```bash
   git -C ~/src/model-accounts fetch -q origin && git -C ~/src/model-accounts show origin/main:deploy/ledger/admin.sql > /tmp/model-accounts-admin.sql && test -s /tmp/model-accounts-admin.sql && ssh nas 'cat > /tmp/model-accounts-admin.sql && test -s /tmp/model-accounts-admin.sql' < /tmp/model-accounts-admin.sql && ssh -t nas '/usr/local/bin/psql -h 127.0.0.1 -p 5433 -U <admin> -d harness -v ON_ERROR_STOP=1 -f /tmp/model-accounts-admin.sql; rc=$?; rm -f /tmp/model-accounts-admin.sql; exit $rc'
   ```

   `<admin>` = the admin role used in 2026-10 to run `deploy/claude-token/admin.sql` (dev-harness repo); psql prompts for the password interactively (hence `-t` on the last hop).
   Every hop is chained with `&&` and lands in a local file checked with `test -s` first: in a pipe `git show … | ssh …`, a failing `git show` (without pipefail) passes along an empty file,
   and psql runs an empty file with rc 0 = false success. Do not use `scp` to copy files to the NAS (it fails on Synology; dev-harness knowledge card `nas-no-scp-use-tar-over-ssh`).
   On the NAS, `psql` in a non-login ssh session is the DSM-bundled 11.x; the PG package's 17.x is at `/usr/local/bin/psql` (both checked with `--version` on 2026-12-01).
   The final `exit $rc` preserves psql's exit code (success prints a few lines of `DO` / `CREATE SCHEMA` / `ALTER SCHEMA` / `REVOKE`, rc 0).
2. **Create tables** (as `harness_token`, on any host machine that can reach the NAS, through the host's entry point, §7): `model-accounts ledger db init --execute`
   -> creates tables, grants `harness_ro` read on `RO_TABLES`, writes the schema version; finally prints the `db status` check (rc 1 on problems).
3. **Collect legacy state**: on each machine look at `model-accounts ledger migrate-local` first (read-only) -> `--execute`. Pod `state.json` `account_reset_at` is NOT collected
   (it mixes banner facts with threshold-based probe times and cannot be told apart; it expires within hours -- `ledgermigrate.py` header); exhaustion marks from before v0.3.0 that lack `src` are inferred from the raw `why` text,
   unrecognized ones are skipped and named in the result (rc 1).
4. Afterwards each machine's scheduled job runs `model-accounts ledger flush` (dev-harness registers it in its scheduler table; once Gideon is wired in, its own host runs it too, without conflict on the same tables).
   Register the scheduled job only **after** steps 1 and 2 are done: before that every tick is `not_initialized` rc 1.

Before admin.sql has run: shadow writes still record (accumulating in the local queue); `flush` returns `not_initialized`, sends nothing and drops nothing; once created, one flush drains it
(one flush runs at most `ledgerdb.MAX_ROUNDS` rounds, each round sends the queue as it was at that moment).

## 3. What each observation point records (call sites are always `ledger.shadow(lambda: ledgermirror.<function>(…))`, never raise)

| Local event (call site) | Ledger record (translation in `ledgermirror`) |
|---|---|
| A real Claude quota-header probe (`balance._probe_quota`; cache hits do not count) | One reading per window (source `C2`; standard windows the server did not return are recorded as "unreadable + reason"); server refuses -> `rate_limited` until the reset time in the quota headers; 401 -> `auth_failed` (with the first 8 chars of the token fingerprint); allowed -> `clear` (`probe`) |
| A real run hit a rate limit (`failover.note_reset`) | `rate_limited` until the time given by the banner / transcript (unparseable = until unknown) |
| One read-modify-write of API-leg state (`apileg.update`, before/after diff) | Subscription exhaustion marks, only from **fact** sources (hit a banner / switched over and hit it again, `apileg.MARK_SRC_FACTS`) -> `rate_limited`; threshold-based probe marks are not recorded; mark removed -> `clear` (`recheck`); API account cap -> `account_limit`; bad key -> `key_invalid` on scope `key:<first 8 of sha>` (blocks only that key, separate from the cap) |
| One read-modify-write of agy-leg state (`agyleg.update`) | Used up -> `quota_exhausted` (account id `ledger.AGY_ACCOUNT`, one for the whole fleet; recorded per quota group -> scope `family:<group>`, v0.6.2); local directory shows not logged in -> `not_logged_in` on scope `host:<machine>`; shows logged in -> clears that machine's cell |
| codex cooldown / release (`codexauto._update_health`) | Cooldown -> `rate_limited` (`auth_failed` if the reason looks like an auth failure), until-source `cooldown`; release -> `clear` (`reply`) |
| A real zero-token codex quota read (`codexquota.snapshot`; cache hits do not count) | One reading per window (source `X1`; unreadable -> reason recorded on window `all`) |
| One API-leg usage entry (`apileg.ledger_append`) | One `usage` row (same uid, replays are not double-counted) |
| An auth alert actually sent (`authalert.notify`) | One `event` (`auth_alert.sent`; no claim key during the shadow period, dedup still belongs to the local throttle ledger) |

"Not enough quota" as judged by pool thresholds (caller-supplied parameters such as `ACCOUNT_SESSION_MAX_PCT`) does **not** go into `limit_state` (that is policy, not fact,
and callers with different thresholds would conflict); readings go into `quota_reading` as-is, and the read flip will apply thresholds at read time.

## 4. Tables (`ledgerdb.init_sql`, schema version `ledger.SCHEMA_VERSION`)

| Table | One row is | Primary key | `harness_ro` |
|---|---|---|---|
| `schema_version` | One version row written at table creation | version | readable |
| `limit_obs` | One limit / clear observation verbatim (append-only; who, which machine, when it was seen) | uid | no |
| `limit_state` | Account x scope: current state recomputed from `limit_obs` (who is unusable now, until when, last seen / last cleared) | (account, scope) | readable |
| `quota_reading` | Latest reading per account x window x source (unreadable = null value with a mandatory reason, CHECK constraint) | (account, window_name, source) | readable |
| `usage` | One usage entry of a paid leg (raw doc) | id; uid unique | no |
| `event` | An event (claim-key column created up front; from step 3 automatic voucher redemption claims with it, `docs/design/quota.md`) | id; uid unique, claim_key unique | no |
| `credit` | Account x lot: the latest report of a credit (balance, kind, expiry date, where it was read; reset vouchers / workspace credits / AI credits live here too) | (account, lot) | readable |
| `collector` | One collector: time of the last run / success or not / raw error, time of the last success | name | readable |

**Schema v2 (step 3) is additive only**: re-running `db init --execute` upgrades (two new tables + version row 2, idempotent). A v1 database still accepts the five v1 record kinds; new record kinds the DB cannot accept
(`ledger.KIND_MIN_VERSION`) are moved to the local `held.jsonl` while the rest is sent, and flush returns `schema_outdated` (rc 1, nothing dropped); after the DB upgrade the next flush moves them back and sends them.
`db status` also says "re-run db init".
`credit` accepts only reports with a newer `reported_at`; `collector`'s "last run" accepts only newer, "last success" takes the max -- both independent of flush order across machines.

Account ids: `claude:<name>` `codex:<name>` `claude-api:<name>` (the account an API key belongs to) `agy:google` (`ledger.claude_id` etc.).
States / sources / evidence are closed vocabularies in `ledger`; an unknown state value read back -> treated as "this account is unusable right now, until the time on that row" (design §9.3, implemented with the read flip).

## 5. Merge rules (why flush order across machines does not change the result)

The full text is in the `ledgerdb.py` header and `recompute_sql` (the code is authoritative; this only gives the idea): limit / clear observations are **append-only** in `limit_obs`; the `limit_state`
row is recomputed each time from **all** observations for the key -- limits before the most recent clear (positive evidence) are void; of the rest only those with the newest credential fingerprint and those without one count;
among those the latest until wins (unknown = infinitely late); nothing left = state `none`. "Append + recompute" for a key runs in one transaction after taking the key's advisory lock
(locks within a chunk are taken sorted by account x scope, so two machines cannot deadlock each other). Readings in `quota_reading` accept only newer ones (max); `usage` / `event` are recorded once per uid.
The design doc §3.2 (2) originally said "merge one row in place": when the clear arrives later you cannot tell which limit preceded it, so the result depends on arrival order (pitfall card
`docs/pitfalls/ledger/limit-state-must-not-merge-in-place.md`). The observation log is pruned only before the most recent clear (`ledgerdb.prune_sql`, keeping `OBS_KEEP_DAYS` days).

## 6. Local outbox (`ledger.py`)

- Location: `state/model-accounts-ledger/` under the host root (env `MODEL_ACCOUNTS_LEDGER_DIR` overrides it; the probe sandbox rewrites it via the `ledger_path` slot).
  `outbox.jsonl` (to send, locked append) · `inflight.jsonl` (the batch flush is sending; kept if unfinished and sent first next time) · `rejected.jsonl` (explicitly rejected by the DB) ·
  `held.jsonl` (new record kinds the DB schema is too old to accept; the rest is sent, and after the DB upgrade the next flush moves them back into the outbox; `ledger status` returns rc 1 while it exists) ·
  `last-flush.json` (result of the last flush) · `credit-mirror.json` (local credit mirror, `docs/design/legs.md` §7) · `statusline-*.json` (statusline throttling).
- Hot path: only appends to a local file, waits for the lock at most `ledger.LOCK_TIMEOUT_S`; if it cannot persist it says so once on stderr and never changes the caller's return value;
  once the queue is full (`ledger.OUTBOX_MAX_BYTES`) nothing more is appended -- `ledger status` reports "full".
- flush: only one per machine at a time (`ledgerdb.FLUSH_LOCK`; someone else sending -> `busy`, not a failure); under the append lock it only renames outbox to inflight (no DB),
  outside the lock it sends in chunks (`ledgerdb.CHUNK` records per transaction), and after a clean send continues with the next round of new arrivals; an empty inflight is deleted (so it does not block future flushes).
  Unreachable / timeout / transient error / **DB-level error** (disk full, permissions, read-only, missing table ...) -> keep the whole batch for next time (writes are idempotent); only SQLSTATE 22 / 23 (this record's own fault,
  `ledgerdb.DATA_SQLSTATE_CLASSES`) are picked out one by one and moved to rejected, the rest is sent; after fixing, `flush --requeue-rejected` moves them back for resend. Ledger not created -> nothing touched.
- Reconciliation happens after a week (design §9.2): compare "until" in `ledger show` with what each machine's local files decide; this step does not implement "read the ledger first".

## 7. CLI (`model-accounts ledger …`, implemented in `ledgercli.py`)

```bash
model-accounts ledger status [--json]                    # local queue (no DB); any rejected / unparseable lines / was full -> rc 1 (also with --json)
model-accounts ledger flush [--requeue-rejected] [--json]   # send to the NAS (refreshes the local credit mirror after a clean send); unreachable and the host says this machine may be unreachable -> rc 0
model-accounts ledger show [--account claude:claude_all] [--json]   # read-only view of limit_state and readings
model-accounts ledger migrate-local [--execute] [--json]
model-accounts ledger db init [--execute]                # without --execute it only prints the DDL
model-accounts ledger db status [--json]                 # check schema / tables / version / harness_ro privileges
```

The DB-connecting commands (flush / show / migrate-local --execute / db) use the host-injected `pgcli` (`tokenstore.cli_for`, identity `harness_token`):
**they must run inside a host** (dev-harness: its entry point injects the host before calling `model_accounts.cli.main`). This repo's `bin/model-accounts` has no host: only `version`,
plus `status` when env `MODEL_ACCOUNTS_LEDGER_DIR` is set (with an unknown host root it returns rc 1 and says what to do, no stack trace). `migrate-local --execute` with a source that could not be read -> rc 1,
naming which one. Exit-code semantics are in the `ledgercli.py` header.

## 8. Tests

`tests/test_ledger_outbox.py` (record constructors, redaction, queue, flush chunking / retry / rejection, fake PgCli) · `tests/test_ledger_mirror.py` (each observation point really records,
and what it records) · `tests/test_ledger_sql.py` (shape of DDL and merge statements) · `tests/test_ledger_migrate.py` · `tests/test_ledger_cli.py` ·
`tests/test_ledger_v2.py` (step 3: credit / collector records and SQL, flush against a v1 DB, `credit set` end to end) ·
`tests/test_ledger_pg.py` (**real PG**: merge rules, arrival-order independence, admin.sql + db init privileges, flush end to end; runs only with env `MODEL_ACCOUNTS_PG_TESTS=1`,
skipped otherwise). Where PG comes from (`tests/pgtmp.py`): local `initdb` / `pg_ctl` / `psql` -> a throwaway cluster (unix socket only); no server binaries but a throwaway PG container running ->
point env `MODEL_ACCOUNTS_PG_TEST_HOST` / `MODEL_ACCOUNTS_PG_TEST_PORT` at it (loopback addresses only). Any change to the SQL in `ledgerdb` must be run for real
(together with the mutation probe `devtools/mutation-specs/ledger_pg.json`). How it was run on 2026-11-30: on 1.4, `docker run --rm … -p 127.0.0.1:55439:5432 --tmpfs …` started the same image as the dev-harness
test lane (pgvector/pg17), and rusty (which has a libpq psql) ran against its loopback port through an `ssh -L` tunnel; wait for TCP readiness (`pg_isready -h 127.0.0.1`),
because during container init the unix socket reports "ready" once and then restarts.

## 9. Known limits (left over at the end of the second review round; no decision depends on them during the shadow period; to handle before the read flip)

- When a limit and a clear for the same (account, scope) have **exactly the same** observation time, the clear wins (`recompute_sql` uses strict greater-than).
- Advisory locks are sorted per record, not across all keys in a transaction: a clear with several scopes could in theory deadlock with another flush (all current call sites produce
  single-scope clears); if it does happen PG returns 40P01, which is not a data error, so the whole batch is kept for next time and nothing is lost.
- `apileg.mark(src=…)` without a source = not recorded in the ledger (conservative, does not affect local decisions); dev-harness's own tests call `AL.mark` directly without it.
