# M48 slice 2: bounded recovery executor + real evidence (#348)

Stage 7 of the operations guardian (#215, epic #346). Slice 1 shipped
the plan-only planner (`bin/guardian_recovery.py`, PR #349); this
slice ships the executor half and records one full real run:
gate-blocked dispatch during a pause -> recovery allow -> timeline ->
plan `reschedule_unsent` -> executor runs a real reschedule dispatch
-> recovery ledger + timeline read back independently.

## What shipped

`bin/guardian_recovery_exec.py` — executes only actions present in a
`guardian-recovery-plan/1` file, after re-validating each one:

```sh
python3 bin/guardian_recovery_exec.py \
  --plan <plan.json> [--policy <recovery-policy.json>] \
  [--ledger <recovery-ledger.jsonl>] [--dry-run] [--now <epoch>]
```

- Policy carries the slice-1 bounds (`max_actions`, `cooldown_s`,
  `per_subject_cap`, `allowed_actions`) plus explicit command hooks:
  `"hooks": {"reschedule_unsent": {"argv": [...], "timeout_s": 120}}`.
  No policy, or no hook for an action, executes nothing (opt-in;
  default behaviour unchanged).
- Re-validation before any execution: unknown / kill-class actions,
  actions outside `allowed_actions`, tampered or unverifiable
  fingerprints (recomputed from subject + action + episode start /
  work-item id, exactly as the planner minted them), actions beyond
  budget / per-subject cap, and same-fingerprint repeats inside
  `cooldown_s` (per the existing recovery ledger) are rejected and
  recorded, never executed.
- Hooks run as an argv array, never a shell. `{subject}` and
  `{work_item}` placeholders are substituted as data inside a single
  argv element, so shell metacharacters in a subject cannot inject a
  command. Unknown placeholders fail loud at policy load.
- Per-action timeout; every attempt (executed / failed / timeout /
  rejected) is appended to the recovery ledger JSONL with action,
  fingerprint, subject, work_item, result, exit_code, duration_s,
  executed_at and stdout/stderr tails. Failures are recorded and
  never retried beyond the plan budget. Execution requires
  `--ledger`; `--dry-run` validates and reports `would_execute`,
  executes nothing and writes no ledger.
- Exit codes: 0 all executed (or clean dry-run / no policy), 1 any
  failure or rejection, 2 malformed plan/policy.
- No existing subcommand signature, CLI name, bin path,
  `OPENSWARM_*` variable or SKILL contract changes.

## Real evidence run (2026-12-17)

Isolated `OPENSWARM_HOME`, echo evidence backend (the M41/M44
precedent) selected by operator routing config
(`policy.local.json` routing `default_order: ["echo"]`, custom
backend in `backends.json`), this repo as cwd, host verify command
`true`. Honest construction notes: lane observations were supplied as
observe inputs (`crashed`, then `running`) and aggregated by the real
`guardian_observe.py`; the admission policy explicitly set
`cooldown_seconds: 0` so the run did not wait out the default 300s
cooldown (the `good_threshold: 2` hysteresis was left at default and
is visible below). Every gate record came from a real
`openswarm run` dispatch; nothing was fabricated.

| # | step | result |
| --- | --- | --- |
| 1 | observe `lane:lane-1` crashed -> snapshot `down`; `openswarm run --guardian-snapshot <down> --guardian-subject lane:lane-1` | run `20261217-071854-ee37f4` `unroutable`, exit 2, gate `pause_new` / `down`, no exec |
| 2 | observe `running` -> snapshot `ok`; same dispatch | run `20261217-071858-d73cc2` `unroutable`, exit 2, gate `pause_new` / `ok` ("recovering: 1/2 good snapshots; still paused") |
| 3 | observe `running` again; same dispatch | run `20261217-071859-a1cc67` `done`, exit 0, gate `allow` / `ok`, echo backend, verify passed |
| 4 | `guardian_timeline.py --ledger <run ledger>` | 3 guardian events, 1 subject `lane:lane-1`, current `allow`, 1 closed episode (blocked 2, duration 2.34s, snapshot states down+ok), 3 notifications |
| 5 | `guardian_recovery.py --timeline <timeline> --policy <policy>` | 1 action: `reschedule_unsent` for `lane:lane-1`, fingerprint `3760d1867c04`, evidence blocked 2 over the closed episode |
| 6 | `guardian_recovery_exec.py --dry-run` | `would_execute` 1, no ledger file created |
| 7 | `guardian_recovery_exec.py` with hook argv = real `openswarm run ... --guardian-subject {subject}` against the ok snapshot | `executed`, exit_code 0, duration 0.73s; hook dispatch run `20261217-071900-62c4a2` `done`, gate `allow` |
| 8 | independent readback (raw JSONL parse, no guardian imports) | run ledger 4 entries agree field-for-field with the table above; recovery ledger 1 row (`3760d1867c04`, `executed`); timeline after execution: 4 guardian events, current `allow`, episode unchanged, notifications still 3 (the reschedule allow folds into the previous allow notification) |

The two blocked dispatches provably never went out (gate blocked
before exec, `unroutable`), which is exactly the planner's
`reschedule_unsent` precondition; the executor's reschedule is a new
real dispatch, not a replay of a fabricated record. The hook reused
the last ok snapshot, so admission returned the cached allow decision
for that snapshot generation; the dispatch itself, its run record and
its ledger entry are new.

## Tests

`python3 -m unittest discover -s tests -p "test_guardian_*.py"` —
137 tests, OK (local, 2026-12-17), including the new
`tests/test_guardian_recovery_exec.py` (18 tests): execute + ledger
fields, no-policy / no-hook execute nothing, kill + unknown action
rejection, allowed-actions filter, tampered + unverifiable
fingerprint rejection, max-actions budget, per-subject cap, cooldown
repeat from ledger, shell-metachar subject as single argv (no
injection), `{work_item}` placeholder, timeout recorded not retried,
failure recorded not retried, dry-run zero execution + no ledger,
ledger required for execution, malformed plan/policy fail loud, CLI
dry-run / execute / no-policy.

## Acceptance against #346

1. Pure plan-only planner over timeline + explicit policy, bounded
   actions with fingerprint / reason / evidence, cooldown dedup —
   yes (slice 1, PR #349; step 5 above).
2. Hard guardrails: never kill in-flight, never clear manual drain,
   never reschedule uncertain work, budget exhaustion stops and
   records, no policy = byte-identical default — yes (slice 1
   planner construction + tests; executor re-validation above).
3. Executor only runs plan-file actions, results land in ledger
   (action, fingerprint, result, duration), failures not retried
   beyond budget, dry-run plans only — yes (this slice; steps 6-8).
4. Real evidence >= 1 full reschedule record (plan -> execute ->
   result -> timeline visible), independently read back; guardrail
   scenarios covered by tests (budget / cooldown / uncertain /
   drain / in-flight untouched / recovery) — yes (run above;
   uncertain/drain/in-flight in slice-1 tests, budget/cooldown in
   executor tests).
5. Tests + CI green; no subcommand signature or SKILL contract
   changes, new entry opt-in — local guardian suite 137 OK; CI on
   this slice's PR.
