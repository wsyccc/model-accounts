# Strip env `GEMINI_API_KEY` before running `agy -p /usage` to read quota: with it set, agy uses the API-key identity and `/usage` exits 2

Also-in: legs

## Symptom
- agy 1.5.x changelog, verbatim: under a `GEMINI_API_KEY` connection `/usage`, `/quota`, `/credits` report "there is
  no account quota to show", and running them with `-p` **exits 2**, pointing to the AI Studio page. If the env still
  carries that key when the collector / picker reads agy login quota (an engine=agy pod, or a paid agy-tier child's
  env leaking back into the parent), the result is not "login quota full" but a non-zero exit -- every agy cell on the
  board becomes "collector failed", and the picker can never read it.
- 2026-12-01, measured on friday: without the key, `agy -p /usage --output-format json` gives rc 0, `num_turns 0`,
  `total_tokens 0`, and returns within 1 second.

## Root cause
When agy sees `GEMINI_API_KEY` it connects with the key (a key identity has no account quota to report), regardless of
whether a Google account is also logged in on the same machine.

## Rule
- Every path that reads agy login quota strips `GEMINI_API_KEY` from the env before starting agy:
  `src/model_accounts/collect.py::collect_agy`, `src/model_accounts/agypool.py::read_usage` (do not start `/usage` from
  a third place; reuse these two).
- The key of the paid agy tier only goes into that one child's env (`secret_env` of `agypool.pick`, handed over through
  a 0600 env file); in the login tier's env it is **set empty** (= stripped).

## Locks
- Lock: tests/test_collect.py::test_tick_writes_everything_and_flushes
- Lock: tests/test_agy_pool.py::test_read_usage_strips_the_gemini_key

## Source
- Pool step 3, 2026-12-01: agy 1.5.20 changelog + output shape of `/usage` / `/credits` measured on friday.
