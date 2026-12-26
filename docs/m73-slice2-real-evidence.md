# M73 slice 2 real evidence: bounded recovery-ledger retention (#474)

Epic #472, slice 1 #473 (PR #475, merge `f905fa9`, CI run
51916207970 all 10 jobs green). This evidence was produced by a
driver that only invokes the real CLIs
(`bin/guardian_recovery_exec.py`, `bin/guardian_recovery_audit.py`)
as subprocesses against the merged main tree, with a real hook
script whose invocations are counted from its own log file, and
independently re-reads the raw ledger files; expectations are
hand-computed in the driver, not taken from the implementation's
summary code.

## Scenario

- Execute 9 distinct one-action plans with
  `--ledger-max-entries 6`: every run exits 0, the hook log
  reaches exactly 9 lines, and the physical ledger never exceeds
  6 lines; the first line is a `ledger_checkpoint`.
- Audit after: clean, logical rows 27 (9 plans x marker/started/
  result), plans_consumed 9, paired_results 9, by_result
  executed 9, `pruned_rows` 22, and pruned + retained tail =
  logical rows.
- Replay the first (long-pruned) plan inside its freshness
  window: rejected "already consumed", exit 1, hook log
  unchanged. A fresh plan carrying the same action fingerprint
  inside the 900s cooldown of the pruned execution: rejected
  for cooldown, hook log unchanged.
- Append a crash-orphan `action_started` stock row plus a blank
  line, then run an empty plan with retention: physical bound
  holds, audit rows 30, orphans 1 with the orphan fingerprint
  and `still_cooling` preserved, blank_lines 1.
- Default control (no `--ledger-max-entries`): outcome has no
  `ledger_retention` field, 3 ledger rows, no checkpoint, audit
  counts have no `pruned_rows`.
- Corrupt stock ledger with retention on: exit 2, file bytes
  unchanged, hook log unchanged.
- Config errors exit 2: retention with `--dry-run`,
  `--ledger-max-entries 1`, retention without `--ledger`.
- Safety-horizon expiry: a stock ledger whose oldest consumed
  plan is 90000s old (past the 86460s horizon) compacts with
  `expired_consumed_plans` 1 in the outcome; audit still reports
  logical rows 21 and executed 7 with the expiry visible.

## Result

Driver checks: **24/24 PASS** (execution, retention summary,
hook counts, physical bound across 9 plans, checkpoint
position, audit exactness and arithmetic, replay refusal,
cooldown refusal, orphan preservation, default shape, corrupt
fail-closed, three config errors, horizon expiry).

## Acceptance mapping (epic #472)

1. Default unchanged — default control above + slice-1 tests.
2. Bounded — 6/6 physical lines across 9 real executions and
   an empty-plan compaction of an oversized stock ledger;
   atomic temp+fsync+replace rewrite under the M64 lock
   (slice-1 tests).
3. Safety exact — replay and cooldown refusals above against
   pruned rows; audit counts/orphans exact; 86460s horizon
   expiry counted, never silent; slice-1 unit tests assert
   audit/plan-check equality across compaction and repeated
   compaction.
4. Fail-closed / config exit 2 — corrupt stock and three
   config errors above.
5. Real evidence — this document, 24/24 driver checks.
6. Full test suite via CI (slice-1 PR run 51916207970, 10/10
   green); no subcommand signature, SKILL contract,
   `OPENSWARM_*` variable or bin path changed.
