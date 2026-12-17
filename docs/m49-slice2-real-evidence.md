# M49 slice 2 real evidence: bounded collector + merge + degradation/recovery (#351/#354)

Date: 2026-12-18 (Asia/Singapore). Host: the Linux VM running this
session (subject id `local-host`; no hostname, address, or private
path is recorded). Sampled values below are real host readings, never
altered. The host was genuinely memory-critical throughout
(mem_pct ~96.6-96.9), so degradation fires under the *default*
thresholds; the recovery leg is constructed with explicit raised
thresholds and is labelled as such -- the host itself did not recover
during this run, and no claim below says it did.

## 1. Bounded periodic collection merged into an existing file

The observations file was seeded with one pre-existing subject
(`lane:lane-1`, status running -- a stand-in for another producer's
record, refreshed between legs so it stays inside the freshness
window). Command:

`python3 bin/guardian_host_sample.py collect --id local-host
--cpu-window 0.25 --interval 1 --max-samples 3 --merge-into obs.json
--out collected.json`

Three real samples, 1s apart (interval and count are clamped in code:
interval 0..3600s, samples 1..1000, total span <= 86400s; no daemon):

```json
{"cpu_pct": 23.76, "disk_pct": 51.07, "id": "local-host", "kind": "resource", "load_pct": 6.25, "mem_pct": 96.64, "sources": {"cpu_pct": "/proc/stat delta 0.25s", "disk_pct": "disk_usage", "load_pct": "getloadavg[0]/cpu_count", "mem_pct": "/proc/meminfo MemAvailable", "swap_pct": "/proc/meminfo SwapFree"}, "swap_pct": 47.87, "ts": 1797534870.816592, "unavailable": {}}
{"cpu_pct": 2.0, "disk_pct": 51.07, "id": "local-host", "kind": "resource", "load_pct": 5.75, "mem_pct": 96.87, "sources": {"cpu_pct": "/proc/stat delta 0.25s", "disk_pct": "disk_usage", "load_pct": "getloadavg[0]/cpu_count", "mem_pct": "/proc/meminfo MemAvailable", "swap_pct": "/proc/meminfo SwapFree"}, "swap_pct": 47.87, "ts": 1797534872.069083, "unavailable": {}}
{"cpu_pct": 8.82, "disk_pct": 51.07, "id": "local-host", "kind": "resource", "load_pct": 5.75, "mem_pct": 96.76, "sources": {"cpu_pct": "/proc/stat delta 0.25s", "disk_pct": "disk_usage", "load_pct": "getloadavg[0]/cpu_count", "mem_pct": "/proc/meminfo MemAvailable", "swap_pct": "/proc/meminfo SwapFree"}, "swap_pct": 47.76, "ts": 1797534873.320927, "unavailable": {}}
```

Merged file afterwards -- the lane subject is preserved verbatim and
only the freshest resource observation is kept:

```json
{"observations": [{"id": "lane-1", "kind": "lane", "status": "running", "ts": 1797534874.4470816}, {"cpu_pct": 2.04, "disk_pct": 51.07, "id": "local-host", "kind": "resource", "load_pct": 5.75, "mem_pct": 96.61, "sources": {"cpu_pct": "/proc/stat delta 0.25s", "disk_pct": "disk_usage", "load_pct": "getloadavg[0]/cpu_count", "mem_pct": "/proc/meminfo MemAvailable", "swap_pct": "/proc/meminfo SwapFree"}, "swap_pct": 47.76, "ts": 1797534874.186358, "unavailable": {}}]}
```

Cross-check seconds later: `/proc/meminfo` MemTotal
8189820 kB, MemAvailable
273876 kB -> mem 96.66%;
SwapTotal 1048572 kB, SwapFree
547816 kB -> swap 47.76%;
`df` used/total 80323416/157268972 (1K blocks) -> disk 51.07%.
Sampled mem 96.64/96.87/96.76, swap 47.87/47.87/47.76, disk 51.07 --
deltas are sampling-time drift only. Peak sampled metric:
mem_pct 96.87.

## 2. Degradation: default thresholds -> down -> pause_new

`python3 bin/guardian_observe.py observe --input obs.json --snapshot
snap-degraded.json --warn-pct 85 --crit-pct 95` (85/95 are the module
defaults, passed explicitly so the record is self-contained) ->
overall `down`, counts down=1 ok=1. Subjects:

```json
{"age_seconds": 0.31, "confidence": "high", "id": "local-host", "kind": "resource", "observed_at": 1797534873.320927, "reasons": ["mem_pct at 97% (critical)"], "state": "down", "underlying_state": "down"}
{"age_seconds": 2.879, "confidence": "high", "id": "lane-1", "kind": "lane", "observed_at": 1797534870.7514079, "reasons": [], "state": "ok", "underlying_state": "ok"}
```

`python3 bin/guardian_admission.py decide --snapshot
snap-degraded.json --subject resource:local-host --state
admission-state.json --policy policy.json` with explicit policy
`{"good_threshold": 2, "cooldown_seconds": 0}` (cooldown zeroed only
to keep this evidence run inside one sitting; production default is
300s):

```json
{"consecutive_bad": 1, "consecutive_good": 0, "cooldown_until": 1797534873.694693, "decided_at": 1797534873.694693, "decision": "pause_new", "reasons": ["mem_pct at 97% (critical)", "state down pauses new assignments immediately"], "schema": "guardian-admission/1", "snapshot_generated_at": 1797534873.630459, "snapshot_state": "down", "subject": "resource:local-host", "transitions_in_window": 1, "underlying_state": "down"}
```

## 3. Recovery leg: explicit raised thresholds -> ok -> allow

Two further real samples were collected and merged the same way
(mem_pct 96.72, then 96.61 -- still critical under default
thresholds). Judged against explicitly raised thresholds
--warn-pct 98.87 --crit-pct
100.87 (sampled peak 96.87 + 2 / + 4,
modelling an operator threshold raise after a capacity decision),
observe reports overall `ok` (ok=2) on both legs, and admission
releases only after the second consecutive good snapshot:

```json
{"consecutive_bad": 0, "consecutive_good": 1, "cooldown_until": 1797534873.694693, "decided_at": 1797534874.124111, "decision": "pause_new", "reasons": ["recovering: 1/2 good snapshots; still paused"], "schema": "guardian-admission/1", "snapshot_generated_at": 1797534874.068621, "snapshot_state": "ok", "subject": "resource:local-host", "transitions_in_window": 1, "underlying_state": "ok"}
{"consecutive_bad": 0, "consecutive_good": 2, "cooldown_until": null, "decided_at": 1797534874.551771, "decision": "allow", "reasons": ["recovered: 2 good snapshots, cooldown elapsed"], "schema": "guardian-admission/1", "snapshot_generated_at": 1797534874.495948, "snapshot_state": "ok", "subject": "resource:local-host", "transitions_in_window": 2, "underlying_state": "ok"}
```

Decision sequence: pause_new (down) -> pause_new (recovering 1/2) ->
allow (recovered 2/2). The lane subject stayed `ok` and untouched
through every merge/observe/decide step; nothing was killed, no
manual drain was cleared, no in-flight configuration changed.

## 4. Independent re-read

Recomputing from the persisted records above: peak mem_pct
96.87 >= crit 95 -> `down`; 96.87 < warn
98.87 -> `ok`; admission hysteresis
(good_threshold 2) explains the intermediate pause_new. Collector
bounds, merge preservation, malformed-file refusal, and this exact
pause->allow chain are covered by unit tests in
`tests/test_guardian_host_sample.py`.
