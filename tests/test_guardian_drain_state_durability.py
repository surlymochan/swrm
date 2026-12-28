"""M83 slice 1 tests: corrupt manual-drain state fails closed (#523).

Pre-M83, load_drains silently dropped malformed entries/shapes, so
a wrong-shape drains.json cleared every operator drain, the subject
reported ok, and set_drain overwrote the evidence. Now: missing
file bootstraps, corrupt file raises DrainStateError byte-identically
preserved, the observe/drain CLI exits 2 writing no snapshot, the
guardian cycle fails closed in its observe stage, and the
fingerprint registry atomic write fsyncs file + directory.
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "bin"))

import guardian_cycle as gc  # noqa: E402
import guardian_fingerprint as gf  # noqa: E402
import guardian_observe as go  # noqa: E402

NOW = 1_730_000_000.0
OBS = [{"kind": "lane", "id": "lane-1", "ts": NOW, "status": "running"}]

CORRUPT = {
    "torn": b'{"drains": ["lane:lane-1"',
    "empty": b"",
    "garbage": b"not json at all",
    "non-utf8": b'{"drains": ["lane:\xff"]}',
    "drains-as-string": b'{"drains": "lane:lane-1"}',
    "dict-without-drains": b'{"drain": ["lane:lane-1"]}',
    "drains-not-list": b'{"drains": {"lane:lane-1": true}}',
    "top-level-string": b'"lane:lane-1"',
    "top-level-number": b"42",
    "top-level-null": b"null",
    "entry-no-colon": b'{"drains": ["lane-lane-1"]}',
    "entry-non-string": b'{"drains": [42]}',
    "entry-unknown-kind": b'{"drains": ["bogus:lane-1"]}',
    "entry-empty-id": b'{"drains": ["lane:"]}',
    "entry-colon-in-id": b'{"drains": ["lane:a:b"]}',
    "entry-whitespace-id": b'{"drains": ["lane:lane 1"]}',
    "entry-overlong-id":
        json.dumps({"drains": ["lane:" + "x" * 129]}).encode(),
    "one-good-one-bad": b'{"drains": ["lane:lane-1", "bogus:x"]}',
}


class CorruptDrainStateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.drains = os.path.join(self.tmp.name, "drains.json")
        self.snap = os.path.join(self.tmp.name, "snapshot.json")

    def write_drains(self, payload):
        with open(self.drains, "wb") as handle:
            handle.write(payload)

    def read_drains(self):
        with open(self.drains, "rb") as handle:
            return handle.read()

    def test_missing_file_bootstraps(self):
        self.assertEqual(go.load_drains(self.drains), [])
        self.assertEqual(go.load_drains(None), [])
        go.set_drain(self.drains, "lane:lane-1")
        self.assertEqual(go.load_drains(self.drains), ["lane:lane-1"])

    def test_valid_shapes_still_load(self):
        self.write_drains(b'{"drains": ["lane:lane-1", "resource:h1"]}')
        self.assertEqual(go.load_drains(self.drains),
                         ["lane:lane-1", "resource:h1"])
        self.write_drains(b'["lane:lane-1"]')  # bare-list legacy shape
        self.assertEqual(go.load_drains(self.drains), ["lane:lane-1"])
        self.write_drains(b'{"drains": []}')
        self.assertEqual(go.load_drains(self.drains), [])

    def test_corrupt_variants_raise_and_preserve_bytes(self):
        for label, payload in CORRUPT.items():
            self.write_drains(payload)
            with self.assertRaises(go.DrainStateError, msg=label):
                go.load_drains(self.drains)
            self.assertEqual(self.read_drains(), payload, label)
            # Observe must fail closed too, writing no snapshot.
            with self.assertRaises(go.DrainStateError, msg=label):
                go.observe_and_persist(OBS, self.snap,
                                       drain_path=self.drains, now=NOW)
            self.assertFalse(os.path.exists(self.snap), label)
            self.assertEqual(self.read_drains(), payload, label)

    def test_set_drain_refuses_to_overwrite_corrupt_file(self):
        for label, payload in CORRUPT.items():
            self.write_drains(payload)
            with self.assertRaises(go.DrainStateError, msg=label):
                go.set_drain(self.drains, "lane:lane-2")
            with self.assertRaises(go.DrainStateError, msg=label):
                go.set_drain(self.drains, "lane:lane-1", clear=True)
            self.assertEqual(self.read_drains(), payload, label)

    def test_set_drain_rejects_invalid_subject(self):
        for bad in ("lane-lane-1", "bogus:lane-1", "lane:", ":lane-1",
                    "lane:" + "x" * 129, 42, None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                go.set_drain(self.drains, bad)
        self.assertFalse(os.path.exists(self.drains))

    def test_explicit_removal_recovers_visibly(self):
        self.write_drains(CORRUPT["drains-as-string"])
        with self.assertRaises(go.DrainStateError):
            go.load_drains(self.drains)
        os.unlink(self.drains)  # explicit operator recovery
        go.set_drain(self.drains, "lane:lane-1")
        snap = go.observe_and_persist(OBS, self.snap,
                                      drain_path=self.drains, now=NOW)
        self.assertEqual(snap["subjects"][0]["state"], "drained")
        self.assertEqual(snap["drains"], ["lane:lane-1"])

    def test_cli_observe_corrupt_drains_exits_2_no_snapshot(self):
        inp = os.path.join(self.tmp.name, "in.json")
        with open(inp, "w", encoding="utf-8") as handle:
            json.dump(OBS, handle)
        for label, payload in CORRUPT.items():
            self.write_drains(payload)
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = go.main(["observe", "--input", inp,
                                "--snapshot", self.snap,
                                "--drains", self.drains,
                                "--now", str(NOW)])
            self.assertEqual(code, 2, label)
            self.assertIn("manual-drain", stderr.getvalue(), label)
            self.assertFalse(os.path.exists(self.snap), label)
            self.assertEqual(self.read_drains(), payload, label)

    def test_cli_drain_corrupt_exits_2_and_valid_still_works(self):
        self.write_drains(CORRUPT["torn"])
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = go.main(["drain", "--drains", self.drains,
                            "--subject", "lane:lane-1"])
        self.assertEqual(code, 2)
        self.assertEqual(self.read_drains(), CORRUPT["torn"])
        os.unlink(self.drains)
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = go.main(["drain", "--drains", self.drains,
                            "--subject", "lane:lane-1"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout.getvalue())["drains"],
                         ["lane:lane-1"])


class CycleFailClosedTest(unittest.TestCase):
    def test_cycle_observe_stage_fails_closed_on_corrupt_drains(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = os.path.join(tmp, "state")
            os.makedirs(state)
            drains = os.path.join(state, "drains.json")
            payload = CORRUPT["drains-as-string"]
            with open(drains, "wb") as handle:
                handle.write(payload)

            def fake_sample(subject_id="local-host", disk_path=None,
                            cpu_window=0, now=None):
                return {"kind": "resource", "id": subject_id, "ts": now,
                        "mem_pct": 40.0, "disk_pct": 50.0,
                        "sources": {}, "unavailable": {}}

            report = gc.run_cycle(
                state, subjects=["resource:host-a"], host_id="host-a",
                sample_fn=fake_sample, now=NOW,
                policy={"bad_threshold": 1, "good_threshold": 1,
                        "cooldown_seconds": 0})
            self.assertEqual(report["status"], "failed")
            self.assertEqual(report["failed_stage"], "observe")
            self.assertIn("DrainStateError", report["error"])
            self.assertEqual(report["decisions"], [])
            with open(drains, "rb") as handle:
                self.assertEqual(handle.read(), payload)
            self.assertFalse(os.path.exists(
                os.path.join(state, "snapshot.json")))


class FingerprintDurabilityTest(unittest.TestCase):
    def test_atomic_write_fsyncs_file_and_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "registry.json")
            real_fsync = os.fsync
            calls = []

            def counting_fsync(fd):
                calls.append(fd)
                return real_fsync(fd)

            with mock.patch.object(gf.os, "fsync", counting_fsync):
                gf.atomic_write_json(path, {"entries": {}})
            # Temp-file fsync + directory fsync after replace
            # (directory fsync is best-effort where the platform
            # cannot open dirs, e.g. Windows -- M82 precedent).
            minimum = 1 if os.name == "nt" else 2
            self.assertGreaterEqual(len(calls), minimum)
            with open(path, encoding="utf-8") as handle:
                self.assertEqual(json.load(handle), {"entries": {}})


if __name__ == "__main__":
    unittest.main()
