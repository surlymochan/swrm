# M53 slice 2 real evidence: guardian single-cycle pipeline (#374)

Date: 2026-12-19 (Asia/Singapore). Real local runs of
`bin/guardian_cycle.py` (sample -> inventory -> observe -> admission)
with real host sampling, in an isolated state directory outside the
repo (`mktemp -d`), default subject `resource:local-host` (the
built-in host id, never the hostname). No hostname, address, private
path, or credential is recorded here; paths below are placeholders
and host values are percentages only.

Honest construction notes:

- Cycles 1-2 and the refresh cycles sampled the real host: 5 metrics
  sampled, 0 unavailable each cycle. Final observation percentages:
  cpu 5.94, mem 68.05, disk 52.34, load 28.28, swap 32.89 — all
  below the warn threshold (85), so the subject state was genuinely
  `ok` and every cycle decision was genuinely `allow`; nothing was
  tuned to force that outcome.
- The expired snapshot was constructed by taking the real snapshot
  the pipeline had just written and rewriting `generated_at` (and
  the subject `observed_at`) to one hour before the decision,
  keeping `state: "ok"` — simulating a stalled collector under the
  default `max_snapshot_age_seconds: 300`.
- Recovery hysteresis is real and was observed, not bypassed
  silently: under the default policy (`good_threshold: 2`,
  `cooldown_seconds: 300`) the first expired decision paused, and
  after refresh cycles the same admission state still read
  `pause_new` ("recovering: 1/2 good snapshots", then "cooldown
  until ...; still paused"), while a fresh admission state on the
  refreshed snapshot read `allow`. To observe the full same-state
  recovery to `allow` in one sitting, the chain in section 2 was
  then re-run with an explicit policy file containing exactly
  `{"cooldown_seconds": 2}`; `good_threshold` stayed at the default
  2, so two consecutive fresh cycles were still required.
- The lock in section 3 was constructed manually (see there); no
  second real cycle was running.

## 1. Two real cycles: snapshot advances, decisions match

```sh
guardian_cycle.py --state-dir <state-dir> --once   # cycle 1
sleep 3
guardian_cycle.py --state-dir <state-dir> --once   # cycle 2
```

Both exited 0 (`pause_new` would also exit 0; it did not occur).

Cycle 1 report (`report.json`, schema `guardian-cycle/1`): status
`ok`, duration 0.252111s; stages `sample` ok 0.250712s
(`metrics_sampled: 5`, `metrics_unavailable: 0`), `inventory` ok
0.000151s (discovered 1, already observed 1, placeholders 0),
`observe` ok 0.000053s, `admission` ok 0.000045s, `persist` ok
0.001114s (wrote observations/inventory/admission-state/snapshot).
Snapshot: `generated_at: 1797687114.973008`, `freshness: "fresh"`,
`age_seconds: 0.0`, `overall: "ok"`, `counts: {"ok": 1}`, subjects 1.
`decision_counts: {"allow": 1, "pause_new": 0}`; the single decision
for `resource:local-host`: `allow`, `snapshot_state: "ok"`,
`snapshot_freshness: "fresh"`, `effective_state: "ok"`, no reasons.

Cycle 2 report: status `ok`, duration 0.253306s; stages all `ok`
(sample 0.250812s, inventory 0.000518s, observe 0.00006s, admission
0.000103s, persist 0.001767s), same stage counts. Snapshot
`generated_at: 1797687118.311292` — strictly later than cycle 1 by
3.338284s — `freshness: "fresh"`, `overall: "ok"`,
`counts: {"ok": 1}`. `decision_counts: {"allow": 1, "pause_new": 0}`,
decision `allow`/`ok`/`fresh` as in cycle 1.

## 2. Expired snapshot -> refresh cycles -> recovery to allow

Expired snapshot placed in the state directory, then:

```sh
guardian_admission.py decide --snapshot <state-dir>/snapshot.json \
  --subject resource:local-host --state <adm-state.json> \
  --policy <policy-cooldown-2.json>
```

Exit 3. Decision `pause_new`, `snapshot_state: "ok"`,
`snapshot_freshness: "stale"`, `effective_state: "stale"`,
`snapshot_age_seconds: 3600.06`, `max_snapshot_age_seconds: 300`,
reasons: "snapshot_stale: age 3600s exceeds
max_snapshot_age_seconds 300; effective state stale (snapshot_state
ok preserved)" and "expired snapshot evidence pauses new assignments
immediately (fail-closed)".

One refresh cycle (`guardian_cycle.py --state-dir <state-dir> --once
--policy <policy-cooldown-2.json>`) exited 0: snapshot
`generated_at: 1797687189.160436`, `freshness: "fresh"`,
`overall: "ok"`, cycle `decision_counts: {"allow": 1,
"pause_new": 0}`. The same admission state file re-decided on the
refreshed snapshot still paused (exit 3): `pause_new`,
`snapshot_freshness: "fresh"`, `snapshot_age_seconds: 0.31`, reason
"recovering: 1/2 good snapshots; still paused" — freshness had
recovered (`stale` -> `fresh`) but hysteresis had not yet released.

After a second refresh cycle (exit 0, snapshot
`generated_at: 1797687192.546129`, `fresh`, cycle decision `allow`),
the same admission state file decided `allow` (exit 0):
`snapshot_state: "ok"`, `snapshot_freshness: "fresh"`,
`snapshot_age_seconds: 0.31`, `consecutive_good: 2`, reason
"recovered: 2 good snapshots, cooldown elapsed". End to end:
expired evidence paused new assignments fail-closed, the pipeline
refreshed the snapshot, and admission recovered to `allow` through
the normal good-threshold + cooldown path.

## 3. Lock overlap: real refusal, nothing written

Construction: a background `sleep 30` process was started and a
`cycle.lock` file was written manually into the state directory as
`{"pid": <that live pid>, "started_at": <now>, "token":
"evidence-manual-lock"}` — the same shape a running cycle writes.
Then `guardian_cycle.py --state-dir <state-dir> --once` exited 4
with stderr "guardian cycle already running for this state
directory (lock held by pid ...); refusing to overlap". The
`snapshot.json` and `report.json` sha256 hashes were identical
before and after the refused run; the refused cycle wrote nothing.
The holder process was then killed and the manual lock removed.

## Independent readback

A separate readback parsed only the raw `report.json` /
`snapshot.json` files saved after each of the four cycles above (no
guardian imports) and verified, for every pair: report
`snapshot.generated_at` equals snapshot `generated_at`; report
`overall`/`counts` equal the snapshot's (`ok` / `{"ok": 1}`); the
snapshot's single subject is `resource:local-host` with `state:
"ok"`, matching the report decision's `snapshot_state`; decision
`allow` with `decision_counts {"allow": 1, "pause_new": 0}`; stage
names exactly `sample, inventory, observe, admission, persist`, all
`ok`. The four `generated_at` values (1797687114.973008,
1797687118.311292, 1797687189.160436, 1797687192.546129) are
strictly increasing. Only new-assignment admission was gated
throughout; nothing in flight was dispatched or killed, and no
manual drain existed or was cleared.
