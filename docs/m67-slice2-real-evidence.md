# M67 slice 2 real evidence: recovery ledger audit in the supervision cycle (#444)

Measured 2026-12-25 (Asia/Singapore) on main `07b1652` (slice 1
PR #445 merged, CI run 51652082743 attempt 1, 10/10), Python
3.12.3, Linux x86_64. Every number below comes from driving the
real CLIs as separate OS processes in an isolated temp home: the
real executor `bin/guardian_recovery_exec.py` was SIGKILLed
mid-hook to create a genuine orphan, and the real supervision
loop `bin/guardian_cycle.py --loop/--once
--recovery-audit-ledger <ledger> --recovery-audit-cooldown-s 900`
audited the ledger each cycle. A driver script spawned both CLIs
and asserted each item (22 checks, 22 passed, driver exit 0); it
is reproduced in the appendix. Nothing is estimated; no
host-identifying information is included.

## Setup

- Plans minted at driver start (fresh, real clock): clean plan
  2 `reschedule_unsent` actions (`lane:lane-7/8`), crash plan 3
  (`lane:lane-1/2/3`). Policy `max_actions 5, cooldown_s 900,
  per_subject_cap 2`, one hook appending its subject to a marker
  file; for `lane:lane-2` it writes a started file and sleeps
  60s, so the executor is provably inside hook 2 when killed.
- Cycle subject `resource:local-host` (real host sample), audit
  cooldown 900s in every enabled run.

## A. Clean ledger: supervised cycles, no findings

Normal 2-action execution (executor exit 0), then
`guardian_cycle --loop --interval 1 --max-cycles 2` with the
audit stage: exit 0, both cycles `ok`, `findings: false`,
`paired_results: 2` each; ledger sha256 identical before/after.
`--history-summary` reported `recovery_audit: {cycles: 2,
cycles_with_findings: 0, last/max orphans: 0, rows: 5,
paired_results: 2}`.

## B. Genuine orphan visible every cycle, cycles still complete

After SIGKILL (returncode -9) inside hook 2, the same 2-cycle
supervised run exited 0 with both cycles `ok` and
`findings: true`, counts `rows=4, orphans=1, corrupt_lines=0,
anomalies=0, plans_consumed=1, paired_results=1`,
`orphans_still_cooling: 1` in each cycle. Ledger sha256 was
identical before/after the run (orphan not auto-resolved, no
rows written). `--history-summary` reported
`cycles_with_findings: 2`, `last/max orphans: 1`.

Appending a torn line `{torn-half-line` and running one more
cycle: exit 0, cycle `ok`, counts `orphans=1, corrupt_lines=1`
(both findings visible together), ledger bytes again unchanged
by the cycle.

## C. Operator resolution clears findings

The driver (operator role, outside the cycle) removed the torn
line and appended the matching `executed` result row for the
orphan. Next cycle: exit 0, `findings: false`, counts
`rows=5, orphans=0, corrupt_lines=0, paired_results=2`; ledger
bytes unchanged by the cycle itself.

## D. Lock timeout fails closed

Baseline cycle on the clean ledger ok; then the driver held the
ledger lock (`<ledger>.lock`, flock) while running
`--loop --interval 0 --max-cycles 2` with
`--recovery-audit-lock-timeout-seconds 0.2`: loop exit 1, both
cycles `failed` with `failed_stage: recovery_audit`,
`snapshot.json` and `admission-state.json` sha256 identical to
before the failed run. `--history-summary` reported
`failures_by_stage: {recovery_audit: 2}` and
`max_consecutive_failures: 2`.

## E. Missing ledger

Audit ledger under a nonexistent directory: cycle exit 0,
`ledger_exists: false`, `findings: false`, `rows: 0`, and the
directory was not created.

## F. Default unchanged and parameter validation

A cycle without `--recovery-audit-ledger` had no
`recovery_audit` report key and stages exactly
`[sample, inventory, observe, admission, persist]`.
`--recovery-audit-cooldown-s 900` without a ledger exited 2;
`--recovery-audit-lock-timeout-seconds 99999` with a ledger
exited 2.

## Acceptance mapping (epic #442)

1. Opt-in stage, default unchanged -- section F + slice 1 unit
   tests (`test_default_cycle_unchanged_no_audit_stage_or_key`,
   `test_default_supervised_history_and_summary_unchanged`);
   full CI 10/10 on PR #445.
2. Per-cycle audit, compact report/history/summary -- sections
   A/B (`recovery_audit_counts` in history,
   `cycles_with_findings` + last/max gauges in summary) + slice
   1 history tests incl. malformed-field tolerance.
3. Findings are visibility, audit errors fail closed --
   sections B/C (findings, cycles complete, ledger bytes
   unchanged, resolution clears) and D/E (lock timeout
   fail-closed with state unpolluted and consecutive-failure
   counting; missing ledger clean empty, nothing created).
4. Parameter validation exit 2 -- section F + slice 1
   validation tests.
5. Real evidence -- sections A-F, driver 22/22.
6. Tests -- slice 1: 16 new tests; local merged guardian subset
   119 tests OK; CI full suite 10/10 (run 51652082743).
7. No signature/SKILL/`OPENSWARM_*`/bin-path changes; executor
   never invoked from the cycle -- slice 1 diff touches only
   `bin/guardian_cycle.py`, the audit module docstring, and the
   new test file.

## Appendix: driver

```python
#!/usr/bin/env python3
"""M67 slice 2 real recovery-audit-in-cycle evidence driver (#444).

Drives the real CLIs as separate OS processes: the real executor
(bin/guardian_recovery_exec.py) is SIGKILLed mid-hook to create a
genuine orphan, and the real supervision loop
(bin/guardian_cycle.py --loop/--once --recovery-audit-ledger)
must surface orphan/corrupt findings in report + history +
history-summary while cycles still complete and ledger bytes stay
unchanged; operator resolution clears findings; a held ledger
lock fails cycles closed. Prints PASS/FAIL per assertion and a
JSON summary; exit 0 only if every assertion passes.
"""
import fcntl
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time

CLONE = sys.argv[1]
sys.path.insert(0, os.path.join(CLONE, "bin"))
import guardian_recovery as planner  # noqa: E402

EXECUTOR = os.path.join(CLONE, "bin", "guardian_recovery_exec.py")
CYCLE = os.path.join(CLONE, "bin", "guardian_cycle.py")
checks = []


def check(name, ok, detail=""):
    checks.append({"name": name, "ok": bool(ok), "detail": detail})
    print("%s %s %s" % ("PASS" if ok else "FAIL", name, detail))


def action(subject, now):
    episode = now - 600
    return {"subject": subject, "action": "reschedule_unsent",
            "fingerprint": planner._fingerprint(
                subject, "reschedule_unsent", episode),
            "reason": "m67 evidence",
            "evidence": {"episode_started_at": episode,
                         "episode_ended_at": now - 60, "blocked": 1},
            "planned_at": now}


def plan(actions, now):
    return {"schema": planner.SCHEMA, "generated_at": now,
            "policy": dict(planner.DEFAULT_POLICY),
            "actions": actions, "skipped": [], "truncated": 0,
            "counts": {"candidates": len(actions),
                       "planned": len(actions), "skipped": 0}}


def digest(path):
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def run_cycle(state, *extra):
    out = subprocess.run(
        [sys.executable, CYCLE, "--state-dir", state,
         "--subject", "resource:local-host"] + list(extra),
        capture_output=True, text=True, timeout=120)
    try:
        payload = json.loads(out.stdout)
    except ValueError:
        payload = {"unparsable_stdout": out.stdout[:200],
                   "stderr": out.stderr[:200]}
    return out.returncode, payload


def audit_args(ledger, *extra):
    return ["--recovery-audit-ledger", ledger,
            "--recovery-audit-cooldown-s", "900"] + list(extra)


def history_summary(state):
    out = subprocess.run(
        [sys.executable, CYCLE, "--state-dir", state,
         "--history-summary"],
        capture_output=True, text=True, timeout=60)
    return out.returncode, json.loads(out.stdout)


def main():
    tmp = tempfile.mkdtemp(prefix="m67-evidence-")
    ran = os.path.join(tmp, "ran.txt")
    hook2_started = os.path.join(tmp, "hook2-started")
    hook = (
        "import sys, time\n"
        "subject = sys.argv[1]\n"
        "open(%r, 'a').write(subject + '\\n')\n"
        "if subject.endswith('lane-2'):\n"
        "    open(%r, 'w').write('x')\n"
        "    time.sleep(60)\n" % (ran, hook2_started))
    policy = {"max_actions": 5, "cooldown_s": 900,
              "per_subject_cap": 2,
              "allowed_actions": ["reschedule_unsent"],
              "hooks": {"reschedule_unsent": {
                  "argv": [sys.executable, "-c", hook, "{subject}"],
                  "timeout_s": 120}}}
    policy_path = os.path.join(tmp, "policy.json")
    with open(policy_path, "w", encoding="utf-8") as handle:
        json.dump(policy, handle)

    def write_plan(name, subjects):
        now = time.time()
        path = os.path.join(tmp, name)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(plan([action(s, now) for s in subjects], now),
                      handle)
        return path

    # A. Clean ledger: supervised cycles, no findings.
    ledger_clean = os.path.join(tmp, "clean.jsonl")
    out = subprocess.run(
        [sys.executable, EXECUTOR, "--plan",
         write_plan("plan-clean.json", ["lane:lane-7", "lane:lane-8"]),
         "--policy", policy_path, "--ledger", ledger_clean],
        capture_output=True, text=True, timeout=60)
    check("A executor clean run exit 0", out.returncode == 0,
          "rc=%d" % out.returncode)
    state_a = os.path.join(tmp, "state-a")
    before = digest(ledger_clean)
    rc, payload = run_cycle(
        state_a, "--loop", "--interval", "1", "--max-cycles", "2",
        *audit_args(ledger_clean))
    cycles = payload.get("cycles", [])
    check("A supervised 2 cycles exit 0, both ok, no findings",
          rc == 0 and payload.get("status") == "ok"
          and len(cycles) == 2
          and all(c["status"] == "ok"
                  and c["recovery_audit"]["findings"] is False
                  and c["recovery_audit"]["counts"]
                  ["paired_results"] == 2 for c in cycles),
          "rc=%d status=%s" % (rc, payload.get("status")))
    check("A ledger bytes unchanged by cycles",
          digest(ledger_clean) == before)
    rc, summary = history_summary(state_a)
    audit_sum = summary.get("recovery_audit", {})
    check("A history-summary: 2 audit cycles, 0 with findings",
          rc == 0 and audit_sum.get("cycles") == 2
          and audit_sum.get("cycles_with_findings") == 0
          and audit_sum.get("last", {}).get("orphans") == 0,
          json.dumps(audit_sum))

    # B. Genuine orphan: SIGKILL the executor mid-hook.
    ledger = os.path.join(tmp, "recovery.jsonl")
    proc = subprocess.Popen(
        [sys.executable, EXECUTOR, "--plan",
         write_plan("plan-crash.json",
                    ["lane:lane-1", "lane:lane-2", "lane:lane-3"]),
         "--policy", policy_path, "--ledger", ledger],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    deadline = time.time() + 60
    while not os.path.exists(hook2_started):
        if time.time() > deadline or proc.poll() is not None:
            break
        time.sleep(0.05)
    check("B hook2 reached before kill", os.path.exists(hook2_started))
    proc.send_signal(signal.SIGKILL)
    proc.wait(timeout=30)
    check("B executor killed mid-plan",
          proc.returncode == -signal.SIGKILL,
          "returncode=%s" % proc.returncode)
    time.sleep(0.5)

    state_b = os.path.join(tmp, "state-b")
    before = digest(ledger)
    rc, payload = run_cycle(
        state_b, "--loop", "--interval", "1", "--max-cycles", "2",
        *audit_args(ledger))
    cycles = payload.get("cycles", [])
    check("B orphan visible, cycles still complete exit 0",
          rc == 0 and payload.get("status") == "ok"
          and len(cycles) == 2
          and all(c["status"] == "ok"
                  and c["recovery_audit"]["findings"] is True
                  and c["recovery_audit"]["counts"]["orphans"] == 1
                  and c["recovery_audit"]["counts"]
                  ["paired_results"] == 1
                  and c["recovery_audit"]
                  ["orphans_still_cooling"] == 1 for c in cycles),
          "rc=%d counts=%s" % (
              rc, json.dumps(cycles[0]["recovery_audit"]["counts"])
              if cycles else "none"))
    check("B ledger bytes unchanged by cycles (orphan unresolved)",
          digest(ledger) == before)
    rc, summary = history_summary(state_b)
    audit_sum = summary.get("recovery_audit", {})
    check("B history-summary: 2 cycles with findings, max orphans 1",
          rc == 0 and audit_sum.get("cycles_with_findings") == 2
          and audit_sum.get("max", {}).get("orphans") == 1
          and audit_sum.get("last", {}).get("orphans") == 1,
          json.dumps(audit_sum))

    # B2. Corrupt line joins the orphan: both visible, cycle ok.
    with open(ledger, "a", encoding="utf-8") as handle:
        handle.write("{torn-half-line\n")
    before = digest(ledger)
    rc, payload = run_cycle(state_b, "--once", *audit_args(ledger))
    cycle = payload.get("cycles", [{}])[0]
    counts = cycle.get("recovery_audit", {}).get("counts", {})
    check("B2 orphan+corrupt visible, cycle completes",
          rc == 0 and cycle.get("status") == "ok"
          and counts.get("orphans") == 1
          and counts.get("corrupt_lines") == 1,
          "rc=%d counts=%s" % (rc, json.dumps(counts)))
    check("B2 ledger bytes unchanged by cycle",
          digest(ledger) == before)

    # C. Operator resolution: drop the torn line, append the
    # matching result row for the orphan; findings clear.
    with open(ledger, encoding="utf-8") as handle:
        lines = [ln for ln in handle if ln.strip()
                 and not ln.startswith("{torn")]
    rows = [json.loads(ln) for ln in lines]
    started = [r for r in rows if r["result"] == "action_started"
               and r["subject"] == "lane:lane-2"][0]
    resolution = dict(started)
    resolution.update({"result": "executed",
                       "executed_at": time.time(),
                       "duration_s": 0.0, "exit_code": 0})
    resolution.pop("argv", None)
    with open(ledger, "w", encoding="utf-8") as handle:
        handle.writelines(lines)
        handle.write(json.dumps(resolution) + "\n")
    before = digest(ledger)
    rc, payload = run_cycle(state_b, "--once", *audit_args(ledger))
    cycle = payload.get("cycles", [{}])[0]
    audit = cycle.get("recovery_audit", {})
    check("C findings cleared after resolution",
          rc == 0 and cycle.get("status") == "ok"
          and audit.get("findings") is False
          and audit.get("counts", {}).get("orphans") == 0
          and audit.get("counts", {}).get("corrupt_lines") == 0
          and audit.get("counts", {}).get("paired_results") == 2,
          "rc=%d counts=%s" % (rc, json.dumps(audit.get("counts"))))
    check("C ledger bytes unchanged by cycle",
          digest(ledger) == before)

    # D. Fail-closed: ledger lock held by another process.
    state_d = os.path.join(tmp, "state-d")
    rc, payload = run_cycle(state_d, "--once",
                            *audit_args(ledger_clean))
    check("D baseline cycle ok", rc == 0
          and payload.get("status") == "ok", "rc=%d" % rc)
    snapshot_before = digest(os.path.join(state_d, "snapshot.json"))
    admission_before = digest(
        os.path.join(state_d, "admission-state.json"))
    lock_handle = open(ledger_clean + ".lock", "a+")
    fcntl.flock(lock_handle, fcntl.LOCK_EX)
    try:
        rc, payload = run_cycle(
            state_d, "--loop", "--interval", "0", "--max-cycles", "2",
            *audit_args(ledger_clean,
                        "--recovery-audit-lock-timeout-seconds",
                        "0.2"))
    finally:
        fcntl.flock(lock_handle, fcntl.LOCK_UN)
        lock_handle.close()
    cycles = payload.get("cycles", [])
    check("D lock timeout: loop exit 1, both cycles fail at "
          "recovery_audit",
          rc == 1 and payload.get("status") == "failed"
          and len(cycles) == 2
          and all(c["status"] == "failed"
                  and c["failed_stage"] == "recovery_audit"
                  for c in cycles),
          "rc=%d status=%s" % (rc, payload.get("status")))
    check("D snapshot/admission unpolluted by failed cycles",
          digest(os.path.join(state_d, "snapshot.json"))
          == snapshot_before
          and digest(os.path.join(state_d, "admission-state.json"))
          == admission_before)
    rc, summary = history_summary(state_d)
    check("D history: failures_by_stage recovery_audit=2, "
          "max consecutive 2",
          rc == 0
          and summary.get("failures_by_stage")
          == {"recovery_audit": 2}
          and summary.get("max_consecutive_failures") == 2,
          json.dumps({k: summary.get(k) for k in
                      ("failures_by_stage",
                       "max_consecutive_failures")}))

    # E. Missing ledger: clean empty, nothing created.
    missing = os.path.join(tmp, "no-dir", "recovery.jsonl")
    state_e = os.path.join(tmp, "state-e")
    rc, payload = run_cycle(state_e, "--once", *audit_args(missing))
    cycle = payload.get("cycles", [{}])[0]
    audit = cycle.get("recovery_audit", {})
    check("E missing ledger clean empty, ledger_exists false",
          rc == 0 and cycle.get("status") == "ok"
          and audit.get("ledger_exists") is False
          and audit.get("findings") is False
          and audit.get("counts", {}).get("rows") == 0,
          "rc=%d" % rc)
    check("E no directory created for missing ledger",
          not os.path.exists(os.path.join(tmp, "no-dir")))

    # F. Default mode unchanged + parameter validation exit 2.
    state_f = os.path.join(tmp, "state-f")
    rc, payload = run_cycle(state_f, "--once")
    cycle = payload.get("cycles", [{}])[0]
    check("F default cycle: no recovery_audit key or stage",
          rc == 0 and "recovery_audit" not in cycle
          and [s["name"] for s in cycle.get("stages", [])]
          == ["sample", "inventory", "observe", "admission",
              "persist"],
          "rc=%d" % rc)
    rc, _ = run_cycle(state_f, "--once",
                      "--recovery-audit-cooldown-s", "900")
    check("F cooldown without ledger exit 2", rc == 2, "rc=%d" % rc)
    rc, _ = run_cycle(state_f, "--once",
                      "--recovery-audit-ledger", ledger_clean,
                      "--recovery-audit-lock-timeout-seconds",
                      "99999")
    check("F illegal lock timeout exit 2", rc == 2, "rc=%d" % rc)

    summary = {"tmp": tmp, "checks": checks,
               "passed": sum(1 for c in checks if c["ok"]),
               "total": len(checks)}
    print(json.dumps(summary, indent=2))
    return 0 if summary["passed"] == summary["total"] else 1


if __name__ == "__main__":
    sys.exit(main())
```
