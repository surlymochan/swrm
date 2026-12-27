"""M53/M54 tests: guardian cycle pipeline + supervision (#372/#377).

Fake sampler + fake clocks throughout: no assertion depends on real
host values. The one CLI smoke test runs the real sampler but only
asserts pipeline shape, never metric values.
"""

import contextlib
import importlib.util
import io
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
# Deterministic admission: one bad snapshot pauses, recovery is
# immediate. Production defaults keep their hysteresis.
POLICY = {"bad_threshold": 1, "good_threshold": 1,
          "cooldown_seconds": 0}


def fake_sample(mem_pct=40.0):
    def sample(subject_id="local-host", disk_path=None, cpu_window=0,
               now=None):
        return {"kind": "resource", "id": subject_id, "ts": now,
                "mem_pct": mem_pct, "disk_pct": 50.0,
                "sources": {"mem_pct": "fixture"},
                "unavailable": {}}
    return sample


class CycleTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "state")

    def run_one(self, **kwargs):
        kwargs.setdefault("sample_fn", fake_sample())
        kwargs.setdefault("now", NOW)
        kwargs.setdefault("policy", POLICY)
        return gc.run_cycle(self.state, **kwargs)

    def read(self, name):
        with open(os.path.join(self.state, name), encoding="utf-8") as fh:
            return json.load(fh)

    def read_bytes(self, name):
        with open(os.path.join(self.state, name), "rb") as fh:
            return fh.read()


class NormalCycleTests(CycleTestBase):
    def test_end_to_end_cycle_and_decision_summary(self):
        report = self.run_one(
            subjects=["resource:host-a", "lane:lane-1"],
            host_id="host-a")
        self.assertEqual(report["status"], "ok")
        self.assertEqual([s["name"] for s in report["stages"]],
                         ["sample", "inventory", "observe",
                          "admission", "persist"])
        self.assertTrue(all(s["status"] == "ok"
                            for s in report["stages"]))
        self.assertTrue(all(s["duration_s"] is not None
                            for s in report["stages"]))
        # Snapshot: sampled host ok, declared lane unknown placeholder.
        snapshot = self.read("snapshot.json")
        self.assertEqual(snapshot["generated_at"], NOW)
        states = {"%s:%s" % (s["kind"], s["id"]): s["state"]
                  for s in snapshot["subjects"]}
        self.assertEqual(states["resource:host-a"], "ok")
        self.assertEqual(states["lane:lane-1"], "unknown")
        self.assertEqual(report["snapshot"]["generated_at"], NOW)
        self.assertEqual(report["snapshot"]["freshness"], "fresh")
        self.assertEqual(report["snapshot"]["age_seconds"], 0)
        # Decisions: healthy host allows, unknown lane pauses
        # (bad_threshold=1 fixture policy), reasons carried through.
        decisions = {d["subject"]: d for d in report["decisions"]}
        self.assertEqual(decisions["resource:host-a"]["decision"],
                         "allow")
        self.assertEqual(decisions["lane:lane-1"]["decision"],
                         "pause_new")
        self.assertTrue(decisions["lane:lane-1"]["reason"])
        self.assertEqual(report["decision_counts"],
                         {"allow": 1, "pause_new": 1})
        # Inventory + observations + admission state persisted;
        # report.json is the same report; lock released.
        self.assertEqual(self.read("inventory.json")["schema"],
                         "guardian-inventory/1")
        self.assertEqual(self.read("report.json")["status"], "ok")
        self.assertTrue(os.path.exists(
            os.path.join(self.state, "admission-state.json")))
        self.assertFalse(os.path.exists(
            os.path.join(self.state, "cycle.lock")))

    def test_second_cycle_advances_snapshot_without_duplicates(self):
        self.run_one(subjects=["lane:lane-1"], host_id="host-a")
        first_obs = self.read("observations.json")["observations"]
        report = self.run_one(subjects=["lane:lane-1"], host_id="host-a",
                              now=NOW + 120)
        self.assertEqual(report["status"], "ok")
        self.assertEqual(self.read("snapshot.json")["generated_at"],
                         NOW + 120)
        second_obs = self.read("observations.json")["observations"]
        self.assertEqual(len(second_obs), len(first_obs))

    def test_default_subject_is_sampled_host(self):
        report = self.run_one()
        self.assertEqual(report["subjects"], ["resource:local-host"])
        self.assertEqual(report["decisions"][0]["decision"], "allow")


class DrainPassthroughTests(CycleTestBase):
    def test_manual_drain_pauses_and_is_never_cleared(self):
        os.makedirs(self.state)
        drains_path = os.path.join(self.state, "drains.json")
        with open(drains_path, "w", encoding="utf-8") as fh:
            json.dump({"drains": ["resource:host-a"]}, fh)
        with open(drains_path, "rb") as fh:
            before = fh.read()
        report = self.run_one(subjects=["resource:host-a"],
                              host_id="host-a")
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["drains"], ["resource:host-a"])
        self.assertEqual(report["decisions"][0]["decision"],
                         "pause_new")
        self.assertEqual(report["decisions"][0]["snapshot_state"],
                         "drained")
        snapshot = self.read("snapshot.json")
        self.assertEqual(snapshot["subjects"][0]["state"], "drained")
        self.assertEqual(snapshot["subjects"][0]["underlying_state"],
                         "ok")
        with open(drains_path, "rb") as fh:
            self.assertEqual(fh.read(), before)

    def test_corrupt_drains_fail_observe_and_keep_snapshot(self):
        self.run_one(host_id="host-a")
        good = self.read_bytes("snapshot.json")
        with open(os.path.join(self.state, "drains.json"), "w",
                  encoding="utf-8") as fh:
            fh.write("{not json")
        report = self.run_one(host_id="host-a", now=NOW + 60)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["failed_stage"], "observe")
        self.assertEqual(self.read_bytes("snapshot.json"), good)


class FailurePreservesSnapshotTests(CycleTestBase):
    def test_sample_failure_keeps_previous_snapshot(self):
        self.run_one(host_id="host-a")
        good_snapshot = self.read_bytes("snapshot.json")
        good_observations = self.read_bytes("observations.json")

        def boom(**kwargs):
            raise RuntimeError("sampler exploded")

        report = self.run_one(host_id="host-a", now=NOW + 60,
                              sample_fn=boom)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["failed_stage"], "sample")
        self.assertIn("sampler exploded", report["error"])
        self.assertEqual(self.read_bytes("snapshot.json"), good_snapshot)
        self.assertEqual(self.read_bytes("observations.json"),
                         good_observations)
        # The failure itself is reported on disk.
        self.assertEqual(self.read("report.json")["failed_stage"],
                         "sample")

    def test_stage_timeout_fails_and_keeps_previous_snapshot(self):
        self.run_one(host_id="host-a")
        good = self.read_bytes("snapshot.json")
        ticks = iter([0.0, 0.0, 100.0, 100.0, 100.0, 100.0, 100.0,
                      100.0, 100.0, 100.0])
        report = self.run_one(
            host_id="host-a", now=NOW + 60, stage_timeout=5.0,
            monotonic_fn=lambda: next(ticks, 100.0))
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["failed_stage"], "sample")
        self.assertIn("stage-timeout", report["error"])
        self.assertEqual(self.read_bytes("snapshot.json"), good)

    def test_atomic_persist_failure_leaves_no_half_snapshot(self):
        self.run_one(host_id="host-a")
        good = self.read_bytes("snapshot.json")
        real_replace = os.replace

        def flaky_replace(src, dst):
            if dst.endswith("snapshot.json"):
                raise OSError("simulated replace failure")
            return real_replace(src, dst)

        with mock.patch.object(gc.os, "replace", flaky_replace):
            report = self.run_one(host_id="host-a", now=NOW + 60)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["failed_stage"], "persist")
        self.assertEqual(self.read_bytes("snapshot.json"), good)
        leftovers = [n for n in os.listdir(self.state)
                     if n.endswith(".tmp")]
        self.assertEqual(leftovers, [])


class LockTests(CycleTestBase):
    def write_lock(self, pid, started_at=NOW):
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(self.state, "cycle.lock"), "w",
                  encoding="utf-8") as fh:
            json.dump({"pid": pid, "started_at": started_at,
                       "token": "holder"}, fh)

    def test_live_lock_refuses_and_writes_nothing(self):
        self.run_one(host_id="host-a")
        sentinel = self.read_bytes("report.json")
        snapshot = self.read_bytes("snapshot.json")
        self.write_lock(os.getpid())
        with self.assertRaises(gc.LockHeldError):
            self.run_one(host_id="host-a", now=NOW + 60)
        self.assertEqual(self.read_bytes("report.json"), sentinel)
        self.assertEqual(self.read_bytes("snapshot.json"), snapshot)
        # CLI surfaces the same refusal as exit 4.
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = gc.main(["--state-dir", self.state, "--once"],
                           sample_fn=fake_sample(), now_fn=lambda: NOW)
        self.assertEqual(code, 4)
        self.assertIn("already running", stderr.getvalue())

    def test_dead_lock_is_reclaimed(self):
        self.write_lock(424242)
        report = self.run_one(host_id="host-a",
                              pid_alive_fn=lambda pid: False)
        self.assertEqual(report["status"], "ok")
        self.assertFalse(os.path.exists(
            os.path.join(self.state, "cycle.lock")))

    def test_stale_lock_is_reclaimed_even_if_pid_alive(self):
        self.write_lock(os.getpid(),
                        started_at=NOW - gc.LOCK_STALE_AFTER_S - 1)
        report = self.run_one(host_id="host-a")
        self.assertEqual(report["status"], "ok")

    def test_reclaim_interleaving_yields_exactly_one_holder(self):
        # M76 (#487): on main, a contender that read a stale holder
        # unlinked a competitor's freshly reclaimed lock and both
        # held it. The critical section is now serialised: a
        # competitor attempting to reclaim mid-section cannot enter
        # (bounded mutex wait, patched short) and the first
        # contender's lock survives intact.
        self.write_lock(424242)
        lock = os.path.join(self.state, "cycle.lock")
        orig = gc._lock_holder
        outcome = {}

        def interleaved(lock_path, now, pid_alive, stale_after):
            holder, stale = orig(lock_path, now, pid_alive,
                                 stale_after)
            if stale and "competitor" not in outcome:
                outcome["competitor"] = "pending"
                try:
                    gc.acquire_lock(lock_path, now=now,
                                    pid_alive=lambda pid: False)
                    outcome["competitor"] = "acquired"
                except gc.LockHeldError:
                    outcome["competitor"] = "refused"
            return holder, stale

        with mock.patch.object(gc, "_lock_holder", interleaved), \
                mock.patch.object(gc, "LOCK_MUTEX_TIMEOUT_S", 0.2):
            token = gc.acquire_lock(lock, now=NOW,
                                    pid_alive=lambda pid: False)
        self.assertEqual(outcome["competitor"], "refused")
        with open(lock, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["token"], token)
        gc.release_lock(lock, token)
        self.assertFalse(os.path.exists(lock))

    def test_release_cannot_delete_recreated_lock(self):
        # M76: old holder's release after reclaim+recreate must not
        # delete the new holder's lock.
        os.makedirs(self.state, exist_ok=True)
        lock = os.path.join(self.state, "cycle.lock")
        token = gc.acquire_lock(lock, now=NOW)
        self.write_lock(os.getpid())  # recreated by a new holder
        gc.release_lock(lock, token)
        with open(lock, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["token"], "holder")

    def test_corrupt_fresh_lock_is_not_stolen(self):
        os.makedirs(self.state)
        lock = os.path.join(self.state, "cycle.lock")
        with open(lock, "w", encoding="utf-8") as fh:
            fh.write("{half-written")
        os.utime(lock, (NOW, NOW))
        with self.assertRaises(gc.LockHeldError):
            self.run_one(host_id="host-a")


class LoopBoundTests(CycleTestBase):
    def test_interval_without_max_cycles_refused(self):
        with self.assertRaises(ValueError):
            gc.validate_loop(False, 60.0, None)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = gc.main(["--state-dir", self.state,
                            "--interval", "60"],
                           sample_fn=fake_sample())
        self.assertEqual(code, 2)
        self.assertIn("--max-cycles", stderr.getvalue())
        self.assertFalse(os.path.exists(
            os.path.join(self.state, "snapshot.json")))

    def test_once_conflicts_with_loop(self):
        with self.assertRaises(ValueError):
            gc.validate_loop(True, None, 3)

    def test_bounded_loop_runs_exact_cycles(self):
        sleeps = []
        reports = gc.run_cycles(
            self.state, interval=30.0, max_cycles=2,
            sleep_fn=sleeps.append, now=NOW, policy=POLICY,
            sample_fn=fake_sample(), host_id="host-a",
            subjects=["resource:host-a"])
        self.assertEqual(len(reports), 2)
        self.assertEqual(sleeps, [30.0])
        self.assertEqual([r["snapshot"]["generated_at"]
                          for r in reports], [NOW, NOW + 30.0])
        self.assertTrue(all(r["status"] == "ok" for r in reports))

    def test_loop_stops_at_first_failure(self):
        calls = []

        def flaky(**kwargs):
            calls.append(1)
            if len(calls) > 1:
                raise RuntimeError("second cycle boom")
            return fake_sample()(**kwargs)

        reports = gc.run_cycles(
            self.state, interval=0.0, max_cycles=5,
            sleep_fn=lambda s: None, now=NOW, policy=POLICY,
            sample_fn=flaky, host_id="host-a")
        self.assertEqual(len(reports), 2)
        self.assertEqual(reports[1]["status"], "failed")

    def test_clamps_bound_interval_cycles_and_span(self):
        self.assertEqual(gc.clamp_interval(99999), gc.MAX_INTERVAL_S)
        self.assertEqual(gc.clamp_max_cycles(99999), gc.MAX_CYCLES)
        # Span cap: hourly cycles stop at one day + 1.
        self.assertEqual(gc.effective_cycle_count(3600.0, 1000), 25)
        self.assertEqual(gc.clamp_stage_timeout(-1),
                         gc.DEFAULT_STAGE_TIMEOUT_S)


class CliTests(CycleTestBase):
    def test_cli_once_with_fake_sampler(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = gc.main(
                ["--state-dir", self.state, "--once",
                 "--subject", "resource:host-a", "--host-id", "host-a",
                 "--now", str(NOW)],
                sample_fn=fake_sample())
        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["cycles_run"], 1)

    def test_cli_stage_failure_exit_1(self):
        def boom(**kwargs):
            raise RuntimeError("nope")

        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = gc.main(["--state-dir", self.state, "--once"],
                           sample_fn=boom)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(stdout.getvalue())["status"],
                         "failed")

    def test_cli_invalid_subject_exit_2(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = gc.main(["--state-dir", self.state,
                            "--subject", "bogus"],
                           sample_fn=fake_sample())
        self.assertEqual(code, 2)

    def test_cli_real_sampler_smoke_shape_only(self):
        # Real host sample; assert shape only, never metric values
        # (a loaded CI host may legitimately report degraded/down).
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = gc.main(["--state-dir", self.state, "--once",
                            "--cpu-window", "0"])
        self.assertEqual(code, 0)
        snapshot = self.read("snapshot.json")
        self.assertEqual(snapshot["schema"], "guardian-observe/1")
        keys = ["%s:%s" % (s["kind"], s["id"])
                for s in snapshot["subjects"]]
        self.assertIn("resource:local-host", keys)


class SuperviseTests(CycleTestBase):
    """M54 (#377/#378): --loop continuous supervision."""

    def history(self):
        path = os.path.join(self.state, "history.jsonl")
        with open(path, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def supervise(self, sample_fn=None, sleeps=None, **kwargs):
        kwargs.setdefault("interval", 10.0)
        kwargs.setdefault("max_cycles", 3)
        kwargs.setdefault("now", NOW)
        kwargs.setdefault("policy", POLICY)
        kwargs.setdefault("host_id", "host-a")
        return gc.run_supervised(
            self.state, sample_fn=sample_fn or fake_sample(),
            sleep_fn=(sleeps.append if sleeps is not None
                      else lambda s: None), **kwargs)

    def test_loop_requires_max_cycles_and_conflicts_once(self):
        with self.assertRaises(ValueError):
            gc.validate_loop(False, 10.0, None, loop=True)
        with self.assertRaises(ValueError):
            gc.validate_loop(True, 10.0, 3, loop=True)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = gc.main(["--state-dir", self.state, "--loop",
                            "--interval", "10"],
                           sample_fn=fake_sample())
        self.assertEqual(code, 2)
        self.assertIn("--max-cycles", stderr.getvalue())

    def test_failure_backs_off_and_recovers(self):
        calls = []

        def flaky(**kwargs):
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError("injected sampler failure")
            return fake_sample()(**kwargs)

        sleeps = []
        result = self.supervise(sample_fn=flaky, sleeps=sleeps,
                                backoff_base=2.0, backoff_max=100.0)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["stop_reason"], "completed")
        self.assertEqual([r["status"] for r in result["cycles"]],
                         ["ok", "failed", "ok"])
        # ok cycle waits interval; failed cycle waits backoff base.
        self.assertEqual(sleeps, [10.0, 2.0])
        entries = self.history()
        cycles = [e for e in entries if e["kind"] == "cycle"]
        self.assertEqual([e["status"] for e in cycles],
                         ["ok", "failed", "ok"])
        self.assertEqual(cycles[1]["failed_stage"], "sample")
        self.assertIn("injected sampler failure", cycles[1]["error"])
        self.assertEqual(cycles[1]["consecutive_failures"], 1)
        self.assertEqual(cycles[1]["next_wait_s"], 2.0)
        self.assertEqual(cycles[2]["consecutive_failures"], 0)
        self.assertEqual([e["started_at"] for e in cycles],
                         [NOW, NOW + 10.0, NOW + 12.0])
        self.assertTrue(all(e["duration_s"] is not None
                            for e in cycles))
        stop = entries[-1]
        self.assertEqual(stop["kind"], "supervisor_stop")
        self.assertEqual(stop["reason"], "completed")
        self.assertEqual((stop["cycles_ok"], stop["cycles_failed"]),
                         (2, 1))
        self.assertFalse(os.path.exists(
            os.path.join(self.state, "cycle.lock")))

    def test_backoff_doubles_and_caps(self):
        self.assertEqual(gc.backoff_delay(1, 2.0, 5.0), 2.0)
        self.assertEqual(gc.backoff_delay(2, 2.0, 5.0), 4.0)
        self.assertEqual(gc.backoff_delay(3, 2.0, 5.0), 5.0)
        self.assertEqual(gc.backoff_delay(99, 2.0, 5.0), 5.0)

    def test_consecutive_failure_limit_fails_closed(self):
        def boom(**kwargs):
            raise RuntimeError("always broken")

        sleeps = []
        result = self.supervise(sample_fn=boom, sleeps=sleeps,
                                max_cycles=10, backoff_base=1.0,
                                backoff_max=3.0,
                                max_consecutive_failures=3)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["stop_reason"],
                         "max_consecutive_failures")
        self.assertEqual(result["cycles_run"], 3)
        self.assertEqual(sleeps, [1.0, 2.0])
        entries = self.history()
        self.assertEqual(entries[-1]["reason"],
                         "max_consecutive_failures")
        self.assertEqual(entries[-1]["max_consecutive_failures"], 3)
        # Fail-closed: no snapshot was ever persisted.
        self.assertFalse(os.path.exists(
            os.path.join(self.state, "snapshot.json")))

    def test_stop_file_graceful_at_cycle_boundary(self):
        os.makedirs(self.state)
        stop = os.path.join(self.state, "stop")

        def create_stop(seconds):
            with open(stop, "w", encoding="utf-8") as fh:
                fh.write("stop\n")

        result = gc.run_supervised(
            self.state, interval=10.0, max_cycles=5, now=NOW,
            policy=POLICY, host_id="host-a",
            sample_fn=fake_sample(), sleep_fn=create_stop)
        self.assertEqual(result["status"], "stopped")
        self.assertEqual(result["stop_reason"], "stop_requested")
        self.assertEqual(result["cycles_run"], 1)
        self.assertEqual(self.history()[-1]["reason"],
                         "stop_requested")
        # Current cycle finished cleanly; lock released; stop file
        # left for the operator (never auto-cleared).
        self.assertEqual(self.read("snapshot.json")["generated_at"],
                         NOW)
        self.assertFalse(os.path.exists(
            os.path.join(self.state, "cycle.lock")))
        self.assertTrue(os.path.exists(stop))

    def test_preexisting_stop_file_runs_zero_cycles(self):
        os.makedirs(self.state)
        with open(os.path.join(self.state, "stop"), "w") as fh:
            fh.write("stop\n")
        result = self.supervise()
        self.assertEqual(result["status"], "stopped")
        self.assertEqual(result["cycles_run"], 0)
        self.assertEqual(self.history()[-1]["reason"],
                         "stop_requested")

    def test_signal_flag_stops_gracefully(self):
        flag = {"stop": False}

        def arm(seconds):
            flag["stop"] = True

        result = gc.run_supervised(
            self.state, interval=10.0, max_cycles=5, now=NOW,
            policy=POLICY, host_id="host-a",
            sample_fn=fake_sample(), sleep_fn=arm,
            stop_requested_fn=lambda: flag["stop"])
        self.assertEqual(result["status"], "stopped")
        self.assertEqual(result["cycles_run"], 1)

    def test_supervisor_lock_refuses_overlap(self):
        os.makedirs(self.state)
        with open(os.path.join(self.state, "cycle.lock"), "w",
                  encoding="utf-8") as fh:
            json.dump({"pid": os.getpid(), "started_at": NOW,
                       "token": "holder"}, fh)
        with self.assertRaises(gc.LockHeldError):
            self.supervise()
        self.assertFalse(os.path.exists(
            os.path.join(self.state, "history.jsonl")))

    def test_history_summary_readback_and_cli(self):
        calls = []

        def flaky(**kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("first cycle boom")
            return fake_sample()(**kwargs)

        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = gc.main(
                ["--state-dir", self.state, "--loop",
                 "--interval", "10", "--max-cycles", "2",
                 "--backoff-base", "1", "--now", str(NOW),
                 "--host-id", "host-a"],
                sample_fn=flaky, sleep_fn=lambda s: None)
        self.assertEqual(code, 0)  # recovered, ends ok
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["schema"], "guardian-supervise/1")
        self.assertEqual(payload["cycles_failed"], 1)
        summary = payload["history_summary"]
        self.assertEqual(summary["cycles"], 2)
        self.assertEqual(summary["cycles_ok"], 1)
        self.assertEqual(summary["cycles_failed"], 1)
        self.assertEqual(summary["failures_by_stage"], {"sample": 1})
        self.assertEqual(summary["last_stop_reason"], "completed")
        # Read-only summary CLI agrees and runs no cycle.
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = gc.main(["--state-dir", self.state,
                            "--history-summary"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout.getvalue()), summary)
        self.assertEqual(len(self.history()), 3)

    def test_corrupt_history_summary_exit_2(self):
        os.makedirs(self.state)
        with open(os.path.join(self.state, "history.jsonl"), "w") as fh:
            fh.write("{not json\n")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = gc.main(["--state-dir", self.state,
                            "--history-summary"])
        self.assertEqual(code, 2)
        self.assertIn("line 1", stderr.getvalue())

    def test_cli_loop_failure_limit_exit_1(self):
        def boom(**kwargs):
            raise RuntimeError("nope")

        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = gc.main(
                ["--state-dir", self.state, "--loop",
                 "--interval", "1", "--max-cycles", "5",
                 "--max-consecutive-failures", "2",
                 "--now", str(NOW)],
                sample_fn=boom, sleep_fn=lambda s: None)
        self.assertEqual(code, 1)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["stop_reason"],
                         "max_consecutive_failures")
        self.assertEqual(payload["cycles_run"], 2)


if __name__ == "__main__":
    unittest.main()
