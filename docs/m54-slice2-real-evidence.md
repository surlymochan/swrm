# M54 slice 2 real evidence: guardian continuous supervision (#379)

Date: 2026-12-20 (Asia/Singapore). Real local runs of
`bin/guardian_cycle.py --loop` (slice 1, PR #380, merge commit
`aec81f4`) with real host sampling in isolated state directories
outside the repo (`mktemp -d`), default subject
`resource:local-host` (built-in host id, never the hostname). No
hostname, address, private path, or credential is recorded here;
host values are percentages only.

Honest construction notes:

- All cycles sampled the real host (5 metrics, 0 unavailable).
  The host was genuinely memory-pressured during the run: final
  observation cpu 2.97, mem 96.95, disk 52.26, load 35.53,
  swap 41.85 (percent). Mem above the critical threshold (95)
  made the subject state genuinely `down` and every successful
  cycle decision genuinely `pause_new`; nothing was tuned to
  force that outcome, and `pause_new` cycles still exit 0.
- The injected failure was constructed: after cycle 0 completed,
  a corrupt `drains.json` (`{corrupt injected drains`) was
  written into the state directory by the evidence driver
  (polling `history.jsonl`), so cycle 1 failed at the `observe`
  stage reading drains. During the backoff wait the driver
  removed the corrupt file, so cycle 2 recovered. The sampling,
  supervision, backoff, ledger, and recovery are the real code
  paths; only the corrupt drains file was planted.
- Run B's stop file was created by the driver during the
  inter-cycle wait; the overlap attempt was a real second
  `--once` invocation against the running supervisor's state
  directory.

## 1. Four supervised cycles: injected failure, backoff, recovery

```sh
guardian_cycle.py --state-dir <state-dir> --loop --interval 3 \
  --max-cycles 4 --backoff-base 6 --backoff-max 30 \
  --max-consecutive-failures 3 --cpu-window 0.25
```

Exit 0, stderr empty. Supervisor payload: status `ok`,
stop_reason `completed`, cycles_run 4, cycles_ok 3,
cycles_failed 1. Cycle statuses `ok, failed, ok, ok`; durations
0.253057 / 0.251983 / 0.252825 / 0.253071s; decision counts
`pause_new: 1` on each ok cycle, none on the failed cycle.
Snapshot `generated_at` advanced on ok cycles only:
1797708904.381572, (failed cycle: none), 1797708913.889047,
1797708917.142696 — strictly increasing. The `snapshot.json`
sha256 after cycle 0 was byte-identical after the failed
cycle 1 (fail-closed persist preserved the last good snapshot),
and `cycle.lock` was released at exit.

History ledger (`history.jsonl`, 5 lines, schema
`guardian-history/1`): cycle entries at started_at
1797708904.381572 (ok, next_wait_s 3.0), 1797708907.63592
(failed, failed_stage `observe`, error `JSONDecodeError:
Expecting property name enclosed in double quotes: line 1
column 2 (char 1)`, consecutive_failures 1, next_wait_s 6.0 —
the backoff base, replacing the 3s interval),
1797708913.889047 (ok, consecutive_failures reset to 0,
next_wait_s 3.0), 1797708917.142696 (ok, next_wait_s null);
then a `supervisor_stop` record: reason `completed`,
cycles_run 4, cycles_ok 3, cycles_failed 1,
max_consecutive_failures 1. Measured cycle-start gaps were
3.254s, 6.253s, 3.254s — interval, backoff, interval, each plus
the ~0.25s cycle duration. The single failed cycle did not kill
the supervisor; it backed off once and recovered.

## 2. History summary readback

`guardian_cycle.py --state-dir <state-dir> --history-summary`
(read-only) returned: entries 5, cycles 4, cycles_ok 3,
cycles_failed 1, failures_by_stage `{"observe": 1}`,
max_consecutive_failures 1, total_duration_s 1.010936,
first_started_at 1797708904.381572, last_started_at
1797708917.142696, last_status `ok`, last_stop_reason
`completed`, supervisor_stops 1.

## 3. Lock overlap refusal + stop-file graceful stop

```sh
guardian_cycle.py --state-dir <state-dir-b> --loop --interval 30 \
  --max-cycles 10 --cpu-window 0.25   # background supervisor
guardian_cycle.py --state-dir <state-dir-b> --once   # overlap attempt
# then: create <state-dir-b>/stop during the wait
```

After cycle 0 (ok, 0.253513s, `pause_new: 1`), the overlapping
`--once` exited 4 with stderr "guardian cycle already running
for this state directory (lock held by pid ...); refusing to
overlap" and wrote nothing. Creating the stop file during the
30s inter-cycle wait stopped the supervisor in 0.053s (the wait
is interruptible, not slept through): exit 0, status `stopped`,
stop_reason `stop_requested`, cycles_run 1. Its ledger holds
the cycle entry plus a `supervisor_stop` record with reason
`stop_requested`; `cycle.lock` was released and the stop file
was left in place (never auto-cleared, by design).

## Independent readback

A separate check parsed only the saved ledger entries and
summary JSON (no guardian imports) and verified: summary cycle
counts equal the ledger's (4 / 3 ok / 1 failed),
failures_by_stage matches the failed entry's stage, planned
waits are exactly `[3.0, 6.0, 3.0, null]`, cycle start times are
strictly increasing with the failure gap at the 6s backoff, and
the three ok-cycle snapshot timestamps are strictly increasing.
Only new-assignment admission was gated throughout; nothing in
flight was dispatched or killed, and no manual drain existed
outside the injected corrupt file, which was removed by the
driver, not by the supervisor.
