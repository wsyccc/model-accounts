# A `reset_time` of `1970-01-01T00:00:00Z` in agy `/usage` = that window has not opened, not "already reset in 1970"

## Symptom
- 2026-12-01, measured on friday with `agy -p /usage --output-format json`: the 5-hour cell of the "Claude and GPT
  models" group was `{"remaining_fraction": 1, "reset_time": "1970-01-01T00:00:00Z"}`, while the weekly cell of the
  same group had a normal future time.
- Taken literally as a reset time and stored in the ledger, the board applies "past the reset time -> clear the
  percentage, show reset at HH:MM" and displays it as "reset in 1970, no newer reading", hiding the real reading of
  100% remaining. (The window gate only covers Claude and does not read agy readings.)

## Root cause
The agy server returns epoch 0 (not null) for a window whose timer has not started; it means the same as Claude's
quota headers "not reporting this window", just spelled differently.

## Rule
- When parsing agy output, a reset time that is not a plausible positive epoch (<= one day) is treated as "no reset
  time": `src/model_accounts/collect.py::parse_agy_usage`.
- The reading is still recorded (the remaining fraction is real) with `resets_at` empty; the board skips the "past the
  reset" step for cells without a reset time.

## Locks
- Lock: tests/test_collect.py::test_parse_agy_usage_matches_the_real_shape

## Source
- Pool step 3, 2026-12-01, output measured on friday (`agy` 1.5.20).
