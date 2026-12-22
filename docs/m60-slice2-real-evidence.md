# M60 slice 2 real evidence: fingerprint outcomes in the supervision history (#409)

Measured 2026-12-22 against main `faf19e1` (slice 1, PR #410).
Every number below comes from driving the real CLI —
`python3 bin/guardian_cycle.py` as separate OS processes with the
real host sampler (no injected `sample_fn`, no in-process calls) —
and reading the persisted history ledger, registry, hook log and
summary back afterwards. A driver script spawned the CLI and
asserted each item (`PASS`/`FAIL` per check, 29 checks, 29 passed,
driver exit 0); it is reproduced in the appendix. Nothing is
estimated; no host-identifying information is included.

## Environment and setup

- Commit `faf19e1d556499f538cf15d4828caff7cd1c8bed`, Python
  3.12.3, Linux x86_64.
- Subject `resource:m60-evidence-host` (`--subject` aligned with
  `--host-id m60-evidence-host`), state dir and registry under a
  temp directory, nothing committed from the run.
- Manual drain via `<state-dir>/drains.json`; `drained` is a hard
  pause state, so the decision is `pause_new` from cycle 0.
- Policy `{"bad_threshold": 1, "good_threshold": 1,
  "cooldown_seconds": 0, "pause_states": []}` plus
  `--warn-pct 99.9 --crit-pct 100`. The thresholds isolate the
  drain from this host's real memory pressure: the first driver
  run, without them, measured `mem_pct at 99% (critical)` — after
  the drain was cleared the subject kept pausing on the critical
  memory state, registering a second, distinct episode and firing
  the hook a second time (history totals `new: 2`,
  `diagnosis_done: 2`, `unresolved_total: 2`; 22/29 checks). That
  is correct guardian behaviour, not an M60 defect, but it does
  not isolate the ledger behaviour under test. Hard states
  (`drained`/`down`) pause regardless of these thresholds, so
  the drain path is unaffected.
- Real diagnosis hook script appending one JSON line per call to a
  hook log, argv `[python3, diagnose_hook.py, "{fingerprint}",
  "<hook-log>"]` via `--fingerprint-hook-json`.
- No `--now` override: `--loop --interval 1` on the real clock.

## A. Drain injected: supervised loop, 3 cycles

```
python3 bin/guardian_cycle.py --state-dir <state> \
  --subject resource:m60-evidence-host --host-id m60-evidence-host \
  --policy <policy.json> --warn-pct 99.9 --crit-pct 100 \
  --fingerprint-registry <registry.json> \
  --fingerprint-hook-json '[...]' \
  --loop --max-cycles 3 --interval 1
# exit 0; supervisor status ok, cycles_ok 3, cycles_failed 0
```

History ledger read back (`history.jsonl`, 3 cycle lines), each
carrying compact integer `fingerprint_counts` (no episode lists):

| cycle | new | repeat | diagnosis_done | unresolved_total |
|---|---|---|---|---|
| 0 | 1 | 0 | 1 | 1 |
| 1 | 0 | 1 | 0 | 1 |
| 2 | 0 | 1 | 0 | 1 |

Hook log lines: **1** (argv fingerprint `a5a454e1a3195e39`,
matching the registry key). Registry: 1 entry, `seen_count` 3,
`episode` 1, `status` `unresolved`, `diagnosis.status` `done`.

## B. Drain cleared: supervised loop, 2 more cycles

Same command, drains emptied, `--max-cycles 2` (exit 0,
cycles_ok 2). History now holds 5 cycle lines; the two new lines
record `resolved` 1 then 0 and `unresolved_total` 0 then 0. Hook
log still **1** line; registry entry `resolved`, `seen_count`
still 3.

## C. `--history-summary` readback

Exit 0; `cycles` 5, `cycles_ok` 5, and the fingerprint block:

```json
{"cycles": 5, "last_unresolved_total": 0, "max_unresolved_total": 1,
 "totals": {"diagnosis_done": 1, "diagnosis_failed": 0,
            "diagnosis_skipped": 0, "malformed": 0, "new": 1,
            "repeat": 2, "resolved": 1}}
```

Cross-checked against ground truth: totals `new` 1 equals the
registry entry count (1) and `diagnosis_done` 1 equals the hook
log line count (1) — the ledger alone now answers how many
episodes opened/resolved and whether the hook fired, without the
overwritten per-cycle report.

## D. Default unchanged: supervised loop without registry

Fresh state dir, drain injected, `--loop --max-cycles 2` without
`--fingerprint-registry` (exit 0): no history line carries
`fingerprint_counts`, and `--history-summary` has **no**
`fingerprint` block (keys exactly the pre-M60 set: cycles,
cycles_failed, cycles_ok, entries, failures_by_stage,
first_started_at, last_started_at, last_status, last_stop_reason,
max_consecutive_failures, schema, supervisor_stops,
total_duration_s).

## E. Corrupt registry: failed cycle records no counts

Registry overwritten with corrupt bytes, drain re-injected,
`--loop --max-cycles 1`: supervisor `failed`, cycles_failed 1,
exit 1. The failed history line records
`failed_stage: fingerprint` and **no** `fingerprint_counts` (no
scan summary is claimed for a stage that never completed).
`--history-summary` then shows `failures_by_stage:
{"fingerprint": 1}` with fingerprint totals unchanged from §C
(cycles 5, `new` 1).

## Tests (one combined run)

`python3 -m unittest tests.test_guardian_cycle_fingerprint
tests.test_guardian_cycle tests.test_guardian_fingerprint`
→ **117 tests, OK**, 0.371 s. Slice-1 PR #410 CI: 10/10 legs
green (attempt 2; attempt 1 macos py3.9/py3.11 cancelled at the
15-minute runner-queue bound, rerun passed).

## Acceptance against epic #407

1. **Counts in history entries** — §A/§B: every supervised cycle
   line carries compact integer `fingerprint_counts`; §D/§E:
   default mode and failed-fingerprint cycles keep the pre-M60
   line shape (absent key).
2. **Summary aggregation** — §C: totals, cycles-with-fingerprint
   and last/max unresolved from `--history-summary`; §D: no
   fingerprint block when no entry carries counts (pre-M60
   ledgers summarize identically).
3. **Malformed ledger fields** — slice-1
   `HistoryLedgerTests.test_malformed_counts_ignored_per_field`
   (in the 117-test run): non-dict / string / bool / negative /
   float counts ignored per-field, summary never crashes.
4. **Default unchanged** — §D real-process evidence above.
5. **Real evidence totals match ground truth** — §C
   cross-checks against registry and hook log.
6. **CI + release** — PR #410 CI 10/10 (above); this slice's PR
   CI and the v0.4.79 tag/Release are recorded on epic #407.

## Appendix: driver script

```python
#!/usr/bin/env python3
"""M60 slice 2 driver: real CLI processes, real host sampler."""
import json, os, subprocess, sys, tempfile

ROOT = sys.argv[1]
checks = []
def check(name, cond, detail=""):
    checks.append((name, bool(cond), detail))
    print(("PASS " if cond else "FAIL ") + name + (f" :: {detail}" if detail else ""))

tmp = tempfile.mkdtemp(prefix="m60-evidence-")
state = os.path.join(tmp, "state"); os.makedirs(state)
registry = os.path.join(tmp, "registry.json")
hook_log = os.path.join(tmp, "hook.log")
hook = os.path.join(tmp, "diagnose_hook.py")
with open(hook, "w") as fh:
    fh.write("import json,sys\nctx=json.load(sys.stdin)\n"
             "open(sys.argv[2],'a').write(json.dumps({'argv_fingerprint':sys.argv[1],'context':ctx})+'\\n')\n")
policy = os.path.join(tmp, "policy.json")
json.dump({"bad_threshold":1,"good_threshold":1,"cooldown_seconds":0,"pause_states":[]}, open(policy,"w"))
def drains(subjects):
    json.dump({"drains": subjects}, open(os.path.join(state,"drains.json"),"w"))
BASE = [sys.executable, os.path.join(ROOT,"bin/guardian_cycle.py"),
        "--state-dir", state, "--subject", "resource:m60-evidence-host",
        "--host-id", "m60-evidence-host", "--policy", policy, "--warn-pct", "99.9", "--crit-pct", "100"]
FP = ["--fingerprint-registry", registry, "--fingerprint-hook-json",
      json.dumps([sys.executable, hook, "{fingerprint}", hook_log])]
def run(args):
    p = subprocess.run(BASE+args, capture_output=True, text=True)
    return p.returncode, json.loads(p.stdout) if p.stdout.strip() else {}

# A: drain, supervised 3 cycles
drains(["resource:m60-evidence-host"])
rc, out = run(FP+["--loop","--max-cycles","3","--interval","1"])
check("A exit 0", rc==0, str(rc))
check("A supervisor ok 3/0", out.get("status")=="ok" and out.get("cycles_ok")==3 and out.get("cycles_failed")==0)
hist = [json.loads(l) for l in open(os.path.join(state,"history.jsonl"))]
cyc = [e for e in hist if e["kind"]=="cycle"]
check("A history 3 cycle lines", len(cyc)==3, str(len(cyc)))
check("A counts new 1,0,0", [e["fingerprint_counts"]["new"] for e in cyc]==[1,0,0])
check("A counts repeat 0,1,1", [e["fingerprint_counts"]["repeat"] for e in cyc]==[0,1,1])
check("A counts diagnosis_done 1,0,0", [e["fingerprint_counts"]["diagnosis_done"] for e in cyc]==[1,0,0])
check("A counts unresolved 1,1,1", [e["fingerprint_counts"]["unresolved_total"] for e in cyc]==[1,1,1])
check("A counts compact ints only", all(isinstance(v,int) for e in cyc for v in e["fingerprint_counts"].values()))
hook_lines = open(hook_log).read().strip().splitlines()
check("A hook exactly once", len(hook_lines)==1, str(len(hook_lines)))
reg = json.load(open(registry)); entry = next(iter(reg["entries"].values()))
check("A registry seen_count 3 unresolved done",
      entry["seen_count"]==3 and entry["status"]=="unresolved" and entry["diagnosis"]["status"]=="done",
      json.dumps({k:entry[k] for k in ("seen_count","status","episode")}))
fp_id = next(iter(reg["entries"]))
check("A hook argv fingerprint matches registry",
      json.loads(hook_lines[0])["argv_fingerprint"]==fp_id, fp_id)

# B: undrain, supervised 2 cycles (resolve + steady allow)
drains([])
rc, out = run(FP+["--loop","--max-cycles","2","--interval","1"])
check("B exit 0 ok 2/0", rc==0 and out.get("cycles_ok")==2)
hist = [json.loads(l) for l in open(os.path.join(state,"history.jsonl"))]
cyc = [e for e in hist if e["kind"]=="cycle"]
check("B history 5 cycle lines total", len(cyc)==5, str(len(cyc)))
check("B counts resolved 1,0", [e["fingerprint_counts"]["resolved"] for e in cyc[3:]]==[1,0])
check("B counts unresolved 0,0", [e["fingerprint_counts"]["unresolved_total"] for e in cyc[3:]]==[0,0])
check("B hook still once", len(open(hook_log).read().strip().splitlines())==1)
reg = json.load(open(registry)); entry = next(iter(reg["entries"].values()))
check("B registry resolved seen_count 3", entry["status"]=="resolved" and entry["seen_count"]==3)

# C: history-summary CLI readback
rc, summ = run(["--history-summary"])
check("C summary exit 0", rc==0)
check("C summary cycles 5 ok 5", summ["cycles"]==5 and summ["cycles_ok"]==5)
block = summ.get("fingerprint") or {}
check("C fingerprint cycles 5", block.get("cycles")==5, json.dumps(block))
check("C totals", block.get("totals")=={"new":1,"repeat":2,"resolved":1,"malformed":0,
      "diagnosis_done":1,"diagnosis_failed":0,"diagnosis_skipped":0}, json.dumps(block.get("totals")))
check("C last/max unresolved 0/1", block.get("last_unresolved_total")==0 and block.get("max_unresolved_total")==1)
check("C totals match registry+hook", block["totals"]["new"]==len(reg["entries"])
      and block["totals"]["diagnosis_done"]==len(open(hook_log).read().strip().splitlines()))

# D: default supervised, fresh state: no fingerprint anywhere
state2 = os.path.join(tmp,"state2"); os.makedirs(state2)
json.dump({"drains":["resource:m60-evidence-host"]}, open(os.path.join(state2,"drains.json"),"w"))
base2 = [sys.executable, os.path.join(ROOT,"bin/guardian_cycle.py"),"--state-dir",state2,
         "--subject","resource:m60-evidence-host","--host-id","m60-evidence-host","--policy",policy,"--warn-pct","99.9","--crit-pct","100"]
p = subprocess.run(base2+["--loop","--max-cycles","2","--interval","1"],capture_output=True,text=True)
check("D default loop exit 0", p.returncode==0)
hist2 = [json.loads(l) for l in open(os.path.join(state2,"history.jsonl"))]
check("D no fingerprint_counts in history", all("fingerprint_counts" not in e for e in hist2))
p = subprocess.run(base2+["--history-summary"],capture_output=True,text=True)
summ2 = json.loads(p.stdout)
check("D summary has no fingerprint block", "fingerprint" not in summ2, json.dumps(sorted(summ2)))

# E: corrupt registry supervised 1 cycle: failed, no counts recorded
with open(registry,"w") as fh: fh.write("{not json: m60-evidence-corrupt")
drains(["resource:m60-evidence-host"])
rc, out = run(FP+["--loop","--max-cycles","1","--interval","1"])
check("E corrupt loop fails", out.get("status")=="failed" and out.get("cycles_failed")==1, f"rc={rc}")
hist = [json.loads(l) for l in open(os.path.join(state,"history.jsonl"))]
cyc = [e for e in hist if e["kind"]=="cycle"]
check("E failed entry stage fingerprint, no counts",
      cyc[-1]["failed_stage"]=="fingerprint" and "fingerprint_counts" not in cyc[-1])
rc, summ = run(["--history-summary"])
check("E summary failures_by_stage + totals unchanged",
      summ["failures_by_stage"]=={"fingerprint":1} and summ["fingerprint"]["totals"]["new"]==1
      and summ["fingerprint"]["cycles"]==5, json.dumps(summ["fingerprint"]))

print(json.dumps({"tmp":tmp,"checks":len(checks),"passed":sum(1 for _,ok,_ in checks if ok)}))
sys.exit(0 if all(ok for _,ok,_ in checks) else 1)
```
