# M81 slice 2 — real torn recovery-ledger recovery evidence

Guardian stage 40 (epic #512, slice 2 #514). Run against merged
main `ac49a01` (slice 1 PR #515). Every step is a real separate
CLI process (`bin/guardian_recovery_exec.py` /
`bin/guardian_recovery_audit.py`) with a real hook side effect
(marker-file appends counted after each step); torn tails are
produced by truncating the real ledger's final line to a partial
prefix with no newline, the on-disk state a crash or power loss
leaves when it tears the final write-ahead append. One step
SIGKILLs a real executor mid-hook.

Pre-M81, on `bc208fe`: one torn tail bricked the safety-critical
recovery ledger forever — every later `execute_plan` failed
closed (zero hooks, even fresh plans), `compact_ledger` raised
the same way so retention could not heal it, the audit reported
the tail corrupt indefinitely, and a tear through multi-byte
UTF-8 raised a raw `UnicodeDecodeError`.

Driver result: **14/14 PASS**.

| Check | Result |
| --- | --- |
| real CLI execute plan A | PASS, exit=0, hook_runs=1 |
| clean outcome has no torn field | PASS |
| audit torn result: orphan, not corrupt | PASS, exit=1, orphans=1, torn_tail_dropped=1 |
| torn result: cooldown still rejects | PASS, exit=1, hook_runs=1, ledger_torn_tail_dropped=1 |
| fresh plan executes, ledger healed | PASS, exit=0, hook_runs=2, rows=6 all parse |
| replay of healed plan rejected | PASS, exit=1, hook_runs=2 |
| torn plan_consumed marker: plan executes once | PASS, exit=0, hook_runs=4 |
| torn marker: replay after heal rejected | PASS, exit=1, hook_runs=4 |
| torn action_started: replay rejected, zero hooks | PASS, exit=1, hook_runs=5 |
| retention over torn stock | PASS, exit=0, audit torn_tail_dropped=1, corrupt=[] |
| terminated corrupt tail | PASS, exit=2, hook unchanged, ledger bytes unchanged |
| valid unterminated tail sealed | PASS, exit=0, rows=6, no torn field |
| dry-run over torn tail | PASS, exit=0, would_execute=1, bytes unchanged |
| SIGKILL mid-hook: orphan + cooldown reject | PASS, audit exit=1 orphans=1, fresh same-fingerprint plan exit=1 executed=0 |

Semantics preserved: only the expected crash artifact — one
unterminated, unparsable final line — is dropped and counted
(`ledger_torn_tail_dropped` in the execute outcome,
`counts.torn_tail_dropped` in the audit, cumulative on
retention checkpoints, absent when clean). Write-ahead append
order proves the torn row never took effect (torn marker = no
hook ran; torn started = hook did not start, marker still
blocks replay; torn result = started row still carries
cooldown and the audit orphan), so anti-replay and cooldown
decisions over the intact prefix are identical. Appends repair
the tail before writing (truncate torn, seal valid) under the
M64 ledger lock and write each batch as one binary write +
fsync, so a torn ledger self-heals on the next execution
instead of needing manual surgery on the safety ledger.
Newline-terminated corruption anywhere, including the last
line, still fails closed with the ledger untouched.
