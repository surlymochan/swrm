# M78 slice 2 — real multi-process lock heartbeat evidence

Guardian stage 37 (epic #497, slice 2 #499). Run against merged
main `35d125a` (slice 1 PR #500). Holder and contender are real
separate processes; the contender is the real
`bin/guardian_cycle.py --once` CLI. A holder cannot wait out the
25h stale bound in an evidence run, so `started_at` is aged
26h (93600s) at acquire to simulate a supervised run already
past the bound; renewal uses the real `renew_lock` API the
supervised loop calls at cycle boundaries and during waits.

Pre-M78, the same aged lock held by a live pid was stolen by a
second `acquire_lock` (reproduced on `2618565`): reclaim judged
staleness by `started_at` age alone, although waits plus cycle
time can exceed 25h within existing clamps (interval 60 x 1000
cycles = 16.65h of waits plus cycle time; interval 3600 x 25
cycles = 24h of waits plus cycle time).

Driver result: **11/11 PASS**.

| Check | Result |
| --- | --- |
| holder `started_at` aged past bound | PASS, age=93601s |
| heartbeat fresh while renewing | PASS, heartbeat_age=0.20s |
| real CLI contender refused | PASS, exit=4 |
| lock token unchanged after refusal | PASS |
| holder still alive | PASS |
| after SIGKILL contender reclaims | PASS, exit=0 |
| lock released after contender cycle | PASS |
| contender cycle report ok | PASS |
| hung holder (stale heartbeat, pid alive) reclaimed | PASS, exit=0, hung holder still alive |
| pre-M78 fresh lock (no `heartbeat_at`) refused | PASS, exit=4 |
| pre-M78 lock untouched | PASS |

Semantics preserved: dead pid reclaims, hung holder with a
stale heartbeat reclaims (pid-reuse protection), and a pre-M78
lock file without `heartbeat_at` behaves exactly as before. A
live renewing holder is never age-reclaimed; losing the lock
(token mismatch) fails the holder closed instead of letting it
continue as a second writer.
