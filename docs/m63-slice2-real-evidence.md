# M63 slice 2 real evidence: recovery plan single-consumption anti-replay (#424)

Measured 2026-12-23 on branch `m63-slice2-real-evidence` (based on
slice 1 `1a8b3b5`, PR #425). Every number below comes from driving
the real CLIs — `python3 bin/guardian_cycle.py` and
`python3 bin/guardian_recovery_exec.py` as separate OS processes
with the real host sampler (no injected `sample_fn`, no in-process
calls) in an isolated temp home under `/tmp` (`HOME` pointed at
it) — and reading the plan file, executor ledger and hook marker
file back afterwards. A driver script spawned the CLIs and asserted
each item (16 checks, 16 passed, driver exit 0); it is reproduced
in the appendix. Plan fingerprints were recomputed independently in
the driver from the plan-file content (canonical schema +
`generated_at` + actions hash), not taken from executor output.
Nothing is estimated; no host-identifying information is included.

## Environment and setup

- Base commit slice 1 `1a8b3b5` (on main `9f9371a`, v0.4.81),
  Python 3.12.3, Linux x86_64.
- Cycle subject `resource:m63-evidence-host` (`--subject` aligned
  with `--host-id m63-evidence-host`), manual drain on the cycle
  subject; admission policy `{"bad_threshold": 1,
  "good_threshold": 1, "cooldown_seconds": 0, "pause_states": []}`
  plus `--warn-pct 99.9 --crit-pct 100` isolates the drain from
  real host pressure.
- Gate ledger fixture seeded relative to driver start:
  `lane:alpha` open `down` episode (restart candidate),
  `lane:beta` closed `degraded` episode with blocked dispatches
  (reschedule candidate), `lane:gamma` manually drained (never
  planned).
- Recovery/executor policy `{"max_actions": 5, "cooldown_s": 0,
  "per_subject_cap": 2, "max_plan_age_s": 900}` — `cooldown_s` is
  deliberately 0 so only single-consumption can block a replay.
  Executor hooks for both actions append the subject to a marker
  file, so every real hook run is visible and countable. No
  `--now` override: real clock throughout.

## A. Real cycle mints a fresh plan

`guardian_cycle --once --recovery-plan-out <home>/handoff/recovery-plan.json`
(exit 0) mints a fresh 2-action plan (`lane:alpha restart_lane` +
`lane:beta reschedule_unsent`), `generated_at` within 60s of the
driver clock, independently recomputed `plan_fingerprint`
`8c71722140a62bed`. `drains.json` and the gate ledger are
byte-identical (sha256) before/after — plan-only, the cycle never
invokes the executor.

## B. Dry-run does not consume

Executor `--dry-run` on the plan file: exit 0, counts
`{"planned": 2, "executed": 0, "failed": 0, "rejected": 0,
"would_execute": 2}`, outcome `plan_fingerprint` equals the
driver-recomputed value, hook marker absent, executor ledger not
created.

## C. First real execution consumes the plan

Executor with `--ledger`: exit 0, `executed 2`. Hook marker holds
exactly 2 lines (`lane:alpha`, `lane:beta`). Executor ledger holds
exactly 3 rows — `plan_consumed`, `executed`, `executed` — every
row carrying `plan_fingerprint` `8c71722140a62bed`; the consumption
marker is the first row (write-ahead, before the hooks).

## D. Replay of the identical plan is refused, zero actions

Same plan file, same policy (`cooldown_s` 0, still inside the
900s freshness window): exit 1, counts `planned 2, rejected 2,
executed 0`, both reasons "already consumed". Hook marker still
2 lines (zero new hook runs); ledger grows by exactly the 2
rejection rows (5 total).

## E. Dry-run of the consumed plan

Exit 1, `rejected 2, would_execute 0`; executor ledger
byte-identical (sha256) before/after, marker still 2 lines.
Dry-run reports the refusal without writing anything.

## F. A newly minted plan executes

A fresh `--once` cycle 1.1s later mints a new 2-action plan with
later `generated_at` and a different independently recomputed
`plan_fingerprint` `44a0ad5982a528bb`. Dry-run: `would_execute 2`,
ledger byte-identical. Real execution: exit 0, `executed 2`,
marker 4 lines. Ledger 8 rows total, exactly 2 `plan_consumed`
markers, the second marker and its 2 executed rows all carrying
the new fingerprint.

## G. Corrupt ledger fails closed

A copy of the executor ledger with one appended non-JSON line:
executor exit 2, error "line 9 is corrupt (not JSON); failing
closed", hook marker still 4 lines — zero execution.

## H. Default unchanged

Executor without `--policy` on the second plan: exit 0,
`executed 0`, ledger byte-identical, marker still 4 lines.
`drains.json` and the gate ledger remain byte-identical across
the whole run (no drain cleared, nothing killed).

## Driver output (verbatim)

```
isolated home: /tmp/m63-evidence-d523jtp7
PASS A plan minted planned=2 fresh generated_at=1798031959.921307 pfp=8c71722140a62bed
PASS A drains + gate ledger byte-identical (plan-only cycle) 
PASS B dry-run would_execute=2, no marker, no ledger {"executed": 0, "failed": 0, "planned": 2, "rejected": 0, "would_execute": 2}
PASS C first execution executed=2 exit 0 {"executed": 2, "failed": 0, "planned": 2, "rejected": 0, "would_execute": 0}
PASS C hook marker 2 lines (alpha+beta) ["lane:alpha", "lane:beta"]
PASS C ledger = plan_consumed + 2 executed, all pfp1 rows=3
PASS D replay exit 1 rejected=2 executed=0 {"executed": 0, "failed": 0, "planned": 2, "rejected": 2, "would_execute": 0}
PASS D zero new hook runs, ledger +2 rejection rows (5 total) 
PASS E dry-run consumed plan rejected, ledger unchanged 
PASS F new plan planned=2, pfp differs, generated later pfp2=44a0ad5982a528bb
PASS F dry-run new plan would_execute=2, ledger unchanged 
PASS F new plan executes executed=2, marker 4 lines {"executed": 2, "failed": 0, "planned": 2, "rejected": 0, "would_execute": 0}
PASS F ledger 8 rows, second consumption marker is pfp2 
PASS G corrupt ledger exit 2 fail-closed, marker still 4 recovery ledger /tmp/m63-evidence-d523jtp7/corrupt-ledger.jsonl line 9 is corrupt (not JSON); failing closed, 
PASS H no policy executed=0, ledger byte-identical 
PASS H drains + gate ledger still byte-identical overall 
RESULT 16/16 passed
```

## Acceptance mapping (epic #422)

1. First real execution succeeds, consumption marker in ledger
   before action rows, all rows carry `plan_fingerprint` — C.
2. Identical-plan replay rejected, zero hooks, non-zero exit,
   rejection recorded (even `cooldown_s=0`, inside freshness
   window) — D.
3. Dry-run never consumes/writes; real execution after dry-run
   succeeds; dry-run of consumed plan reports rejected — B, C, E.
4. Changed/new plan content => different fingerprint => executes
   — F (slice 1 unit tests pin the content-change case).
5. Hook failure still consumes; all-rejected-before-hook does
   not — slice 1 unit tests (PR #425).
6. Corrupt ledger fails closed; legacy rows tolerated — G
   (legacy case in slice 1 unit tests).
7. Default paths unchanged; no signature/SKILL/env/bin change;
   loop never invokes executor; drains never cleared — A, H.
8. This real-evidence document — A–H, 16/16. CI ten-green,
   merge and release v0.4.82 — main round after second-party
   review; not done in this slice.

## Appendix: driver

```python
#!/usr/bin/env python3
"""M63 slice 2 real-evidence driver (#424).

Drives the real CLIs (bin/guardian_cycle.py, bin/guardian_recovery_exec.py)
as separate OS processes with the real host sampler in an isolated
temp home under /tmp, then reads the plan file / executor ledger /
hook marker back independently (sha256 + count reconciliation).
Plan fingerprints are recomputed here from file content, not taken
from executor output.
"""
import hashlib
import json
import os
import shutil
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


def sha(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def plan_fp(plan):
    canonical = json.dumps(
        {"schema": plan.get("schema"),
         "generated_at": plan.get("generated_at"),
         "actions": plan.get("actions")},
        sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def gate(subject, decision, state, ts):
    return {"guardian_gate": {"subject": subject,
                              "decision": decision,
                              "snapshot_state": state,
                              "decided_at": ts}}


def run(argv, env):
    return subprocess.run([sys.executable] + argv,
                          capture_output=True, text=True, env=env)


def ledger_rows(path):
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def main():
    tmp = tempfile.mkdtemp(prefix="m63-evidence-", dir="/tmp")
    print("isolated home:", tmp)
    env = dict(os.environ)
    env["HOME"] = tmp
    state = os.path.join(tmp, "state")
    os.makedirs(state)
    now0 = time.time()
    gate_ledger = os.path.join(tmp, "gate.jsonl")
    rows = [
        gate("lane:alpha", "pause_new", "down", now0 - 3600),
        gate("lane:alpha", "pause_new", "down", now0 - 3500),
        gate("lane:beta", "pause_new", "degraded", now0 - 7200),
        gate("lane:beta", "pause_new", "degraded", now0 - 7100),
        gate("lane:beta", "allow", "ok", now0 - 7000),
        gate("lane:gamma", "pause_new", "drained", now0 - 3600),
    ]
    with open(gate_ledger, "w", encoding="utf-8") as fh:
        fh.write("\n".join(json.dumps(r) for r in rows) + "\n")
    rec_policy = {"max_actions": 5, "cooldown_s": 0,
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
        json.dump({"drains": ["resource:m63-evidence-host"]}, fh)
    plan_out = os.path.join(tmp, "handoff", "recovery-plan.json")
    drains_sha, gate_sha = sha(drains_path), sha(gate_ledger)
    marker = os.path.join(tmp, "hook-marker.txt")
    hook = {"argv": [sys.executable, "-c",
                     "import sys; open(%r, 'a').write(sys.argv[1] + '\\n')"
                     % marker, "{subject}"],
            "timeout_s": 10}
    exec_policy = dict(rec_policy,
                       allowed_actions=["restart_lane",
                                        "reschedule_unsent"],
                       hooks={"restart_lane": hook,
                              "reschedule_unsent": hook})
    exec_policy_path = os.path.join(tmp, "exec-policy.json")
    with open(exec_policy_path, "w", encoding="utf-8") as fh:
        json.dump(exec_policy, fh)
    exec_ledger = os.path.join(tmp, "recovery-exec-ledger.jsonl")

    def marker_lines():
        if not os.path.exists(marker):
            return []
        with open(marker, encoding="utf-8") as fh:
            return fh.read().splitlines()

    def mint_plan():
        proc = run([CYCLE, "--state-dir", state,
                    "--subject", "resource:m63-evidence-host",
                    "--host-id", "m63-evidence-host",
                    "--policy", adm_policy_path,
                    "--warn-pct", "99.9", "--crit-pct", "100",
                    "--recovery-policy", rec_policy_path,
                    "--recovery-ledger", gate_ledger,
                    "--recovery-plan-out", plan_out, "--once"], env)
        assert proc.returncode == 0, proc.stderr
        with open(plan_out, encoding="utf-8") as fh:
            return json.load(fh)

    def execute(plan_path, *extra):
        proc = run([EXEC, "--plan", plan_path, "--policy",
                    exec_policy_path, "--ledger", exec_ledger]
                   + list(extra), env)
        return proc, json.loads(proc.stdout)

    # A. Real cycle mints a fresh 2-action plan (real sampler/drain).
    plan1 = mint_plan()
    plan1_path = os.path.join(tmp, "plan1.json")
    shutil.copyfile(plan_out, plan1_path)
    pfp1 = plan_fp(plan1)
    check("A plan minted planned=2 fresh",
          plan1["counts"]["planned"] == 2
          and abs(time.time() - plan1["generated_at"]) < 60,
          "generated_at=%s pfp=%s" % (plan1["generated_at"], pfp1))
    check("A drains + gate ledger byte-identical (plan-only cycle)",
          sha(drains_path) == drains_sha and sha(gate_ledger) == gate_sha)

    # B. Dry-run does not consume, writes no ledger, runs no hook.
    proc, outcome = execute(plan1_path, "--dry-run")
    check("B dry-run would_execute=2, no marker, no ledger",
          proc.returncode == 0
          and outcome["counts"]["would_execute"] == 2
          and outcome["plan_fingerprint"] == pfp1
          and marker_lines() == []
          and not os.path.exists(exec_ledger),
          json.dumps(outcome["counts"]))

    # C. First real execution: 2 hooks, marker row first in ledger.
    proc, outcome = execute(plan1_path)
    rows = ledger_rows(exec_ledger)
    check("C first execution executed=2 exit 0",
          proc.returncode == 0
          and outcome["counts"]["executed"] == 2
          and outcome["plan_fingerprint"] == pfp1,
          json.dumps(outcome["counts"]))
    check("C hook marker 2 lines (alpha+beta)",
          sorted(marker_lines()) == ["lane:alpha", "lane:beta"],
          json.dumps(marker_lines()))
    check("C ledger = plan_consumed + 2 executed, all pfp1",
          [r["result"] for r in rows]
          == ["plan_consumed", "executed", "executed"]
          and all(r["plan_fingerprint"] == pfp1 for r in rows),
          "rows=%d" % len(rows))

    # D. Replay identical plan (cooldown_s=0, still fresh): refused.
    proc, outcome = execute(plan1_path)
    rows = ledger_rows(exec_ledger)
    check("D replay exit 1 rejected=2 executed=0",
          proc.returncode == 1
          and outcome["counts"]["rejected"] == 2
          and outcome["counts"]["executed"] == 0
          and all("already consumed" in r["reason"]
                  for r in outcome["results"]),
          json.dumps(outcome["counts"]))
    check("D zero new hook runs, ledger +2 rejection rows (5 total)",
          len(marker_lines()) == 2 and len(rows) == 5
          and [r["result"] for r in rows[-2:]]
          == ["rejected", "rejected"])

    # E. Dry-run of consumed plan: rejected, ledger byte-identical.
    ledger_sha = sha(exec_ledger)
    proc, outcome = execute(plan1_path, "--dry-run")
    check("E dry-run consumed plan rejected, ledger unchanged",
          proc.returncode == 1
          and outcome["counts"]["rejected"] == 2
          and outcome["counts"]["would_execute"] == 0
          and sha(exec_ledger) == ledger_sha
          and len(marker_lines()) == 2)

    # F. Newly minted plan: different pfp, dry-run free, executes.
    time.sleep(1.1)
    plan2 = mint_plan()
    plan2_path = os.path.join(tmp, "plan2.json")
    shutil.copyfile(plan_out, plan2_path)
    pfp2 = plan_fp(plan2)
    check("F new plan planned=2, pfp differs, generated later",
          plan2["counts"]["planned"] == 2 and pfp2 != pfp1
          and plan2["generated_at"] > plan1["generated_at"],
          "pfp2=%s" % pfp2)
    proc, outcome = execute(plan2_path, "--dry-run")
    check("F dry-run new plan would_execute=2, ledger unchanged",
          proc.returncode == 0
          and outcome["counts"]["would_execute"] == 2
          and sha(exec_ledger) == ledger_sha)
    proc, outcome = execute(plan2_path)
    rows = ledger_rows(exec_ledger)
    check("F new plan executes executed=2, marker 4 lines",
          proc.returncode == 0
          and outcome["counts"]["executed"] == 2
          and len(marker_lines()) == 4,
          json.dumps(outcome["counts"]))
    check("F ledger 8 rows, second consumption marker is pfp2",
          len(rows) == 8
          and [r["result"] for r in rows].count("plan_consumed") == 2
          and rows[5]["result"] == "plan_consumed"
          and rows[5]["plan_fingerprint"] == pfp2
          and all(r["plan_fingerprint"] == pfp2 for r in rows[5:]))

    # G. Corrupt ledger copy fails closed, zero execution.
    corrupt = os.path.join(tmp, "corrupt-ledger.jsonl")
    shutil.copyfile(exec_ledger, corrupt)
    with open(corrupt, "a", encoding="utf-8") as fh:
        fh.write("not json\n")
    proc = run([EXEC, "--plan", plan2_path, "--policy",
                exec_policy_path, "--ledger", corrupt], env)
    outcome = json.loads(proc.stdout)
    check("G corrupt ledger exit 2 fail-closed, marker still 4",
          proc.returncode == 2 and "corrupt" in outcome["error"]
          and len(marker_lines()) == 4,
          outcome.get("error", "")[:110])

    # H. No policy: nothing runs, ledger untouched (default intact).
    ledger_sha = sha(exec_ledger)
    proc = run([EXEC, "--plan", plan2_path, "--ledger", exec_ledger],
               env)
    outcome = json.loads(proc.stdout)
    check("H no policy executed=0, ledger byte-identical",
          proc.returncode == 0
          and outcome["counts"]["executed"] == 0
          and sha(exec_ledger) == ledger_sha
          and len(marker_lines()) == 4)
    check("H drains + gate ledger still byte-identical overall",
          sha(drains_path) == drains_sha and sha(gate_ledger) == gate_sha)

    passed = sum(1 for _, ok, _ in CHECKS if ok)
    print("RESULT %d/%d passed" % (passed, len(CHECKS)))
    return 0 if passed == len(CHECKS) else 1


if __name__ == "__main__":
    sys.exit(main())
```
