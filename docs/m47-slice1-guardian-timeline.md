# M47 slice 1: guardian recovery timeline + notification dedup (#342)

Stage 6 of the operations guardian (#215, epic #341). Stages 1–5
(M42–M46) observe, decide and gate every dispatch entry point, each
writing a durable guardian record. Nothing aggregated those records
into the operator view #215 asks for, and repeated identical decisions
each looked like a fresh alert.

## What shipped

`bin/guardian_timeline.py` — a read-only aggregator (stdlib only, no
network, writes nothing, never clears a drain):

```sh
python3 bin/guardian_timeline.py \
  --ledger <run-ledger.jsonl> [--ledger <intake-ledger.jsonl>] \
  [--state <guardian-admission-state.json>] \
  [--subject lane:lane-1] [--since <epoch>] [--until <epoch>]
```

- A guardian event is any ledger entry carrying a `guardian_gate`
  record; the entry point is attributed from the entry shape
  (`batch_guardian_gate` → batch, `fleet_guardian_gate` → fleet,
  intake kinds → intake, otherwise run — MCP dispatch records land in
  the run ledger).
- Per subject: current decision (persisted admission state wins when
  supplied), pause episodes with start/end/duration (an episode still
  open at the last event is marked `open`, never silently closed),
  blocked/bypassed counts inside each episode, and
  allowed/blocked/bypassed/error counts split by entry point.
- Notification dedup: consecutive identical
  (decision, snapshot_state) events collapse into one notification
  with a repeat count, first/last timestamps and a stable
  fingerprint. A bypass is recorded inside an episode but never ends
  it; only `allow` closes an episode. An `error` decision (gate
  inputs unreadable) neither opens nor closes an episode.
- Bounded input (line/subject caps), malformed lines counted in the
  output, unreadable input file exits 2 with an error object.

No existing subcommand signature, CLI name, bin path, `OPENSWARM_*`
variable or SKILL contract changes.

## Tests

`tests/test_guardian_timeline.py`: dedup storm collapse (100 identical
decisions → 1 notification), dedup break on snapshot-state change,
closed/open/two-episode reconstruction, bypass inside an episode,
error not opening an episode, entry-point attribution across
run/batch/fleet/intake, malformed/non-guardian accounting, subject
filter + time window, persisted-state precedence, multi-ledger time
merge, CLI fail-loud on unreadable input.
