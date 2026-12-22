# M59 slice 2 real evidence: fingerprint stage in the supervision loop (#404)

Measured 2026-12-22 against main `5c772d7` (slice 1, PR #405).
Every number below comes from driving the real CLI —
`python3 bin/guardian_cycle.py` as separate OS processes with
the real host sampler (no injected `sample_fn`, no in-process
calls) — and reading the persisted registry, hook log, report
and state files back afterwards. A driver script spawned the
CLI and asserted each item (`PASS`/`FAIL` per check, 37 checks,
37 passed, driver exit 0); it is reproduced in the appendix.
Nothing is estimated; no host-identifying information is
included.

## Environment and setup

- Commit `5c772d79f12dec8bcaf7916deb99948ba2c1694a`, Python
  3.12.3, Linux x86_64.
- Subject `resource:m59-evidence-host` (`--subject` aligned with
  `--host-id m59-evidence-host`), state dir and registry under a
  temp directory, nothing committed from the run.
- Manual drain injected via `<state-dir>/drains.json`:
  `{"drains": ["resource:m59-evidence-host"]}`. `drained` is a
  hard pause state, so the decision is `pause_new` from the
  first cycle.
- Policy file `{"bad_threshold": 1, "good_threshold": 1,
  "cooldown_seconds": 0, "pause_states": []}`. The thresholds
  and cooldown make resolve observable in one cycle instead of
  after the default 300 s cooldown; `pause_states: []` isolates
  the drain from this host's real memory pressure — with the
  default soft-state policy the subject stayed `degraded`
  (mem warning) and kept pausing after the drain was cleared,
  which the first driver run measured directly (extra
  `degraded` episode registered, hook fired a second time for
  that distinct fingerprint). Hard states (`drained`/`down`)
  pause regardless of `pause_states`, so the drain path under
  test is unaffected.
- Real diagnosis hook script: reads the JSON context from
  stdin, appends `{"argv_fingerprint": ..., "context": ...}` as
  one line to a hook log; argv is
  `["python3", "diagnose_hook.py", "{fingerprint}", "<hook-log>"]`
  passed via `--fingerprint-hook-json`.
- No `--now` override: cycles ran on the real clock
  (`--loop --interval 1`), so `started_at`/`first_seen`/
  `last_seen` advance naturally between cycles.

## A. Drain injected: supervised loop, 3 cycles, hook exactly once

```
python3 bin/guardian_cycle.py --state-dir <state> \
  --subject resource:m59-evidence-host --host-id m59-evidence-host \
  --policy <policy.json> --fingerprint-registry <registry.json> \
  --fingerprint-hook-json '["python3","<diagnose_hook.py>","{fingerprint}","<hook-log>"]' \
  --loop --max-cycles 3 --interval 1
# exit 0; supervisor status ok, cycles_ok 3, cycles_failed 0
```

| cycle | decision | stages | fingerprint counts (new/repeat/diagnosis_done/unresolved_total) |
|---|---|---|---|
| 0 | `pause_new` | sample, inventory, observe, admission, **fingerprint**, persist | 1 / 0 / 1 / 1 |
| 1 | `pause_new` | same | 0 / 1 / 0 / 1 |
| 2 | `pause_new` | same | 0 / 1 / 0 / 1 |

`repeat` is a per-scan count (decisions in this scan that were
already registered), so it reads 0 → 1 → 1; the cumulative
counter is the registry entry's `seen_count`. Read back after
the loop:

- hook log lines: **1** — the one-shot diagnosis hook fired
  exactly once across the 3 supervised cycles, with argv
  fingerprint `b4f11c15c683f9b8` and stdin context
  `{"episode": 1, "fingerprint": "b4f11c15c683f9b8",
  "seen_count": 1, "state": "drained",
  "subject": "resource:m59-evidence-host", ...}`.
- registry entries: **1**; entry `seen_count` **3** (one per
  cycle), `episode` **1**, `status` `unresolved`,
  `diagnosis.status` **`done`** (exit_code 0),
  `first_seen` 1797903317.096434 → `last_seen`
  1797903319.641216 (advances with the real clock).

## B. Drain cleared: allow, episode resolves, hook not re-fired

`drains.json` rewritten to `{"drains": []}`, then the same
command with `--once` (exit 0):

- decision **`allow`**; fingerprint counts `allow: 1`,
  `resolved: 1`, `unresolved_total: 0`, `new: 0`, `repeat: 0`.
- registry entry read back: `status` **`resolved`**,
  `resolved_at` 1797903319.97948, `seen_count` still 3,
  `episode` still 1, `diagnosis.status` still `done`.
- hook log lines: still **1**.

State files after B (baseline for scenario C):
`admission-state.json` sha256
`237752385a4e7212f7f07e35cd39278c7bc1276f63e6b031ed7a01e48e2b17dc`,
`snapshot.json` sha256
`9ebee5e4bd578842a46aa8b9652d1dfcd67a049c5956bfddca4a4a42c54a646b`.

## C. Corrupt registry: cycle fails closed, prior state retained

Drain re-injected, registry overwritten with the corrupt bytes
`{not json: m59-evidence-corrupt` (sha256
`a28a2e4351e84dcaeffbbafbd6fbfad8cc95019f35787ffc44cd181503d087d3`),
then the same command with `--once`:

- exit code **1**; cycle `status: failed`,
  `failed_stage: fingerprint`, error
  `RegistryError: fingerprint registry is unreadable/corrupt
  (...); refusing to overwrite it`.
- stages stop at fingerprint (no persist stage ran); the cycle
  report carries no `fingerprint` summary key, and the
  on-disk `report.json` also records
  `failed_stage: fingerprint`.
- `admission-state.json` and `snapshot.json` sha256 after the
  failed cycle are byte-identical to the scenario-B baseline
  above — persist never ran, prior admission state retained.
- corrupt registry bytes unchanged (same sha256); hook log
  still **1** line.

## D. Default unchanged: no registry, no fingerprint stage or key

Fresh state dir with the drain injected, same command minus
`--fingerprint-registry`/`--fingerprint-hook-json`, `--once`
(exit 0):

- stages exactly `sample, inventory, observe, admission,
  persist` — no fingerprint stage.
- report has **no `fingerprint` key** (keys: cycle_index,
  decision_counts, decisions, drains, duration_s, error,
  failed_stage, finished_at, schema, snapshot, stages,
  started_at, status, subjects).
- the drain still produces `pause_new` — admission behaviour
  itself is untouched.

## Tests (one combined run)

`python3 -m unittest tests.test_guardian_cycle_fingerprint
tests.test_guardian_cycle tests.test_guardian_fingerprint`
→ **110 tests, OK**, 0.662 s.

## Acceptance against epic #402

1. **Opt-in wiring, default unchanged** — §A: with
   `--fingerprint-registry`, every supervised cycle ran the
   fingerprint stage between admission and persist on that
   cycle's own decisions (counts above, `seen_count` 3 after
   3 cycles); §D: without it, stage list and report keys are
   the pre-M59 set and the pause still happens.
2. **Passthrough config, fail loud** — the diagnosis hook JSON
   argv was passed through the cycle CLI in §A–C and executed
   with `{fingerprint}` substituted (hook log argv matches the
   registry fingerprint). Passthrough-without-registry and
   illegal values exiting 2 are covered by slice-1
   `ConfigValidationTests` (in the 110-test run above); not
   re-run as real processes here.
3. **Fail-closed** — §C: corrupt registry → exit 1,
   `failed_stage=fingerprint`, report on disk, admission
   state/snapshot byte-identical to before, registry bytes
   not overwritten.
4. **Explicit stage timeout budget** — slice-1
   `StageBudgetTests` (budget = stage_timeout + lock timeout
   + diagnosis timeout; 100 s hook inside a 135 s budget not
   killed, 136 s fails closed), in the 110-test run above.
   Not exercised with a real long-running hook in this
   evidence run.
5. **Report visibility** — §A/§B: enabled reports carry the
   fingerprint counts summary each cycle (table above);
   §D: disabled report has no `fingerprint` key.
6. **Real evidence in docs/ + CI green** — this file:
   real-CLI supervised multi-cycle run, hook exactly once,
   repeat without re-trigger, resolve on drain clear,
   corrupt-registry fail-closed with byte-identical prior
   state. This PR's CI result is recorded in the PR body.
7. **No contract changes** — slice 1 only added optional
   `--fingerprint-*` flags; no subcommand signature, SKILL
   contract, `OPENSWARM_*` variable, CLI name or bin path
   changed, and the registry entry read back in §A/§B has the
   same M55–M58 fields (subject/state/reason/fingerprint/
   episode/seen_count/first_seen/last_seen/status/
   resolved_at/diagnosis).

## Appendix: driver structure (as run)

The driver only spawns the real CLI (`subprocess.run` on
`bin/guardian_cycle.py`) and reads persisted files back;
temp files lived outside the repo and were not committed.

```python
# setup: state dir + drains.json {"drains": ["resource:<host>"]},
# policy.json (thresholds 1/1, cooldown 0, pause_states []),
# diagnose_hook.py (stdin context -> append one JSON line to log)
# A: CLI --loop --max-cycles 3 --interval 1 with registry+hook;
#    assert exit 0, per-cycle stages/decision/counts, hook log
#    == 1 line, registry seen_count == 3, episode 1, done.
# B: drains.json -> {"drains": []}; CLI --once; assert allow,
#    resolved == 1, entry resolved, hook log still 1;
#    sha256 admission-state.json + snapshot.json.
# C: re-drain; registry <- corrupt bytes (sha256 recorded);
#    CLI --once; assert exit 1, failed_stage fingerprint,
#    state/snapshot/registry bytes unchanged, hook still 1.
# D: fresh state dir, drain, CLI --once without registry;
#    assert no fingerprint stage, no fingerprint report key.
# print PASS/FAIL per check; SUMMARY checks=37 passed=37 failed=0
```
