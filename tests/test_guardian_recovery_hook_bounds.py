"""M75 tests: bounded recovery hook execution (#483).

Large hook output must not be captured whole, a timeout must
reclaim the hook's whole process tree, and a grandchild
holding the pipes must not stall the executor. Small-output
hooks keep the pre-M75 result shape.
"""

import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bin"))


def load(name):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "bin" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


executor = load("guardian_recovery_exec")
planner = executor.planner

NOW = 1_797_000_000.0
POSIX = os.name == "posix"


def plan_with(actions, generated_at=NOW):
    return {"schema": planner.SCHEMA, "generated_at": generated_at,
            "policy": dict(planner.DEFAULT_POLICY),
            "actions": actions, "skipped": [], "truncated": 0,
            "counts": {"candidates": len(actions),
                       "planned": len(actions), "skipped": 0}}


def action(subject="lane:lane-1", episode=NOW - 600):
    return {"subject": subject, "action": "reschedule_unsent",
            "fingerprint": planner._fingerprint(
                subject, "reschedule_unsent", episode),
            "reason": "fixture",
            "evidence": {"episode_started_at": episode,
                         "episode_ended_at": NOW - 60,
                         "blocked": 1},
            "planned_at": NOW}


class HookBoundsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger = os.path.join(self.tmp.name, "recovery.jsonl")

    def run_hook(self, code, timeout_s=30, argv=None):
        hook_argv = argv or [sys.executable, "-c", code]
        policy = {"max_actions": 5, "cooldown_s": 0,
                  "per_subject_cap": 2,
                  "allowed_actions": ["reschedule_unsent"],
                  "hooks": {"reschedule_unsent": {
                      "argv": hook_argv, "timeout_s": timeout_s}}}
        outcome = executor.execute_plan(
            plan_with([action()]), policy=policy,
            ledger_path=self.ledger, now=NOW)
        return outcome["results"][0]

    def ledger_rows(self):
        with open(self.ledger, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle
                    if line.strip()]

    def test_large_stdout_bounded_tail_and_counts(self):
        result = self.run_hook(
            "import sys; sys.stdout.write('x' * 20_000_000);"
            " sys.stdout.write('ENDMARKER')")
        self.assertEqual(result["result"], "executed")
        self.assertEqual(result["stdout_bytes"], 20_000_009)
        self.assertEqual(result["stderr_bytes"], 0)
        self.assertTrue(result["hook_output_truncated"])
        self.assertEqual(len(result["stdout_tail"]),
                         executor.TAIL_CHARS)
        self.assertTrue(result["stdout_tail"].endswith("ENDMARKER"))
        rows = [r for r in self.ledger_rows()
                if r["result"] == "executed"]
        self.assertEqual(rows[0]["stdout_bytes"], 20_000_009)
        self.assertTrue(rows[0]["hook_output_truncated"])

    def test_both_streams_interleaved_no_deadlock(self):
        result = self.run_hook(
            "import os\n"
            "for _ in range(80):\n"
            "    os.write(1, b'a' * 65536)\n"
            "    os.write(2, b'b' * 65536)\n"
            "os.write(1, b'OUTEND'); os.write(2, b'ERREND')\n",
            timeout_s=30)
        self.assertEqual(result["result"], "executed")
        self.assertEqual(result["stdout_bytes"], 80 * 65536 + 6)
        self.assertEqual(result["stderr_bytes"], 80 * 65536 + 6)
        self.assertTrue(result["stdout_tail"].endswith("OUTEND"))
        self.assertTrue(result["stderr_tail"].endswith("ERREND"))

    def test_small_output_shape_unchanged(self):
        result = self.run_hook(
            "import sys; print('hello'); print('warn',"
            " file=sys.stderr)")
        self.assertEqual(result["result"], "executed")
        self.assertEqual(result["stdout_tail"], "hello\n")
        self.assertEqual(result["stderr_tail"], "warn\n")
        self.assertNotIn("hook_output_truncated", result)
        self.assertNotIn("stdout_bytes", result)
        self.assertNotIn("stderr_bytes", result)

    def test_stdin_is_devnull(self):
        result = self.run_hook(
            "import sys; data = sys.stdin.read();"
            " print('stdin-len', len(data))")
        self.assertEqual(result["result"], "executed")
        self.assertEqual(result["stdout_tail"], "stdin-len 0\n")

    def test_nonzero_exit_and_spawn_failure_unchanged(self):
        result = self.run_hook("import sys; sys.exit(3)")
        self.assertEqual(result["result"], "failed")
        self.assertEqual(result["exit_code"], 3)
        os.unlink(self.ledger)
        result = self.run_hook(
            None, argv=[os.path.join(self.tmp.name, "no-such-hook")])
        self.assertEqual(result["result"], "failed")
        self.assertIn("could not start", result["reason"])

    @unittest.skipUnless(POSIX, "process groups are POSIX")
    def test_timeout_reclaims_grandchild(self):
        marker = os.path.join(self.tmp.name, "grandchild-ran")
        grandchild = ("import time; time.sleep(2);"
                      " open(%r, 'w').write('ran')" % marker)
        code = ("import subprocess, sys, time;"
                " subprocess.Popen([sys.executable, '-c', %r]);"
                " time.sleep(30)" % grandchild)
        started = time.monotonic()
        result = self.run_hook(code, timeout_s=1)
        elapsed = time.monotonic() - started
        self.assertEqual(result["result"], "timeout")
        self.assertLess(elapsed, 10)
        time.sleep(3)
        self.assertFalse(os.path.exists(marker),
                         "grandchild acted after recorded timeout")

    @unittest.skipUnless(POSIX, "process groups are POSIX")
    def test_timeout_kills_sigterm_ignoring_hook(self):
        code = ("import signal, time;"
                " signal.signal(signal.SIGTERM, signal.SIG_IGN);"
                " print('ready', flush=True); time.sleep(30)")
        started = time.monotonic()
        result = self.run_hook(code, timeout_s=1)
        elapsed = time.monotonic() - started
        self.assertEqual(result["result"], "timeout")
        # timeout 1 + kill grace 2 + drain grace 1 + slack
        self.assertLess(elapsed, 8)
        self.assertIn("ready", result["stdout_tail"])

    @unittest.skipUnless(POSIX, "process groups are POSIX")
    def test_pipe_holding_grandchild_does_not_stall(self):
        code = ("import subprocess, sys;"
                " subprocess.Popen([sys.executable, '-c',"
                " 'import time; time.sleep(6)']);"
                " print('leader-done', flush=True)")
        started = time.monotonic()
        result = self.run_hook(code, timeout_s=30)
        elapsed = time.monotonic() - started
        self.assertEqual(result["result"], "executed")
        self.assertLess(elapsed, 5)
        self.assertIn("leader-done", result["stdout_tail"])
        self.assertTrue(result["hook_output_truncated"])


if __name__ == "__main__":
    unittest.main()
