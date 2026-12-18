# M51 slice 1 real evidence: inventory refresh diff + stale placeholder prune (#361/#362)

Date: 2026-12-18 (Asia/Singapore). Sources are the repo's own real
registries -- the `backends/` provider definitions (copied to a
scratch directory so one entry can be retired without touching the
repo), `examples/custom-backends.echo.json`, and
`examples/demo-state.json` -- plus one caller-declared subject
(`resource:local-host`) with a live M49 host sample (real
cpu/mem/disk/load percentages; no hostname, address, private path,
or credential is recorded here). The retirement simulated is the
real lifecycle event M50 could not express: a backend definition
deleted from the registry.

## 1. Baseline: discover + merge (M50 path, unchanged)

```
python3 bin/guardian_host_sample.py sample --id local-host --out obs.json
python3 bin/guardian_inventory.py discover --backends-dir backends \
  --custom-backends examples/custom-backends.echo.json \
  --state examples/demo-state.json --subject resource:local-host \
  --out inv1.json
python3 bin/guardian_inventory.py merge --inventory inv1.json --into obs.json
```

Discovery: `complete: true`, 11 subjects (10 providers +
`resource:local-host`). The live sample reported mem 93.91%,
cpu 6.06%, disk 7.7%, load 34.51%. Merge added 10 placeholders,
preserved the real host observation verbatim, total 11.

## 2. Retire one backend, refresh, diff

`hermes.json` was deleted from the scratch copy of `backends/` and
discovery re-run into `inv2.json` (`complete: true`, 10 subjects):

```
python3 bin/guardian_inventory.py diff --prev inv1.json --curr inv2.json
```

Diff: `added: []`, `removed: [{"subject": "provider:hermes",
"sources": ["backends-dir"]}]`, `kept: 10`, `source_changes: []`,
`removals_trusted: true` (the newer inventory is complete).

## 3. Prune: dry run, real run, tombstone, idempotent re-run

```
python3 bin/guardian_inventory.py prune --inventory inv2.json \
  --into obs.json --dry-run
python3 bin/guardian_inventory.py prune --inventory inv2.json \
  --into obs.json --ledger tombstones.jsonl
```

Dry run reported `pruned_subjects: ["provider:hermes"]`,
`placeholders_kept: 9`, `written: false`. The real run pruned
exactly that one placeholder (`written: true`,
`tombstones_appended: 1`, total observations 10) and appended one
tombstone row: `{"schema": "guardian-inventory-tombstone/1",
"subject": "provider:hermes", "reason":
"absent-from-complete-inventory", ...}`. An immediate re-run pruned
0, wrote nothing, and appended no second tombstone (ledger stays
1 line) -- byte-identical idempotence, same contract as merge.

Before this slice `provider:hermes` would have stayed in the
observations file forever: `unknown` in every snapshot and
`pause_new` in every admission decision, indistinguishable from a
live provider nobody feeds.

## 4. Observe after prune; incomplete sweep refuses

`guardian_observe.py observe` over the pruned file: 10 subjects,
counts `{"degraded": 1, "unknown": 9}` (the real host sample
degraded on memory; 9 remaining placeholders unknown), and
`provider:hermes` absent from the snapshot. Observe/admission
semantics were not changed.

Pruning against an incomplete sweep (a missing lanes source) was
refused: `status: "refused"`, `complete: false`, `written: false`,
exit code 2, observations file untouched -- absence behind a failed
source is never trusted as disappearance.

## 5. Independent re-read reconciliation

Recomputing the expected subject set directly from the source
files (backend definition `id`s in the scratch copy after the
deletion, custom-backends `id`s, probe-state top-level keys minus
`generated_at`/`generated_at_local`, plus `resource:local-host`)
yields exactly the 10 subjects in `inv2.json`. The pruned
observations file holds 10 entries: 9 placeholders + the verbatim
real `local-host` sample. No real observation was removed; had the
vanished subject held one, prune would have kept it and reported it
under `orphaned_real_subjects` (covered in
`tests/test_guardian_inventory_lifecycle.py`).
