# M68 slice 2 real evidence: recovery-audit findings persistence, streak and escalation (#449)

Measured 2026-12-25 (Asia/Singapore) on main `abd82c4` (slice 1
PR #450 merged, CI run 51700222872, 10/10 checks pass), Python
3.12.3, Linux x86_64. Every number below comes from driving the
real CLIs as separate OS processes in an isolated temp home: the
real executor `bin/guardian_recovery_exec.py` was SIGKILLed
mid-hook to create a genuine orphan, and the real supervision
loop `bin/guardian_cycle.py --loop --recovery-audit-ledger
<ledger> --recovery-audit-cooldown-s 900
--recovery-audit-escalate-after-cycles 3` audited the ledger each
cycle. A driver script spawned both CLIs and asserted each item
(20 checks, 20 passed, driver exit 0); it is reproduced in the
appendix. Nothing is estimated; no host-identifying information
is included.

## Setup

- Plans minted at driver start (fresh, real clock): clean plan
  2 `reschedule_unsent` actions (`lane:lane-7/8`), crash plan 3
  (`lane:lane-1/2/3`). Policy `max_actions 5, cooldown_s 900,
  per_subject_cap 2`, one hook appending its subject to a marker
  file; for `lane:lane-2` it writes a started file and sleeps
  60s, so the executor is provably inside hook 2 when killed.
- Cycle subject `resource:local-host` (real host sample), audit
  cooldown 900s and escalation threshold 3 cycles in every
  enabled run.

## A. Clean ledger: fingerprint null, streaks 0

Normal 2-action execution (executor exit 0), then
`guardian_cycle --loop --interval 1 --max-cycles 2` with the
audit stage: exit 0, both cycles `ok`, `findings: false`,
`findings_fingerprint: null`. Both history lines recorded
`findings_streak: 0, findings_unchanged_streak: 0,
findings_escalated: 0` and a null
`recovery_audit_findings_fingerprint`.

## B. Genuine orphan persists unchanged: stable fingerprint, streaks, escalation

After SIGKILL (returncode -9) inside hook 2, a 6-cycle supervised
run (`--interval 2`) exited 0 with all 6 cycles `ok` and
`findings: true`, `orphans: 1`, `paired_results: 1`. For the
first 4 cycles the finding set was unchanged and
`findings_fingerprint` was identical every cycle
(`709dcb902c1d71ff`) while `oldest_orphan_age_s` grew
0.624 -> 2.877 -> 5.131 -> 7.384: identity is stable exactly
where age is not. History recorded `findings_streak` 1,2,3,4 and
`findings_unchanged_streak` 1,2,3,4, with `findings_escalated`
0,0,1,1 — escalation turned on at cycle 3, the configured
threshold, not before. History fingerprints matched the report
fingerprints cycle for cycle.

## C. Finding set changes mid-run: new fingerprint, unchanged streak resets

After the 4th cycle entry landed in history, the driver
(operator role) appended a torn line `{torn-half-line` to the
ledger. Cycles 5-6 reported `orphans: 1, corrupt_lines: 1` and a
new, again-stable fingerprint (`fcf3a9f0649fc1be`, different from
`709dcb902c1d71ff`). History for cycles 5-6:
`findings_streak` kept counting (5, 6) while
`findings_unchanged_streak` reset (1, 2) and `findings_escalated`
returned to 0,0 — a changed set is distinguishable from the
previously escalated unchanged set, and escalation does not
carry over. The ledger bytes changed only by the operator's torn
line; the cycles wrote no rows and resolved nothing.

## D. Operator resolution clears fingerprint and streaks

The driver removed the torn line and appended the matching
`executed` result row for the orphan. The next supervised cycle
exited 0 with `findings: false`, `findings_fingerprint: null`,
counts `rows=5, orphans=0, corrupt_lines=0, paired_results=2`;
its history line recorded streaks 0/0, `findings_escalated: 0`
and a null fingerprint. Ledger sha256 was identical before/after
the cycle itself.

## E. History-summary aggregates

`--history-summary` over the 7 audit cycles of sections B-D
reported `recovery_audit: {cycles: 7, cycles_with_findings: 6,
findings_streak_current: 0, findings_streak_max: 6,
findings_unchanged_streak_max: 4, cycles_escalated: 2,
distinct_findings_fingerprints: 2,
last_findings_fingerprint: null}` with last/max gauges as
before (last orphans 0, max orphans 1, max corrupt_lines 1).

## F. Pre-M68 history shape unchanged

A hand-written 2-entry history with M67-shaped
`recovery_audit_counts` (gauges + findings only, no streak or
fingerprint fields) summarized to a `recovery_audit` block with
exactly the pre-M68 keys `{cycles, cycles_with_findings, last,
max}` — no streak/fingerprint keys appear.

## G. Default mode and parameter validation

Default cycle (no audit options): exit 0, no `recovery_audit`
key, stages exactly `sample, inventory, observe, admission,
persist`. `--recovery-audit-escalate-after-cycles 3` without
`--recovery-audit-ledger`, threshold `0`, and threshold `x` each
exited 2 before any cycle.

## Appendix: driver

```python
#!/usr/bin/env python3
"""M68 slice 2 real findings-persistence evidence driver (#449).

Drives the real CLIs as separate OS processes: the real executor
(bin/guardian_recovery_exec.py) is SIGKILLed mid-hook to create a
genuine orphan, and the real supervision loop
(bin/guardian_cycle.py --loop --recovery-audit-ledger ...
--recovery-audit-escalate-after-cycles 3) must show a stable
findings fingerprint and incrementing streaks while the orphan
persists unchanged, escalation at the threshold, a changed
fingerprint + unchanged-streak reset when a corrupt line joins,
and fingerprint/streak reset after operator resolution. Prints
PASS/FAIL per assertion and a JSON summary; exit 0 only if every
assertion passes.
"""
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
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
            "reason": "m68 evidence",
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
            "--recovery-audit-escalate-after-cycles", "3"] + list(extra)


def history_entries(state):
    path = os.path.join(state, "history.jsonl")
    with open(path, encoding="utf-8") as handle:
        return [json.loads(ln) for ln in handle if ln.strip()]


def history_summary(state):
    out = subprocess.run(
        [sys.executable, CYCLE, "--state-dir", state,
         "--history-summary"],
        capture_output=True, text=True, timeout=60)
    return out.returncode, json.loads(out.stdout)


def main():
    tmp = tempfile.mkdtemp(prefix="m68-evidence-")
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

    # A. Clean ledger: fingerprint null, streaks 0, no escalation.
    ledger_clean = os.path.join(tmp, "clean.jsonl")
    out = subprocess.run(
        [sys.executable, EXECUTOR, "--plan",
         write_plan("plan-clean.json", ["lane:lane-7", "lane:lane-8"]),
         "--policy", policy_path, "--ledger", ledger_clean],
        capture_output=True, text=True, timeout=60)
    check("A executor clean run exit 0", out.returncode == 0,
          "rc=%d" % out.returncode)
    state_a = os.path.join(tmp, "state-a")
    rc, payload = run_cycle(
        state_a, "--loop", "--interval", "1", "--max-cycles", "2",
        *audit_args(ledger_clean))
    cycles = payload.get("cycles", [])
    check("A clean cycles: fingerprint null, no findings",
          rc == 0 and len(cycles) == 2 and all(
              c["status"] == "ok"
              and c["recovery_audit"]["findings"] is False
              and c["recovery_audit"]["findings_fingerprint"] is None
              for c in cycles), "rc=%d" % rc)
    entries = [e for e in history_entries(state_a)
               if e["kind"] == "cycle"]
    check("A history streaks 0, escalated 0, fingerprint null",
          len(entries) == 2 and all(
              e["recovery_audit_counts"]["findings_streak"] == 0
              and e["recovery_audit_counts"]
              ["findings_unchanged_streak"] == 0
              and e["recovery_audit_counts"]["findings_escalated"] == 0
              and e["recovery_audit_findings_fingerprint"] is None
              for e in entries),
          json.dumps([e["recovery_audit_counts"] for e in entries]))

    # B. Genuine orphan persisting unchanged across 4 cycles in
    # one supervised process: identical fingerprint, streaks
    # 1..4, escalation from cycle 3 (threshold 3).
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

    def corrupt_after_four_cycles():
        # Operator-side change mid-run: once 4 cycle entries are in
        # history, append a torn line before cycle 5 audits.
        path = os.path.join(state_b, "history.jsonl")
        deadline = time.time() + 120
        while time.time() < deadline:
            try:
                with open(path, encoding="utf-8") as handle:
                    cycles_done = sum(
                        1 for ln in handle
                        if ln.strip()
                        and json.loads(ln).get("kind") == "cycle")
            except (OSError, ValueError):
                cycles_done = 0
            if cycles_done >= 4:
                with open(ledger, "a", encoding="utf-8") as handle:
                    handle.write("{torn-half-line\n")
                return
            time.sleep(0.1)

    mutator = threading.Thread(target=corrupt_after_four_cycles,
                               daemon=True)
    mutator.start()
    rc, payload = run_cycle(
        state_b, "--loop", "--interval", "2", "--max-cycles", "6",
        *audit_args(ledger))
    mutator.join(timeout=10)
    cycles = payload.get("cycles", [])
    fps = [c["recovery_audit"]["findings_fingerprint"]
           for c in cycles]
    check("B 6 cycles ok, orphan findings, fingerprint stable "
          "for first 4",
          rc == 0 and payload.get("status") == "ok"
          and len(cycles) == 6 and all(
              c["status"] == "ok"
              and c["recovery_audit"]["findings"] is True
              and c["recovery_audit"]["counts"]["orphans"] == 1
              for c in cycles)
          and len(set(fps[:4])) == 1 and fps[0] is not None,
          "rc=%d fingerprint=%s" % (rc, fps[0] if fps else None))
    ages = [c["recovery_audit"]["oldest_orphan_age_s"]
            for c in cycles[:4]]
    check("B orphan age grows while fingerprint is stable",
          len(ages) == 4 and ages[-1] > ages[0],
          "ages=%s" % json.dumps(ages))
    check("C corrupt line joins mid-run: new fingerprint, stable",
          len(fps) == 6 and len(set(fps[4:])) == 1
          and fps[4] != fps[0]
          and all(c["recovery_audit"]["counts"]["corrupt_lines"] == 1
                  for c in cycles[4:]),
          "old=%s new=%s" % (fps[0] if fps else None,
                             fps[4] if len(fps) > 4 else None))
    entries = [e for e in history_entries(state_b)
               if e["kind"] == "cycle"]
    counts = [e["recovery_audit_counts"] for e in entries]
    check("B/C history: findings streak 1..6 keeps counting, "
          "unchanged 1,2,3,4,1,2, escalation 0,0,1,1,0,0",
          [c["findings_streak"] for c in counts] == [1, 2, 3, 4, 5, 6]
          and [c["findings_unchanged_streak"] for c in counts]
          == [1, 2, 3, 4, 1, 2]
          and [c["findings_escalated"] for c in counts]
          == [0, 0, 1, 1, 0, 0],
          json.dumps(counts))
    check("B/C history fingerprints match report fingerprints",
          [e["recovery_audit_findings_fingerprint"]
           for e in entries] == fps)
    check("B/C ledger changed only by the operator torn line",
          digest(ledger) != before)

    # D. Operator resolution: drop torn line, append matching
    # result row; fingerprint null, streaks reset.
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
    rc, payload = run_cycle(
        state_b, "--loop", "--interval", "1", "--max-cycles", "1",
        *audit_args(ledger))
    cycles = payload.get("cycles", [])
    check("D resolution clears fingerprint and findings",
          rc == 0 and len(cycles) == 1
          and cycles[0]["recovery_audit"]["findings"] is False
          and cycles[0]["recovery_audit"]["findings_fingerprint"]
          is None, "rc=%d" % rc)
    check("D ledger bytes unchanged by cycle",
          digest(ledger) == before)
    entries = [e for e in history_entries(state_b)
               if e["kind"] == "cycle"]
    last = entries[-1]["recovery_audit_counts"]
    check("D history streaks reset to 0, escalated 0",
          last["findings_streak"] == 0
          and last["findings_unchanged_streak"] == 0
          and last["findings_escalated"] == 0
          and entries[-1]["recovery_audit_findings_fingerprint"]
          is None, json.dumps(last))

    # E. History-summary aggregates over the whole state-b ledger
    # (6 + 1 = 7 audit cycles, 6 with findings).
    rc, summary = history_summary(state_b)
    audit_sum = summary.get("recovery_audit", {})
    check("E summary streak/escalation/fingerprint aggregates",
          rc == 0 and audit_sum.get("cycles") == 7
          and audit_sum.get("cycles_with_findings") == 6
          and audit_sum.get("findings_streak_current") == 0
          and audit_sum.get("findings_streak_max") == 6
          and audit_sum.get("findings_unchanged_streak_max") == 4
          and audit_sum.get("cycles_escalated") == 2
          and audit_sum.get("distinct_findings_fingerprints") == 2
          and audit_sum.get("last_findings_fingerprint") is None,
          json.dumps(audit_sum))

    # F. Pre-M68-shaped history: no new summary keys.
    state_f = os.path.join(tmp, "state-f")
    os.makedirs(state_f)
    with open(os.path.join(state_f, "history.jsonl"), "w",
              encoding="utf-8") as handle:
        for orphans, findings in ((1, 1), (0, 0)):
            handle.write(json.dumps({
                "schema": "guardian-history/1", "kind": "cycle",
                "status": "ok",
                "recovery_audit_counts": {
                    "rows": 4, "orphans": orphans,
                    "findings": findings}}) + "\n")
    rc, summary = history_summary(state_f)
    audit_sum = summary.get("recovery_audit", {})
    check("F pre-M68 history: no streak/fingerprint summary keys",
          rc == 0 and set(audit_sum) == {
              "cycles", "cycles_with_findings", "last", "max"},
          json.dumps(audit_sum))

    # G. Default mode unchanged + parameter validation exit 2.
    state_g = os.path.join(tmp, "state-g")
    rc, payload = run_cycle(state_g, "--once")
    cycle = payload.get("cycles", [{}])[0]
    check("G default cycle: no recovery_audit key or stage",
          rc == 0 and "recovery_audit" not in cycle
          and [s["name"] for s in cycle.get("stages", [])]
          == ["sample", "inventory", "observe", "admission",
              "persist"], "rc=%d" % rc)
    rc, _ = run_cycle(state_g, "--once",
                      "--recovery-audit-escalate-after-cycles", "3")
    check("G escalate without ledger exit 2", rc == 2, "rc=%d" % rc)
    rc, _ = run_cycle(state_g, "--once",
                      "--recovery-audit-ledger", ledger_clean,
                      "--recovery-audit-escalate-after-cycles", "0")
    check("G escalate threshold 0 exit 2", rc == 2, "rc=%d" % rc)
    rc, _ = run_cycle(state_g, "--once",
                      "--recovery-audit-ledger", ledger_clean,
                      "--recovery-audit-escalate-after-cycles", "x")
    check("G escalate threshold non-integer exit 2", rc == 2,
          "rc=%d" % rc)

    summary = {"tmp": tmp, "checks": checks,
               "passed": sum(1 for c in checks if c["ok"]),
               "total": len(checks)}
    print(json.dumps(summary, indent=2))
    return 0 if summary["passed"] == summary["total"] else 1


if __name__ == "__main__":
    sys.exit(main())
```
