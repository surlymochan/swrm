# M76 slice 2 real evidence: cycle lock race hardening (#489)

Epic #487, slice 1 #488 (PR #490, merge `c9c4952`, CI run
52037784574 all 10 jobs green after rerunning one cancelled
macos py3.13 leg). Measured 2026-12-27 (Asia/Singapore) on
merged main `c9c4952`, Python 3.12.3, Linux x86_64. The driver
imports the real `bin/guardian_cycle.py` from the merged tree;
multi-process checks use 8 forked contenders released by a
barrier, each holding the lock 0.4s if it wins.

## The bug on pre-M76 main (`b200237`)

Deterministic interleaving against `acquire_lock` with a stale
(dead-pid) lock present: contender A reads the holder as stale;
contender B reclaims and acquires a fresh lock in the window
before A unlinks; A then unlinks unconditionally and also
acquires. Measured: `holders_believing_they_hold: 2`,
`B_lock_deleted: True` — two cycles could run concurrently on
one state directory, and the loser's lock file was deleted by
the other. `release_lock` had the same check-token-then-unlink
window. The old docstring claim "Reclaim is race-safe" was
false: check-then-unlink is TOCTOU.

## Fix (slice 1)

Acquire/release critical sections are serialised by a
`<lock>.mutex` sidecar flock (the M64 ledger-lock pattern:
fcntl/msvcrt, bounded 30s wait, fail closed on timeout,
sidecar never unlinked, fd non-inheritable, held only for the
brief check/unlink/create section, never across a cycle; the
kernel releases it if the holder dies mid-section). The holder
is re-read inside the mutex. No CLI name, bin path,
`OPENSWARM_*` variable or phanes call surface changed; the
only new on-disk artifact is the sidecar file, as with the M64
ledger `.lock`.

## Measured results (driver, 19/19 PASS)

- Deterministic interleaving replayed: competitor attempting
  to reclaim mid-section is refused (`competitor=refused`),
  exactly one holder, on-disk token is the winner's; release
  of own lock removes it.
- Multi-process stale-lock reclaim stress, 8 contenders x 3
  trials: every trial `acquired=1 refused=7`, lock released
  clean afterwards.
- Multi-process fresh-create contention, 8 contenders x 3
  trials: every trial `acquired=1 refused=7`, lock released
  clean afterwards.
- Semantics preserved: live fresh lock refuses; dead-pid lock
  reclaimed; stale lock reclaimed even if pid alive; corrupt
  fresh lock not stolen.
- Release after the lock was reclaimed and recreated by a new
  holder does not delete the new holder's lock.

Local unit evidence: `guardian_cycle*` modules 143 tests OK
(includes 2 new M76 tests); full suite green in PR CI across
ubuntu/macos/windows x py3.9/3.11/3.13 plus secrets.
