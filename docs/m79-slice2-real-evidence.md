# M79 slice 2 — real crash-leftover lock evidence

Guardian stage 38 (epic #502, slice 2 #504). Run against merged
main `ca9672c` (slice 1 PR #505). Holder and contender are real
separate processes; the contender is the real
`bin/guardian_cycle.py --once` CLI. The write-failure holder is a
real child process with `RLIMIT_FSIZE=0` (SIGXFSZ ignored), so its
payload write genuinely fails mid-acquire. The long-run holder
acquires with `started_at` aged 93600s (past the 25h stale bound),
renews fresh, then renews again with a clock stepped back 26h.

Pre-M79, on `c22a011`: an empty or partial-JSON lock (the on-disk
state after a holder dies or fails its write inside the old
create-then-write acquire window) refused every contender at mtime
ages 0s, 3600s and 86400s, reclaiming only past 90000s; an ENOSPC
acquire leaked a 0-byte lock and the immediate retry refused; a
valid-JSON lock with a live pid and no finite stamps was refused
at mtime age 10 days (immortal); and a clock step-back renew moved
a long-run holder's heartbeat back past the bound so a contender
stole the live holder's lock.

Driver result: **10/10 PASS**.

| Check | Result |
| --- | --- |
| aged empty crash-leftover reclaimed by CLI | PASS, exit=0, report ok, lock released |
| aged partial crash-leftover reclaimed by CLI | PASS, exit=0, report ok, lock released |
| fresh corrupt lock refused untouched | PASS, exit=4, bytes unchanged |
| write-failure acquire leaves no lock/temp | PASS, child OSError 27, no lock, no temp |
| retry after write failure succeeds | PASS, exit=0 |
| step-back renew keeps heartbeat fresh | PASS, heartbeat_age=60s, started_age=93600s |
| real CLI contender refused vs live long-run holder | PASS, exit=4, token unchanged, holder alive |
| after SIGKILL contender reclaims | PASS, exit=0 |
| no-stamp aged lock reclaimed despite live pid | PASS, exit=0 |
| no-stamp fresh lock refused untouched | PASS, exit=4, bytes unchanged |

Semantics preserved: a fresh unparsable lock is still never stolen
(half-write protection), a live renewing holder is never
age-reclaimed, dead-pid reclaim is unchanged, and no-stamp locks
are bounded by mtime instead of holding forever. Acquire publishes
atomically (temp payload + hardlink), so a new holder never leaves
a corrupt lock behind; aged corrupt leftovers reclaim after the
60s grace instead of blocking restarts for 25h.
