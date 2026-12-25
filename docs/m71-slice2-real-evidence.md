# M71 slice 2 real evidence: fingerprint diagnosis-hook bounded retry (#464)

Measured 2026-12-26 (Asia/Singapore) on main `13815d7` (slice 1
PR #465 merged, CI run 51835244428, 10/10 checks pass after
queue-cancelled macos legs were rerun), Python 3.12.3, Linux
x86_64. Every number below comes from driving the real CLI
`bin/guardian_fingerprint.py scan` as separate OS processes in
isolated temp dirs, with a real hook subprocess whose exit code
comes from a per-scenario plan file (e.g. `7` then `0` = fail
once, then succeed; `sleep` = hang inside the hook so the scan
process can be SIGKILLed mid-hook). A driver script spawned the
CLI and asserted each item (17 checks, 17 passed, driver exit
0); it is reproduced in the appendix. Nothing is estimated; no
host-identifying information is included.

Setup: one `pause_new` decision (`lane:lane-1`, state `down`),
fingerprint `b34093a863031d4b` throughout. The hook appends each
stdin context JSON to a log, so firing counts and the `attempt`
fields below are read back from what the hook actually received.

## A. Failed hook retried after cooldown, success deduped

With `--diagnosis-hook-max-attempts 3
--diagnosis-hook-retry-after-scans 2` and a hook exiting 7 on
its first firing and 0 on its second, four scans all exited 0
and the hook fired exactly twice: failure on scan 1
(`diagnosis_failed` 1), no firing on the cooldown scan 2,
success on scan 3 (`diagnosis_done` 1), no firing on scan 4.
The two hook contexts carried `attempt` 1 then 2 and
`max_attempts` 3. The registry recorded `status: done,
attempts: 2, exit_code: 0`.

## B. Exhaustion is visible and final

With `--diagnosis-hook-max-attempts 2` and a hook always
exiting 7, three scans fired the hook exactly twice. The second
scan reported `diagnosis_exhausted` 1 and the registry recorded
`status: exhausted, attempts: 2, exit_code: 7`; the third scan
did not fire again.

## C. Default behaviour unchanged (no retry options)

Without the retry options and a hook plan `7` then `0`, three
scans fired the hook exactly once. The registry diagnosis stayed
`status: failed, exit_code: 7` with no `attempts` /
`retry_in_scans` fields, and the hook context carried no
`attempt` field: the M55 at-most-once shape is unchanged.

## D. SIGKILL mid-hook: restart never exceeds the bound

With `--diagnosis-hook-max-attempts 2
--diagnosis-hook-retry-after-scans 1` and a hook that hangs
inside its first firing, the registry already held
`status: running, attempts: 1` while the hook was still running
(the attempt is persisted before execution). The scan process
was SIGKILLed (returncode -9). A fresh scan process retried as
attempt 2, succeeded (`status: done, attempts: 2`), and a
further scan did not fire: total firings 2, equal to the bound,
never above it.

## E. Crash on the only attempt: exhausted, no refire

With `--diagnosis-hook-max-attempts 1` and the same hanging
hook, SIGKILL mid-hook followed by a fresh scan fired the hook
no further time (exactly 1 firing total) and recorded
`status: exhausted, attempts: 1` with `diagnosis_exhausted` 1.

## F. Configuration errors exit 2

Retry without a hook, cooldown without an attempt bound, and
`--diagnosis-hook-max-attempts 0` each exited 2 with a named
error and wrote nothing.

## Acceptance summary

Opt-in bounded retry mirrors M70: default at-most-once
unchanged (C), success dedupes (A), exhaustion visible and
final (B, E), `running` persisted with the attempt count before
execution so a killed process cannot exceed the bound after
restart (D, E), configuration errors exit 2 (F). Cycle-surface
passthrough (`--fingerprint-hook-max-attempts` /
`--fingerprint-hook-retry-after-cycles`) is covered by unit
tests in slice 1. No subcommand signature, SKILL contract,
`OPENSWARM_*` variable or bin path changed.

## Appendix: driver

```python
#!/usr/bin/env python3
"""M71 slice 2 real-evidence driver: drives the real
bin/guardian_fingerprint.py CLI as separate OS processes with a
real hook subprocess whose exit code comes from a plan file."""
import json, os, signal, subprocess, sys, tempfile, time

ROOT = sys.argv[1]
CLI = [sys.executable, os.path.join(ROOT, "bin",
                                    "guardian_fingerprint.py")]
checks = []
def check(name, cond, detail=""):
    checks.append((name, bool(cond), detail))
    print(("PASS " if cond else "FAIL ") + name, detail)

HOOK = '''#!/usr/bin/env python3
import json, os, sys, time
d = os.path.dirname(os.path.abspath(__file__))
ctx = sys.stdin.read()
with open(os.path.join(d, "hook.log"), "a") as fh:
    fh.write(ctx + "\\n")
n = sum(1 for _ in open(os.path.join(d, "hook.log")))
plan = open(os.path.join(d, "plan.txt")).read().split()
step = plan[min(n - 1, len(plan) - 1)]
if step == "sleep":
    open(os.path.join(d, "started"), "w").write("1")
    time.sleep(30)
    sys.exit(0)
sys.exit(int(step))
'''

DECISION = [{"subject": "lane:lane-1", "decision": "pause_new",
             "effective_state": "down",
             "reasons": ["state down pauses new assignments"]}]

def scenario(plan):
    d = tempfile.mkdtemp(prefix="m71-")
    with open(os.path.join(d, "hook.py"), "w") as fh: fh.write(HOOK)
    with open(os.path.join(d, "plan.txt"), "w") as fh:
        fh.write(" ".join(plan))
    with open(os.path.join(d, "decisions.json"), "w") as fh:
        json.dump(DECISION, fh)
    return d

def scan(d, *extra, now=1000):
    proc = subprocess.run(
        CLI + ["scan", "--decisions", os.path.join(d, "decisions.json"),
               "--registry", os.path.join(d, "registry.json"),
               "--now", str(now),
               "--diagnosis-hook-json",
               json.dumps([sys.executable,
                           os.path.join(d, "hook.py")])] + list(extra),
        capture_output=True, text=True)
    return proc

def entry(d):
    reg = json.load(open(os.path.join(d, "registry.json")))
    return next(iter(reg["entries"].values()))

def firings(d):
    p = os.path.join(d, "hook.log")
    if not os.path.exists(p): return []
    return [json.loads(l) for l in open(p) if l.strip()]

# A: fail, cooldown scan (no fire), success, deduped.
d = scenario(["7", "0"])
args = ["--diagnosis-hook-max-attempts", "3",
        "--diagnosis-hook-retry-after-scans", "2"]
p1 = scan(d, *args, now=1000); s1 = json.loads(p1.stdout)
p2 = scan(d, *args, now=1060)
p3 = scan(d, *args, now=1120); s3 = json.loads(p3.stdout)
p4 = scan(d, *args, now=1180)
f = firings(d); diag = entry(d)["diagnosis"]
check("A exits 0", [p.returncode for p in (p1,p2,p3,p4)] == [0]*4)
check("A exactly 2 firings (fail, cooldown, success, dedupe)",
      len(f) == 2, "firings=%d" % len(f))
check("A attempts in contexts 1 then 2, max 3",
      [x.get("attempt") for x in f] == [1, 2]
      and all(x.get("max_attempts") == 3 for x in f))
check("A registry done attempts=2",
      diag["status"] == "done" and diag["attempts"] == 2, str(diag))
check("A counts failed then done",
      s1["counts"]["diagnosis_failed"] == 1
      and s3["counts"]["diagnosis_done"] == 1)
print("A fingerprint", entry(d)["fingerprint"])

# B: exhausted at bound, visible, never refires.
d = scenario(["7"])
args = ["--diagnosis-hook-max-attempts", "2"]
scan(d, *args, now=1000)
p = scan(d, *args, now=1060); s = json.loads(p.stdout)
scan(d, *args, now=1120)
diag = entry(d)["diagnosis"]
check("B exactly 2 firings at bound", len(firings(d)) == 2)
check("B exhausted visible registry+counts",
      diag["status"] == "exhausted" and diag["attempts"] == 2
      and diag["exit_code"] == 7
      and s["counts"]["diagnosis_exhausted"] == 1, str(diag))

# C: default (no retry options) failure never retries, no new fields.
d = scenario(["7", "0"])
scan(d, now=1000); scan(d, now=1060); scan(d, now=1120)
diag = entry(d)["diagnosis"]
check("C default exactly 1 firing", len(firings(d)) == 1)
check("C default shape unchanged (no attempts fields)",
      diag["status"] == "failed" and "attempts" not in diag
      and "attempt" not in firings(d)[0], str(diag))

# D: SIGKILL the scan process mid-hook; restart never exceeds bound.
d = scenario(["sleep", "0"])
args = ["--diagnosis-hook-max-attempts", "2",
        "--diagnosis-hook-retry-after-scans", "1"]
proc = subprocess.Popen(
    CLI + ["scan", "--decisions", os.path.join(d, "decisions.json"),
           "--registry", os.path.join(d, "registry.json"),
           "--now", "1000", "--diagnosis-hook-json",
           json.dumps([sys.executable, os.path.join(d, "hook.py")])]
    + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
for _ in range(200):
    if os.path.exists(os.path.join(d, "started")): break
    time.sleep(0.05)
diag = entry(d)["diagnosis"]  # running persisted before hook ran
check("D running persisted pre-hook with attempts=1",
      diag["status"] == "running" and diag["attempts"] == 1, str(diag))
proc.send_signal(signal.SIGKILL); proc.wait()
check("D scan process SIGKILLed", proc.returncode == -9,
      "rc=%s" % proc.returncode)
p = scan(d, *args, now=1060)  # restart: interrupted attempt counted
diag = entry(d)["diagnosis"]
check("D restart retries as attempt 2 and succeeds",
      p.returncode == 0 and len(firings(d)) == 2
      and firings(d)[1].get("attempt") == 2
      and diag["status"] == "done" and diag["attempts"] == 2,
      str(diag))
scan(d, *args, now=1120)
check("D total firings never exceed max_attempts=2",
      len(firings(d)) == 2)

# E: crash on the only attempt -> exhausted on restart, no refire.
d = scenario(["sleep", "0"])
args = ["--diagnosis-hook-max-attempts", "1"]
proc = subprocess.Popen(
    CLI + ["scan", "--decisions", os.path.join(d, "decisions.json"),
           "--registry", os.path.join(d, "registry.json"),
           "--now", "1000", "--diagnosis-hook-json",
           json.dumps([sys.executable, os.path.join(d, "hook.py")])]
    + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
for _ in range(200):
    if os.path.exists(os.path.join(d, "started")): break
    time.sleep(0.05)
proc.send_signal(signal.SIGKILL); proc.wait()
p = scan(d, *args, now=1060); s = json.loads(p.stdout)
diag = entry(d)["diagnosis"]
check("E crash at bound -> exhausted, exactly 1 firing",
      len(firings(d)) == 1 and diag["status"] == "exhausted"
      and s["counts"]["diagnosis_exhausted"] == 1, str(diag))

# F: configuration errors exit 2.
d = scenario(["0"])
p = subprocess.run(CLI + ["scan", "--decisions",
    os.path.join(d, "decisions.json"), "--registry",
    os.path.join(d, "registry.json"),
    "--diagnosis-hook-max-attempts", "3"],
    capture_output=True, text=True)
check("F retry without hook exit 2", p.returncode == 2, p.stderr.strip())
p = scan(d, "--diagnosis-hook-retry-after-scans", "2")
check("F cooldown without bound exit 2", p.returncode == 2,
      p.stderr.strip())
p = scan(d, "--diagnosis-hook-max-attempts", "0")
check("F max-attempts 0 exit 2", p.returncode == 2, p.stderr.strip())

failed = [c for c in checks if not c[1]]
print("TOTAL %d checks, %d passed, %d failed"
      % (len(checks), len(checks) - len(failed), len(failed)))
sys.exit(1 if failed else 0)
```
