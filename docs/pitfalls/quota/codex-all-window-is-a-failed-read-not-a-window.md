# codex's `all` cell is "that one whole-account read failed", not a window: once a later read succeeds it must leave the board, or 6 hours later it becomes a false alert that never goes away

## Symptom
- 2026-12-05, server `model-accounts quota board`: each of the three codex accounts had a cell
  `all — (quota unreadable: failed to fetch codex rate limits: error sending request for url (https://chatgpt.com/backend-api/wham/usage))`,
  whose latest row was 24-44 hours old, marked "primary source X1 not read for N minutes; no newer data", while the
  same accounts' 5h / 7d cells were read every 2 minutes. An alert line stayed up in HA.

## Root cause
When a codex read fails entirely (or the machine has no credentials), `ledgermirror.codex_quota` /
`collect.collect_codex` can only write one whole-account "unreadable + reason" row, with the window name recorded as
`all`. The board groups by "account x window" and the newest row per group wins -- after reads succeed, everything
written is `5h` / `7d`, so the `all` group never gets a new row and its newest row is forever that failure.

## Rule
- For the whole-account cell (`src/model_accounts/quotaboard.py::ACCOUNT_WIDE_WINDOW`) the board first asks "has a
  later read succeeded?": if any other window of the same account has a reading collected later, this cell is left
  off the board (`quotaboard.py::account_wide_superseded`, decided in `board`). If no later read has succeeded, the
  reason is shown and the staleness alert fires as usual (do not hide real failures too).
- A new kind of "whole-account" reading (another family that can only record one row when a read fails) -> use the
  same window name; do not invent another.

## Locks
- Lock: tests/test_quota_board.py::test_account_wide_error_cell_is_dropped_once_a_later_read_succeeds

## Source
- 2026-12-05, live server board (reported as "stale error cells lingering on the board").
