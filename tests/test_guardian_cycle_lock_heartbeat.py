"""M78 tests: cycle lock heartbeat renewal (#497/#498, stage 37).

Pre-M78 reclaim judged staleness by started_at age alone, so a
live supervised run longer than LOCK_STALE_AFTER_S (25h; waits
plus cycle time can exceed it within the clamps) was reclaimed by
a contender and two supervisors wrote one state dir. The holder
now renews heartbeat_at at cycle boundaries and during supervised
waits; freshness is the newest stamp.
"""

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "guardian_cycle", ROOT / "bin" / "guardian_cycle.py")
gc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gc)

NOW = 1_730_000_000.0
POLICY = {"bad_threshold": 1, "good_threshold": 1,
          "cooldown_seconds": 0}


def fake_sample(subject_id="local-host", disk_path=None, cpu_window=0,
                now=None):
    return {"kind": "resource", "id": subject_id, "ts": now,
            "mem_pct": 40.0, "disk_pct": 50.0,
            "sources": {"mem_pct": "fixture"}, "unavailable": {}}


class HeartbeatBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "state")
        os.makedirs(self.state)
        self.lock = os.path.join(self.state, "cycle.lock")

    def write_lock(self, payload):
        with open(self.lock, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)

    def read_lock(self):
        with open(self.lock, encoding="utf-8") as fh:
            return json.load(fh)


class FreshnessTests(HeartbeatBase):
    def test_acquire_stamps_heartbeat(self):
        token = gc.acquire_lock(self.lock, now=NOW)
        data = self.read_lock()
        self.assertEqual(data["started_at"], NOW)
        self.assertEqual(data["heartbeat_at"], NOW)
        self.assertEqual(data["token"], token)
        gc.release_lock(self.lock, token)

    def test_old_start_fresh_heartbeat_never_reclaimed(self):
        # The M78 repro: started 26h ago, pid alive, heartbeat fresh.
        self.write_lock({
            "pid": os.getpid(),
            "started_at": NOW - gc.LOCK_STALE_AFTER_S - 3600,
            "heartbeat_at": NOW - 60,
            "token": "holder"})
        before = Path(self.lock).read_bytes()
        with self.assertRaises(gc.LockHeldError):
            gc.acquire_lock(self.lock, now=NOW)
        self.assertEqual(Path(self.lock).read_bytes(), before)

    def test_stale_heartbeat_reclaimed_even_if_pid_alive(self):
        # Hung holder / pid reuse protection is preserved.
        self.write_lock({
            "pid": os.getpid(),
            "started_at": NOW - gc.LOCK_STALE_AFTER_S - 3600,
            "heartbeat_at": NOW - gc.LOCK_STALE_AFTER_S - 1,
            "token": "holder"})
        token = gc.acquire_lock(self.lock, now=NOW)
        self.assertEqual(self.read_lock()["token"], token)
        gc.release_lock(self.lock, token)

    def test_dead_pid_reclaimed_despite_fresh_heartbeat(self):
        self.write_lock({
            "pid": 424242, "started_at": NOW, "heartbeat_at": NOW,
            "token": "holder"})
        token = gc.acquire_lock(self.lock, now=NOW,
                                pid_alive=lambda pid: False)
        self.assertEqual(self.read_lock()["token"], token)
        gc.release_lock(self.lock, token)

    def test_pre_m78_lock_without_heartbeat_unchanged(self):
        # Fresh pre-M78 lock refuses; aged pre-M78 lock reclaims.
        self.write_lock({"pid": os.getpid(), "started_at": NOW,
                         "token": "holder"})
        with self.assertRaises(gc.LockHeldError):
            gc.acquire_lock(self.lock, now=NOW + 60)
        self.write_lock({
            "pid": os.getpid(),
            "started_at": NOW - gc.LOCK_STALE_AFTER_S - 1,
            "token": "holder"})
        token = gc.acquire_lock(self.lock, now=NOW)
        gc.release_lock(self.lock, token)

    def test_malformed_heartbeat_is_corrupt_not_ignored(self):
        # M95 (#584) supersedes the old ignore-and-reclaim rule: a
        # malformed heartbeat is semantic corruption, so a fresh
        # file is refused untouched (a renewing holder writing a
        # garbage heartbeat keeps its lock while its mtime stays
        # fresh) and only an mtime aged past the corrupt grace
        # reclaims. NaN serialises as the bare NaN token, which
        # the strict parser also rejects.
        for bad in ("soon", None, True, float("nan")):
            self.write_lock({
                "pid": os.getpid(),
                "started_at": NOW - gc.LOCK_STALE_AFTER_S - 1,
                "heartbeat_at": bad,
                "token": "holder"})
            os.utime(self.lock, (NOW, NOW))
            before = Path(self.lock).read_bytes()
            with self.assertRaises(gc.LockHeldError):
                gc.acquire_lock(self.lock, now=NOW + 1)
            self.assertEqual(Path(self.lock).read_bytes(), before)
            aged = NOW - gc.LOCK_CORRUPT_GRACE_S - 1
            os.utime(self.lock, (aged, aged))
            token = gc.acquire_lock(self.lock, now=NOW)
            gc.release_lock(self.lock, token)


class RenewTests(HeartbeatBase):
    def test_renew_preserves_identity_and_freshens(self):
        token = gc.acquire_lock(
            self.lock, now=NOW - gc.LOCK_STALE_AFTER_S - 3600)
        gc.renew_lock(self.lock, token, now=NOW)
        data = self.read_lock()
        self.assertEqual(data["token"], token)
        self.assertEqual(data["pid"], os.getpid())
        self.assertEqual(
            data["started_at"], NOW - gc.LOCK_STALE_AFTER_S - 3600)
        self.assertEqual(data["heartbeat_at"], NOW)
        # And a contender now refuses despite the aged start.
        with self.assertRaises(gc.LockHeldError):
            gc.acquire_lock(self.lock, now=NOW + 60)
        gc.release_lock(self.lock, token)

    def test_renew_token_mismatch_fails_closed(self):
        token = gc.acquire_lock(self.lock, now=NOW)
        self.write_lock({"pid": os.getpid(), "started_at": NOW,
                         "heartbeat_at": NOW, "token": "new-holder"})
        with self.assertRaises(gc.LockHeldError):
            gc.renew_lock(self.lock, token, now=NOW + 60)
        self.assertEqual(self.read_lock()["token"], "new-holder")

    def test_renew_missing_lock_fails_closed(self):
        token = gc.acquire_lock(self.lock, now=NOW)
        os.unlink(self.lock)
        with self.assertRaises(gc.LockHeldError):
            gc.renew_lock(self.lock, token, now=NOW + 60)


class LoopRenewalTests(HeartbeatBase):
    def test_supervised_boundaries_renew_heartbeat(self):
        seen = []
        orig = gc.renew_lock

        def spy(lock_path, token, now=None):
            seen.append(lock_path)
            return orig(lock_path, token, now=now)

        with mock.patch.object(gc, "renew_lock", spy):
            summary = gc.run_supervised(
                self.state, interval=0, max_cycles=3,
                sample_fn=fake_sample, now=NOW, policy=POLICY,
                sleep_fn=lambda seconds: None)
        self.assertEqual(summary["cycles_run"], 3)
        self.assertGreaterEqual(len(seen), 3)
        self.assertFalse(os.path.exists(self.lock))

    def test_run_cycles_boundaries_renew_heartbeat(self):
        seen = []
        orig = gc.renew_lock

        def spy(lock_path, token, now=None):
            seen.append(lock_path)
            return orig(lock_path, token, now=now)

        with mock.patch.object(gc, "renew_lock", spy):
            reports = gc.run_cycles(
                self.state, interval=0, max_cycles=2,
                sample_fn=fake_sample, now=NOW, policy=POLICY,
                sleep_fn=lambda seconds: None)
        self.assertEqual(len(reports), 2)
        self.assertGreaterEqual(len(seen), 2)

    def test_supervised_wait_renews_during_long_wait(self):
        # Real wait() path (no sleep_fn) under a fake monotonic
        # clock: a 0.65s interval with the heartbeat interval
        # patched to 0.1s renews in-wait at t=0.2/0.4/0.6 (the
        # 0.2s poll granularity), beyond the two boundary
        # renewals. Fake clock keeps this deterministic on slow
        # CI runners (macos sleep overshoot flaked a real-clock
        # version).
        seen = []
        orig = gc.renew_lock

        def spy(lock_path, token, now=None):
            seen.append(1)
            return orig(lock_path, token, now=now)

        class FakeTime:
            def __init__(self):
                self.t = 0.0

            def monotonic(self):
                return self.t

            def sleep(self, seconds):
                self.t += seconds

        with mock.patch.object(gc, "renew_lock", spy), \
                mock.patch.object(gc, "LOCK_HEARTBEAT_INTERVAL_S",
                                  0.1), \
                mock.patch.object(gc, "time", FakeTime()):
            summary = gc.run_supervised(
                self.state, interval=0.65, max_cycles=2,
                sample_fn=fake_sample, now=NOW, policy=POLICY)
        self.assertEqual(summary["cycles_run"], 2)
        self.assertEqual(len(seen), 5)


if __name__ == "__main__":
    unittest.main()
