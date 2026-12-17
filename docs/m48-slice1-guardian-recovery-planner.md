# M48 slice 1: guardian recovery planner, plan-only (#347)

Stage 7 of the operations guardian (#215, epic #346). Stages 1–6
(M42–M47) observe, decide, gate every dispatch entry point and
aggregate a recovery timeline. The remaining #215 item is bounded
automatic responses; this slice is the planner half — it proposes a
bounded action plan and executes nothing. Execution, ledger writes
and real evidence are slice 2 (#348).

## What shipped

`bin/guardian_recovery.py` — a pure planner (stdlib only, no network,
writes nothing except an explicit `--out`):

```sh
python3 bin/guardian_recovery.py \
  --timeline <guardian-timeline.json> \
  [--policy <recovery-policy.json>] \
  [--prior <prior-actions.json>] \
  [--work-items <work-items.json>] \
  [--now <epoch>] [--dry-run] [--out <plan.json>]
```

- Input is the M47 timeline aggregate plus an explicit policy
  (`max_actions`, `cooldown_s`, `per_subject_cap`,
  `allowed_actions`). **No policy, no actions** — the opt-in default
  plan is empty, so default behaviour is unchanged.
- Candidate actions: `restart_lane` for a `lane:` subject paused with
  an open episode whose snapshot states include `down`;
  `reschedule_unsent` for dispatches blocked during a pause episode
  that has since closed (subject currently `allow` — those dispatches
  provably never went out), or explicit work items with
  `submission_state: "unsent"` for a currently-allowed subject.
- Hard guardrails: the planner has no `kill` action at all
  (in-flight work is untouchable by construction); `uncertain` /
  `in_flight` work items are never rescheduled; a manually drained
  subject is never planned for restart and a drain is never cleared
  here; unknown subjects are skipped with a reason.
- Every action carries a fingerprint (subject + action + episode
  start), a reason and an evidence pointer. The same fingerprint
  inside `cooldown_s` (per `--prior` actions) is not re-planned.
  Budget / per-subject-cap truncation is counted in the output
  (`truncated`), never silent; every skip carries its reason.
- Malformed timeline / policy / work-item input fails loud
  (`ValueError`, CLI exit 2 with an error object).

No existing subcommand signature, CLI name, bin path, `OPENSWARM_*`
variable or SKILL contract changes.

## Tests

`tests/test_guardian_recovery.py` (21 tests): restart/reschedule
planning, no reschedule while still paused, fingerprint stability,
allowed-actions filter, no-policy empty plan, manual-drain /
degraded / non-lane restart refusal, uncertain + in-flight never
rescheduled, unknown subject skip, no kill action exists, cooldown
dedup and expiry, budget truncation, per-subject cap, malformed
input fail-loud (unit + CLI), CLI plan / no-policy default.
