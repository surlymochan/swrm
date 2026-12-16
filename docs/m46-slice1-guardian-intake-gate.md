# M46 slice 1: guardian admission gate for intake dispatch (#337)

Stage 5 of the operations guardian (#215, epic #336). M44 gated single
`run`, M45 batch/graph/fleet exec; the automatic intake entry points
(`intake_dispatch` / `intake_dispatch_batch` / `intake_dispatch_fleet`)
still dispatched unchecked, so a drained / `pause_new` subject kept
accepting Mandates through SuperAgent intake. This slice covers the
three intake modes; the MCP dispatch tool is slice 2.

## Configuration (opt-in)

```json
{
  "dispatch": {
    "mode": "run",
    "guardian": {
      "snapshot": "/path/to/guardian-observe-snapshot.json",
      "subject": "lane:lane-1",
      "state": "/path/to/guardian-admission-state.json",
      "policy": "/path/to/guardian-policy.json",
      "skip": false
    }
  }
}
```

- `snapshot` / `subject` — guardian-observe snapshot JSON and the
  `kind:id` subject key, exactly as `--guardian-snapshot` /
  `--guardian-subject`. Both are required together; a missing half is
  a usage error that blocks dispatch (fail loud, never unguarded).
- `state` — persisted admission state (default
  `$OPENSWARM_HOME/guardian-admission-state.json`, or under the intake
  data dir when one is given).
- `policy` — optional M43 admission policy JSON.
- `skip` — explicit bypass for every intake dispatch under this
  policy; the bypass itself is recorded, no decision runs.
- Validation is strict (`validate_intake_policy`): unknown keys are
  refused loudly, path/subject values must be non-empty strings or
  null, `skip` must be a boolean. Absent (or empty) `guardian` means
  ungated and behaviour is byte-identical to before.

## Semantics

- The gate reuses the exact M44 decision path (`apply_guardian_gate`)
  in all three modes, before any Assignment (or batch/fleet card)
  exists. `pause_new`, a manual drain, or unreadable/malformed inputs
  block the dispatch: no exec attempt, no silent reroute, no Channel
  post. In-flight work is never touched and a manual drain is never
  cleared here (only `guardian_observe.py drain --clear` clears).
- A blocked dispatch consumes no per-thread caps
  (`caps.max_dispatches_per_thread` /
  `caps.max_budget_minutes_per_thread` count Assignments, and none is
  created); the same thread can still spend its caps afterwards.
  This is locked by test.
- Every configured decision (allow / bypassed / blocked) is recorded
  with its reason and evidence pointers (snapshot, subject, state):
  an `intake_guardian_gate` / `intake_guardian_gate_blocked` entry in
  the intake ledger, `guardian_gate` on the Ticket record and on the
  Decision, and on the dispatch/ingest result. Unconfigured intake
  writes no guardian record anywhere.
- No CLI name, bin path, `OPENSWARM_*` variable, subcommand signature
  or SKILL contract changes; `intake policy` prints the guardian
  config only when one is configured.

## Tests

`python3 -m unittest tests.test_guardian_intake_gate` — strict
validation (unknown key / bad types refused, unconfigured = None),
gate unit states (allow / drained / unreadable / usage error /
bypass), three modes × blocked / allow / bypass / unconfigured
(no exec, no Assignment, ledger + Ticket/Decision record), unreadable
snapshot block, drain never cleared and blocks again, caps not
consumed by a blocked dispatch (then spendable), ingest wiring for
all three modes (blocked = not dispatched, no Channel post).
