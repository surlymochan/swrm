# M65 slice 2 real evidence: recovery executor crash durability (#434)

Measured 2026-12-24 on main `1da62dd` (slice 1 PR #435 merged,
CI run 51533784031 attempt 3, 10/10; attempts 1-2 lost the macos
py3.11/py3.13 legs to runner queue cancellation). Every number
below comes from driving the real CLI
`python3 bin/guardian_recovery_exec.py` as a separate OS process
in an isolated temp home, SIGKILLing it mid-hook, and reading the
recovery ledger and hook marker file back afterwards. A driver
script spawned the CLI and asserted each item (7 checks, 7
passed, driver exit 0); it is reproduced in the appendix.
Nothing is estimated; no host-identifying information is
included.

## Setup

- Plan: 3 `reschedule_unsent` actions (`lane:lane-1/2/3`),
  minted at driver start (fresh, real clock, no `--now`).
- Policy: `max_actions 5, cooldown_s 900, per_subject_cap 2`,
  one hook for `reschedule_unsent` that appends its subject to a
  marker file; for `lane:lane-2` it then writes a started file
  and sleeps 60s, so the executor is provably inside hook 2
  when killed.

## A. SIGKILL mid-plan leaves a complete audit chain

The driver waited for hook 2's started file, then SIGKILLed the
executor (returncode -9). Ledger read back afterwards, exactly:

```
plan_consumed    -
action_started   lane:lane-1
executed         lane:lane-1
action_started   lane:lane-2
```

No `action_started` for `lane:lane-3` (never started), no result
row for `lane:lane-2` (outcome uncertain, by design). The hook
marker file independently shows hooks ran for `lane:lane-1` and
`lane:lane-2`, never `lane:lane-3` — the ledger chain and the
real hook executions agree. Before M65 this crash left only the
`plan_consumed` marker.

## B. Crashed action still cools down

A freshly minted plan carrying the same `lane:lane-2` action
fingerprint was rejected without running the hook:
"same fingerprint executed 1s ago, inside cooldown 900s" —
the `action_started` row counts toward per-fingerprint
cooldown even though no result row exists.

## C. Crashed plan cannot replay

Re-running the original crashed plan was refused wholesale
(0 executed, 3 rejected, "already consumed") — M63
single-consumption is unchanged by the incremental ledger.

## D. Normal execution row order

A clean 2-action plan on a fresh ledger exited 0 with
`executed=2` and ledger rows exactly
`plan_consumed, action_started, executed, action_started,
executed`.

## Acceptance mapping (epic #432)

1. Write-ahead before hook, fail-closed — slice 1 unit tests
   (`test_started_append_failure_runs_zero_hooks`) + section A.
2. Incremental result append, failure stops later hooks —
   slice 1 unit tests
   (`test_result_append_failure_stops_later_hooks`,
   `test_result_append_lock_timeout_fails_loud`) + section A/D.
3. Rejected rows recorded in the decision critical section —
   slice 1 unit tests
   (`test_row_order_marker_rejected_started_result`,
   `test_all_rejected_recorded_immediately_no_marker`).
4. `action_started` counts for cooldown — section B +
   `test_started_without_result_counts_for_cooldown`.
5. Default behaviour unchanged (no policy / dry-run /
   freshness / single-consumption / lock / legacy rows) —
   existing executor suite, 94 targeted tests OK locally,
   full CI 10/10 on PR #435.
6. Real crash evidence — sections A-D, driver 7/7.

## Appendix: driver

```python
#!/usr/bin/env python3
"""M65 slice 2 real crash-durability evidence driver (#434).

Runs the real executor CLI (bin/guardian_recovery_exec.py) in an
isolated temp home, SIGKILLs it mid-hook, and independently reads
back the recovery ledger. Prints PASS/FAIL per assertion and a
JSON summary; exit 0 only if every assertion passes.
"""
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
checks = []


def check(name, ok, detail=""):
    checks.append({"name": name, "ok": bool(ok), "detail": detail})
    print("%s %s %s" % ("PASS" if ok else "FAIL", name, detail))


def action(subject, now):
    episode = now - 600
    return {"subject": subject, "action": "reschedule_unsent",
            "fingerprint": planner._fingerprint(
                subject, "reschedule_unsent", episode),
            "reason": "m65 evidence",
            "evidence": {"episode_started_at": episode,
                         "episode_ended_at": now - 60, "blocked": 1},
            "planned_at": now}


def plan(actions, now):
    return {"schema": planner.SCHEMA, "generated_at": now,
            "policy": dict(planner.DEFAULT_POLICY),
            "actions": actions, "skipped": [], "truncated": 0,
            "counts": {"candidates": len(actions),
                       "planned": len(actions), "skipped": 0}}


def read_ledger(path):
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def main():
    tmp = tempfile.mkdtemp(prefix="m65-evidence-")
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
    check("executor killed mid-plan", proc.returncode == -signal.SIGKILL,
          "returncode=%s" % proc.returncode)
    time.sleep(0.5)

    rows = read_ledger(ledger)
    seq = [(r["result"], r.get("subject")) for r in rows]
    check("ledger after SIGKILL is marker+started/executed lane-1"
          "+started lane-2 only",
          seq == [("plan_consumed", None),
                  ("action_started", "lane:lane-1"),
                  ("executed", "lane:lane-1"),
                  ("action_started", "lane:lane-2")],
          json.dumps(seq))
    with open(ran, encoding="utf-8") as handle:
        ran_lines = handle.read().splitlines()
    check("hooks actually ran: lane-1 and lane-2, never lane-3",
          ran_lines == ["lane:lane-1", "lane:lane-2"],
          json.dumps(ran_lines))

    # Fresh plan, same lane-2 fingerprint: started-without-result
    # must still cool down.
    now2 = time.time()
    fresh = plan([action("lane:lane-2", now)], now2)
    fresh_path = os.path.join(tmp, "plan-fresh.json")
    with open(fresh_path, "w", encoding="utf-8") as handle:
        json.dump(fresh, handle)
    out = subprocess.run(
        [sys.executable, EXECUTOR, "--plan", fresh_path,
         "--policy", policy_path, "--ledger", ledger],
        capture_output=True, text=True, timeout=60)
    outcome = json.loads(out.stdout)
    check("crashed lane-2 fingerprint rejected by cooldown",
          out.returncode == 1
          and outcome["counts"]["executed"] == 0
          and "cooldown" in outcome["results"][0]["reason"],
          outcome["results"][0]["reason"])

    # Replay of the crashed plan: single-consumption still refuses.
    out = subprocess.run(
        [sys.executable, EXECUTOR, "--plan", plan_path,
         "--policy", policy_path, "--ledger", ledger],
        capture_output=True, text=True, timeout=60)
    outcome = json.loads(out.stdout)
    check("crashed plan replay refused (already consumed)",
          outcome["counts"]["executed"] == 0
          and outcome["counts"]["rejected"] == 3
          and "already consumed" in outcome["results"][0]["reason"])

    # Normal complete execution on a fresh ledger: exact row order.
    ledger2 = os.path.join(tmp, "recovery2.jsonl")
    now3 = time.time()
    normal = plan([action("lane:lane-7", now3),
                   action("lane:lane-8", now3)], now3)
    normal_path = os.path.join(tmp, "plan-normal.json")
    with open(normal_path, "w", encoding="utf-8") as handle:
        json.dump(normal, handle)
    out = subprocess.run(
        [sys.executable, EXECUTOR, "--plan", normal_path,
         "--policy", policy_path, "--ledger", ledger2],
        capture_output=True, text=True, timeout=60)
    outcome = json.loads(out.stdout)
    rows2 = read_ledger(ledger2)
    check("normal execution row order and counts",
          out.returncode == 0
          and outcome["counts"]["executed"] == 2
          and [r["result"] for r in rows2] ==
          ["plan_consumed", "action_started", "executed",
           "action_started", "executed"],
          json.dumps([r["result"] for r in rows2]))

    summary = {"tmp": tmp, "checks": checks,
               "ledger_after_kill": seq,
               "passed": sum(1 for c in checks if c["ok"]),
               "total": len(checks)}
    print(json.dumps(summary, indent=2))
    return 0 if summary["passed"] == summary["total"] else 1


if __name__ == "__main__":
    sys.exit(main())
```
