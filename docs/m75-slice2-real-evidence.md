# M75 slice 2 real evidence: bounded recovery hook execution (#484)

Epic #482, slice 1 #483 (PR #485, merge `f436122`, CI run
51997202056 all 10 jobs green). Measured 2026-12-27
(Asia/Singapore) on merged main `f436122`, Python 3.12.3,
Linux x86_64. The driver only invokes the real CLI
(`bin/guardian_recovery_exec.py`) as subprocesses against
the merged main tree; hook side effects are verified from
marker files, executor peak RSS from `RUSAGE_CHILDREN`,
and ledger rows are re-read raw. The legacy comparison is
a throwaway script capturing the same spew hook the
pre-M75 way (`subprocess.run` with PIPE + text).

## Scenario and measured results

- Small-output control (D): hook prints `hello`; executed,
  tail `hello\n`, no `hook_output_truncated` / byte-count
  fields — result shape unchanged. Child maxrss baseline
  19,704 KB.
- Spew (A): hook writes 100 MiB stdout + 20 MiB stderr
  (interleaved) plus end markers. Executed in 0.26s;
  `stdout_bytes` 104,857,609 and `stderr_bytes` 20,971,526
  exact; tails are the last 500 chars ending in the
  markers; `hook_output_truncated` set on outcome and
  ledger row. Executor child maxrss 20,148 KB — within
  444 KB of the small-output baseline despite 120 MiB of
  hook output. The pre-M75 capture of the same hook peaked
  at 360,120 KB maxrss (~18x), holding the whole output
  in memory before tailing.
- Timeout reclaims the tree (B): hook spawns a grandchild
  that would write a marker after 2s, hook sleeps 30s,
  `timeout_s` 1. Executor returned in 1.13s with result
  `timeout`; 3.5s later the marker did not exist. (Pre-M75
  measurement on `628f543`: same shape, marker was written
  after the recorded timeout.)
- SIGTERM-ignoring hook (E): hook ignores SIGTERM and
  sleeps 30s, `timeout_s` 1. Result `timeout`, executor
  returned in 3.13s (timeout + 2s kill grace + drain),
  `ready` tail retained.
- Pipe-holding grandchild (C): hook spawns a grandchild
  sleeping 8s inheriting stdout, leader prints and exits.
  Executor returned in 1.23s with `executed` and the
  leader tail kept, instead of waiting for pipe EOF.

## Result

Driver checks: **15/15 PASS** on merged main.

## Acceptance mapping (epic #482)

1. Large output bounded — A above (exact byte counts,
   500-char tails, truncation marked, RSS flat vs
   baseline); small-output shape in D.
2. Dual-stream interleave — A above (100 MiB stdout with
   20 MiB stderr interleaved, no deadlock, 0.26s);
   chunk-alternating case in slice-1 unit tests.
3. Timeout tree reclamation — B/E above (grandchild never
   acted; SIGTERM-ignoring hook SIGKILLed within grace).
4. Pipe-holder — C above (1.23s bounded return, executed).
5. stdin DEVNULL, spawn failure, non-zero exit — slice-1
   unit tests (`test_stdin_is_devnull`,
   `test_nonzero_exit_and_spawn_failure_unchanged`); D
   above for the unchanged small-output shape.
6. Real evidence — this document, 15/15 driver checks;
   full suite via CI (slice-1 PR run 51997202056, 10/10
   green, including the Windows legs after the
   `signal.SIGKILL`/CRLF fixes). No subcommand signature,
   SKILL contract, `OPENSWARM_*` variable or bin path
   changed.
