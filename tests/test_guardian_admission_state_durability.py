"""M82 slice 1 tests: corrupt admission state fails closed (#518).

Pre-M82, decide_and_persist silently reset a torn/corrupt state to a
fresh allow and overwrote the evidence; the atomic writers never
fsynced. Now: missing state bootstraps, corrupt state raises
AdmissionStateError byte-identically preserved, the CLI exits 2, the
dispatch gate blocks (dry-run included), and atomic JSON writes
fsync file + directory.
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "bin"))

import guardian_admission as ga  # noqa: E402
import guardian_cycle as gc  # noqa: E402
import guardian_host_sample as ghs  # noqa: E402
import guardian_inventory as gi  # noqa: E402
import guardian_observe as go  # noqa: E402

import _load  # noqa: E402

xs = _load.load()


def snapshot(state, generated_at, subject="lane:lane-1"):
    kind, _, subject_id = subject.partition(":")
    return {"schema": "guardian-observe/1", "generated_at": generated_at,
            "overall": state,
            "subjects": [{"kind": kind, "id": subject_id, "state": state,
                          "underlying_state": state, "reasons": []}],
            "drains": []}


CORRUPT = {
    "torn": '{"schema": "guardian-admission-state/1", "subjects": {"lane',
    "empty": "",
    "non-dict": "[1, 2]",
    "wrong-schema": '{"schema": "other/9", "subjects": {}}',
    "subjects-not-dict":
        '{"schema": "guardian-admission-state/1", "subjects": [1]}',
    "garbage": "not json at all",
}


class CorruptStateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.snap = os.path.join(self.tmp.name, "snapshot.json")
        self.state = os.path.join(self.tmp.name, "state.json")

    def write_snap(self, state, ts=1000.0):
        with open(self.snap, "w", encoding="utf-8") as handle:
            json.dump(snapshot(state, ts), handle)

    def test_missing_state_bootstraps(self):
        self.assertIsNone(ga.load_admission_state(self.state))
        self.write_snap("ok")
        decision = ga.decide_and_persist(self.snap, "lane:lane-1",
                                         self.state, now=1000.0)
        self.assertEqual(decision["decision"], "allow")
        self.assertTrue(os.path.exists(self.state))

    def test_corrupt_variants_raise_and_preserve_bytes(self):
        for label, content in CORRUPT.items():
            with open(self.state, "w", encoding="utf-8") as handle:
                handle.write(content)
            self.write_snap("ok", 1010.0)
            with self.assertRaises(ga.AdmissionStateError, msg=label):
                ga.decide_and_persist(self.snap, "lane:lane-1",
                                      self.state, now=1010.0)
            with open(self.state, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), content, label)

    def test_torn_state_does_not_reset_pause(self):
        self.write_snap("down", 1000.0)
        first = ga.decide_and_persist(self.snap, "lane:lane-1",
                                      self.state, now=1000.0)
        self.assertEqual(first["decision"], "pause_new")
        with open(self.state, "rb") as handle:
            raw = handle.read()
        with open(self.state, "wb") as handle:
            handle.write(raw[:len(raw) // 2])  # torn write
        self.write_snap("ok", 1010.0)
        with self.assertRaises(ga.AdmissionStateError):
            ga.decide_and_persist(self.snap, "lane:lane-1",
                                  self.state, now=1010.0)

    def test_corrupt_snapshot_and_policy_raise_input_error(self):
        with open(self.snap, "w", encoding="utf-8") as handle:
            handle.write("not json")
        with self.assertRaises(ga.AdmissionInputError):
            ga.decide_and_persist(self.snap, "lane:lane-1", self.state)
        self.assertFalse(os.path.exists(self.state))

    def test_cli_corrupt_state_exits_2_and_preserves(self):
        with open(self.state, "w", encoding="utf-8") as handle:
            handle.write(CORRUPT["torn"])
        self.write_snap("ok", 1000.0)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = ga.main(["decide", "--snapshot", self.snap,
                          "--subject", "lane:lane-1",
                          "--state", self.state, "--now", "1000"])
        self.assertEqual(rc, 2)
        self.assertIn("corrupt", stderr.getvalue())
        with open(self.state, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), CORRUPT["torn"])

    def test_cli_corrupt_policy_exits_2(self):
        policy = os.path.join(self.tmp.name, "policy.json")
        with open(policy, "w", encoding="utf-8") as handle:
            handle.write("{broken")
        self.write_snap("ok", 1000.0)
        with contextlib.redirect_stderr(io.StringIO()), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = ga.main(["decide", "--snapshot", self.snap,
                          "--subject", "lane:lane-1",
                          "--state", self.state, "--policy", policy,
                          "--now", "1000"])
        self.assertEqual(rc, 2)
        self.assertFalse(os.path.exists(self.state))

    def test_cycle_loader_shares_strict_rule(self):
        self.assertIsNone(gc._load_admission_state(self.state))
        with open(self.state, "w", encoding="utf-8") as handle:
            handle.write(CORRUPT["wrong-schema"])
        with self.assertRaises(ga.AdmissionStateError):
            gc._load_admission_state(self.state)


class GateCorruptStateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "state.json")
        self.snap = os.path.join(self.tmp.name, "snapshot.json")
        with open(self.snap, "w", encoding="utf-8") as handle:
            json.dump(snapshot("ok", time.time()), handle)
        with open(self.state, "w", encoding="utf-8") as handle:
            handle.write(CORRUPT["torn"])

    def args(self, **overrides):
        values = {"guardian_snapshot": self.snap,
                  "guardian_subject": "lane:lane-1",
                  "guardian_state": self.state,
                  "guardian_policy": None, "skip_guardian": False,
                  "dry_run": False}
        values.update(overrides)
        return SimpleNamespace(**values)

    def test_gate_blocks_corrupt_state(self):
        record, blocked = xs.apply_guardian_gate(self.args())
        self.assertTrue(blocked)
        self.assertEqual(record["decision"], "error")
        self.assertEqual(record["error_class"], "guardian_state_corrupt")
        with open(self.state, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), CORRUPT["torn"])

    def test_gate_dry_run_blocks_corrupt_state(self):
        record, blocked = xs.apply_guardian_gate(self.args(dry_run=True))
        self.assertTrue(blocked)
        self.assertEqual(record["error_class"], "guardian_state_corrupt")


class FsyncDurabilityTest(unittest.TestCase):
    def test_atomic_writers_fsync_file_and_directory(self):
        writers = [("admission", ga._atomic_write_json),
                   ("observe", go._atomic_write_json),
                   ("inventory", gi._atomic_write_json),
                   ("host_sample", ghs._atomic_write_json),
                   ("cycle", gc.atomic_write_json)]
        with tempfile.TemporaryDirectory() as tmp:
            for label, write in writers:
                path = os.path.join(tmp, label + ".json")
                with mock.patch("os.fsync") as fsync:
                    write(path, {"a": 1})
                # file fsync + directory fsync (directory fsync is
                # best-effort where the platform cannot open dirs)
                minimum = 1 if os.name == "nt" else 2
                self.assertGreaterEqual(fsync.call_count, minimum, label)
                with open(path, encoding="utf-8") as handle:
                    self.assertEqual(json.load(handle), {"a": 1}, label)


if __name__ == "__main__":
    unittest.main()
