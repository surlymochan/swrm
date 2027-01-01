#!/usr/bin/env python3
"""M94 slice 2 driver: real corrupt history-ledger evidence.

Every case is a real separate CLI process
(bin/guardian_cycle.py --history-summary, or --loop with
--history-max-entries for the compaction rewrite path) over a
history.jsonl written to disk. Stdout is parsed with a strict
JSON parser (NaN/Infinity rejected); refused cases must exit 2,
print no traceback, and leave the ledger byte-identical.
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLI = [sys.executable, str(ROOT / "bin" / "guardian_cycle.py")]
NOW = 1730000000.0


def cycle(index=0, status="ok", **over):
    entry = {"schema": "guardian-history/1", "kind": "cycle",
             "cycle_index": index, "started_at": NOW + index,
             "finished_at": NOW + index + 1, "status": status,
             "duration_s": 1.0,
             "failed_stage": None if status == "ok" else "sample",
             "error": None if status == "ok" else "boom",
             "decision_counts": {"allow": 1, "pause_new": 0},
             "consecutive_failures": 0 if status == "ok" else 1,
             "next_wait_s": None}
    entry.update(over)
    return entry


def lines(*entries):
    return "".join(json.dumps(e, sort_keys=True) + "\n"
                   for e in entries)


def strict(text):
    def reject(token):
        raise ValueError(token)
    return json.loads(text, parse_constant=reject)


def run_cli(ledger_text, extra):
    with tempfile.TemporaryDirectory() as tmp:
        state = os.path.join(tmp, "state")
        os.makedirs(state)
        history = os.path.join(state, "history.jsonl")
        Path(history).write_text(ledger_text, encoding="utf-8")
        proc = subprocess.run(
            CLI + ["--state-dir", state] + extra,
            capture_output=True, text=True, timeout=60)
        after = Path(history).read_text(encoding="utf-8")
        return proc, after


def refused_summary(text):
    proc, after = run_cli(text, ["--history-summary"])
    ok = proc.returncode == 2 and after == text \
        and "Traceback" not in proc.stderr and not proc.stdout
    return ok, "exit %d, ledger untouched" % proc.returncode


def accepted_summary(text, check):
    proc, after = run_cli(text, ["--history-summary"])
    if proc.returncode != 0:
        return False, "exit %d: %s" % (proc.returncode, proc.stderr)
    try:
        payload = strict(proc.stdout)
    except ValueError as error:
        return False, "non-strict JSON: %s" % error
    return check(payload) and after == text, \
        "exit 0, cycles=%s" % payload.get("cycles")


def corrupt_checkpoint(**summary_over):
    summary = {"schema": "guardian-history-summary/1", "entries": 4,
               "cycles": 4, "cycles_ok": 4, "cycles_failed": 0,
               "failures_by_stage": {}, "max_consecutive_failures": 0,
               "total_duration_s": 4.0, "first_started_at": NOW,
               "last_started_at": NOW + 3, "last_status": "ok",
               "last_stop_reason": None, "supervisor_stops": 0}
    summary.update(summary_over)
    return {"schema": "guardian-history/1",
            "kind": "history_checkpoint", "pruned_entries": 4,
            "summary": summary,
            "distinct_findings_fingerprints": [],
            "compacted_at": NOW}


def loop_refused():
    text = lines(corrupt_checkpoint(cycles=999),
                 {"schema": "guardian-history/1", "kind": "mystery",
                  "payload": "keepme"},
                 cycle(0), cycle(1), cycle(2), cycle(3), cycle(4))
    proc, after = run_cli(text, ["--loop", "--max-cycles", "1",
                                 "--interval", "1",
                                 "--history-max-entries", "3",
                                 "--now", str(NOW)])
    ok = proc.returncode == 2 and after == text \
        and "Traceback" not in proc.stderr
    return ok, "exit %d, ledger untouched, no cycle ran" \
        % proc.returncode


def loop_valid_compaction():
    text = lines(*[cycle(i) for i in range(6)])
    proc, after = run_cli(text, ["--loop", "--max-cycles", "1",
                                 "--interval", "1",
                                 "--history-max-entries", "3",
                                 "--now", str(NOW + 100)])
    if proc.returncode != 0:
        return False, "exit %d: %s" % (proc.returncode, proc.stderr)
    payload = strict(proc.stdout)
    summary = payload["history_summary"]
    physical = [strict(line) for line in after.splitlines()]
    ok = summary["cycles"] == 7 and len(physical) <= 3 \
        and physical[0]["kind"] == "history_checkpoint"
    return ok, "exit 0, cycles=%d, physical lines=%d" % (
        summary["cycles"], len(physical))


CASES = [
    ("duplicate keys drop failed status", lambda: refused_summary(
        '{"schema":"guardian-history/1","kind":"cycle",'
        '"cycle_index":0,"started_at":1,"status":"failed",'
        '"status":"ok","duration_s":1,"consecutive_failures":0}\n')),
    ("NaN started_at/duration", lambda: refused_summary(
        '{"schema":"guardian-history/1","kind":"cycle",'
        '"cycle_index":0,"started_at":NaN,"status":"ok",'
        '"duration_s":NaN,"consecutive_failures":0}\n')),
    ("Infinity duration", lambda: refused_summary(lines(
        cycle(0)).replace('"duration_s": 1.0',
                          '"duration_s": Infinity'))),
    ("string duration/consecutive", lambda: refused_summary(lines(
        cycle(0, duration_s="1", consecutive_failures="2")))),
    ("list failed_stage", lambda: refused_summary(lines(
        cycle(0, "failed", failed_stage=["x"])))),
    ("unknown kind mystery entry", lambda: refused_summary(lines(
        {"schema": "guardian-history/1", "kind": "mystery",
         "payload": "keepme"}))),
    ("unknown schema", lambda: refused_summary(lines(
        cycle(0, schema="other/9")))),
    ("corrupt checkpoint cycles=999", lambda: refused_summary(
        lines(corrupt_checkpoint(cycles=999), cycle(9)))),
    ("checkpoint pruned_entries string", lambda: refused_summary(
        lines(dict(corrupt_checkpoint(), pruned_entries="999"),
              cycle(9)))),
    ("checkpoint summary unknown key", lambda: refused_summary(
        lines(corrupt_checkpoint(bogus=1), cycle(9)))),
    ("negative timestamps/duration", lambda: refused_summary(lines(
        cycle(0, started_at=-5, duration_s=-1)))),
    ("bool timestamps/duration", lambda: refused_summary(lines(
        cycle(0, started_at=True, duration_s=True)))),
    ("bogus cycle status", lambda: refused_summary(lines(
        cycle(0, status="degraded")))),
    ("ok cycle with consecutive_failures", lambda: refused_summary(
        lines(cycle(0, consecutive_failures=2)))),
    ("bogus decision_counts key", lambda: refused_summary(lines(
        cycle(0, decision_counts={"bogus": 1})))),
    ("audit findings not 0/1", lambda: refused_summary(lines(
        cycle(0, recovery_audit_counts={"findings": 2},
              recovery_audit_findings_fingerprint="aa")))),
    ("stop totals inconsistent", lambda: refused_summary(lines(
        {"schema": "guardian-history/1", "kind": "supervisor_stop",
         "reason": "completed", "cycles_run": 3, "cycles_ok": 3,
         "cycles_failed": 1, "at": NOW}))),
    ("loop compaction on corrupt stock", loop_refused),
    ("valid summary control", lambda: accepted_summary(
        lines(cycle(0), cycle(1)),
        lambda p: p["cycles"] == 2 and p["cycles_ok"] == 2)),
    ("valid failed-cycle summary", lambda: accepted_summary(
        lines(cycle(0), cycle(1, "failed")),
        lambda p: p["cycles_failed"] == 1
        and p["failures_by_stage"] == {"sample": 1})),
    ("torn tail still recovers", lambda: accepted_summary(
        lines(cycle(0), cycle(1)) + '{"kind": "cyc',
        lambda p: p["cycles"] == 2 and p["torn_tail_dropped"] == 1)),
    ("extra entry field preserved", lambda: accepted_summary(
        lines(cycle(0, future_field={"x": 1})),
        lambda p: p["cycles_ok"] == 1)),
    ("valid loop compaction control", loop_valid_compaction),
]


def main():
    passed = 0
    for number, (name, case) in enumerate(CASES, 1):
        ok, observed = case()
        passed += ok
        print("%s %2d. %s -- %s" % ("PASS" if ok else "FAIL",
                                    number, name, observed))
    print("%d/%d PASS" % (passed, len(CASES)))
    return 0 if passed == len(CASES) else 1


if __name__ == "__main__":
    sys.exit(main())
