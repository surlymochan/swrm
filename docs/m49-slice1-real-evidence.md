# M49 slice 1 real evidence: host resource sampler (#351/#352)

Date: 2026-12-17. Host: the Linux VM running this session (subject id
`local-host`; no hostname, address, or private path is recorded).
Nothing below is constructed: the sampler read the real host, and the
host was genuinely memory-critical at sample time, so the full chain
sampler -> observe -> admission fired on real degradation.

## 1. Real sample

Command: `python3 bin/guardian_host_sample.py sample --id local-host
--cpu-window 0.5 --out obs.json`

```json
{"observations": [{"cpu_pct": 3.5, "disk_pct": 51.17, "id": "local-host",
"kind": "resource", "load_pct": 2.72, "mem_pct": 95.54,
"sources": {"cpu_pct": "/proc/stat delta 0.50s", "disk_pct": "disk_usage",
"load_pct": "getloadavg[0]/cpu_count",
"mem_pct": "/proc/meminfo MemAvailable",
"swap_pct": "/proc/meminfo SwapFree"},
"swap_pct": 42.68, "ts": 1797515298.862708, "unavailable": {}}]}
```

All five metrics sampled on Linux; `unavailable` empty. Per-platform
gaps (darwin/windows cpu, swap) are covered by unit tests and recorded
as `unavailable` reasons, never as 0.

## 2. Cross-check against system sources (seconds later)

Raw `/proc/meminfo`: MemTotal 8189824 kB, MemAvailable 361888 kB,
SwapTotal 1048572 kB, SwapFree 601036 kB. `/proc/loadavg` 0.11 on
4 CPUs. `df` used/total 80470408/157268972 (1K blocks).

Independent re-read recomputation from the persisted observation file:

```
obs mem 95.54 vs recomputed 95.58 (delta 0.04)
obs swap 42.68 vs recomputed 42.68 (delta 0.00)
obs disk 51.17 vs df used/total 51.17
snapshot state down ['mem_pct at 96% (critical)']
REREAD OK
```

Deltas are sampling-time drift only.

## 3. Observe snapshot (real degradation, not a fixture)

Command: `python3 bin/guardian_observe.py observe --input obs.json
--snapshot snapshot.json` -> `{"counts": {"down": 1}, "overall":
"down", "subjects": 1}`; subject `resource:local-host` state `down`,
underlying `down`, confidence `high`, reasons
`["mem_pct at 96% (critical)"]` (crit threshold 95).

## 4. Admission decision on the real snapshot

Command: `python3 bin/guardian_admission.py decide --snapshot
snapshot.json --subject resource:local-host --state
admission-state.json`

```json
{"consecutive_bad": 1, "decision": "pause_new",
"reasons": ["mem_pct at 96% (critical)",
"state down pauses new assignments immediately"],
"schema": "guardian-admission/1", "snapshot_state": "down",
"subject": "resource:local-host", "underlying_state": "down"}
```

Before M49 this chain could only be exercised with hand-fed
observations; the resource producer did not exist. Slice 2 adds the
bounded periodic collector, observation merging, and the
degradation/recovery acceptance run.
