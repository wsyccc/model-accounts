# How Gideon plugs into the pool (Gideon's half of step 4 and quota reporting; for Gideon's own dev sessions)

> Caller wiring notes (this repo's `devtools/lib/kb.py::REFERENCE_DOCS`; not required by the read gate). **The pool side does not
> change the Gideon repo**; below is what Gideon needs to change — whether, how and when is up to Gideon's dev sessions. Design:
> dev-harness `docs/design/model-accounts.md` §6 (item-by-item mapping), §9.2 step 4, §13.7–13.8.

## 1. Installing the package and host injection (start of step 4)

- Pin: `model-accounts @ git+ssh://git@github.com/your-github/model_accounts.git@v0.5.0` (install by tag; release rules in `CHANGELOG.md`).
- At startup, inject into `model_accounts.host` the slots from `host.SLOTS` that are needed, at least: `host_root` (Gideon's state
  directory), `project_name` (`"gideon"`), `machine_name`, `notifier` (Gideon's own push channel), `pgcli` / `sqltext` (connect to
  the NAS harness database as `harness_token`; on the MacBook Gideon already has `ssh server-remote psql`), `secret_fetch` (reads
  `harness_secret.service_keys`), `unreachable_is_failure`. A slot not injected = `HostMissing` (loud).
- ⛔ Gideon does not start its own codex refresher (dev-harness on server only) or quota collector `quota collect` (dev-harness on
  server only).
- **The ledger's local pending queue**: observations from Gideon processes go to `MODEL_ACCOUNTS_LEDGER_DIR` (unset = Gideon host
  root `state/model-accounts-ledger/`). Pick one of two options:
  ① **Recommended**: Gideon's processes set env `MODEL_ACCOUNTS_LEDGER_DIR` to the dev-harness directory on the same machine
  (`state/model-accounts-ledger/` under the dev-harness repo root), and dev-harness's already-registered flush timer sends both
  (two projects appending to the same directory is safe: appends take a lock, per the rules in `ledger.py`);
  ② use its own directory, and then schedule `model-accounts ledger flush` itself (in the Gideon host). ⛔ Don't do neither: the
  records would stay on the local machine forever.

## 2. Quota reporting (can be done before step 4; decisions U-a / U-d)

1. **Exporter** (`services/ai_usage_exporter/`): add a new key `model_accounts` to `/status` = the **entire** verbatim output of
   `model-accounts quota board --json` (`{generated_at, collectors, accounts}`; or via the pinned library `quotaboard.load(cli)`;
   with a 5-second cache, HA `scan_interval` is 5 seconds). Each account is under `model_accounts.accounts["<account id>"]`.
   ⛔ Don't re-decide "stale or not / which row to use" in the exporter / HA templates.
2. During the transition, the old keys `claude.<account>.rate_limits.{five_hour,seven_day}` map from
   `model_accounts.accounts["claude:<account>"].windows["5h"|"7d"]` (the existing 16 HA sensors don't need to change at the same
   time); new sensors for codex / agy / credit follow the shape of `accounts` (`docs/design/quota.md` §1).
   API key credit (v0.5.0, requested for display in HA on 2026-12-06): `accounts["<key account id>"].credit_est.lots[*]` fields
   `face` / `used` / `remaining` (`remaining_basis` = reported / estimated / unknown, `source` + `reported_at` = which source
   reported it and when) / `expires_at` / `next_grant_at` (null when not a monthly grant),
   ⛔ don't compute used / next period yourself in templates (field meanings: `docs/design/legs.md` §7).
   Reserve line (v0.6.1, decided 2026-12-05: `claude:claude` weekly quota ≥ 90% is reserved for interactive owner use):
   `windows["7d"].reserved` / `reserve_pct` / `reserve_note`, and `reserve.reserved` on the account — HA shows "at reserve line
   (reserved for owner)", ⛔ not "exhausted", ⛔ and don't compare against 90 in templates (the line lives only in `reserve.RESERVES`).
3. Delete the exporter's OAuth supplementary endpoints (`poll_claude_usage` / `fetch_claude_usage` / `fetch_remote_claude_usage` /
   `credential_health`): measured unusable in C1.
4. Status line: once the pool's `quota statusline` is installed (installed from the dev-harness side, on four machines) and the
   exporter reads the board, rerun `model-accounts quota statusline-install … --unwrap-gideon` once on each machine to remove
   Gideon's push layer, then delete the push part of `claude_statusline.py`, `install_statusline.py`, and the `POST /claude` endpoint.
5. `dev/devengine.py` reads `claude_usage.json` to judge weekly quota → read the board instead:
   `model_accounts.accounts["claude:<account>"].windows["7d"].used_pct` (`null` = unreadable, with `null_reason`; ⛔ don't treat
   it as 0); `reserved` true = at the reserve line, automated tasks don't use this account (better: switch to `pool.pick_for` and let
   the pool decide).

## 3. Failover loops (body of step 4)

| Gideon today | Change to | Doable now? |
|---|---|---|
| The failover loop / `account_order` / `classify` / fixed 1-hour cooldown in `agents/codex.py` | `codexpool.pick(caller="gideon/<call site>", allow_paid=<decision #2: allowed>)` → start codex with `Choice.home` (paid tier: `CODEX_API_KEY` from `Choice.full_env()` + a dedicated directory); afterwards `codexpool.report(...)` (on a quota hit, cools down until the server's real reset time) | Yes (v0.4.0) |
| `CodexSessionAuth` / `limit_reset` in `dev/codexdev.py` | `codexpool.pick` before each round, `report` on a hit | Yes |
| The codex half of `agents/cooldown.py` | Delete (pool cooldown + zero-token reads) | Yes |
| The failover loop, `SessionAuth`, `DEFAULT_ACCOUNTS` in `agents/claude.py` | **Recommended** `pool.pick_for(Task(site="gideon/<call site>", category=…, id=…), order, caller=…, claude={"token_source": "store", "config_dir": <fixed dir or per-account dir>})` → start claude with `Ticket.choice.full_env()` (only via child env / 0600 file, ⛔ never printed); afterwards `pool.finish(ticket, pool.classify_output(tail, rc=…, is_error=…, account=ticket.choice.account) or pool.classify_session(pool.classify_transcript(transcript)), claude={same as above})`; a `Wait` result = the whole chain is exhausted, wait until `until`. If you only need Claude and not "enough to finish", you can call `pool.pick("claude", caller=…, model=…, allow_paid=…, token_source="store", config_dir=…)` + `pool.report(choice, …)` directly (`claudepool` header comment) | **Yes (v0.5.0)**; account registration order goes through `ACCOUNT_ORDER` (or `order=`), ⛔ drop `DEFAULT_ACCOUNTS` |
| Which model / reasoning effort each call site uses | Written into a definition file in the Gideon repo (recommended `src/gideon/modelorders.json`; shape and read/write via `modelorder`, `docs/design/pick.md` §7.1); undefined → `pick_for` returns `Undefined`: DM the owner via Gideon's Lark channel to open a thread, the task pauses; on reply → `model-accounts order set --file … --site … --chain '<reply text>' --by owner` → commit in the Gideon repo → resume | Yes (v0.5.0) |
| `agents/creds.py` | `model_accounts.creds.Creds` (same usage: `get(force=False)` / `note`; Claude token mapping `claude_tokens()`; codex only has client columns, ⛔ never a refresh_token); identity by token via `claudepool.account_of_token` | Yes (v0.5.0; requires the `pgcli` / `sqltext` slots) |
| `dev/quota.py` | `pool.classify_transcript(path)` (= `sessionstate.session_state`) + `pool.classify_session(…)`; treating a Cloudflare 403 block page as transient is now in the pool (`ratelimit.CLOUDFLARE_RE`, design §6.2) | Yes (v0.5.0) |

After wiring `pick_for` (v0.6.0, `docs/design/pick-calibration.md`): `finish` passes token usage (`usage=`); on each machine env
`MODEL_ACCOUNTS_CALIBRATION_DIR` points at the directory written by the daily calibration on server (shared with dev-harness,
⛔ Gideon does not run its own calibrate); in Gideon's Claude Code settings.json install
`model-accounts task calib-gate --dir <calibration dir> --match '<regex for the Gideon commands that submit estimates>'`
(PreToolUse, matchers `Bash` and `Write|Edit|MultiEdit|NotebookEdit`; the latest summary must be read before estimating; no
summary in the calibration dir yet = blocked, so install it only after server has produced the first one; use absolute paths and
wrap it so any non-zero exit becomes 2, `docs/design/pick-calibration.md` §8). **Test sealing**: Gideon's test fixtures remove
env `MODEL_ACCOUNTS_CALIBRATION_DIR` for every test (if set on the machine, estimates get multiplied by real correction
factors and test results vary by machine).
