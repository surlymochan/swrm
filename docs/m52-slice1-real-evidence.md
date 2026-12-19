# M52 slice 1 real evidence: expired-snapshot fail-closed (#366/#367)

Date: 2026-12-19 (Asia/Singapore). Chain under test, all real local
runs: `bin/guardian_host_sample.py sample` (M49 live host sample) ->
`bin/guardian_observe.py observe` -> `bin/guardian_admission.py decide`
for subject `resource:local-host`. No hostname, address, private path,
or credential is recorded here; scratch files lived outside the repo.

Declared operator settings for this run (sample values themselves are
unmodified real readings):

- Observe thresholds `--warn-pct 92 --crit-pct 98`: this host's real
  memory reading (86.9-90.9% across the run) sits above the default
  85% warning line, so the operator warning line was raised to make
  the baseline subject genuinely `ok` rather than hysteresis-held.
- Admission policy `{"max_snapshot_age_seconds": 30,
  "good_threshold": 2, "cooldown_seconds": 5}`: a 30s freshness limit
  (default is 300s, matching observe's `stale_after_seconds`) so the
  clock-advance stage fits inside real time. Decision times were
  advanced with the existing `--now` replay flag; recovery snapshots
  were re-sampled in real time ~20s later so they are genuinely fresh
  relative to the decision clock.

## 1. Fresh snapshot allows

First sample: cpu 72.45%, mem 90.93%, disk 55.96%, load 39.32%,
swap 32.61%. Observe: subject `resource:local-host` state `ok`.
Decide at `generated_at + 5s`: exit 0, `decision: "allow"`,
`snapshot_freshness: "fresh"`, `snapshot_age_seconds: 5.0`,
`max_snapshot_age_seconds: 30`, `effective_state: "ok"`,
`snapshot_state: "ok"`, transitions in window 0.

## 2. Same snapshot past the age limit pauses; repeats are bounded

Decide the identical snapshot at `generated_at + 35s`: exit 3,
`decision: "pause_new"`, `snapshot_freshness: "stale"`,
`snapshot_age_seconds: 35.0`, `effective_state: "stale"` while
`snapshot_state`/`underlying_state` stay `"ok"` for audit, reason
`snapshot_stale: age 35s exceeds max_snapshot_age_seconds 30; ...`
plus the fail-closed pause reason. The cached fresh `allow` from
stage 1 was not replayed. `consecutive_bad: 1`, transitions 1,
cooldown set.

Repeating decide on the same expired snapshot at `generated_at + 38s`
returned the same pause with `consecutive_bad` still 1 and
transitions still 1: no transition/counter storm.

## 3. Fresh snapshots recover via good_threshold + cooldown

After a real ~20s wait, a second sample/observe produced a new
snapshot (`generated_at` +20.4s vs the first). Decide at
`first_generated_at + 41s` (age 20.6s, fresh, state `ok`): still
`pause_new`, reason `recovering: 1/2 good snapshots; still paused`.

A third sample/observe (cpu 6.0%, mem 86.91%, disk 55.98%,
load 59.18%, swap 37.43%; subject `ok`) decided at
`first_generated_at + 43s` (age 22.1s, fresh): exit 0,
`decision: "allow"`, reason `recovered: 2 good snapshots, cooldown
elapsed`, transitions in window 2.

## Independent readback

The persisted admission state file was re-read after the run: subject
`resource:local-host` decision `allow`, exactly 2 recorded
transitions (fresh->expired pause, recovery allow) across all five
decide calls, matching the per-call outputs above. Only new-assignment
admission was gated; nothing in-flight was touched, and no manual
drain existed or was cleared.
