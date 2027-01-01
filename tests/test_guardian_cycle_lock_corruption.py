"""M95 tests: semantically corrupt cycle lock fail-loud (#583/#584).

Pre-M95 a parseable dict lock was semantically trusted: duplicate
pid/token keys resolved last-wins, an invalid pid (string/float/
bool/0/missing) read as a dead holder so a fresh lock was stolen
immediately, huge pid/stamp crashed the contender with
OverflowError, a token-less lock blocked for the 25h stale bound,
and renew preserved a corrupted dead pid. Now every lock reader
parses strict JSON, pid/token/stamps are validated, and a corrupt
dict follows the M79 corrupt path: fresh mtime refused untouched,
aged past LOCK_CORRUPT_GRACE_S reclaimable.
"""

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "guardian_cycle", ROOT / "bin" / "guardian_cycle.py")
gc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gc)

NOW = 1_730_000_000.0
DEAD = 424242


class LockCorruptionBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "state")
        os.makedirs(self.state)
        self.lock = os.path.join(self.state, "cycle.lock")

    def write_raw(self, content, mtime=NOW):
        with open(self.lock, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.utime(self.lock, (mtime, mtime))

    def write_lock(self, mtime=NOW, **overrides):
        payload = {"pid": os.getpid(), "started_at": NOW,
                   "heartbeat_at": NOW, "token": "holder"}
        payload.update(overrides)
        self.write_raw(json.dumps(payload), mtime)

    def bytes_now(self):
        return Path(self.lock).read_bytes()

    def assert_fresh_refused_aged_reclaimed(self, raw):
        self.write_raw(raw, NOW)
        before = self.bytes_now()
        with self.assertRaises(gc.LockHeldError):
            gc.acquire_lock(self.lock, now=NOW + 1)
        self.assertEqual(self.bytes_now(), before)
        aged = NOW - gc.LOCK_CORRUPT_GRACE_S - 1
        os.utime(self.lock, (aged, aged))
        token = gc.acquire_lock(self.lock, now=NOW)
        gc.release_lock(self.lock, token)
        self.assertFalse(os.path.exists(self.lock))


class ContenderCorruptionTests(LockCorruptionBase):
    def test_duplicate_pid_key_not_last_wins(self):
        self.assert_fresh_refused_aged_reclaimed(
            '{"pid": %d, "pid": %d, "started_at": %f,'
            ' "heartbeat_at": %f, "token": "holder"}'
            % (os.getpid(), DEAD, NOW, NOW))

    def test_duplicate_token_key(self):
        self.assert_fresh_refused_aged_reclaimed(
            '{"pid": %d, "started_at": %f, "heartbeat_at": %f,'
            ' "token": "holder", "token": "attacker"}'
            % (os.getpid(), NOW, NOW))

    def test_invalid_pid_never_read_as_dead_holder(self):
        for bad in (str(os.getpid()), float(os.getpid()), True, 0,
                    -1, None, [os.getpid()], 10 ** 30,
                    gc.LOCK_PID_MAX + 1):
            with self.subTest(pid=repr(bad)):
                self.write_lock(pid=bad)
                self.assert_fresh_refused_aged_reclaimed(
                    self.bytes_now().decode("utf-8"))

    def test_missing_pid(self):
        self.assert_fresh_refused_aged_reclaimed(json.dumps(
            {"started_at": NOW, "heartbeat_at": NOW,
             "token": "holder"}))

    def test_invalid_token_not_immortal(self):
        for bad in ("", None, 7, "x" * (gc.LOCK_TOKEN_MAX_LEN + 1)):
            with self.subTest(token=repr(bad)[:30]):
                self.write_lock(token=bad)
                self.assert_fresh_refused_aged_reclaimed(
                    self.bytes_now().decode("utf-8"))
        self.assert_fresh_refused_aged_reclaimed(json.dumps(
            {"pid": os.getpid(), "started_at": NOW,
             "heartbeat_at": NOW}))

    def test_invalid_stamps(self):
        cases = [
            {"started_at": "soon"},
            {"started_at": None},
            {"started_at": True},
            {"started_at": -5, "heartbeat_at": -5},
            {"started_at": NOW, "heartbeat_at": "soon"},
            {"started_at": NOW, "heartbeat_at": None},
            {"started_at": NOW + 10 * gc.LOCK_STALE_AFTER_S,
             "heartbeat_at": NOW - gc.LOCK_STALE_AFTER_S - 1},
            {"started_at": gc.LOCK_STAMP_MAX + 1,
             "heartbeat_at": gc.LOCK_STAMP_MAX + 1},
        ]
        for overrides in cases:
            with self.subTest(overrides=overrides):
                self.write_lock(**overrides)
                self.assert_fresh_refused_aged_reclaimed(
                    self.bytes_now().decode("utf-8"))

    def test_missing_started_at(self):
        self.assert_fresh_refused_aged_reclaimed(json.dumps(
            {"pid": os.getpid(), "heartbeat_at": NOW,
             "token": "holder"}))
        self.assert_fresh_refused_aged_reclaimed(json.dumps(
            {"pid": os.getpid(), "token": "holder"}))

    def test_nonfinite_stamp_tokens(self):
        for token in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(token=token):
                self.assert_fresh_refused_aged_reclaimed(
                    '{"pid": %d, "started_at": %f,'
                    ' "heartbeat_at": %s, "token": "holder"}'
                    % (os.getpid(), NOW, token))

    def test_huge_stamp_no_traceback(self):
        self.assert_fresh_refused_aged_reclaimed(
            '{"pid": %d, "started_at": 1%s, "heartbeat_at": %f,'
            ' "token": "holder"}' % (os.getpid(), "0" * 400, NOW))

    def test_huge_pid_no_traceback(self):
        self.write_lock(pid=10 ** 30)
        before = self.bytes_now()
        with self.assertRaises(gc.LockHeldError):
            gc.acquire_lock(self.lock, now=NOW + 1)
        self.assertEqual(self.bytes_now(), before)
        self.assertFalse(gc._pid_alive(10 ** 30))


class HolderSideTests(LockCorruptionBase):
    def test_release_duplicate_token_deletes_nothing(self):
        raw = ('{"pid": %d, "started_at": %f, "heartbeat_at": %f,'
               ' "token": "real-holder", "token": "attacker"}'
               % (os.getpid(), NOW, NOW))
        self.write_raw(raw)
        gc.release_lock(self.lock, "attacker")
        self.assertEqual(self.bytes_now(), raw.encode("utf-8"))
        gc.release_lock(self.lock, "real-holder")
        self.assertEqual(self.bytes_now(), raw.encode("utf-8"))

    def test_release_empty_token_deletes_nothing(self):
        self.write_lock(token="")
        before = self.bytes_now()
        gc.release_lock(self.lock, "")
        self.assertEqual(self.bytes_now(), before)

    def test_release_own_corrupt_lock_still_cleans_up(self):
        # Token identity is exact and unique; other fields corrupt
        # does not block the holder releasing its own lock.
        self.write_lock(pid="garbage")
        gc.release_lock(self.lock, "holder")
        self.assertFalse(os.path.exists(self.lock))

    def test_renew_corrupt_lock_fails_closed_untouched(self):
        for overrides in ({"pid": DEAD}, {"pid": "garbage"},
                          {"started_at": "soon"},
                          {"heartbeat_at": "soon"},
                          {"token": ""}):
            with self.subTest(overrides=overrides):
                self.write_lock(**overrides)
                before = self.bytes_now()
                with self.assertRaises(gc.LockHeldError):
                    gc.renew_lock(self.lock, "holder", now=NOW + 60)
                self.assertEqual(self.bytes_now(), before)

    def test_renew_duplicate_token_fails_closed_untouched(self):
        raw = ('{"pid": %d, "started_at": %f, "heartbeat_at": %f,'
               ' "token": "real-holder", "token": "attacker"}'
               % (os.getpid(), NOW, NOW))
        self.write_raw(raw)
        with self.assertRaises(gc.LockHeldError):
            gc.renew_lock(self.lock, "attacker", now=NOW + 60)
        self.assertEqual(self.bytes_now(), raw.encode("utf-8"))


class PreservedBehaviourTests(LockCorruptionBase):
    def test_valid_live_fresh_refused_untouched(self):
        self.write_lock()
        before = self.bytes_now()
        with self.assertRaises(gc.LockHeldError):
            gc.acquire_lock(self.lock, now=NOW + 60)
        self.assertEqual(self.bytes_now(), before)

    def test_valid_dead_pid_reclaimed_immediately(self):
        self.write_lock(pid=DEAD)
        token = gc.acquire_lock(
            self.lock, now=NOW, pid_alive=lambda pid: False)
        gc.release_lock(self.lock, token)

    def test_stale_stamps_reclaimed_even_if_pid_alive(self):
        self.write_lock(
            started_at=NOW - gc.LOCK_STALE_AFTER_S - 3600,
            heartbeat_at=NOW - gc.LOCK_STALE_AFTER_S - 1)
        token = gc.acquire_lock(self.lock, now=NOW)
        gc.release_lock(self.lock, token)

    def test_pre_m78_no_heartbeat(self):
        self.write_raw(json.dumps(
            {"pid": os.getpid(), "started_at": NOW,
             "token": "holder"}))
        with self.assertRaises(gc.LockHeldError):
            gc.acquire_lock(self.lock, now=NOW + 60)
        self.write_raw(json.dumps(
            {"pid": os.getpid(),
             "started_at": NOW - gc.LOCK_STALE_AFTER_S - 1,
             "token": "holder"}))
        token = gc.acquire_lock(self.lock, now=NOW)
        gc.release_lock(self.lock, token)

    def test_extra_keys_allowed_and_preserved_by_renew(self):
        self.write_lock(future_field={"nested": [1, 2]})
        with self.assertRaises(gc.LockHeldError):
            gc.acquire_lock(self.lock, now=NOW + 60)
        gc.renew_lock(self.lock, "holder", now=NOW + 60)
        data = json.loads(self.bytes_now().decode("utf-8"))
        self.assertEqual(data["future_field"], {"nested": [1, 2]})
        self.assertEqual(data["heartbeat_at"], NOW + 60)
        gc.release_lock(self.lock, "holder")

    def test_renew_pre_m78_clock_step_back_keeps_valid_shape(self):
        self.write_raw(json.dumps(
            {"pid": os.getpid(), "started_at": NOW,
             "token": "holder"}))
        gc.renew_lock(self.lock, "holder", now=NOW - 3600)
        data = json.loads(self.bytes_now().decode("utf-8"))
        self.assertEqual(data["heartbeat_at"], NOW)
        gc.release_lock(self.lock, "holder")


if __name__ == "__main__":
    unittest.main()
