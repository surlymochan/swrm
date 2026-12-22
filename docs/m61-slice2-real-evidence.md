# M61 slice 2 real evidence: recovery plan in the supervision cycle (#414)

Measured 2026-12-22 against main `f4cdb1e` (slice 1, PR #415).
Every number below comes from driving the real CLI —
`python3 bin/guardian_cycle.py` as separate OS processes with the
real host sampler (no injected `sample_fn`, no in-process cycle
calls) in an isolated temp home — and reading the persisted
report, history ledger and summary back afterwards. A driver
script spawned the CLI and asserted each item (`PASS`/`FAIL` per
check, 26 checks, 26 passed, driver exit 0); it is reproduced in
the appendix. The expected plans were recomputed independently
inside the driver with `guardian_timeline.build_timeline` +
`guardian_recovery.plan_recovery` (prior-action accumulation
replayed cycle by cycle) and compared for exact equality.
Nothing is estimated; no host-identifying information is
included.

## Environment and setup

- Commit `f4cdb1e068547d24cc11af296ffd0e4d3dabdf2f`, Python
  3.12.3, Linux x86_64.
- Cycle subject `resource:m61-evidence-host` (`--subject` aligned
  with `--host-id m61-evidence-host`), state dir under a temp
  directory with `HOME` pointed at it, nothing committed from
  the run.
- Manual drain via `<state-dir>/drains.json` on the cycle
  subject; `drained` is a hard pause state, so admission is
  `pause_new` every cycle. Admission policy
  `{"bad_threshold": 1, "good_threshold": 1,
  "cooldown_seconds": 0, "pause_states": []}` plus
  `--warn-pct 99.9 --crit-pct 100` isolates the drain from real
  host memory pressure (hard states pause regardless).
- Gate ledger fixture (the recovery timeline source), seeded
  relative to driver start: `lane:alpha` two `pause_new`/`down`
  events (open episode, restart candidate), `lane:beta` two
  `pause_new`/`degraded` then `allow`/`ok` (closed episode with
  2 blocked, reschedule candidate), `lane:gamma`
  `pause_new`/`drained` (manual drain, never planned).
- Recovery policy `{"max_actions": 5, "cooldown_s": 900,
  "per_subject_cap": 2}`. No `--now` override: `--loop
  --interval 1` on the real clock.

## A. Drain in effect: supervised loop, 3 cycles

```
python3 bin/guardian_cycle.py --state-dir <state> \
  --subject resource:m61-evidence-host --host-id m61-evidence-host \
  --policy <admission-policy.json> --warn-pct 99.9 --crit-pct 100 \
  --recovery-policy <recovery-policy.json> \
  --recovery-ledger <gate.jsonl> \
  --loop --max-cycles 3 --interval 1
# exit 0; supervisor status ok, cycles_ok 3, cycles_failed 0
```

Every cycle: admission `pause_new` (drain), stage order
`sample, inventory, observe, admission, recovery, persist`.
Plans read back from the cycle reports:

| cycle | candidates | planned | skipped | truncated |
|---|---|---|---|---|
| 0 | 2 | 2 | 1 | 0 |
| 1 | 2 | 0 | 3 | 0 |
| 2 | 2 | 0 | 3 | 0 |

Cycle 0 actions: `lane:alpha restart_lane` (down, open episode,
2 blocked) and `lane:beta reschedule_unsent` (2 blocked during
the closed episode, subject recovered). `lane:gamma` is skipped
every cycle with reason "manual drain in effect; never planned,
drain never cleared here". Cycles 1–2 plan nothing: the actions
planned in cycle 0 feed later cycles as prior actions and the
900 s planner cooldown suppresses re-planning both fingerprints
(skip reasons name the cooldown). All three plans equal the
driver's independent timeline+policy recompute exactly
(actions, skipped, counts, fingerprints, timestamps).

History ledger read back (`history.jsonl`, 3 cycle lines), each
carrying compact integer `recovery_counts` exactly as the table
above (no action lists). Summary recovery block:

```json
{"cycles": 3, "totals": {"candidates": 6, "planned": 2,
 "skipped": 7, "truncated": 0}}
```

Plan-only proof: `drains.json` and the gate ledger are
byte-identical (sha256) before and after the loop, and the state
dir afterwards holds only the seven cycle artifacts
(`admission-state.json`, `drains.json`, `history.jsonl`,
`inventory.json`, `observations.json`, `report.json`,
`snapshot.json`) — no executor output, no cleared drain, no
side-effect files. The recovery executor is never invoked from
the cycle (no import path; slice 1 tests pin the stage to
`plan_recovery` only).

## B. Cross-process cooldown via `--recovery-prior`

Cycle 0's two planned actions written to a prior file; a fresh
`--once` process with `--recovery-prior` exits 0 and plans 0 of
2 candidates (cooldown), so the anti-storm ledger carries
across supervisor restarts when the operator persists it.

## C. Corrupt policy: fail-closed

Recovery policy file overwritten with broken JSON, then
`--loop --max-cycles 1`: exit 1, cycle `failed` with
`failed_stage: "recovery"`, no `recovery` key in the report,
admission decision still `pause_new` (unpolluted),
`admission-state.json` and `snapshot.json` byte-identical to
before the run, drains still byte-identical. The appended
history failure row carries no `recovery_counts`, and the
summary recovery block still reports 3 cycles.

## D. Default mode unchanged

Separate state dir, same drain, no recovery options,
`--loop --max-cycles 1`: exit 0, stage list exactly
`sample, inventory, observe, admission, persist`, no `recovery`
report key, summary has no recovery block.

## E. Configuration errors

`--recovery-policy` without any `--recovery-ledger` exits 2;
`--recovery-ledger` without `--recovery-policy` exits 2. Both
are rejected before any cycle runs.

## F. `--history-summary` readback

Exit 0; `cycles` 4 (3 ok + 1 corrupt-policy failure),
`cycles_failed` 1, recovery totals
`{"candidates": 6, "planned": 2, "skipped": 7, "truncated": 0}`.

## Acceptance mapping (epic #412)

1. Opt-in per-cycle plan-only planning in the report `recovery`
   section, never executing / clearing drains / killing — A, B.
2. `recovery_counts` in history + summary recovery block;
   count-free ledgers summarize unchanged — A, D, F (slice 1
   tests pin byte-identical pre-M61 summaries).
3. Planner/policy failure fail-closed, decisions and snapshot
   unpolluted, failure row count-free — C.
4. Default behaviour byte-identical — D (slice 1 tests pin the
   default report key set and stage list).
5. Real multi-cycle evidence with independent recompute, drain
   never cleared, hook/executor zero invocation — A–F, 26/26.
6. CI ten-green before release — slice 1 PR #415 CI run
   51067105425 attempt 5 ten-green (macos queue timeouts on
   attempts 1–4); this docs PR carries its own CI; release by
   the main round after second-party review.

## Appendix: driver

```python
#!/usr/bin/env python3
"""M61 slice 2 real-evidence driver (#414).

Drives the real CLI (bin/guardian_cycle.py) as separate OS
processes with the real host sampler in an isolated temp home,
then independently recomputes the expected plans with
guardian_timeline + guardian_recovery and reconciles.
"""
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time

REPO = sys.argv[1] if len(sys.argv) > 1 else os.getcwd()
CLI = os.path.join(REPO, "bin", "guardian_cycle.py")

CHECKS = []


def check(name, ok, detail=""):
    CHECKS.append((name, bool(ok), detail))
    print("%s %s %s" % ("PASS" if ok else "FAIL", name, detail))


def sha(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def load_mod(name):
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(REPO, "bin", name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def gate(subject, decision, state, ts):
    return {"guardian_gate": {"subject": subject,
                              "decision": decision,
                              "snapshot_state": state,
                              "decided_at": ts}}


def run_cli(args, env):
    proc = subprocess.run([sys.executable, CLI] + args,
                          capture_output=True, text=True, env=env)
    return proc


def main():
    tmp = tempfile.mkdtemp(prefix="m61-evidence-")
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
                  "per_subject_cap": 2}
    rec_policy_path = os.path.join(tmp, "recovery-policy.json")
    with open(rec_policy_path, "w", encoding="utf-8") as fh:
        json.dump(rec_policy, fh)
    adm_policy_path = os.path.join(tmp, "admission-policy.json")
    with open(adm_policy_path, "w", encoding="utf-8") as fh:
        json.dump({"bad_threshold": 1, "good_threshold": 1,
                   "cooldown_seconds": 0, "pause_states": []}, fh)
    drains_path = os.path.join(state, "drains.json")
    with open(drains_path, "w", encoding="utf-8") as fh:
        json.dump({"drains": ["resource:m61-evidence-host"]}, fh)
    drains_sha, ledger_sha = sha(drains_path), sha(ledger)

    base = ["--state-dir", state,
            "--subject", "resource:m61-evidence-host",
            "--host-id", "m61-evidence-host",
            "--policy", adm_policy_path,
            "--warn-pct", "99.9", "--crit-pct", "100"]
    rec = ["--recovery-policy", rec_policy_path,
           "--recovery-ledger", ledger]

    # A. Supervised loop, 3 cycles, drain in effect.
    proc = run_cli(base + rec + ["--loop", "--max-cycles", "3",
                                 "--interval", "1"], env)
    check("A exit 0", proc.returncode == 0, "rc=%s" % proc.returncode)
    result = json.loads(proc.stdout)
    check("A supervisor ok 3/3",
          result["status"] == "ok" and result["cycles_ok"] == 3
          and result["cycles_failed"] == 0)
    cycles = result["cycles"]
    check("A drain pauses admission every cycle",
          all(c["decision_counts"] == {"allow": 0, "pause_new": 1}
              for c in cycles))
    check("A stage order admission<recovery<persist",
          all([s["name"] for s in c["stages"]] ==
              ["sample", "inventory", "observe", "admission",
               "recovery", "persist"] for c in cycles))
    plans = [c["recovery"] for c in cycles]
    check("A cycle0 plans restart+reschedule",
          [(a["subject"], a["action"]) for a in plans[0]["actions"]]
          == [("lane:alpha", "restart_lane"),
              ("lane:beta", "reschedule_unsent")],
          json.dumps(plans[0]["counts"]))
    check("A drained lane skipped, never planned",
          [s["subject"] for s in plans[0]["skipped"]] == ["lane:gamma"]
          and "manual drain" in plans[0]["skipped"][0]["reason"])
    check("A cycles1-2 cooldown suppresses re-plan",
          [p["counts"]["planned"] for p in plans] == [2, 0, 0]
          and [p["counts"]["candidates"] for p in plans] == [2, 2, 2]
          and all("cooldown" in s["reason"]
                  for p in plans[1:] for s in p["skipped"]
                  if s["subject"] != "lane:gamma"))

    # Independent recompute with prior accumulation replay.
    timeline_mod = load_mod("guardian_timeline")
    recovery_mod = load_mod("guardian_recovery")
    with open(os.path.join(state, "admission-state.json"),
              encoding="utf-8") as fh:
        admission_state = json.load(fh)
    timeline = timeline_mod.build_timeline([ledger],
                                           state=admission_state)
    prior, recompute_ok = [], True
    for cycle, plan in zip(cycles, plans):
        expected = recovery_mod.plan_recovery(
            timeline, policy=rec_policy, now=cycle["started_at"],
            prior_actions=prior)
        recompute_ok = recompute_ok and expected == plan
        prior.extend({"fingerprint": a["fingerprint"],
                      "planned_at": a["planned_at"]}
                     for a in expected["actions"])
    check("A plans match independent timeline+policy recompute",
          recompute_ok)

    check("A drains file byte-identical", sha(drains_path) == drains_sha)
    check("A gate ledger byte-identical", sha(ledger) == ledger_sha)
    inventory = sorted(os.listdir(state))
    check("A state dir holds only cycle artifacts (no executor "
          "output)", inventory == sorted([
              "admission-state.json", "drains.json", "history.jsonl",
              "inventory.json", "observations.json", "report.json",
              "snapshot.json"]), ",".join(inventory))

    with open(os.path.join(state, "history.jsonl"),
              encoding="utf-8") as fh:
        history = [json.loads(line) for line in fh if line.strip()]
    rows_h = [e for e in history if e["kind"] == "cycle"]
    check("A history recovery_counts per cycle",
          [e.get("recovery_counts") for e in rows_h] == [
              {"candidates": 2, "planned": 2, "skipped": 1,
               "truncated": 0},
              {"candidates": 2, "planned": 0, "skipped": 3,
               "truncated": 0},
              {"candidates": 2, "planned": 0, "skipped": 3,
               "truncated": 0}])
    summary = result["history_summary"]
    check("A summary recovery block",
          summary.get("recovery") == {
              "cycles": 3,
              "totals": {"candidates": 6, "planned": 2, "skipped": 7,
                         "truncated": 0}},
          json.dumps(summary.get("recovery")))

    # B. Cross-process cooldown via --recovery-prior.
    prior_path = os.path.join(tmp, "prior.json")
    with open(prior_path, "w", encoding="utf-8") as fh:
        json.dump([{"fingerprint": a["fingerprint"],
                    "planned_at": a["planned_at"]}
                   for a in plans[0]["actions"]], fh)
    proc = run_cli(base + rec + ["--recovery-prior", prior_path,
                                 "--once"], env)
    check("B exit 0", proc.returncode == 0)
    plan_b = json.loads(proc.stdout)["cycles"][0]["recovery"]
    check("B prior file suppresses re-plan in a new process",
          plan_b["counts"]["planned"] == 0
          and plan_b["counts"]["candidates"] == 2)

    # C. Corrupt policy: fail-closed, prior state untouched.
    adm_sha = sha(os.path.join(state, "admission-state.json"))
    snap_sha = sha(os.path.join(state, "snapshot.json"))
    with open(rec_policy_path, "w", encoding="utf-8") as fh:
        fh.write("{broken")
    proc = run_cli(base + rec + ["--loop", "--max-cycles", "1",
                                 "--interval", "1"], env)
    check("C corrupt policy exit 1", proc.returncode == 1,
          "rc=%s" % proc.returncode)
    result_c = json.loads(proc.stdout)
    cycle_c = result_c["cycles"][0]
    check("C failed_stage=recovery, decisions unpolluted",
          cycle_c["status"] == "failed"
          and cycle_c["failed_stage"] == "recovery"
          and "recovery" not in cycle_c
          and cycle_c["decision_counts"] == {"allow": 0,
                                             "pause_new": 1})
    check("C admission-state/snapshot byte-identical",
          sha(os.path.join(state, "admission-state.json")) == adm_sha
          and sha(os.path.join(state, "snapshot.json")) == snap_sha)
    check("C drains still byte-identical",
          sha(drains_path) == drains_sha)
    with open(os.path.join(state, "history.jsonl"),
              encoding="utf-8") as fh:
        history = [json.loads(line) for line in fh if line.strip()]
    last = [e for e in history if e["kind"] == "cycle"][-1]
    check("C history failure row has no recovery_counts",
          last["failed_stage"] == "recovery"
          and "recovery_counts" not in last)
    check("C summary recovery cycles still 3",
          result_c["history_summary"]["recovery"]["cycles"] == 3)

    # D. Default mode: no recovery stage/key/block.
    state_d = os.path.join(tmp, "state-default")
    os.makedirs(state_d)
    with open(os.path.join(state_d, "drains.json"), "w",
              encoding="utf-8") as fh:
        json.dump({"drains": ["resource:m61-evidence-host"]}, fh)
    base_d = ["--state-dir", state_d,
              "--subject", "resource:m61-evidence-host",
              "--host-id", "m61-evidence-host",
              "--policy", adm_policy_path,
              "--warn-pct", "99.9", "--crit-pct", "100"]
    proc = run_cli(base_d + ["--loop", "--max-cycles", "1",
                             "--interval", "1"], env)
    result_d = json.loads(proc.stdout)
    cycle_d = result_d["cycles"][0]
    check("D default exit 0, no recovery stage or key",
          proc.returncode == 0 and "recovery" not in cycle_d
          and [s["name"] for s in cycle_d["stages"]] ==
          ["sample", "inventory", "observe", "admission", "persist"])
    check("D default summary has no recovery block",
          "recovery" not in result_d["history_summary"])

    # E. Config errors exit 2 before any cycle.
    with open(rec_policy_path, "w", encoding="utf-8") as fh:
        json.dump(rec_policy, fh)
    proc = run_cli(base + ["--recovery-policy", rec_policy_path], env)
    check("E policy without ledger exit 2", proc.returncode == 2)
    proc = run_cli(base + ["--recovery-ledger", ledger], env)
    check("E ledger without policy exit 2", proc.returncode == 2)

    # F. --history-summary readback matches.
    proc = run_cli(["--state-dir", state, "--history-summary"], env)
    summary_f = json.loads(proc.stdout)
    check("F history-summary recovery totals",
          proc.returncode == 0
          and summary_f["recovery"]["totals"] ==
          {"candidates": 6, "planned": 2, "skipped": 7,
           "truncated": 0}
          and summary_f["cycles"] == 4
          and summary_f["cycles_failed"] == 1)

    passed = sum(1 for _, ok, _ in CHECKS if ok)
    print("RESULT %d/%d passed" % (passed, len(CHECKS)))
    return 0 if passed == len(CHECKS) else 1


if __name__ == "__main__":
    sys.exit(main())
```
