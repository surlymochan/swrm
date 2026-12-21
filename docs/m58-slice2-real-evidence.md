# M58 slice 2 real evidence: cross-process registry lock (#400)

Measured 2026-12-22 against main `b8ddb29` (slice 1, PR #399;
main CI run 50812741876 success). Every number below comes from
driving the real CLI — `python3 bin/guardian_fingerprint.py scan`
as separate OS processes — and reading the persisted registry
files and the hook's own log back afterwards. Nothing is
estimated; no host-identifying information is included.

## Setup

- One decisions file with a single `pause_new`/`down` decision
  for subject `lane:m58-evidence` (fingerprint
  `e5860c4bbc596c6b`), reused by every scan below.
- Counting diagnosis hook: appends one line to a hook log, then
  sleeps 0.5 s, so the first scan holds the registry lock long
  enough for the peer process to genuinely contend.
- Slow diagnosis hook: writes its pid to a marker file, then
  sleeps 30 s (used to hold the lock for the timeout and kill
  scenarios).
- The driver script is reproduced in the appendix; it spawns
  real CLI subprocesses only (no internal function calls).

## 1+2. Concurrent dual-process scans: exact count, hook once

Two worker processes started simultaneously; each ran the real
CLI scan 25 times in sequence against the same registry, with
the counting hook configured on every scan.

| measure | value |
|---|---|
| worker processes | 2 |
| CLI scans per worker | 25 |
| total scans | 50 |
| worker exit codes | 0, 0 (`worker done fails=0` ×2) |
| wall time | 4.04 s |
| registry entries (read back) | 1 |
| `seen_count` (read back) | **50** |
| `episode` | 1 |
| `diagnosis.status` | `done` |
| hook log lines | **1** |
| registry size | 683 bytes |

50 scans in, `seen_count` exactly 50: no lost update under
contention. The one-shot diagnosis hook fired exactly once for
the single episode even though both processes raced to register
it and every one of the 50 scans carried the hook argv.

Independent readback (separate process, after the run):
`reg-concurrent.json` → `[('lane:m58-evidence', 50, 1, 'done')]`,
hook log = 1 line.

## 3a. Lock held: bounded wait, exit 2, nothing written

A first scan with the slow hook held the lock (marker file
observed, hook sleeping). A second real CLI scan against the
same registry with `--lock-timeout-seconds 1`:

- exit code **2** after **1.21 s** (the 1 s bound plus process
  start), stderr:
  `guardian_fingerprint: fingerprint registry lock <registry>.lock is held by another process and was not released within 1 s; refusing to scan unlocked (nothing written)`
- registry sha256 before = after =
  `23ad34f2928532ddc7b275e3140b378b1c887b20c63bc43c20430b4b6ad895ec`
  — byte-identical, nothing written.
- After the slow hook was killed, the lock-holding scan itself
  finished with exit 0 (hook failure recorded, scan unaffected).

## 3b. Lock holder killed: lock taken over, no stale deadlock

A scan with the slow hook was started on a fresh registry; once
the marker appeared, the registry on disk already showed the
pre-hook persist (`seen_count: 1`, `diagnosis.status: running`).
The lock-holding CLI process was then killed with SIGKILL
(exit −9) while its hook child was still sleeping. A follow-up
real CLI scan with `--lock-timeout-seconds 2`:

- exit code **0** in **0.12 s** — the OS released the flock when
  the holder died; the still-sleeping hook child did not keep
  the lock alive (non-inheritable fd + `close_fds`).
- summary: `repeat: 1`, `new: 0`, `diagnosis: []` — the
  interrupted episode was not re-registered and the hook was
  not re-fired.
- registry read back: `seen_count: 2`, `episode: 1`,
  `diagnosis.status: running` (at-most-once preserved across
  the crash, exactly as designed).

## Tests (one combined run)

`python3 -m unittest tests.test_m58_slice1 tests.test_guardian_fingerprint`
→ **62 tests, OK** (4 slice-1 lock tests + 58 fingerprint
tests), 1.105 s. Slice-1 tests:
`test_concurrent_processes_exact_count_and_hook_once`,
`test_lock_held_timeout_fails_loud_and_writes_nothing`,
`test_single_process_regression_and_format_unchanged`,
`test_illegal_lock_timeout_and_corrupt_registry_release`.

## Acceptance against epic #397

1. **Whole scan serialized under the sidecar lock; concurrent
   scanners lose no update** — §1: 2 processes × 25 real CLI
   scans, `seen_count` read back exactly 50/50, both workers
   exit 0; plus slice-1
   `test_concurrent_processes_exact_count_and_hook_once`.
2. **Hook at-most-once under concurrency** — §1: hook log
   exactly 1 line across 50 racing scans, `diagnosis.status:
   done`; §3b: after SIGKILL mid-hook the takeover scan did
   not re-fire (`diagnosis: []`, status stays `running`).
3. **Bounded wait, fail loud, crash takeover** — §3a: exit 2
   at the 1 s bound, registry sha256 unchanged; §3b: SIGKILL
   of the holder, next scan exit 0 in 0.12 s, no stale lock.
4. **Default behaviour unchanged** — slice-1
   `test_single_process_regression_and_format_unchanged` and
   the 58 pre-existing fingerprint tests pass unmodified
   (62-test run above); registry format unchanged (same
   entry fields read back in §1/§3b); no existing subcommand
   signature, SKILL contract, or `OPENSWARM_*` variable
   changed — slice 1 only added the optional
   `--lock-timeout-seconds` flag (default 10 s).
5. **Cross-platform + CI green** — `_flock` in
   `bin/guardian_fingerprint.py` mirrors the `bin/openswarm`
   pattern (`fcntl.flock` on POSIX, `msvcrt.locking` on
   Windows, contention normalised to `BlockingIOError`);
   main CI run 50812741876 on `b8ddb29` success (all ten
   checks), this PR's CI result recorded in the PR body.
6. **Real evidence in docs/** — this file: dual-process
   real-CLI runs with exact `seen_count`, hook-once count,
   lock-timeout exit 2 with unchanged sha256, and kill
   takeover, all read back from the persisted files.

## Appendix: driver script (as run)

The driver only spawns the real CLI; `ROOT` pointed at the
checkout at `b8ddb29`. Key structure:

```python
CLI = [sys.executable, "bin/guardian_fingerprint.py", "scan"]
# decisions.json: one pause_new/down decision, lane:m58-evidence
# count_hook.py: append 'ran\n' to hook log; sleep 0.5
# slow_hook.py:  write pid marker; sleep 30

# 1+2: two workers, each 25 sequential real CLI scans, same
# registry, counting hook on every scan; then read registry
# file + hook log back and report seen_count / hook lines.

# 3a: start scan with slow hook, wait for marker, sha256 the
# registry, run second scan --lock-timeout-seconds 1, record
# exit code / elapsed / stderr, sha256 again.

# 3b: start scan with slow hook on a fresh registry, wait for
# marker, read registry (running persist), SIGKILL the CLI
# process, run follow-up scan --lock-timeout-seconds 2,
# record exit / elapsed / summary, read registry back.
```

Raw driver output (paths trimmed):

```json
{"concurrent": {"diagnosis_status": "done", "elapsed_s": 4.04,
  "entries": 1, "episode": 1, "hook_invocations": 1,
  "registry_bytes": 683, "scans_per_worker": 25,
  "seen_count": 50, "total_scans": 50,
  "worker_exit_codes": [0, 0], "workers": 2},
 "kill_takeover": {"diagnosis_after": "running",
  "diagnosis_before_kill": "running", "seen_count_after": 2,
  "seen_count_before_kill": 1, "takeover_elapsed_s": 0.12,
  "takeover_scan_exit": 0, "victim_exit": -9},
 "lock_timeout": {"elapsed_s": 1.21, "registry_unchanged": true,
  "second_scan_exit": 2}}
```
