# M83 slice 2 — real corrupt manual-drain evidence

Guardian stage 42 (epic #522, slice 2 #524). Run against merged
main `f208778` (slice 1 PR #525). Every step is a real separate
CLI process (`bin/guardian_observe.py drain` / `observe`,
`bin/guardian_cycle.py --once`); the torn drains file is produced
by truncating the real persisted file to half its bytes, the
on-disk state a crash or power loss leaves behind an undurable
write, and the wrong-shape files are the shapes a hand-edit or
partial tool write leaves behind.

Pre-M83, on `1256eed`: a wrong-shape drains file silently cleared
every operator drain — `{"drains": "lane:lane-1"}` loaded as
`[':']`, the drained subject reported `ok` (so admission would
allow new work onto it), and `set_drain` overwrote the corrupt
file persisting the garbage `:` entry. Dict-without-drains-key,
entry-without-colon, non-string entry, unknown kind and top-level
string all cleared the drain the same way; top-level number raised
a raw `TypeError`; empty/torn JSON crashed the observe CLI with a
traceback (exit 1). The fingerprint registry atomic write fsynced
the temp file but not the directory, so its rename was not
durable against power loss.

Driver result: **17/17 PASS**.

| Check | Result |
| --- | --- |
| missing drains bootstraps, subject ok | PASS, exit=0, state=ok |
| drain CLI + observe reports drained | PASS, exit=0/0 |
| torn drains fails closed | PASS, exit=2 |
| torn bytes + snapshot untouched | PASS, byte-identical |
| torn drains still fails closed on retry | PASS, exit=2, bytes unchanged |
| drain CLI refuses overwrite of corrupt file | PASS, exit=2, bytes unchanged |
| drains-as-string fails closed, preserved | PASS, exit=2 |
| dict-without-drains fails closed, preserved | PASS, exit=2 |
| entry-no-colon fails closed, preserved | PASS, exit=2 |
| entry-unknown-kind fails closed, preserved | PASS, exit=2 |
| empty fails closed, preserved | PASS, exit=2 |
| top-level-string fails closed, preserved | PASS, exit=2 |
| invalid drain subject rejected | PASS, exit=2, no file created |
| explicit recovery: drain applies again | PASS, exit=0/0, state=drained |
| explicit clear restores ok | PASS, exit=0/0, state=ok |
| cycle CLI fails closed on corrupt drains | PASS, exit=1, failed_stage=observe, no decisions, no snapshot, bytes preserved |
| cycle recovers after explicit removal | PASS, exit=0, status=ok |

Semantics preserved: only a *missing* drains file means "no
drains"; the two shapes ever written/read (`{"drains": [...]}` and
a bare list) still load, and every entry must be a valid
`kind:id` key — nothing is silently dropped or truncated. A
present-but-corrupt drains file raises `DrainStateError`, the
observe/drain CLI exits 2 (distinct from success 0) writing no
snapshot, `set_drain` refuses to overwrite it, the guardian cycle
fails closed in its observe stage with no decisions, and the
corrupt bytes stay untouched for operator inspection. Recovery is
explicit — repair or remove the file — after which drains apply
visibly again. The fingerprint registry atomic write now flushes
+ fsyncs the temp file, replaces, and fsyncs the directory, so
the rename is durable against power loss.
