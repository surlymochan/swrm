# M69 slice 2 real evidence: recovery-audit escalation one-shot hook (#454)

Measured 2026-12-25 (Asia/Singapore) on main `b234625` (slice 1
PR #455 merged, CI run 51746036013, 10/10 checks pass), Python
3.12.3, Linux x86_64. Every number below comes from driving the
real CLIs as separate OS processes in an isolated temp home: the
real executor `bin/guardian_recovery_exec.py` was SIGKILLed
mid-hook to create a genuine orphan, and the real supervision
loop `bin/guardian_cycle.py --loop --recovery-audit-ledger
<ledger> --recovery-audit-cooldown-s 900
--recovery-audit-escalate-after-cycles 2
--recovery-audit-escalation-hook-json '[...]'` audited the ledger
each cycle. A driver script spawned both CLIs and asserted each
item (21 checks, 21 passed, driver exit 0); it is reproduced in
the appendix. Nothing is estimated; no host-identifying
information is included.

## Setup

- Crash plan minted at driver start (fresh, real clock): 3
  `reschedule_unsent` actions (`lane:lane-1/2/3`). Policy
  `max_actions 5, cooldown_s 900, per_subject_cap 2`, one hook
  appending its subject to a marker file; for `lane:lane-2` it
  writes a started file and sleeps 60s, so the executor is
  provably inside hook 2 when killed.
- Escalation hook: a real subprocess appending
  `{argv_fp, context}` JSON lines to a log file; argv carries the
  `{fingerprint}` placeholder, context arrives on stdin.
- Cycle subject `resource:local-host` (real host sample), audit
  cooldown 900s and escalation threshold 2 cycles in every
  enabled run.

## A. Genuine orphan via SIGKILL

The executor reached hook 2 (started file present) and was
SIGKILLed (returncode -9), leaving `lane:lane-2` as an
`action_started` orphan with no result row.

## B. First crossing fires exactly once; sustained escalation does not repeat

A 4-cycle supervised run exited 0, all cycles `ok`.
`findings_escalated` recorded 0,1,1,1 and
`escalation_hook_fired` 0,1,0,0: the hook fired exactly once, at
cycle index 1, the first cycle at the threshold. The hook log
held exactly 1 firing with fingerprint `9805fbe8bfca3c67`; the
`{fingerprint}` argv placeholder was substituted with the same
value, and the stdin context was
`{schema: guardian-recovery-audit-escalation/1, fingerprint:
9805fbe8bfca3c67, findings_streak: 2,
findings_unchanged_streak: 2, escalate_after_cycles: 2, counts:
{orphans: 1, paired_results: 1, plans_consumed: 1, rows: 4,
corrupt_lines: 0, anomalies: 0, legacy_results: 0},
cycle_index: 1}` — no ledger path anywhere in the context. The
dedupe state file recorded `notified_fingerprint:
9805fbe8bfca3c67, status: done, exit_code: 0`. Ledger bytes were
unchanged by the supervised cycles (sha256 identical).

## C. Supervisor restart does not repeat

A fresh supervisor process on the same state dir ran 3 more
cycles: streaks rebuilt from zero, `findings_escalated` recorded
0,1,1 again, but `escalation_hook_fired` stayed 0,0,0 and the
hook log still held exactly 1 firing. Durable dedupe, not
process memory, suppresses the repeat.

## D. Changed fingerprint re-crosses and fires again

The driver (operator role) appended a torn line to the ledger.
The next 3-cycle run recorded `escalation_hook_fired` 0,1,0 and
the hook log grew to 2 firings; the second fingerprint
`542ecb3fa552973c` differs from `9805fbe8bfca3c67`.

## E. Resolution resets dedupe

The driver removed the torn line and appended the matching
`executed` result row for `lane:lane-2`. Two clean cycles fired
nothing and the dedupe state became `notified_fingerprint: null,
status: reset`.

## F. Same fingerprint re-escalates and fires after reset

Removing the resolution row restored the ledger to its original
orphan bytes (sha256 identical to section B). The next 3-cycle
run fired a third time, fingerprint `9805fbe8bfca3c67` again —
the firing sequence over the whole scenario was
`9805fbe8bfca3c67, 542ecb3fa552973c, 9805fbe8bfca3c67`.

## G. History-summary aggregates

`--history-summary` over the accumulated 15 audit cycles
reported `escalation_hook_fired_total: 3,
escalation_hook_failed_total: 0, cycles_escalated: 9,
distinct_findings_fingerprints: 2`.

## H. Hook failure visible, loop unaffected

With a hook exiting 3, a 3-cycle run exited 0 with status `ok`;
`escalation_hook_fired` 0,1,0 and `escalation_hook_failed`
0,1,0, dedupe state `status: failed, exit_code: 3`. The failed
firing is not retried while the same fingerprint stays
escalated.

## I. Hook timeout visible and bounded

With a hook sleeping 30s and
`--recovery-audit-escalation-hook-timeout-seconds 1`, the
3-cycle run exited 0 in 3.9s total, `escalation_hook_failed`
0,1,0, dedupe state `status: timeout`.

## J. Hookless default unchanged

The same orphan ledger and threshold without the hook option:
`findings_escalated` 0,1,1 as in M68, no
`escalation_hook_fired/failed` keys in history, and no
`recovery-audit-escalation-hook.json` state file created.

## K. Pre-M69 history shape unchanged

A hand-written M68-shaped history line (streak/escalation fields,
no hook fields) summarized with no
`escalation_hook_fired_total`/`escalation_hook_failed_total`
keys — nothing fabricated.

## L. Configuration errors exit 2

Each exited 2 before any cycle: hook without `--loop`; hook
without `--recovery-audit-escalate-after-cycles`; hook without
`--recovery-audit-ledger`; hook argv with unknown placeholder
`{subject}`; hook timeout without a hook.

## Appendix: driver

```python
#!/usr/bin/env python3
"""M69 slice 2 real escalation-hook evidence driver (#454).

Drives the real CLIs as separate OS processes: the real executor
(bin/guardian_recovery_exec.py) is SIGKILLed mid-hook to create a
genuine orphan, and the real supervision loop
(bin/guardian_cycle.py --loop --recovery-audit-ledger ...
--recovery-audit-escalate-after-cycles 2
--recovery-audit-escalation-hook-json ...) must fire the hook
exactly once when the identical findings fingerprint first
crosses the threshold, not repeat while it stays escalated, not
repeat after a supervisor restart, fire again for a changed
fingerprint that re-crosses, reset on resolution and fire again
when the same fingerprint re-escalates. Hook failure/timeout
must be visible in history without failing the loop, and the
hookless default must be unchanged. Prints PASS/FAIL per
assertion and a JSON summary; exit 0 only if every assertion
passes.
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
            "reason": "m69 evidence",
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
    tmp = tempfile.mkdtemp(prefix="m69-evidence-")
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

    # Escalation hook: appends {argv_fp, context} JSON per firing.
    hook_log = os.path.join(tmp, "escalation-hook.log")
    esc_hook = (
        "import json, sys\n"
        "context = json.loads(sys.stdin.read())\n"
        "with open(%r, 'a') as fh:\n"
        "    fh.write(json.dumps(dict(argv_fp=sys.argv[1],"
        " context=context)) + '\\n')\n" % hook_log)
    hook_json = json.dumps(
        [sys.executable, "-c", esc_hook, "{fingerprint}"])

    def hook_firings():
        if not os.path.exists(hook_log):
            return []
        with open(hook_log, encoding="utf-8") as handle:
            return [json.loads(ln) for ln in handle if ln.strip()]

    # A. Genuine orphan via SIGKILLed real executor.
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
    check("A executor hook reached before kill",
          os.path.exists(hook2_started))
    proc.send_signal(signal.SIGKILL)
    proc.wait(timeout=30)
    check("A executor killed mid-plan (genuine orphan)",
          proc.returncode == -signal.SIGKILL,
          "returncode=%s" % proc.returncode)
    time.sleep(0.5)
    ledger_before = digest(ledger)

    # B. First crossing fires exactly once; sustained escalation
    # does not repeat (threshold 2, 4 cycles).
    state = os.path.join(tmp, "state")
    rc, payload = run_cycle(
        state, "--loop", "--interval", "1", "--max-cycles", "4",
        *audit_args(ledger,
                    "--recovery-audit-escalation-hook-json", hook_json))
    firings = hook_firings()
    counts = cycle_counts(state)
    fp1 = firings[0]["context"]["fingerprint"] if firings else None
    check("B hook fired exactly once at first crossing",
          rc == 0 and payload.get("status") == "ok"
          and len(firings) == 1
          and [c["escalation_hook_fired"] for c in counts]
          == [0, 1, 0, 0]
          and [c["findings_escalated"] for c in counts]
          == [0, 1, 1, 1],
          "rc=%d firings=%d fp=%s" % (rc, len(firings), fp1))
    ctx = firings[0]["context"] if firings else {}
    check("B hook context structured, placeholder substituted",
          firings and firings[0]["argv_fp"] == fp1
          and ctx.get("schema")
          == "guardian-recovery-audit-escalation/1"
          and ctx.get("findings_streak") == 2
          and ctx.get("findings_unchanged_streak") == 2
          and ctx.get("escalate_after_cycles") == 2
          and ctx.get("counts", {}).get("orphans") == 1
          and ctx.get("cycle_index") == 1
          and "ledger" not in json.dumps(ctx),
          json.dumps(ctx))
    state_doc = hook_state(state)
    check("B dedupe state persisted (notified=fp, done)",
          state_doc.get("notified_fingerprint") == fp1
          and state_doc.get("status") == "done"
          and state_doc.get("exit_code") == 0,
          json.dumps(state_doc))
    check("B ledger bytes unchanged by supervised cycles",
          digest(ledger) == ledger_before)

    # C. Supervisor restart: streaks rebuild, same fingerprint
    # re-escalates, hook does not repeat.
    rc, payload = run_cycle(
        state, "--loop", "--interval", "1", "--max-cycles", "3",
        *audit_args(ledger,
                    "--recovery-audit-escalation-hook-json", hook_json))
    counts = cycle_counts(state, offset=4)
    check("C restart re-escalates but hook does not repeat",
          rc == 0 and payload.get("status") == "ok"
          and len(hook_firings()) == 1
          and [c["findings_escalated"] for c in counts] == [0, 1, 1]
          and [c["escalation_hook_fired"] for c in counts]
          == [0, 0, 0],
          "rc=%d firings=%d" % (rc, len(hook_firings())))

    # D. Torn line changes fingerprint; re-crossing fires again.
    with open(ledger, "a", encoding="utf-8") as handle:
        handle.write("{torn-half-line\n")
    rc, payload = run_cycle(
        state, "--loop", "--interval", "1", "--max-cycles", "3",
        *audit_args(ledger,
                    "--recovery-audit-escalation-hook-json", hook_json))
    firings = hook_firings()
    counts = cycle_counts(state, offset=7)
    fp2 = firings[1]["context"]["fingerprint"] \
        if len(firings) > 1 else None
    check("D changed fingerprint re-crosses and fires again",
          rc == 0 and len(firings) == 2 and fp2 is not None
          and fp2 != fp1
          and [c["escalation_hook_fired"] for c in counts]
          == [0, 1, 0],
          "old=%s new=%s" % (fp1, fp2))

    # E. Operator resolution resets dedupe.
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
    rc, payload = run_cycle(
        state, "--loop", "--interval", "1", "--max-cycles", "2",
        *audit_args(ledger,
                    "--recovery-audit-escalation-hook-json", hook_json))
    state_doc = hook_state(state)
    check("E resolution resets dedupe, no firing on clean cycles",
          rc == 0 and len(hook_firings()) == 2
          and state_doc.get("notified_fingerprint") is None
          and state_doc.get("status") == "reset",
          json.dumps(state_doc))

    # F. Same orphan returns (resolution row removed, ledger back
    # to original bytes): same fingerprint fires again.
    with open(ledger, "w", encoding="utf-8") as handle:
        handle.writelines(lines)
    check("F ledger restored to original orphan bytes",
          digest(ledger) == ledger_before)
    rc, payload = run_cycle(
        state, "--loop", "--interval", "1", "--max-cycles", "3",
        *audit_args(ledger,
                    "--recovery-audit-escalation-hook-json", hook_json))
    firings = hook_firings()
    check("F same fingerprint re-escalates and fires after reset",
          rc == 0 and len(firings) == 3
          and firings[2]["context"]["fingerprint"] == fp1,
          "firings=%d fps=%s" % (
              len(firings),
              [f["context"]["fingerprint"] for f in firings]))

    # G. Summary aggregates over the whole history.
    out = subprocess.run(
        [sys.executable, CYCLE, "--state-dir", state,
         "--history-summary"],
        capture_output=True, text=True, timeout=60)
    summary = json.loads(out.stdout).get("recovery_audit", {})
    check("G summary hook totals (3 fired, 0 failed)",
          out.returncode == 0
          and summary.get("escalation_hook_fired_total") == 3
          and summary.get("escalation_hook_failed_total") == 0,
          json.dumps(summary))

    # H. Hook failure: visible, loop stays ok, fires once only.
    fail_hook = json.dumps(
        [sys.executable, "-c", "import sys; sys.exit(3)"])
    state_h = os.path.join(tmp, "state-h")
    rc, payload = run_cycle(
        state_h, "--loop", "--interval", "1", "--max-cycles", "3",
        *audit_args(ledger,
                    "--recovery-audit-escalation-hook-json", fail_hook))
    counts = cycle_counts(state_h)
    check("H hook exit 3 visible, loop ok, no repeat",
          rc == 0 and payload.get("status") == "ok"
          and [c["escalation_hook_fired"] for c in counts]
          == [0, 1, 0]
          and [c["escalation_hook_failed"] for c in counts]
          == [0, 1, 0]
          and hook_state(state_h).get("status") == "failed"
          and hook_state(state_h).get("exit_code") == 3,
          "rc=%d" % rc)

    # I. Hook timeout: visible, bounded, loop stays ok.
    slow_hook = json.dumps(
        [sys.executable, "-c", "import time; time.sleep(30)"])
    state_i = os.path.join(tmp, "state-i")
    started_at = time.time()
    rc, payload = run_cycle(
        state_i, "--loop", "--interval", "1", "--max-cycles", "3",
        *audit_args(ledger,
                    "--recovery-audit-escalation-hook-json", slow_hook,
                    "--recovery-audit-escalation-hook-timeout-seconds",
                    "1"))
    elapsed = time.time() - started_at
    counts = cycle_counts(state_i)
    check("I hook timeout visible, bounded, loop ok",
          rc == 0 and payload.get("status") == "ok"
          and [c["escalation_hook_failed"] for c in counts]
          == [0, 1, 0]
          and hook_state(state_i).get("status") == "timeout"
          and elapsed < 20,
          "rc=%d elapsed=%.1fs" % (rc, elapsed))

    # J. Hookless default unchanged: no hook keys, no state file.
    state_j = os.path.join(tmp, "state-j")
    rc, payload = run_cycle(
        state_j, "--loop", "--interval", "1", "--max-cycles", "3",
        *audit_args(ledger))
    counts = cycle_counts(state_j)
    check("J no hook: escalated marked, no hook keys/state file",
          rc == 0
          and [c["findings_escalated"] for c in counts] == [0, 1, 1]
          and all("escalation_hook_fired" not in c for c in counts)
          and not os.path.exists(os.path.join(
              state_j, "recovery-audit-escalation-hook.json")),
          "rc=%d" % rc)

    # K. Pre-M69 history: no hook summary keys, no fabrication.
    state_k = os.path.join(tmp, "state-k")
    os.makedirs(state_k)
    with open(os.path.join(state_k, "history.jsonl"), "w",
              encoding="utf-8") as handle:
        handle.write(json.dumps({
            "schema": "guardian-history/1", "kind": "cycle",
            "status": "ok",
            "recovery_audit_counts": {
                "rows": 4, "orphans": 1, "findings": 1,
                "findings_streak": 3,
                "findings_unchanged_streak": 3,
                "findings_escalated": 1},
            "recovery_audit_findings_fingerprint": "abc123"}) + "\n")
    out = subprocess.run(
        [sys.executable, CYCLE, "--state-dir", state_k,
         "--history-summary"],
        capture_output=True, text=True, timeout=60)
    summary = json.loads(out.stdout).get("recovery_audit", {})
    check("K pre-M69 history: no hook summary keys",
          out.returncode == 0
          and "escalation_hook_fired_total" not in summary
          and "escalation_hook_failed_total" not in summary,
          json.dumps(summary))

    # L. Configuration errors exit 2, never silently ignored.
    state_l = os.path.join(tmp, "state-l")
    cases = [
        ("hook without --loop",
         ["--once"] + audit_args(
             ledger, "--recovery-audit-escalation-hook-json",
             hook_json)),
        ("hook without threshold",
         ["--loop", "--interval", "1", "--max-cycles", "2",
          "--recovery-audit-ledger", ledger,
          "--recovery-audit-escalation-hook-json", hook_json]),
        ("hook without ledger",
         ["--loop", "--interval", "1", "--max-cycles", "2",
          "--recovery-audit-escalate-after-cycles", "2",
          "--recovery-audit-escalation-hook-json", hook_json]),
        ("hook bad placeholder",
         ["--loop", "--interval", "1", "--max-cycles", "2"]
         + audit_args(ledger,
                      "--recovery-audit-escalation-hook-json",
                      json.dumps(["/bin/h", "{subject}"]))),
        ("timeout without hook",
         ["--loop", "--interval", "1", "--max-cycles", "2"]
         + audit_args(
             ledger,
             "--recovery-audit-escalation-hook-timeout-seconds", "5")),
    ]
    for name, extra in cases:
        rc, _ = run_cycle(state_l, *extra)
        check("L %s exit 2" % name, rc == 2, "rc=%d" % rc)

    summary = {"tmp": tmp, "checks": checks,
               "passed": sum(1 for c in checks if c["ok"]),
               "total": len(checks)}
    print(json.dumps(summary, indent=2))
    return 0 if summary["passed"] == summary["total"] else 1


if __name__ == "__main__":
    sys.exit(main())
```
