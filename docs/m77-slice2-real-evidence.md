# M77 slice 2 real evidence: bounded diagnosis/escalation hook execution (#494)

Epic #492, slice 1 #493 (PR #495, merge `7bef777`, CI run
52075985381 all 10 jobs green on attempt 3; attempts 1-2 lost the
macos py3.13 leg to runner-queue cancellation). Measured
2026-12-27 (Asia/Singapore) on merged main `7bef777`, Python
3.12.3, Linux x86_64. The driver invokes only the real CLIs as
separate OS processes — `bin/guardian_fingerprint.py scan` with a
diagnosis hook, and `bin/guardian_cycle.py --loop` with a
recovery-audit escalation hook over a ledger holding one orphan
`action_started` row — and asserts each item (14 checks, 14
passed, driver exit 0). Child peak RSS is the scan/cycle
process's own `ru_maxrss` from `wait4`.

## The bug on pre-M77 main (`aff6913`)

M75 bounded the recovery hook, but the diagnosis hook (M55) and
escalation hook (M69) still used `subprocess.run` PIPE capture.
Measured against the real `_run_hook` before the fix:

- Unbounded capture: a hook emitting 48 MiB caused 96.2 MiB of
  peak traced allocation, although only a sha256 of the first
  8192 bytes is kept.
- Orphaned grandchildren: timeout killed only the direct child;
  a grandchild scheduled to write a marker 3 s later still wrote
  it (`orphan marker exists: True`).
- Pipe-holding grandchild misclassification: a hook exiting 0
  immediately whose grandchild held stdout for 6 s was recorded
  `timeout` after the full 2.00 s timeout, exit_code None —
  consuming an at-most-once / bounded-retry attempt for a
  successful hook.

## Fix (slice 1)

Shared `run_hook_bounded` in `bin/guardian_fingerprint.py`, used
by both hooks: streaming drain threads keep only the first
8192 bytes of each stream while counting totals (digest =
sha256 of `(stdout + stderr)[:8192]`, byte-identical to the old
capture-then-truncate digest; `output_truncated` = combined
total over the limit or drain cut short); the hook leads its own
POSIX process group and timeout sends SIGTERM to the group,
then SIGKILL after a 2 s grace (Windows best-effort); a 1 s
bounded drain grace after exit/timeout keeps a pipe-holding
grandchild from stalling or misclassifying the hook; stdin
context is fed by a writer thread. Injected-runner paths,
outcome shapes and defaults unchanged; no CLI name, bin path,
`OPENSWARM_*` variable or phanes call surface changed.

## Measured results (driver, 14/14 PASS)

- Diagnosis spew: hook emitted 48 MiB in 64 KiB chunks; scan
  exited 0 in 0.16 s, diagnosis `done` exit_code 0,
  `output_truncated: true`, digest equal to sha256 of the first
  8192 bytes; scan process peak RSS 18.9 MiB — memory no longer
  scales with hook output.
- Diagnosis timeout tree kill: hook spawned a grandchild that
  would write a marker after 3 s and slept 30 s;
  `--diagnosis-timeout 1` recorded `timeout`, exit_code null in
  1.08 s, and the marker never appeared (checked 3.5 s later).
- Exit-0 pipe-holding grandchild: hook exited 0 at once,
  grandchild held stdout 6 s; scan finished in 1.15 s with
  diagnosis `done`, exit_code 0, `output_truncated: true` —
  no spurious timeout.
- Stdin context: a hook echoing the fingerprint from its stdin
  JSON produced exactly the expected digest.
- Escalation spew: real cycle with an orphan ledger row fired
  the escalation hook once; hook emitted 32 MiB, cycle exited 0
  in 0.46 s, dedupe state recorded `status: done`,
  `exit_code: 0` with a digest, stdin context delivered, cycle
  process peak RSS 22.9 MiB.

Local unit evidence: new `tests/test_guardian_hook_bounds.py`
(8 tests); combined local run of hook-bounds + fingerprint +
cycle-fingerprint + cycle-recovery-audit suites 148 tests OK;
full suite green in PR CI across ubuntu/macos/windows x
py3.9/3.11/3.13 plus secrets.
