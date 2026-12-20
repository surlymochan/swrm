# M55 slice 2 real evidence: one-shot diagnosis hook (#384)

Measured 2026-12-20 against the slice-2 code in this PR. All numbers
below are read back from the actual scan summaries, the persisted
registry file, and the hook's own call log; nothing is estimated.
No host-identifying information is included.

## Setup (real base, one injected subject)

1. Ran one real guardian cycle:
   `python3 bin/guardian_cycle.py --state-dir <tmp> --once --subject resource:local-host`
   → exit 0, cycle `status: ok`, `decision_counts: {allow: 1, pause_new: 0}`
   (the real host subject was `degraded` but below the pause
   threshold, so admission held `allow`).
2. Each scan input was that real cycle report's `decisions` list
   plus one injected subject, `lane:evidence-lane`, first as
   `pause_new`/`down`, later as `allow`/`ok` for recovery.
3. The diagnosis hook was a local counting script (argv
   `[python3, count_hook.py]`, context JSON on stdin) that appends
   each invocation's context to a call log and prints one line.
   Scans used `--diagnosis-hook-json` with injected `--now` values
   60 s apart.

## Measured sequence

| step | injected decision | new | repeat | resolved | diagnosis | hook calls (cumulative) | episode | seen_count | status |
|---|---|---|---|---|---|---|---|---|---|
| scan 1 | pause_new | 1 | 0 | 0 | done (ep 1) | 1 | 1 | 1 | unresolved |
| scan 2 | pause_new | 0 | 1 | 0 | — | 1 | 1 | 2 | unresolved |
| scan 3 | pause_new | 0 | 1 | 0 | — | 1 | 1 | 3 | unresolved |
| scan 4 | allow | 0 | 0 | 1 | — | 1 | 1 | 3 | resolved |
| scan 5 | pause_new | 1 | 0 | 0 | done (ep 2) | 2 | 2 | 1 | unresolved |
| scan 6 | pause_new | 0 | 1 | 0 | — | 2 | 2 | 2 | unresolved |

Every scan exited 0; `malformed: 0` and `diagnosis_failed: 0`
throughout. The real `resource:local-host` allow decision never
registered (registry held exactly 1 entry at every step).

## Independent readback

- Hook call log: exactly 2 lines, both for fingerprint
  `b8f3cfe3f26590cf` / `lane:evidence-lane` / `down` — episode 1
  (`seen_count: 1`) and episode 2 (`seen_count: 1`). No line for
  scans 2, 3, 4 or 6: repeat polls and recovery never re-fired.
- Final registry entry (read back from disk): fingerprint
  `b8f3cfe3f26590cf`, episode 2, `seen_count: 2`, status
  `unresolved`, `diagnosis: {status: done, exit_code: 0,
  output_truncated: false, digest: 841af6c21235…}`. Only the digest
  of the hook output is stored, not the output itself.

## What this proves

- One diagnosis run per new episode (scans 1 and 5), zero on repeat
  polls of the same episode (scans 2, 3, 6) — no notification /
  diagnosis storm.
- Recovery (`allow`) resolves the episode without firing the hook
  (scan 4); the same fingerprint reappearing afterwards is a new
  episode and may fire exactly once more (scan 5).
