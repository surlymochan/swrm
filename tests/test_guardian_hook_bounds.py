"""M77 tests: bounded diagnosis/escalation hook execution (#493).

The fingerprint diagnosis hook and the recovery-audit escalation
hook must not capture output whole, a timeout must reclaim the
hook's whole process tree, and a grandchild holding the pipes
must not misclassify a finished hook as timed out. Digest and
truncated semantics stay byte-identical to the pre-M77
capture-then-truncate behaviour.
"""

import hashlib
import importlib.util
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
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


gf = load("guardian_fingerprint")
cycle = load("guardian_cycle")

POSIX = os.name == "posix"
ENTRY = {"fingerprint": "abc123", "subject": "lane:lane-1",
         "state": "down", "reason": "down", "episode": 1,
         "first_seen": 0, "seen_count": 1}
LIMIT = gf.HOOK_OUTPUT_LIMIT_BYTES


def py(code):
    return [sys.executable, "-c", code]


class DiagnosisHookBoundsTests(unittest.TestCase):
    def run_hook(self, code, timeout=10.0):
        return gf._run_hook(py(code), dict(ENTRY), timeout, now=0)

    def test_spew_digest_identity_across_streams(self):
        # stdout under the limit, stderr pushes combined over it:
        # digest must equal sha256((stdout + stderr)[:limit]).
        result = self.run_hook(
            "import sys;"
            "sys.stdout.buffer.write(b'a' * 5000);"
            "sys.stderr.buffer.write(b'b' * 5000)")
        expected = hashlib.sha256(
            (b"a" * 5000 + b"b" * 5000)[:LIMIT]).hexdigest()
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["digest"], expected)
        self.assertTrue(result["output_truncated"])

    def test_spew_stdout_alone_over_limit(self):
        result = self.run_hook(
            "import sys; sys.stdout.buffer.write(b'x' * 1000000)")
        expected = hashlib.sha256(b"x" * LIMIT).hexdigest()
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["digest"], expected)
        self.assertTrue(result["output_truncated"])

    def test_small_output_not_truncated_and_stdin_delivered(self):
        result = self.run_hook(
            "import sys, json;"
            "ctx = json.load(sys.stdin);"
            "sys.stdout.buffer.write("
            " ('%s %s' % (ctx['fingerprint'],"
            " ctx['episode'])).encode())")
        expected = hashlib.sha256(b"abc123 1").hexdigest()
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["digest"], expected)
        self.assertFalse(result["output_truncated"])

    def test_spawn_failure_recorded(self):
        result = gf._run_hook(
            ["/nonexistent/m77-hook"], dict(ENTRY), 5.0, now=0)
        self.assertEqual(result["status"], "failed")
        self.assertIsNone(result["digest"])
        self.assertIn("error", result)

    @unittest.skipUnless(POSIX, "process-group semantics are POSIX")
    def test_exit_zero_grandchild_holding_pipe_is_done(self):
        started = time.monotonic()
        result = self.run_hook(
            "import subprocess, sys;"
            "subprocess.Popen([sys.executable, '-c',"
            " 'import time; time.sleep(6)'])",
            timeout=10.0)
        elapsed = time.monotonic() - started
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["exit_code"], 0)
        self.assertTrue(result["output_truncated"])
        self.assertLess(elapsed, 4.0)

    @unittest.skipUnless(POSIX, "process-group semantics are POSIX")
    def test_timeout_kills_whole_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = os.path.join(tmp, "orphan-marker")
            code = (
                "import subprocess, sys, time;"
                "subprocess.Popen([sys.executable, '-c',"
                " \"import time; time.sleep(2.5);"
                " open(%r, 'w').write('alive')\"]);"
                "time.sleep(30)" % marker)
            result = self.run_hook(code, timeout=0.5)
            self.assertEqual(result["status"], "timeout")
            self.assertIsNone(result["exit_code"])
            time.sleep(3.0)
            self.assertFalse(os.path.exists(marker))


class EscalationHookBoundsTests(unittest.TestCase):
    def run_escalation(self, code, timeout=10.0):
        config = {"escalation_hook_argv": py(code),
                  "escalation_hook_timeout_seconds": timeout}
        context = {"fingerprint": "fp1", "findings_streak": 3,
                   "findings_unchanged_streak": 2,
                   "escalate_after_cycles": 3}
        return cycle._run_escalation_hook(config, context)

    def test_spew_digest_identity_and_stdin(self):
        result = self.run_escalation(
            "import sys, json;"
            "ctx = json.load(sys.stdin);"
            "sys.stdout.write(ctx['fingerprint']);"
            "sys.stderr.buffer.write(b'y' * 100000)")
        expected = hashlib.sha256(
            (b"fp1" + b"y" * 100000)[:LIMIT]).hexdigest()
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["digest"], expected)
        self.assertTrue(result["output_truncated"])

    @unittest.skipUnless(POSIX, "process-group semantics are POSIX")
    def test_timeout_status_and_no_orphan(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = os.path.join(tmp, "orphan-marker")
            code = (
                "import subprocess, sys, time;"
                "subprocess.Popen([sys.executable, '-c',"
                " \"import time; time.sleep(2.5);"
                " open(%r, 'w').write('alive')\"]);"
                "time.sleep(30)" % marker)
            result = self.run_escalation(code, timeout=0.5)
            self.assertEqual(result["status"], "timeout")
            self.assertIsNone(result["exit_code"])
            time.sleep(3.0)
            self.assertFalse(os.path.exists(marker))


if __name__ == "__main__":
    unittest.main()
