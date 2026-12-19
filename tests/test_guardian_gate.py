"""M44 slice 1 tests: guardian admission gate in openswarm run (#327)."""

import json
import os
import tempfile
import time
import unittest
from types import SimpleNamespace

import _load

xs = _load.load()


def snapshot(state, generated_at=None, subject="lane:lane-1", drains=None):
    kind, _, subject_id = subject.partition(":")
    if generated_at is None:
        generated_at = time.time()
    return {
        "schema": "guardian-observe/1",
        "generated_at": generated_at,
        "overall": state,
        "subjects": [{
            "kind": kind, "id": subject_id, "state": state,
            "underlying_state": state, "confidence": "high",
            "age_seconds": 0, "observed_at": generated_at,
            "reasons": ["fixture %s" % state],
        }],
        "drains": drains or [],
    }


class GuardianGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_path = os.path.join(self.tmp.name, "state.json")

    def write(self, name, payload):
        path = os.path.join(self.tmp.name, name)
        with open(path, "w", encoding="utf-8") as handle:
            if isinstance(payload, str):
                handle.write(payload)
            else:
                json.dump(payload, handle)
        return path

    def args(self, **overrides):
        values = {"guardian_snapshot": None, "guardian_subject": None,
                  "guardian_state": self.state_path,
                  "guardian_policy": None, "skip_guardian": False,
                  "dry_run": False}
        values.update(overrides)
        return SimpleNamespace(**values)

    def gate(self, snap, **overrides):
        path = self.write("snapshot.json", snap)
        return xs.apply_guardian_gate(self.args(
            guardian_snapshot=path, guardian_subject="lane:lane-1",
            **overrides))

    def test_no_flags_no_gate_no_record(self):
        record, blocked = xs.apply_guardian_gate(self.args())
        self.assertIsNone(record)
        self.assertFalse(blocked)
        self.assertFalse(os.path.exists(self.state_path))

    def test_ok_allows_and_persists_state(self):
        record, blocked = self.gate(snapshot("ok"))
        self.assertFalse(blocked)
        self.assertEqual(record["decision"], "allow")
        self.assertEqual(record["action"], "allowed")
        self.assertTrue(os.path.exists(self.state_path))

    def test_down_blocks_immediately(self):
        record, blocked = self.gate(snapshot("down"))
        self.assertTrue(blocked)
        self.assertEqual(record["decision"], "pause_new")
        self.assertEqual(record["action"], "blocked")
        self.assertIn("pause_new", xs.guardian_gate_error(record))

    def test_drained_blocks_and_drain_not_cleared(self):
        record, blocked = self.gate(
            snapshot("drained", drains=["lane:lane-1"]))
        self.assertTrue(blocked)
        self.assertEqual(record["snapshot_state"], "drained")
        with open(self.state_path, encoding="utf-8") as handle:
            self.assertNotIn("drains", handle.read())

    def test_degraded_hysteresis_across_snapshots(self):
        base = time.time() - 120.0
        _record, blocked = self.gate(snapshot("degraded", base))
        self.assertFalse(blocked)  # below bad_threshold=2, holding allow
        record, blocked = self.gate(snapshot("degraded", base + 60.0))
        self.assertTrue(blocked)
        self.assertEqual(record["decision"], "pause_new")

    def test_missing_subject_in_snapshot_is_unknown_not_free(self):
        snap = snapshot("ok", subject="lane:other")
        record, blocked = self.gate(snap)
        self.assertEqual(record["snapshot_state"], "unknown")
        self.assertFalse(blocked)  # first soft snapshot: hysteresis holds
        snap["generated_at"] = snap["generated_at"] + 60.0
        record, blocked = self.gate(snap)
        self.assertTrue(blocked)

    def test_skip_bypasses_and_records(self):
        path = self.write("snapshot.json", snapshot("down"))
        record, blocked = xs.apply_guardian_gate(self.args(
            guardian_snapshot=path, guardian_subject="lane:lane-1",
            skip_guardian=True))
        self.assertFalse(blocked)
        self.assertEqual(record["decision"], "bypassed")
        self.assertFalse(os.path.exists(self.state_path))

    def test_snapshot_without_subject_fails_loud(self):
        path = self.write("snapshot.json", snapshot("ok"))
        record, blocked = xs.apply_guardian_gate(
            self.args(guardian_snapshot=path))
        self.assertTrue(blocked)
        self.assertEqual(record["error_class"], "guardian_usage_error")

    def test_unreadable_snapshot_fails_loud_never_unguarded(self):
        record, blocked = xs.apply_guardian_gate(self.args(
            guardian_snapshot=os.path.join(self.tmp.name, "missing.json"),
            guardian_subject="lane:lane-1"))
        self.assertTrue(blocked)
        self.assertEqual(record["error_class"],
                         "guardian_snapshot_unreadable")

    def test_malformed_snapshot_fails_loud(self):
        for payload in ("not json", {"no_subjects": True}, [1, 2]):
            record, blocked = self.gate(payload)
            self.assertTrue(blocked, payload)
            self.assertEqual(record["error_class"],
                             "guardian_snapshot_unreadable")

    def test_unreadable_policy_fails_loud(self):
        path = self.write("snapshot.json", snapshot("ok"))
        record, blocked = xs.apply_guardian_gate(self.args(
            guardian_snapshot=path, guardian_subject="lane:lane-1",
            guardian_policy=os.path.join(self.tmp.name, "missing.json")))
        self.assertTrue(blocked)
        self.assertEqual(record["error_class"],
                         "guardian_snapshot_unreadable")

    def test_dry_run_decides_without_persisting(self):
        record, blocked = self.gate(snapshot("down"), dry_run=True)
        self.assertTrue(blocked)
        self.assertTrue(record["dry_run"])
        self.assertFalse(os.path.exists(self.state_path))

    def test_same_snapshot_redecide_is_idempotent(self):
        # Detached dispatch: parent gates, child re-gates the same
        # snapshot; hysteresis/budget must not double-count.
        stamp = time.time() - 60.0
        first, _ = self.gate(snapshot("degraded", stamp))
        second, blocked = self.gate(snapshot("degraded", stamp))
        self.assertFalse(blocked)
        self.assertEqual(first["consecutive_bad"],
                         second["consecutive_bad"])

    # M52 slice 2 (#370): expired-snapshot fail-closed + custom
    # max_snapshot_age_seconds policy must take effect at the run entry.
    def policy_file(self, max_age):
        return self.write("policy-%s.json" % max_age,
                          {"max_snapshot_age_seconds": max_age})

    def test_expired_ok_snapshot_blocks_pause_new(self):
        record, blocked = self.gate(
            snapshot("ok", time.time() - 3600.0))
        self.assertTrue(blocked)
        self.assertEqual(record["decision"], "pause_new")
        self.assertEqual(record["snapshot_state"], "ok")
        self.assertEqual(record["snapshot_freshness"], "stale")
        self.assertGreater(record["snapshot_age_seconds"], 300)
        self.assertEqual(record["max_snapshot_age_seconds"], 300)

    def test_relaxed_policy_allows_same_expired_snapshot(self):
        record, blocked = self.gate(
            snapshot("ok", time.time() - 3600.0),
            guardian_policy=self.policy_file(7200))
        self.assertFalse(blocked)
        self.assertEqual(record["decision"], "allow")
        self.assertEqual(record["snapshot_freshness"], "fresh")
        self.assertEqual(record["max_snapshot_age_seconds"], 7200)

    def test_tightened_policy_blocks_fresh_snapshot(self):
        record, blocked = self.gate(
            snapshot("ok", time.time() - 60.0),
            guardian_policy=self.policy_file(30))
        self.assertTrue(blocked)
        self.assertEqual(record["decision"], "pause_new")
        self.assertEqual(record["snapshot_freshness"], "stale")
        self.assertEqual(record["max_snapshot_age_seconds"], 30)


if __name__ == "__main__":
    unittest.main()
