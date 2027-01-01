#!/usr/bin/env python3
"""Guardian stage 8: real host resource sampler + collector (M49, #351).

Slice 1 (#352) added the single-shot sampler; slice 2 (#354) adds the
bounded periodic collector and observation-file merging so sampled
resource observations join the existing observe/admission chain
without replacing other subjects.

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
import math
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
# Bounded periodic collection (slice 2): every knob is clamped, the
# loop is explicit and finite, and nothing here daemonizes. The total
# span cap bounds (samples - 1) * interval even when both individual
# knobs sit at their maxima.
DEFAULT_INTERVAL_S = 60.0
MAX_INTERVAL_S = 3600.0
DEFAULT_MAX_SAMPLES = 1
MAX_SAMPLES = 1000
MAX_COLLECT_SPAN_S = 86400.0
MAX_MERGED_OBSERVATIONS = 1000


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


# ---------------------------------------------------------------------------
# Bounded periodic collection + observation merging (slice 2, #354)
# ---------------------------------------------------------------------------

def clamp_interval(value):
    try:
        interval = float(value)
    except (TypeError, ValueError):
        return DEFAULT_INTERVAL_S
    if interval != interval:  # NaN
        return DEFAULT_INTERVAL_S
    return min(max(interval, 0.0), MAX_INTERVAL_S)


def clamp_max_samples(value):
    try:
        count = int(value)
    except (TypeError, ValueError):
        return DEFAULT_MAX_SAMPLES
    return min(max(count, 1), MAX_SAMPLES)


def effective_sample_count(interval, max_samples):
    """Sample count after interval/count/span clamps (always >= 1)."""
    interval = clamp_interval(interval)
    count = clamp_max_samples(max_samples)
    if interval > 0:
        span_cap = int(MAX_COLLECT_SPAN_S // interval) + 1
        count = min(count, span_cap)
    return count


def collect_samples(sample_fn, interval=DEFAULT_INTERVAL_S,
                    max_samples=DEFAULT_MAX_SAMPLES, sleep=None,
                    on_sample=None):
    """Run ``sample_fn`` a bounded number of times; return observations.

    Explicit finite loop: no daemon, no background thread. Sleeps
    ``interval`` (clamped) between samples only, never after the last.
    ``on_sample(observation, index)`` fires after each sample so a
    caller can merge/persist incrementally.
    """
    interval = clamp_interval(interval)
    count = effective_sample_count(interval, max_samples)
    sleep = sleep or time.sleep
    observations = []
    for index in range(count):
        if index:
            sleep(interval)
        observation = sample_fn()
        observations.append(observation)
        if on_sample is not None:
            on_sample(observation, index)
    return observations


def _observation_key(obs):
    if not isinstance(obs, dict):
        return None
    kind, subject_id = obs.get("kind"), obs.get("id")
    if not kind or not subject_id:
        return None
    return "%s:%s" % (kind, subject_id)


def _observation_ts(obs):
    return _parse_ts(obs) if isinstance(obs, dict) else None


class ObservationsError(ValueError):
    """Observations file/entry is semantically corrupt (M93).

    Raised instead of silently dropping, coercing, or rewriting the
    malformed record: merging rewrites the whole observations file,
    so a corrupt entry accepted here is persisted back to disk (and
    a duplicate-key or NaN file came back as invalid JSON) while the
    merge reported success. The target file is left byte-identical.
    """


def _bad(field, value, why):
    raise ObservationsError(
        "guardian observations field %r is malformed (%s): %r; "
        "refusing to silently drop or coerce it" % (field, why, value))


def _finite_num(field, value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _bad(field, value, "not a number")
    try:
        number = float(value)
    except OverflowError:
        _bad(field, value, "not finite")
    if not math.isfinite(number):
        _bad(field, value, "not finite")
    return number


def _parse_ts(obs):
    """Parsed ts/observed_at, None only when genuinely absent.

    Mirrors guardian_observe (M86): numeric, numeric-string, and ISO
    timestamps parse; a present-but-unparsable/bool/non-finite value
    raises instead of comparing as 0, which let a stale incoming
    observation displace a fresh stored one (M93).
    """
    if "ts" in obs:
        value = obs["ts"]
    elif "observed_at" in obs:
        value = obs["observed_at"]
    else:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _finite_num("ts", value)
    if isinstance(value, str):
        text = value.strip()
        try:
            return _finite_num("ts", float(text))
        except ValueError:
            pass
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return _finite_num("ts", parsed.timestamp())
        except (ValueError, OverflowError, OSError):
            _bad("ts", value, "unparsable timestamp")
    _bad("ts", value, "not a timestamp")


_RESOURCE_METRICS = ("cpu_pct", "mem_pct", "swap_pct", "disk_pct",
                     "load_pct")


def _validate_entry(obs):
    """Validate one observation entry; return it unchanged.

    Keyless dict entries (no kind, no id) and unknown kinds are
    preserved verbatim -- merging must not destroy records it does
    not understand. But a present kind/id must be a clean string
    (a list kind / dict id merged under a garbage key nobody can
    address), a present ts must parse, and state-deciding fields
    for known kinds mirror guardian_observe's M86 rules.
    """
    if not isinstance(obs, dict):
        _bad("observations[]", obs, "not an object")
    kind = obs.get("kind")
    if "kind" in obs:
        if not isinstance(kind, str) or not kind \
                or kind != kind.strip() or len(kind) > MAX_ID_LEN \
                or any(c == ":" or c.isspace() or ord(c) < 0x20
                       or ord(c) == 0x7F for c in kind):
            _bad("kind", kind, "not a clean kind string")
    if "id" in obs:
        value = obs["id"]
        if not isinstance(value, str) or not value \
                or value != value.strip() or len(value) > MAX_ID_LEN \
                or any(c == ":" or c.isspace() or ord(c) < 0x20
                       or ord(c) == 0x7F for c in value):
            _bad("id", value, "not a clean subject id")
    _parse_ts(obs)
    if "placeholder" in obs and not isinstance(obs["placeholder"], bool):
        _bad("placeholder", obs["placeholder"], "not a boolean")
    if kind == "resource":
        for name in _RESOURCE_METRICS:
            if name in obs:
                if _finite_num(name, obs[name]) < 0:
                    _bad(name, obs[name], "negative percentage")
    elif kind == "reachability":
        if "reachable" in obs and not isinstance(obs["reachable"], bool):
            _bad("reachable", obs["reachable"], "not a boolean")
    elif kind == "lane":
        if "status" in obs:
            status = obs["status"]
            if not isinstance(status, str) or status != status.strip():
                _bad("status", status, "not a clean status string")
    elif kind == "provider":
        if "http_status" in obs:
            value = _finite_num("http_status", obs["http_status"])
            if value != int(value) or not 100 <= value <= 599:
                _bad("http_status", obs["http_status"],
                     "not an HTTP status code")
        if "quota_remaining" in obs:
            _finite_num("quota_remaining", obs["quota_remaining"])
        if "quota_supported" in obs and not isinstance(
                obs["quota_supported"], bool):
            _bad("quota_supported", obs["quota_supported"],
                 "not a boolean")
    return obs


def _validate_entries(entries):
    return [_validate_entry(entry) for entry in entries]


def _strict_json_loads(text, path):
    """json.loads rejecting duplicate keys and NaN/Infinity (M93)."""
    def _object(pairs):
        out = {}
        for key, value in pairs:
            if key in out:
                raise ObservationsError(
                    "guardian observations file %r has duplicate "
                    "key %r; refusing last-wins" % (path, key))
            out[key] = value
        return out

    def _constant(token):
        raise ObservationsError(
            "guardian observations file %r contains %s; not strict "
            "JSON" % (path, token))

    try:
        return json.loads(text, object_pairs_hook=_object,
                          parse_constant=_constant)
    except ObservationsError:
        raise
    except ValueError as error:
        raise ObservationsError(
            "guardian observations file %r is not valid JSON: %s"
            % (path, error))


def merge_observations(existing, new_observations):
    """Merge new observations into an existing payload; return payload.

    ``existing`` may be a list or ``{"observations": [...]}``. Other
    subjects are preserved verbatim (including entries without a
    kind/id key); per ``kind:id`` subject only the freshest
    observation is kept, matching ``guardian_observe`` semantics, so
    repeated collection cannot grow the file without bound. A new
    observation older than the stored one for its subject does not
    displace it. Result is capped at MAX_MERGED_OBSERVATIONS entries
    (freshest subjects win; keyless entries are kept first).
    """
    extra = {}
    if isinstance(existing, dict):
        current = existing.get("observations")
        if current is None:
            current = []
        elif not isinstance(current, list):
            _bad("observations", current, "not a list")
        extra = {k: v for k, v in existing.items()
                 if k != "observations"}
    elif isinstance(existing, list):
        current = existing
    elif existing is None:
        current = []
    else:
        _bad("observations", existing, "not an object or list")
    current = _validate_entries(current)
    incoming = _validate_entries(list(new_observations or []))
    keyless = []
    by_key = {}
    order = []
    for obs in list(current) + incoming:
        key = _observation_key(obs)
        if key is None:
            keyless.append(obs)
            continue
        previous = by_key.get(key)
        if previous is None:
            by_key[key] = obs
            order.append(key)
        elif (_observation_ts(obs) or 0) >= (_observation_ts(previous) or 0):
            by_key[key] = obs
    merged = keyless + [by_key[key] for key in order]
    if len(merged) > MAX_MERGED_OBSERVATIONS:
        merged = merged[:MAX_MERGED_OBSERVATIONS]
    payload = dict(extra)
    payload["observations"] = merged
    return payload


def load_observations_file(path, require_exists=False):
    """Load an observations file; missing file -> empty payload.

    A malformed or semantically corrupt existing file raises
    ObservationsError instead of being silently replaced or
    rewritten: merging must never destroy other subjects' records.
    ``require_exists`` is for merge sources, where a missing file
    is an operator error (typo), not a bootstrap (M93).
    """
    if not os.path.exists(path):
        if require_exists:
            raise ObservationsError(
                "guardian observations source %r does not exist; "
                "refusing to merge nothing" % path)
        return {"observations": []}
    with open(path, encoding="utf-8") as handle:
        payload = _strict_json_loads(handle.read(), path)
    if isinstance(payload, dict) and isinstance(
            payload.get("observations"), list):
        _validate_entries(payload["observations"])
        return payload
    if isinstance(payload, list):
        _validate_entries(payload)
        return {"observations": payload}
    raise ObservationsError(
        "observations file has unexpected shape: %s" % path)


def merge_into_file(path, new_observations):
    """Merge observations into the file at ``path`` atomically."""
    payload = merge_observations(load_observations_file(path),
                                 new_observations)
    _atomic_write_json(path, payload)
    return payload


def _atomic_write_json(path, payload):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".guardian-",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True,
                      allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:  # make the rename itself durable where supported (M82)
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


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
    collect = sub.add_parser(
        "collect", help="bounded periodic collection (no daemon)")
    collect.add_argument("--id", default="local-host",
                         help="subject id (never the hostname)")
    collect.add_argument("--disk-path",
                         help="filesystem to measure (default: cwd)")
    collect.add_argument("--cpu-window", type=float,
                         default=DEFAULT_CPU_WINDOW_S,
                         help="cpu delta window seconds (clamped 0..5)")
    collect.add_argument("--interval", type=float,
                         default=DEFAULT_INTERVAL_S,
                         help="seconds between samples (clamped 0..3600)")
    collect.add_argument("--max-samples", type=int,
                         default=DEFAULT_MAX_SAMPLES,
                         help="sample count cap (clamped 1..1000; total "
                              "span also capped at 86400s)")
    collect.add_argument("--merge-into",
                         help="merge each sample into this observations "
                              "file as it is taken (other subjects "
                              "preserved)")
    collect.add_argument("--out",
                         help="write collected {observations: [...]} here")
    merge = sub.add_parser(
        "merge", help="merge observations from one file into another")
    merge.add_argument("--from", dest="source", required=True,
                       help="source observations JSON")
    merge.add_argument("--into", dest="target", required=True,
                       help="target observations JSON (created if absent; "
                            "other subjects preserved)")
    args = parser.parse_args(argv)
    try:
        return _run(args)
    except (ObservationsError, OSError) as error:
        print(json.dumps({"error": str(error)}, sort_keys=True,
                         allow_nan=False))
        return 2


def _run(args):
    if args.command == "merge":
        source = load_observations_file(args.source,
                                        require_exists=True)
        payload = merge_into_file(args.target, source["observations"])
        print(json.dumps({"merged_into": args.target,
                          "observations": len(payload["observations"])},
                         sort_keys=True, allow_nan=False))
        return 0

    if args.command == "collect":
        interval = clamp_interval(args.interval)
        count = effective_sample_count(interval, args.max_samples)

        def take_sample():
            return sample_host(subject_id=args.id,
                               disk_path=args.disk_path,
                               cpu_window=args.cpu_window)

        def persist(observation, _index):
            if args.merge_into:
                merge_into_file(args.merge_into, [observation])

        observations = collect_samples(
            take_sample, interval=interval, max_samples=count,
            on_sample=persist if args.merge_into else None)
        if args.out:
            _atomic_write_json(args.out, {"observations": observations})
        print(json.dumps(
            {"samples": len(observations), "interval_s": interval,
             "max_samples": count, "merged_into": args.merge_into,
             "observations": observations}, sort_keys=True,
            allow_nan=False))
        return 0

    observation = sample_host(subject_id=args.id,
                              disk_path=args.disk_path,
                              cpu_window=args.cpu_window)
    payload = {"observations": [observation]}
    if args.out:
        _atomic_write_json(args.out, payload)
    print(json.dumps(payload, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
