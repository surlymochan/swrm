# M90 slice 2 — real timeline corruption evidence

Guardian stage 49 (epic #557, slice 2 #559). Run against merged
main `d164fc9` (slice 1 PR #560). Every step drives
`bin/guardian_timeline.py --ledger [--state] [--since]` as a real
separate CLI subprocess over ledger/state files written to disk
(rc 0 = timeline emitted, rc 2 = corrupt state/window fail-loud).

Pre-M90, on `4112220`: the timeline semantically trusted ledger
guardian records and the persisted admission state. Probe (44 cases,
3 controls correct): 41 RED — decided_at NaN/inf/negative trusted
(NaN emitted as an invalid JSON token, episode started_at=nan),
string/bool decided_at masked by entry-ts fallback, untimestamped
allow closing an episode with ended_at=None, subject int/list
str()-coerced, padded/no-colon/empty-id subjects trusted, >200-char
subjects truncated so two distinct subjects merged into one,
snapshot_state typo/list/int/missing-on-pause trusted, freshness
typo trusted, age/max_age negative or string silently
nulled/trusted, partial freshness fields accepted, batch flag
string "false" attributed to batch, bogus decision and non-dict
guardian_gate hidden as non_guardian, persisted state decision
"ALLOW"/int/list trusted verbatim as current_decision, non-dict
state/subjects and wrong schema silently ignored, --since NaN /
--until inf / since>until accepted. This timeline feeds the
guardian_cycle recovery planner, so corrupt records could misstate
pause/recovery to operator and planner alike.

Driver result: **10/10 PASS**.

| Check | Result |
| --- | --- |
| valid episode duration 600, exit 0 | PASS |
| 3 corrupt counted malformed, episode intact | PASS, corrupt_guardian_events=3, malformed_lines=3, guardian_events=2, duration=600 |
| no NaN token in output | PASS |
| overlong subjects not merged | PASS, subjects=[], corrupt=2 |
| legacy freshness nulls + bypass counted | PASS, episode stays open |
| stale freshness carried through | PASS, age=3600 |
| corrupt state decision exit 2 | PASS, "admission state decision for lane:lane-1 is 'ALLOW'" |
| valid state wins | PASS, current_decision=allow |
| --since nan exit 2 | PASS |
| bogus decision corrupt not non_guardian | PASS, corrupt=1, non_guardian=0 |

Slice 1 contract notes: two existing tests updated for the narrowed
contract (malformed freshness null-not-fatal -> counted corrupt;
bogus decision non_guardian -> malformed), rationale inline. Legacy
preserved: pre-M52 records without freshness fields, bypass/error
without decided_at/snapshot_state, entry-ts fallback, int
timestamps. No CLI name, bin path, `OPENSWARM_*` variable,
subcommand signature or SKILL contract changes (additive
`corrupt_guardian_events` counter only).
