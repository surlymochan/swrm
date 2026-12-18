# M50 slice 2 real evidence: inventory merge into observations (#356/#359)

Date: 2026-12-18 (Asia/Singapore). Sources are the repo's own real
registries -- the `backends/` provider definitions,
`examples/custom-backends.echo.json`, and `examples/demo-state.json`
(probe-state shape) -- plus one caller-declared subject
(`resource:local-host`, the M49 sampler's default id). The one
pre-existing real observation is a live M49 host sample of
`resource:local-host` (real cpu/mem/disk/load percentages; no
hostname, address, private path, or credential is recorded here).
Discovery stays read-only; only the explicit `merge` command writes
the observations file. Release/tag is left to the main round after
second-party review.

## 1. Discover, then explicit merge

```
python3 bin/guardian_host_sample.py sample --id local-host --out obs.json
python3 bin/guardian_inventory.py discover --backends-dir backends \
  --custom-backends examples/custom-backends.echo.json \
  --state examples/demo-state.json --subject resource:local-host \
  --out inventory.json
python3 bin/guardian_inventory.py merge --inventory inventory.json \
  --into obs.json
```

Discovery: `{"complete": true, "counts": {"provider": 10,
"resource": 1}, "subjects": 11}` (same inventory as slice 1).
Merge report: discovered 11, existing subjects 1
(`resource:local-host`, the real host sample), already observed 1,
placeholders added 10 (every provider), total observations 11,
`complete: true`, `written: true`. The real host observation was
preserved verbatim; each placeholder is exactly
`{"kind", "id", "placeholder": true, "source":
"guardian-inventory"}` -- no timestamp, no quota or metric, so
nothing about it implies capacity.

Idempotent re-run of the same merge command: placeholders added 0,
already observed 11, `written: false`, file byte-identical.

## 2. Observe snapshot: placeholders explicit unknown

```
python3 bin/guardian_observe.py observe --input obs.json \
  --snapshot snapshot.json
```

Snapshot: 11 subjects, counts `{"degraded": 1, "unknown": 10}`,
overall `degraded`. All 10 provider placeholders appear explicitly
as `unknown` (reason: missing or unparsable timestamp -- by design,
so they never age into `stale` and a later real, timestamped
observation displaces the placeholder). `resource:local-host`
reports `degraded` from the real sample (memory at 94%, warning
threshold 85%). Before this slice the 10 providers were silently
absent from the snapshot; now absence is distinguishable from
nonexistence.

## 3. Admission: unknown pauses under existing semantics

Each of the 11 subjects was decided with the default policy over
two consecutive snapshots (the existing `bad_threshold` of 2),
one admission state file per subject:

```
python3 bin/guardian_admission.py decide --snapshot snapshot.json \
  --subject provider:echo --state admission-state.json
```

Decision distribution: `pause_new` 11 / `allow` 0 -- the 10
placeholder providers pause as `unknown`, and
`resource:local-host` pauses as `degraded`. No observe/admission
semantics were changed; placeholders simply enter the chain as
honest unknowns instead of missing subjects. Nothing here kills,
reschedules, or clears a drain; only new assignments pause.

## 4. Independent re-read reconciliation

Recomputing the expected subject set directly from the source
files (backend definition `id`s, custom-backends `id`s, probe-state
top-level keys minus `generated_at`/`generated_at_local`, plus the
declared subject) gives 11 subjects, exactly equal to the inventory
subject set (no extras, no omissions). The merged observations file
holds 11 entries / 11 unique subjects = 1 real + 10 placeholders,
and the snapshot subject set equals the expected set exactly.
Corrupt/oversized/non-regular/wrong-shape target refusal (merge
writes nothing, target untouched), placeholder cap truncation,
no-overwrite, and idempotence are covered by unit tests in
`tests/test_guardian_inventory.py`.

## 5. M50 total acceptance (epic #356, five items)

1. Multi-source read-only discovery with dedupe, provenance, and
   `health: "unknown"` -- slice 1 (#357/#358), evidence in
   `docs/m50-slice1-real-evidence.md`.
2. Bounded clamps, per-source isolation, honest `complete`,
   non-regular file refusal, deadline -- slice 1, same evidence;
   merge adds target-file isolation and the merged-observations cap.
3. Inventory merges into the observations file as unknown
   placeholders without overwriting existing observations;
   placeholders appear in the snapshot and admission pauses them --
   this slice, sections 1-3 above.
4. Real evidence in `docs/`, desensitized, with independent re-read
   reconciliation -- slice 1 evidence plus section 4 above.
5. Tests + CI green; CLI name `openswarm`, bin paths, `OPENSWARM_*`
   variables, existing subcommand signatures, and the SKILL
   contract unchanged; no private hostname/IP/path/credential in
   the repo -- verified by the test suite and CI on the slice-2 PR.
