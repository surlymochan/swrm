# M66 slice 2 real evidence: ledger audit and orphan reconciliation (#439)

Measured 2026-12-24 on main `3f45b57` (slice 1 PR #440 merged,
CI run 51592524196 attempt 3, 10/10; attempts 1-2 lost macos
legs to runner queue cancellation). Every number below comes
from driving the real CLIs as separate OS processes in an
isolated temp home: the real executor
`bin/guardian_recovery_exec.py` was SIGKILLed mid-hook to create
a genuine orphan, then the real audit
`bin/guardian_recovery_audit.py --plan --cooldown-s 900`
reconciled the ledger. A driver script spawned both CLIs and
asserted each item (9 checks, 9 passed, driver exit 0); it is
reproduced in the appendix. Nothing is estimated; no
host-identifying information is included.

## Setup

- Plan: 3 `reschedule_unsent` actions (`lane:lane-1/2/3`),
  minted at driver start (fresh, real clock, no `--now`).
- Policy: `max_actions 5, cooldown_s 900, per_subject_cap 2`,
  one hook that appends its subject to a marker file; for
  `lane:lane-2` it then writes a started file and sleeps 60s,
  so the executor is provably inside hook 2 when killed (the
  M65 crash setup).

## A. Orphan and never-started reconciliation

After SIGKILL (returncode -9), audit with `--plan` and
`--cooldown-s 900` exited 1 (findings) and reported exactly:

- one orphan: `lane:lane-2`, age ~0.6s at audit time,
  `still_cooling: true`, `cooldown_until` in the future;
- plan check statuses `["executed", "orphan_started",
  "never_started"]` with `plan_consumed: true` -- the
  never-started `lane:lane-3` has no ledger row at all and is
  only visible through this cross-check;
- counts `rows=4, paired_results=1, orphans=1,
  corrupt_lines=0, anomalies=0`;
- the ledger file's sha256 was identical before and after the
  audit (read-only, no fabricated resolution row).

## B. Corrupt line does not hide the rest

The same ledger plus a torn final line `{torn-half-line`:
audit exited 1, reported
`corrupt=[{"line": 5, "kind": "not_json", ...}]`, and still
reconciled the intact rows (`paired_results=1`, the same one
orphan). The executor itself still fails closed on such a
ledger (M63, unchanged).

## C. Clean ledger

A normal 2-action execution on a fresh ledger audited with
`--plan` exited 0 with `clean: true` and `paired_results=2`.

## Acceptance mapping (epic #437)

1. Default unchanged -- executor/planner/cycle untouched in
   slice 1 (new standalone entry only); full CI 10/10 on
   PR #440.
2. Pairing and orphans -- section A + slice 1 unit tests
   (`test_orphan_reported_with_cooldown`,
   `test_fifo_pairing_same_fingerprint_two_plans`).
3. Corrupt/anomaly classification, legacy exemption -- section
   B + slice 1 unit tests
   (`test_corrupt_lines_collected_rest_still_audited`,
   `test_legacy_results_not_false_positive`, duplicate
   consumption / unknown result / timestamp regression tests).
4. `--plan` cross-check incl. never-started -- section A/C.
5. Exit codes and read-only -- sections A-C (1/1/0, sha256
   unchanged) + `test_cli_exit_codes`,
   `test_audit_does_not_modify_ledger_bytes`.
6. Real evidence -- sections A-C, driver 9/9.

## Appendix: driver

```python
#!/usr/bin/env python3
"""M66 slice 2 real orphan-reconciliation evidence driver (#439).

Drives the real executor CLI (bin/guardian_recovery_exec.py) as a
separate OS process, SIGKILLs it mid-hook to create a genuine
orphan action_started plus a never-started planned action, then
reconciles with the real audit CLI (bin/guardian_recovery_audit.py
--plan --cooldown-s). Also audits a corrupt-line ledger and a
clean ledger, and verifies the audit leaves ledger bytes
unchanged. Prints PASS/FAIL per assertion and a JSON summary;
exit 0 only if every assertion passes.
"""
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
AUDIT = os.path.join(CLONE, "bin", "guardian_recovery_audit.py")
checks = []


def check(name, ok, detail=""):
    checks.append({"name": name, "ok": bool(ok), "detail": detail})
    print("%s %s %s" % ("PASS" if ok else "FAIL", name, detail))


def action(subject, now):
    episode = now - 600
    return {"subject": subject, "action": "reschedule_unsent",
            "fingerprint": planner._fingerprint(
                subject, "reschedule_unsent", episode),
            "reason": "m66 evidence",
            "evidence": {"episode_started_at": episode,
                         "episode_ended_at": now - 60, "blocked": 1},
            "planned_at": now}


def plan(actions, now):
    return {"schema": planner.SCHEMA, "generated_at": now,
            "policy": dict(planner.DEFAULT_POLICY),
            "actions": actions, "skipped": [], "truncated": 0,
            "counts": {"candidates": len(actions),
                       "planned": len(actions), "skipped": 0}}


def run_audit(ledger, *extra):
    out = subprocess.run(
        [sys.executable, AUDIT, "--ledger", ledger] + list(extra),
        capture_output=True, text=True, timeout=60)
    return out.returncode, json.loads(out.stdout)


def digest(path):
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def main():
    tmp = tempfile.mkdtemp(prefix="m66-evidence-")
    ledger = os.path.join(tmp, "recovery.jsonl")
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

    now = time.time()
    crash_plan = plan([action("lane:lane-1", now),
                       action("lane:lane-2", now),
                       action("lane:lane-3", now)], now)
    plan_path = os.path.join(tmp, "plan.json")
    with open(plan_path, "w", encoding="utf-8") as handle:
        json.dump(crash_plan, handle)

    proc = subprocess.Popen(
        [sys.executable, EXECUTOR, "--plan", plan_path,
         "--policy", policy_path, "--ledger", ledger],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    deadline = time.time() + 60
    while not os.path.exists(hook2_started):
        if time.time() > deadline or proc.poll() is not None:
            break
        time.sleep(0.05)
    check("hook2 reached before kill", os.path.exists(hook2_started))
    proc.send_signal(signal.SIGKILL)
    proc.wait(timeout=30)
    check("executor killed mid-plan",
          proc.returncode == -signal.SIGKILL,
          "returncode=%s" % proc.returncode)
    time.sleep(0.5)

    before = digest(ledger)
    rc, report = run_audit(ledger, "--plan", plan_path,
                           "--cooldown-s", "900")
    check("audit exit 1 (findings)", rc == 1, "rc=%d" % rc)
    check("audit left ledger bytes unchanged", digest(ledger) == before)
    orphans = report["orphans"]
    check("exactly one orphan: lane-2, still cooling",
          len(orphans) == 1
          and orphans[0]["subject"] == "lane:lane-2"
          and orphans[0]["still_cooling"] is True
          and orphans[0]["cooldown_until"] > time.time(),
          json.dumps([{k: o[k] for k in
                       ("subject", "age_s", "still_cooling")}
                      for o in orphans]))
    statuses = [a["status"] for a in report["plan_check"]["actions"]]
    check("plan check: executed / orphan_started / never_started",
          statuses == ["executed", "orphan_started", "never_started"]
          and report["plan_check"]["plan_consumed"] is True,
          json.dumps(statuses))
    check("counts: rows=4 paired=1 orphans=1 corrupt=0 anomalies=0",
          report["counts"]["rows"] == 4
          and report["counts"]["paired_results"] == 1
          and report["counts"]["orphans"] == 1
          and report["counts"]["corrupt_lines"] == 0
          and report["counts"]["anomalies"] == 0,
          json.dumps(report["counts"]))

    # Corrupt-line ledger: audit reports the torn line and still
    # reconciles the rest; executor would fail closed on it.
    corrupt_ledger = os.path.join(tmp, "corrupt.jsonl")
    with open(ledger, encoding="utf-8") as handle:
        good = handle.read()
    with open(corrupt_ledger, "w", encoding="utf-8") as handle:
        handle.write(good + "{torn-half-line\n")
    rc, report = run_audit(corrupt_ledger)
    check("corrupt line reported, rest still audited",
          rc == 1
          and report["corrupt"] == [{
              "line": 5, "kind": "not_json",
              "preview": "{torn-half-line"}]
          and report["counts"]["paired_results"] == 1
          and len(report["orphans"]) == 1,
          json.dumps(report["corrupt"]))

    # Clean ledger: normal 2-action execution audits clean, exit 0.
    ledger2 = os.path.join(tmp, "recovery2.jsonl")
    now2 = time.time()
    normal_path = os.path.join(tmp, "plan-normal.json")
    with open(normal_path, "w", encoding="utf-8") as handle:
        json.dump(plan([action("lane:lane-7", now2),
                        action("lane:lane-8", now2)], now2), handle)
    out = subprocess.run(
        [sys.executable, EXECUTOR, "--plan", normal_path,
         "--policy", policy_path, "--ledger", ledger2],
        capture_output=True, text=True, timeout=60)
    rc, report = run_audit(ledger2, "--plan", normal_path)
    check("clean ledger audits clean exit 0",
          out.returncode == 0 and rc == 0 and report["clean"] is True
          and report["counts"]["paired_results"] == 2,
          "exec_rc=%d audit_rc=%d" % (out.returncode, rc))

    summary = {"tmp": tmp, "checks": checks,
               "passed": sum(1 for c in checks if c["ok"]),
               "total": len(checks)}
    print(json.dumps(summary, indent=2))
    return 0 if summary["passed"] == summary["total"] else 1


if __name__ == "__main__":
    sys.exit(main())
```
