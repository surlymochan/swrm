"""M58 slice 1 (#398): fingerprint registry cross-process lock.

scan_files must hold the <registry>.lock sidecar lock across
load -> scan -> pre-hook running persist -> hook -> final
persist, with a bounded wait (default 10 s) that fails loud
(exit 2, nothing written) on timeout. Concurrent scanners must
not lose updates or fire the one-shot diagnosis hook twice;
single-process behaviour/output/registry format are unchanged.

Run: python3 -m unittest tests.test_m58_slice1
"""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODULE_PATH = os.path.join(ROOT, "bin", "guardian_fingerprint.py")


def load_module():
    spec = importlib.util.spec_from_file_location(
        "guardian_fingerprint", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gf = load_module()


def decision(subject="lane:lane-1", decision="pause_new", state="down",
             reasons=("state down pauses new assignments immediately",)):
    return {
        "schema": "guardian-admission/1",
        "subject": subject,
        "decision": decision,
        "snapshot_state": state,
        "effective_state": state,
        "reasons": list(reasons),
    }


# Child scanner: waits for the go-file so both processes contend,
# then scans the same decisions `iterations` times with a hook
# that appends one line per invocation to the hook log.
CHILD = r"""
import importlib.util
import os
import sys
import time

module_path, decisions, registry, go_file, hook_log, iterations = \
    sys.argv[1:7]
spec = importlib.util.spec_from_file_location(
    "guardian_fingerprint", module_path)
gf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gf)
deadline = time.monotonic() + 30
while not os.path.exists(go_file):
    if time.monotonic() > deadline:
        sys.exit(3)
    time.sleep(0.005)
hook = [sys.executable, "-c",
        "import sys; open(sys.argv[1], 'a').write('ran' + chr(10))",
        hook_log]
for _ in range(int(iterations)):
    gf.scan_files(decisions, registry, hook_argv=hook)
"""


class RegistryLockCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.registry_path = os.path.join(self.dir, "registry.json")
        self.decisions_path = os.path.join(self.dir, "decisions.json")
        self.lock_path = self.registry_path + ".lock"

    def write_decisions(self, payload):
        with open(self.decisions_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)

    def registry_bytes(self):
        with open(self.registry_path, "rb") as handle:
            return handle.read()

    def registry(self):
        return json.loads(self.registry_bytes().decode("utf-8"))

    def only_entry(self):
        entries = self.registry()["entries"]
        self.assertEqual(len(entries), 1)
        return next(iter(entries.values()))

    def test_concurrent_processes_exact_count_and_hook_once(self):
        iterations = 25
        self.write_decisions([decision()])
        go_file = os.path.join(self.dir, "go")
        hook_log = os.path.join(self.dir, "hook.log")
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", CHILD, MODULE_PATH,
                 self.decisions_path, self.registry_path, go_file,
                 hook_log, str(iterations)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True)
            for _ in range(2)]
        with open(go_file, "w", encoding="utf-8") as handle:
            handle.write("go\n")
        for proc in procs:
            _out, err = proc.communicate(timeout=120)
            self.assertEqual(proc.returncode, 0, err)
        entry = self.only_entry()
        # No lost updates: every one of the 2*iterations scans
        # counted exactly once despite full contention.
        self.assertEqual(entry["seen_count"], 2 * iterations)
        self.assertEqual(entry["episode"], 1)
        self.assertEqual(entry["status"], "unresolved")
        self.assertEqual(entry["diagnosis"]["status"], "done")
        # One-shot hook fired exactly once for the episode, even
        # though both processes raced to register it.
        with open(hook_log, encoding="utf-8") as handle:
            self.assertEqual(handle.read().splitlines(), ["ran"])
        self.assertTrue(os.path.exists(self.lock_path))

    def test_lock_held_timeout_fails_loud_and_writes_nothing(self):
        self.write_decisions([decision()])
        gf.scan_files(self.decisions_path, self.registry_path,
                      now=1000.0)
        before = self.registry_bytes()
        self.assertEqual(self.only_entry()["seen_count"], 1)

        holder = open(self.lock_path, "a+", encoding="utf-8")
        try:
            gf._flock(holder, gf.LOCK_EX)
            started = time.monotonic()
            with self.assertRaises(gf.RegistryLockTimeout):
                gf.scan_files(self.decisions_path,
                              self.registry_path, now=1001.0,
                              lock_timeout_seconds=0.3)
            elapsed = time.monotonic() - started
            # Bounded wait: waited for the lock, did not hang.
            self.assertGreaterEqual(elapsed, 0.25)
            self.assertLess(elapsed, 5.0)
            self.assertEqual(self.registry_bytes(), before)

            # CLI surface: exit 2, loud stderr, registry untouched.
            proc = subprocess.run(
                [sys.executable, MODULE_PATH, "scan",
                 "--decisions", self.decisions_path,
                 "--registry", self.registry_path,
                 "--lock-timeout-seconds", "0.3"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, timeout=60)
            self.assertEqual(proc.returncode, 2, proc.stdout)
            self.assertIn("lock", proc.stderr.lower())
            self.assertEqual(self.registry_bytes(), before)
        finally:
            gf._flock(holder, gf.LOCK_UN)
            holder.close()

        # Lock released: scanning works again and counts resume.
        gf.scan_files(self.decisions_path, self.registry_path,
                      now=1002.0)
        self.assertEqual(self.only_entry()["seen_count"], 2)

    def test_single_process_regression_and_format_unchanged(self):
        self.write_decisions([decision()])
        summary = gf.scan_files(self.decisions_path,
                                self.registry_path, now=1000.0)
        self.assertEqual(summary["counts"]["new"], 1)
        self.assertEqual(summary["counts"]["diagnosis_skipped"], 1)
        registry = self.registry()
        self.assertEqual(set(registry), {"schema", "entries"})
        self.assertEqual(registry["schema"],
                         "guardian-fingerprint-registry/1")
        entry = self.only_entry()
        self.assertEqual(entry["seen_count"], 1)
        self.assertEqual(entry["diagnosis"]["status"], "skipped")
        # Lock sidecar exists, carries no registry data, and is
        # not part of the registry document.
        self.assertTrue(os.path.exists(self.lock_path))
        self.assertEqual(os.path.getsize(self.lock_path), 0)

        summary = gf.scan_files(self.decisions_path,
                                self.registry_path, now=1001.0)
        self.assertEqual(summary["counts"]["repeat"], 1)
        self.assertEqual(self.only_entry()["seen_count"], 2)

        self.write_decisions([decision(decision="allow")])
        summary = gf.scan_files(self.decisions_path,
                                self.registry_path, now=1002.0)
        self.assertEqual(summary["counts"]["resolved"], 1)
        self.assertEqual(self.only_entry()["status"], "resolved")

    def test_illegal_lock_timeout_and_corrupt_registry_release(self):
        self.write_decisions([decision()])
        for bad in (-1, float("inf"), float("nan"), "10", True,
                    gf.MAX_LOCK_TIMEOUT_S + 1):
            with self.assertRaises(ValueError):
                gf.scan_files(self.decisions_path,
                              self.registry_path,
                              lock_timeout_seconds=bad)
        self.assertFalse(os.path.exists(self.registry_path))
        self.assertEqual(gf.validate_lock_timeout(None),
                         gf.DEFAULT_LOCK_TIMEOUT_S)
        self.assertEqual(gf.DEFAULT_LOCK_TIMEOUT_S, 10.0)

        # A corrupt registry still fails loud under the lock, and
        # the lock is released afterwards (no leaked hold).
        with open(self.registry_path, "w", encoding="utf-8") as handle:
            handle.write("{corrupt")
        with self.assertRaises(gf.RegistryError):
            gf.scan_files(self.decisions_path, self.registry_path,
                          lock_timeout_seconds=1.0)
        os.unlink(self.registry_path)
        gf.scan_files(self.decisions_path, self.registry_path,
                      now=1000.0, lock_timeout_seconds=1.0)
        self.assertEqual(self.only_entry()["seen_count"], 1)


if __name__ == "__main__":
    unittest.main()
