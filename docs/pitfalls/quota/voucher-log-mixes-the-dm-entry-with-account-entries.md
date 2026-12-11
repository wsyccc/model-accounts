# `detail.vouchers` in the `quota collect` report mixes in "the DM to the owner", which has no account: printing everything as "account action: reason" yields "voucher None notify:"

## Symptom
- 2026-12-02 on server, `~/.pm2/logs/model-accounts-quota-collect-out__2026-12-02_*.log.gz` had 3 lines of the form
  "voucher None notify:", each right after a "voucher <account> redeem: … -> redeemed" line, looking as if an empty
  DM had been sent to an account called None.
- In reality all three were the DM actually sent after a successful redemption (`ok` true, no `notify_failed`), and the
  body was the ✅ line assembled by `voucher.summary_text`, not empty.

## Root cause
`collect._vouchers` appends two kinds of entries to the same list: a decision about a given voucher of a given account
(with `account` / `why` / `result`) and this tick's DM (`{"action": "notify", "ok", "why"}`, with `why` empty on
success). The text output printed `account` / `action` / `why` the same way for both.

## Rule
- Text output always goes through `src/model_accounts/collect.py::voucher_log_line` (the DM entry prints as a
  "voucher DM to owner: sent / not sent (reason)" line); adding a new kind of entry to this list -> add a branch there
  at the same time.

## Locks
- Lock: tests/test_collect.py::test_voucher_log_lines_tell_the_dm_apart_from_the_per_account_entries

## Source
- 2026-12-05, checked against the server's pm2 logs.
