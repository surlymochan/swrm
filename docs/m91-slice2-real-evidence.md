# M91 slice 2 — real corrupt-ledger audit evidence

Guardian stage 50 (epic #563, slice 2 #565). Run against merged
main `13e20cf` (slice 1 PR #566). Every step is a real separate
CLI process (`bin/guardian_recovery_audit.py --ledger ...`) over
ledger/plan JSON files written to disk; output is parsed with a
strict JSON parser (NaN/Infinity tokens rejected) in the driver.
Result: **15/15 PASS**.

| # | Case | Observed |
|---|------|----------|
| 1 | clean consumed+started+executed pair | exit 0, `clean: true` |
| 2 | orphan started row, `--cooldown-s 900` | exit 1, 1 orphan, `still_cooling: true` |
| 3 | list `fingerprint` on started row | exit 1, `malformed_rows: 1`, no traceback (was: unhashable crash) |
| 4 | dict `subject` pair | exit 1, not clean, `paired_results: 0` (was: false clean) |
| 5 | typo action `restart` pair | exit 1, not clean (was: false clean) |
| 6 | negative `executed_at` on all rows | exit 1, `malformed_rows: 3` (was: false clean) |
| 7 | `executed_at` = 10**400 | exit 1 finding, no traceback (was: OverflowError crash) |
| 8 | `NaN` token in ledger line | exit 1, `corrupt_lines: 1`, strict-JSON output (was: NaN echoed out) |
| 9 | duplicate JSON keys in one line | exit 1, `corrupt_lines: 1` (was: silent last-wins, false clean) |
| 10 | result row with negative ts before a started row | exit 1, `legacy_results: 0` (was: hidden as legacy) |
| 11 | valid pre-M65 legacy result | exit 0 clean, `legacy_results: 1` (preserved) |
| 12 | torn unterminated final line | exit 0 clean, `torn_tail_dropped: 1` (preserved) |
| 13 | `--plan` cross-check, matching plan fingerprint | exit 0, `plan_consumed: true` |
| 14 | plan with bogus action | exit 2 (was: false clean) |
| 15 | `--now nan` | exit 2 (was: NaN `generated_at`, false clean) |

Probe background: on pre-fix main `906046b`, 30 CLI cases gave
25 RED (crashes, false cleans, invalid-JSON output, legacy
hiding) with 3 controls and 2 already-correct findings ok; the
same probe is 0 RED after slice 1.
