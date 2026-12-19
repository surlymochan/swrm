# M52 slice 2 real evidence: entry policy passthrough + timeline freshness (#370)

Date: 2026-12-19 (Asia/Singapore). Real local runs of `bin/openswarm`
(`run` and `batch`) plus `bin/guardian_timeline.py` over the ledger
those runs wrote, in an isolated `OPENSWARM_HOME` with the echo
evidence backend (the M41/M44 precedent: custom backend in
`backends.json`, routing `default_order: ["echo"]`, host verify
command `true`). No hostname, address, private path, or credential is
recorded here; scratch files lived outside the repo and paths below
are placeholders.

Honest construction notes:

- The snapshot is a guardian-observe-shaped JSON for subject
  `lane:lane-1` with `state: "ok"` and `generated_at` set one hour
  before the runs, simulating a stalled collector: the subject reads
  healthy, but the evidence is expired under the default
  `max_snapshot_age_seconds: 300`.
- Each step used its own admission state file, isolating the
  entry/policy effect from hysteresis/cooldown recovery (already
  evidenced in `docs/m52-slice1-real-evidence.md`).
- The relaxed policy file is exactly
  `{"max_snapshot_age_seconds": 7200}`.

## 1. `run` + expired snapshot: blocked, nothing dispatched

```sh
openswarm run --prompt "echo evidence task" --cwd <repo> --verify true \
  --skip-health-gate \
  --guardian-snapshot <snapshot-expired.json> \
  --guardian-subject lane:lane-1 \
  --guardian-state <gstate-run-expired.json>
```

Exit 2. Run `20261219-072007-95167e` ended `unroutable` (no exec
attempt). Its ledger `guardian_gate` record: `decision: "pause_new"`,
`snapshot_state: "ok"`, `snapshot_freshness: "stale"`,
`snapshot_age_seconds: 3604.1`, `max_snapshot_age_seconds: 300`.

## 2. `run` + same expired snapshot + relaxed policy: allowed

Same command plus `--guardian-policy <policy-relaxed.json>` (and a
fresh admission state file). Exit 0. Run `20261219-072011-56e663`
finished `done` on the echo backend, verify passed. Ledger
`guardian_gate`: `decision: "allow"`, `snapshot_state: "ok"`,
`snapshot_freshness: "fresh"`, `snapshot_age_seconds: 3604.7`,
`max_snapshot_age_seconds: 7200.0` — the custom limit reached the
decision at the entry layer; the identical snapshot that paused in
step 1 dispatched here.

## 3. `batch` + expired snapshot: card blocked, never launched

```sh
openswarm batch --repo project --cards <cards> --hosts local \
  --backend pi --verify true --no-health-gate \
  --guardian-snapshot <snapshot-expired.json> \
  --guardian-subject lane:lane-1 \
  --guardian-state <gstate-batch-expired.json>
```

Exit 1, card `one.md` finished `blocked`. Ledger entry
`batch-20261219-072013-8f820e-one.md` (`batch_guardian_gate: true`,
status `blocked`) carries `decision: "pause_new"`,
`snapshot_state: "ok"`, `snapshot_freshness: "stale"`,
`snapshot_age_seconds: 3606.8`, `max_snapshot_age_seconds: 300`. The
card was refused before launch; the named backend never ran.

## 4. Timeline over the real ledger

`guardian_timeline.py --ledger <OPENSWARM_HOME>/ledger.jsonl` exited
0: 3 guardian events, 1 subject (`lane:lane-1`), 3 notifications,
1 open episode. Freshness is explicit at every level:

- Notifications, in order: `pause_new`/`ok`/`stale` (age 3604.1,
  max 300), `allow`/`ok`/`fresh` (age 3604.7, max 7200.0),
  `pause_new`/`ok`/`stale` (age 3606.8, max 300) — the expired
  pauses and the relaxed-policy allow are distinct notifications,
  not folded together.
- Pause episodes: episode 1 closed by the allow (duration 0.62s,
  `snapshot_freshnesses: ["stale"]`, worst age 3604.1,
  `max_snapshot_age_seconds: [300]`); episode 2 (the batch block)
  still open, same freshness fields with worst age 3606.8.
- Subject latest fields: `latest_snapshot_freshness: "stale"`,
  `latest_snapshot_age_seconds: 3606.8`,
  `latest_max_snapshot_age_seconds: 300`.

## Independent readback

A separate readback parsed only the raw ledger JSONL (no guardian
imports) and found exactly the three `guardian_gate` records above,
field-for-field: `pause_new`/stale/3604.1/300 (run, unroutable),
`allow`/fresh/3604.7/7200.0 (run, done), `pause_new`/stale/3606.8/300
(batch, blocked). Only new-assignment admission was gated; nothing
in flight was touched and no manual drain existed or was cleared.
