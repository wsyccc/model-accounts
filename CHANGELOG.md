# CHANGELOG

One section per version, `## X.Y.Z` (matching `src/model_accounts/__init__.py::__version__`, lint `tests/test_release.py`; when
pushing a `vX.Y.Z` tag, pre-push checks again, and the tag must be on remote main). Each section states: what changed, and
**what callers must do** (re-pin or not, config changes or not).

## 0.6.2

Pod sessions running on agy were judged "original account unusable" and moved to a paid key → the pod got stuck (2026-12-08,
rusty p1 / p4). Three root causes, all in the pool:
- **agy "exhausted" is recorded per quota group** (`agyleg.QUOTA_GROUPS`: `claude_gpt` / `gemini`): the shell hitting the Gemini
  limit used to mark the whole leg exhausted, blocking agy-hosted Opus for an hour too. Now `mark_exhausted` / `usable` /
  `clear_exhausted` all take `group` (the agy-style accounts of the Claude family = `agyleg.CLAUDE_GROUP`); unknown group = whole
  leg (old behavior). The state file gains a key `exhausted_groups`, and the ledger shadow-writes with scope `family:<group>`
  (`docs/design/ledger.md` §3). `agyleg.status()` gains `exhausted_groups`.
- **The agy cell recognizes agy sessions**: when translating the command line, `claudepool`'s agy cell now looks up the session
  registry (previously `conv_of` was hard-coded empty, so agy sessions were rejected as "a claude session can't be resumed on agy").
  Measured (rusty, 2026-12-08): an agy session resumed with a different model (started on sonnet, continued with
  `--conversation` on `claude-opus-5-5-high`) does resume.
- **Session affinity** (`claudepool.session_of`, `docs/design/pick.md` §10): if `--resume` in `argv` is an agy session →
  subscription accounts / API keys are not candidates (reason key `session`, stating that only "drop --resume and start a new
  session" can reach a Claude account; `Wait.until` counts only the agy side); if it is a claude session whose transcript exists
  in only one subscription account's directory → that account goes first when it has quota.

**What callers must do**:
- **dev-harness: bump the pin** (`bin/model-accounts-pin sync --tag v0.6.2`). `poolpick` / pod-watcher / pod-resume take effect
  without code changes: the `claude["argv"]` they pass to `pick_for` already carries `--resume`. After the upgrade, rusty p1 / p4
  get `agy:google` on the next tick (Opus, continuing the original agy session).
- Suggested follow-ups for dev-harness (not needed to unstick this case, but cleaner): ① after a failed transcript move,
  `poolpick._pick` "re-picks only within the original account" by passing `order=[original]` — that only restricts the subscription
  tier, the paid tier is still offered, and when a claude session can't be moved it returns to the same key and again judges "the
  original account is unusable too"; instead put the just-failed account into `avoid` (or ask only for `tiers=("subscription",)`).
  ② when switching to an agy-style account, the `config_dir` written back to pod state is still the subscription account's
  directory (seen on p1: "google (config dir ~/.claude_all)"), so the next switch back to a Claude account skips the transcript
  move because `current_config_dir == new_cfg`; the pool now recognizes the session itself and isn't misled, but that state field
  is wrong.
- Gideon: no change (no agy sessions).

## 0.6.1

- **Plans of the two Claude accounts** (from the billing page, 2026-12-05): `claude:claude` = Max 20x, `claude:claude_all` = Max 5x,
  registered in `plans.ACCOUNT_PLANS`.
  ⚠ **Officially, Max 20x is now called Ultra, and what is published is "weekly quota = 10 × Pro"; verified accounts have no
  5-hour limit** (support.claude.com 17728952, transcribed 2026-12-06); the requirement is "officially published relative
  multipliers", so it is registered as `claude-ultra`: 7d = 10 × Pro, 5h = not published (20× is not invented). Cross-plan
  conversion uses each window's own multiplier (`plans.scale_of(account, window)`, `taskcost.plan_factor(…, window)`).
  **To review**: to use 20×, change one line in `plans.PLANS["claude-ultra"]`.
- **Reserve line** (new module `reserve`, decided 2026-12-05; `docs/design/pick.md` §2a): each account can register "once a window
  reaches this line, stop handing it to automated tasks"; no line by default.
  Currently registered: `claude:claude` 7-day weekly quota **≥ 90%** (per-model weekly axes count too); `claude:claude_all` has
  none (may be used up). At the line = verdict `usable=False` + `reserved` (which window / used / line / reset time), with a reason
  starting with "reserve line reached"; for automated tasks it is equivalent to no quota and picking moves on down the order;
  "enough to finish" also respects the line (used + estimate > 90% → not given). Applies to: `claudepool` (generic Claude
  picking), `pool.pick_for` (including the D1 live probe), `balance.probe_account` (dev-harness pick-account / failover /
  `account-failover status`); the `status` line shows "⏸ no longer used by automated tasks"; `quota board` cells gain
  `reserve_pct` / `reserved` / `reserve_note`, and accounts gain `reserve` — **HA / Gideon show "reserve line reached",
  ⛔ not "exhausted"** (a cell at 100% is exhausted and is no longer marked reserved). `model-accounts task plans` lists reserve lines.
  - A window with a line whose **usage can't be read** = can't tell → `usable=False` + `quota_unknown` (reason "reserve line
    undecidable"), ⛔ not treated as below the line: `pick_for` handles it under the "probe inconclusive" rules, and the old
    balancer simply doesn't hand it out (next item).
  - Old balancer `balance.balance` (`python -m accounts.balance`): neither the "probe inconclusive" tier nor the fallback tier picks
    an account that can't be ruled out as at the line (at the line, even if it also hit another limit; or the line's window is
    unreadable); if only such accounts remain → **rc 75 (`EX_NO_ACCOUNT`) + empty stdout**;
    the single-logged-in-account shortcut is not taken for accounts with a line. The owner's own interactive sessions pass
    `--owner-session` (`honor_reserve=False`) and are not bound by the line.
  - `balance.headroom(session%, weekly%, account)` computes headroom against the line when given the account name
    (without it = against 100).
- **Estimate calibration wrap-up** (leftovers from round 2 of the v0.6.0 dev-review; `docs/design/pick-calibration.md`):
  - Hard gate `task calib-gate`: conditionally executed reads don't count as a full read (which words count as "conditional" lives
    only in `calibgate.GUARD_WORDS` / `_guarded`); a read whose time (tool_result timestamp) is earlier than the summary file's
    mtime (tolerance `READ_SKEW_S`) doesn't count — after rerunning calibrate on the same day you must re-read; no timestamp
    doesn't count. "Latest summary / stale" is determined by a single read (`taskcalib.latest`), and the block message points to
    `task calibrate --from-ledger --out-dir …`.
  - **`calibration.json` older than `taskcalib.MAX_AGE_S` (3 days) or without a generation time = stale**: correction factors /
    conversion tables are no longer applied, and **the gate blocks outright** ("summary too old, fix calibrate first")
    — if server's daily calibrate stops for a few days, every session submitting estimates gets blocked (this is "can't tell →
    block", not a malfunction).
  - A sample's `usd` records only API-equivalent dollars (tokens × official price); real money paid is recorded separately as
    `cost_usd`. Old v0.6.0 samples recorded as `usd_kind=actual` are recomputed from tokens.
  - `task calibrate`: a corrupt in-flight ledger (`samples` not a list) or no source at all (no `--state`, default file missing,
    no `--from-ledger`) = not published.
  - In calibration pairs, segments resumed across plans are first converted to the plan of the first segment's account (unknown
    multipliers are marked `plan-assumed`); multiple attempts of the same task are split at `ok` (also split across metering), so
    the second attempt's samples are no longer merged into the first.
  - Settled spend: in this release **no key** feeds `pick_for` ticket spend into the credit mirror (`taskcost.SPEND_IN_MIRROR` is
    empty; the Claude API leg only records to the ledger for sessions started through the overlay) → a finished charge is released
    only when that key next reports its balance (`reported_at`), kept at most `SETTLED_KEEP_UNMIRRORED_S` (7 days).
  - When the in-flight ledger is corrupt, `update` moves the original aside to `.malformed-<time>`, ⛔ and never writes a
    "corrupt" marker back to disk.
- **API leg goes into the digest** (DM review): "both subscription accounts exhausted → automatically switched to the API key" no
  longer sends a DM; it is recorded in the daily digest (event `account_switched`, source `claude-api`, one line per exhaustion
  period); only if the digest can't record it does it fall back to a DM (throttled by `DM_GAP_S`). The "switched back to
  subscription" notice still goes into the digest, and falls back to a DM only if "enter" actually sent a DM.
  DM state moves to v2 (old state is migrated on read; being mid-exhaustion at upgrade time does not trigger an extra message);
  if state can't be written = neither side claims it, retry next round.
  Key unavailable / key invalid / account limit reached are still DM alerts.
- **Removed codexauto's interactive relay** (no longer used by dev-harness): removed the headless three-account relay
  `execute_prompt`, cross-account handoff prompts, sessions, "run codex once" (`run_codex` / `build_command` / sandbox profiles /
  `writable_problem`), model tiers (`DEFAULT_MODEL` / `model_of`), the CLI entry `main`, and the Node supervisor
  `codexauto_supervisor.mjs` (along with `supervisor_config` / `store_pull_command` / `codexrejected.supervisor_settings`); package
  data is now only `*.json`.
  `codexauto` keeps account order / cooldown ledger / state dir / NAS credential check / failure classification
  (`docs/design/codex.md` §3). The host slot `model_route` is no longer used inside the pool (the slot name stays).
  `python -m model_accounts.codexauto …` now returns rc 2 + an explanation on stderr (no silent success). Env no longer read by the
  pool: `CODEX_AUTO_NODE_BIN` `_YOLO` `_NETWORK` `_SANDBOX` `_TIMEOUT_SECONDS` `_CONTEXT_CHARS` `_MAX_SWITCHES` `_MODEL`
  `_REASONING_EFFORT` (full names in `docs/integration/dev-harness.md` §10 item 6).
- What callers must do: when **dev-harness** bumps the pin with `bin/model-accounts-pin sync --tag v0.6.1` it **must in the same
  change** remove references to the deleted parts, or the full suite goes red —
  itemized in `docs/integration/dev-harness.md` §10: the owner manual-entry shape families `exec.owner` `tui.remote` `tui.native`
  `exec.resume` `app_server.listen` in `lib/codexprobe/shapes.py` and the matching rows in `lib/codexprobe/baseline.json`; the
  `codexauto.py` / `codexauto_supervisor.mjs` registrations in `lib/codexspawnsites.py` and `lib/modelroute/sites.py` (then
  regenerate the model-route call-site table); the supervisor / relay cases in `tests/test_codex_auto.py`
  (and the other tests and mutation entries listed in §10 item 4, including the `-m codexauto` line in
  `test_dash_m_entry_points_still_work`, the anchor in `quota_probe_bk13edb10b.json`, re-checking all mutation anchors under
  `lib/model_accounts/`, and the `test_account_quota_probe` / `test_account_balance` / `test_account_failover` cases whose numbers
  the reserve line changed); obsolete env / the deployment entry installing Node for the supervisor (§10 item 6); after the API
  leg's "enter" moved to the digest, dev-harness tests / mutation entries / faultdecl declarations asserting a DM (§10 item 7);
  the three reserve-line spots: `pods/bin/pick-account.sh` treats the balancer's rc 75 as "no account" (⛔ don't fall back to the
  first logged-in account; **change it in the same upgrade**), any place picking accounts for the owner's interactive session
  passes `--owner-session`, and `lib/carddispatch/world.py` passes the account name to `headroom` (§10 item 8).
  **`~/.codex_auto` can't be deleted wholesale yet**: codexpool cooldowns still write the local `accounts.json`; delete it once pool
  cooldowns switch to reading the NAS ledger.
  **Gideon / HA**: the board shows `reserved` (reserve line reached ≠ exhausted); places that judge accounts by weekly quota
  themselves switch to `reserved` or directly to `pick_for` (`docs/integration/gideon.md` §2–3).
  **Owner**: the Ultra cell is 10× (official), not 20× — say so if it should change; server's daily calibrate must keep running
  (summaries older than 3 days make the estimate gate block).

## 0.6.0

- **Decisions of 2026-12-06 on `pick.md` §9 implemented** (design doc `docs/design/pick-calibration.md`):
  - **D1 live probe when unreadable**: when `pick_for` can't read a reading while judging "enough" → probe live once first (Claude
    subscription accounts really send one very short message and read the quota headers, bypassing the cache; codex / agy do another
    zero-quota read), then judge (also probe first on cold start with no estimate or when no window is readable); a live probe that
    finds rate-limited / exhausted / auth failure = not enough, move down the order; only if still unreadable is it handed out blind
    as before (`blind`), with paid tiers last. `Ticket.probed` marks a live probe. Picking probes are not gated by the scheduled
    collector's window gate (trade-off in design doc §3).
  - **D3 plan registry** (`plans`, `model-accounts task plans`): the three codex accounts measured = ChatGPT Business (id_token claim
    `chatgpt_plan_type=team`); agy = Google AI Pro;
    **the plans of the two Claude accounts can't be measured (setup-token can't read account details); registered as unknown,
    pending input**. Plans are converted using officially published relative multipliers (Max = 5 × Pro; Business = Plus tier);
    no subscription token quotas are officially published, so no numbers are invented.
  - **D4 token basis**: `finish(usage=…)` records tokens actually spent (CLI `task finish --usage-json`; claude JSON output is
    read automatically), converted to API-equivalent dollars at official prices; estimates first estimate tokens, then convert to
    percentages via a self-calibrated "≈ N window percentage points per dollar" from samples (own account → same plan → other plans
    by multiplier); paid keys compare estimated dollars against registered credit (not registered / post-paid fallback = use it,
    n5; dollars reserved by in-flight tickets on the same key are deducted first). Prices (Opus 5.5 / Sonnet 5.5 / Fable 5.2 /
    gpt-5.5 / Gemini 4 Neon) are copied from official price pages, with source and transcription date.
  - **D2 cold-start seed**: `model-accounts task seed --file … --source …` (one uid + kind=task|rate per line, idempotent, bad lines
    reported individually).
  - **Self-learning estimates**: each task compares "estimated vs. actually spent" and attributes the difference by deterministic
    rules; `model-accounts task calibrate --out-dir …` writes `calibration-<date>.md` + `calibration.json` daily (correction
    factors, percentage points per dollar); the estimator reads factors and the fleet-wide conversion table via env
    `MODEL_ACCOUNTS_CALIBRATION_DIR` (tickets record the pre-multiplication value, so it doesn't drift); if a required source is
    unreadable nothing is published (the previous one stays as-is); the narrative section can be delegated to a local model
    (`--narrator-cmd`).
    **Hard gate** `model-accounts task calib-gate`: a PreToolUse hook; the latest summary must be read in full before submitting an
    estimate; can't tell (bad index / bad regex / unreadable transcript) and no summary in the directory yet both block (**run
    calibrate on server once before installing the hook**). After a paid ticket finishes, its charge stays reserved until the
    credit mirror syncs.
- Existing APIs: `pool.pick` / `report` / each family's `pick` behave the same; `pool.pick_for` gains the D1 live probe (Claude
  subscription accounts may send one extra very short request when unreadable) and dollar-based judgment for paid tiers;
  `pool.finish` / `taskcost.record_close` gain optional params `usage` / `cost_usd`; `taskcost.estimate` gains optional params
  `account` / `rate_table` / `factors` (omitted = old behavior); `Ticket.public()` gains `probed` / `tokens` / `usd` / `calibration`;
  the in-flight ledger gains a key `rate_seeds` (old files still read).
- What callers must do: **dev-harness** bumps the pin with `bin/model-accounts-pin sync --tag v0.6.0` (the copy gains the three
  modules `plans` `taskcalib` `calibgate`); wiring checklist in `docs/integration/dev-harness.md` §9 (dispatched separately to
  harness-dev: finish reports tokens, import seeds, daily calibrate on server, calibration-dir env on each machine, install the
  calib-gate hook). **Gideon**, when wiring `pick_for`, likewise follows `docs/integration/gideon.md` §3 (including removing env
  `MODEL_ACCOUNTS_CALIBRATION_DIR` in test fixtures). **Owner**: tell the pool which plans `claude` / `claude_all` are on (one-line
  change to `plans.ACCOUNT_PLANS`, then release).

## 0.5.0

- **Per-task picking** (`pool.pick_for` / `pool.finish`, `docs/design/pick.md`; revised decisions n1 / n2 / n3 of 2026-12-06): tools
  only provide the "model + reasoning effort" order (`modelorder`; code-writing category = `claude-opus-5-5 high` →
  `gemini-4-neon high`) and the task (call site / category / size / id); the pool switches accounts within each model
  (subscription accounts → the same model hosted by agy → API key), ⛔ never switches to a model the tool didn't list, never
  downgrades, and returns `Wait` (earliest time an account is available) once the whole chain is exhausted; **having quota is not
  enough, it must suffice to finish**: estimate the need from historical samples (before/after reading deltas of similar tasks,
  `taskcost`), subtract in-flight reservations, compare, and refuse if not enough; no history = don't judge, and say so (decision
  D2); hitting the limit mid-run = truncated sample, the next estimate grows automatically. Tool has no defined order →
  `Undefined` (the caller asks the owner, waits for a reply, and writes it into its own repo's definition file with
  `model-accounts order set`).
  Commands `model-accounts task pick|finish|estimate`, `order show|set` (rc 75 wait / 78 undefined / 79 local-model cell). The
  open decisions D1–D9 are in design doc §9.
  When handing out an agy-hosted account, env carries `MODEL_ACCOUNTS_AGY_NO_FALLBACK=1`: if the shell can't run it fails as-is,
  ⛔ no private fallback to real claude / API key (env unset = old shell behavior).
- **Generic Claude picking** (`claudepool`, `pool.pick("claude")`): no dependency on the dev-harness pod shape; token source
  (`files` / `store` / mapping) and config directory are parameters; reuses the rules of `balance` / `failover` / `apileg` / `agyleg`
  / `credit`; local cooldown ledger `state/model-accounts-claude.json` (an auth-failure cooldown is voided automatically when the
  token changes).
- **Credentials layer** (`creds`, `docs/design/claude-token.md` §6): reads only two NAS tables → local 0600 copy (replaces Gideon's
  `agents/creds.py`; codex never has a refresh_token).
- **Cloudflare 403 block page = transient** (`ratelimit.CLOUDFLARE_RE` block-page wording, or `CLOUDFLARE_WEAK_RE`'s `cf-ray` and
  the like **and** 403; moved from Gideon, with the weak-wording half tightened so a response header can't mask a real 401;
  dev-harness design §6.2): ⚠ **existing dev-harness behavior changes** —
  `is_auth_failure` returns False for it, `is_transient_overload` returns True, `sessionstate` classifies it `TRANSIENT` (previously
  treated as auth failure: cooling down a good account + alerting for re-login).
- **API key credit** (decisions n4 items 2 and 3 of 2026-12-06; n5 voided item 1): keys with no registered credit are still **used
  as post-paid** (limits configured by the owner on the platform);
  `credit.cycle_of` infers "monthly grant" from the start/end dates read off the billing page (same account, one calendar month
  apart; measured for Claude: 11-28 → 12-28), used early in the last 7 days, with `next_grant_at` giving the next grant date;
  current period expired and next one not yet read = same as not registered; board `credit_est.lots[*]`
  (`quotaboard.CREDIT_LOT_KEYS`) gains face value / used / remaining (with basis `remaining_basis` + `source` and time
  `reported_at`) / expiry / next grant date — HA adds sensors from these fields (`docs/integration/gideon.md` §2). The text form of
  `credit list` prints them too.
- Fixed in review round 2: the `python -m model_accounts.agyshim` handed out for agy-style accounts also runs in a fresh process
  with no host injected (state location / agy binary are passed via env, the concrete model id doesn't consult the host's tier
  table; `agyleg.claude_model_of` takes this path only when **no tier table is injected**, dev-harness behavior unchanged); the
  account tried first when undecidable is re-judged inside the lock too; multiple codex limit groups are judged separately; a late
  success doesn't clear an agy "exhausted" / key "limit reached" recorded by others during the run; `creds` checks codex's
  `access_fp` column; Cloudflare weak wording needs a separate 403 (when `status` is given, only it counts); `task pick` closes the
  ticket immediately if env couldn't be handed over; `task finish --output-file` must be paired with `--rc`.
- `codexpool.pick` / `agypool.pick` gain optional params `tiers` / `record` (omitted = old behavior); `codexpool`'s
  `Choice.evidence` gains `windows` (per-window readings).
- What callers must do: **dev-harness** may or may not upgrade (upgrading only auto-applies the Cloudflare item; wiring the new APIs
  is dispatched separately to harness-dev); if upgrading, follow `docs/integration/dev-harness.md` §8 (pin `v0.5.0`, seal three new
  env vars, three state files in `.gitignore`). **Gideon** pins `v0.5.0`; the failover loop / `SessionAuth` / `DEFAULT_ACCOUNTS` /
  `agents/creds.py` / `dev/quota.py` can all switch to the pool now (`docs/integration/gideon.md` §3).

## 0.4.1

- **Reset vouchers gain a "worth it" case** (2026-12-05): weekly window at the limit and the voucher expires within
  `voucher.AFTER_RESET_SHORT_S` after the weekly window's natural reset (or before the reset) → redeem now, then DM as usual.
  Cause: on 12-05 three codex accounts were at 100% weekly (reset 12-10) with vouchers expiring 12-12, and the old rule didn't
  redeem (redeemed manually from the main session). Hitting only the 5-hour window doesn't count; bounds / claiming / verification
  unchanged.
- **Board**: the `all` cell recorded when a whole codex account read fails no longer appears in `quota board` once any window of the
  same account has been read successfully since (previously its latest row was forever that failure, and after 6 hours it became
  a stuck "no new data since" on HA). Accounts never read successfully still show reason and staleness.
- **`quota collect` text output**: the voucher DM line used to print as "voucher None notify:" (checked three occurrences in the
  12-02 server log: all were DMs actually sent after successful redemption, body non-empty); it now prints "voucher DM to owner:
  sent / not sent (reason)". The `--json` shape is unchanged.
- What callers must do: **dev-harness** bumps the pin to `v0.4.1` (copy swap only; APIs / host slots / env / ledger schema
  unchanged; server's `quota collect` timer picks it up with the copy).
  **Gideon**: the exporter passes `quota board --json` through as-is, no change; if an HA template hard-coded the `all` window name
  for display, that cell disappears (as it should).

## 0.4.0

- **Pool step 3: codex joins the pool + API key / credit + quota reporting** (2026-12-01, dev-harness design
  `docs/design/model-accounts.md` §9.2 step 3, §8, §2.5–2.6, §13; decisions of 2026-11-30 / 12-01: keep `bin/codex_auto` as a thin
  shell instead of deleting it, the agy key is an AI Studio key that only runs Gemini, credit is read by the program itself (ego on
  friday reads billing pages; when unreadable, a reminder to fill in by hand), quota reporting U-a / U-b / U-c / U-d). **No
  existing picking / failover / cooldown behavior changed** (`codexauto` is still there as-is; new pieces take effect only when
  callers wire them); the only automatic change after upgrading is on the ledger side: after `ledger flush` drains cleanly it also
  refreshes the local credit mirror; while the database is still v1, credit / collector records are held in `held.jsonl`
  (`ledger status` rc 1), and `ledger db status` says "rerun db init".
- **codex picking / reporting** (`codexpool`, `docs/design/codex.md` §7): the three subscription accounts are picked by quota read
  with zero tokens (most headroom first, unreadable last, cooling-down / full skipped) → codex_a's OpenAI API key (env
  `CODEX_API_KEY` + a dedicated CODEX_HOME, not touching codex_a's account directory) → otherwise "wait until X" (rc 75).
  A quota hit cools down until the reset time the server gives. Commands `model-accounts codex pick|report|status`;
  `--print-home` for the `bin/codex_auto` thin shell.
- **agy family picking** (`agypool`, `docs/design/legs.md` §8): agy login (zero-quota read of `/usage`, skipped only when the
  Gemini group is full) → Gemini API key. Commands `model-accounts agy pick|report`.
- **Paid keys** (`apikeys`, legs.md §6): registry `KEYS` (`claude-api:claude` / `codex-api:codex_a` / `agy-api:gemini`), entry via
  `model-accounts api put-key <account id>` (stdin, no echo; new host slot `secret_put`), marked unusable on limit reached / key
  rejected (cleared manually with `api clear-limit`).
- **credit** (`credit`, legs.md §7): `model-accounts credit set|list|clear|sync`; granted credit about to expire that normal usage
  won't use up → that key is ordered ahead of subscriptions / logins (7 days for monthly, 30 days for long-lived, stop at
  max(10%, $2), no early use if the balance hasn't refreshed in 7 days); the picking hot path reads only the local mirror
  (refreshed after `ledger flush`).
- **Quota reporting** (area `quota`, `docs/design/quota.md`): `model-accounts quota collect` (one tick of the server timer: Claude
  quota-header probe behind the window gate, codex zero-token reads + redeeming reset vouchers when worth it and DMing, `agy /usage`
  + `/credits`, reminders for granted credit), `quota board` (one view for the Gideon exporter / HA, all rules in the pool),
  `quota voucher-release` (the owner releases accounts whose voucher redemption failed after reviewing), `quota statusline` /
  `statusline-install` (Claude Code status-line fallback push, identifies accounts by token, installed on all four machines).
- **Ledger schema v2**: adds tables `credit` / `collector` (additive only; rerunning `db init --execute` upgrades); while the database
  is still v1, credit / collector records are held locally in `held.jsonl` (everything else is sent as usual, flush returns
  `schema_outdated` rc 1), and after the upgrade the next flush moves them back and sends them.
  The reading-source vocabulary gains `C3` `C4` `C5` `X2` `A1`.
- What callers must do:
  - **dev-harness** (harness-dev): bump the pin to `v0.4.0` + inject `secret_put` + seal three env vars in tests + three
    `.gitignore` lines + `ledger db init --execute`; then wire as needed (modelcall's codex leg calls `codexpool`, move `run_codex`
    to `lib/codexrun.py`, make `bin/codex_auto` a thin shell, engine=agy pods call `agy pick`, register the `quota collect` timer on
    server, install the status line on four machines, the billing-page reader on friday) — itemized in
    `docs/integration/dev-harness.md` §7.
    ⚠ Upgrading without adding `secret_put`: dev-harness's boundary lock goes red (production doesn't crash; `api put-key` returns
    "host did not inject").
  - **Owner**: enter the two keys (`api put-key`), log ego on friday into the three consoles; run admin.sql first if it hasn't been
    run (the step 2 item).
  - **Gideon**: can do the quota-reporting half first (exporter reads the board); swapping the codex loop is possible now too; the
    Claude failover waits for the pool's Claude picking API — `docs/integration/gideon.md`.

## 0.3.0

- **Pool migration step 2: NAS ledger, shadow writes** (2026-11-30, dev-harness design `docs/design/model-accounts.md` §3 / §9.2,
  decision #4). At the same moment the pool records something in a local state file, the same record is also written as a ledger
  entry into a local pending queue (host root `state/model-accounts-ledger/`), and `model-accounts ledger flush` sends it to the new
  schema `model_accounts` in the NAS harness database; **decisions still read only local files** (the ledger is write-only; it is
  switched over after a week of reconciliation).
  Observation points: real Claude quota-header probes, rate-limit banners, every read-modify-write of API-leg / agy-leg state,
  codex cooldown / release, codex zero-token quota reads, API-leg usage, auth alerts actually sent (`docs/design/ledger.md` §3).
  Shadow writes never raise, never connect to the database, and never change any return value.
- Tables: `schema_version` `limit_obs` `limit_state` `quota_reading` `usage` `event`. "Who is unusable until when" is **computed from
  all observations** (append-only observation log + per-key advisory lock), so the result doesn't depend on the order in which
  machines flush — the design's original "merge one row in place" would vary with arrival order (pitfall card
  `docs/pitfalls/ledger/limit-state-must-not-merge-in-place.md`).
- The API leg's exhaustion marker gains a key `src` (`apileg.MARK_SRC_*`: banner / tried / probe / recheck): it only decides
  whether it goes into the ledger (probe-by-threshold verdicts don't), local decisions ignore it.
- New commands `model-accounts ledger status|flush|show|migrate-local|db init|db status` (the database ones must run inside the host);
  `deploy/ledger/admin.sql` (run once as the database admin: creates the schema owned by `harness_token`). New host slot
  `project_name`. Real PG test infrastructure `tests/pgtmp.py` (env `MODEL_ACCOUNTS_PG_TESTS=1`).
- What callers must do:
  - **Owner**: run `deploy/ledger/admin.sql` once (command in `docs/design/ledger.md` §2). Until then shadow writes keep recording,
    flush returns `not_initialized`, nothing is lost.
  - **dev-harness**: bump the pin to `v0.3.0` + inject the `project_name` slot + seal `MODEL_ACCOUNTS_LEDGER_DIR` in tests + a
    `bin/model-accounts` entry in the host + add `state/model-accounts-ledger/` to `.gitignore`; after the SQL has run,
    `ledger db init --execute`, `migrate-local --execute` on each machine, then register the flush timer
    — itemized in `docs/integration/dev-harness.md` §6.
    ⚠ Upgrading without adding `project_name`: dev-harness's boundary lock goes red (production doesn't crash; the ledger gets a
    placeholder).
  - **Gideon**: no change yet (it plugs in at step 4, injecting its own `project_name` then).

## 0.2.0

- **Pool migration step 1** (2026-11-30, dev-harness design `docs/design/model-accounts.md` §9.2, decided): the pool part of
  dev-harness `lib/agentkit/` (dev-harness main `8d97f71d`) was moved into this package verbatim, module names unchanged
  (`agentkit.<name>` → `model_accounts.<name>`), behavior unchanged, state file locations unchanged.
  The only changes are those forced by "the package leaving the dev-harness repo" (`docs/design/accounts.md` §2): the host root is
  now provided by the host (env `AGENTKIT_HOST_ROOT` or the new slot `host_root`; raises if neither, and the switch readers don't
  swallow it), the machine name goes through the new slot `machine_name`, `tiertable` stays in dev-harness and goes through the new
  slot `tiertable` (slot `model_tiers` removed), only the classification half of `agyauto` moved, and `atomicio` / `flockwait` /
  `envfile` went into `_internal`. `codexauto` moved whole (split in step 3).
- Knowledge base partitioned by module (accounts / claude / codex / failover / legs, one design doc each); the tests of the pool
  itself moved with the code (design §10.1), while the half testing dev-harness wiring (watcher / podspawn / `bin/*` CLI / `barkpush`
  / `modelcall` / registries) stays in dev-harness. New locks `tests/test_host_slots.py`, `tests/test_py_floor.py` (source must
  parse on 3.9), `tests/test_internal_helpers.py` (the three ported helpers),
  mutation spec `devtools/mutation-specs/accounts_move.json` (all 12 seen red).
- Packaging: `pyproject.toml` adds `[tool.setuptools.package-data]` (word-list json + Node supervisor; without it the wheel installed
  by tag lacks them, pitfall card `docs/pitfalls/accounts/package-data-must-be-listed.md`).
- What callers must do:
  - **dev-harness**: switch to a read-only copy pinned at `v0.2.0` + turn `lib/agentkit/*` into forwarders + remove one host slot
    and add three — itemized in `docs/integration/dev-harness.md`. ⚠ Upgrading without changing injection = `provide("model_tiers")`
    raises `KeyError` on `import accounts` (a loud failure, never silently wrong).
  - **Gideon**: no change yet (it plugs in at step 4).

## 0.1.0

- Repo skeleton (2026-11-30): machine gates for coding discipline (read gate including the knowledge base, merged Bash gate,
  docs-sync, pre-commit, full-suite pre-push, release checks), knowledge-base skeleton (`docs/README.md` generated), a CLI that only
  knows `version`. The pool itself is still an empty shell (see `docs/design/accounts.md` §2).
- What callers must do: **nothing**. dev-harness / Gideon don't depend on this package yet; to start depending on it, add a pin line
  per `docs/design/accounts.md` §4.
