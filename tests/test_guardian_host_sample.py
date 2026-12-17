"""Guardian stage-8 host sampler coverage (M49 slice 1, #352)."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from collections import namedtuple
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load(name):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "bin" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sampler = load("guardian_host_sample")
observe = load("guardian_observe")
admission = load("guardian_admission")

Usage = namedtuple("Usage", "total used free")
NOW = 1_730_000_000.0

MEMINFO = """MemTotal:       16000000 kB
MemFree:         1000000 kB
MemAvailable:    4000000 kB
Buffers:          500000 kB
Cached:          2000000 kB
SwapTotal:       2000000 kB
SwapFree:        1500000 kB
"""

VM_STAT = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                               10000.
Pages active:                            100000.
Pages inactive:                           50000.
Pages wired down:                         20000.
Pages occupied by compressor:             10000.
"""


def linux_io(**overrides):
    reads = {"/proc/stat": iter([
        "cpu  100 0 100 800 0 0 0 0 0 0\ncpu0 50 0 50 400 0 0 0 0 0 0\n",
        "cpu  150 0 150 900 0 0 0 0 0 0\ncpu0 75 0 75 450 0 0 0 0 0 0\n",
    ]), "/proc/meminfo": MEMINFO}

    def read_text(path):
        value = reads[path]
        return next(value) if not isinstance(value, str) else value

    io = {"read_text": read_text,
          "loadavg": lambda: (2.0, 1.0, 0.5),
          "cpu_count": lambda: 4,
          "disk_usage": lambda path: Usage(1000, 600, 400),
          "sleep": lambda seconds: None}
    io.update(overrides)
    return io


class ParserTests(unittest.TestCase):
    def test_proc_stat_and_cpu_delta(self):
        first = sampler.parse_proc_stat_cpu("cpu  100 0 100 800 0 0 0\n")
        second = sampler.parse_proc_stat_cpu("cpu  150 0 150 900 0 0 0\n")
        self.assertEqual(first, (1000, 800))
        self.assertEqual(sampler.cpu_pct_between(first, second), 50.0)

    def test_proc_stat_malformed(self):
        self.assertIsNone(sampler.parse_proc_stat_cpu("intr 1 2 3\n"))
        self.assertIsNone(sampler.parse_proc_stat_cpu("cpu a b c d\n"))
        self.assertIsNone(sampler.cpu_pct_between((100, 50), (100, 50)))
        self.assertIsNone(sampler.cpu_pct_between(None, (1, 1)))

    def test_meminfo_mem_and_swap(self):
        info = sampler.parse_meminfo(MEMINFO)
        mem_pct, swap_pct, reasons = sampler.mem_swap_pct_from_meminfo(info)
        self.assertEqual(mem_pct, 75.0)
        self.assertEqual(swap_pct, 25.0)
        self.assertEqual(reasons, {})

    def test_meminfo_no_swap_is_unavailable_not_zero(self):
        info = sampler.parse_meminfo(
            "MemTotal: 1000 kB\nMemAvailable: 500 kB\nSwapTotal: 0 kB\n")
        mem_pct, swap_pct, reasons = sampler.mem_swap_pct_from_meminfo(info)
        self.assertEqual(mem_pct, 50.0)
        self.assertIsNone(swap_pct)
        self.assertIn("no swap", reasons["swap_pct"])

    def test_meminfo_missing_total(self):
        mem_pct, swap_pct, reasons = sampler.mem_swap_pct_from_meminfo({})
        self.assertIsNone(mem_pct)
        self.assertIsNone(swap_pct)
        self.assertIn("mem_pct", reasons)
        self.assertIn("swap_pct", reasons)

    def test_vm_stat_mem_pct(self):
        # used pages 130000 * 16384 = 2129920000 of 16 GiB -> 12.4%
        pct = sampler.mem_pct_from_vm_stat(VM_STAT, 16 * 1024 ** 3)
        self.assertAlmostEqual(pct, 12.4, places=1)
        self.assertIsNone(sampler.mem_pct_from_vm_stat("junk", 1024))
        self.assertIsNone(sampler.mem_pct_from_vm_stat(VM_STAT, 0))

    def test_load_and_disk_pct(self):
        self.assertEqual(sampler.load_pct(2.0, 4), 50.0)
        self.assertEqual(sampler.load_pct(8.0, 4), 200.0)
        self.assertIsNone(sampler.load_pct(1.0, 0))
        self.assertEqual(sampler.disk_pct(1000, 600), 60.0)
        self.assertIsNone(sampler.disk_pct(0, 0))

    def test_cpu_window_clamp(self):
        self.assertEqual(sampler.clamp_cpu_window(99), 5.0)
        self.assertEqual(sampler.clamp_cpu_window(-1), 0.0)
        self.assertEqual(sampler.clamp_cpu_window("junk"), 0.25)
        self.assertEqual(sampler.clamp_cpu_window(float("nan")), 0.25)


class SampleHostTests(unittest.TestCase):
    def test_linux_full_sample(self):
        obs = sampler.sample_host("h1", now=NOW, platform="linux",
                                  io=linux_io())
        self.assertEqual(obs["kind"], "resource")
        self.assertEqual(obs["id"], "h1")
        self.assertEqual(obs["ts"], NOW)
        self.assertEqual(obs["cpu_pct"], 50.0)
        self.assertEqual(obs["mem_pct"], 75.0)
        self.assertEqual(obs["swap_pct"], 25.0)
        self.assertEqual(obs["load_pct"], 50.0)
        self.assertEqual(obs["disk_pct"], 60.0)
        self.assertEqual(obs["unavailable"], {})
        self.assertIn("cpu_pct", obs["sources"])

    def test_linux_unreadable_proc_omits_metrics_with_reasons(self):
        def boom(path):
            raise OSError("denied")
        obs = sampler.sample_host(now=NOW, platform="linux",
                                  io=linux_io(read_text=boom))
        for metric in ("cpu_pct", "mem_pct", "swap_pct"):
            self.assertNotIn(metric, obs)
            self.assertIn(metric, obs["unavailable"])
        self.assertEqual(obs["disk_pct"], 60.0)

    def test_cpu_window_zero_is_unavailable(self):
        obs = sampler.sample_host(now=NOW, platform="linux",
                                  cpu_window=0, io=linux_io())
        self.assertNotIn("cpu_pct", obs)
        self.assertIn("cpu_pct", obs["unavailable"])

    def test_darwin_sample_marks_cpu_swap_unavailable(self):
        def run_helper(argv):
            if argv[0] == "sysctl":
                return str(16 * 1024 ** 3) + "\n"
            return VM_STAT
        obs = sampler.sample_host(now=NOW, platform="darwin",
                                  io=linux_io(run_helper=run_helper))
        self.assertIn("mem_pct", obs)
        self.assertNotIn("cpu_pct", obs)
        self.assertNotIn("swap_pct", obs)
        self.assertEqual(obs["load_pct"], 50.0)

    def test_windows_sample(self):
        obs = sampler.sample_host(
            now=NOW, platform="win32",
            io=linux_io(loadavg=None, windows_mem_pct=lambda: 42.0))
        self.assertEqual(obs["mem_pct"], 42.0)
        self.assertNotIn("load_pct", obs)
        self.assertNotIn("cpu_pct", obs)
        self.assertEqual(obs["disk_pct"], 60.0)

    def test_unsupported_platform_all_unknown(self):
        obs = sampler.sample_host(
            now=NOW, platform="plan9",
            io=linux_io(loadavg=None,
                        disk_usage=lambda p: (_ for _ in ()).throw(
                            OSError("nope"))))
        for metric in observe.RESOURCE_METRICS:
            self.assertNotIn(metric, obs)
            self.assertIn(metric, obs["unavailable"])
        snap = observe.evaluate([obs], now=NOW)
        self.assertEqual(snap["subjects"][0]["state"], "unknown")
        self.assertEqual(snap["overall"], "unknown")

    def test_sample_feeds_observe_degraded_and_ok(self):
        degraded = sampler.sample_host(now=NOW, platform="linux",
                                       io=linux_io())
        snap = observe.evaluate([degraded], now=NOW)
        # mem 75 / cpu 50 / disk 60 all below warn 85 -> ok
        self.assertEqual(snap["subjects"][0]["state"], "ok")
        hot = dict(degraded, mem_pct=90.0)
        snap = observe.evaluate([hot], now=NOW)
        self.assertEqual(snap["subjects"][0]["state"], "degraded")

    def test_subject_id_default_and_truncation(self):
        obs = sampler.sample_host(now=NOW, platform="linux", io=linux_io())
        self.assertEqual(obs["id"], "local-host")
        obs = sampler.sample_host("x" * 500, now=NOW, platform="linux",
                                  io=linux_io())
        self.assertEqual(len(obs["id"]), 128)

    def test_real_host_sample_shape(self):
        # Real sampling on the CI host: shape and honesty invariants
        # only; which metrics exist is platform-dependent.
        obs = sampler.sample_host(cpu_window=0.05)
        self.assertEqual(obs["kind"], "resource")
        for metric in observe.RESOURCE_METRICS:
            if metric in obs:
                self.assertIsInstance(obs[metric], float)
                self.assertGreaterEqual(obs[metric], 0.0)
                self.assertIn(metric, obs["sources"])
                self.assertNotIn(metric, obs["unavailable"])
            else:
                self.assertIn(metric, obs["unavailable"])
        self.assertIn("disk_pct", obs)  # disk_usage is cross-platform
        snap = observe.evaluate([obs], now=obs["ts"])
        self.assertIn(snap["subjects"][0]["state"],
                      ("ok", "degraded", "down"))


class CliTests(unittest.TestCase):
    def test_cli_sample_out_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "obs.json")
            proc = subprocess.run(
                [sys.executable, str(ROOT / "bin" / "guardian_host_sample.py"),
                 "sample", "--id", "ci-host", "--cpu-window", "0.05",
                 "--out", out],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["observations"][0]["id"], "ci-host")
            with open(out, encoding="utf-8") as handle:
                self.assertEqual(json.load(handle), payload)


class CollectorTests(unittest.TestCase):
    def test_interval_and_count_clamps(self):
        self.assertEqual(sampler.clamp_interval(99999), 3600.0)
        self.assertEqual(sampler.clamp_interval(-5), 0.0)
        self.assertEqual(sampler.clamp_interval("junk"), 60.0)
        self.assertEqual(sampler.clamp_interval(float("nan")), 60.0)
        self.assertEqual(sampler.clamp_max_samples(99999), 1000)
        self.assertEqual(sampler.clamp_max_samples(0), 1)
        self.assertEqual(sampler.clamp_max_samples("junk"), 1)

    def test_total_span_cap(self):
        # 3600s interval: span cap 86400 -> at most 25 samples.
        self.assertEqual(sampler.effective_sample_count(3600, 1000), 25)
        self.assertEqual(sampler.effective_sample_count(60, 1000), 1000)
        self.assertEqual(sampler.effective_sample_count(0, 1000), 1000)

    def test_collect_is_bounded_and_sleeps_between_only(self):
        sleeps, seen = [], []
        counter = iter(range(100))

        def sample_fn():
            return {"kind": "resource", "id": "h", "ts": next(counter)}

        out = sampler.collect_samples(
            sample_fn, interval=99999, max_samples=3,
            sleep=sleeps.append,
            on_sample=lambda obs, i: seen.append((obs["ts"], i)))
        self.assertEqual([o["ts"] for o in out], [0, 1, 2])
        self.assertEqual(sleeps, [3600.0, 3600.0])  # clamped, not after last
        self.assertEqual(seen, [(0, 0), (1, 1), (2, 2)])

    def test_collect_single_sample_no_sleep(self):
        sleeps = []
        out = sampler.collect_samples(lambda: {"ts": 1}, interval=10,
                                      max_samples=1, sleep=sleeps.append)
        self.assertEqual(len(out), 1)
        self.assertEqual(sleeps, [])


class MergeTests(unittest.TestCase):
    def test_merge_preserves_other_subjects_and_keeps_freshest(self):
        existing = {"observations": [
            {"kind": "lane", "id": "lane-1", "ts": NOW, "status": "running"},
            {"kind": "resource", "id": "h", "ts": NOW, "mem_pct": 50.0},
            {"note": "keyless entry kept"},
        ]}
        merged = sampler.merge_observations(existing, [
            {"kind": "resource", "id": "h", "ts": NOW + 60, "mem_pct": 96.0},
            {"kind": "provider", "id": "p", "ts": NOW, "quota_remaining": 5},
        ])
        by_key = {(o.get("kind"), o.get("id")): o
                  for o in merged["observations"]}
        self.assertEqual(by_key[("lane", "lane-1")]["status"], "running")
        self.assertEqual(by_key[("resource", "h")]["mem_pct"], 96.0)
        self.assertIn(("provider", "p"), by_key)
        self.assertIn({"note": "keyless entry kept"}, merged["observations"])
        self.assertEqual(len(merged["observations"]), 4)

    def test_merge_older_sample_does_not_displace_fresher(self):
        existing = [{"kind": "resource", "id": "h", "ts": NOW + 60,
                     "mem_pct": 96.0}]
        merged = sampler.merge_observations(existing, [
            {"kind": "resource", "id": "h", "ts": NOW, "mem_pct": 10.0}])
        self.assertEqual(merged["observations"][0]["mem_pct"], 96.0)

    def test_merge_into_file_and_malformed_target_not_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "obs.json")
            sampler.merge_into_file(target, [
                {"kind": "lane", "id": "l1", "ts": NOW, "status": "idle"}])
            payload = sampler.merge_into_file(target, [
                {"kind": "resource", "id": "h", "ts": NOW, "mem_pct": 40.0}])
            self.assertEqual(len(payload["observations"]), 2)
            with open(target, "w", encoding="utf-8") as handle:
                handle.write("{not json")
            with self.assertRaises(ValueError):
                sampler.merge_into_file(target, [
                    {"kind": "resource", "id": "h", "ts": NOW}])
            with open(target, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "{not json")


class DegradationRecoveryChainTests(unittest.TestCase):
    def test_sample_merge_observe_admission_pause_then_allow(self):
        # Real-shaped sampled values; explicit thresholds construct the
        # degradation (crit below the sampled mem) and the recovery
        # (thresholds raised above it). Values are never altered.
        sampled = sampler.sample_host(now=NOW, platform="linux",
                                      io=linux_io())
        self.assertEqual(sampled["mem_pct"], 75.0)
        existing = {"observations": [
            {"kind": "lane", "id": "lane-1", "ts": NOW, "status": "running"}]}
        merged = sampler.merge_observations(existing, [sampled])

        degraded = observe.evaluate(
            merged["observations"], now=NOW,
            thresholds={"resource_warn_pct": 70, "resource_crit_pct": 75})
        states = {s["kind"] + ":" + s["id"]: s["state"]
                  for s in degraded["subjects"]}
        self.assertEqual(states["resource:local-host"], "down")
        self.assertEqual(states["lane:lane-1"], "ok")  # other subject kept

        policy = {"good_threshold": 2, "cooldown_seconds": 0}
        decision, state = admission.decide(
            degraded, "resource:local-host", policy=policy, now=NOW)
        self.assertEqual(decision["decision"], "pause_new")

        recovered = observe.evaluate(
            merged["observations"], now=NOW + 60,
            thresholds={"resource_warn_pct": 85, "resource_crit_pct": 95})
        decision, state = admission.decide(
            recovered, "resource:local-host", state=state,
            policy=policy, now=NOW + 60)
        self.assertEqual(decision["decision"], "pause_new")  # 1/2 good
        recovered2 = observe.evaluate(
            merged["observations"], now=NOW + 120,
            thresholds={"resource_warn_pct": 85, "resource_crit_pct": 95})
        decision, state = admission.decide(
            recovered2, "resource:local-host", state=state,
            policy=policy, now=NOW + 120)
        self.assertEqual(decision["decision"], "allow")


class CollectCliTests(unittest.TestCase):
    def test_cli_collect_merge_into_and_observe_thresholds(self):
        with tempfile.TemporaryDirectory() as tmp:
            obs_file = os.path.join(tmp, "obs.json")
            with open(obs_file, "w", encoding="utf-8") as handle:
                json.dump({"observations": [
                    {"kind": "lane", "id": "lane-1", "ts": NOW,
                     "status": "running"}]}, handle)
            proc = subprocess.run(
                [sys.executable, str(ROOT / "bin" / "guardian_host_sample.py"),
                 "collect", "--id", "ci-host", "--cpu-window", "0.01",
                 "--interval", "0.01", "--max-samples", "2",
                 "--merge-into", obs_file],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            summary = json.loads(proc.stdout)
            self.assertEqual(summary["samples"], 2)
            with open(obs_file, encoding="utf-8") as handle:
                merged = json.load(handle)["observations"]
            keys = {(o["kind"], o["id"]) for o in merged}
            self.assertEqual(keys, {("lane", "lane-1"),
                                    ("resource", "ci-host")})
            snap = os.path.join(tmp, "snap.json")
            proc = subprocess.run(
                [sys.executable, str(ROOT / "bin" / "guardian_observe.py"),
                 "observe", "--input", obs_file, "--snapshot", snap,
                 "--warn-pct", "1", "--crit-pct", "2"],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            with open(snap, encoding="utf-8") as handle:
                snapshot = json.load(handle)
            self.assertEqual(snapshot["thresholds"]["resource_warn_pct"], 1)
            self.assertEqual(snapshot["thresholds"]["resource_crit_pct"], 2)


if __name__ == "__main__":
    unittest.main()
