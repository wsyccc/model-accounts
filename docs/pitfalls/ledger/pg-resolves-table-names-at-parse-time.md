# PG resolves table names at parse time: `CASE WHEN to_regclass(…) IS NULL THEN … ELSE (SELECT … FROM that_table)` errors out when the table is missing

## Symptom
- Trying to ask "is the ledger set up, and at which version" in one statement:
  `SELECT CASE WHEN to_regclass('model_accounts.schema_version') IS NULL THEN NULL
  ELSE (SELECT max(version) FROM model_accounts.schema_version) END` -- when the table does not exist this does not
  return NULL but `ERROR: relation "model_accounts.schema_version" does not exist`.
- Consequence: before the owner has run admin.sql, flush treats "ledger not set up" as an ordinary SQL error and
  reports an obscure error on every tick instead of honestly returning `not_initialized`
  (an earlier flush would also fall into "find the bad record one by one" and move all good records into rejected;
  now only SQLSTATE 22 / 23 counts as a bad record, `ledgerdb._bad_record`).

## Root cause
PostgreSQL resolves every table name in a statement to an object during parse / analysis; CASE short-circuiting only
happens at execution time and cannot save a parse-time "table does not exist".

## Rule
- Split "does the table exist" and "read the table" into two queries: first `to_regclass(…) IS NOT NULL`, and only then
  read it (`src/model_accounts/ledgerdb.py::schema_version`).
- flush checks whether the ledger is set up before sending any record (`NOT_INITIALIZED` in `ledgerdb.flush`): if not,
  nothing is touched; records are never discarded as bad.

## Locks
(The two real-PG tests only run with `MODEL_ACCOUNTS_PG_TESTS=1`, `docs/design/ledger.md` §8; day to day the fake-DB
lock below guards "not set up -> touch nothing".)
- Lock: tests/test_ledger_pg.py::test_flush_end_to_end_and_not_initialized_keeps_everything
- Lock: tests/test_ledger_pg.py::test_flush_rejects_only_data_errors_on_a_real_database
- Lock: tests/test_ledger_outbox.py::test_flush_keeps_everything_when_the_ledger_is_missing_or_unreachable

## Source
- 2026-11-30, pool step 2: `schema_version` was rewritten as two queries following PG's parse rules; verified on real
  PG 17 that "drop the schema, then flush -> returns not_initialized, records left intact".
