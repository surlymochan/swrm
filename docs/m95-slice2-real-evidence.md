# M95 slice 2 — real corrupt cycle-lock evidence

Guardian stage 54 (epic #583, slice 2 #585). Run against merged
main `b99110f` (slice 1 PR #586) via `docs/m95-slice2-driver.py`.
Every contender case is a real separate CLI process
(`bin/guardian_cycle.py --once --now`) over a `cycle.lock` written
to disk with its mtime pinned; fresh corrupt locks must exit 4
with no traceback and the lock byte-identical, corrupt locks aged
past the 60s grace must be reclaimed with the cycle completing
(report written, lock released). Holder-side renew/release cases
run as separate processes importing the module, since the CLI
cannot renew or release another holder's lock. Result:
**27/27 PASS**.

| # | Case | Observed |
|---|------|----------|
| 1 | duplicate pid keys fresh | exit 4, untouched (was: last-wins, fresh live lock stolen, exit 0) |
| 2 | duplicate token keys fresh | exit 4, untouched (was: second identity accepted) |
| 3 | pid string fresh | exit 4, untouched (was: read as dead, stolen) |
| 4 | pid float fresh | exit 4, untouched (was: stolen) |
| 5 | pid missing fresh | exit 4, untouched (was: stolen) |
| 6 | pid bool fresh | exit 4, untouched (was: stolen) |
| 7 | pid zero fresh | exit 4, untouched (was: stolen) |
| 8 | pid `10**30` fresh | exit 4, untouched, no traceback (was: OverflowError exit 1) |
| 9 | `started_at` `10**400` fresh | exit 4, untouched, no traceback (was: OverflowError exit 1) |
| 10 | heartbeat `soon`, stale start, fresh mtime | exit 4, untouched (was: reclaimed) |
| 11 | heartbeat `NaN`, stale start, fresh mtime | exit 4, untouched (was: reclaimed) |
| 12 | negative stamps fresh | exit 4, untouched (was: reclaimed) |
| 13 | heartbeat before started fresh | exit 4, untouched (was: held on future stamp) |
| 14 | token empty fresh | exit 4, untouched |
| 15 | token missing fresh | exit 4, untouched |
| 16 | duplicate pid aged past grace | exit 0, reclaimed, cycle ran |
| 17 | token missing aged past grace | exit 0, reclaimed (was: blocked 25h) |
| 18 | pid string aged past grace | exit 0, reclaimed, cycle ran |
| 19 | valid live fresh control | exit 4, untouched (preserved) |
| 20 | valid dead pid control | exit 0, reclaimed (preserved) |
| 21 | pre-M78 no-heartbeat fresh control | exit 4, untouched (preserved) |
| 22 | stale stamps, live pid control | exit 0, reclaimed (preserved) |
| 23 | extra keys fresh control | exit 4, untouched (preserved) |
| 24 | duplicate token release | deletes nothing, untouched (was: deleted) |
| 25 | renew pid mismatch | fails closed, untouched (was: preserved dead pid) |
| 26 | duplicate token renew | fails closed, untouched (was: renewed as second identity) |
| 27 | renew valid lock, extra keys | heartbeat freshened, extra keys preserved |

Probe background: on pre-fix main `e287221`, a real-CLI probe
showed the steals, tracebacks, 25h token-less block and
duplicate-token delete/renew above; the same cases are clean
after slice 1. Regression suite:
`tests/test_guardian_cycle_lock_corruption.py`.
