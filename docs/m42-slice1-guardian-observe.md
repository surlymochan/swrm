# M42 slice 1: Guardian observe-only health aggregation

Stage 1 of the operations guardian (#215, stage definition #216; epic
#316, slice #317). This slice is the observation layer only: it
normalizes health signals that already exist (fleet snapshots, quota
probes, lane status) into one durable, restart-readable snapshot. It
does not collect anything itself, does not change admission, and never
starts a recovery action.

## Interface

Module: `bin/guardian_observe.py` (stdlib only, opt-in; no existing
subcommand signature, CLI name, bin path, `OPENSWARM_*` variable or
SKILL contract changes).

```sh
python3 bin/guardian_observe.py observe \
  --input observations.json --snapshot snapshot.json [--drains drains.json]
python3 bin/guardian_observe.py drain --drains drains.json --subject lane:lane-1
python3 bin/guardian_observe.py drain --drains drains.json --subject lane:lane-1 --clear
python3 bin/guardian_observe.py show --snapshot snapshot.json
```

### Input observations

A JSON list (or `{"observations": [...]}`) of timestamped dicts.
`ts` is epoch seconds or ISO-8601.

| kind | fields | notes |
| --- | --- | --- |
| `resource` | `cpu_pct`, `mem_pct`, `swap_pct`, `disk_pct`, `load_pct` | any subset; none reported → `unknown` |
| `reachability` | `reachable` (bool) | missing → `unknown` |
| `lane` | `status` | running/idle/ready → ok; crashed/exited/dead/failed → down; degraded/restarting/starting → degraded |
| `provider` | `quota_remaining`, `quota_supported`, `http_status` | 429 → degraded; quota ≤ 0 → down |

Every observation needs `kind` and `id`; the freshest observation per
`kind:id` subject wins. Input is bounded (1000 observations, capped id
and reason lengths); truncation and skipped entries are reported in
the snapshot, never silently dropped.

## Freshness and confidence semantics

- States: `ok`, `degraded`, `down`, `unknown`, `stale`, `drained`.
- **UNKNOWN is a first-class state.** Unsupported or unreported quota,
  missing metrics, missing/unparsable timestamps and unrecognized lane
  statuses are `unknown` — never treated as available capacity.
- **Stale is explicit.** An observation older than the freshness
  window (default 300s, `--stale-after`) reports `stale` with
  `underlying_state` preserved and `confidence: low`. A stale "quota
  remaining" therefore cannot masquerade as current headroom.
- Future timestamps (clock skew) are clamped and flagged low
  confidence.
- Thresholds are configurable (`resource_warn_pct` 85,
  `resource_crit_pct` 95, `stale_after_seconds` 300) via the
  `evaluate(..., thresholds=...)` API.

## Manual drains

Drains persist in their own JSON file (`{"drains": ["lane:lane-1"]}`).
A drained subject reports `drained` with its underlying observed state
preserved. **Observation never clears a drain** — only the explicit
`drain --clear` command does. In-flight and uncertain work is
untouched; this layer has no way to kill or reschedule anything.

## Snapshot

`observe` writes the snapshot atomically (temp file + rename):
`schema`, `generated_at`, `overall` (worst subject state), per-subject
state/underlying state/confidence/age/reasons, state counts, active
drains, input/skipped/truncated bookkeeping and the thresholds used.
A restarted reader gets exactly what the last observer wrote.

## Limitations and integration boundary

- No collection: callers feed observations from existing fleet
  snapshot / quota / lane probes. Sampling cadence, probe timeouts and
  per-host concurrency belong to the parent #215 integration.
- No admission or recovery behavior: stage 2+ (#215) decides how
  eligibility and bounded responses consume this snapshot.
- No LLM calls, no network I/O, no private hostnames/paths/credentials
  in inputs or outputs (subject ids are caller-chosen labels).
