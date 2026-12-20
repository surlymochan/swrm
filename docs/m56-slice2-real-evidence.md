# M56 slice 2 real evidence: reopen-cooldown flap damping (#389)

Measured 2026-12-20 against the slice-1 code merged in PR #390
(main `1332c3c`). All numbers below are read back from the actual
scan summaries, the persisted registry file after each scan, and
the hook's own call log; nothing is estimated. No host-identifying
information is included.

## Setup (real base, one injected flapping subject)

1. Ran one real guardian cycle:
   `python3 bin/guardian_cycle.py --state-dir <tmp> --once --subject resource:local-host`
   → exit 0, cycle `status: ok`, `decision_counts: {allow: 0, pause_new: 1}`
   (the real host subject was `down` — memory pressure critical —
   so admission held `pause_new`; fingerprint `d977aef88d7c3c32`).
2. Each scan input was that real cycle report's `decisions` list
   plus one injected subject, `lane:evidence-lane`
   (fingerprint `b8f3cfe3f26590cf`), alternating
   `pause_new`/`down` and `allow`/`ok` to simulate flapping.
3. Scans ran with `--reopen-cooldown-seconds 600`, a counting
   diagnosis hook (argv `[python3, count_hook.py]`, context JSON
   on stdin, appends each invocation to a call log), and injected
   `--now` offsets from the real cycle's `finished_at` (t0).

## Measured sequence (injected lane; registry read back after each scan)

| step | offset | injected | new | flap | resolved | diagnosis | hook calls (cum.) | episode | seen_count | flap_count | status |
|---|---|---|---|---|---|---|---|---|---|---|---|
| scan 1 | t0 | pause_new | 2* | 0 | 0 | done (ep 1) | 2* | 1 | 1 | 0 | unresolved |
| scan 2 | t0+60 | allow | 0 | 0 | 1 | — | 2 | 1 | 1 | 0 | resolved |
| scan 3 | t0+360 | pause_new | 0 | 1 | 0 | — | 2 | 1 | 2 | 1 | unresolved |
| scan 4 | t0+420 | allow | 0 | 0 | 1 | — | 2 | 1 | 2 | 1 | resolved |
| scan 5 | t0+1021 | pause_new | 1 | 0 | 0 | done (ep 2) | 3 | 2 | 1 | 1 | unresolved |

\* Scan 1 `new: 2` / 2 hook calls = the real host subject plus the
injected lane, each opening episode 1. The real host decision was
replayed unchanged in every scan and counted as `repeat` from
scan 2 on (`seen_count` 5 at the end, episode 1, never resolved).

Every scan exited 0; `malformed: 0` and `diagnosis_failed: 0`
throughout.

- Scan 3 is 300 s after the scan-2 resolve — inside the 600 s
  cooldown: `flap: 1`, `new: 0`, same episode 1, `seen_count`
  continued 1 → 2, `flap_count: 1`, `last_flap_at` = t0+360,
  `resolved_at` cleared, and **no diagnosis re-trigger**
  (hook total stayed 2).
- Scan 5 is 601 s after the scan-4 resolve — outside the
  cooldown: `new: 1`, `flap: 0`, new episode 2, `seen_count`
  reset to 1, `flap_count` retained at 1, diagnosis fired
  exactly once more (hook total 3).

## Independent readback

- Hook call log: exactly 3 lines — lane episode 1, real-host
  episode 1, lane episode 2 (all `seen_count: 1`). No line for
  the scan-3 flap, the resolves, or the real-host repeats.
- Final registry (read back from disk): exactly 2 entries. Lane
  `b8f3cfe3f26590cf`: episode 2, `seen_count: 1`, `flap_count: 1`,
  `last_flap_at` = t0+360, status `unresolved`,
  `diagnosis: {status: done, exit_code: 0, output_truncated: false,
  digest: ff9de8306b39…}`. Real host `d977aef88d7c3c32`:
  episode 1, `seen_count: 5`, `flap_count: 0`, unresolved.

## What this proves

- Flapping inside the reopen cooldown restores the same episode
  (number unchanged, `seen_count` keeps counting, flap recorded)
  and does not re-burn the one-shot diagnosis — the M55
  one-shot guarantee can no longer be bypassed by pause/allow
  oscillation.
- Reappearance after the cooldown opens a new episode and may
  fire the diagnosis exactly once more.
- Admission decisions were never altered: the real host
  `pause_new` registered/repeated exactly as decided.
