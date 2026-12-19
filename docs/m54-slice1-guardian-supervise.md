# M54 slice 1: guardian continuous supervision (#377/#378)

Stage 13 builds on the M53 single-cycle pipeline
(`bin/guardian_cycle.py`, #372). The M53 bounded loop stops at the
first failed cycle; `--loop` is the opt-in supervised mode for
continuous operation. Existing `--once` and bounded-loop semantics
are unchanged, as are all subcommand signatures, the SKILL
contract, `OPENSWARM_*` variables, CLI names and bin paths.

## Usage

```sh
guardian_cycle.py --state-dir <dir> --loop \
  --interval 60 --max-cycles 100 \
  [--backoff-base 60] [--backoff-max 300] \
  [--max-consecutive-failures 3] \
  [--history-file <path>] [--stop-file <path>]
guardian_cycle.py --state-dir <dir> --history-summary   # read-only
```

- Bounded: `--loop` requires `--max-cycles`; unbounded supervision
  is refused (exit 2). Interval / cycle count / span clamps are
  the M53 ones.
- Failure tolerance: a failed cycle does not kill the supervisor.
  It waits capped exponential backoff (`--backoff-base`, doubling
  per consecutive failure, capped at `--backoff-max`; base
  defaults to `--interval`) and continues. A successful cycle
  resets the consecutive-failure count and waits `--interval`.
  `--max-consecutive-failures` consecutive failures stop the
  supervisor fail-closed (exit 1); a loop that ends on a failed
  cycle below the limit also exits 1, a recovered loop exits 0.
- History ledger: `<state-dir>/history.jsonl` (append-only, one
  JSON line per cycle via `O_APPEND` + fsync): schema
  `guardian-history/1`, cycle index, start/finish epochs, status,
  duration, failed stage and error, decision counts, consecutive
  failures, planned next wait. The supervisor appends a final
  `supervisor_stop` record (`completed` /
  `max_consecutive_failures` / `stop_requested` / `interrupted`).
  A ledger write failure is fatal: no unrecorded supervision.
  `--history-summary` aggregates the ledger read-only (cycle
  counts, failures by stage, worst consecutive failures, last
  status and stop reason); a corrupt line exits 2 naming the line.
- Graceful stop: a stop file (default `<state-dir>/stop`, never
  auto-cleared — remove it before the next run) or SIGINT/SIGTERM
  stops at the next cycle boundary; the current cycle finishes,
  the inter-cycle wait is interruptible, exit 0, lock released,
  no half-written state.
- Lock: the supervisor holds `cycle.lock` for the whole run, same
  semantics as M53 — a second supervisor or single cycle on the
  same state directory is refused (exit 4) and writes nothing;
  dead/stale locks are reclaimed as before.

Admission still only gates new assignments; nothing in flight is
dispatched or killed, and manual drains remain read-only.

## Consult parallel-test flake

`test_executors_run_in_parallel` no longer asserts a wall-clock
threshold (it flaked on loaded windows CI: 3.328s vs a 3.0s bound
despite genuine parallelism). Each fake executor blocks at a
barrier until both have started, then writes a `.released`
marker; the test asserts both markers plus valid answers. Serial
execution cannot produce the marker pair, so overlap is proven by
synchronization, not timing.
