# M57 slice 2 real evidence: mixed prune/retain + tombstone cap (#394)

Measured 2026-12-21 against main `8424ff5` (slice 1, PR #395).
All numbers below are read back from the actual scan summaries,
the persisted registry file after each scan, and the hook's own
call log; nothing is estimated. No host-identifying information
is included.

## Setup (real base, five injected subjects, seeded tombstones)

1. Ran one real guardian cycle:
   `python3 bin/guardian_cycle.py --state-dir <tmp> --once --subject resource:local-host`
   → exit 0, cycle `status: ok`,
   `decision_counts: {allow: 0, pause_new: 1}`. This time the real
   host subject was `pause_new`/`down`, so it registered as an
   unresolved entry and was replayed unchanged in every scan
   (never resolved, never pruned, `seen_count` 6 at the end).
2. Each scan input was that real cycle report's `decisions` list
   plus injected subjects, all `pause_new`/`down` with the same
   reason: `lane:m57-expired-a` (`cf6dcdb5bd054804`) and
   `lane:m57-expired-b` (`047beac0820da19f`), resolved early and
   left to expire; `lane:m57-unresolved` (`2f100419baf6f11d`),
   never resolves; `lane:m57-fresh` (`526d818f3b98febd`),
   resolved late (unexpired at prune time);
   `lane:m57-no-resolved-at` (`7a814e9eadf1abfe`), resolved
   early, then its registry entry was edited in the file to
   `resolved_at: null` (simulating a legacy/pre-M57 entry).
3. Scans ran with `--reopen-cooldown-seconds 600`,
   `--resolved-retention-seconds 3600`, a counting diagnosis
   hook, and injected `--now` offsets from the real cycle's
   `finished_at` (t0).
4. Just before the prune scan, 9,999 tombstones were seeded
   directly into the registry file (disclosed injection, to
   exercise the real `MAX_TOMBSTONES = 10000` cap without
   10,000 prune cycles): 9,998 synthetic fingerprints with
   staggered `pruned_at` (t0-99999 … t0-2), plus the oldest one
   (pruned_at t0-100000) belonging to a real subject
   `lane:m57-evicted` (`bbd8f6f7d1b2a1ff`, episode 7,
   flap_count 2). Seeded registry size: 2,203,911 bytes.

## Measured sequence (registry read back after each scan)

| step | offset | new | repeat | resolved | pruned | tombstones | entries | hook calls (cum.) | registry bytes |
|---|---|---|---|---|---|---|---|---|---|
| scan 1 | t0 | 6 | 0 | 0 | 0 | 0 | 6 | 6 | 4090 |
| scan 2 | t0+60 | 0 | 3 | 3 | 0 | 0 | 6 | 6 | 4120 |
| scan 3 | t0+600 | 0 | 2 | 1 | 0 | 0 | 6 | 6 | 4118 |
| scan 4 | t0+3721 | 0 | 2 | 0 | 2 | 10000 | 4 | 6 | 2202776 |
| scan 5 | t0+3800 | 2 | 2 | 0 | 0 | 9999 | 6 | 8 | 2203878 |
| scan 6 | t0+3860 | 0 | 4 | 0 | 0 | 9999 | 6 | 8 | 2203878 |

Every scan exited 0; `malformed: 0` and `diagnosis_failed: 0`
throughout. Scan-1 `new: 6` is the five injected subjects plus
the real host subject; the hook fired once per subject
(episode 1, `seen_count: 1`).

- Scan 2 resolved expired-a, expired-b and no-resolved-at
  (`resolved: 3`); scan 3 resolved fresh (`resolved: 1`).
- Scan 4 is the mixed prune scan. expired-a/b were resolved
  3661 s earlier (> 3600 retention): `pruned: 2`, exactly
  fingerprints `047beac0820da19f` and `cf6dcdb5bd054804`, each
  tombstone read back with episode 1, flap_count 0,
  resolved_at t0+60, pruned_at t0+3721. Retained in the same
  scan, read back from the file (4 entries): `lane:m57-unresolved`
  and the real host subject (both unresolved, `seen_count` 4),
  `lane:m57-fresh` (resolved 3121 s earlier, unexpired), and
  `lane:m57-no-resolved-at` (resolved, `resolved_at: null`,
  fail-safe kept).
- Cap eviction in the same scan: 9,999 seeded + 2 pruned =
  10,001 > `MAX_TOMBSTONES` 10,000, so exactly 1 tombstone was
  evicted — the oldest. Read back: `tombstones_total: 10000`,
  the `lane:m57-evicted` tombstone (pruned_at t0-100000) is
  absent, the second-oldest (pruned_at t0-99999) is present and
  is the minimum `pruned_at` remaining, and both newly pruned
  tombstones are present.
- Scan 5: expired-a reappears → `new`, **episode 2** (continued
  from its tombstone), tombstone consumed
  (`tombstones_total: 9999`), hook +1. `lane:m57-evicted`
  reappears → `new`, **episode 1**: its tombstone was evicted
  at the cap, so episode continuity is lost exactly as the
  documented cap trade-off states (only after 10,000 newer
  tombstones), hook +1. Hook cumulative 6 → 8, i.e. exactly
  once per new episode.
- Scan 6 repeats both: `repeat: 4`, hook cumulative stays 8 —
  no re-fire.

## Independent readback

- Hook call log: exactly 8 lines — the six scan-1 subjects at
  episode 1, then `lane:m57-evicted` episode 1 and
  `lane:m57-expired-a` episode 2 (both `seen_count: 1`). No
  line for any resolve, prune, eviction or repeat.
- Final registry: 6 entries (expired-a episode 2 unresolved,
  evicted episode 1 unresolved, unresolved + real host
  unresolved `seen_count` 6, fresh resolved, no-resolved-at
  resolved with `resolved_at: null`), 9,999 tombstones.

## Acceptance spot checks (CLI, scratch registry)

- Default retention 0: scan exit 0, summary has no `pruned`
  key and no `counts.pruned`/`counts.tombstones_total`, and
  the written registry has no `tombstones` key.
- Illegal combination `--reopen-cooldown-seconds 600
  --resolved-retention-seconds 600`: exit 2
  ("resolved retention (600 s) must be greater than the reopen
  cooldown (600 s)…") and the registry file's sha256 was
  unchanged (no write).

## Acceptance against epic #392

1. Default 0 = M56 behaviour: spot check above (no prune
   fields, no `tombstones` key); existing tests green
   (`tests.test_guardian_fingerprint`, 58 tests, one run, OK).
2. Retention prune + summary fields; unresolved never pruned;
   missing `resolved_at` fail-safe: scan 4 above (pruned 2,
   retained unresolved ×2 / fresh resolved / null-resolved_at
   in the same scan), plus slice-1 boundary evidence.
3. Tombstone reappearance continues episode, flap history
   kept, hook exactly once: scan 5/6 above (episode 2, hook
   +1, no re-fire on repeat), plus slice-1 flap-history
   evidence.
4. Guardrails: illegal retention/cooldown fail loud with no
   write (spot check above; value matrix in tests);
   tombstone cap evicts oldest (scan 4: 10,001 → 10,000,
   oldest gone, second-oldest kept); pre-M57 registry loads
   and malformed tombstone fails loud (tests).
5. Real evidence: slice-1 doc (prune → tombstone → reappear)
   plus this doc (mixed multi-subject + real-cap eviction),
   all numbers read back, none estimated. Seeded/injected
   parts are disclosed in Setup.
6. No subcommand signature / SKILL contract / `OPENSWARM_*`
   variable / functional-identifier changes in either slice
   (diff is `bin/guardian_fingerprint.py`, its tests, and
   evidence docs). CI-green merge and the milestone release
   (annotated tag + GitHub Release) are for the main round
   after review; not done in this slice.

## What this proves

- One prune scan over a mixed registry prunes exactly the
  expired resolved entries and retains every protected
  category (unresolved, unexpired resolved, missing
  `resolved_at`) at the same time.
- The tombstone cap holds at the real bound (10,000) and
  evicts strictly the oldest `pruned_at`; continuity loss is
  confined to the evicted fingerprint and is measurable
  (episode restarts at 1), while non-evicted tombstones still
  continue episode numbering with the diagnosis hook firing
  exactly once per new episode.
