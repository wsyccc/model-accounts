# Per-task account picking: tools supply only "model order + task"; the pool rotates accounts within each model and checks whether the remaining quota can finish the task

> Area `pick`. Code: `src/model_accounts/pool.py` (entry points `pick_for` / `finish`), `taskcost.py` (estimation, in-flight holds, samples),
> `claudepool.py` (Claude's slots: subscription / agy / paid). Each family's own criteria (rate limits, cooldowns, evidence strength, credit) stay in their modules; this area only orchestrates.
> `modelorder.py` (a tool's model-order definition: parse / read / write). **Companion doc `docs/design/pick-calibration.md`**: the 2026-12-06 decisions on §9 —
> plan registry (`plans`), probe-before-judging when unreadable (D1), token-based estimation and self-calibration, cold-start seeds, paid keys judged in dollars, daily calibration summary and correction factors (`taskcalib`), and the hard gate that requires reading the summary before estimating (`calibgate`).
> Origin: three follow-up requirements on 2026-12-06 (n1 / n2 / n3; paraphrased in §12). n1: every tool and feature has a default order and hands it
> to the pool; when rate-limited, the pool walks down that order automatically — and it must also check that the remaining quota is enough for the task's model and reasoning level
> to finish the **whole** task; if not, it does not hand the account out. n2: e.g. coding must be `opus 5.5 high -> neo 4 high`; beyond that, switch accounts only, never models —
> the tool's definition is authoritative. If a tool has no definition, notify the owner via Lark, block the tool until the owner defines it, then update the tool's model definition,
> commit it to the corresponding repo (Gideon or dev-harness), and resume the task.

## 1. Contract (the caller does only three things)

```python
from model_accounts import pool
from model_accounts import modelorder
task = pool.Task(site="dev-harness/pod-launch", category="feature", size="M", id="1234567")
order = modelorder.resolve(modelorder.load(definition_file), task.site, task.category)   # e.g. [opus 5.5 high, gemini-… high]; undefined → None
t = pool.pick_for(task, order, caller="dev-harness/pod-launch",
                  claude={"token_source": "files", "config_dir": pool.PER_ACCOUNT, "argv": claude_argv})
if isinstance(t, pool.Undefined): ...       # tool has no order defined: ask the owner and block (§7.1); never fall back to a default order
if isinstance(t, pool.External): ...        # this slot is a local model (`local:`); the caller runs it itself; if that fails → pick_for(..., start=t.index + 1)
if isinstance(t, pool.Wait): ...            # whole chain exhausted: t.until = earliest time an account frees up; t.reasons = why each account in each slot failed (no downgrade)
pool.write_env_file(t.choice, env_path)      # the new env (incl. token / key) is handed over only via a 0600 file
... run with t.candidate.model + t.candidate.effort (agy-type accounts: run t.choice.argv, this package's shim; do not swap in another model / effort) ...
pool.finish(t, pool.classify_output(tail, rc=rc, account=t.choice.account), claude={...same as above},
            usage={"input": …, "output": …, "cache_read": …})   # tokens actually spent (token-based estimation depends on this, pick-calibration.md §4)
```

- **`Candidate(model, effort, tiers=())`** (`modelorder.Candidate`): a **concrete** model (tool-side tier names are resolved by the tool; models are not the pool's business) + reasoning effort
  (`modelorder.EFFORTS`). The family is derived from the model id prefix (`modelorder.FAMILY_PREFIXES`: `claude-` / `gpt-` `codex-` / `gemini-` / `local:`;
  unrecognized → error, never guessed). **One slot = one model**: the pool rotates accounts only within that slot, in the order `modelorder.FAMILY_TIERS` (Claude = subscription → the same model
  hosted by agy → Claude API key; codex = subscription → key; agy's Gemini = login → key). If `tiers` is set, the slot uses only those account kinds.
  The pool never falls back to models the tool did not list, never adds models, never downgrades; whole chain exhausted = `Wait`. Paid keys remain subject to their master switch and the credit-headroom gate.
- **`Task(site, category, size, id)`**: the call site (`<project>/<point>`, e.g. `dev-harness/pod-amend`, `gideon/runner`) is required; the category (e.g. `feature` /
  `bug` / `review` / `chat`, a closed vocabulary defined by the caller) is required; size (`S` / `M` / `L`, `""` if unknown) and task id (reuse the same id when a task
  resumes on another account mid-way, so estimation stitches the segments into one task) are optional.
- **Returns**: `Ticket` (`choice` = that family's `Choice`; `candidate` / `index` = which slot in the order; `tier` = account kind used; `need` = estimated requirement;
  `basis` = estimation basis; `id`) / `Wait` (`until` + the reason for each account in each slot) / `Undefined` (no order defined) / `External` (the local-model slot). Callers no longer write switch-account / go-to-agy / go-to-API branches: on a rate limit, report via `finish`, then `pick_for` again
  (same `Task.id`), and the pool walks down the same order.
- **`finish(ticket, outcome)`**: `outcome` = an outcome word or the full verdict from `classify_output` / `classify_session`. It does two things:
  ① passes it to that family's `report` as before (cooldowns, evidence, key ledger, agy ledger — criteria unchanged); ② reads the quota once "after the run" and records the before/after delta as a **sample** (§3).
  If a different process does the wrap-up (dev-harness: shim starts it, watcher finishes it) → pass the `Ticket.id` string; the pool's in-flight ledger holds its before-reading (the in-flight ledger never stores tokens).

## 2. Walking down the order (`pool.pick_for`)

For each slot in the order, in sequence:

0. `order` is None / empty → `Undefined` (§7.1). A `local:` slot → `External`.
1. For this slot's model, go through `Candidate.tier_list()` one account kind at a time, delegating to that family's picker (`claudepool.pick(tiers=(kind,))` / `codexpool.pick(tiers=…)` /
   `agypool.pick(tiers=…)`; an agy-hosted account requires **this model** to actually exist in the catalog, `agyleg.agy_model`). The **existing criteria** — rate limits, cooldowns,
   missing token, not logged in, key blocked — still decide whether this slot has an account (not re-implemented here). No account in this slot → reason goes into `Wait.reasons`, next slot.
2. Got an account → using its **actual account kind** (`Choice.tier`; credit about to expire makes the subscription query return a paid key) read the account's current **metered window** readings
   (§4 table) → subtract other in-flight tasks' estimated holds on the same account (§5) → compare with this task's estimate `need` (§3). **Enough → hand it out**; not enough → the reason ("5h has 12% left, need est. 30% (basis: P80 of 6 similar tasks)") goes into `Wait.reasons`, this account is
   `avoid`ed for this call, and the same kind picks the next account (another one may suffice); no account of this kind suffices → next kind for the same model; nothing for this model → next slot in the order.
3. If a window that has an estimate is unreadable (probe failed, agy `/usage` unreadable), or there is no estimate (cold start) and no window at all is readable → **probe live once, then judge**
   (D1, `pool._fresh_probe`; Claude actually sends a very short prompt, codex / agy do another zero-quota read; a live probe that finds a rate limit / exhaustion = not enough; window-opening trade-off in `pick-calibration.md` §3). Still unreadable = **undecidable**: never treated as enough (iron rule 7). Remember the "first undecidable account" and keep walking;
   only if the entire order has no account that is "decidable and enough" is that undecidable account handed out, with `Ticket.blind=True` (decision D1). **Paid keys rank after it**:
   if an undecidable subscription / login account was seen earlier, a paid key is not handed out first (a probe hiccup must not cost money); expiring credit (item 6) is exempt from this rule.
4. Paid keys have no windows: the credit-headroom gate (`credit.paid_gate`) and the local key ledger apply as before; additionally, the estimated tokens are converted to dollars and checked against registered credit (D4,
   `pool._paid_money`, `pick-calibration.md` §6; unregistered = no money-based block; dollars pre-held by in-flight tickets on the same key are deducted first). Paid segments with tokens or actual spend also record samples.
   **A key without registered credit is treated as post-paid and used** (the spending limit is configured on the provider platform; hitting the limit / out of funds → marked unavailable, walk down; decision n5,
   which superseded item 1 of n4, "only spend the free credit"). Monthly recurring grants are tracked per cycle, spent early in the last 7 days, and the dashboard shows face value / used / remaining / next cycle (n4 items 2 and 3, `docs/design/legs.md` §7).
4a. agy-hosted accounts: any `--model` / `--effort` in the caller's claude command line is replaced with this slot's (`pool._pin_argv`); the agy catalog must have
   **this effort level of this model** (`<model>-<effort>`; only a lower level available → not handed out, never downgrade effort). The returned env carries `agyleg.NO_FALLBACK_ENV=1`:
   if the shim fails it fails honestly (line prefix `agyleg.NO_FALLBACK_TAG` + `quota` / `auth` / `unavailable`) and never silently switches to real claude / an API key — the next account kind
   is decided by the pool following the order. The returned argv is a **fresh process** `python -m model_accounts.agyshim` (no host injected): the agy state file location (`agyleg.ENV_STATE`) and the agy binary
   (`agyleg.BIN_ENV`) are resolved at pick time and passed via env; the concrete model id does not consult the host's tier table (`agyleg.claude_model_of`; review M1, locked by
   `tests/test_claude_pool.py::test_agy_choice_argv_runs_in_a_fresh_process_without_host`, which really spawns a subprocess).
4b. When codex readings contain multiple limit groups, **each group is judged separately** (`pool._enough`; if any group is decidably not enough, it is not enough; never merge same-named windows across groups into one slot, review M3).
4c. The undecidable account tried first (D1) is re-judged inside the lock that records the in-flight ticket: if another process just took it and it is now known to be insufficient → not handed out (review M2).
5. Nothing works → `Wait`: `until` = the earliest of each slot's "cooldown until" and "reset time of the insufficient window" (after a reset the remaining amount = full quota, see §3).
6. Exception as before: expiring free credit (`credit.promoted`, design §2.5) is promoted ahead of the subscription slot by that family's picker, regardless of whether the order contains a paid slot
   (the original rule was already "independent of whether paid use is allowed"); `no_keys` still blocks it.

## 2a. Reserve line: accounts at the line are not given to automated tasks (`reserve.py`, decision n2 of 2026-12-05)

Requirement: for `claude:claude` (Max 20x), once 7-day weekly usage is ≥ 90%, it is no longer given to any automated task (treated as unavailable, walk to the next slot) and is kept for the owner's own use;
`claude:claude_all` (Max 5x) may be used up, no reserve line. Applies to both dev-harness and Gideon. The criteria live only in `reserve.py` (its header comment is the full spec); this section only covers where it hooks in:

| Step | How the reserve line applies |
|---|---|
| Registration | `reserve.RESERVES`: account → window → percent (no line unless registered; listed by `task plans`). Only accounts of `reserve.FAMILIES` may be registered (all their pick entry points honor it) |
| Claude picking (`claudepool._sub_choice`) / D1 live probe (`pool._fresh_probe`) / dev-harness legacy API (`balance.probe_account`) | `reserve.apply`: used ≥ line → unavailable to automated tasks, walk down; the reason starts with "at reserve line", `until` = that window's reset (never phrased as "out of quota"); a window with a registered line whose usage is unreadable → "unprobeable" (`quota_unknown`; never treated as below the line) |
| dev-harness legacy balancer (`balance.balance` / `python -m …balance`, pick-account at pod start) | headroom `headroom(…, account)` is computed against the line; the all-unavailable fallback (2nd "unprobeable" and 3rd tier) **never picks an account it cannot rule out as being at the line**: at the line (even if the verdict also has a harder rate limit / over-threshold) or the line's window is unreadable (if only those remain → `account=None` + `reserved_all`, CLI rc 75, empty stdout); a single logged-in account is still probed (when it has a line) |
| Enough to finish (§3) | `pool._enough` caps these windows at the line (`reserve.cap`) ⇒ used + estimate > line = not enough; the reason says "counted up to the reserve line" + the line value |
| Dashboard / HA | `quotaboard.board` per slot `reserve_pct` / `reserved` (line ≤ used < 100; full = exhausted) / `reserve_note`, and `reserve` on the account (`docs/design/quota.md` §1) |

The `7d` line also governs per-model weekly axes (`7d_<model>`). **The owner's own interactive sessions** need the portion above the line: the caller must say so explicitly (`honor_reserve=False` on `balance.probe_account` /
`balance.balance`, CLI `--owner-session`); otherwise the line is always honored (fail-safe). The codex / agy direct pickers (`codexpool.pick` /
`agypool.pick`) do not check reserve lines yet, so accounts of those two families may not be registered for now (locked by `tests/test_reserve.py`; to add lines for them, first make those pickers honor them).

## 3. How "enough to finish" is judged (`taskcost.enough`, pure function)

- Unit: **usage percent** of each metered window (the windows of this slot's account). Estimation first works in tokens, then converts to percent via "≈ N percentage points per dollar";
  windows that cannot be converted fall back to the percent history below, scaled across accounts by plan multipliers (D3 / D4, `pick-calibration.md` §4).
- `need[window]` = estimate (§3.1); `dur` = estimated duration; `rem = limit − used − in-flight holds`; `ttr` = time until this window resets.
- Assuming uniform consumption, the share spent before the reset is: `front = need × min(1, ttr / dur)` (`dur` unknown → 1, i.e. no credit for the reset).
- **Every window of the slot is checked** (`taskcost.METERS[meter]`):
  1. Any window decidably insufficient → **not enough** (even if other windows are unreadable): for windows with an estimate, `rem < front` or `need − front > limit`; for windows without an estimate, already `rem ≤ 0` (full);
  2. otherwise, a window with an estimate but no reading → **undecidable** (§2.3);
  3. otherwise **enough**. Windows with no estimate (no history) and no reading are not judged (D2).

### 3.1 Estimation (`taskcost.estimate`): from history, not hard-coded constants

Sample = the usage one task actually spent on one slot (at `finish`: "after reading − before reading", §6). Walk from finest to coarsest and take the first level with **enough samples** (`taskcost.MIN_SAMPLES`):

| Level | Key |
|---|---|
| 1 | site × category × size × meter × model × effort |
| 2 | site × category × meter × model × effort |
| 3 | site × meter × model × effort |
| 4 | meter × model × effort (any site) |

- **Each window is estimated separately** (a window with few samples does not drag the others down): take the `taskcost.QUANTILE` quantile (nearest rank) of the level's complete samples, then take the max with the lower bound from that level's
  **truncated samples** (§6: hit the limit mid-way = spent at least this much).
- No level has enough → the max over the samples that exist at the finest level (`sparse`); none at all for the same model × effort → the max any task ever spent on this meter
  (`meter-max`, conservative); this meter's window has never had a sample → no estimate for this window: only block "already full", nothing else (D2).
  `Ticket.basis` = the shared basis if all windows agree, `mixed` if not, `none` if no window has one; `Ticket.why` states the basis (`taskcost.describe`).
- Duration `dur` uses the same levels and quantile (only the quantile tier counts); unavailable → unknown (§3 then gives no credit for the reset).

## 4. Which window each slot reads

| Meter | Windows | Reading source | Limit |
|---|---|---|---|
| `claude/subscription` | `5h` / `7d` | at pick time the quota-header probe (`session_pct` / `week_pct` / `resets` from `quotahdr.decide`, `balance` local cache); at `finish` a live probe (bypassing cache) | `probe.DEFAULT_SESSION_MAX_PCT` / `DEFAULT_WEEK_MAX_PCT` |
| `claude/agy` | `5h@claude_gpt` / `7d@claude_gpt` | agy `/usage` (zero-quota read, `agypool.read_usage`) | 100 |
| `agy/subscription` | `5h@gemini` / `7d@gemini` | same as above | 100 |
| `codex/subscription` | `primary` / `secondary` | each window of `codexquota.snapshot` (`Choice.evidence["windows"]`): for same-named windows across limit groups take the most-used one, **paired with its own** reset time (samples only); with multiple groups also `primary@<group>` …, and sufficiency is judged per group (§2 item 4b) | `codexquota.reserve_pct()` |
| each family's `paid` | none | — | — (D4) |

## 5. In-flight holds (local `state/model-accounts-taskcost.json`, env `taskcost.STATE_ENV`)

- When `pick_for` hands out an account it records an in-flight ticket: account, meter, before-reading, `need`, start time, `Task`, token fingerprint / first 8 chars of the key's sha (never the token / key itself).
  **Recording the ticket and "re-judging sufficiency" happen under the same lock** (`taskcost.record_open(check=…)`): if two processes pick the same account at once, the later one re-judges inside the lock against the current in-flight tickets
  and loses if insufficient, moving to the next account (the same headroom is never handed out twice).
- When another task picks the same account, each window subtracts the sum of in-flight tickets' `need` (conservative: the portion already spent is counted again in the reading).
- A ticket closes at `finish`; if the caller crashed without `finish` → it stops counting after `taskcost.TICKET_TTL_S` (decision D5).
- Concurrency: if other in-flight tickets exist on the same account, this sample's before/after delta includes their consumption → marked `overlap` (overestimate = conservative; still used for estimation, settled together with D3).

## 6. Reporting back and correcting estimates (`pool.finish`)

- **Report first, then record the sample**: if that family's `report` cannot write (cooldown ledger lock unavailable) → raise and keep the ticket open (the caller retries `finish`; this limit hit must not be lost);
  if the in-flight ledger lacks the ticket (expired / picked on another machine) but a `Ticket` is in hand → still report, no sample. Success clears only the whole-account cooldowns recorded "before the run started"
  (`claudepool.report(since=…)`; likewise for agy-hosted "exhausted" and API key "limit reached", review M4).
  If the ticket is not in the in-flight ledger, `Ticket.start` is used as the run start. If `task pick` failed to hand over the env → the ticket is closed immediately as `failed` (it never ran; it must not hold in-flight quota).
  `task finish --output-file` requires `--rc`; `is_error: true` in `claude --output-format json` (rc 0) counts as failure. Codex tickets are judged by `codexpool.classify`.
- `ok`: before/after delta → one **complete sample**. If a window reset mid-task (`resets_at` differs before vs after) → that window is dropped from this sample (cannot be computed), the others are kept;
  if no window can be computed (unreadable after the run) → **not recorded** (an empty sample would turn "no history" into "undecidable"). Running the same task id again after it finished (`ok`) = a new task.
- `limited` (hit the limit mid-way): this is a **truncated sample**, lower bound = `limit − before-reading` of the window that was hit (it spent at least that much to hit it); afterwards
  `pick_for` resumes with the same `Task.id` → segments are summed by `Task.id` × meter, and when the final segment is `ok` the whole task becomes one complete sample.
  ⇒ Underestimates grow automatically next time (the estimate is the larger of "quantile" and "truncated lower bound").
- `auth_failed` / `transient` / `failed`: only passed to that family's `report`, no sample (not a quota issue). A transcript with no conclusion (no transcript / stopped at the user's turn)
  = `failed` (`claudepool.classify_session`; never treated as success).
- Each sample is also shadow-written to the NAS ledger (event `task.cost`); decisions read only the local copy (decision D6).

## 7. Where model orders are defined, what happens when undefined, and how dev-harness spawn points change (the dev-harness / Gideon side is assigned separately; this only sets the conventions)

### 7.1 Where definitions live and how they change (recommended, decision D8)

- **In the caller's own repo**, as one JSON definition file (dev-harness: recommended `lib/modelorders.json`; Gideon: recommended `src/gideon/modelorders.json`).
  Shape and read/write live only in `modelorder` (`load` / `resolve(table, site, category)` / `set_chain`): key = site, or `site#category` (when one site needs different orders
  per category); value = a list of `"<model> <effort>[ [kind,kind]]"`. The pool repo holds no tool's order (the pool does not define orders for tools).
- **Undefined** → `pick_for` returns `Undefined` (CLI rc `pickcli.EX_UNDEFINED`). The caller (not the pool) follows these deterministic steps:
  1. Through its existing "ask the owner" channel, DM the owner and open a thread (dev-harness: podstate owner-ask / needs_human; Gideon: its own Lark outlet),
     stating which tool / site / category lacks a model order and asking for a reply in the form "model effort -> model effort"; the task blocks and waits (never run with a default first).
  2. The owner replies in that thread → the caller passes the reply verbatim to `model-accounts order set --file <definition file> --site <site> --chain '<reply>'`
     (= `modelorder.set_chain`: validate with `parse_chain` first; if recognized, normalize and write; if not → non-zero exit + reason, and the caller posts the reason back to the same thread and asks again —
     never guess which model "neo 4" is).
  3. The caller commits that one file in **its own repo** (dev-harness and Gideon each commit their own; never edit the other's repo), then calls `pick_for` again to resume the task.
- Only the shorthands in `modelorder._model_id` are recognized (`opus 5.5` → `claude-opus-5-5`, `gpt 5.5` → `gpt-5.5`); everything else needs a concrete id
  (confirmed in n3: "neo 4 high" = agy's Gemini 4 Neon High, written as `gemini-4-neon high` in definitions).

### 7.2 Migrating dev-harness's existing orders

dev-harness's current orders live in the NAS tier table (`bin/model-tiers`: tier → ordered members `harness_tier_chains`; member → concrete model `harness_model_tiers`) +
a tier tag per kind of work in code (`modelroute.rules.TASK_TIERS`). Migration (recommended): **one-time export** — for each site, expand the members of the chain its tier is bound to into
"concrete model + effort" and write them into `lib/modelorders.json` (`high` tier = Opus → gpt; Qwen members of the `medium` tier become `local:<name>`).
**Coding sites** (the `code` tier) are set per n3 to `["claude-opus-5-5 high", "gemini-4-neon high"]`: after Opus subscription accounts /
agy-hosted Opus / Claude API keys are all exhausted, agy's Gemini 4 Neon High does the writing; no further model switches, and once exhausted return "earliest time an account frees up"
(this overturns the 2026-10-22 "coding = Opus only" rule and the "Opus only" part of the "code chain never drops to gpt" note in dev-harness's `modeltiers.chains` header). From then on **the definition file is the single source of truth**;
the two tier-table tables keep only "tier name → concrete model" for not-yet-migrated legacy sites; once a site is migrated, delete its row in `TASK_TIERS` (never keep two orders side by side).
The export script and per-site switch-over are the dev-harness half (harness-dev).

### 7.3 Spawn points

The source of truth for the spawn-point list is dev-harness `lib/accounts/spawnsites.py` (`SPAWN_SITES` / `AGY_LEG`); every change follows three steps:
**① the site has a row in the definition file → ② `pick_for` replaces the picking in `build_child_env` / `inherit_or_pick_env` / `podspawn child-env` / `plan_child_env`
(delete the whole "go to agy / go to API" branch after a rate limit — that now happens as account rotation inside the pool's slot) → ③ `finish` at wrap-up.**

| Site | How it picks / switches today | Change to |
|---|---|---|
| `pods/bin/pod-launch.sh` (via `podspawn child-env`) | picks at pod start; the watchdog shim switches accounts on rate limits | `Task(site="dev-harness/pod-launch", category=ticket type, size=ticket size, id=card id)`; the shim uses the CLI (§8) to get the env file |
| `pod-amend.sh` / `pod-amend-plan.sh` / `_pod-amend-run.sh` | picks when amending / revising the plan | same as above, one `site` each; `id` = the same card ⇒ resumed segments stitch into one task |
| `pod-resume.sh` | resume pod | `pick_for` again with the same `id` (the pool walks down the order and avoids the account that just hit its limit) |
| watchdog shim (account-failover pod-retry) | switches accounts, goes to agy, goes to API itself on rate limits | only `finish(limited)` + `pick_for` again; delete the ladder from the shim |
| `lib/autodevdispatch/relay.py` (dispatch sessions) | `plan_child_env` | `site="dev-harness/autodev-dispatch"`, `category` = specialist name |
| `lib/brainask` · `bin/prqa-asset-finalizer` · `lib/readonlyreview.py` | each picks on its own | one `site` each, one row each in the definition file |
| `lib/auto_feature/agents.py` | `inherit_or_pick_env` | same as above |
| `pod_watcher` / `standalone_watcher` / `backend-review.py` / doctor `agent_runner` (already on the agy leg) | route agy themselves in `_route_claude_pool` / `_run_routed` | hand `argv` to `pick_for` (agy-type accounts need it); session rules such as `fresh_ok` stay with the caller (they concern sessions, not accounts) |
| `lib/cardorch/decide.py` · `lib/findings/podnudge.py` | same as above | same as above |

When dev-harness switches: after bumping its pin to a tag that includes `pick_for`, **one site at a time**; sites not yet switched keep using the old APIs (not a single line of the old APIs was removed).

## 8. Command line (for shell spawn points)

```bash
model-accounts task pick --site dev-harness/pod-launch --category feature --size M --task-id 1234567 \
  --orders-file lib/modelorders.json \
  --token-source files --config-dir per-account --env-file /path/child.env --json
# rc 0 = account handed out (env in the file; JSON has the ticket id); 75 = wait; 78 = no order defined (ask the owner); 79 = local-model slot (caller runs it)
model-accounts task finish --ticket <id> --outcome ok --token-source files --config-dir per-account --json
model-accounts task estimate --site dev-harness/pod-launch --category feature --size M --meter claude/subscription \
  --model claude-opus-5-5 --effort high --json                                         # read-only: estimate and basis
model-accounts order show --file lib/modelorders.json --site dev-harness/pod-launch --json      # read-only: this site's order / undefined
model-accounts task plans --json                     # read-only: each account's plan (with evidence), model prices (with sources), reserve lines (`reserves`)
model-accounts task seed --file seed.jsonl --source dev-harness/account-quota --dry-run   # cold-start seeds (pick-calibration.md §5)
model-accounts task calibrate --out-dir /path/calibration --from-ledger --json        # daily calibration summary (pick-calibration.md §7)
model-accounts order set --file lib/modelorders.json --site dev-harness/pod-launch --chain 'opus 5.5 high -> gpt 5.5 high' --by owner
```

`--env-file` is required (the new env goes only into a 0600 file, never to stdout). For agy-hosted accounts, the claude command line is passed as `--argv-json '<JSON array>'`.
If the local-model slot fails and walking should continue: `--start <next slot>`. Exit-code constants: `poolcli.EX_WAIT` / `pickcli.EX_UNDEFINED` / `pickcli.EX_EXTERNAL`.
Plain-text output: `TICKET=` `ACCOUNT=` `MODEL=` `EFFORT=` `TIER=`; agy-type accounts also get `ARGV_JSON=` (launch exactly that). `task finish --output-file` judges the outcome by the ticket's family
(Claude: `claudepool.classify_output`; codex: `codexpool.classify`; agy's Gemini has no output classifier → `--outcome` required).
A `local:` slot takes precedence over later slots: when reached it returns `External` (local models are not the pool's business; it is handed back to the caller as "available"), and undecidable accounts noted earlier are not handed out first.

## 9. Decision points (decided 2026-12-06; where each landed: `docs/design/pick-calibration.md` §1)

| # | Question | Decision |
|---|---|---|
| D1 | Hand out an account whose readings are unreadable? | Probe live once first (Claude actually sends a very short prompt; codex / agy do another zero-quota read); only if still unreadable follow the original recommendation: hand it out only if no decidable-and-enough account exists in the whole order, mark `blind`, paid keys rank after it |
| D2 | Cold start | As recommended: windows without an estimate only block when full; import historical seeds from the dev-harness `account-quota` ledger (`task seed`; the exporter belongs to dev-harness) |
| D3 | Different plans | Register each account's plan (`plans`, with measured evidence) and convert by official multipliers; concurrent samples carry `overlap` and are still used (excluded when calibrating "percentage points per dollar") |
| D4 | Paid keys / units | Work in tokens: subscription accounts convert to window percent via self-calibration; API keys convert to dollars via official prices and are checked against credit (unregistered = post-paid, used as-is) |
| D5 | In-flight tickets | Reserve the estimated quota when dispatching; release only at `finish` and record the actual sample; `taskcost.TICKET_TTL_S` only covers tickets never reported back |
| D6 / D7 | Where samples live / effort vocabulary | As recommended (local copy is authoritative + shadow-write to ledger; `modelorder.EFFORTS`) |
| D8 | Where order definitions live | JSON in the caller's git repo (§7.1; the dev-harness / Gideon files are assigned separately) |
| D9 | "neo 4 high" | `gemini-4-neon high` (n3) |

Additionally: **self-learning estimation** (daily calibration summary md + correction factors + a hard gate requiring it to be read before estimating), `pick-calibration.md` §7–§8.

## 10. Claude's generic picker (`claudepool`; both `pool.pick("claude")` and the Claude slots of `pick_for` go through it)

- All criteria are in the `claudepool.py` header comment (ladder: expiring-credit key → subscription account → the same model hosted by agy → Claude API key; local cooldown ledger; reporting),
  reusing the criteria of `balance` / `failover` / `apileg` / `agyleg` / `credit` (never a second copy). Caller differences are parameters: `token_source`
  (`files` = `.oauth-token` in each account's directory; `store` = the NAS copy of the `creds` credential layer; or `{account: token}`), `config_dir`
  (`PER_ACCOUNT` / a fixed directory / callable), `order` (omitted = `balance.env_order()`, i.e. the registration order from env `ACCOUNT_ORDER`), `tiers`, `record`.
- Cooldown ledger: `state/model-accounts-claude.json` under the host root (env `claudepool.STATE_ENV`; flock + atomic write; an unparseable copy is moved aside as evidence).
  Rate limits cool down until the structured recovery time (capped at `claudepool.MAX_COOLDOWN_S`) or per banner / backoff ladder; a model family's own quota cools down only that family; on auth failure the credential is re-fetched first —
  if the token changed nothing is recorded, otherwise cool down `claudepool.AUTH_COOLDOWN_S` and record the fingerprint (invalidated automatically when the token changes) + alert once; success clears the whole-account entry (recorded before `since`).
- **Session affinity** (v0.6.2; criteria `claudepool.session_of` + the "session affinity" part of the `claudepool.py` header): for a `--resume` session in `argv`, the pool itself determines where it lives
  (never relying on a caller-tracked "current account"). An agy session (present in agy's registry) → only the agy slot can resume it; subscription / paid slots are not candidates (reason key `session`, stating that only "drop `--resume`
  and start a new session" makes a Claude account reachable; `Wait.until` ignores them). A claude session whose transcript is found in exactly one subscription account's directory → that account is preferred if it has quota (resume in place, no move).
  `pick_for` picks this up automatically via the same `claude["argv"]`; callers need no change. Pitfall card `docs/pitfalls/pick/agy-session-cannot-resume-on-claude.md`.
- Verdict `classify_output`: real rate limits first → transient (529 / Cloudflare block page) → auth failure → other; agy slots look at the shim's no-fallback line.
  `classify_session`: transcript verdict → same shape (no verdict = `failed`).

### 10.1 Known limits (stated honestly; left over from review round 2 on 2026-12-06, scheduled for later)

- Without `order`, `balance.env_order()` is used (env `ACCOUNT_ORDER`; when unset it is dev-harness's account names) ⇒ **Gideon must either set `ACCOUNT_ORDER` or pass `order=`**.
- The local cache of subscription quota probes is keyed by **account name** (not token): if the same account name on the same machine gets a new token, readings remain the old token's until the cache expires.
- Coming back after `External` with `start=index+1`: "undecidable accounts" (D1) ranked before the local slot are no longer considered (walking restarts from the next slot).
- On success, codex / agy `report` clears per their original criteria (ignoring `since`); only Claude's three account kinds honor it.
- `finish` called twice on the same ticket: the second time it is no longer in the in-flight ledger → `ValueError` when finishing by id (with a `Ticket` in hand it only reports, no sample).
- An unparseable `claudepool` cooldown ledger is moved aside as evidence and restarted empty (unlike `taskcost`, where a temporarily unreadable ledger raises `StateBusy`): losing cooldowns costs at most one extra limit hit.

## 11. Tests

`tests/test_pick_for.py` (walking the order, sufficiency, undecidable handed out last, paid after undecidable, expiring credit, agy no effort downgrade, Wait timing, in-flight holds,
finish reports first) · `tests/test_taskcost.py` (every window checked, per-window levels, truncated samples, discard on window reset, no empty samples, resumed segments stitched, re-judge inside the lock) ·
`tests/test_claude_pool.py` (Claude slots, reporting, Cloudflare header does not mask a real 401, agy-type argv really runs in a fresh subprocess, a late success does not clear entries recorded during the run) · `tests/test_modelorder.py` (definition files).
Tests for token-based estimation / plans / self-learning: see `pick-calibration.md` §11.
Mutation probes: the `pick-for-*` and `pick-calib-*` entries in `devtools/mutation-specs/locks.json`. The network seal only allows loopback: probes / `/usage` / keys are always faked.

## 12. Source requirements (paraphrased)

n1 (2026-12-06): Switching to agy when a pod start or amendment hits a rate limit should be the pool's job. Every tool and feature has a default order and hands it to the pool,
which assigns an account; if the pool finds a rate limit, it walks down the tool's order automatically to find an account with quota — and not merely "has quota": the remaining quota must be
enough for the model and reasoning level the task will use to finish the whole task, otherwise the account is not given. It then returns the account to the tool.

n2 (2026-12-06): In some cases, e.g. coding must be `opus 5.5 high -> neo 4 high`; beyond that, switch accounts only, never models — the tool's definition is authoritative.
If a tool has no definition, notify the owner via Lark which tool lacks a model order; the tool blocks until the owner defines it (by replying in the alert DM thread),
then the tool's model definition is updated, the code committed to the corresponding repo (Gideon or dev-harness), and the task resumes.

n3 (2026-12-06): All open questions confirmed ("neo 4 high" = agy's gemini-4-neon-high; coding = Opus 5.5 high → Gemini 4 Neon high).

n4 (2026-12-06): API keys are mainly monitored, rarely topped up; what matters is the free API credit granted (Claude grants about 200 USD per month).

n5 (2026-12-06, correcting item 1 of n4): Keep the pool's original rule — a key without registered credit is treated as post-paid and used as-is, relying on the spending limit set on the
provider platform; the owner manages the limits and occasionally tops up.
