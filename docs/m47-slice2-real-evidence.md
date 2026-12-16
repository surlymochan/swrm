# M47 slice 2: real-evidence timeline run + total acceptance (#343)

Stage 6 of the operations guardian (#215, epic #341). Slice 1 shipped
`bin/guardian_timeline.py`, a read-only aggregator over the guardian
records stages 3-5 write. This slice runs it over the real records
from the M44/M45/M46 evidence runs and checks every number against an
independent recount that does not import the timeline code.

## Inputs (real records, unmodified)

| source | ledger | lines | guardian events |
| --- | --- | ---: | ---: |
| M44 run gate | run ledger | 4 | 4 |
| M45 batch/graph/fleet gate | run ledger | 21 | 7 |
| M46 MCP gate | run ledger | 3 | 2 |
| M46 intake gate | intake ledger | 13 | 2 |

Commands (one per milestone, plus all four combined):

```sh
python3 bin/guardian_timeline.py --ledger <m44-run-ledger>
python3 bin/guardian_timeline.py --ledger <m45-run-ledger> \
  --state <m45-guardian-admission-state.json>
python3 bin/guardian_timeline.py --ledger <m46-run-ledger> \
  --ledger <m46-intake-ledger>
python3 bin/guardian_timeline.py --ledger <m44> --ledger <m45> \
  --ledger <m46-run> --ledger <m46-intake>
```

## Results, checked against the independent recount

The recount parses the raw JSONL directly (subject/decision/
snapshot_state/entry-point per `guardian_gate` record, consecutive
folding, episode open/close) and agrees with the timeline output on
every count below.

- **M44** (4 events, 2 subjects, 4 notifications, 1 open episode):
  `lane:ledger-lane` pause_new (drained) then bypassed — the bypass
  is recorded inside the episode and does not close it, so the
  episode stays open and current decision is `pause_new`.
  `reachability:host-a` allow then error (unreadable snapshot): the
  error neither opens nor closes an episode.
- **M45** (7 events, 1 subject, 3 notifications, 1 open episode):
  `lane:lane-1` allow x2 folds to one notification (repeats 2),
  pause_new x4 (batch 3 + fleet 1, all drained) folds to one
  (repeats 4), then one fleet bypass. With the persisted admission
  state passed via `--state`, current decision is `pause_new`.
  This is the notification-storm case: 7 raw decisions, 3
  notifications.
- **M46** (4 events, 1 subject, 4 notifications, 0 open episodes):
  intake pause_new -> allow and MCP (run ledger) pause_new -> allow
  form two closed episodes; the second lasted 1.15s
  (1797405313.411535 -> 1797405314.561421). Current decision `allow`.
- **Combined** (15 events, 3 subjects, 11 notifications, 1 open
  episode): per-entry-point counts run allow 2 / pause_new 2 /
  bypassed 1 / error 1, batch pause_new 3, fleet allow 2 /
  pause_new 1 / bypassed 1, intake allow 1 / pause_new 1.
  Honest caveat: subject names are reused across the isolated
  evidence homes, so the combined `lane:lane-1` first episode
  (62268.39s, M45 pause closed by the M46 intake allow) is
  arithmetic over records from two separate homes, not one
  continuous real pause. The per-milestone runs above are the
  meaningful recovery timelines.

## Safety checks

- Read-only: sha256 of all four ledger files identical before and
  after every timeline run.
- Fail loud: `--ledger /nonexistent/ledger.jsonl` exits 2 with
  `{"error": "ledger unreadable: ...", "schema": "guardian-timeline/1"}`.
- No CLI name, bin path, `OPENSWARM_*` variable, subcommand signature
  or SKILL contract changes (slice 1 added one standalone bin tool).

## Acceptance against #341

1. Read-only aggregation over run/intake guardian records plus
   admission state; never writes, clears a drain, or touches
   in-flight work — yes (hash check above; M45 `--state` run).
2. Per-subject current decision, pause episodes with duration and
   open marking, blocked/allowed/bypassed/error split by entry
   point — yes (M44/M45/M46 runs above).
3. Notification dedup: consecutive identical
   (decision, snapshot_state) collapse with repeats + fingerprint;
   bypass does not close an episode — yes (M45 7 -> 3; M44 bypass
   inside open episode).
4. Bounded input, malformed counted, unreadable fails loud — yes
   (slice 1 caps + tests; unreadable exit 2 above).
5. Real M44-M46 records independently read back — yes (this doc).
6. Tests + CI green, signatures and SKILL contract untouched —
   slice 1 PR CI 10/10; this slice is docs-only.
