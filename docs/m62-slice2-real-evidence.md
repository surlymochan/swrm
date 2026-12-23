# M62 slice 2 real evidence: durable recovery-plan handoff (#419)

Measured 2026-12-23 on branch `m62-slice2-plan-out` (based on slice 1
`852c666ad1add803cdfedc67a5239b4f7ed52fc2`, PR #420). Every number
below comes from driving the real CLIs — `python3 bin/guardian_cycle.py`
and `python3 bin/guardian_recovery_exec.py` as separate OS processes
with the real host sampler (no injected `sample_fn`, no in-process
cycle calls) in an isolated temp home under `/tmp`
(`HOME` pointed at it) — and reading the plan file, report, history
and summary back afterwards. A driver script spawned the CLIs and
asserted each item (22 checks, 22 passed, driver exit 0); it is
reproduced in the appendix. Plan-file identity was reconciled two
ways: parsed-JSON equality against the cycle report's `recovery`
section, and sha256 of the file against sha256 of the canonical
(`indent=2, sort_keys`) serialization of that section. Nothing is
estimated; no host-identifying information is included.

## Environment and setup

- Base commit `852c666ad1add803cdfedc67a5239b4f7ed52fc2` plus this
  slice's `guardian_cycle.py` change, Python 3.12.3, Linux x86_64.
- Cycle subject `resource:m62-evidence-host` (`--subject` aligned
  with `--host-id m62-evidence-host`), state dir and plan-out path
  (`<home>/handoff/recovery-plan.json`) under the isolated home.
- Manual drain on the cycle subject; admission policy
  `{"bad_threshold": 1, "good_threshold": 1, "cooldown_seconds": 0,
  "pause_states": []}` plus `--warn-pct 99.9 --crit-pct 100`
  isolates the drain from real host pressure.
- Gate ledger fixture seeded relative to driver start:
  `lane:alpha` open `down` episode (restart candidate), `lane:beta`
  closed `degraded` episode with blocked dispatches (reschedule
  candidate), `lane:gamma` manually drained (never planned).
- Recovery policy `{"max_actions": 5, "cooldown_s": 900,
  "per_subject_cap": 2, "max_plan_age_s": 900}`. No `--now`
  override: `--loop --interval 1` on the real clock. The executor
  policy adds hooks for both actions that append to a marker file,
  so any real execution would be visible; all executor runs here
  are `--dry-run`.

## A. Supervised loop, 3 cycles: plan file every cycle

```
python3 bin/guardian_cycle.py --state-dir <state> \
  --subject resource:m62-evidence-host --host-id m62-evidence-host \
  --policy <admission-policy.json> --warn-pct 99.9 --crit-pct 100 \
  --recovery-policy <recovery-policy.json> \
  --recovery-ledger <gate.jsonl> \
  --recovery-plan-out <home>/handoff/recovery-plan.json \
  --loop --max-cycles 3 --interval 1
# exit 0; supervisor status ok, cycles_ok 3, cycles_failed 0
```

Planned per cycle 2, 0, 0 (cycle 0 plans `lane:alpha restart_lane`
+ `lane:beta reschedule_unsent`; the in-run prior list makes the
900 s cooldown suppress re-planning in cycles 1–2; candidates 2
every cycle). After the loop the plan file holds cycle 2's plan:
parsed JSON exactly equal to cycle 2's report `recovery` section,
file sha256 prefix `a66876b96ea39e2b` equal to the canonical
serialization sha256 of that section, `generated_at` equal to
cycle 2's `started_at`, schema `guardian-recovery-plan/1`, and the
handoff directory contains only `recovery-plan.json` (no temp
leftovers from the atomic write). `drains.json` and the gate ledger
are byte-identical (sha256) before/after — plan-only, the cycle
never invokes the executor. Summary recovery block:
`{"cycles": 3, "totals": {"candidates": 6, "planned": 2,
"skipped": 7, "truncated": 0}}` — same shape as M61, no new keys.

## B. Fresh process overwrites; executor dry-run accepts the file

A fresh `--once` process (no prior ledger) overwrites the plan file
with a fresh 2-action plan (`generated_at` later than cycle 2's,
parsed JSON equal to that cycle's report `recovery`, file sha256
prefix `f026d8e1e785f843` matching the canonical serialization).
The executor consumes that file directly:

```
python3 bin/guardian_recovery_exec.py --plan <plan-out> \
  --policy <exec-policy.json> --dry-run
# exit 0; counts {"planned": 2, "executed": 0, "failed": 0,
#                 "rejected": 0, "would_execute": 2}
```

The hook marker file does not exist afterwards: dry-run executed
nothing.

## C. Stale plan rejected, zero execution

The fresh plan with `generated_at` moved 4500 s into the past
(age beyond `max_plan_age_s` 900): executor dry-run exits 1,
counts `planned 2, rejected 2, would_execute 0, executed 0`,
reason "plan is 4500s old, beyond max_plan_age_s 900s; stale plan,
nothing executes". Hook marker still absent.

## D. Future plan rejected, zero execution

The fresh plan with `generated_at` 3600 s in the future (skew bound
60 s): executor dry-run exits 1, counts `planned 2, rejected 2,
would_execute 0, executed 0`, reason "plan generated_at 3600s in
the future (skew bound 60s); nothing executes". Hook marker still
absent.

## E. Plan-out write failure: fail-closed

`--recovery-plan-out` under a path whose parent is a regular file,
`--loop --max-cycles 1`: exit 1, cycle `failed` with
`failed_stage: "recovery"`, no `recovery` key in the report, and
`admission-state.json`, `snapshot.json` and the previous good plan
file all byte-identical (sha256) to before the run.

## F. Default mode unchanged, no plan file

Separate state dir, same drain, no recovery options,
`--loop --max-cycles 1`: exit 0, stage list exactly
`sample, inventory, observe, admission, persist`, no `recovery`
report key, summary has no recovery block, and neither the plan
file nor its handoff directory is created.

## G. `--recovery-plan-out` alone is a configuration error

Without `--recovery-policy`: exit 2 before any cycle
("--recovery-plan-out requires --recovery-policy: recovery options
are never silently ignored"); the existing plan file is untouched.

## Driver output (verbatim)

```
isolated home: /tmp/m62s2-evidence-w_d0p6tb
PASS A exit 0 rc=0
PASS A supervisor ok 3/3 
PASS A planned per cycle 2,0,0 (cooldown) [{"candidates": 2, "planned": 2, "skipped": 1}, {"candidates": 2, "planned": 0, "skipped": 3}, {"candidates": 2, "planned": 0, "skipped": 3}]
PASS A plan file exists, no temp leftovers 
PASS A plan file == cycle2 report recovery exactly 
PASS A plan file sha256 == canonical cycle2 plan sha256 a66876b96ea39e2b
PASS A plan generated_at == cycle2 started_at, schema ok generated_at=1798009959.087446
PASS A drains + gate ledger byte-identical (plan-only) 
PASS A summary recovery totals {"cycles": 3, "totals": {"candidates": 6, "planned": 2, "skipped": 7, "truncated": 0}}
PASS B exit 0 
PASS B plan file overwritten == fresh report recovery generated_at=1798009959.474357 planned=2
PASS B plan file sha256 == canonical fresh plan sha256 f026d8e1e785f843
PASS B executor dry-run accepts fresh plan file {"executed": 0, "failed": 0, "planned": 2, "rejected": 0, "would_execute": 2}
PASS B dry-run executed nothing (no hook marker) 
PASS C stale plan rejected, zero execution {"executed": 0, "failed": 0, "planned": 2, "rejected": 2, "would_execute": 0} plan is 4500s old, beyond max_plan_age_s 900s; stale plan, nothing executes plan is 4500s old, beyond max_plan_age_s 900
PASS D future plan rejected, zero execution {"executed": 0, "failed": 0, "planned": 2, "rejected": 2, "would_execute": 0} plan generated_at 3600s in the future (skew bound 60s); nothing executes plan generated_at 3600s in the future (skew bou
PASS E write failure exit 1, failed_stage=recovery FileExistsError: [Errno 17] File exists: '/tmp/m62s2-evidence-w_d0p6tb/blocker'
PASS E admission-state/snapshot/plan file byte-identical 
PASS F default exit 0, no recovery stage/key, no plan file 
PASS F default summary has no recovery block 
PASS G plan-out without policy exit 2 guardian_cycle: --recovery-plan-out requires --recovery-policy: recovery options are never silently ignored
PASS G plan file untouched by config error 
RESULT 22/22 passed
```

## Acceptance mapping (epic #417)

1. Executor freshness gate — slice 1 (PR #420); re-proven here
   against a cycle-produced plan file in C and D.
2. Opt-in `--recovery-plan-out`, only with `--recovery-policy`
   (alone: exit 2), atomic per-cycle write, write failure
   fail-closed without polluting admission/snapshot, executor
   directly consumes the file — A, B, E, G.
3. Default unchanged (no new report/history/summary keys, no plan
   file); fresh legal plan behaviour unchanged — A, B, F (slice 2
   unit tests pin the exact report key sets).
4. This real-evidence document — A–G, 22/22.
5. CI ten-green, merge and release v0.4.81 — main round after
   second-party review; not done in this slice.
6. Red lines: no subcommand signature / SKILL / `OPENSWARM_*` / bin
   path change; the supervision loop never invokes the executor
   (file handoff only) — A (drains/ledger byte-identical, no hook
   marker), B.

## Appendix: driver

```python
#!/usr/bin/env python3
"""M62 slice 2 real-evidence driver (#419).

Drives the real CLIs (bin/guardian_cycle.py, bin/guardian_recovery_exec.py)
as separate OS processes with the real host sampler in an isolated
temp home under /tmp, then reads the plan file / report / history
back independently (sha256 + count reconciliation).
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time

REPO = sys.argv[1] if len(sys.argv) > 1 else os.getcwd()
CYCLE = os.path.join(REPO, "bin", "guardian_cycle.py")
EXEC = os.path.join(REPO, "bin", "guardian_recovery_exec.py")
CHECKS = []


def check(name, ok, detail=""):
    CHECKS.append((name, bool(ok), detail))
    print("%s %s %s" % ("PASS" if ok else "FAIL", name, detail))


def sha_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha(path):
    with open(path, "rb") as fh:
        return sha_bytes(fh.read())


def canonical_sha(obj):
    text = json.dumps(obj, indent=2, sort_keys=True) + "\n"
    return sha_bytes(text.encode("utf-8"))


def gate(subject, decision, state, ts):
    return {"guardian_gate": {"subject": subject,
                              "decision": decision,
                              "snapshot_state": state,
                              "decided_at": ts}}


def run(argv, env):
    return subprocess.run([sys.executable] + argv,
                          capture_output=True, text=True, env=env)


def main():
    tmp = tempfile.mkdtemp(prefix="m62s2-evidence-", dir="/tmp")
    print("isolated home:", tmp)
    env = dict(os.environ)
    env["HOME"] = tmp
    state = os.path.join(tmp, "state")
    os.makedirs(state)
    now0 = time.time()
    ledger = os.path.join(tmp, "gate.jsonl")
    rows = [
        gate("lane:alpha", "pause_new", "down", now0 - 3600),
        gate("lane:alpha", "pause_new", "down", now0 - 3500),
        gate("lane:beta", "pause_new", "degraded", now0 - 7200),
        gate("lane:beta", "pause_new", "degraded", now0 - 7100),
        gate("lane:beta", "allow", "ok", now0 - 7000),
        gate("lane:gamma", "pause_new", "drained", now0 - 3600),
    ]
    with open(ledger, "w", encoding="utf-8") as fh:
        fh.write("\n".join(json.dumps(r) for r in rows) + "\n")
    rec_policy = {"max_actions": 5, "cooldown_s": 900,
                  "per_subject_cap": 2, "max_plan_age_s": 900}
    rec_policy_path = os.path.join(tmp, "recovery-policy.json")
    with open(rec_policy_path, "w", encoding="utf-8") as fh:
        json.dump(rec_policy, fh)
    adm_policy_path = os.path.join(tmp, "admission-policy.json")
    with open(adm_policy_path, "w", encoding="utf-8") as fh:
        json.dump({"bad_threshold": 1, "good_threshold": 1,
                   "cooldown_seconds": 0, "pause_states": []}, fh)
    drains_path = os.path.join(state, "drains.json")
    with open(drains_path, "w", encoding="utf-8") as fh:
        json.dump({"drains": ["resource:m62-evidence-host"]}, fh)
    plan_out = os.path.join(tmp, "handoff", "recovery-plan.json")
    drains_sha, ledger_sha = sha(drains_path), sha(ledger)

    base = ["--state-dir", state,
            "--subject", "resource:m62-evidence-host",
            "--host-id", "m62-evidence-host",
            "--policy", adm_policy_path,
            "--warn-pct", "99.9", "--crit-pct", "100"]
    rec = ["--recovery-policy", rec_policy_path,
           "--recovery-ledger", ledger,
           "--recovery-plan-out", plan_out]

    # A. Supervised loop, 3 cycles, plan file each cycle.
    proc = run([CYCLE] + base + rec + ["--loop", "--max-cycles", "3",
                                       "--interval", "1"], env)
    check("A exit 0", proc.returncode == 0, "rc=%s" % proc.returncode)
    result = json.loads(proc.stdout)
    check("A supervisor ok 3/3",
          result["status"] == "ok" and result["cycles_ok"] == 3
          and result["cycles_failed"] == 0)
    cycles = result["cycles"]
    plans = [c["recovery"] for c in cycles]
    check("A planned per cycle 2,0,0 (cooldown)",
          [p["counts"]["planned"] for p in plans] == [2, 0, 0],
          json.dumps([p["counts"] for p in plans]))
    check("A plan file exists, no temp leftovers",
          os.path.isfile(plan_out)
          and os.listdir(os.path.dirname(plan_out))
          == ["recovery-plan.json"])
    with open(plan_out, encoding="utf-8") as fh:
        plan_file = json.load(fh)
    check("A plan file == cycle2 report recovery exactly",
          plan_file == plans[-1])
    check("A plan file sha256 == canonical cycle2 plan sha256",
          sha(plan_out) == canonical_sha(plans[-1]),
          sha(plan_out)[:16])
    check("A plan generated_at == cycle2 started_at, schema ok",
          plan_file["generated_at"] == cycles[-1]["started_at"]
          and plan_file["schema"] == "guardian-recovery-plan/1",
          "generated_at=%s" % plan_file["generated_at"])
    check("A drains + gate ledger byte-identical (plan-only)",
          sha(drains_path) == drains_sha and sha(ledger) == ledger_sha)
    check("A summary recovery totals",
          result["history_summary"].get("recovery") == {
              "cycles": 3,
              "totals": {"candidates": 6, "planned": 2,
                         "skipped": 7, "truncated": 0}},
          json.dumps(result["history_summary"].get("recovery")))

    # B. Fresh process --once overwrites with a fresh 2-action plan;
    # executor dry-run accepts it directly.
    proc = run([CYCLE] + base + rec + ["--once"], env)
    check("B exit 0", proc.returncode == 0)
    cycle_b = json.loads(proc.stdout)["cycles"][0]
    with open(plan_out, encoding="utf-8") as fh:
        plan_b = json.load(fh)
    check("B plan file overwritten == fresh report recovery",
          plan_b == cycle_b["recovery"]
          and plan_b["counts"]["planned"] == 2
          and plan_b["generated_at"] > plans[-1]["generated_at"],
          "generated_at=%s planned=%s"
          % (plan_b["generated_at"], plan_b["counts"]["planned"]))
    check("B plan file sha256 == canonical fresh plan sha256",
          sha(plan_out) == canonical_sha(cycle_b["recovery"]),
          sha(plan_out)[:16])

    marker = os.path.join(tmp, "hook-marker.txt")
    hook = {"argv": [sys.executable, "-c",
                     "open(%r, 'a').write('ran\\n')" % marker],
            "timeout_s": 10}
    exec_policy = dict(rec_policy,
                       allowed_actions=["restart_lane",
                                        "reschedule_unsent"],
                       hooks={"restart_lane": hook,
                              "reschedule_unsent": hook})
    exec_policy_path = os.path.join(tmp, "exec-policy.json")
    with open(exec_policy_path, "w", encoding="utf-8") as fh:
        json.dump(exec_policy, fh)

    proc = run([EXEC, "--plan", plan_out, "--policy",
                exec_policy_path, "--dry-run"], env)
    outcome = json.loads(proc.stdout)
    check("B executor dry-run accepts fresh plan file",
          proc.returncode == 0
          and outcome["counts"] == {"planned": 2, "executed": 0,
                                    "failed": 0, "rejected": 0,
                                    "would_execute": 2},
          json.dumps(outcome["counts"]))
    check("B dry-run executed nothing (no hook marker)",
          not os.path.exists(marker))

    # C. Stale generated_at (age > max_plan_age_s=900): rejected,
    # zero execution. D. Future generated_at (>60s skew): rejected.
    for label, generated in (("C stale", time.time() - 4500),
                             ("D future", time.time() + 3600)):
        mutated = dict(plan_b, generated_at=generated)
        mutated_path = os.path.join(
            tmp, "plan-%s.json" % label.split()[1])
        with open(mutated_path, "w", encoding="utf-8") as fh:
            json.dump(mutated, fh)
        proc = run([EXEC, "--plan", mutated_path, "--policy",
                    exec_policy_path, "--dry-run"], env)
        outcome = json.loads(proc.stdout)
        reasons = " ".join(r.get("reason", "")
                           for r in outcome["results"])
        check("%s plan rejected, zero execution" % label,
              proc.returncode == 1
              and outcome["counts"]["planned"] == 2
              and outcome["counts"]["rejected"] == 2
              and outcome["counts"]["would_execute"] == 0
              and outcome["counts"]["executed"] == 0
              and not os.path.exists(marker),
              json.dumps(outcome["counts"]) + " " + reasons[:120])

    # E. Write failure (parent is a file): fail-closed.
    adm_sha = sha(os.path.join(state, "admission-state.json"))
    snap_sha = sha(os.path.join(state, "snapshot.json"))
    plan_sha = sha(plan_out)
    blocker = os.path.join(tmp, "blocker")
    with open(blocker, "w", encoding="utf-8") as fh:
        fh.write("a file, not a directory")
    bad_rec = ["--recovery-policy", rec_policy_path,
               "--recovery-ledger", ledger,
               "--recovery-plan-out",
               os.path.join(blocker, "recovery-plan.json")]
    proc = run([CYCLE] + base + bad_rec + ["--loop",
                                           "--max-cycles", "1",
                                           "--interval", "1"], env)
    result_e = json.loads(proc.stdout)
    cycle_e = result_e["cycles"][0]
    check("E write failure exit 1, failed_stage=recovery",
          proc.returncode == 1
          and cycle_e["status"] == "failed"
          and cycle_e["failed_stage"] == "recovery"
          and "recovery" not in cycle_e,
          cycle_e.get("error", "")[:120])
    check("E admission-state/snapshot/plan file byte-identical",
          sha(os.path.join(state, "admission-state.json")) == adm_sha
          and sha(os.path.join(state, "snapshot.json")) == snap_sha
          and sha(plan_out) == plan_sha)

    # F. Default mode: no plan file, no recovery key/block.
    state_f = os.path.join(tmp, "state-default")
    os.makedirs(state_f)
    with open(os.path.join(state_f, "drains.json"), "w",
              encoding="utf-8") as fh:
        json.dump({"drains": ["resource:m62-evidence-host"]}, fh)
    plan_f = os.path.join(tmp, "handoff-default", "recovery-plan.json")
    base_f = ["--state-dir", state_f,
              "--subject", "resource:m62-evidence-host",
              "--host-id", "m62-evidence-host",
              "--policy", adm_policy_path,
              "--warn-pct", "99.9", "--crit-pct", "100"]
    proc = run([CYCLE] + base_f + ["--loop", "--max-cycles", "1",
                                   "--interval", "1"], env)
    result_f = json.loads(proc.stdout)
    cycle_f = result_f["cycles"][0]
    check("F default exit 0, no recovery stage/key, no plan file",
          proc.returncode == 0 and "recovery" not in cycle_f
          and [s["name"] for s in cycle_f["stages"]] ==
          ["sample", "inventory", "observe", "admission", "persist"]
          and not os.path.exists(plan_f)
          and not os.path.exists(os.path.dirname(plan_f)))
    check("F default summary has no recovery block",
          "recovery" not in result_f["history_summary"])

    # G. --recovery-plan-out alone: exit 2 before any cycle.
    proc = run([CYCLE] + base + ["--recovery-plan-out", plan_out],
               env)
    check("G plan-out without policy exit 2",
          proc.returncode == 2, proc.stderr.strip()[:120])
    check("G plan file untouched by config error",
          sha(plan_out) == plan_sha)

    passed = sum(1 for _, ok, _ in CHECKS if ok)
    print("RESULT %d/%d passed" % (passed, len(CHECKS)))
    return 0 if passed == len(CHECKS) else 1


if __name__ == "__main__":
    sys.exit(main())
```
