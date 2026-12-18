# M51 slice 2 real evidence: bounded periodic refresh wiring (#361/#364)

Date: 2026-12-19 (Asia/Singapore). Sources are the repo's own real
registries -- the `backends/` provider definitions (copied to a
scratch directory so entries can be retired/added/restored between
cycles without touching the repo), `examples/custom-backends.echo.json`,
and `examples/demo-state.json` -- plus one caller-declared subject
(`resource:local-host`) with a live M49 host sample (real
cpu/mem/disk/load percentages; no hostname, address, private path,
or credential is recorded here). The wiring under test is the new
`refresh` subcommand: bounded discover -> diff -> merge/prune cycles
reusing the M49 collector pattern (clamped interval / cycle count /
total span, explicit finite loop, no daemon).

## 1. Baseline discover + dry-run refresh (writes nothing)

```
python3 bin/guardian_host_sample.py sample --id local-host --out obs.json
python3 bin/guardian_inventory.py discover --backends-dir <scratch>/backends \
  --custom-backends examples/custom-backends.echo.json \
  --state examples/demo-state.json --subject resource:local-host \
  --out inv0.json
python3 bin/guardian_inventory.py refresh <same sources> \
  --into obs.json --prev inv0.json --interval 0 --max-cycles 2 \
  --dry-run --ledger tombstones.jsonl
```

Discovery: `complete: true`, 11 subjects (10 providers +
`resource:local-host`). The live sample reported mem 94.3%,
cpu 10.0%, disk 54.42%, load 48.3%. The dry run planned cycle 1
adding 10 placeholders and cycle 2 adding/pruning 0, with
`written: false` on both cycles; the observations file was
byte-unchanged and no ledger was created.

## 2. Three real refresh cycles, registry mutated between cycles

One bounded run, `--interval 6 --max-cycles 3`, with the scratch
registry mutated during the inter-cycle sleeps: after cycle 1,
`hermes.json` was deleted and an `evidence-probe` backend definition
added; after cycle 2, `hermes.json` was restored from the repo and
the probe definition deleted.

```
python3 bin/guardian_inventory.py refresh <same sources> \
  --into obs.json --prev inv0.json --inventory-out inv-last.json \
  --interval 6 --max-cycles 3 --ledger tombstones.jsonl
```

Result: exit 0, `status: "ok"`, `cycles_run: 3`,
`changes_applied: 14`, `stopped_reason: null`, elapsed 12.1s
(two 6s intervals; no sleep after the last cycle).

- Cycle 1 (complete, 11 subjects): diff vs `inv0.json` added/removed
  empty, kept 11, `removals_trusted: true`; merged 10 placeholders
  (the real host observation preserved verbatim), pruned 0,
  total observations 11, written.
- Cycle 2 (complete, 11 subjects): diff added
  `provider:evidence-probe`, removed `provider:hermes`, kept 10,
  removals trusted; merged the probe placeholder, pruned exactly
  the stale `provider:hermes` placeholder, 1 tombstone appended,
  total observations 11, written.
- Cycle 3 (complete, 11 subjects): diff added `provider:hermes`,
  removed `provider:evidence-probe`, kept 10, removals trusted;
  merged the returning hermes placeholder (removal is
  reversible-by-remerge), pruned the probe placeholder,
  1 tombstone appended, total observations 11, written.

The ledger holds exactly 2 tombstone rows
(`guardian-inventory-tombstone/1`, reason
`absent-from-complete-inventory`): `provider:hermes`, then
`provider:evidence-probe`. No real observation was removed in any
cycle; `orphaned_real_subjects` was empty throughout.

## 3. Observe/admission semantics unchanged; incomplete never prunes

`guardian_observe.py observe` over the refreshed file: 11 subjects,
counts `{"degraded": 1, "unknown": 10}` (the real host sample
degraded on memory; 10 placeholders unknown),
`provider:evidence-probe` absent from the snapshot.
`guardian_admission.py decide` on the snapshot: `provider:hermes`
unknown, holding allow below the pause threshold (1/2);
`resource:local-host` degraded (`mem_pct at 94% (warning)`),
holding allow (1/2); the pruned `provider:evidence-probe` is
"subject not in snapshot; treated as unknown" -- the same
missing-subject semantics as before this slice. Observe/admission
decision semantics were not changed.

A refresh against an incomplete sweep (a missing lanes source plus
one declared subject) reported `status: "incomplete"`,
`prune_status: "refused_incomplete"`, pruned 0, exit code 2, and
left the observations file byte-unchanged -- absence behind a
failed source is never trusted as disappearance, in the periodic
wiring exactly as in the explicit `prune` command.

## 4. Independent re-read reconciliation

Recomputing the expected subject set directly from the source
files (backend definition `id`s in the scratch copy after the
restore, custom-backends `id`s, probe-state top-level keys minus
`generated_at`/`generated_at_local`, plus `resource:local-host`)
yields 11 subjects. Three independently re-read sets are exactly
equal to it and to each other: the `--inventory-out` inventory
subjects, the observations file subjects (10 placeholders + the
verbatim real `local-host` sample), and the observe snapshot
subjects. Budget behaviour (change-budget and time-budget stops
before applying, clamp/span behaviour, dry-run, idempotent steady
state) is covered in `tests/test_guardian_inventory_refresh.py`.
