# Rate-limit classification and account switching (area `failover`) -- classify failures, read quota, pick, switch, carry transcripts, read-only status

> Manual for this area (the `failover` area in `devtools/lib/kb.py::AREAS`; read it in full before changing `ratelimit`
> `sessionstate` `quotahdr` `probe` `balance` `failover` `carryover` `status`). The code was moved verbatim from dev-harness
> `lib/agentkit/` on 2026-11-30 (step 1 of the move, `docs/design/accounts.md` §2); the full call-site contracts, the history
> behind the load-bearing invariants, incident reports and measurements live in the **dev-harness repo**
> `docs/design/account-failover.md` / `account-quota-probe.md` (the "manual" referred to in code docstrings).

## 1. Load-bearing invariants (weakening any of them silently loses work; dev-harness `account-failover.md` §3)

1. **Real rate limit ≠ transient overload ≠ auth lost**: the three are classified separately (`ratelimit.py`; 529 / 503 /
   Overloaded are recognized as overload via the host slot `transient_model_error`, not charged to the account, retried on the
   same account; auth failures are their own class). A **Cloudflare 403 block page** (wrapped by the CLI as "Failed to
   authenticate") is transient, ⛔ not an auth failure: block-page wording `ratelimit.CLOUDFLARE_RE`, or `cf-ray`-style
   `CLOUDFLARE_WEAK_RE` **and** a 403 (a response header alone does not count, so it cannot mask a real 401); checked before the
   auth criterion (merged from Gideon `dev/quota.py` in v0.5.0, dev-harness design §6.2; pitfall card
   `docs/pitfalls/failover/cloudflare-403-is-not-auth-failure.md`). ⚠ This is a behavior change on the dev-harness side: such
   output used to take the auth-failure path.
2. **Three quota states**: `has quota` / `no quota` (negative evidence) / `cannot tell` (`probe.UNKNOWN`), ⛔ never collapsed
   into a bool; an account we cannot assess **may be tried once** (the "try once" rule in `failover`), but the wording must
   match the evidence strength (an unreadable number is written as "unknown", never 0 / 100 / `None%`).
3. **Ping-pong prevention**: an account we just switched away from is not switched back to before its window resets; "which
   accounts were tried in this event" is recorded by the caller in its own state (the pool only tracks facts about accounts).
4. **Switching keeps the context**: on a switch the session transcript is moved into the new account's config dir
   (`carryover`), so the new account's `--resume` picks it up; if the move fails, fall back to the old behavior --
   ⛔ never block a switch on moving the transcript.
5. **Rate-limited until when**: prefer the server-provided instant (`quotaLimits.resetsAt` in the transcript, `sessionstate`;
   banner times are read with their time zone, `ratelimit.parse_reset_instant`), and back off only when it is unreadable;
   logs / DMs never print a bare `rate_limited_until`.

## 2. Modules

| Module | Responsibility | Criteria / entry point |
|---|---|---|
| `ratelimit` | A failed claude call: real rate limit / overload / auth failure? When does it recover? (output tail + banner) | `ratelimit.py` (`is_rate_limited` `parse_reset_instant` …; `-m model_accounts.ratelimit match` for shell) |
| `sessionstate` | Reads the **tail** of a session transcript to tell what state the session stopped in and until when it is rate-limited (no requests) | `sessionstate.py` (ported from Gideon `dev/quota.py`) |
| `quotahdr` | Sends one tiny `POST /v1/messages` (same setup-token) and reads the `anthropic-ratelimit-unified-*` headers → session / weekly quota and reset instants | `quotahdr.py::decide`; tests accept only fake responses (env `AGENTKIT_QUOTA_FAKE`) |
| `probe` | Legacy-path criteria (`claude -p` + `/usage` panel) + display helpers shared by both paths (`UNKNOWN` `describe_axes` `axes_of`) | `probe.py`; ⚠ the legacy path runs only with the fallback valve open and no token; design §12 item 5 decided to remove it as a separate step |
| `balance` | Account picker: account enumeration (has a setup-token = pickable), per-account probe + short-TTL cache, most-headroom, the single source of truth for **account → config dir**; `probe_account` verdicts pass through the account's reserve line (`reserve.apply`, `docs/design/pick.md` §2a: line reached = unusable for automated tasks; `status` shows "⏸ no longer used for automated tasks: <reason>") | `balance.py` (`config_dir` `pick_most_headroom` `headroom`; `-m model_accounts.balance` for shell) |
| `failover` | Switching: whom to pick, ping-pong prevention, try-once when unknown, evidence wording, inferring the current account, one-step switch for one-shot processes, seams to the third tier / agy leg | `failover.py` (`switch_env` `apply_switch` …) |
| `carryover` | Moves the transcript into the new account's config dir on a switch (cwd → project dir name via the host slot `project_dir_name`) | `carryover.py` (switch env `ACCOUNT_SESSION_CARRYOVER`) |
| `status` | Read-only view of each account's current state (no switching, no writes) | `status.py` (dev-harness `bin/account-failover status`) |
| `claudepool` | **Generic** Claude-family picking / reporting (independent of dev-harness pod shapes; reuses the criteria above, ⛔ no second copy): ladder, local cooldown ledger, `classify_output` | `claudepool.py` docstring; manual `docs/design/pick.md` (area `pick`, a separate area) |

## 3. Locations and switches

- Quota cache: local to the machine, shared by cc and pods (`balance` docstring; env `ACCOUNT_USAGE_CACHE` / `ACCOUNT_USAGE_TTL`).
- Pick thresholds / order / probe: env `ACCOUNT_ORDER`, `ACCOUNT_SESSION_MAX_PCT`, `ACCOUNT_WEEK_MAX_PCT`, `ACCOUNT_PROBE_MODEL`
  (a tier name is resolved via the host slot `tiertable`), `ACCOUNT_PROBE_TIMEOUT`; the values are the constants in `balance.py` /
  `failover.py` (⛔ do not copy them into docs).
- Master switch `ACCOUNT_FAILOVER`; how long "tried" is remembered: `ACCOUNT_FAILOVER_TRIED_TTL` (`failover.py`).
- Every "until when" is still decided by **local** state (pod state / local files). From step 2 on, the same events are
  **shadow-written** to the NAS ledger (`balance._probe_quota` real probe → reading + server rejection / 401 / allowed;
  `failover.note_reset` → rate-limited until when), write-only; reading back waits until the books reconcile. What is
  recorded: `docs/design/ledger.md` §3.
- Known limitations (moved verbatim, unchanged): `balance.save_cache` writes a fixed-name `<path>.tmp` and then `os.replace` --
  readers never see a partial file, but two processes writing at once can clobber each other's temp file (worst case one lost
  cache write, re-probed next tick); `carryover.carry` uses copy2 to a pid-suffixed temp name and then replace. Neither is on
  the atomic-write guarded list (`devtools/lib/atomicwritelint.py::GUARDED`); switching them to `_internal.atomicio` is a
  behavior change and will be a separate step.

## 4. Host slots used

`transient_model_error` (`ratelimit`) · `project_dir_name` (`carryover`) · `quota_observed` (`balance` hands observations to the
host after a real probe; the caller swallows all exceptions) · `tiertable` (`balance` probe model) · slots used indirectly via
`token` / `apileg` / `agyleg` are listed in those areas' manuals.

## 5. Tests

`tests/test_rate_limit_parse.py` · `tests/test_account_probe.py` · `tests/test_account_quota_probe.py` ·
`tests/test_account_balance.py` · `tests/test_account_failover.py` · `tests/test_account_failover_status.py` ·
`tests/test_account_carryover.py` · `tests/test_account_cloudflare.py` · `tests/test_claude_pool.py` -- all test only the pool
itself (pure criteria + temp dirs + fake probes); the other half -- how the dev-harness watcher / pods integrate the pool
(design §10.2) -- stays in dev-harness.
