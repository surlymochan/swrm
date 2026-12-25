# M70 slice 2 real evidence: escalation-hook bounded retry (#459)

Measured 2026-12-25 (Asia/Singapore) on main `6311a0c` (slice 1
PR #460 merged, CI run 51790801741, 10/10 checks pass after a
queue-cancelled macos leg was rerun), Python 3.12.3, Linux
x86_64. Every number below comes from driving the real CLIs as
separate OS processes in an isolated temp home: the real
executor `bin/guardian_recovery_exec.py` was SIGKILLed mid-hook
to create a genuine orphan, and the real supervision loop
`bin/guardian_cycle.py --loop --recovery-audit-ledger <ledger>
--recovery-audit-cooldown-s 900
--recovery-audit-escalate-after-cycles 2
--recovery-audit-escalation-hook-json '[...]'` plus the M70
retry options audited the ledger each cycle. A driver script
spawned both CLIs and asserted each item (15 checks, 15 passed,
driver exit 0); it is reproduced in the appendix. Nothing is
estimated; no host-identifying information is included.

## Setup

- Crash plan minted at driver start (fresh, real clock): 3
  `reschedule_unsent` actions (`lane:lane-1/2/3`). Policy
  `max_actions 5, cooldown_s 900, per_subject_cap 2`, one hook
  appending its subject to a marker file; for `lane:lane-2` it
  writes a started file and sleeps 60s, so the executor is
  provably inside hook 2 when killed.
- Escalation hooks: real subprocesses appending each stdin
  context JSON to a per-scenario log; the exit code of the n-th
  firing comes from a per-scenario plan file (e.g. `3` then
  `0` = fail once, then succeed; `sleep` = hang inside the
  hook).
- Cycle subject `resource:local-host` (real host sample), audit
  cooldown 900s and escalation threshold 2 cycles in every
  enabled run. The orphan findings fingerprint throughout was
  `dde7434c624d5bb2`.

## A0. Genuine orphan via SIGKILL

The executor reached hook 2 (started file present) and was
SIGKILLed (returncode -9), leaving `lane:lane-2` as an
`action_started` orphan with no result row.

## A. Failed hook retried after cooldown, success deduped

With `--recovery-audit-escalation-hook-max-attempts 3
--recovery-audit-escalation-hook-retry-after-cycles 2` and a
hook exiting 3 on its first firing and 0 on its second, a
5-cycle supervised run exited 0, all cycles `ok`:
`escalation_hook_fired` 0,1,0,1,0,
`escalation_hook_failed` 0,1,0,0,0 and
`escalation_hook_attempts` 0,1,1,2,2. The failure at cycle
index 1 was not retried on the next escalated cycle (cooldown
2), was retried exactly once at cycle index 3, succeeded, and
did not fire again while the fingerprint stayed escalated.
Both hook contexts carried the same fingerprint
`dde7434c624d5bb2`, `attempt` 1 then 2 and `max_attempts` 3,
with no ledger path anywhere. The dedupe state recorded
`status: done, attempts: 2, exit_code: 0`.

A fresh supervisor process on the same state dir ran 3 more
cycles: streaks rebuilt and re-escalated, but
`escalation_hook_fired` stayed 0,0,0, attempts stayed 2,2,2
and the hook log still held exactly 2 firings. Durable dedupe,
not process memory, suppresses the repeat after success.

`--history-summary` over the accumulated 8 audit cycles
reported `escalation_hook_fired_total: 2,
escalation_hook_failed_total: 1,
escalation_hook_attempts_max: 2, cycles_escalated: 6,
distinct_findings_fingerprints: 1`.

## B. Exhaustion stops retry and is visible

With `--recovery-audit-escalation-hook-max-attempts 2` (default
cooldown 1) and a hook always exiting 3, a 5-cycle run exited 0
with status `ok`: fired 0,1,1,0,0, failed 0,1,1,0,0, attempts
0,1,2,2,2 — the retry happened on the next escalated cycle,
the bound was then exhausted, and no further firing occurred.
The dedupe state recorded `status: exhausted,
last_outcome: failed, attempts: 2, exit_code: 3`. A restarted
supervisor (3 cycles, re-escalating) fired nothing and the
state stayed `exhausted`; the hook log held exactly 2 firings.
Hook failure never failed the loop.

## C. Default without retry options is exactly M69

The same orphan ledger, threshold and a fail-then-succeed hook,
but no retry options: a 4-cycle run exited 0, fired 0,1,0,0,
failed 0,1,0,0, the hook log held exactly 1 firing (the
failure was not retried), no `escalation_hook_attempts` key
appeared in any history line, the hook context carried no
`attempt` field, and the dedupe state was the M69 shape
(`status: failed, exit_code: 3`, no `attempts` /
`retry_in_cycles` keys).

## D. Supervisor SIGKILLed mid-hook: bound never exceeded

With `--recovery-audit-escalation-hook-max-attempts 2
--recovery-audit-escalation-hook-retry-after-cycles 1` and a
hook that hangs (`sleep`) on its first firing and exits 0 on
its second, the supervisor process group was SIGKILLed while
provably inside the hook (started file present, returncode
-9). The persisted dedupe state was `status: running,
attempts: 1, retry_in_cycles: 1` — the interrupted attempt
was already counted before the hook ran. A restarted
supervisor ran 4 cycles and exited 0: attempts recorded
0,1,2,2,2 across the whole scenario history (including the
pre-kill cycle), fired 0,0,1,0,0, exactly one retry (attempt
2) succeeded, the state ended `status: done, attempts: 2`,
and the hook log held exactly 2 firings — the bound of 2 was
never exceeded despite the crash.

## E. Configuration errors exit 2

Each exited 2 before any cycle: max-attempts without the hook;
retry-after-cycles without max-attempts; max-attempts 0;
retry-after-cycles 0; max-attempts without
`--recovery-audit-ledger`.

## Ledger integrity

Ledger bytes were unchanged (sha256 identical) after all
supervised cycles in every scenario: the audit and the hook
remain read-only with respect to the executor ledger.

## Appendix: driver

```python
#!/usr/bin/env python3
"""M70 slice 2 real bounded-retry evidence driver (#459).

Drives the real CLIs as separate OS processes: the real executor
(bin/guardian_recovery_exec.py) is SIGKILLed mid-hook to create a
genuine orphan, and the real supervision loop
(bin/guardian_cycle.py --loop --recovery-audit-ledger ...
--recovery-audit-escalate-after-cycles 2
--recovery-audit-escalation-hook-json ...
--recovery-audit-escalation-hook-max-attempts N
--recovery-audit-escalation-hook-retry-after-cycles M) must
retry a failed escalation hook after the cooldown until it
succeeds and then dedupe, stop visibly at exhaustion, leave the
no-retry default exactly M69, and never exceed the attempt
bound when the supervisor itself is SIGKILLed mid-hook.
Prints PASS/FAIL per assertion and a JSON summary; exit 0 only
if every assertion passes.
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
            "reason": "m70 evidence",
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
        capture_output=True, text=True, timeout=180)
    try:
        payload = json.loads(out.stdout)
    except ValueError:
        payload = {"unparsable_stdout": out.stdout[:200],
                   "stderr": out.stderr[:200]}
    return out.returncode, payload


def audit_args(ledger, *extra):
    return ["--recovery-audit-ledger", ledger,
            "--recovery-audit-cooldown-s", "900",
            "--recovery-audit-escalate-after-cycles", "2"] + list(extra)


def history_entries(state):
    path = os.path.join(state, "history.jsonl")
    with open(path, encoding="utf-8") as handle:
        return [json.loads(ln) for ln in handle if ln.strip()]


def cycle_counts(state, offset=0):
    entries = [e for e in history_entries(state)
               if e["kind"] == "cycle"][offset:]
    return [e["recovery_audit_counts"] for e in entries]


def hook_state(state):
    path = os.path.join(state, "recovery-audit-escalation-hook.json")
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def main():
    tmp = tempfile.mkdtemp(prefix="m70-evidence-")
    ran = os.path.join(tmp, "ran.txt")
    hook2_started = os.path.join(tmp, "hook2-started")
    exec_hook = (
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
                  "argv": [sys.executable, "-c", exec_hook, "{subject}"],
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

    # Escalation hook factory: appends the stdin context per
    # firing to its own log; the exit code (or "sleep") for the
    # n-th firing comes from its plan file, one token per line.
    def make_hook(name, exit_plan):
        log = os.path.join(tmp, name + ".log")
        plan_path = os.path.join(tmp, name + ".plan")
        with open(plan_path, "w", encoding="utf-8") as handle:
            handle.write("\n".join(str(x) for x in exit_plan) + "\n")
        script = (
            "import json, os, sys, time\n"
            "context = json.loads(sys.stdin.read())\n"
            "log = %r\n"
            "prior = 0\n"
            "if os.path.exists(log):\n"
            "    prior = len(open(log).read().splitlines())\n"
            "with open(log, 'a') as fh:\n"
            "    fh.write(json.dumps(context) + '\\n')\n"
            "tokens = open(%r).read().split()\n"
            "token = tokens[min(prior, len(tokens) - 1)]\n"
            "if token == 'sleep':\n"
            "    open(%r, 'w').write('x')\n"
            "    time.sleep(60)\n"
            "sys.exit(int(token))\n"
            % (log, plan_path, os.path.join(tmp, name + ".started")))
        hook_json = json.dumps([sys.executable, "-c", script])

        def firings():
            if not os.path.exists(log):
                return []
            with open(log, encoding="utf-8") as handle:
                return [json.loads(ln) for ln in handle if ln.strip()]

        return hook_json, firings

    # A0. Genuine orphan via SIGKILLed real executor.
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
    check("A0 executor hook reached before kill",
          os.path.exists(hook2_started))
    proc.send_signal(signal.SIGKILL)
    proc.wait(timeout=30)
    check("A0 executor killed mid-plan (genuine orphan)",
          proc.returncode == -signal.SIGKILL,
          "returncode=%s" % proc.returncode)
    time.sleep(0.5)
    ledger_before = digest(ledger)

    # A. Fail, cooldown, succeed, dedupe (max 3, retry after 2).
    hook_json, firings = make_hook("hook-a", [3, 0])
    state_a = os.path.join(tmp, "state-a")
    retry_a = ["--recovery-audit-escalation-hook-json", hook_json,
               "--recovery-audit-escalation-hook-max-attempts", "3",
               "--recovery-audit-escalation-hook-retry-after-cycles",
               "2"]
    rc, payload = run_cycle(
        state_a, "--loop", "--interval", "1", "--max-cycles", "5",
        *audit_args(ledger, *retry_a))
    counts = cycle_counts(state_a)
    fired = [c["escalation_hook_fired"] for c in counts]
    failed = [c["escalation_hook_failed"] for c in counts]
    attempts = [c["escalation_hook_attempts"] for c in counts]
    check("A failed hook retried after cooldown, then deduped",
          rc == 0 and payload.get("status") == "ok"
          and fired == [0, 1, 0, 1, 0]
          and failed == [0, 1, 0, 0, 0]
          and attempts == [0, 1, 1, 2, 2]
          and len(firings()) == 2,
          "rc=%d fired=%s failed=%s attempts=%s firings=%d"
          % (rc, fired, failed, attempts, len(firings())))
    ctxs = firings()
    check("A contexts carry attempt/max_attempts, same fingerprint",
          [c.get("attempt") for c in ctxs] == [1, 2]
          and [c.get("max_attempts") for c in ctxs] == [3, 3]
          and ctxs[0]["fingerprint"] == ctxs[1]["fingerprint"]
          and "ledger" not in json.dumps(ctxs),
          json.dumps(ctxs))
    doc = hook_state(state_a)
    check("A state done with attempts=2",
          doc.get("status") == "done" and doc.get("attempts") == 2
          and doc.get("exit_code") == 0, json.dumps(doc))
    # Restart: re-escalates, success stays deduped.
    rc, payload = run_cycle(
        state_a, "--loop", "--interval", "1", "--max-cycles", "3",
        *audit_args(ledger, *retry_a))
    counts = cycle_counts(state_a, offset=5)
    check("A restart does not refire after success",
          rc == 0 and len(firings()) == 2
          and [c["escalation_hook_fired"] for c in counts] == [0, 0, 0]
          and [c["escalation_hook_attempts"] for c in counts]
          == [2, 2, 2],
          "rc=%d firings=%d" % (rc, len(firings())))
    rc, summary = run_cycle(state_a, "--history-summary")
    audit = summary.get("recovery_audit", {})
    check("A summary fired/failed totals + attempts_max",
          rc == 0
          and audit.get("escalation_hook_fired_total") == 2
          and audit.get("escalation_hook_failed_total") == 1
          and audit.get("escalation_hook_attempts_max") == 2,
          json.dumps(audit))

    # B. Exhaustion: max 2, always failing, stops visibly.
    hook_json, firings = make_hook("hook-b", [3])
    state_b = os.path.join(tmp, "state-b")
    retry_b = ["--recovery-audit-escalation-hook-json", hook_json,
               "--recovery-audit-escalation-hook-max-attempts", "2"]
    rc, payload = run_cycle(
        state_b, "--loop", "--interval", "1", "--max-cycles", "5",
        *audit_args(ledger, *retry_b))
    counts = cycle_counts(state_b)
    fired = [c["escalation_hook_fired"] for c in counts]
    failed = [c["escalation_hook_failed"] for c in counts]
    attempts = [c["escalation_hook_attempts"] for c in counts]
    doc = hook_state(state_b)
    check("B exhaustion stops retry, visible, loop ok",
          rc == 0 and payload.get("status") == "ok"
          and fired == [0, 1, 1, 0, 0]
          and failed == [0, 1, 1, 0, 0]
          and attempts == [0, 1, 2, 2, 2]
          and len(firings()) == 2
          and doc.get("status") == "exhausted"
          and doc.get("last_outcome") == "failed"
          and doc.get("attempts") == 2,
          "rc=%d fired=%s attempts=%s state=%s"
          % (rc, fired, attempts, json.dumps(doc)))
    rc, payload = run_cycle(
        state_b, "--loop", "--interval", "1", "--max-cycles", "3",
        *audit_args(ledger, *retry_b))
    check("B restart after exhaustion never refires",
          rc == 0 and len(firings()) == 2
          and hook_state(state_b).get("status") == "exhausted",
          "rc=%d firings=%d" % (rc, len(firings())))

    # C. Default (no retry options): exactly M69, failure lost.
    hook_json, firings = make_hook("hook-c", [3, 0])
    state_c = os.path.join(tmp, "state-c")
    rc, payload = run_cycle(
        state_c, "--loop", "--interval", "1", "--max-cycles", "4",
        *audit_args(ledger,
                    "--recovery-audit-escalation-hook-json", hook_json))
    counts = cycle_counts(state_c)
    doc = hook_state(state_c)
    check("C default failure not retried, no attempts fields",
          rc == 0 and payload.get("status") == "ok"
          and [c["escalation_hook_fired"] for c in counts]
          == [0, 1, 0, 0]
          and [c["escalation_hook_failed"] for c in counts]
          == [0, 1, 0, 0]
          and all("escalation_hook_attempts" not in c for c in counts)
          and len(firings()) == 1
          and "attempt" not in firings()[0]
          and doc.get("status") == "failed"
          and "attempts" not in doc
          and "retry_in_cycles" not in doc,
          "rc=%d firings=%d state=%s"
          % (rc, len(firings()), json.dumps(doc)))

    # D. Supervisor SIGKILLed mid-hook: attempt counted in the
    # persisted running state, restart retries within the bound.
    hook_json, firings = make_hook("hook-d", ["sleep", 0])
    state_d = os.path.join(tmp, "state-d")
    retry_d = ["--recovery-audit-escalation-hook-json", hook_json,
               "--recovery-audit-escalation-hook-max-attempts", "2",
               "--recovery-audit-escalation-hook-retry-after-cycles",
               "1"]
    proc = subprocess.Popen(
        [sys.executable, CYCLE, "--state-dir", state_d,
         "--subject", "resource:local-host",
         "--loop", "--interval", "1", "--max-cycles", "5"]
        + audit_args(ledger, *retry_d),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        start_new_session=True)
    started = os.path.join(tmp, "hook-d.started")
    deadline = time.time() + 60
    while not os.path.exists(started):
        if time.time() > deadline or proc.poll() is not None:
            break
        time.sleep(0.05)
    check("D hook reached before supervisor kill",
          os.path.exists(started))
    os.killpg(proc.pid, signal.SIGKILL)
    proc.wait(timeout=30)
    doc = hook_state(state_d)
    check("D crash left running state with attempt counted",
          proc.returncode == -signal.SIGKILL
          and doc.get("status") == "running"
          and doc.get("attempts") == 1
          and doc.get("retry_in_cycles") == 1,
          "rc=%s state=%s" % (proc.returncode, json.dumps(doc)))
    rc, payload = run_cycle(
        state_d, "--loop", "--interval", "1", "--max-cycles", "4",
        *audit_args(ledger, *retry_d))
    counts = cycle_counts(state_d)
    fired = [c["escalation_hook_fired"] for c in counts]
    attempts = [c["escalation_hook_attempts"] for c in counts]
    doc = hook_state(state_d)
    check("D restart retries once within bound, then dedupes",
          rc == 0 and payload.get("status") == "ok"
          and len(firings()) == 2
          and [c.get("attempt") for c in firings()] == [1, 2]
          and attempts[-4:] == [1, 2, 2, 2]
          and fired[-4:] == [0, 1, 0, 0]
          and doc.get("status") == "done"
          and doc.get("attempts") == 2,
          "rc=%d fired=%s attempts=%s firings=%d"
          % (rc, fired, attempts, len(firings())))

    # E. Configuration errors exit 2 before any cycle.
    hook_json, _ = make_hook("hook-e", [0])
    bad = [
        audit_args(ledger,
                   "--recovery-audit-escalation-hook-max-attempts",
                   "2"),
        audit_args(ledger,
                   "--recovery-audit-escalation-hook-json", hook_json,
                   "--recovery-audit-escalation-hook-"
                   "retry-after-cycles", "2"),
        audit_args(ledger,
                   "--recovery-audit-escalation-hook-json", hook_json,
                   "--recovery-audit-escalation-hook-max-attempts",
                   "0"),
        audit_args(ledger,
                   "--recovery-audit-escalation-hook-json", hook_json,
                   "--recovery-audit-escalation-hook-max-attempts",
                   "2",
                   "--recovery-audit-escalation-hook-"
                   "retry-after-cycles", "0"),
        ["--recovery-audit-escalation-hook-max-attempts", "2"],
    ]
    codes = []
    for i, extra in enumerate(bad):
        rc, _ = run_cycle(os.path.join(tmp, "state-e%d" % i),
                          "--loop", "--interval", "1",
                          "--max-cycles", "2", *extra)
        codes.append(rc)
    check("E retry configuration errors exit 2",
          codes == [2] * len(bad), "codes=%s" % codes)

    check("ledger bytes unchanged by all supervised cycles",
          digest(ledger) == ledger_before)

    passed = sum(1 for c in checks if c["ok"])
    print(json.dumps({"passed": passed, "total": len(checks),
                      "tmp": tmp}, sort_keys=True))
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
```
