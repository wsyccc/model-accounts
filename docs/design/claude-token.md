# Claude setup-token (area `claude`) -- which credential automation uses to start claude, where it is stored, how each machine pulls it, how it is health-checked daily

> This area's spec (the `claude` area in `devtools/lib/kb.py::AREAS`; read it in full before changing `src/model_accounts/token*.py`).
> The code was moved verbatim from dev-harness `lib/agentkit/` on 2026-11-30 (move step 1, `docs/design/accounts.md` §2);
> the original decisions, incident history and measurements live in the **dev-harness repo** `docs/design/claude-auth-token.md` (the "spec" referenced in code headers is that one).

## 1. Principles (decided 2026-10-05; do not change the rules)

- Interactive login (mac keychain / Linux `.credentials.json`) is **only for the owner's own chats**;
- **All unattended automation** on any machine uses only the setup-token = `<config_dir>/.oauth-token` in that account's config dir (`token.TOKEN_FILE`);
- missing / invalid token = **fail loudly**: state the machine + account + a pasteable fix; never silently fall back to the login state;
- the single source of truth for credentials = NAS PG (the `harness_secret` table); machines only pull, never write; the token itself is never printed, a token is identified by `token.fingerprint`.

## 2. Modules

| Module | Responsibility | Predicate / entry |
|---|---|---|
| `token` | can this account run automation right now; when a token is required and unavailable, raise `TokenMissing` (with machine / account / reason / fix); accounts that have a token (order preserved) | `token.py::check` `require` `ready_accounts` `fingerprint` `alert_missing` `fallback_on` |
| `tokenstore` | central storage of setup-tokens in NAS PG (read / write / table-creation SQL) | `tokenstore.py`; DB access via host slots `pgcli` / `sqltext` |
| `tokensync` | each machine **pulls** from the NAS into local `~/.<account>/.oauth-token` (0600, atomic write, with provenance fingerprint) | `tokensync.py` |
| `tokenhealth` | daily health check: actually starts `claude -p` once to see whether the token still works | `tokenhealth.py` (the probe sentence `PROBE_PROMPT` exists once; `balance` / `quotahdr` reference it) |
| `creds` | the pool's credential layer (replaces Gideon's `agents/creds.py`, §6): read-only from the two NAS tables -> local 0600 copy | `creds.py::Creds` `parse_rows` |
| `tokencli` | implementation of `bin/account-token <verb>` (status / pull / push / put / mint / check / store-init ...; the `codex` subgroup forwards to `codexcli`) | `tokencli.py::main` (dev-harness's `bin/account-token` forwards to it) |

## 3. Locations and switches

- Local token: `<config_dir>/.oauth-token`; the single source of truth for account -> config dir is `balance.config_dir` (`docs/design/failover.md`).
- Auth-alert dedup ledger: `state/claude-auth-alerts.json` under the host root (env `HARNESS_CLAUDE_AUTH_ALERT_STATE` relocates it; the probe sandbox rewrites it via slot `ledger_path`).
- Fallback valve `HARNESS_CLAUDE_LOGIN_FALLBACK=on` (process env first, host-root `.env` as fallback): inject the token if present, otherwise use the login state --
  only for rollback during rollout; every time it is taken a line is left on stderr. Note: design §12 item 5 decided to **remove this old path in a separate step** (together with `probe.py`'s `/usage` reading),
  not mixed into the move.
- Store switch / DB identity: `HARNESS_CLAUDE_TOKEN_STORE`, `HARNESS_TOKEN_PG_USER` (header of `tokenstore.py`).
- Health-check probe model: env `ACCOUNT_PROBE_MODEL`; a tier spec is resolved into a concrete model via host slot `tiertable`.

## 4. Host slots used

`pgcli` `sqltext` (NAS) · `notifier` (alert outlet) · `reauth_link` (phone re-authorization URL in alerts, via `authalert`) ·
`ledger_path` (probe sandbox) · `machine_name` (which machine an alert names) · `tiertable` (health-check model) · `unreachable_is_failure`
(a MacBook taken out of the house failing to reach the NAS does not count as a failure). Contracts in `host.SLOTS`.

## 5. Tests

- `tests/test_creds.py` -- credential layer: rows with mismatched fingerprints are dropped, codex rows never carry refresh_token, copy is 0600 with TTL, NAS unreachable uses the copy and states why.
- `tests/test_token_check_bark.py` -- health check judges invalid -> Bark sent via the host's notifier (fake outlet).
- `test_claude_token_store_pg` listed in design §10 (runs against a throwaway PG) **stays in dev-harness** at this step: it needs dev-harness's `pgdocker` fixture,
  and this repo has no PG test infrastructure yet (to be built together with the step-2 ledger tests).

## 6. Credential layer `creds` (v0.5.0; the `agents/creds.py` row of dev-harness design `model-accounts.md` §6.1)

- **Read-only** from the single NAS source of truth: `harness_secret.claude_tokens` (`tokenstore.fetch(with_token=True)`) + the **client columns** of `harness_secret.codex_auth`
  (`codexstore.fetch_client`; never fetches refresh_token -- without it, we cannot possibly burn the refresh machine's copy). Login / mint / refresh are not this layer's job;
  it never writes the source of truth and never creates a parallel one. DB access via `tokenstore.cli_for` (host slots `pgcli` / `sqltext`, `harness_token` identity).
- Every row first passes a shape and fingerprint check (`fingerprint` column != fingerprint computed from the token = the row is corrupt; drop it).
- Local copy: `state/model-accounts-creds.json` under the host root (env `creds.PATH_ENV` relocates it; 0600, atomic write), refetched after `creds.CACHE_TTL_S` seconds;
  NAS unreachable -> use the existing copy and record the (redacted) reason in `Creds.note`; no copy -> empty (no guessing). `Creds.get` never raises.
- Versus dev-harness machines running `bin/account-token pull` into `~/.<account>/.oauth-token` (`tokensync`): two ways to read, one source of truth: the picker
  `claudepool.pick(token_source="files")` uses that one, `token_source="store"` uses this layer (Gideon uses it).
- Identity is recognized by token: `claudepool.account_of_token(token, tokens)` (constant-time comparison; never prints the token).
