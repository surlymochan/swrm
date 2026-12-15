# M45 slice 2: guardian admission gate for `fleet exec` (#333)

Stage 4 of the operations guardian (#215, epic #331). M44 gated single
`openswarm run`; M45 slice 1 gated batch/graph cards. `fleet exec` still
forwarded a `run` to any host unchecked — a drain that stops three of
four dispatch paths is not a drain. This slice covers the last path.

## Usage (opt-in)

```sh
openswarm fleet exec --guardian-snapshot snapshot.json \
                     --guardian-subject lane:lane-1 \
                     local -- run --task-file card.md --cwd repo
```

- Flags go before the host, like `--timeout` and the M25 health-gate
  flags, and are **not forwarded** to the remote run: the controller
  gate already decided, and forcing them on remotely would override the
  executor host's own posture.
- `--guardian-state FILE` — persisted admission state
  (default `$OPENSWARM_HOME/guardian-admission-state.json`).
- `--guardian-policy FILE` — optional M43 policy JSON.
- `--skip-guardian` — bypass this forward; the bypass is recorded in
  the controller ledger.

## Semantics

- The gate is evaluated at the controller after weighted/quota routing
  and the health gate (same order as single `run` and batch cards) and
  before any forward, reusing the exact M44 decision path
  (`apply_guardian_gate`).
- `pause_new` (or unreadable/malformed inputs, or a missing
  `--guardian-subject`) refuses the forward: no exec attempt on any
  host, no silent reroute, exit 2, and a controller ledger entry flagged
  `fleet_guardian_gate` with `status: blocked`,
  `blocked_by: guardian-gate`, the full decision under `guardian_gate`,
  and `error_class` (`guardian_blocked` /
  `guardian_snapshot_unreadable` / `guardian_usage_error`). Allow and
  bypass decisions are recorded the same way with `status: dispatched`.
  Routing-stat readers and the ledger backfill-pass skip these decision
  records — they are not run outcomes.
- Guardian flags with a non-`run` forwarded command fail loud (exit 2)
  instead of being silently ignored.
- A forwarded `--dry-run` computes the decision without persisting
  admission state; an allowed dry run writes no ledger record (it
  dispatches nothing), a blocked dry run is refused and recorded —
  mirroring the fleet health gate.
- Only new assignments are gated; in-flight work is never touched and a
  manual drain is never cleared here.
- No guardian flags = no gate, no record, byte-identical forwarding;
  existing subcommand signatures, CLI name, bin paths, `OPENSWARM_*`
  variables and the SKILL contract are unchanged (additive flags only).

## Tests

`python3 -m unittest tests.test_guardian_fleet_gate` — end-to-end via
the real CLI against the fake fleet stub: no-flags forwarding with no
record, allow forwards + records, drained refusal with zero forwards +
blocked ledger entry, unreadable snapshot, missing subject usage error,
bypass forwards + records, guardian flags with a non-run command fail
loud, dry-run allow (no record, no state) and dry-run drained (refused
+ recorded, no state), routing-stats skip.
