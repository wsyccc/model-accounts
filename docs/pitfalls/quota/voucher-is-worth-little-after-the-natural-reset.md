# A reset voucher buys back what was used at redemption time: weekly window at the limit and a voucher expiring shortly after the natural reset -> redeem now; waiting for the last half hour mostly lets it expire for nothing

## Symptom
- 2026-12-05: all three codex accounts were at 100% weekly quota (natural reset not until 12-10), each with a voucher
  expiring 12-12. The old rules (only look within 24 hours of expiry; otherwise redeem only when "all three accounts
  are at the limit and work is waiting") redeemed none; the main session redeemed all three by hand with explicit
  authorization (outcome `reset`).
- Without redeeming: after the 12-10 reset, weekly usage starts from 0, and in the last half hour before 12-12 it is
  most likely below `voucher.MIN_WORTH_PCT` -> `let_expire`, and the voucher is wasted.

## Root cause
Redeeming one = 5-hour and weekly windows both reset to zero and restart from the moment of redemption => what you get
back is the usage at redemption time. With the weekly window at the limit, usage is already maxed, and the natural
reset would zero it anyway; a voucher expiring shortly after that reset is worth little once the reset passes. The old
rules only looked at "how long until expiry", not at "is there a natural reset before expiry".

## Rule
- The "at the limit, and the voucher expires shortly after the next natural reset" branch of
  `src/model_accounts/voucher.py::decide` (`_expires_soon_after_reset`, threshold `AFTER_RESET_SHORT_S`).
- Only counts when the **weekly window itself** is at the reserve line (`codexquota.DEFAULT_RESERVE_PCT`): if only the
  5-hour window is at the limit and the week is not full, weekly usage will still grow; do not redeem early.
- Still goes through the bounded (`bounded`) path and the full claim / verify / DM flow (`collect._vouchers`); do not
  open a separate redemption path.

## Locks
- Lock: tests/test_voucher.py::test_weekly_at_limit_and_voucher_dies_soon_after_the_natural_reset_redeems_now

## Source
- 2026-12-05. Decision: "at the limit + voucher expires shortly after the next natural reset" also counts as worth
  redeeming; send a DM after redeeming.
