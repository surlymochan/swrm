# M74 slice 2 real evidence: checkpoint state-horizon expiry (#479)

Epic #477, slice 1 #478 (PR #480, merge `faa9f15`, CI run
51953760958 all 10 jobs green). This evidence was produced by a
driver that only invokes the real CLIs
(`bin/guardian_recovery_exec.py`, `bin/guardian_recovery_audit.py`)
as subprocesses against the merged main tree, with a real hook
script whose invocations are counted from its own log file, and
independently re-reads the raw ledger files. Horizon H = 3600s,
policy `cooldown_s` = 900 throughout unless stated.

## Scenario and measured results

- Checkpoint bytes (A): the same seeded ledger of 300 old plans
  (900 rows, all ~200000s old) compacted to 6 physical lines.
  M73-only (`--ledger-max-entries 6`): checkpoint retains 298
  cooldown fingerprints, checkpoint row 9,674 bytes. With
  `--ledger-state-horizon-seconds 3600`: all 298 expired and
  counted (`expired_cooldown_fingerprints` 298), checkpoint row
  934 bytes, `cooldown_horizon_s` 3600 recorded. Audit after:
  clean, logical rows 900, expired count surfaced.
- Within-horizon cooldown (B): a real plan executes (hook log
  1), its rows are pruned by later compaction with the horizon
  on, and a fresh plan carrying the same action fingerprint is
  still rejected for cooldown; hook log unchanged.
- Expired fingerprint (C): an action whose only execution is
  200000s old executes again after horizon compaction — under
  the enforced `cooldown_s <= H` rule its expired entry could
  not have rejected it (900s cooldown vs 200000s age).
- Refusals (D): policy `cooldown_s` 3601 with horizon 3600
  exits 2 with the ledger byte-identical and zero hooks. After
  a horizon compaction records the horizon, a later run with
  `cooldown_s` 3601 and no horizon flag also exits 2,
  byte-identical; `cooldown_s` 900 still works.
- Detail expiry (E): seeded legacy result, crash orphan and
  unknown-result anomaly, all ~200000s old, expire under the
  horizon: `expired_orphans` 1, `expired_legacy_results` 1,
  `expired_anomalies` 1; audit surfaces the counts and the
  legacy total stays 1.
- Default control (F): no retention/horizon flags — outcome
  has no `ledger_retention` field, audit clean with no horizon
  fields, hook runs exactly once.

## Result

Driver checks: **16/16 PASS** on merged main.

## Acceptance mapping (epic #477)

1. Config validation — D above (cooldown > horizon exit 2,
   byte-identical, zero hooks) + slice-1 unit tests (illegal
   horizon values, horizon without `--ledger-max-entries`,
   dry-run combination).
2. Horizon guard — D above (recorded horizon refuses a later
   over-horizon cooldown with no flag; within-horizon works);
   dry-run guard in slice-1 tests.
3. Expiry exactness — A/B/C/E above; no-timestamp state never
   expires and consumed anti-replay (86460s) unchanged, both
   in slice-1 tests.
4. Audit — A/E above (expired counts surfaced, totals exact);
   old M73 checkpoint compatibility and malformed-field
   `malformed_checkpoint` in slice-1 tests.
5. Outcome shape — horizon fields only when the horizon is on
   (A/D outcomes vs F default control).
6. Real evidence — this document, 16/16 driver checks; full
   suite via CI (slice-1 PR run 51953760958, 10/10 green; the
   macos legs needed reruns after queue cancellations). No
   subcommand signature, SKILL contract, `OPENSWARM_*`
   variable or bin path changed.
