# "Failed to authenticate" in claude output wrapping a Cloudflare block page = a transient block, not broken credentials
Also-in: pick

## Symptom
- When the claude CLI hits a Cloudflare block page it wraps it as
  `Failed to authenticate. API Error: 403 <html>…Attention Required! | Cloudflare…`
  (or `Just a moment...` / `cf-ray` / `Sorry, you have been blocked`); the transcript likewise shows
  `isApiErrorMessage` + `error: authentication_failed`.
- Judging only by `AUTH_FAILURE_RE` (which matches "failed to authenticate") treats a good account as having broken
  credentials: hours of cooldown + an alert asking the owner to log in again, when retrying the same account a bit
  later would have worked.

## Root cause
The auth-failure marker list overlaps with the shell of the Cloudflare block page; Gideon's `dev/quota.py` had long
checked Cloudflare before auth, but the dev-harness copy did not (dev-harness design model-accounts.md §6.2: the two
sides disagreed -> merged into the pool).

## Rule
- Cloudflare block = block-page wording (`src/model_accounts/ratelimit.py::CLOUDFLARE_RE`), or `cf-ray` / `cf-chl` and
  similar (`CLOUDFLARE_WEAK_RE`) **and** a 403 (`ratelimit.is_cloudflare_block`). Response headers alone do not count
  (a real 401 response also carries cf-ray; classifying it as transient would never alert for a re-login).
- It is checked **before** the auth rules: `ratelimit.is_auth_failure` returns False on it,
  `ratelimit.is_transient_overload` returns True (without relying on host slots); the transcript reader
  `sessionstate.classify_record` classifies it as `TRANSIENT`, adding `ratelimit.CLOUDFLARE_TAG` when the detail has no
  recognizable wording.
- So the pick report (`claudepool.classify_output`) gives `transient`: retry the same account, no cooldown, no alert.

## Locks
- Lock: tests/test_account_cloudflare.py::test_cloudflare_block_page_is_transient_not_auth_failure
- Lock: tests/test_account_cloudflare.py::test_transcript_api_error_with_cloudflare_is_transient_and_tagged

## Source
- 2026-12-05; rules ported as-is from Gideon `src/gideon/dev/quota.py::CLOUDFLARE_RE` / `classify_record`
  (Gideon repo used as read-only reference); dev-harness design `docs/design/model-accounts.md` §6.2.
