# M50 slice 1 real evidence: multi-namespace inventory discovery (#356/#357)

Date: 2026-12-18 (Asia/Singapore). Sources are the repo's own real
registries -- the `backends/` provider definitions,
`examples/custom-backends.echo.json`, and `examples/demo-state.json`
(probe-state shape) -- plus one caller-declared subject
(`resource:local-host`, the M49 sampler's default id; no hostname,
address, private path, or credential is recorded). Discovery is
read-only and writes no state; `--out` below is the explicit output
file only.

## 1. Discovery over real registries

Command:

`python3 bin/guardian_inventory.py discover --backends-dir backends
--custom-backends examples/custom-backends.echo.json
--state examples/demo-state.json --subject resource:local-host
--out inventory.json`

Result summary: `{"complete": true, "counts": {"provider": 10,
"resource": 1}, "subjects": 11}`. Per-source report (all `ok`,
0 skipped): backends-dir 8 entries, custom-backends 1, state 4,
declared 1 -- 14 raw entries deduplicated to 11 subjects:

```
provider:agy        provider:deepseek   provider:hermes
provider:claude     provider:echo       provider:ocgo
provider:codex      provider:copilot    provider:pi
provider:cursor     resource:local-host
```

Three subjects were found in two namespaces each and merged with
provenance preserved: `provider:codex`, `provider:deepseek`, and
`provider:ocgo` (each `namespaces: ["backends-dir", "state"]`).
`provider:claude` exists only in probe state, `provider:echo` only
in custom-backends -- exactly the kind of subject that was silently
absent from observe/admission before this inventory existed. Every
subject carries `health: "unknown"`: discovery is not health, and
nothing here implies capacity.

## 2. Source isolation

Re-running with an additional missing lanes source
(`--lanes <absent-file>`) does not crash and does not invent lanes:
`complete: false`, the lanes source reports
`{"entries": 0, "error": "missing", "status": "missing", ...}`
(no file path in the output), and the remaining sources still
produce their 9 subjects (8 providers + `resource:local-host`).

## 3. Independent re-read

Recomputing the expected subject set directly from the source files
(backend definition `id`s, custom-backends `id`s, probe-state
top-level keys minus `generated_at`/`generated_at_local`, plus the
declared subject) gives 11 subjects; the inventory output matches
exactly (set equality, no extras, no omissions), `complete: true`,
counts provider=10 / resource=1. Parser shapes, dedupe/provenance,
corrupt/missing isolation, caps/truncation, deadline, non-regular
file refusal, id validation, and the CLI are covered by unit tests
in `tests/test_guardian_inventory.py`.

Slice 2 (not in this evidence): merge the inventory into an
observations file as explicit `unknown` placeholders so discovered
subjects appear in the observe snapshot and admission pauses them
under the existing unknown semantics, without overwriting real
observations.
