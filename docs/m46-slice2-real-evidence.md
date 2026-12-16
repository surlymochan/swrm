# M46 slice 2: MCP dispatch guardian gate + real evidence (#338)

Stage 5 of the operations guardian (#215, epic #336). Slice 1 gated
the three intake modes; this slice gates the last automatic entry
point, the MCP `dispatch` tool, and records the epic's real-evidence
acceptance run.

## MCP guardian input

The `dispatch` tool gains one optional argument; the schema otherwise
only grows optional fields:

```json
{"task": "...", "guardian": {
  "snapshot": "/path/to/guardian-observe-snapshot.json",
  "subject": "lane:lane-1",
  "state": "/path/to/guardian-admission-state.json",
  "policy": "/path/to/guardian-policy.json",
  "skip": false}}
```

- Validation is strict, mirroring intake `dispatch.guardian`: unknown
  keys are refused loudly, path/subject values must be non-empty
  strings or null, `skip` must be a boolean, and `state`/`policy`
  with no `snapshot`/`subject`/`skip` is refused (nothing would be
  gated). Absent or empty `guardian` means ungated and behaviour is
  byte-identical to before.
- The flags travel to the child `openswarm run` (the real dispatch),
  so the exact M44 decision (`apply_guardian_gate`) runs exactly
  once, before any exec attempt. `pause_new`, a manual drain, or
  unreadable/malformed inputs end the run `unroutable`: no exec, no
  silent reroute. `skip: true` is the explicit bypass. A manual drain
  is never cleared here (only `guardian_observe.py drain --clear`
  clears).
- Record surface: every configured decision (allow / bypassed /
  blocked, with reason and snapshot/subject/state evidence pointers)
  lands in the run ledger entry and the run's `result.json`, and is
  returned to the MCP caller in the tool payload (`guardian_gate`;
  blocked runs arrive as the structured failure record, `isError`).
  Unconfigured dispatch writes no guardian record anywhere.
- No CLI name, bin path, `OPENSWARM_*` variable, subcommand signature
  or SKILL contract changes.

## Real evidence run (2026-12-16)

Isolated `OPENSWARM_HOME`, echo evidence backend (the M41/M44
precedent) selected by operator routing config, this repo as cwd,
host verify command `true`. Snapshots were built with the real
`guardian_observe.py` CLI: `observe` over a fresh `lane:lane-1`
running observation produced `overall: ok`; after
`guardian_observe.py drain --subject lane:lane-1`, a second `observe`
produced `overall: drained` with `drains: ["lane:lane-1"]`. Intake
ran through the real ingest path (`intake_ingest_trigger`, accept
mode `on`, real `run_openswarm_run` runner, no Channel post); MCP ran
through the real stdio server (`openswarm mcp`, `initialize` +
`tools/call dispatch`, non-dry-run). Raw outputs were saved and then
re-read by a separate readback script that parses only the raw
intake ledger/state, run ledger and `result.json` files and asserts
they agree with the driver outputs field-for-field on the gate
record.

| # | entry / subject | result | gate record |
| --- | --- | --- | --- |
| 1 | intake, `lane:lane-1` drained | ticket `tkt-f6baf9579306`, `dispatched: false`, `guardian_blocked: true`, **0 Assignments** created, no exec | `decision: pause_new` in intake ledger (`intake_guardian_gate_blocked`), on the Ticket and the Decision |
| 2 | intake, `lane:lane-1` ok | ticket `tkt-d26e582aa0ad`, dispatched, run `20261216-071510-14fd46` `done` | `decision: allow` in intake ledger (`intake_guardian_gate`), on the Ticket and the Decision |
| 3 | MCP dispatch, `lane:lane-1` drained | run `20261216-071513-6c80f6` `unroutable`, `error_class: guardian_blocked`, `isError` to the caller, no exec | `decision: pause_new`, identical record in run ledger entry and `result.json` |
| 4 | MCP dispatch, `lane:lane-1` ok | run `20261216-071514-04e281` `done`, verify passed | `decision: allow`, identical record in run ledger entry and `result.json` |

The manual drain was still in effect after all four dispatches
(drain state re-read: `["lane:lane-1"]`); the gate never clears a
drain, and blocked dispatches did not reroute to another subject or
backend. Only new assignments were gated; nothing in flight was
touched.

## Tests

`python3 -m unittest tests.test_guardian_mcp_gate
tests.test_guardian_intake_gate tests.test_guardian_gate
tests.test_m37_slice1` — 51 tests, OK (local, 2026-12-16). The new
MCP suite covers schema shape, strict validation (unknown key / bad
types / state-only refused with no run created), drained block
(no exec, ledger + `result.json` record), allow, bypass,
unconfigured/empty (no guardian record), missing-subject usage error,
unreadable snapshot block, and drain never cleared across repeat
blocks.
