"""M79 tests: cycle lock atomic publish + corrupt reclaim (#502/#503).

Pre-M79 acquire created the lock file then wrote the payload, so a
holder dying (or failing its write, e.g. ENOSPC) inside that window
left an empty/partial lock that blocked every restart for the 25h
stale bound. Acquire now publishes atomically (temp + hardlink),
unparsable leftovers reclaim after a short mtime grace, a dict lock
with no finite stamps is mtime-bounded instead of immortal, and
heartbeat renewal is monotonic against wall-clock step-back.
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


class PublishBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "state")
        os.makedirs(self.state)
        self.lock = os.path.join(self.state, "cycle.lock")

    def write_raw(self, content, mtime):
        with open(self.lock, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.utime(self.lock, (mtime, mtime))

    def write_lock(self, payload, mtime=None):
        self.write_raw(json.dumps(payload),
                       NOW if mtime is None else mtime)

    def read_lock(self):
        with open(self.lock, encoding="utf-8") as fh:
            return json.load(fh)

    def temp_leftovers(self):
        return [name for name in os.listdir(self.state)
                if name.startswith(".guardian-lock-")]


class AtomicPublishTests(PublishBase):
    def test_acquire_publishes_complete_payload_no_temp(self):
        token = gc.acquire_lock(self.lock, now=NOW)
        data = self.read_lock()
        self.assertEqual(data["token"], token)
        self.assertEqual(data["pid"], os.getpid())
        self.assertEqual(data["started_at"], NOW)
        self.assertEqual(data["heartbeat_at"], NOW)
        self.assertEqual(self.temp_leftovers(), [])
        gc.release_lock(self.lock, token)
        self.assertFalse(os.path.exists(self.lock))

    def test_write_failure_leaves_no_lock_and_retry_acquires(self):
        # ENOSPC during the payload write must not leak an empty
        # lock that then refuses every retry (pre-M79 repro).
        class BadHandle:
            def __init__(self, fd):
                self.fd = fd

            def __enter__(self):
                return self

            def __exit__(self, *args):
                os.close(self.fd)  # Windows cannot unlink open files
                return False

            def write(self, text):
                raise OSError(28, "No space left on device")

            def flush(self):
                pass

            def fileno(self):
                return self.fd

        with mock.patch.object(
                gc.os, "fdopen",
                lambda fd, mode, encoding=None: BadHandle(fd)):
            with self.assertRaises(OSError):
                gc.acquire_lock(self.lock, now=NOW)
        self.assertFalse(os.path.exists(self.lock))
        self.assertEqual(self.temp_leftovers(), [])
        token = gc.acquire_lock(self.lock, now=NOW)
        self.assertEqual(self.read_lock()["token"], token)
        gc.release_lock(self.lock, token)

    def test_link_unsupported_fallback_still_acquires(self):
        # Filesystems without hardlinks: O_EXCL fallback publishes
        # a complete payload and cleans its temp.
        with mock.patch.object(
                gc.os, "link",
                side_effect=OSError(1, "Operation not permitted")):
            token = gc.acquire_lock(self.lock, now=NOW)
        self.assertEqual(self.read_lock()["token"], token)
        self.assertEqual(self.temp_leftovers(), [])
        # Contender still refused against the fallback lock.
        with self.assertRaises(gc.LockHeldError):
            gc.acquire_lock(self.lock, now=NOW + 60)
        gc.release_lock(self.lock, token)

    def test_link_unsupported_write_failure_unlinks_own_lock(self):
        real_fdopen = os.fdopen
        calls = []

        def flaky_fdopen(fd, mode, encoding=None):
            calls.append(fd)
            if len(calls) == 1:
                return real_fdopen(fd, mode, encoding=encoding)

            class BadHandle:
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    os.close(fd)  # Windows cannot unlink open files
                    return False

                def write(self, text):
                    raise OSError(28, "No space left on device")

                def flush(self):
                    pass

                def fileno(self):
                    return fd

            return BadHandle()

        with mock.patch.object(
                gc.os, "link",
                side_effect=OSError(1, "Operation not permitted")), \
                mock.patch.object(gc.os, "fdopen", flaky_fdopen):
            with self.assertRaises(OSError):
                gc.acquire_lock(self.lock, now=NOW)
        self.assertFalse(os.path.exists(self.lock))
        self.assertEqual(self.temp_leftovers(), [])


class CorruptReclaimTests(PublishBase):
    def test_fresh_corrupt_refused_untouched(self):
        for content in ("", "{half-written", "[1, 2]"):
            self.write_raw(content, NOW)
            before = Path(self.lock).read_bytes()
            with self.assertRaises(gc.LockHeldError):
                gc.acquire_lock(self.lock, now=NOW + 1)
            self.assertEqual(Path(self.lock).read_bytes(), before)

    def test_aged_corrupt_reclaimed_after_grace(self):
        for content in ("", "{half-written"):
            self.write_raw(content, NOW - gc.LOCK_CORRUPT_GRACE_S - 1)
            token = gc.acquire_lock(self.lock, now=NOW)
            self.assertEqual(self.read_lock()["token"], token)
            gc.release_lock(self.lock, token)
            self.assertFalse(os.path.exists(self.lock))

    def test_corrupt_grace_far_below_stale_bound(self):
        self.assertLess(gc.LOCK_CORRUPT_GRACE_S,
                        gc.LOCK_STALE_AFTER_S / 100)


class NoStampTests(PublishBase):
    def test_no_stamp_fresh_mtime_live_pid_refused(self):
        self.write_lock({"pid": os.getpid(), "token": "holder"})
        with self.assertRaises(gc.LockHeldError):
            gc.acquire_lock(self.lock, now=NOW + 60)

    def test_no_stamp_aged_mtime_reclaimed_not_immortal(self):
        self.write_lock(
            {"pid": os.getpid(), "token": "holder"},
            mtime=NOW - gc.LOCK_STALE_AFTER_S - 1)
        token = gc.acquire_lock(self.lock, now=NOW)
        self.assertEqual(self.read_lock()["token"], token)
        gc.release_lock(self.lock, token)

    def test_nonfinite_stamps_bounded_by_mtime(self):
        self.write_lock(
            {"pid": os.getpid(), "started_at": "soon",
             "heartbeat_at": None, "token": "holder"},
            mtime=NOW - gc.LOCK_STALE_AFTER_S - 1)
        token = gc.acquire_lock(self.lock, now=NOW)
        gc.release_lock(self.lock, token)


class MonotonicRenewTests(PublishBase):
    def test_renew_clock_step_back_never_moves_heartbeat_back(self):
        token = gc.acquire_lock(
            self.lock, now=NOW - gc.LOCK_STALE_AFTER_S - 3600)
        gc.renew_lock(self.lock, token, now=NOW - 60)
        # Wall clock steps back 26h: renew must not regress the
        # heartbeat, or a contender steals the live holder's lock.
        gc.renew_lock(self.lock, token,
                      now=NOW - gc.LOCK_STALE_AFTER_S - 3600)
        self.assertEqual(self.read_lock()["heartbeat_at"], NOW - 60)
        with self.assertRaises(gc.LockHeldError):
            gc.acquire_lock(self.lock, now=NOW)
        gc.release_lock(self.lock, token)

    def test_renew_forward_still_freshens(self):
        token = gc.acquire_lock(self.lock, now=NOW)
        gc.renew_lock(self.lock, token, now=NOW + 3600)
        self.assertEqual(self.read_lock()["heartbeat_at"], NOW + 3600)
        gc.release_lock(self.lock, token)


if __name__ == "__main__":
    unittest.main()
