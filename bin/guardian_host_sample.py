#!/usr/bin/env python3
"""Guardian stage 8 slice 1: real host resource sampler (M49, #351/#352).

Produces one ``kind=resource`` observation compatible with
``guardian_observe`` by sampling the local host with the standard
library only. This is the producer the observe/admission chain lacked:
until now every resource observation was hand-fed, so real memory or
disk degradation was invisible to the guardian.

Honesty rules (UNKNOWN is a first-class state):

- A metric that cannot be sampled on this platform, or whose source
  fails, is *omitted* from the observation and recorded under
  ``unavailable`` with a reason. It is never reported as 0 or as free
  capacity; ``guardian_observe`` judges a metric-less observation
  ``unknown``.
- Every sampled metric records its source under ``sources``.
- The subject id is caller-supplied (default ``local-host``); the
  machine hostname is never read or emitted.
- Sampling is bounded: the CPU delta window is clamped, helper
  subprocesses carry a timeout, and nothing here starts a daemon,
  kills work, clears a manual drain, or mutates any configuration.
  This module only observes.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

MAX_CPU_WINDOW_S = 5.0
DEFAULT_CPU_WINDOW_S = 0.25
HELPER_TIMEOUT_S = 2.0
MAX_ID_LEN = 128


# ---------------------------------------------------------------------------
# Pure parsers (unit-testable on every platform)
# ---------------------------------------------------------------------------

def parse_proc_stat_cpu(text):
    """Aggregate ``cpu`` line of /proc/stat -> (total, idle) jiffies.

    idle includes iowait. Returns None when the line is missing or
    malformed.
    """
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0] == "cpu":
            try:
                values = [int(p) for p in parts[1:]]
            except ValueError:
                return None
            total = sum(values)
            idle = values[3] + (values[4] if len(values) > 4 else 0)
            return total, idle
    return None


def cpu_pct_between(first, second):
    """Busy percentage between two (total, idle) samples, or None."""
    if not first or not second:
        return None
    total_delta = second[0] - first[0]
    idle_delta = second[1] - first[1]
    if total_delta <= 0 or idle_delta < 0 or idle_delta > total_delta:
        return None
    return round(100.0 * (1.0 - idle_delta / total_delta), 2)


def parse_meminfo(text):
    """``/proc/meminfo`` -> {key: kB int}. Malformed lines are skipped."""
    out = {}
    for line in (text or "").splitlines():
        key, sep, rest = line.partition(":")
        if not sep:
            continue
        fields = rest.split()
        if not fields:
            continue
        try:
            out[key.strip()] = int(fields[0])
        except ValueError:
            continue
    return out


def mem_swap_pct_from_meminfo(info):
    """(mem_pct, swap_pct, unavailable_reasons) from parsed meminfo.

    mem uses MemAvailable when present (kernel estimate of allocatable
    memory), else MemFree+Buffers+Cached. A host with no swap reports
    swap as unavailable, not 0%: absence of swap is not evidence of
    zero memory pressure.
    """
    reasons = {}
    mem_pct = None
    total = info.get("MemTotal")
    if total and total > 0:
        available = info.get("MemAvailable")
        if available is None:
            available = sum(info.get(k, 0)
                            for k in ("MemFree", "Buffers", "Cached"))
        mem_pct = round(100.0 * (1.0 - available / total), 2)
    else:
        reasons["mem_pct"] = "MemTotal missing from /proc/meminfo"
    swap_pct = None
    swap_total = info.get("SwapTotal")
    if swap_total and swap_total > 0:
        swap_free = info.get("SwapFree", 0)
        swap_pct = round(100.0 * (1.0 - swap_free / swap_total), 2)
    elif swap_total == 0:
        reasons["swap_pct"] = "no swap configured"
    else:
        reasons["swap_pct"] = "SwapTotal missing from /proc/meminfo"
    return mem_pct, swap_pct, reasons


def parse_vm_stat(text):
    """macOS ``vm_stat`` output -> (page_size, {label: pages})."""
    page_size = None
    pages = {}
    for line in (text or "").splitlines():
        if "page size of" in line:
            for token in line.replace("(", " ").split():
                if token.isdigit():
                    page_size = int(token)
                    break
            continue
        label, sep, rest = line.partition(":")
        if not sep:
            continue
        value = rest.strip().rstrip(".")
        try:
            pages[label.strip()] = int(value)
        except ValueError:
            continue
    return page_size, pages


def mem_pct_from_vm_stat(text, memsize_bytes):
    """Used-memory percentage from vm_stat text + hw.memsize, or None.

    Used = active + wired + compressor-occupied pages. Inactive pages
    are reclaimable and excluded, mirroring MemAvailable semantics.
    """
    if not memsize_bytes or memsize_bytes <= 0:
        return None
    page_size, pages = parse_vm_stat(text)
    if not page_size:
        return None
    used_pages = sum(pages.get(k, 0) for k in (
        "Pages active", "Pages wired down",
        "Pages occupied by compressor"))
    if used_pages <= 0:
        return None
    return round(100.0 * used_pages * page_size / memsize_bytes, 2)


def load_pct(load1, cpu_count):
    """1-minute load as a percentage of CPU count (may exceed 100)."""
    if load1 is None or not cpu_count or cpu_count <= 0:
        return None
    return round(100.0 * float(load1) / cpu_count, 2)


def disk_pct(total, used):
    if not total or total <= 0 or used is None or used < 0:
        return None
    return round(100.0 * used / total, 2)


def clamp_cpu_window(value):
    try:
        window = float(value)
    except (TypeError, ValueError):
        return DEFAULT_CPU_WINDOW_S
    if window != window:  # NaN
        return DEFAULT_CPU_WINDOW_S
    return min(max(window, 0.0), MAX_CPU_WINDOW_S)


# ---------------------------------------------------------------------------
# Sampling (injectable I/O for tests; defaults read the real host)
# ---------------------------------------------------------------------------

def _read_text(path):
    with open(path, "r", encoding="utf-8", errors="replace") as handle:
        return handle.read()


def _run_helper(argv):
    proc = subprocess.run(argv, capture_output=True, text=True,
                          timeout=HELPER_TIMEOUT_S)
    if proc.returncode != 0:
        raise OSError("%s exited %d" % (argv[0], proc.returncode))
    return proc.stdout


def _windows_mem_pct():
    import ctypes

    class MemoryStatusEx(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

    status = MemoryStatusEx()
    status.dwLength = ctypes.sizeof(MemoryStatusEx)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(
            ctypes.byref(status)):
        raise OSError("GlobalMemoryStatusEx failed")
    return float(status.dwMemoryLoad)


def sample_host(subject_id="local-host", disk_path=None,
                cpu_window=DEFAULT_CPU_WINDOW_S, now=None,
                platform=None, io=None):
    """Sample the local host once; returns a resource observation dict.

    ``io`` optionally overrides host reads for tests: keys ``read_text``,
    ``loadavg``, ``cpu_count``, ``disk_usage``, ``run_helper``,
    ``sleep``, ``windows_mem_pct``.
    """
    io = io or {}
    read_text = io.get("read_text", _read_text)
    get_loadavg = io.get("loadavg", getattr(os, "getloadavg", None))
    cpu_count = io.get("cpu_count", os.cpu_count)
    get_disk_usage = io.get("disk_usage", shutil.disk_usage)
    run_helper = io.get("run_helper", _run_helper)
    sleep = io.get("sleep", time.sleep)
    plat = platform or sys.platform
    window = clamp_cpu_window(cpu_window)
    if now is None:
        now = datetime.now(timezone.utc).timestamp()

    metrics = {}
    sources = {}
    unavailable = {}

    # CPU + memory/swap: platform-specific sources.
    if plat.startswith("linux"):
        if window <= 0:
            unavailable["cpu_pct"] = "cpu window is 0 (delta required)"
        else:
            try:
                first = parse_proc_stat_cpu(read_text("/proc/stat"))
                sleep(window)
                second = parse_proc_stat_cpu(read_text("/proc/stat"))
                pct = cpu_pct_between(first, second)
                if pct is None:
                    unavailable["cpu_pct"] = "unparsable /proc/stat delta"
                else:
                    metrics["cpu_pct"] = pct
                    sources["cpu_pct"] = "/proc/stat delta %.2fs" % window
            except OSError as error:
                unavailable["cpu_pct"] = "/proc/stat unreadable: %s" % error
        try:
            info = parse_meminfo(read_text("/proc/meminfo"))
            mem_pct, swap_pct, reasons = mem_swap_pct_from_meminfo(info)
            if mem_pct is not None:
                metrics["mem_pct"] = mem_pct
                sources["mem_pct"] = "/proc/meminfo MemAvailable"
            if swap_pct is not None:
                metrics["swap_pct"] = swap_pct
                sources["swap_pct"] = "/proc/meminfo SwapFree"
            unavailable.update(reasons)
        except OSError as error:
            unavailable["mem_pct"] = "/proc/meminfo unreadable: %s" % error
            unavailable["swap_pct"] = unavailable["mem_pct"]
    elif plat == "darwin":
        unavailable["cpu_pct"] = "no stdlib cpu counter on darwin"
        unavailable["swap_pct"] = "swap not sampled on darwin"
        try:
            memsize = int(run_helper(
                ["sysctl", "-n", "hw.memsize"]).strip())
            pct = mem_pct_from_vm_stat(run_helper(["vm_stat"]), memsize)
            if pct is None:
                unavailable["mem_pct"] = "unparsable vm_stat output"
            else:
                metrics["mem_pct"] = pct
                sources["mem_pct"] = "vm_stat + hw.memsize"
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            unavailable["mem_pct"] = "vm_stat/sysctl failed: %s" % error
    elif plat.startswith("win"):
        unavailable["cpu_pct"] = "no stdlib cpu counter on windows"
        unavailable["swap_pct"] = "swap not sampled on windows"
        try:
            metrics["mem_pct"] = round(
                float(io.get("windows_mem_pct", _windows_mem_pct)()), 2)
            sources["mem_pct"] = "GlobalMemoryStatusEx"
        except Exception as error:  # ctypes/platform variance
            unavailable["mem_pct"] = "memory status failed: %s" % error
    else:
        for metric in ("cpu_pct", "mem_pct", "swap_pct"):
            unavailable[metric] = "unsupported platform %s" % plat

    # Load: POSIX getloadavg; unavailable on Windows.
    try:
        if get_loadavg is None:
            raise OSError("getloadavg unsupported")
        pct = load_pct(get_loadavg()[0], cpu_count())
        if pct is None:
            unavailable["load_pct"] = "cpu count unknown"
        else:
            metrics["load_pct"] = pct
            sources["load_pct"] = "getloadavg[0]/cpu_count"
    except (OSError, IndexError, TypeError) as error:
        unavailable["load_pct"] = "loadavg unavailable: %s" % error

    # Disk: usage of the filesystem holding disk_path (default cwd).
    path = disk_path or os.getcwd()
    try:
        usage = get_disk_usage(path)
        pct = disk_pct(usage.total, usage.used)
        if pct is None:
            unavailable["disk_pct"] = "disk usage total unknown"
        else:
            metrics["disk_pct"] = pct
            sources["disk_pct"] = "disk_usage"
    except OSError as error:
        unavailable["disk_pct"] = "disk_usage failed: %s" % error

    observation = {
        "kind": "resource",
        "id": str(subject_id)[:MAX_ID_LEN] or "local-host",
        "ts": now,
        "sources": sources,
        "unavailable": unavailable,
    }
    observation.update(metrics)
    return observation


def _atomic_write_json(path, payload):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".guardian-",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="guardian_host_sample",
        description="Sample real host resources into a guardian "
                    "resource observation (M49). Observe-only.")
    sub = parser.add_subparsers(dest="command", required=True)
    sample = sub.add_parser("sample", help="sample the local host once")
    sample.add_argument("--id", default="local-host",
                        help="subject id (never the hostname)")
    sample.add_argument("--disk-path",
                        help="filesystem to measure (default: cwd)")
    sample.add_argument("--cpu-window", type=float,
                        default=DEFAULT_CPU_WINDOW_S,
                        help="cpu delta window seconds (clamped 0..5)")
    sample.add_argument("--out",
                        help="write {observations: [...]} JSON here "
                             "(guardian_observe --input compatible)")
    args = parser.parse_args(argv)

    observation = sample_host(subject_id=args.id,
                              disk_path=args.disk_path,
                              cpu_window=args.cpu_window)
    payload = {"observations": [observation]}
    if args.out:
        _atomic_write_json(args.out, payload)
    print(json.dumps(payload, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
