# M72 slice 2 real evidence: bounded history retention (#469)

Epic #467, slice 1 #468 (PR #470, merge `a7ff7e7`, CI run
51877263712 all 10 jobs green). This evidence was produced by a
driver that only invokes the real CLI
(`bin/guardian_cycle.py`) as subprocesses against the merged
main tree and independently re-reads the raw `history.jsonl`
files; expectations are hand-computed in the driver, not taken
from the implementation's summary code.

## Scenario

- Seed a supervised history ledger with 30 cycle rows carrying
  fingerprint / recovery / recovery-audit counts (two distinct
  findings fingerprints, one failed cycle) plus one
  `supervisor_stop` row. `--history-summary` before: cycles 30,
  entries 31, distinct fingerprints 2.
- Run `--loop --interval 0 --max-cycles 6
  --history-max-entries 8`: exit 0, physical ledger bounded to
  8 lines with a `history_checkpoint` first line. Summary after:
  cycles 36, entries 38, `history_pruned_entries` 31, and
  pruned + retained tail = logical entries. Fingerprint totals,
  recovery totals, audit distinct-fingerprint count, failure
  breakdown, first start time and stop count/reason all match
  the pre-compaction values plus exactly the 6 new cycles.
- Run the same loop again (checkpoint re-compaction): still
  bounded to 8 physical lines, cycles 42, entries 45 exact.
- Default control (no `--history-max-entries`): 4 cycles leave
  5 physical lines, no checkpoint, no `history_pruned_entries`
  field — pre-M72 shape unchanged.
- Corrupt stock ledger with retention on: exit 2, file bytes
  unchanged, no cycles run.
- Config errors exit 2: `--history-max-entries 1`, retention
  without `--loop`, retention with `--history-summary`.

## Result

Driver checks: **22/22 PASS** (seed summary, distinct
fingerprints, loop rc, physical bound, checkpoint position,
exact cycles/entries, pruned visibility and arithmetic,
fingerprint/recovery/audit/failure/first-start/stop
preservation, second-run bound and exactness, default shape,
corrupt fail-closed, three config errors).

## Acceptance mapping (epic #467)

1. Default unchanged — default control above + slice-1 tests.
2. Bounded — 8/8 physical lines across two supervised runs
   including an oversized stock ledger; atomic temp+fsync+
   replace rewrite (slice-1 tests assert no temp litter).
3. Exact summary — field preservation above; slice-1 unit
   tests assert full summary equality across compaction and
   repeated compaction.
4. Fail-closed / config exit 2 — corrupt stock and three
   config errors above.
5. Real evidence — this document, 22/22 driver checks.
6. Full test suite via CI (slice-1 PR run 51877263712, 10/10
   green); no subcommand signature, SKILL contract,
   `OPENSWARM_*` variable or bin path changed.
