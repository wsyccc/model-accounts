# Per-task account picking (cont.): plans, probe-before-judging, token-based estimation, self-learning estimates

> Second design doc of area `pick` (the first is `docs/design/pick.md`: contract, walking the order, sufficiency rule, in-flight holds, model orders).
> Code: `plans.py` (plan / price registry), `taskcost.py` (token-based estimation, self-calibration, seeds), `taskcalib.py` (daily calibration summary, correction factors),
> `calibgate.py` (read-the-summary hard gate), `pool.py` (D1 live probe, paid keys judged in dollars). All criteria live in the code's header comments; this doc only covers what, why, and how to wire it.
> Origin: the 2026-12-06 decisions on `pick.md` §9 (paraphrased in §10).

## 1. Where each decision landed

| # | Decision | Lands in |
|---|---|---|
| D1 | Readings unreadable → actually send a very short prompt to get rate-limit status and remaining quota, then judge | `pool._fresh_probe` (§3); only if still unreadable after probing, follow the original recommendation: hand out as `blind`, paid keys after it |
| D2 | As recommended: cold start only blocks full windows + import historical seeds from the dev-harness `account-quota` ledger | `taskcost.import_seed` + `model-accounts task seed` (§5); the exporter belongs to dev-harness |
| D3 | Register each account's plan and convert by plan | `plans.ACCOUNT_PLANS` / `PLANS` (§2); conversion `taskcost.plan_factor` / `rate_for` |
| D4 | Work in tokens; subscription accounts convert by plan, API keys convert to dollars by price | `taskcost.estimate_tokens` / `rates` (§4); paid keys `pool._paid_money` (§6) |
| D5 | Reserve an estimated quota when dispatching, release only when done and settle on actuals; TTL only covers unreported ones | As-is: in-flight ticket (`pick.md` §5) = reservation, `finish` closing the ticket = release, sample = settlement on actuals; `taskcost.TICKET_TTL_S` covers crashes |
| D6 / D7 | As recommended | Local samples are authoritative + shadow-written to the ledger; closed effort vocabulary `modelorder.EFFORTS` (`pick.md` §9) |
| D8 | Definitions live as JSON in the caller's git repo | The pool's half already exists (`modelorder`, `pick.md` §7.1); the dev-harness / Gideon files are assigned separately |
| Self-learning | For every task compare "estimated vs actually spent", emit a daily calibration summary md, the estimator applies correction factors, and a hard gate requires reading it before estimating | `taskcalib` (§7), `calibgate` (§8) |

## 2. Plans and prices (`plans`, D3 / D4)

- **Account plans** (`plans.ACCOUNT_PLANS`, each entry with measured evidence, never guessed) — measured 2026-12-05:

| Account | Plan | Evidence |
|---|---|---|
| `codex:codex` `codex:codex_a` `codex:codex_b` | `chatgpt-business` | the id_token claim in each account's local `auth.json` is `chatgpt_plan_type=team` (= Business, formerly Team) |
| `agy:google` | `google-ai-pro` | stated in the original task assignment |
| `claude:claude` | `claude-ultra` (referred to as Max 20x) | stated by the owner on 2026-12-05 (from the billing page). setup-token cannot read the plan (account-profile API returns 403), so the plan must be supplied from the billing page |
| `claude:claude_all` | `claude-max` (referred to as Max 5x) | same as above (stated 2026-12-05, billing page) |

- **Multipliers between plans** (`plans.PLANS`, original wording and sources in code): vendors publish only **relative multipliers** — Claude Max = 5 × Pro (per 5 hours and per week);
  **Ultra (formerly Max 20x) = 10 × Pro per week, and verified accounts have no 5-hour limit** (renamed with new multipliers in 2026-12; it is not the 20 in the name. The assignment said
  "Max 20x = 20 × Pro" but also "use the officially published relative multipliers", so the official page's 10 is used); no multiplier is published for the 5-hour window → `scales["5h"] = None`,
  and cross-account conversion for that window takes the "multiplier unknown" path (1× for the same plan, stated in the basis). Multipliers are per window: `plans.scale_of(account, window)` / `plan_scale`.
  codex Standard Business is the same tier as Plus (only a range of messages per 5 hours is given); Google AI Pro only says "a high, generous quota".
  **No vendor publishes an exact token quota for subscriptions** (`published_tokens` is all None) ⇒ "≈ how many tokens per 1% of a window" can only be regressed from our own samples (§4).
- **API prices** (`plans.PRICES`, standard tier, USD per million tokens, transcription date `plans.FETCHED`, pages `plans.SOURCES`): Opus 5.5 input 4 / output 20 /
  cache write 5 / cache read 0.2; gpt-5.5 input 5 / cache read 0.5 / output 30; Gemini 4 Neon input 3 / output 15 (including thinking) / cache read 0.15.
  Thinking tokens are priced as output. Models without a registered price: tokens cannot be converted to dollars → that model uses only percent history and paid keys are not judged by money (both stated in the basis).
- View: `model-accounts task plans [--json]`. When prices or plans change: edit `plans.py` + evidence date and release (callers do not copy them).

## 3. Unreadable readings: probe live once first (D1, `pool._fresh_probe`)

When `pick_for` judges whether an account is "enough" and readings are unreadable — a window with an estimate is unreadable (`taskcost.enough` returns None), or **cold start with no estimate and no window of the slot readable**
(`pool._unreadable`: even without history we must read it to know whether it is full) — it **probes live once** and then judges (at most one probe per "account × meter" per `pick_for` call; a later model reaching
the same slot reuses the result; an agy account's Claude group and Gemini group are two slots, probed separately):

| Account | How the live probe works | Cost |
|---|---|---|
| Claude subscription | `claudepool.read_now`: bypasses cache and actually sends a very short prompt (quota-header probe, `max_tokens=1`) to read 5h / 7d | a few dozen tokens; may open an unopened window (below) |
| Claude via agy / agy's Gemini | another zero-quota read of `agy -p /usage` | zero quota |
| codex subscription | another zero-token snapshot read (`codexquota.snapshot(ttl=0)`) | zero tokens |

The live-probe result is **tri-state** (`state` of `_fresh_probe`), and availability reuses that family's own criteria (never re-implemented, never just a percentage):
`blocked` = that family deems it unavailable (Claude `failover.quota_state` says exhausted: 429 / rate-limit wording / used up / auth failure; codex snapshot row `exhausted`;
an agy group has a full window) → treated as "not enough", walk down, `until` = recovery time; `ok` = readable → judge sufficiency as usual (if enough, hand out with `Ticket.probed=True`,
why says "probed live once", and the family picker's `Choice.blind` is cleared); `unknown` = unprobeable → still unreadable. Still unreadable → original recommendation: hand it out only if the whole order has no
"decidable and enough" account (`blind=True`), with paid keys ranked after it (`pick.md` §2 item 3). codex / agy have no "send a prompt" step: their cheapest read already
is the zero-quota read, and a real prompt goes to the same service, so it would not be more readable (whether agy `-p` output contains quota numbers is unverified; the current parser does not read it).

**Window-opening trade-off (recommended: allow live probes to open windows at pick time)**: the scheduled probes of `quota collect` respect the window gate (`windowgate`: do not probe an unopened, unused window — that is a decision about whether to pre-warm on the owner's behalf).
Picking is different: at this moment work **must** be dispatched to some account. If the probe opens a window and finds it sufficient → the work runs in that window right away, which would open it anyway; if it finds it insufficient → one window was opened for nothing
(the 5-hour clock just starts early, and a few dozen tokens are negligible); not probing → we can only hand out blindly, the whole task opens the window, and on a limit hit it still needs `finish(limited)` and another account.
So live probes at pick time ignore the window gate; scheduled collection still respects it (`docs/design/quota.md` §4).

## 4. Token-based estimation (`taskcost`, D4)

1. **Record**: `finish(..., usage={input, output, reasoning, cache_read, cache_write})` passes the tokens this segment actually spent (only keys in `plans.TOKEN_KINDS` are accepted;
   a typo → ValueError, ticket stays open); the sample also records the **API-equivalent dollars** at official prices (`usd`, `plans.usd`), the account's plan, and a snapshot of the estimate at pick time. Paid-key segments
   with tokens are recorded too (no window readings, used only for token estimation); `cost_usd` = money actually spent by a paid key (when available, `total_cost_usd` from claude's JSON output),
   **recorded separately and never added to `usd`**: if actual prices deviate from official ones, mixing them in would skew the token basis (v0.6.1; legacy v0.6.0 samples recorded as `usd_kind=actual` are
   recomputed from tokens by `taskcost.api_usd`; segments without tokens are excluded from the dollar basis). Segments with money but no tokens are still recorded (`usd` empty, `cost_usd` set).
   CLI: `model-accounts task finish --usage-json '<JSON>' --cost-usd <dollars>`; when `--output-file` is claude JSON output, tokens are read from `usage` automatically.
2. **Estimate tokens** (`estimate_tokens`): samples for the same model × effort are stitched by task id into whole tasks (**regardless of account kind**: a subscription account hitting its limit and a paid key resuming are the same task),
   then the levels and quantile are applied (levels as in `pick.md` §3.1), estimating each token kind and the API-equivalent dollars.
3. **≈ window percentage points per dollar** (`rates`, self-calibrated): uses only clean segments (`ok`, no concurrency on the account, has dollars, has a before/after delta) + seeds; k = Σ points / Σ dollars.
   When used (`rate_for`) it needs at least `taskcost.MIN_SAMPLES` segments, a cumulative `taskcost.RATE_MIN_PCT` percentage points, and k > 0 (readings have only whole-point resolution: a k from segments totaling one or two
   points is too noisy, even 0 → estimate 0 = hit the limit halfway; if insufficient, fall back to percent history): the account's own → accounts on the same plan combined → other plans of the same family converted by official multipliers
   (only when both sides' multipliers are registered). **Direction of conversion**: a plan with a larger multiplier has more quota, so the same dollar moves fewer points — a Max account at 2% per dollar becomes 2 × 5 = 10% per dollar on a Pro account;
   conversely for percent history: a job that used 4% on a Max account is estimated at 20% on a Pro account.
   The table computed live from local samples is merged with the fleet-wide one from the server's daily calibration (`rates` in `calibration.json`) (`taskcost.merge_rates`, per key take the one with more segments),
   so a new machine does not start from zero.
   "≈ tokens per 1% of a window" = 1 / k dollars converted back to tokens at that model's price, listed in §6 of the daily summary.
4. **Convert to window percent** (`estimate`): each window uses the token basis when possible (basis `tokens`: estimated dollars × k); windows that cannot be converted fall back to percent history
   (`pick.md` §3.1), with cross-account samples scaled by plan multiplier (`plan_factor`; plan unregistered / multiplier for this window unpublished = 1×, and the basis says "some account's plan is unregistered or the official multiplier for this window is unpublished").
   Segments resumed on another account after a limit hit may span plans: **each segment is first converted by its own account's plan, then stitched into one task** (never convert the whole task by the first segment's account).
   If a task under the token basis has a segment that reported no tokens, its dollars are only a lower bound (`usd_partial` in `units`) and it is treated as a truncated task (used only to set the floor).
5. **Apply the correction factor** (§7): `need = raw × factor`; the ticket records `raw`. `model-accounts task estimate --account <account>` shows the estimate and basis on a given account.

## 5. Cold-start seeds (D2, `taskcost.import_seed`)

```bash
model-accounts task seed --file seed.jsonl --source dev-harness/account-quota@2026-12-06 --dry-run --json   # validate first
model-accounts task seed --file seed.jsonl --source dev-harness/account-quota@2026-12-06
```

One JSON object per line, with required `uid` (re-importing the same uid is skipped, idempotent) and `kind`:
- `task`: one finished task = one sample: `site` `category` `meter` `model` `effort` `account` `start` `end` `outcome` (ok / limited) required,
  at least one of `delta` (window → points) and `tokens`, optional `size` `task` `usd` `overlap`;
- `rate`: one segment "this account's window rose by `pct` points while `usd` dollars of API-equivalent usage were spent" (`account` `window` `pct` `usd`).

Bad lines are reported one by one (rc 1; good lines are still imported): string fields must be non-empty strings, `meter` must be a key of `taskcost.METERS` or `<family>/paid`, numbers (`start` `end` `usd`
`overlap` `pct` and every cell of `delta`) must be finite and ≥ 0 (NaN / inf / negatives are bad lines; never silently coerced), `tokens` / `delta` must be objects, and non-JSON lines are reported with their line number.
Errors state only line number, field name and rule, never echoing the value (iron rule 9) — one bad row in the in-flight ledger would make every subsequent pick raise, so the entry point validates field by field.
**Which machine's ledger seeds go into**: `task` seeds are estimation samples and go into **the machine that will do the picking** (samples are per machine, D6); `rate` seeds (percentage points per dollar) only need to go into the server's
ledger — the server's daily calibration `rates` are merged on every machine via `calibration.json` (§4 item 3). **The exporter belongs to dev-harness** (harness-dev, assigned separately): dev-harness `carddispatch.calibrate` already aligns the `account-quota` ledger
(window readings from every real probe) with the round index (tokens per round) into "segments" — each segment yields one `rate` line (tokens converted to dollars on the `plans.usd` basis; dev-harness may use
`sizing.weighted_tokens` equivalent tokens, but must convert to the dollar basis before importing); tasks that can be matched to a site yield `task` lines.

## 6. Paid keys judged in dollars (D4, `pool._paid_money`)

Estimated tokens are converted to dollars (then multiplied by the dollar correction factor from the calibration summary) and checked against the key: with registered credit (granted / purchased) → if the sum of the portions above the safety margin
(each usable lot's "estimated balance − safety margin" from `credit.key_view`) < estimated dollars → not enough, walk down; **unregistered / post-paid / credit mirror missing or too stale → no money-based block**
(decision n5: unregistered keys are used as-is; limits are set on the platform); granted / purchased lots registered **together with** an active post-paid lot → post-paid is the backstop, no money-based block; any non-USD lot → cannot convert, no money-based block
(all stated); dollars cannot be estimated (no token samples, price unregistered) → no money-based block, stated, and the credit-headroom gate applies as usual. `Ticket.usd` = estimated dollars.
**Dollar reservation (D5)**: tickets judged by money record `usd_hold`; dollars on the same key not yet reflected in the credit mirror (`taskcost.reserved_usd`) are deducted from headroom first,
and the check is repeated inside the lock against the current in-flight tickets — the same credit is never dispatched to two tasks at once. "Not yet in the mirror" = held by other in-flight tickets + **finished but not yet synced to the mirror**:
when `finish` closes a ticket, that amount (actual spend, or the held amount if none given) is recorded in the in-flight ledger's `settled`. When the mirror counts as having deducted it (v0.6.1, dev-review #6):
for keys whose mirror **shows spend** (`taskcost.SPEND_IN_MIRROR`; **empty in this version**: the Claude API leg picked by `pick_for` does not carry `apileg.MARK_ENV`, so its spend does not reach the ledger) = mirror sync time (`synced_at` = now − `age_s`)
later than it, kept at most `SETTLED_KEEP_S` (= the mirror's freshness limit); for keys whose mirror **does not show spend** (in this version = all keys) = the key's next balance report
(the lot's `reported_at`) later than it, kept at most `SETTLED_KEEP_UNMIRRORED_S` (= `credit.STALE_DAYS`). Treating money as returned the moment the ticket closes = the same credit dispatched twice.
Known limit: releasing by `reported_at` assumes the balance read by the billing-page reader already includes this spend (the reader runs once a day, so the hold persists from task completion until the read — conservative).

## 7. Self-learning estimation (`taskcalib`)

- **Pairs**: for every finished task, compare the estimate on the first segment's ticket (`raw`, before the correction factor) with what was actually spent — for window percent take the "actual / estimate" of the binding window,
  plus a separate dollar ratio; tasks truncated by a limit hit only know "at least" and are listed separately. Tasks estimated at 0 (or with that window unestimated) that actually spent something are counted and sampled separately (they are "underestimates", even if other windows have ratios).
  **The tail resumed on a different meter / model / effort after a limit hit is not paired**: its ticket holds the estimate for the "whole task" while its actuals cover only the remaining tail, so pairing it would teach "overestimate" for what was an "underestimate";
  the truncated head is paired by its lower bound as usual, the tail's dollars are added back to the head (dollars add across meters), and the head's dollar ratio is complete (`usd_complete`) only once the tail fully finished with no segments missing tokens.
  **Segments resumed on another account within the same meter** have their actual points first scaled by `taskcost.plan_factor` to the first segment's account plan, then summed (the ticket's estimate was made for that account;
  `taskcost.units(head_plan=True)`; segments with an unknown multiplier use 1× and are tagged `plan-assumed`).
- **Attribution** (`taskcalib.TAGS`, deterministic rules): estimation basis (no history / few samples / meter-wide max / token basis), concurrency on the account, stitched resumed segments, plan assumption,
  missing size, seed — the summary groups by site / category / model / effort / plan / meter and these tags, giving counts, median, quantiles, over / accurate / under counts, and representative samples.
- **Correction factors** (`taskcalib.factors`): walking `FACTOR_LEVELS` from finest to coarsest, groups with at least `MIN_PAIRS` tasks take the `taskcost.QUANTILE` quantile of their ratios, clamped to
  [`FACTOR_MIN`, `FACTOR_MAX`]. The estimator already targets that quantile, so an accurate estimator yields a factor ≈ 1. Truncated tasks whose lower-bound ratio is already > 1 are included at the lower bound (the truth can only be larger;
  never drop the strongest "underestimate" signal). The estimator clamps again when reading (`calibration.json` is written elsewhere).
- **Once a day**: `model-accounts task calibrate --out-dir <dir> [--state <file> …] [--from-ledger] [--narrator-cmd '<command>']` writes
  `calibration-<date>.md` + `calibration.json` (correction factors, name of the latest summary, percentage points per dollar). The estimator reads the directory pointed to by env `MODEL_ACCOUNTS_CALIBRATION_DIR`
  (`taskcalib.CALIB_DIR_ENV`; unset → no multiplication, and `Ticket.calibration` says "no calibration directory wired"). If `generated_at` in `calibration.json`
  is older than `taskcalib.MAX_AGE_S` (or missing) = the scheduled calibration job has stopped → **no multiplication** (including its `rates`), `Ticket.calibration` says "calibration stale"; the read-summary gate blocks as well (§8).
- **Publishing rules**: if any requested source (each `--state` file, `--from-ledger`) is unreadable / missing / **malformed** (`samples` not a list etc.,
  flagged `malformed` by `taskcost.load`) → nothing is published, rc 1, and the previous md and `calibration.json` stay untouched (factors computed from partial data would overwrite good ones).
  No `--state`, the default in-flight ledger absent, and no `--from-ledger` = no source at all → likewise not published (an empty factor set from 0 samples must not overwrite the previous one).
- **Where it lives (recommended)**: the server runs `--from-ledger` once a day (`task.cost` events shadow-written to the ledger by every machine, looking back `pickcli.LEDGER_LOOKBACK_DAYS` days; local samples included),
  writing into a NAS shared directory (e.g. `<nas>/model-accounts/calibration/`); dev-harness / Gideon machines point the env at the mount or at a local copy pulled by their existing sync jobs.
  Not recommended in git: a commit per day is noise, and the estimator reads it on every machine's hot path. (The earlier "yes, put it in git" answered D8 — tool model-order definitions live as JSON in the caller's
  git repo, see §1; the daily calibration summary is a runtime artifact and was not covered by that answer.)
- **Who writes the narrative (recommended: local model)**: all numbers, grouping and attribution are computed by code and written into the md; `--narrator-cmd` only pipes the md to a command on stdin and uses its stdout as the "§7 narrative" —
  this is turning ready-made numbers into prose, no judgment ⇒ use a local_llm local model (preferred, offline, no subscription quota spent); if the command fails / times out
  (`pickcli.NARRATOR_TIMEOUT_S`) → the narrative section says "not generated + reason", and the summary is still produced.

## 8. Hard gate: read the latest summary before estimating (`calibgate`; installed separately by dev-harness / Gideon)

```bash
model-accounts task calib-gate --dir <calibration dir> --match 'model-accounts task (pick|estimate)' --match '<caller's own estimate-submitting command>'
```

Wire it as a Claude Code PreToolUse hook (two matchers: `Bash` and `Write|Edit|MultiEdit|NotebookEdit`; stdin = hook JSON): if the call matches any `--match`
(the Bash command, or the file path of a write tool) = it is submitting an estimate → if this session (a subagent scans its own transcript) has not **fully read** the latest summary in the calibration directory → rc 2,
with the message "Read <path> first"; if read → allowed. One summary per day with the date in the file name ⇒ a new day requires re-reading.
- "Fully read": Read without offset / limit (or limit ≥ line count), and the call was not rejected (an is_error tool_result does not count); or Bash reads it with a `cat`-like command in command position,
  with no pipe / redirect on that segment (`cat x | head`, `echo cat x` do not count), and not conditionally executed (after `||`, or preceded in the same `&&` chain by `calibgate.GUARD_WORDS`:
  `false && cat x` does not count).
- **The read must come after the write**: the read's result time (the transcript record's `timestamp`) must be no earlier than the summary md's mtime minus `calibgate.READ_SKEW_S` (clock skew) —
  if calibrate reran the same day and overwrote the same-named md, the earlier read does not count; a record with no timestamp does not count either.
- **A stale summary also blocks**: `generated_at` in `calibration.json` older than `taskcalib.MAX_AGE_S` → rc 2, with a message to fix the scheduled calibration job (reading and passing a stale summary = self-learning silently stopped).
- **No summary yet also blocks**: the directory exists but has no `calibration.json` and no summary md → rc 2, with a message to run `task calibrate` once on the calibration machine
  (it needs a source — recommended `--from-ledger`; with no source at all it refuses to publish; with a source but no samples it still produces one). There is no "empty directory = cold start, allow": an unmounted mount point is an empty directory, which would disable the gate permanently. **Run calibrate once before installing the hook.**
- Undecidable always blocks (the "broken" state of the tri-state is never merged into "cold start"): no `--match`, an invalid `--match` regex, hook stdin not JSON, transcript unreadable,
  an exception while judging → rc 2; an estimate-submitting call with a missing directory → rc 2 (non-estimate calls do not look at the directory); `calibration.json` unparseable / no md name / the named md missing → rc 2,
  with a message to rerun `task calibrate`; summary md present but `calibration.json` gone → rc 2.
- "This session" = this agent's own transcript: a subagent reads its own `subagents/agent-<id>.jsonl`; if that is missing → block (never fall back to the main session's transcript).
  A Read counts only with a successful result (still running, or this very call, does not count).
- **If the hook process itself fails to start** (command not found rc 127, Python fails to start rc 1), Claude Code only blocks on rc 2 — callers should wire it with an absolute path and wrap it in a shell that
  folds any non-zero into 2 (e.g. `sh -c '<absolute path>/model-accounts task calib-gate … || exit 2'`).
What `--match` contains is up to the caller (only the caller knows what counts as "submitting an estimate": for dev-harness e.g. the commands that write size at dispatch, `task pick --size`; for Gideon its own estimation outlet).

## 9. Known limits (stated honestly)

- If legacy samples in seeds or the ledger are paid segments recorded by v0.6.0 (`usd_kind=actual`), segments that reported money but no tokens are no longer part of the dollar basis (§4 item 1).
- Plans for both Claude accounts are registered since 2026-12-05 (§2): weekly windows convert at 10 / 5; the **5-hour window** still converts at 1× between the two accounts (the official 5h multiplier for Ultra is unpublished;
  the estimation basis says "some account's plan is unregistered or the official multiplier for this window is unpublished", visible via the `plan-assumed` tag in the daily summary); `rate_for` using the account's own samples is unaffected (self-calibration is per account anyway).
  If `claude:claude` is already a "verified Ultra account" it has no 5-hour window at all: with no 5h in the readings, that window falls under "no estimate and unreadable = not judged" (`pick.md` §3).
- codex / agy callers must pass token usage to `finish` themselves (`--usage-json`); the CLI only reads it automatically from claude's JSON output. Not passing it = that task only learns window percent.
- Samples remain per machine (D6); `--from-ledger` aggregates the copies shadow-written to the ledger (each machine must have flushed). Correction factors and "percentage points per dollar" are shared fleet-wide (computed on the server).
- `rates` are not per model: if Claude subscription quota prices models in different ratios than API prices, accounts mixing several models will be biased — §6 of the daily summary lists k per account and window, so it is visible.
- Correction-factor groups exclude meter and plan (window percent is already plan-converted); if a slot / plan is persistently off, check the group table in §2 of the summary before deciding whether to split further.

## 10. Source requirements (paraphrased; 2026-12-06, responding to `pick.md` §9)

D1: if readings are unreadable, run a trivial one-line prompt (e.g. "hello") to learn whether it is rate-limited and how much quota remains. 2: as recommended. 3: the plans of all accounts should be known;
factor the plan into the calculation. 4: it should be computed in tokens, since how many tokens each plan gets should be knowable from official docs and other sources. 5 and 7: when dispatching a task we
reserve an estimated token budget for it, released only when it is done; afterwards compare the estimate with actual consumption, summarize daily whether estimates were too high or too low and why,
write it up as md, and make reading it a hard gate before future estimates, so that the system learns by itself. 8: yes, put it in git.

## 11. Tests

`tests/test_plans.py` (price conversion, misspelled token keys, every registration has a source, no guessing what cannot be measured) · second half of `tests/test_taskcost.py` (token estimation stitching segments across meters,
self-calibration only from clean segments, conversion requires enough points and k > 0, shared rate-table merge, cross-plan multiplier conversion with per-segment conversion on resume, token basis preferred, correction factor applied while keeping raw,
seed idempotency / bad lines / NaN, a later ticket marks the earlier one as concurrent, paid segments with only money still recorded, tasks missing tokens only as lower bounds) ·
`tests/test_taskcalib.py` (pairs and attribution, factor quantile / floor / clamp, truncated and estimated-as-0 tasks, hand-edited factors clamped, estimator reads the summary after it is written,
summary still produced when the narrator breaks, gate blocks and allows, rejected Read / `cat | head` / `false && cat` do not count as full reads, read before rewrite does not count, stale = no multiplication and blocked,
bad index / bad regex / bad stdin blocked, broken / malformed / missing sources not published, cross-plan resume converted to the head account's plan) ·
second half of `tests/test_pick_for.py` (probe first when unreadable, live probe finds rate limit → not handed out, cold start probes first, paid keys judged and reserved in dollars, finish records tokens and estimate snapshot).
