# M94 slice 2 — real corrupt history-ledger evidence

Guardian stage 53 (epic #578, slice 2 #581). Run against merged
main `a03ba54` (slice 1 PR #580) via `docs/m94-slice2-driver.py`.
Every case is a real separate CLI process
(`bin/guardian_cycle.py --history-summary`, or `--loop
--history-max-entries` for the compaction rewrite path) over a
`history.jsonl` written to disk; stdout is parsed with a strict
JSON parser (NaN/Infinity tokens rejected) in the driver.
Refused cases also assert the ledger is byte-identical after the
run and no traceback is printed. Result: **23/23 PASS**.

| # | Case | Observed |
|---|------|----------|
| 1 | duplicate keys drop failed status | exit 2, untouched (was: failed dropped, exit 0) |
| 2 | `NaN` started_at/duration | exit 2, untouched (was: invalid JSON emitted) |
| 3 | `Infinity` duration | exit 2, untouched (was: accepted) |
| 4 | string duration/consecutive | exit 2, untouched (was: traceback exit 1) |
| 5 | list failed_stage | exit 2, untouched (was: traceback exit 1) |
| 6 | unknown kind mystery entry | exit 2, untouched (was: silently counted) |
| 7 | unknown schema | exit 2, untouched (was: accepted) |
| 8 | corrupt checkpoint cycles=999 | exit 2, untouched (was: fabricated cycles) |
| 9 | checkpoint pruned_entries string | exit 2, untouched (was: silently zeroed) |
| 10 | checkpoint summary unknown key | exit 2, untouched (was: dropped on rewrite) |
| 11 | negative timestamps/duration | exit 2, untouched (was: accepted) |
| 12 | bool timestamps/duration | exit 2, untouched (was: emitted as `true`) |
| 13 | bogus cycle status | exit 2, untouched (was: counted failed) |
| 14 | ok cycle with consecutive_failures | exit 2, untouched (was: accepted) |
| 15 | bogus decision_counts key | exit 2, untouched (was: ignored) |
| 16 | audit findings not 0/1 | exit 2, untouched (was: summed verbatim) |
| 17 | stop totals inconsistent | exit 2, untouched (was: accepted) |
| 18 | loop compaction on corrupt stock | exit 2, untouched, no cycle ran (was: ledger rewritten, payload destroyed) |
| 19 | valid summary control | exit 0, cycles=2 (preserved) |
| 20 | valid failed-cycle summary | exit 0, failures_by_stage sample=1 (preserved) |
| 21 | torn tail still recovers | exit 0, torn_tail_dropped=1 (preserved, M80) |
| 22 | extra entry field | exit 0, preserved (forward compatibility) |
| 23 | valid loop compaction control | exit 0, cycles=7, physical lines=3 (preserved, M72) |

Probe background: on pre-fix main `2e4d644`, a real-CLI probe
showed the fail-open summaries, tracebacks and compaction
rewrite above; the same cases are clean after slice 1.
Regression suite:
`tests/test_guardian_cycle_history_corruption.py`.
