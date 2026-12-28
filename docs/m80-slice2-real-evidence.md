# M80 slice 2 — real torn-ledger recovery evidence

Guardian stage 39 (epic #507, slice 2 #509). Run against merged
main `82ff34f` (slice 1 PR #510). Every step is a real separate
`bin/guardian_cycle.py` CLI process (supervised `--loop` runs and
`--history-summary` readbacks); the torn tail is produced by
truncating the real ledger's final line to a partial prefix with
no newline, the on-disk state a crash or power loss leaves when
it tears the final append.

Pre-M80, on `502cc6a`: one torn tail bricked the ledger forever —
`read_history` and `compact_history` raised on the partial line,
`--history-summary` always exited 2, a supervised restart with
`--history-max-entries` failed closed at startup before any
cycle, and without retention the next append concatenated onto
the partial line, sealing a permanently corrupt merged line.

Driver result: **11/11 PASS**.

| Check | Result |
| --- | --- |
| real supervised CLI run x3 | PASS, exit=0 |
| clean summary has no torn field | PASS, cycles=3 |
| torn tail summary recovers intact prefix | PASS, exit=0, cycles=3, torn_tail_dropped=1 |
| retention supervised restart on torn stock | PASS, exit=0, cycles_run=2 |
| ledger fully readable after restart | PASS, cycles=5, torn field gone |
| default append self-repairs torn tail | PASS, exit=0, cycles=3, every line parses |
| compaction drops torn tail, checkpoint records it | PASS, physical=4, cycles=7 exact, torn_tail_dropped=1 |
| valid unterminated tail accepted | PASS, exit=0, cycles=2, no torn field |
| mid-ledger corruption summary exit 2 | PASS, exit=2 |
| mid-ledger corruption retention restart fail-closed | PASS, exit=2, ledger bytes unchanged |
| terminated corrupt last line exit 2 | PASS, exit=2 |

Semantics preserved: only the expected crash artifact — one
unterminated, unparsable final line — is dropped and counted
(`torn_tail_dropped`, surfaced in summaries and recorded
cumulatively on retention checkpoints, absent when clean).
Newline-terminated corruption anywhere, including the last
line, and mid-ledger corruption still fail closed with the
ledger untouched. Append repairs the tail before writing
(truncate torn, seal valid) under the cycle lock, so a torn
ledger self-heals on the next supervised run instead of
needing manual surgery.
