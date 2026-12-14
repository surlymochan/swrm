# M42 slice 2: real-data evidence (epic #316, slice #319)

Run on 2026-12-14 against this machine's real data, sanitized
(subject ids are labels; no private hostnames, paths or credentials).
Observation inputs were constructed from:

- host resource metrics measured at run time from the OS
  (memory/swap/disk/load percentages);
- the real dispatch ledger (37 entries: dispatched 20, done 9,
  recovered 4, failed 3, partial 1; last entry about 12.0 hours old
  at sampling), used as the lane observation timestamp;
- the real lessons store (4 lessons present);
- provider quota: no fresh real quota reading exists, so the input
  declares `quota_supported: false` — reported as UNKNOWN, never
  fabricated as available.

## Result

`guardian_observe.py observe` over 4 subjects produced
`overall: degraded` with counts degraded 1 / ok 1 / stale 1 /
unknown 1 (`docs/m42-slice2-snapshot.json`):

- `resource:host-a` degraded — mem_pct 92.1% crossed the 85%
  warning threshold (disk 71.4%, swap 41.2%, load 14.0%);
- `reachability:host-a` ok;
- `lane:ledger-lane` stale — last ledger activity 43,216s before
  sampling (freshness window 300s), underlying state preserved;
- `provider:provider-a` unknown — quota unsupported, availability
  honestly unknown rather than assumed.

## Manual drain drill

1. `drain --subject lane:ledger-lane` persisted the drain.
2. Re-running `observe` reported the lane as `drained`
   (underlying `stale`) and did **not** clear the drain.
3. `drain --subject lane:ledger-lane --clear` emptied the drain set.
4. `show` in a fresh process read the drained snapshot back
   unchanged (restart-readable).

## Tests

`python3 -m unittest tests.test_guardian_observe` — 10 tests, OK.
