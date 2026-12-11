# Picking must first know where a session lives: an agy session handed to a real claude account = No conversation found; handed to a paid key = cannot be carried over, the whole chain stalls
Also-in: legs

## Symptom
- 2026-12-08 on rusty, pods p1 / p4: the session was an agy session
  (`~/.gemini/antigravity-cli/conversations/<id>.db`). The pool first gave out the paid `claude-api:claude`; the
  caller failed to carry the transcript over ("transcript for this session not found in the old account"), re-picked
  only on the original account, got the same key back -> `Wait(until=None)` "no account in the whole chain, and no
  idea until when".
- After the subscription account `claude_all` recovered, the pool handed that out too -> `claude --resume <agy session>`
  gave `No conversation found with session ID` on every tick, using up the self-heal budget.
- Meanwhile the agy tier answered "`--resume <id>` is a claude session and cannot be resumed on agy" -- even though it
  was an agy session.

## Root cause
- `claudepool._agy_choice` hard-coded `conv_of` to empty when translating the command line and never consulted the
  agy session registry (`agyleg.conv_lookup`), so agy sessions were rejected as claude sessions.
- `claudepool.pick` did not look at where the `--resume` session lives and offered subscription / paid tiers anyway;
  whether the session could be resumed was left to the caller's carry-over, and cross-family (agy <-> claude)
  carry-over is impossible.

## Rule
- The pool identifies the session itself (`claudepool.session_of`: present in the registry = agy session; transcript
  present under exactly one subscription account's directory = a claude session on that account), and does not rely
  on the caller's notion of the "current account" (the account / config directory in the pod state may be long out of
  date).
- agy session: offer only the agy tier; subscription / paid tiers are not candidates, and the reason says that only
  "drop `--resume` and start a new session" gets a Claude account. claude session: stay on the original account if it
  has quota.
- The agy tier's translation always uses the registry as `conv_of` (same as `agyleg.route` / the shim).

## Locks
- Lock: tests/test_claude_pool.py::test_agy_session_resumes_only_on_the_agy_tier
- Lock: tests/test_pick_for.py::test_agy_session_on_pod_resumes_on_agy_opus_and_waits_with_a_time_not_paid
- Lock: tests/test_claude_pool.py::test_claude_session_stays_on_the_account_that_holds_its_transcript

## Source
- 2026-12-08, rusty pod-watcher logs (15:25 / 16:29 segments) + p1 `resume-working-*.log`; verified that an agy session
  can be resumed with a different model (a session started on sonnet continued with opus-5-5-high via
  `--conversation`). Design doc `docs/design/pick.md` §10.
