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


if __name__ == "__main__":
    unittest.main()
