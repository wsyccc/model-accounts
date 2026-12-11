# The two legs beyond subscriptions (area `legs`) — API-key leg, agy leg, context carry-over on engine switch

> Manual for this area (the `legs` area in `devtools/lib/kb.py::AREAS`; read it in full before changing `apileg` `agyleg` `agyshim` `agyauto` `enginecarry` `apikeys` `credit` `agypool` or
> `agy_quota_markers.json`). The code was moved verbatim from dev-harness `lib/agentkit/` on 2026-11-30 (step 1 of the move, `docs/design/accounts.md` §2);
> the original decisions, measured facts and known limits live in the **dev-harness repo** `docs/design/account-failover.md` §5.8 (API leg) / §5.11 (agy leg) / §5.12 (engine switch).
> Each module's header comment is the full specification (do not restate it here).

## 1. The ladder (Claude family; one ladder — do not build a separate one at a call site)

Switch between subscription accounts (`failover`) → if that fails and every subscription account on this host that has a setup-token is recorded as exhausted → **agy leg** (the Opus that agy bundles, free;
only registered call sites use it) → **API-key leg** (paid) → otherwise wait for the subscription to recover, as before. Neither leg is **sticky**: every process spawn re-decides, and as soon as a subscription recovers we go back to it.
The design's five-rung ladder (§2) and the related decision (§12: Gideon may also use the paid key when both of its accounts are exhausted; the agy key is an AI Studio key and is not a Claude fallback)
land in later steps; at this step the behaviour is identical to the original dev-harness.

## 2. Modules

| Module | Responsibility | Spec / entry point |
|---|---|---|
| `apileg` | Tier 3: records "which subscription account is exhausted until when", decides whether a claude spawn should switch to the API (on recheck, probe with the subscription credentials first), key discipline, Anthropic account limits, audit trail | `apileg.py` (`mark` `engage` `overlay` `record_session_end` `note_cost` `is_api_account_limit` …) |
| `agyleg` | agy-leg checks: installed / logged in (never probed with a real `agy -p`), whether the model is in the catalog, whether the claude command line can be translated (`FLAG_RULES` / `REFUSE_WHY`), exhausted until when, rerouting at spawn time (`route`) | `agyleg.py` |
| `agyshim` | A claude-shaped shim (started by dev-harness `bin/claude-agy`): takes claude's command line, runs agy, emits claude-shaped output; if quota is exhausted / not logged in and nothing has been emitted yet → immediately runs real claude via the next tier | `agyshim.py::main` (any failure falls back to real claude) |
| `agyauto` (half) | agy stream-json parsing + quota / auth classification (`classify_result` → `FAIL_QUOTA` / `FAIL_AUTH` …) + locating the agy binary | `agyauto.py` + marker list `agy_quota_markers.json` |
| `enginecarry` | On a claude ↔ agy engine switch, carries a **transcript excerpt** of the original session into the new session's first turn (session files cannot move across engines); never raises; if it cannot carry, falls back to the old behaviour | `enginecarry.py` (same switch as `carryover`: `ACCOUNT_SESSION_CARRYOVER`) |
| `apikeys` · `credit` · `agypool` | Step 3: paid key registry / entry / usability (§6), spending credit early (§7), agy-family account picking (§8) | Each module's header comment |

Only half of `agyauto` moved: the engine=agy pod half (`build_command` / effort vocabulary / `should_handoff_to_claude` /
`plan_handoff_to_claude` / `preflight_check`) is engine selection and stays in dev-harness (design §5.1).

## 3. Key and credential discipline

- The source of truth for the Claude API key = the `anthropic-api:claude` row of `harness_secret.service_keys` on the NAS, fetched through the host slot `secret_fetch`;
  it lives only in memory and is injected only into the env of that one claude child process. It is never written to disk, argv, logs, the ledger or DMs; messages show only the first 8 hex chars of its sha256.
- Spending limits are **not** set in this repo (they are configured in each provider's console; when hit, the provider errors → `mark_api_limit` marks the key unusable, no retry storm, one DM).
- Notifications (`apileg` header + `claim_dm`): both subscription accounts exhausted → automatic switch to the API key; subscription recovered → automatic switch back. **Both go only into the daily digest**
  (host slot `notifier.digest`, source `claude-api`, levels `ENTER_DIGEST_EVENT` = `account_switched` / `EXIT_DIGEST_EVENT` = `fault_recovered`;
  one line per exhaustion period) — self-healing succeeded and only the billing state changed, so no human decision is needed. Only if the digest cannot be written do we fall back to a DM:
  the "enter" DM is not repeated within `DM_GAP_S`; the "exit" DM is sent only if this period's "enter" was actually DMed. Key unavailable / key invalid / account limit reached still alert via DM.
- In subscription mode, `ANTHROPIC_API_KEY` and the leg's marker keys are always stripped (`childenv.should_strip`): it would override `CLAUDE_CODE_OAUTH_TOKEN`.

## 4. Locations and switches

- API-leg local state: `state/claude-api-leg.json` under the host root (env `HARNESS_CLAUDE_API_LEG_STATE`; probe sandboxes go through slot `ledger_path`).
- agy-leg local state: `state/claude-agy-leg.json` under the host root (env `HARNESS_AGY_CLAUDE_LEG_STATE`): login state / catalog cache, exhausted-until,
  agy session ↔ claude session mapping. Shim location: `bin/claude-agy` under the host root (`agyleg.shim_path`).
- **"Exhausted" is recorded per quota group** (v0.6.2): agy's two quota groups (Claude / GPT, and Gemini; group names and model prefixes in `agyleg.QUOTA_GROUPS`) are independent.
  When the shim hits a limit it records it against the group of **the model being run** (`mark_exhausted(group=agyleg.quota_group(model))`); usability checks only the group about to run (`usable(group=…)`;
  the Claude-family agy account = `agyleg.CLAUDE_GROUP`); a successful run clears only that group (`clear_exhausted(group=…)`). Unrecognized group = the whole leg (old behaviour, `exhausted` in the state).
  Pitfall card `docs/pitfalls/legs/agy-quota-groups-are-separate.md`.
- **agy sessions resume only on agy**: when `--resume` targets an agy session in the registry, Claude-family picking offers only the agy rung (subscription accounts / API keys cannot resume it); spec `claudepool.session_of`
  (`docs/design/pick.md` §10).
- Switches: `CLAUDE_API_FALLBACK=0` disables the API leg; `AGY_CLAUDE_LEG=0` disables the agy leg; with the master switch `ACCOUNT_FAILOVER=0` off, neither leg acts.
- Since step 2 (v0.3.0), every read-modify-write of both state files is **shadow-written** to the NAS ledger (the before/after diff of `apileg.update` / `agyleg.update`, `ledgermirror.apileg_diff` /
  `agy_diff`; the API leg's usage `ledger_append` goes into the ledger's `usage` as the same row); decisions still read only the local file. There is one agy account id for the whole fleet (`ledger.AGY_ACCOUNT`;
  every machine is logged in to the same account), while "not logged in" is recorded per machine (scope `host:<machine>`). What is recorded: `docs/design/ledger.md` §3.

## 5. Host slots used

`secret_fetch` `api_ledger` `notifier` `ledger_path` (`apileg`) · `tiertable` (`agyleg.claude_model_of`) ·
`transcript_flow` `text_redact` `project_dir_name` (`enginecarry`, via `carryover`; if the redaction slot is not injected → nothing is carried; never fall back to sending raw text).

## 6. Paid API keys (`apikeys`, step 3 v0.4.0)

Registry `apikeys.KEYS` (the only copy in the pool): account id → which row of the NAS `harness_secret.service_keys`, which family, and which env key it is passed through at spawn.

| Account id | NAS row | Family | env | Used by |
|---|---|---|---|---|
| `claude-api:claude` | `anthropic-api:claude` (= `apileg.KEY_ROW`) | claude | `ANTHROPIC_API_KEY` | Tier-3 API leg (spec still in `apileg`) |
| `codex-api:codex_a` | `openai-api:codex_a` | codex | `CODEX_API_KEY` | `codexpool` paid rung (dedicated CODEX_HOME, `docs/design/codex.md` §7) |
| `agy-api:gemini` | `gemini-api:agy` | agy | `GEMINI_API_KEY` | agy-family paid rung (AI Studio key ⇒ Gemini only; by design not a Claude fallback, decision V4) |

- **Entry** (by the operator; read from stdin without echo; through host slot `secret_put`, which dev-harness wires to `servicekeys.store_put`): `model-accounts api put-key <account id>`;
  prints only the first 8 chars of the sha256 and the rev. To inspect: `model-accounts api key-status` (present or not, sha prefix, whether the local state is blocking it; never prints the key).
- **Limit reached / out of money** (by design, limits are configured on each provider's platform and surface as errors) → `apikeys.mark(account_limit)`: the local state disables this key until
  `LIMIT_RECHECK_S` later, then tries once more; after a top-up / limit raise, `model-accounts api clear-limit <account id>` clears it immediately.
  **Key rejected** → recorded as bad by sha256; replacing the key clears it automatically. How raw failure text is classified: `apikeys.classify_failure` (per-provider marker lists `LIMIT_MARKERS` / `INVALID_MARKERS`).
  Reports carry the sha of the key that was actually used (`Choice.key_sha` / `--key-sha`): do not let a late failure be recorded against the key that is current "now" — a key swapped in meanwhile would be wrongly blamed.
- Local state unreadable / cannot be locked → that key is **treated as blocked** (cannot decide ≠ not blocked; `apikeys.UNREADABLE`); fix or delete that file before use.
- The paid rung (not the "spend early" one) also consults credit: if the mirror is fresh and every lot registered for this key is at the safety margin / void / unestimable → skip (`credit.paid_gate`);
  no mirror / no lot registered → treat as postpaid and proceed (limits live on the platform; by design we do not manage this, the operator configures limits and tops up occasionally — do not change this to "spend only gifted credit").
  If every registered lot is a monthly renewing grant, all voided this period, and the next period has not been read yet → same as nothing registered (v0.5.0, `credit.key_view`).
- Local state: `state/model-accounts-keys.json` under the host root (env `MODEL_ACCOUNTS_KEY_STATE`), with the same entry shadow-written to the ledger's `limit_state`
  (account limit scope `all`, bad key scope `key:<first 8 sha chars>`). We do not add a separate spending limit on our side.

## 7. credit: spend gifted credit early before it expires (`credit`, step 3 v0.4.0)

Decision (2026-11-30): rule 6 + "the program reads credit expiry itself" (A: ego on friday reads the three providers' billing pages; if it cannot, it reminds someone to enter it by hand). The full spec is in the `credit.py` header.

- **Data**: one row per lot in the ledger `credit` table (`docs/design/ledger.md` §4). There is exactly one write path, `model-accounts credit set <account id> --balance … --kind gift|purchased|postpaid
  [--amount …] [--expires YYYY-MM-DD] [--starts YYYY-MM-DD] [--cycle-day D] [--lot …] [--source manual|billing_page]`: queued locally, flushed immediately, local mirror refreshed;
  if delivery fails, rc 1 (the record stays queued for the next delivery). The billing-page reader (dev-harness side, ego on friday) calls the same command with `--source billing_page` when it reads a value;
  if it cannot read / the login expired → the reader asks the operator to log in again or enter it by hand (fallback B). Used up / voided: `model-accounts credit clear <account id> <lot> --kind …`.
- **Monthly renewing grants** (v0.5.0; requirement: "Claude grants $200 every month"; measured on the billing page: starts 2026-11-28, voids 2026-12-28, face value 200):
  recognized by `credit.cycle_of` — `--cycle-day D`, or `--starts` / `--expires` read from the billing page for the same account exactly one calendar month apart (do not hard-code which provider or which day).
  When recognized: the spend-early window = the last `EARLY_DAYS_SHORT` days of the month; `next_grant_at` = the next period's grant date (= the moment this period voids; once past, step forward by whole months).
  So it is enough for the reader to fill in both dates from the billing page (`--starts` + `--expires`); no separate "monthly grant" flag is needed.
- **Numbers for the dashboard / HA**: `credit.face_view` — per lot `face` (face value) / `used` (face − remaining) / `remaining` + `remaining_basis`
  (`reported` = exactly what the `source` reported at `reported_at`; `estimated` = reported − spend recorded in the ledger since then, `spent_since`; `unknown` = never reported) /
  `expires_at` / `next_grant_at` (null if not a monthly grant) / `cycle`. The dashboard includes these as-is in `quotaboard.CREDIT_LOT_KEYS` (`docs/design/quota.md` §1).
- **Inspect**: `model-accounts credit list [--json]` (connects to the DB): each key's position among the paid rungs, each lot's estimated balance / void date / why it is or is not promoted.
- **The picking hot path reads only the local mirror** (`credit.mirror_path`, the same directory as the ledger's pending queue): refreshed after a clean `ledger flush` (or `credit sync`).
  Mirror not refreshed for more than `MIRROR_MAX_AGE_S` = unestimable = **no early spending** (the paid rung still follows "is paid usage allowed").
- **Reminders** (`credit.judge` returns `reminders` text: `promoting` fewer than `REMIND_DAYS` days to void and money will be left / `refresh_balance` balance too old while in use, or an "insufficient balance" hit after the balance was reported /
  `at_margin` reached the safety margin): sent by the `credit` step of the quota collector on server (`collect.collect_credit`), at most one per lot per kind per day (deduplicated by a ledger claim key, so four machines and two projects send it only once).
- Known limits (stated plainly): the estimated balance can only subtract the ledger `usage` rows that carry a cost — only Claude's API leg records them; **the codex / agy keys record no spend at all in this version**,
  so their estimated balance does not decrease between two balance reports, and "will normal usage use it up" cannot compute a daily average (treated as 0). The safety net is the billing-page reader refreshing the balance **daily**
  (no early spending if the balance is older than `STALE_DAYS`), plus marking the key unusable immediately on an "insufficient balance" hit (§6). Closing this gap requires recording usage on the codex / agy key legs; it is scheduled for later.
  Whether a gifted credit is "one lot per period" must be stated on first entry (`--cycle-day`). **Re-reading the billing page right after** an "insufficient balance" hit is done by the dev-harness reader
  (`docs/integration/dev-harness.md` §7 item 12).
  ⚠ Consequently: once a codex / agy gifted credit is promoted to the front, overspending between two balance refreshes is not caught by the estimate and spills into later money (at most one day's worth); it stops only at the "insufficient balance" hit.
- Reminder 4 from design §2.5 (a per-period automatic grant not renewed on time) is not in this version (the next grant date is visible on the dashboard, `next_grant_at`); in `refresh_balance`, "hit insufficient balance" only counts records in the local state of the machine running the collector.

## 8. agy-family picking (`agypool`, step 3 v0.4.0)

An engine=agy pod (dev-harness engine selection) asks "use the agy login or the Gemini API key": full spec in the `agypool.py` header
(since v0.5.0, optional parameters `tiers` / `record`, same as `docs/design/codex.md` §7; when a Gemini model is in the tool order, `pool.pick_for` asks, `docs/design/pick.md`).
Since v0.5.0 the agy shim (`agyshim`) honours env `agyleg.NO_FALLBACK_ENV` (= "1"): when it cannot run it does **not fall back** to real claude / API key; it fails honestly, printing to stdout / stderr
one line of `agyleg.NO_FALLBACK_TAG` + `quota` / `auth` / `unavailable` + reason (always set when the pool's generic picker hands out an agy account; unset = old behaviour). The login rung looks at `/usage` read with zero quota
(skipped only when the Gemini group is exhausted; if it cannot be read, try anyway); the key rung follows §6's discipline; gifted credit about to expire is promoted ahead of the login per §7.

```bash
model-accounts agy pick --caller dev-harness/agyrunner --env-file "$f" --json   # login rung: GEMINI_API_KEY blanked (stripped) in env; key rung: written only to a 0600 file
model-accounts agy report agy-api:gemini --limited --text-file "$err" --key-sha <key_sha returned by pick>   # record only when the key is out of money / rejected; never for the login rung
```

All unusable → rc 75 (same as `codex pick`). The Opus bundled with agy (rung ② of the Claude family) does not belong here; it is still `agyleg` (§2). Tests: `tests/test_agy_pool.py`.

## 9. Tests

`tests/test_claude_api_leg.py` (the spec half: marking / recheck / key discipline / account limits) · `tests/test_claude_agy_leg.py` (spec and shim) ·
`tests/test_engine_carry.py` (excerpt rendering, falling back to old behaviour when nothing can be carried). The half that tests dev-harness call-site wiring (`podspawn` / watcher / registry) stays in dev-harness.
Added in step 3: `tests/test_api_keys.py` (registry matches the decisions, failure classification, local state, entry) · `tests/test_credit.py` (§7's hand-computed examples) ·
`tests/test_agy_pool.py` (§8).
