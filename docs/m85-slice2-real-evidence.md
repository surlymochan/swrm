# M85 slice 2 — real corrupt-policy evidence

Guardian stage 44 (epic #532, slice 2 #534). Run against merged
main `46da2d7` (slice 1 PR #535). Every step is a real separate
process over policy/snapshot JSON files written to disk:
`bin/guardian_admission.py decide --snapshot --subject --state
--policy` (exit 0=allow, 3=pause_new, 2=policy error) and
`bin/guardian_cycle.py --once --policy`. The subject is `degraded`;
the well-formed policy (`pause_states` covering degraded,
`bad_threshold: 1`) intends an immediate pause.

Pre-M85, on `40008fe`: `merge_policy` silently filtered/defaulted
malformed policy values, widening admission vs operator intent. A
capitalised or trailing-space `pause_states` entry was dropped so
the degraded subject was allowed; a string/zero/bool
`bad_threshold` fell back to the default 2; typo'd keys were
skipped; a non-object policy silently became defaults. Repro:
15/18 RED cases allowed or silently defaulted (controls correct).

Driver result: **25/25 PASS**.

| Check | Result |
| --- | --- |
| control good policy pauses degraded | PASS, exit=3 |
| control good policy persists state | PASS |
| control ok subject allows | PASS, exit=0 |
| explicit empty pause_states allows-with-warning | PASS, exit=0 |
| capitalised pause_states `['Degraded']` | PASS, exit=2, no state written |
| trailing-space pause_states `['degraded ']` | PASS, exit=2, no state written |
| bare-string pause_states | PASS, exit=2, no state written |
| hard state `down` in pause_states | PASS, exit=2, no state written |
| string bad_threshold `'1'` | PASS, exit=2, no state written |
| zero bad_threshold | PASS, exit=2, no state written |
| typo key `bad_treshold` | PASS, exit=2, no state written |
| negative cooldown_seconds | PASS, exit=2, no state written |
| string max_clock_skew_seconds | PASS, exit=2, no state written |
| corrupt policy leaves existing state byte-identical | PASS |
| guardian_cycle corrupt `--policy` | PASS, exit=2 at startup, no cycle run |
| guardian_cycle good `--policy` | PASS, exit=0 |

Preserved semantics, covered by slice 1 tests: explicit empty
`pause_states` remains the legitimate allow-with-warning opt-out;
the M52 `max_snapshot_age_seconds` illegal-keeps-default rule and
numeric clock-skew clamp are unchanged; hard states
(`down`/`drained`) still cannot be removed by policy.
