#!/usr/bin/env python3
"""M95 slice 2 driver: real corrupt cycle-lock evidence.

Every contender case is a real separate CLI process
(bin/guardian_cycle.py --once --now NOW) over a cycle.lock written
to disk with its mtime pinned. Fresh corrupt locks must be refused
with exit 4, no traceback, and the lock byte-identical; corrupt
locks aged past the 60s grace must be reclaimed and the cycle must
complete (report.json written, lock released). Holder-side
renew/release cases run as separate processes importing the module,
since the CLI cannot renew or release another holder's lock.
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLI = [sys.executable, str(ROOT / "bin" / "guardian_cycle.py")]
NOW = 1730000000.0
STALE = 90000.0
LIVE = os.getpid()


def dead_pid():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def lock_json(**over):
    payload = {"pid": LIVE, "started_at": NOW, "heartbeat_at": NOW,
               "token": "holder"}
    payload.update(over)
    return json.dumps(payload)


def run_cli(raw, mtime=NOW):
    with tempfile.TemporaryDirectory() as tmp:
        state = Path(tmp) / "state"
        state.mkdir()
        lock = state / "cycle.lock"
        lock.write_text(raw, encoding="utf-8")
        os.utime(lock, (mtime, mtime))
        before = lock.read_bytes()
        proc = subprocess.run(
            CLI + ["--state-dir", str(state), "--once",
                   "--now", str(NOW)],
            capture_output=True, text=True, timeout=120)
        after = lock.read_bytes() if lock.exists() else None
        report = (state / "report.json").exists()
        return proc, before, after, report


def refused(raw, mtime=NOW):
    proc, before, after, _report = run_cli(raw, mtime)
    ok = proc.returncode == 4 and after == before \
        and "Traceback" not in proc.stderr
    return ok, "exit %d, lock untouched" % proc.returncode


def reclaimed(raw, mtime=NOW):
    proc, _before, after, report = run_cli(raw, mtime)
    ok = proc.returncode == 0 and after is None and report \
        and "Traceback" not in proc.stderr
    return ok, "exit %d, cycle ran, lock released" % proc.returncode


HOLDER_SNIPPET = """
import importlib.util, json, os, sys
from pathlib import Path
root, mode, raw, arg = sys.argv[1:5]
spec = importlib.util.spec_from_file_location(
    "guardian_cycle", os.path.join(root, "bin", "guardian_cycle.py"))
gc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gc)
lock = os.path.join(sys.argv[5], "cycle.lock")
raw = raw.replace("__SELF_PID__", str(os.getpid()))
Path(lock).write_text(raw, encoding="utf-8")
before = Path(lock).read_bytes()
try:
    if mode == "release":
        gc.release_lock(lock, arg)
        print(json.dumps({"raised": False,
                          "exists": os.path.exists(lock),
                          "untouched": os.path.exists(lock)
                          and Path(lock).read_bytes() == before}))
    else:
        gc.renew_lock(lock, arg, now=%r)
        data = json.loads(Path(lock).read_text(encoding="utf-8"))
        print(json.dumps({"raised": False, "data": data}))
except gc.LockHeldError:
    print(json.dumps({"raised": True,
                      "untouched": Path(lock).read_bytes() == before}))
""" % (NOW + 60)


def holder(mode, raw, arg):
    with tempfile.TemporaryDirectory() as tmp:
        proc = subprocess.run(
            [sys.executable, "-c", HOLDER_SNIPPET, str(ROOT), mode,
             raw, arg, tmp],
            capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            return None, "exit %d: %s" % (proc.returncode,
                                          proc.stderr[-200:])
        return json.loads(proc.stdout), proc.stdout.strip()


def main():
    aged = NOW - 120  # past LOCK_CORRUPT_GRACE_S (60)
    dup_pid = ('{"pid": %d, "pid": %d, "started_at": %f,'
               ' "heartbeat_at": %f, "token": "holder"}'
               % (LIVE, dead_pid(), NOW, NOW))
    dup_token = ('{"pid": %d, "started_at": %f, "heartbeat_at": %f,'
                 ' "token": "real-holder", "token": "attacker"}'
                 % (LIVE, NOW, NOW))
    token_missing = json.dumps(
        {"pid": LIVE, "started_at": NOW, "heartbeat_at": NOW})
    cases = []

    def case(name, fn):
        cases.append((name, fn))

    case("duplicate pid keys fresh", lambda: refused(dup_pid))
    case("duplicate token keys fresh", lambda: refused(dup_token))
    case("pid string fresh",
         lambda: refused(lock_json(pid=str(LIVE))))
    case("pid float fresh",
         lambda: refused(lock_json(pid=float(LIVE))))
    case("pid missing fresh", lambda: refused(json.dumps(
        {"started_at": NOW, "heartbeat_at": NOW,
         "token": "holder"})))
    case("pid bool fresh", lambda: refused(lock_json(pid=True)))
    case("pid zero fresh", lambda: refused(lock_json(pid=0)))
    case("pid huge fresh no traceback",
         lambda: refused(lock_json(pid=10 ** 30)))
    case("started_at huge int fresh no traceback",
         lambda: refused(
             '{"pid": %d, "started_at": 1%s, "heartbeat_at": %f,'
             ' "token": "holder"}' % (LIVE, "0" * 400, NOW)))
    case("heartbeat 'soon' stale start fresh mtime",
         lambda: refused(lock_json(
             started_at=NOW - STALE - 1, heartbeat_at="soon")))
    case("heartbeat NaN stale start fresh mtime",
         lambda: refused(
             '{"pid": %d, "started_at": %f, "heartbeat_at": NaN,'
             ' "token": "holder"}' % (LIVE, NOW - STALE - 1)))
    case("negative stamps fresh",
         lambda: refused(lock_json(started_at=-5, heartbeat_at=-5)))
    case("heartbeat before started fresh",
         lambda: refused(lock_json(
             started_at=NOW + 10 * STALE,
             heartbeat_at=NOW - STALE - 1)))
    case("token empty fresh", lambda: refused(lock_json(token="")))
    case("token missing fresh", lambda: refused(token_missing))
    case("duplicate pid aged past grace reclaimed",
         lambda: reclaimed(dup_pid, aged))
    case("token missing aged past grace reclaimed (not immortal)",
         lambda: reclaimed(token_missing, aged))
    case("pid string aged past grace reclaimed",
         lambda: reclaimed(lock_json(pid=str(LIVE)), aged))
    case("valid live fresh control refused",
         lambda: refused(lock_json()))
    case("valid dead pid control reclaimed",
         lambda: reclaimed(lock_json(pid=dead_pid())))
    case("pre-M78 no heartbeat fresh control refused",
         lambda: refused(json.dumps(
             {"pid": LIVE, "started_at": NOW, "token": "holder"})))
    case("stale stamps live pid control reclaimed",
         lambda: reclaimed(lock_json(
             started_at=NOW - STALE - 3600,
             heartbeat_at=NOW - STALE - 1)))
    case("extra keys fresh control refused",
         lambda: refused(lock_json(future_field={"nested": [1]})))

    def dup_release():
        out, note = holder("release", dup_token, "attacker")
        return bool(out and out["exists"] and out["untouched"]), note
    case("duplicate token release deletes nothing", dup_release)

    def renew_dead_pid():
        out, note = holder("renew", lock_json(pid=dead_pid()),
                           "holder")
        return bool(out and out["raised"] and out["untouched"]), note
    case("renew pid mismatch fails closed untouched",
         renew_dead_pid)

    def dup_renew():
        out, note = holder("renew", dup_token, "attacker")
        return bool(out and out["raised"] and out["untouched"]), note
    case("duplicate token renew fails closed untouched", dup_renew)

    def renew_valid():
        raw = ('{"pid": __SELF_PID__, "started_at": %f,'
               ' "heartbeat_at": %f, "token": "holder",'
               ' "future_field": {"nested": [1, 2]}}' % (NOW, NOW))
        out, note = holder("renew", raw, "holder")
        ok = bool(out and not out["raised"]
                  and out["data"]["heartbeat_at"] == NOW + 60
                  and out["data"]["future_field"]
                  == {"nested": [1, 2]})
        return ok, note
    case("renew valid lock preserves extra keys", renew_valid)

    passed = 0
    for index, (name, fn) in enumerate(cases, 1):
        ok, note = fn()
        passed += bool(ok)
        print("%2d. %-52s %s (%s)" % (
            index, name, "PASS" if ok else "FAIL", note))
    print("%d/%d PASS" % (passed, len(cases)))
    return 0 if passed == len(cases) else 1


if __name__ == "__main__":
    sys.exit(main())
