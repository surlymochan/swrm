# M64 slice 2 real evidence: recovery executor ledger cross-process lock (#429)

Measured 2026-12-24 on branch `m64-slice2-real-evidence` (based on
slice 1 `a7bad00`, PR #430). Every number below comes from driving
the real CLIs — `python3 bin/guardian_cycle.py` and two concurrent
`python3 bin/guardian_recovery_exec.py` OS processes with the real
host sampler (no injected `sample_fn`, no in-process calls) in an
isolated temp home under `/tmp` (`HOME` pointed at it) — and
reading the plan file, executor ledger and hook marker file back
afterwards. A driver script spawned the CLIs and asserted each
item (15 checks, 15 passed, driver exit 0); it is reproduced in
the appendix. Plan fingerprints were recomputed independently in
the driver from the plan-file content (canonical schema +
`generated_at` + actions hash), not taken from executor output.
Nothing is estimated; no host-identifying information is included.

## Environment and setup

- Base commit slice 1 `a7bad00` (on main `289afd1`, v0.4.82),
  Python 3.12.3, Linux x86_64.
- Cycle subject `resource:m64-evidence-host` (`--subject` aligned
  with `--host-id m64-evidence-host`), manual drain on the cycle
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
  deliberately 0 so only single-consumption under the lock can
  block the losing executor. Executor hooks for both actions
  append the subject to a marker file, then block until a barrier
  (release) file appears, so the winning executor provably stays
  inside its first hook while the loser is decided. No `--now`
  override: real clock throughout.

## A. Real cycle mints a fresh plan

`guardian_cycle --once --recovery-plan-out <home>/handoff/recovery-plan.json`
(exit 0) mints a fresh 2-action plan (`lane:alpha restart_lane` +
`lane:beta reschedule_unsent`), `generated_at` within 60s of the
driver clock, independently recomputed `plan_fingerprint`
`11c248cfcbebf1cd`. `drains.json` and the gate ledger are
byte-identical (sha256) before/after — plan-only, the cycle never
invokes the executor.

## B. Dry-run: locked snapshot, no ledger, sidecar only

Executor `--dry-run` on the plan file: exit 0, counts
`{"planned": 2, "executed": 0, "failed": 0, "rejected": 0,
"would_execute": 2}`, outcome `plan_fingerprint` equals the
driver-recomputed value, hook marker absent, executor ledger not
created — and the `<ledger>.lock` sidecar file exists: dry-run
takes the lock for its snapshot read and may create the sidecar,
but writes no ledger rows and does not consume.

## C. Two executors race the same plan + ledger

Two executor processes launched concurrently on the identical plan
file and ledger. The loser exited (refused) while the winner
process was still running, blocked entering/inside its first hook
(marker 0 lines at that instant — the loser finished deciding
before the winner's hook subprocess wrote its line; had the lock
been held across hooks, the loser could not have exited before
the barrier release). After the driver created the release file:
exit codes exactly `{0, 1}`; one outcome `executed 2`, the other
`rejected 2` with both reasons "already consumed"; both outcomes
carry `plan_fingerprint` `11c248cfcbebf1cd`. Hook marker holds
exactly 2 lines (`lane:alpha`, `lane:beta`) — one plan's worth,
not two. Executor ledger holds exactly 5 rows, in order
`plan_consumed`, `rejected`, `rejected`, `executed`, `executed`:
`plan_consumed` exactly once and first (write-ahead under the
lock), the loser's rejection rows appended while the winner's
hooks were still running (result appends re-acquire the lock),
every row carrying the plan fingerprint, every row parseable.

## D. Lock timeout fails closed, then execution resumes

A fresh plan minted 1.1s later (different independently recomputed
`plan_fingerprint` `73897a2af336b32b`). With the driver process
itself holding the `<ledger>.lock` flock, the executor with
`--lock-timeout-seconds 0.5` exits 2; the error names the lock
path and the 0.5 s timeout. Zero new hook runs (marker still 2
lines), executor ledger byte-identical (sha256) — zero rows
written. After the driver released the lock, the same plan
executed normally: exit 0, `executed 2`, marker 4 lines, ledger
8 rows with exactly 2 `plan_consumed` markers total and the last
3 rows carrying the second plan's fingerprint.

## E. Invalid lock timeout fails loud

`--lock-timeout-seconds=-1`: exit 2, error "lock timeout must be
a number in [0, 3600] seconds", ledger byte-identical, marker
still 4 lines. There is no "never lock" / "wait forever" setting.

## F. Default unchanged

Executor without `--policy` on the second plan: exit 0,
`executed 0`, ledger byte-identical, marker still 4 lines.
`drains.json` and the gate ledger remain byte-identical across
the whole run (no drain cleared, nothing killed).

## Driver output (verbatim)

```
isolated home: /tmp/m64-evidence-gy6jnzd0
PASS A plan minted planned=2 fresh generated_at=1798053765.976411 pfp=11c248cfcbebf1cd
PASS A drains + gate ledger byte-identical (plan-only cycle) 
PASS B dry-run would_execute=2, no ledger, .lock sidecar only {"executed": 0, "failed": 0, "planned": 2, "rejected": 0, "would_execute": 2}
PASS C loser refused while winner still in first hook marker=[]
PASS C exit codes {0,1}, one executed=2 one rejected=2 rcs=[0, 1]
PASS C loser reasons already consumed 
PASS C hook marker exactly 2 lines (alpha+beta, one plan) ["lane:alpha", "lane:beta"]
PASS C ledger 5 rows, plan_consumed exactly once, first row results=['plan_consumed', 'rejected', 'rejected', 'executed', 'executed']
PASS D lock timeout exit 2 naming lock path + 0.5 s recovery ledger lock /tmp/m64-evidence-gy6jnzd0/recovery-exec-ledger.jsonl.lock is held by another process and was not released wi
PASS D zero hooks, zero ledger rows on lock timeout 
PASS D plan2 fresh, pfp differs pfp2=73897a2af336b32b
PASS D after release plan2 executes, marker 4, ledger 8 rows {"executed": 2, "failed": 0, "planned": 2, "rejected": 0, "would_execute": 0}
PASS E invalid --lock-timeout-seconds=-1 exit 2, ledger same lock timeout must be a number in [0, 3600] seconds
PASS F no policy executed=0, ledger byte-identical 
PASS F drains + gate ledger still byte-identical overall 
RESULT 15/15 passed
```

## Acceptance mapping (epic #427)

1. Ledger read/decide/consume and result appends serialised by
   the `<ledger>.lock` sidecar; hooks unlocked, concurrent second
   executor refused immediately — B, C (loser exited refused
   while winner still in its first hook; rejection rows landed
   before the winner's executed rows).
2. `--lock-timeout-seconds` bounded wait (default 30, [0, 3600]);
   illegal values fail loud exit 2; timeout fail-closed with lock
   path + timeout named — D, E (invalid-value matrix in slice 1
   unit tests).
3. Defaults unchanged: no policy runs nothing; dry-run writes no
   ledger and does not consume (`.lock` sidecar may be created);
   sequential M63 semantics preserved — B, F (replay/corrupt/
   legacy cases in slice 1 unit tests, PR #430).
4. Concurrent-subprocess, lock-timeout, invalid-value and
   dry-run tests — slice 1 unit tests (PR #430).
5. This real-evidence document — A–F, 15/15, numbers recomputed
   independently (marker lines, ledger rows / `plan_consumed`
   count, both exit codes).
6. CI ten-green, merge and release — main round after second-party
   review; not done in this slice.

## Appendix: driver

```python
#!/usr/bin/env python3
"""M64 slice 2 real-evidence driver (#429).

Drives the real CLIs (bin/guardian_cycle.py,
bin/guardian_recovery_exec.py) as separate OS processes with the
real host sampler in an isolated temp home under /tmp. Two
executor processes race the same plan + ledger with a barrier hook
(the winner blocks inside its first hook until released), then
lock-timeout / dry-run / default behaviour are exercised. Plan
fingerprints, marker lines and ledger rows are recomputed/read
back independently here, not taken from executor output.
"""
import fcntl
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
    tmp = tempfile.mkdtemp(prefix="m64-evidence-", dir="/tmp")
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
        json.dump({"drains": ["resource:m64-evidence-host"]}, fh)
    plan_out = os.path.join(tmp, "handoff", "recovery-plan.json")
    drains_sha, gate_sha = sha(drains_path), sha(gate_ledger)
    marker = os.path.join(tmp, "hook-marker.txt")
    release = os.path.join(tmp, "release")
    hook_code = (
        "import os, sys, time\n"
        "open(%r, 'a').write(sys.argv[1] + '\\n')\n"
        "deadline = time.time() + 60\n"
        "while not os.path.exists(%r) and time.time() < deadline:\n"
        "    time.sleep(0.05)\n" % (marker, release))
    hook = {"argv": [sys.executable, "-c", hook_code, "{subject}"],
            "timeout_s": 30}
    exec_policy = dict(rec_policy,
                       allowed_actions=["restart_lane",
                                        "reschedule_unsent"],
                       hooks={"restart_lane": hook,
                              "reschedule_unsent": hook})
    exec_policy_path = os.path.join(tmp, "exec-policy.json")
    with open(exec_policy_path, "w", encoding="utf-8") as fh:
        json.dump(exec_policy, fh)
    exec_ledger = os.path.join(tmp, "recovery-exec-ledger.jsonl")
    lock_path = exec_ledger + ".lock"

    def marker_lines():
        if not os.path.exists(marker):
            return []
        with open(marker, encoding="utf-8") as fh:
            return fh.read().splitlines()

    def mint_plan():
        proc = run([CYCLE, "--state-dir", state,
                    "--subject", "resource:m64-evidence-host",
                    "--host-id", "m64-evidence-host",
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

    # B. Dry-run: snapshot under lock, writes no ledger, creates
    # only the .lock sidecar, consumes nothing.
    proc, outcome = execute(plan1_path, "--dry-run")
    check("B dry-run would_execute=2, no ledger, .lock sidecar only",
          proc.returncode == 0
          and outcome["counts"]["would_execute"] == 2
          and outcome["plan_fingerprint"] == pfp1
          and marker_lines() == []
          and not os.path.exists(exec_ledger)
          and os.path.exists(lock_path),
          json.dumps(outcome["counts"]))

    # C. Two executor processes race the same plan + ledger. The
    # winner blocks inside its first hook (barrier); the loser must
    # exit refused-as-consumed while the winner is still executing.
    argv = [sys.executable, EXEC, "--plan", plan1_path,
            "--policy", exec_policy_path, "--ledger", exec_ledger]
    procs = [subprocess.Popen(argv, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True,
                              env=env)
             for _ in range(2)]
    try:
        deadline = time.time() + 60
        exited = []
        while time.time() < deadline:
            exited = [p for p in procs if p.poll() is not None]
            if exited:
                break
            time.sleep(0.05)
        loser = exited[0] if len(exited) == 1 else None
        winner = None
        if loser is not None:
            winner = procs[1] if loser is procs[0] else procs[0]
        check("C loser refused while winner still in first hook",
              loser is not None and winner.poll() is None
              and len(marker_lines()) <= 1,
              "marker=%s" % json.dumps(marker_lines()))
    finally:
        with open(release, "w", encoding="utf-8") as fh:
            fh.write("go\n")
    outputs = [p.communicate(timeout=60) for p in procs]
    rcs = sorted(p.returncode for p in procs)
    outcomes = [json.loads(out) for out, _ in outputs]
    check("C exit codes {0,1}, one executed=2 one rejected=2",
          rcs == [0, 1]
          and sorted(o["counts"]["executed"] for o in outcomes)
          == [0, 2]
          and sorted(o["counts"]["rejected"] for o in outcomes)
          == [0, 2]
          and all(o["plan_fingerprint"] == pfp1 for o in outcomes),
          "rcs=%s" % rcs)
    loser_outcome = outcomes[procs.index(loser)] if loser else {}
    check("C loser reasons already consumed",
          all("already consumed" in r["reason"]
              for r in loser_outcome.get("results", []))
          and len(loser_outcome.get("results", [])) == 2)
    check("C hook marker exactly 2 lines (alpha+beta, one plan)",
          sorted(marker_lines()) == ["lane:alpha", "lane:beta"],
          json.dumps(marker_lines()))
    rows = ledger_rows(exec_ledger)
    check("C ledger 5 rows, plan_consumed exactly once, first row",
          len(rows) == 5
          and rows[0]["result"] == "plan_consumed"
          and sum(1 for r in rows
                  if r["result"] == "plan_consumed") == 1
          and sum(1 for r in rows if r["result"] == "executed") == 2
          and sum(1 for r in rows if r["result"] == "rejected") == 2
          and all(r["plan_fingerprint"] == pfp1 for r in rows),
          "results=%s" % [r["result"] for r in rows])

    # D. Lock timeout fails closed: driver holds the sidecar lock,
    # a fresh unconsumed plan must execute zero hooks / zero rows.
    time.sleep(1.1)
    plan2 = mint_plan()
    plan2_path = os.path.join(tmp, "plan2.json")
    shutil.copyfile(plan_out, plan2_path)
    pfp2 = plan_fp(plan2)
    ledger_sha = sha(exec_ledger)
    holder = open(lock_path, "a+", encoding="utf-8")
    try:
        fcntl.flock(holder, fcntl.LOCK_EX)
        proc, outcome = execute(plan2_path,
                                "--lock-timeout-seconds", "0.5")
    finally:
        fcntl.flock(holder, fcntl.LOCK_UN)
        holder.close()
    check("D lock timeout exit 2 naming lock path + 0.5 s",
          proc.returncode == 2
          and lock_path in outcome.get("error", "")
          and "0.5" in outcome.get("error", ""),
          outcome.get("error", "")[:130])
    check("D zero hooks, zero ledger rows on lock timeout",
          len(marker_lines()) == 2 and sha(exec_ledger) == ledger_sha)
    check("D plan2 fresh, pfp differs",
          plan2["counts"]["planned"] == 2 and pfp2 != pfp1
          and plan2["generated_at"] > plan1["generated_at"],
          "pfp2=%s" % pfp2)
    proc, outcome = execute(plan2_path)
    rows = ledger_rows(exec_ledger)
    check("D after release plan2 executes, marker 4, ledger 8 rows",
          proc.returncode == 0
          and outcome["counts"]["executed"] == 2
          and len(marker_lines()) == 4
          and len(rows) == 8
          and sum(1 for r in rows
                  if r["result"] == "plan_consumed") == 2
          and all(r["plan_fingerprint"] == pfp2 for r in rows[5:]),
          json.dumps(outcome["counts"]))

    # E. Invalid lock timeout fails loud, nothing written.
    ledger_sha = sha(exec_ledger)
    proc, outcome = execute(plan2_path, "--lock-timeout-seconds=-1")
    check("E invalid --lock-timeout-seconds=-1 exit 2, ledger same",
          proc.returncode == 2 and "lock timeout" in outcome["error"]
          and sha(exec_ledger) == ledger_sha
          and len(marker_lines()) == 4,
          outcome.get("error", "")[:90])

    # F. No policy: nothing runs, ledger untouched (default intact).
    proc = run([EXEC, "--plan", plan2_path, "--ledger", exec_ledger],
               env)
    outcome = json.loads(proc.stdout)
    check("F no policy executed=0, ledger byte-identical",
          proc.returncode == 0
          and outcome["counts"]["executed"] == 0
          and sha(exec_ledger) == ledger_sha
          and len(marker_lines()) == 4)
    check("F drains + gate ledger still byte-identical overall",
          sha(drains_path) == drains_sha and sha(gate_ledger) == gate_sha)

    passed = sum(1 for _, ok, _ in CHECKS if ok)
    print("RESULT %d/%d passed" % (passed, len(CHECKS)))
    return 0 if passed == len(CHECKS) else 1


if __name__ == "__main__":
    sys.exit(main())
```
