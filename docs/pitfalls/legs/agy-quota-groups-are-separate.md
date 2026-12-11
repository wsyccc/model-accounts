# agy quota is per group: record "exhausted" per group, or a full Gemini quota also blocks the Opus that agy hosts
Also-in: pick

## Symptom
- 2026-12-08 on rusty: a pod's Gemini tier hit the weekly Gemini quota (`Individual quota reached … Resets in 96h`);
  for the next hour the agy tier of the Claude family kept answering "agy leg unavailable right now (exhausted)",
  while `agy --model claude-opus-5-5-high -p` worked in practice and the Claude group in `/usage` was at 0%.
- The pod fell through to paid keys / other accounts, the session could not be carried over -> stuck on "no account
  left in the whole chain".

## Root cause
`agyleg`'s "exhausted" used to be a single whole-leg `exhausted` (when it was written the agy leg only ran Opus); the
shim later also ran the Gemini tier, and hitting its limit was still recorded for the whole leg.
agy quota is actually grouped (`@claude_gpt` / `@gemini` in `/usage`), and the groups are independent.

## Rule
- Record "exhausted" with the group of the model that ran: `agyleg.mark_exhausted(group=agyleg.quota_group(model))`;
  availability looks only at the group about to run (`agyleg.usable(group=…)`); a successful run clears only that
  group (`agyleg.clear_exhausted(group=…)`). The group table lives only in `agyleg.QUOTA_GROUPS`.
- For any "this account is exhausted" flag, first ask "is this account's quota split into several buckets?" If so,
  record per bucket; do not let one full bucket block another.

## Locks
- Lock: tests/test_claude_pool.py::test_gemini_group_exhausted_does_not_block_agy_hosted_opus
- Lock: tests/test_claude_agy_leg.py::test_shim_falls_back_to_claude_when_agy_quota_is_exhausted

## Source
- 2026-12-08, on-site state in rusty's `state/claude-agy-leg.json`: `exhausted.why` = the verbatim Gemini weekly-quota
  message, `until` one hour later; at the same moment `agypool.read_usage` read `7d@gemini` 99.86% /
  `5h@claude_gpt` 2.16%. Design doc `docs/design/legs.md` §4.
