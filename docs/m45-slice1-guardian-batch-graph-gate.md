# M45 slice 1: guardian admission gate for batch + graph dispatch (#332)

Stage 4 of the operations guardian (#215, epic #331). M44 wired the
admission gate into single `openswarm run` only. Batch cards dispatched
unchecked, and `run --graph` accepted the `--guardian-*` flags (they live
on the `run` parser) but silently ignored them — a drain that stops only
one dispatch path is not a drain. This slice covers batch and graph
(graph rides the batch scheduler); `fleet exec` is slice 2 (#333).

## Usage (opt-in)

```sh
openswarm batch --repo project --cards cards/ --hosts local \
                --guardian-snapshot snapshot.json \
                --guardian-subject lane:lane-1
openswarm run --graph graph.yaml \
              --guardian-snapshot snapshot.json \
              --guardian-subject lane:lane-1
```

- `--guardian-state FILE` — persisted admission state
  (default `$OPENSWARM_HOME/guardian-admission-state.json`).
- `--guardian-policy FILE` — optional M43 policy JSON.
- `--skip-guardian` — bypass this batch/graph; the bypass is recorded on
  every card's summary row.

## Semantics

- The gate is evaluated per card in `execute_batch`, after the health
  gate and before launch, reusing the exact M44 decision path
  (`apply_guardian_gate`). The snapshot file is re-read for every card,
  so a drain added mid-batch blocks later cards; in-flight cards are
  never touched. M43 decisions are idempotent for the same snapshot, so
  per-card evaluation does not double-count hysteresis or budget.
- `pause_new` (or unreadable/malformed inputs, or a missing
  `--guardian-subject`) blocks the card: no exec attempt, no silent
  reroute, row `finished/blocked` with `blocked_by: guardian-gate`, the
  full decision under `guardian_gate` on the row and in a controller
  ledger entry flagged `batch_guardian_gate`. Dependents block via the
  existing M4 semantics; other cards are judged on their own evaluation.
- Guardian flags ride on the batch spec, so a detached or resumed batch
  gates exactly like the batch that created it. Pre-M45 specs without
  the fields dispatch ungated. Flags are not forwarded to the card's
  run — the controller gate already decided.
- Graph `--dry-run` shows the guardian decision without persisting
  admission state; a blocked decision prints the plan with
  `ok: false` + `guardian_gate` and exits 2.
- No guardian flags = no gate, no record; default behaviour, existing
  subcommand signatures, CLI name, bin paths, `OPENSWARM_*` variables
  and the SKILL contract are unchanged (additive flags only).

## Tests

`python3 -m unittest tests.test_guardian_batch_gate` — unit
(no-flags/allow/drained/fail-loud/bypass/spec fields), batch end-to-end
(no record without flags, allow + spec ride, drained blocks all cards
with zero launches + ledger, dependents block, bypass per card,
unreadable snapshot), graph dry-run (no record / allow / drained
fail-loud, state never persisted).
