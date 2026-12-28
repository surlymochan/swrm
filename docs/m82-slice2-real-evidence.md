# M82 slice 2 — real corrupt admission-state evidence

Guardian stage 41 (epic #517, slice 2 #519). Run against merged
main `cd259d5` (slice 1 PR #520). Every step is a real separate
CLI process (`bin/guardian_admission.py decide`); the torn state is
produced by truncating the real persisted state file to half its
bytes, the on-disk state a crash or power loss leaves behind an
undurable write.

Pre-M82, on `75d034f`: a torn admission state silently reset
hysteresis/cooldown/budget — a subject paused for `down` decided
`allow` on the next ok snapshot and the corrupt file was
overwritten with the fresh state, destroying the evidence.
Wrong-schema, non-object, empty and subjects-not-object states all
allowed the same way, and `_atomic_write_json` performed zero
fsyncs.

Driver result: **14/14 PASS**.

| Check | Result |
| --- | --- |
| missing state bootstraps, ok allows | PASS, exit=0 |
| down pauses | PASS, exit=3 |
| ok inside cooldown still paused | PASS, exit=3 |
| torn state fails closed | PASS, exit=2, corrupt error on stderr |
| torn bytes untouched | PASS, byte-identical |
| torn state still fails closed on retry | PASS, exit=2, bytes unchanged |
| wrong-schema state fails closed, preserved | PASS, exit=2 |
| non-object state fails closed, preserved | PASS, exit=2 |
| empty state fails closed, preserved | PASS, exit=2 |
| subjects-not-object state fails closed, preserved | PASS, exit=2 |
| corrupt policy exits 2, no state written | PASS, exit=2 |
| corrupt snapshot exits 2, no state written | PASS, exit=2 |
| explicit removal recovers, hysteresis restarts at 1 | PASS, exit=0, consecutive_bad=1 |
| second degraded pauses (threshold reached) | PASS, exit=3 |

Semantics preserved: only a *missing* state file bootstraps; a
present-but-corrupt state raises `AdmissionStateError`, the CLI
exits 2 (distinct from allow=0 and pause_new=3), the dispatch gate
blocks with `error_class: guardian_state_corrupt` (dry-run
included, covered by slice 1 tests), and the corrupt bytes stay
untouched for operator inspection. Recovery is explicit —
repair or remove the file — and hysteresis then restarts visibly
from 1 rather than silently. Admission/observe/inventory/
host-sample/cycle atomic JSON writes now flush + fsync the temp
file, replace, and fsync the directory, so the rename the gate
depends on is durable against power loss.
