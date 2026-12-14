# M44 slice 1: guardian admission gate in `openswarm run` (#327)

Stage 3 of the operations guardian (#215, epic #326). Stage 1
(`bin/guardian_observe.py`, M42) normalizes health signals into a
snapshot; stage 2 (`bin/guardian_admission.py`, M43) decides
`allow`/`pause_new` for one named subject. This slice wires that
decision into the real dispatch path.

## Usage (opt-in)

```sh
openswarm run --guardian-snapshot snapshot.json \
              --guardian-subject lane:lane-1 \
              --prompt "..."
```

- `--guardian-state FILE` — persisted admission state
  (default `$OPENSWARM_HOME/guardian-admission-state.json`).
- `--guardian-policy FILE` — optional M43 policy JSON.
- `--skip-guardian` — bypass one run; the bypass is recorded.

## Semantics

- The gate runs on the final routed pick, after weighted/quota routing
  and the health gate, before any exec attempt. An explicit `--backend`
  is gated exactly like a routed pick.
- `pause_new` dispatches nothing and never reroutes: the run ends
  `unroutable` with `error_class: guardian_blocked`, exit 2, and the
  full decision in `result.json` + ledger under `guardian_gate`.
- M43 semantics are unchanged: `down`/`drained` pause immediately;
  `degraded`/`unknown`/`stale` pause after hysteresis; a subject
  missing from the snapshot is `unknown`, never free capacity; release
  needs consecutive good snapshots plus cooldown; transitions are
  budget-capped. A manual drain is never cleared by the gate — only
  `guardian_observe.py drain --clear` clears it.
- Fail-loud inputs: an unreadable/malformed snapshot or policy, or a
  missing `--guardian-subject`, refuses dispatch
  (`guardian_snapshot_unreadable` / `guardian_usage_error`) instead of
  dispatching unguarded.
- No guardian flags = no gate, no record; default behaviour, existing
  subcommand signatures, CLI name, bin paths, `OPENSWARM_*` variables
  and the SKILL contract are unchanged.
- `--dry-run` shows the decision without persisting admission state, so
  a preview never consumes hysteresis or budget.
- Detached runs: guardian flags travel to the child, which re-runs the
  gate itself; re-deciding the same snapshot is idempotent (M43), so
  hysteresis/budget are not double-counted.
- The gate only gates *new* assignments. In-flight or uncertain work
  is never killed, rescheduled, or otherwise touched.

## Tests

`python3 -m unittest discover -s tests -p "test_guardian_gate.py"` — allow / down /
drained / degraded hysteresis / missing subject / bypass / fail-loud
inputs / dry-run / idempotent re-decide / no-flags paths.
