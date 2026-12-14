# M43 slice 1: Guardian admission decisions

Stage 2 of the operations guardian (#215, epic #321, slice #322).
Stage 1 (`bin/guardian_observe.py`, M42) produces a durable health
snapshot; this slice consumes it to decide whether *new* work may be
assigned to a named subject. It never touches in-flight or uncertain
work, never kills or reschedules anything, and never clears a manual
drain.

## Interface

Module: `bin/guardian_admission.py` (stdlib only, opt-in; no existing
subcommand signature, CLI name, bin path, `OPENSWARM_*` variable or
SKILL contract changes).

```sh
python3 bin/guardian_admission.py decide \
  --snapshot snapshot.json --subject lane:lane-1 \
  --state admission-state.json [--policy policy.json] [--now EPOCH]
# exit 0 = allow, exit 3 = pause_new; decision JSON on stdout
```

## Decision semantics

| snapshot state | default decision |
| --- | --- |
| `ok` | allow |
| `down`, `drained` | `pause_new` immediately (hard; policy cannot allow) |
| `degraded`, `unknown`, `stale` | `pause_new` after hysteresis (soft) |
| subject missing from snapshot | treated as `unknown` (pauses) |

Unknown or stale health is never free capacity. A policy may move a
soft state out of `pause_states` to allow-with-warning; hard states
ignore policy.

## Anti-flapping

Persisted per-subject state (`guardian-admission-state/1`, atomic
write, restart-readable):

- `bad_threshold` (default 2): consecutive bad snapshots before a
  soft-state pause takes effect.
- `good_threshold` (default 2): consecutive good snapshots before a
  pause can release.
- `cooldown_seconds` (default 300): minimum hold once paused.
- `budget_max_transitions` (default 6) per `budget_window_seconds`
  (default 3600): caps pause/allow toggles. Entering a hard pause
  always overrides the budget; releasing never does.
- Re-deciding the same snapshot (`generated_at`) for the same subject
  is idempotent — counters and budget are not double-counted.

Every decision records subject, snapshot state, counters, cooldown,
transitions in window, and human-readable reasons.

## Limitations and integration boundary

- Decision only: wiring the decision into native admission paths
  (batch/fleet/intake) is a later stage under #215; callers can gate
  new assignments on the exit code today.
- No collection, no recovery action, no LLM, no network. Subject ids
  are caller-chosen labels; no private hostnames/paths/credentials.
