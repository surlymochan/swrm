"""Guardian stage-1 observe-only aggregation coverage (M42, #317)."""
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "guardian_observe", ROOT / "bin" / "guardian_observe.py")
guardian = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guardian)

NOW = 1_730_000_000.0


def subject(snapshot, kind, subject_id):
    for entry in snapshot["subjects"]:
        if entry["kind"] == kind and entry["id"] == subject_id:
            return entry
    raise AssertionError("subject %s:%s missing" % (kind, subject_id))


class GuardianObserveTests(unittest.TestCase):
    def test_resource_degradation_and_critical(self):
        snap = guardian.evaluate([
            {"kind": "resource", "id": "h1", "ts": NOW - 5, "mem_pct": 90},
            {"kind": "resource", "id": "h2", "ts": NOW - 5, "disk_pct": 99},
            {"kind": "resource", "id": "h3", "ts": NOW - 5, "cpu_pct": 40},
            {"kind": "resource", "id": "h4", "ts": NOW - 5},
        ], now=NOW)
        self.assertEqual(subject(snap, "resource", "h1")["state"], "degraded")
        self.assertEqual(subject(snap, "resource", "h2")["state"], "down")
        self.assertEqual(subject(snap, "resource", "h3")["state"], "ok")
        self.assertEqual(subject(snap, "resource", "h4")["state"], "unknown")
        self.assertEqual(snap["overall"], "down")

    def test_unreachable_host_and_crashed_lane(self):
        snap = guardian.evaluate([
            {"kind": "reachability", "id": "h1", "ts": NOW, "reachable": False},
            {"kind": "lane", "id": "lane-1", "ts": NOW, "status": "crashed"},
            {"kind": "lane", "id": "lane-2", "ts": NOW, "status": "running"},
        ], now=NOW)
        self.assertEqual(subject(snap, "reachability", "h1")["state"], "down")
        self.assertEqual(subject(snap, "lane", "lane-1")["state"], "down")
        self.assertEqual(subject(snap, "lane", "lane-2")["state"], "ok")

    def test_provider_429_exhausted_and_unknown_quota(self):
        snap = guardian.evaluate([
            {"kind": "provider", "id": "p1", "ts": NOW, "http_status": 429,
             "quota_remaining": 50},
            {"kind": "provider", "id": "p2", "ts": NOW, "quota_remaining": 0},
            {"kind": "provider", "id": "p3", "ts": NOW,
             "quota_supported": False},
            {"kind": "provider", "id": "p4", "ts": NOW},
            {"kind": "provider", "id": "p5", "ts": NOW, "quota_remaining": 10},
        ], now=NOW)
        self.assertEqual(subject(snap, "provider", "p1")["state"], "degraded")
        self.assertEqual(subject(snap, "provider", "p2")["state"], "down")
        # Unsupported / unreported quota must never read as available.
        self.assertEqual(subject(snap, "provider", "p3")["state"], "unknown")
        self.assertEqual(subject(snap, "provider", "p4")["state"], "unknown")
        self.assertEqual(subject(snap, "provider", "p5")["state"], "ok")

    def test_stale_observation_preserves_underlying_state(self):
        snap = guardian.evaluate([
            {"kind": "provider", "id": "p1", "ts": NOW - 3600,
             "quota_remaining": 500},
        ], now=NOW)
        entry = subject(snap, "provider", "p1")
        self.assertEqual(entry["state"], "stale")
        self.assertEqual(entry["underlying_state"], "ok")
        self.assertEqual(entry["confidence"], "low")

    def test_missing_timestamp_is_unknown(self):
        snap = guardian.evaluate([
            {"kind": "lane", "id": "lane-1", "status": "running"},
        ], now=NOW)
        self.assertEqual(subject(snap, "lane", "lane-1")["state"], "unknown")

    def test_freshest_observation_wins(self):
        snap = guardian.evaluate([
            {"kind": "lane", "id": "lane-1", "ts": NOW - 60,
             "status": "crashed"},
            {"kind": "lane", "id": "lane-1", "ts": NOW - 5,
             "status": "running"},
        ], now=NOW)
        self.assertEqual(subject(snap, "lane", "lane-1")["state"], "ok")

    def test_manual_drain_persists_and_observation_never_clears(self):
        with tempfile.TemporaryDirectory() as tmp:
            drain_path = os.path.join(tmp, "drains.json")
            snap_path = os.path.join(tmp, "snapshot.json")
            guardian.set_drain(drain_path, "lane:lane-1")
            snap = guardian.observe_and_persist(
                [{"kind": "lane", "id": "lane-1", "ts": NOW,
                  "status": "running"}],
                snap_path, drain_path=drain_path, now=NOW)
            entry = subject(snap, "lane", "lane-1")
            self.assertEqual(entry["state"], "drained")
            self.assertEqual(entry["underlying_state"], "ok")
            # Observing again (simulated restart) keeps the drain.
            snap = guardian.observe_and_persist(
                [{"kind": "lane", "id": "lane-1", "ts": NOW,
                  "status": "running"}],
                snap_path, drain_path=drain_path, now=NOW)
            self.assertEqual(subject(snap, "lane", "lane-1")["state"],
                             "drained")
            self.assertEqual(guardian.load_drains(drain_path), ["lane:lane-1"])
            # Only the explicit manual clear removes it.
            guardian.set_drain(drain_path, "lane:lane-1", clear=True)
            self.assertEqual(guardian.load_drains(drain_path), [])

    def test_snapshot_restart_readable_and_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            snap_path = os.path.join(tmp, "snapshot.json")
            guardian.observe_and_persist(
                [{"kind": "reachability", "id": "h1", "ts": NOW,
                  "reachable": False}],
                snap_path, now=NOW)
            loaded = guardian.load_snapshot(snap_path)
            self.assertEqual(loaded["overall"], "down")
            # Recovery: a fresh reachable observation flips the subject.
            snap = guardian.observe_and_persist(
                [{"kind": "reachability", "id": "h1", "ts": NOW + 60,
                  "reachable": True}],
                snap_path, now=NOW + 60)
            self.assertEqual(snap["overall"], "ok")
            with open(snap_path, encoding="utf-8") as handle:
                self.assertEqual(json.load(handle)["overall"], "ok")

    def test_bounded_input_and_skipped_entries(self):
        observations = [{"kind": "lane", "id": "lane-%d" % i, "ts": NOW,
                         "status": "running"}
                        for i in range(guardian.MAX_OBSERVATIONS + 50)]
        observations.append("not-a-dict")
        observations.append({"kind": "bogus", "id": "x", "ts": NOW})
        snap = guardian.evaluate(observations, now=NOW)
        self.assertTrue(snap["truncated"])
        self.assertLessEqual(len(snap["subjects"]),
                             guardian.MAX_OBSERVATIONS)

    def test_iso_timestamp_and_clock_skew(self):
        snap = guardian.evaluate([
            {"kind": "lane", "id": "lane-1", "ts": "2024-10-27T03:33:20Z",
             "status": "running"},
            {"kind": "lane", "id": "lane-2", "ts": NOW + 600,
             "status": "running"},
        ], now=NOW)
        self.assertEqual(subject(snap, "lane", "lane-1")["state"], "ok")
        skewed = subject(snap, "lane", "lane-2")
        self.assertEqual(skewed["confidence"], "low")
        self.assertTrue(any("clock skew" in r for r in skewed["reasons"]))


if __name__ == "__main__":
    unittest.main()
