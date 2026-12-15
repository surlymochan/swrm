# M44 slice 2: real dispatch evidence (epic #326, slice #328)

Run on 2026-12-15 against this machine's real observations, sanitized
(subject ids are labels; no private hostnames, paths or credentials).
Observation inputs were constructed from host resource metrics measured
at run time (mem 86.2%), reachability confirmed by a live API call,
the real dispatch ledger's last-entry timestamp (about 129,700s old at
sampling), and provider quota declared `quota_supported: false` (no
fresh real quota reading exists; reported UNKNOWN, never fabricated).
Dispatches ran the real `openswarm run` CLI in an isolated
`OPENSWARM_HOME` with the echo evidence backend (the M41 precedent)
selected by operator routing config, against this repo as cwd, with a
host verify command. The gate is opt-in via `--guardian-snapshot` /
`--guardian-subject` (slice 1, #327).

## Snapshot

`guardian_observe.py observe` over 4 subjects produced
`overall: degraded`: `resource:host-a` degraded (mem_pct 86.2% crossed
the 85% warning threshold), `reachability:host-a` ok,
`lane:ledger-lane` stale (last ledger activity ~129,700s before
sampling, freshness window 300s), `provider:provider-a` unknown.

## Dispatches

| # | subject / flags | result | gate record |
| --- | --- | --- | --- |
| 1 | `reachability:host-a` (ok) | run `20261215-011333-35fd32` dispatched to echo, verify passed, `done`, exit 0 | `decision: allow`, `action: allowed`, in both `result.json` and the ledger entry |
| 2 | `lane:ledger-lane` after manual drain + re-observe (`drained`, underlying `stale`) | run `20261215-011338-d791f4` `unroutable`, `error_class: guardian_blocked`, exit 2, **no exec attempt recorded** | `decision: pause_new`, reasons include "manual drain in effect" and "state drained pauses new assignments immediately" |
| 3 | same drained subject + `--skip-guardian` | run `20261215-011339-8cfdca` dispatched, `done`, exit 0 | `decision: bypassed`, "guardian gate bypassed by explicit --skip-guardian; no decision ran" |
| 4 | `--guardian-snapshot` pointing at a missing file | run `20261215-011341-5c798d` `unroutable`, `error_class: guardian_snapshot_unreadable`, exit 2, no exec attempt | `decision: error`, `action: blocked` — never silently unguarded |

The blocked run did not reroute to another subject or backend, and the
manual drain was still in effect afterwards (the gate never clears a
drain). Explicit `drain --clear` plus re-observe returned the lane to
its underlying `stale` state with an empty drain set — clearing a
drain never fabricates health. Only new assignments were gated;
nothing in flight was touched.

## Tests

`python3 -m unittest discover -s tests -p "test_guardian_*.py"` —
38 tests, OK (local, 2026-12-15).
