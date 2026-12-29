# M84 slice 2 — real corrupt-snapshot evidence

Guardian stage 43 (epic #527, slice 2 #529). Run against merged
main `07300fb` (slice 1 PR #530). Every CLI step is a real separate
process (`bin/guardian_admission.py decide --snapshot --subject
--state`) over snapshot JSON files written to disk; the two
cache-masking steps drive `decide()` directly because they need the
persisted state threaded between two same-`generated_at` readings.

Pre-M84, on `7899100`: the snapshot admission decided from was
trusted semantically. A subject state outside the six observe
states (`"banana"`, `"Down"`, `"ok "`, `123`, `true`) was neither
hard, soft-bad nor good, so the decision held at `allow`; duplicate
ok-then-down entries resolved first-match to `allow`; a subject
listed in the snapshot `drains` whose entry still said `ok` was
allowed (drains were only consulted when the subject was absent);
malformed `drains` (bare string, non-string entry) were silently
ignored. Repro: 9/12 RED cases allowed.

Driver result: **18/18 PASS**.

| Check | Result |
| --- | --- |
| control ok allows | PASS, exit=0, decision=allow |
| control down pauses | PASS, exit=3, decision=pause_new |
| state `banana` pauses | PASS, exit=3, snapshot_state=unknown |
| state `Down` pauses | PASS, exit=3, snapshot_state=unknown |
| numeric state 123 pauses | PASS, exit=3, snapshot_state=unknown |
| duplicate ok-then-down pauses | PASS, exit=3 |
| duplicate down-then-ok pauses | PASS, exit=3 |
| other subject's duplicate does not block | PASS, exit=0, decision=allow |
| drains lists subject over ok entry | PASS, exit=3, snapshot_state=drained |
| drains bare string pauses | PASS, exit=3 |
| drains non-string entry pauses | PASS, exit=3 |
| subjects not a list pauses | PASS, exit=3 |
| absent drains field legacy allows | PASS, exit=0, decision=allow |
| drained label preserved in decision JSON | PASS, snapshot_state=drained |
| corrupt reason names malformed value | PASS, `snapshot_corrupt: ... malformed state 'banana'` |
| policy allow-with-warning unknown allows (control) | PASS, decision=allow |
| same-stamp cached allow does not mask corrupt re-reading | PASS, decision=pause_new |
| same-stamp cached allow does not mask new drain | PASS, pause_new/drained |

Semantics preserved: valid snapshots decide exactly as before
(ok/down/drained, soft-state hysteresis, cooldown, budget,
freshness, idempotency); a genuinely absent subject still reads
`unknown` under hysteresis; an absent `drains` field still means
no drains; a `down` entry that is also drained keeps its `down`
label. Corrupt semantics pause immediately — no hysteresis wait,
no policy allow-with-warning, no budget hold — with
`snapshot_state=unknown` and the corruption named in `reasons`.
No CLI name, bin path, `OPENSWARM_*` variable, subcommand
signature or SKILL contract changed.
