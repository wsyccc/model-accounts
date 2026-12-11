# Quota reporting (area `quota`) -- step 3: board rules, scheduled collection on server, automatic codex voucher redemption, statusline fallback push

> Spec for this area (the `quota` area in `devtools/lib/kb.py::AREAS`; read it in full before changing `quotaboard` `collect` `voucher` `windowgate` `statusline`).
> Design doc: dev-harness `docs/design/model-accounts.md` §13 (quota reporting); decisions 2026-11-30, §13.11:
> (1) the HA endpoint stays on server `:8765`, the Gideon exporter switches to taking numbers from the pool and only displays them; (2) Claude probe: every 2 minutes while a window is open, no probe when no window is open and nobody is using it, 15 minutes after hitting the limit;
> (3) the statusline push moves into the pool, installed on all four machines (including friday), identifying accounts by token; U-c reset vouchers: redeem automatically when worthwhile, notify afterwards.
> All rules live in code (each module's header comment is the full text); this doc only covers "what, where, how to roll out" and does not restate the rules.

## 1. One-page overview

- **The pool is the single source of quota numbers**: each number is one row in the ledger `quota_reading` (account x window x source, `docs/design/ledger.md` §4), with capture time, machine,
  source, how identity was proven, and the raw value; unreadable is written as "unreadable + reason", never as 0 / 100.
- **Primary source = one scheduled job on server reading actively** (`model-accounts quota collect`, one tick every 2 minutes): the Claude quota-header probe (C2, behind the window gate),
  the zero-token codex read (X1, which also yields reset vouchers and workspace credits), `agy -p /usage` + `/credits` (A1, zero quota cost). Reports from each machine are only a fallback: this version has statusline C4 and the real probes done while picking
  (Claude C2 / codex X1); rate-limit C5 and rollout X2 exist in the design but have no write point yet (§4).
- **HA / Gideon only display**: `model-accounts quota board --json` (= the pinned library's `quotaboard.load(cli)`, reads the ledger only, never probes) hands over a document in which "which reading to show, whether it is stale, and why"
  are already decided (for API keys, each credit lot's face value / used / remaining / expiry / next grant date + source and time = `credit_est.lots[*]`,
  field list `quotaboard.CREDIT_LOT_KEYS`, meaning in `docs/design/legs.md` §7; accounts with a registered reserve line additionally carry `reserve_pct` / `reserved` / `reserve_note` per cell
  and `reserve` per account, so HA shows "reached reserve" instead of "exhausted", `docs/design/pick.md` §2a); the Gideon exporter puts the whole document verbatim under a new key `model_accounts` in `:8765/status` (`docs/integration/gideon.md`); HA templates must not decide anything again (that would be a second source of truth).

## 2. Modules

| Module | Responsibility | Rules / entry point |
|---|---|---|
| `quotaboard` | Board rules: which reading to show for one account and window (drop old readings from a window that has already rolled over, then the newest wins), how long the primary source has been silent (judged by the collector's own last success), clear after the reset time, mark too-old as "no newer data since", retire the account-wide `all` cell once a later read succeeds; assemble the whole board | `quotaboard.py` (`select` `board`; constants `PRIMARY_SOURCES` `PRIMARY_PERIOD_S` …) |
| `windowgate` | Window gate for the Claude probe: probe periodically while a window is open; once a window is past its reset time and no use has been seen since -> do not probe; slow down after hitting the limit | `windowgate.py::decide` |
| `voucher` | codex reset vouchers: when redeeming is worthwhile (about to expire / weekly window at the limit and the voucher expires shortly after the natural reset / all three accounts at the limit with work waiting), bounds (interval, daily cap), how to redeem (app-server), verification afterwards | `voucher.py` (`decide` `consume`) |
| `collect` | One tick of the server scheduled job: read each of the three primary sources once -> readings / credits / collector status into the local outbox -> flush; redeem vouchers when `voucher` says so and DM afterwards; reminders for granted credits (one per day) | `collect.py::tick`; CLI `model-accounts quota collect` |
| `statusline` | Claude Code statusline fallback push (C4, identifies the account by token) + installer into each machine's settings.json (§8) | `statusline.py` (`main` `ship` `identify` `install`) |

## 3. CLI

```bash
model-accounts quota board [--json]                 # the board (reads the ledger only; this is what HA reads through the Gideon exporter)
model-accounts quota collect [--only codex] [--dry-run] [--json]   # one tick of the scheduled job (server; needs a host: DB connection, notification exit)
model-accounts quota voucher-release codex_a   # this account's redemption failed and the owner has looked at it: release
model-accounts quota statusline [--inner '<original command>']   # Claude Code statusline command (§8)
model-accounts quota statusline-install --command '<command prefix>' --config-dir ~/.claude --config-dir ~/.claude_all [--dry-run]
```

- Each `quota collect` tick: read -> record into the local queue -> flush immediately; if one provider's read fails only that collector is marked "failed + raw error", the others still read (rc 1, naming the provider).
  `--only` runs just one provider (`claude` / `codex` / `agy` / `credit` = credit reminders, repeatable); `--dry-run` only reads and decides, no ledger writes, no redemption, no DMs, **no Claude probe** (for a look before rollout).
  Claude probe returns 401 / non-2xx other than 429 -> that provider is marked "failed" (429 = server says limit hit, which is data). Output is redacted.
- Voucher lines in the text output: one line per voucher, "voucher <account> <action>: <why> → <result>", and this tick's DM to the owner on its own line, "voucher DM to owner: sent / not sent (reason)"
  (`collect.voucher_log_line`; before v0.4.1 the DM line printed as "voucher None notify:", which was not an empty DM; pitfall card `docs/pitfalls/quota/voucher-log-mixes-the-dm-entry-with-account-entries.md`).
- A codex account's `all` cell on the board = "unreadable + reason" from one account-wide read failure / missing credentials, not a window: once any window of the same account reads successfully afterwards it is no longer shown; only if it never reads successfully is it shown with the usual staleness alert
  (`quotaboard.account_wide_superseded`, pitfall card `docs/pitfalls/quota/codex-all-window-is-a-failed-read-not-a-window.md`).
- Collector names (one row each in the ledger `collector` table, so HA can tell "numbers are stale" from "collector is down"): `<machine>:claude-probe` `<machine>:codex-read` `<machine>:agy-usage`
  `<machine>:credit-remind`.

## 4. Each kind of number: primary source, cadence, fallback (design §13.3, decided)

| Kind | Primary source (`collect`) | Cadence | Fallback |
|---|---|---|---|
| The two Claude subscription accounts | C2 quota-header probe, using server's own setup-token (the token is the identity) | Behind the window gate `windowgate`: while a window is open, every `windowgate.PROBE_PERIOD_S`; after hitting the limit, every `windowgate.PROBE_REJECTED_S`; a window past its reset time with no use since -> no probe | The real probe while picking (`balance._probe_quota`, also C2 but a different call site), statusline C4 (§8). Rate-limit transcript C5: no write point in this version |
| The three codex accounts | X1 zero-token read, using server's account directories **without refresh tokens** (`codexauto.parse_accounts`; never read from the refresher machine's private directories) | Every tick | The read while picking (`codexquota.snapshot`). Rollout X2: no write point in this version |
| codex reset vouchers / workspace credits | `rateLimitResetCredits` / `credits` from the same X1 read -> ledger `credit` (`reset_voucher` / `workspace_credits`) | Every tick | — |
| agy (the same Google account on all four machines = one quota, account id `agy:google`) | A1 `agy -p /usage` + `/credits` (zero quota cost; measured `num_turns 0`, `total_tokens 0`) | Every tick | No fallback write point in this version (the read done by `agy pick` is not recorded) |
| Credits of the three API keys | ego on friday reads the three billing pages -> `model-accounts credit set --source billing_page` (the reader lives on the dev-harness side, `docs/design/legs.md` §7) | Once a day; when a key hits "insufficient balance", that provider is re-read immediately (done by the reader, `docs/integration/dev-harness.md` §7 item 12) | Between reads, estimate downward from recorded spend, marked "estimated" |

- agy reports the **remaining** fraction: the reading stores `used_pct` = 100 − remaining%, with the raw remaining value kept in `raw.remaining_fraction`; a reset time of `1970-01-01` from the server = this cell has no open window -> reset time recorded as empty.
- agy window names: `7d@gemini` `5h@gemini` `7d@claude_gpt` `5h@claude_gpt` (same notation as codex's `7d@<limitId>`; `quotaboard.window_seconds` derives the window length from the part before `@`).
- Strip env `GEMINI_API_KEY` before running `agy /usage`: with it agy uses API-key identity and `/usage` exits 2 (agy changelog).

## 5. Automatic voucher redemption (design §13.3a, revised decision n2: "work out what is worthwhile and just do it; notify me when done")

Full rules in the `voucher.py` header. Key points: **only the collector on server redeems** (the same job that reads); before redeeming it **synchronously** writes the claim key `voucher:<voucher id>` into the ledger `event` (cannot write = someone else is redeeming,
skip this tick); `idempotencyKey` is fixed to `model-accounts:<voucher id>` (two machines or retries colliding still redeem only once); after redeeming, wait `voucher.VERIFY_AFTER_S` seconds and read again to verify
(the post-redemption read must include the voucher list and usage: only if the voucher is no longer available and the limited / high-usage window has dropped does it count as redeemed); the outcome is written to the DB **synchronously** (`voucher-done:` / `voucher-failed:` claim keys).
Failure -> DM the owner that redemption failed, and that account is **never** auto-redeemed again until the owner releases it with `model-accounts quota voucher-release <account>` ("failed" and "released" are not limited by the lookback window).
DM cannot be sent -> the collector is marked failed for that tick (rc 1, never silent).
- **At the limit, voucher expires shortly after the natural reset -> redeem now** (decided 2026-12-05, v0.4.1): the weekly window itself is at the reserve line and the voucher expires within `voucher.AFTER_RESET_SHORT_S` after the weekly window's natural reset (or before it)
  -- after the reset weekly usage starts from 0, so by expiry it would most likely be "too little to gain, let it expire". Only the 5-hour window at the limit does not count (weekly usage will still grow). Pitfall card `docs/pitfalls/quota/voucher-is-worth-little-after-the-natural-reset.md`.
- "Work waiting" = within the last `voucher.WAITING_WINDOW_S` seconds a `codex pick` returned "wait until" (the shadow-written `pick.wait`; other machines' events only count after they flush into the DB).
- Bounds count **claims** (written synchronously before redeeming; redeemed / failed / failed verification all count), never the "redeemed" events that only land after a flush.
- "All three accounts at the limit" requires a conclusive reading for every registered account; an unreadable account / one without credentials = undecidable -> do not redeem a voucher that is not about to expire.
- Claimed but no result left behind (process died mid-redemption): after `collect.RESUME_AFTER_S` the same machine resumes with the same idempotencyKey (the server redeems at most once); claims from other machines are not touched.
  A voucher's own claim does not count against itself (otherwise the 5-hour interval would block the resume).
One DM per redeemed voucher (several redeemed in the same tick are merged into one), sent through the host slot `notifier`.

## 6. Rollout (wiring on the dev-harness side, item by item in `docs/integration/dev-harness.md` §7)

1. Bump the pinned version + host injects the `secret_put` slot + `ledger db init --execute` (schema v2, idempotent).
2. Register the scheduled job `bin/model-accounts quota collect` on server (every 2 minutes; server only, Gideon does not run its own copy). Look with `--dry-run` first.
3. Gideon exporter (Gideon repo, changed by its own dev session): the quota section calls `model-accounts quota board --json` (or the pinned library's `quotaboard.board`)
   and puts it verbatim under a new key `accounts` in `/status`; the OAuth supplementary endpoint is removed (C1 measured as unusable).

## 7. Tests

`tests/test_quota_board.py` (which reading to show, dropping old readings after a window rollover, primary source silent, clearing after reset, too old; window gate) ·
`tests/test_voucher.py` (when to redeem, bounds, claims, verification) · `tests/test_collect.py` (one tick: three providers' readings turned into records, a failed read only marks that collector, agy output parsing, `--dry-run` writes nothing) ·
`tests/test_statusline.py` (reading, identifying accounts by token, throttling, wrapping the original command, installer idempotence / backup / uninstall).
All with fake readings / fake app-server / fake agy output; no network, no real codex / agy.

## 8. Statusline fallback push (C4, decision U-d: move into the pool, install on all four machines, identify accounts by token)

- Full rules in the `statusline.py` header. Key points: if the session env has `CLAUDE_CODE_OAUTH_TOKEN` -> identify the account by matching the token fingerprint against this machine's setup-tokens
  (what is actually spent is that token's quota; rusty / friday automation sessions used to be rejected by the Gideon exporter because of this); only without a token is the login email in `.claude.json` used
  (against `identity.EXPECTED`); sessions on an API key and unrecognized ones -> not reported (never guess). A record is written only when the numbers change or every `statusline.KEEPALIVE_S` (source `C4`).
- Recorded into the local outbox and sent to the NAS by each machine's flush job; the MacBook gets no scheduled job (placement rule) and flushes at an existing convenient moment (`docs/integration/dev-harness.md` §7).
- **Install** (each machine, each directory with a Claude config; the host supplies the command prefix): `model-accounts quota statusline-install --command '<host root>/bin/model-accounts quota statusline'
  --config-dir ~/.claude --config-dir ~/.claude_all` (look with `--dry-run` first). The existing statusline command becomes `--inner` as a whole (display unchanged); before writing it backs up
  `settings.json.bak-model-accounts-<timestamp>`, writes atomically and reads back to verify; re-running changes nothing; `--uninstall` restores.
- **Coexisting with Gideon's version**: out of the box the Gideon push script is wrapped as the original command (both push; during the transition the Gideon exporter still accepts it); once the Gideon exporter reads from the pool,
  re-run once with `--unwrap-gideon` to remove the Gideon layer (design §13.8: the `POST /claude` endpoint is deleted then).

## 9. Known limits and deviations from the design doc

- **The "window rolled over" threshold**: design §13.4 says "the reset time is a whole window earlier than other readings"; the code uses half a window (`quotaboard.SUPERSEDED_FRACTION`). Readings from the previous window are exactly one window earlier,
  so half a window still recognizes them; but after a voucher is redeemed the account's window restarts at the moment of redemption, so old and new reset times differ by less than a whole window -- a whole-window threshold would treat pre-redemption readings as belonging to the current window.
- **The board uses the read-only role** (`harness_ro`), which cannot read the `usage` table: when `quotaboard.load` cannot read spend, the credit estimate uses only the reported balance and says so in `credit_note`.
- Fallback sources C5 / X2 and agy's read after a run: in the design, but no write point in this version (listed cell by cell in the §4 table).
