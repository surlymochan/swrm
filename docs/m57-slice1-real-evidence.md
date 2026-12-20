# M57 slice 1 real evidence: resolved retention/GC + tombstones (#393)

Measured 2026-12-21 against the slice-1 code on branch
`feat/m57-slice1-retention-393` (base main `0f6a1c2`, v0.4.75).
All numbers below are read back from the actual scan summaries,
the persisted registry file after each scan, and the hook's own
call log; nothing is estimated. No host-identifying information
is included.

## Setup (real base, two injected subjects)

1. Ran one real guardian cycle:
   `python3 bin/guardian_cycle.py --state-dir <tmp> --once --subject resource:local-host`
   → exit 0, cycle `status: ok`,
   `decision_counts: {allow: 1, pause_new: 0}` (the real host
   subject was `ok` this time, so admission allowed; the real
   decision was replayed unchanged in every scan and never
   registered).
2. Each scan input was that real cycle report's `decisions` list
   plus injected subjects: `lane:evidence-lane` (fingerprint
   `b8f3cfe3f26590cf`, flaps then resolves) and
   `lane:evidence-lane-b` (fingerprint `f4db69311e4c3f20`,
   `pause_new`/`down` in every scan, never resolves).
3. Scans ran with `--reopen-cooldown-seconds 600`,
   `--resolved-retention-seconds 3600`, a counting diagnosis hook
   (argv `[python3, count_hook.py]`, context JSON on stdin,
   appends each invocation to a call log), and injected `--now`
   offsets from the real cycle's `finished_at` (t0).

## Measured sequence (registry read back after each scan)

| step | offset | lane A | new | flap | resolved | pruned | tombstones | hook calls (cum.) | A episode | A seen | A flap_count | entries | registry bytes |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| scan 1 | t0 | pause_new | 2 | 0 | 0 | 0 | 0 | 2 | 1 | 1 | 0 | 2 | 1421 |
| scan 2 | t0+60 | allow | 0 | 0 | 1 | 0 | 0 | 2 | 1 | 1 | 0 | 2 | 1432 |
| scan 3 | t0+360 | pause_new | 0 | 1 | 0 | 0 | 0 | 2 | 1 | 2 | 1 | 2 | 1434 |
| scan 4 | t0+420 | allow | 0 | 0 | 1 | 0 | 0 | 2 | 1 | 2 | 1 | 2 | 1445 |
| scan 5 | t0+4020 | — | 0 | 0 | 0 | 0 | 0 | 2 | 1 | 2 | 1 | 2 | 1445 |
| scan 6 | t0+4021 | — | 0 | 0 | 0 | 1 | 1 | 2 | — | — | — | 1 | 993 |
| scan 7 | t0+4100 | pause_new | 1 | 0 | 0 | 0 | 0 | 3 | 2 | 1 | 1 | 2 | 1434 |

Every scan exited 0; `malformed: 0` and `diagnosis_failed: 0`
throughout. Lane B counted as `repeat` from scan 2 on
(`seen_count` 7 at the end, episode 1, never resolved, never
pruned).

- Scan 3 is 300 s after the scan-2 resolve — inside the 600 s
  cooldown: M56 flap damping unchanged (`flap: 1`, same episode,
  no diagnosis re-trigger, hook total stayed 2).
- Scan 5 is exactly 3600 s after the scan-4 resolve — the
  retention boundary: `pruned: 0`, lane A's resolved entry kept.
- Scan 6 is 3601 s after that resolve — past retention:
  `pruned: 1`, `tombstones_total: 1`, lane A's entry replaced by
  a tombstone, registry file shrank 1445 → 993 bytes. Lane B's
  unresolved entry was not pruned.
- Scan 7 lane A reappears: `new: 1`, **episode 2** (continued
  from the tombstone, not reset to 1), `seen_count` reset to 1,
  `flap_count` retained at 1 with `last_flap_at` = t0+360,
  tombstone consumed (`tombstones_total: 0`), and the diagnosis
  hook fired exactly once for the new episode (hook total 3).

## Independent readback

- Hook call log: exactly 3 lines — lane A episode 1, lane B
  episode 1, lane A episode 2 (all `seen_count: 1`). No line for
  the scan-3 flap, the resolves, the prune, or lane B repeats.
- Final registry (read back from disk): exactly 2 entries, empty
  `tombstones`. Lane A `b8f3cfe3f26590cf`: episode 2,
  `seen_count: 1`, `flap_count: 1`, `last_flap_at` = t0+360,
  status `unresolved`, `diagnosis: {status: done, exit_code: 0,
  output_truncated: false, digest: d82c8d5e136e4f1b…}`. Lane B
  `f4db69311e4c3f20`: episode 1, `seen_count: 7`,
  `flap_count: 0`, unresolved.

## What this proves

- Long-resolved fingerprint entries no longer accumulate
  forever: past the opt-in retention they prune to a compact
  tombstone and the registry file measurably shrinks.
- Pruning is safe for the M55/M56 guarantees: episode numbering
  and flap history survive in the tombstone, reappearance opens
  the next episode (not episode 1) and fires the one-shot
  diagnosis exactly once for that episode; unresolved entries
  are never pruned.
- Admission decisions were never altered: the real host `allow`
  was never registered, and both injected subjects registered /
  repeated / resolved exactly as decided.
