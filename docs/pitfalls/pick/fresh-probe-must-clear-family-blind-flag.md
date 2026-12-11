# When pick_for's fresh probe reads the quota, the Choice.blind the family picker returned must be voided too, or the ticket is mislabeled as a "blind give"
Also-in: failover

## Symptom
- A subscription account cannot be probed at the `claudepool.pick` step (probe failed) -> it returns
  `Choice.blind=True`; `pool.pick_for` probes once more per D1 (`pool._fresh_probe`), reads the quota, judges it
  sufficient, yet the resulting `Ticket` is still `blind=True` with why "try this undecidable one first".
- Consequence: callers / the board treat an account already judged sufficient as a blind give; the in-flight ticket
  records `blind=True`, and later checks under the lock let it through under the lenient "undecidable, try it anyway"
  rule (`pool._give::check`).

## Root cause
`pool._give` ORed the family's own blind flag `Choice.blind` with `pick_for`'s `blind` argument; before D1 both came
from the same source ("could not probe"), but once the fresh probe was added, the family's flag became stale -- it
only reflects the probe at picking time and does not know a later probe succeeded.

## Rule
- `pool._give` takes `probed`: after a fresh probe (`probed=True`) it no longer honors `Choice.blind`; the genuinely
  undecidable path (the account given after the whole order was exhausted) passes `blind=True` explicitly.
- For any flag "first judged by the family, then re-judged by the pool" (blind / promoted / evidence strength), the
  pool's re-judgment wins; do not OR the family's stale flag in as-is.

## Locks
- Lock: tests/test_pick_for.py::test_unreadable_quota_is_probed_once_more_before_going_blind

## Source
- 2026-12-05, hit by a test while writing the D1 fresh probe: the fresh probe read 5h at 20% and judged it sufficient,
  but the ticket was still `blind=True`. Design doc `docs/design/pick-calibration.md` §3.
