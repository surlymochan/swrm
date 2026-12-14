# M43 slice 2: real-snapshot admission evidence (epic #321, slice #323)

Run on 2026-12-14 over the real M42 snapshot
(`docs/m42-slice2-snapshot.json`, `overall: degraded`, counts
degraded/ok/stale/unknown 1 each; subject ids are labels, no private
hostnames, paths or credentials). Decisions via
`bin/guardian_admission.py decide` with the default policy
(`bad_threshold` 2, `good_threshold` 2, cooldown 300s, budget 6
transitions/3600s). The second decision per subject replays the same
recorded states as the next consecutive snapshot (+60s), which is
what hysteresis requires before a soft-state pause takes effect.

## Real-snapshot decisions

| subject | snapshot state | 1st decision | 2nd consecutive | reasons (2nd) |
| --- | --- | --- | --- | --- |
| `resource:host-a` | degraded (mem_pct 92.1%) | allow (1/2, below threshold) | `pause_new` | "mem_pct at 92% (warning)"; "state degraded for 2 consecutive snapshots (threshold 2)" |
| `reachability:host-a` | ok | allow | allow | — |
| `lane:ledger-lane` | stale (age 43,215s, window 300s) | allow (1/2) | `pause_new` | "observation 43215s old (freshness window 300s)"; "state stale for 2 consecutive snapshots (threshold 2)" |
| `provider:provider-a` | unknown (quota unsupported) | allow (1/2) | `pause_new` | "quota unsupported by provider; availability unknown"; "state unknown for 2 consecutive snapshots (threshold 2)" |

Unknown and stale health paused new assignments; neither was treated
as free capacity. Re-deciding the same snapshot returned the stored
decision with counters unchanged (idempotent).

## Drain drill (real subject label `lane:ledger-lane`)

1. `guardian_observe.py drain --subject lane:ledger-lane` persisted
   the drain; re-observing the real inputs reported the lane
   `drained` (underlying `stale`, reason "manual drain in effect").
2. Admission decided `pause_new` immediately ("state drained pauses
   new assignments immediately", exit 3).
3. Re-running `observe` and deciding again did **not** clear the
   drain — the drain set still contained `lane:ledger-lane`.
4. Explicit `drain --clear` emptied the drain set; the lane returned
   to its underlying `stale` state and admission still paused it
   under the stale hysteresis rule — clearing a drain never
   fabricates health.

## Flap / cooldown / budget (recorded snapshot sequence)

Alternating degraded/ok snapshots for `resource:host-a` with
`bad_threshold`/`good_threshold` 1 and a budget of 2
transitions/3600s: pause → allow → then further toggles were held
("action budget exhausted (2 transitions/3600s); holding allow")
instead of flapping. With cooldown 300s: degraded paused, an ok
snapshot 60s later stayed paused ("cooldown until …; still
paused"), and recovery to allow happened only after the cooldown
elapsed with consecutive good snapshots.

## Tests

`python3 -m unittest tests.test_guardian_admission
tests.test_guardian_observe` — 25 tests, OK (local, 2026-12-14).
