# The ledger's "who is unusable until when" must not be merged in place in one row: when the clear arrives late you cannot tell which limit preceded it, so the result depends on each machine's flush order

## Symptom
- dev-harness design `docs/design/model-accounts.md` §3.2 ② said "one row per account and scope; overwrite only with a
  later until-time; a clear only counts positive evidence newer than this row". Implemented literally as a single row
  merged in place (ON CONFLICT DO UPDATE), a hand-worked set of four observations (2026-11-30, before step 2 started):
  `limit@T0 until+3600`, `clear@T0+10`, `limit@T0+5 until+7200`, `limit@T0+20 until+1800`.
  Delivered in observation order the end state is "until +1800" (correct: the clear at +10 wipes everything before it,
  +20 opens a new span); delivered in reverse it is "until +7200" (wrong).
- Out-of-order flushes across machines are the norm: the MacBook may be away for hours before it reaches the NAS,
  and scheduled jobs run independently.

## Root cause
In reverse order the +5 observation merges with +20 into one row first (until = the later one = +7200, "last seen"
pushed to +20); when the clear (+10) arrives, the row's "last seen" is already newer, so the clear cannot touch it.
Only the +5 part should have been cleared, but one row can no longer tell which part came before the clear. Merging
in place lost the "when was each observation seen" information.

## Rule
- limit / clear observations are **append-only** in `limit_obs` (unique uid, replays are not re-recorded); the
  `limit_state` row is recomputed each time from **all** observations for that key
  (`src/model_accounts/ledgerdb.py::recompute_sql`, the code is authoritative): everything before the latest clear is
  void -> only the latest credential fingerprint and fingerprint-less rows count -> the latest until-time wins.
  The result is a function of the observation set only, independent of arrival order.
- "Append + recompute" for one key first takes a transaction-level advisory lock in the same transaction
  (`ledgerdb.lock_sql`); within a batch the locks are taken sorted by (account, scope) (`ledgerdb._lock_order`, so
  two machines cannot deadlock each other).
- Any future ledger table that several machines write and that needs merging (credit, collector ...) must answer the
  same question first: does out-of-order arrival change the result? If yes -> the same "append observations +
  recompute".

## Locks
(The two real-PG tests only run with `MODEL_ACCOUNTS_PG_TESTS=1`; proof that they have teeth is the mutation probe
`devtools/mutation-specs/ledger_pg.json`, which must run where PG is available, `docs/design/ledger.md` §8.)
- Lock: tests/test_ledger_pg.py::test_result_does_not_depend_on_arrival_order
- Lock: tests/test_ledger_pg.py::test_clear_only_beats_older_observations
- Lock: tests/test_ledger_outbox.py::test_advisory_locks_are_taken_in_key_order

## Source
- 2026-11-30, pool step 2: switched to an observation log after the hand-worked counterexample; on real PG
  (pgvector/pg17, same image as the dev-harness test lane) all four arrival orders gave the same result; mutation
  probe `devtools/mutation-specs/ledger_pg.json` (removing "void before the latest clear" -> red). Design doc
  `docs/design/ledger.md` §5.
