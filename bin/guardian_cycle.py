#!/usr/bin/env python3
"""Guardian stage 12: single-cycle pipeline (M53, #372/#373).

One bounded cycle runs the producer chain that used to be four manual
CLI invocations, in order:

1. ``sample``    -- real host sample (``guardian_host_sample``)
2. ``inventory`` -- subject discovery + placeholder merge
   (``guardian_inventory``); the fresh sample is merged into the
   persisted observations first, so discovered-but-unobserved
   subjects join as ``unknown`` placeholders, never as capacity
3. ``observe``   -- snapshot aggregation (``guardian_observe``) with
   manual drains read-only
4. ``admission`` -- one decision per configured subject
   (``guardian_admission``), threading the persisted admission state

State directory layout (``--state-dir``)::

    snapshot.json          latest good guardian-observe snapshot
    inventory.json         latest guardian-inventory discovery
    observations.json      merged observations (sample + placeholders)
    admission-state.json   persisted guardian-admission state
    report.json            latest cycle report (guardian-cycle/1)
    cycle.lock             overlap lock {pid, started_at, token}
    drains.json            default manual-drain file (read-only here)

Safety semantics:

- Bounded: ``--once`` (the default) runs one cycle;
  ``--interval`` + ``--max-cycles`` runs a finite loop. An interval
  without a max-cycles cap is refused -- there is no resident
  unbounded mode. Interval, cycle count and total span are clamped
  like the M49/M51 loops.
- No overlap: the lock is held for the whole run. A second run on
  the same state directory fails loud (exit 4) and writes nothing.
  A lock whose pid is dead, or older than the stale bound (pid
  reuse), is reclaimed; an unparsable lock is reclaimed only once
  it is stale by mtime, so a half-written live lock is never stolen.
- Atomic + fail-closed: every stage computes in memory first. Only
  a fully successful cycle persists observations / inventory /
  admission state / snapshot (temp file + ``os.replace`` each,
  snapshot last). Any stage failure -- exception or stage-timeout
  overrun -- leaves the previous good snapshot byte-identical,
  writes a report naming the failed stage and reason, and exits
  nonzero. The stage timeout is enforced at stage boundaries (and
  passed to inventory discovery as its deadline); a stage that
  never returns cannot be preempted in-process, but the sampler's
  helper subprocesses carry their own timeout.
- Manual drains are read-only passthrough: never cleared, and
  nothing here dispatches work or kills in-flight work. Admission
  decisions only gate *new* assignments, as in stage 2.

Exit codes: 0 cycle(s) completed (a ``pause_new`` decision is a
valid outcome, carried in the report), 1 stage failure, 2 usage /
configuration error, 4 lock held by a live cycle.

Stdlib only, opt-in, no network, no LLM. No existing subcommand
signature, CLI name, bin path, ``OPENSWARM_*`` variable or SKILL
contract changes. Reports carry no file paths.
"""

import argparse
import importlib.util
import json
import math
import os
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone

SCHEMA_REPORT = "guardian-cycle/1"
SCHEMA_RUN = "guardian-cycle-run/1"

SNAPSHOT_NAME = "snapshot.json"
INVENTORY_NAME = "inventory.json"
OBSERVATIONS_NAME = "observations.json"
ADMISSION_STATE_NAME = "admission-state.json"
REPORT_NAME = "report.json"
LOCK_NAME = "cycle.lock"
DRAINS_NAME = "drains.json"

DEFAULT_INTERVAL_S = 60.0
MAX_INTERVAL_S = 3600.0
MAX_CYCLES = 1000
MAX_SPAN_S = 86400.0
DEFAULT_STAGE_TIMEOUT_S = 30.0
MAX_STAGE_TIMEOUT_S = 3600.0
# Longer than any clamped run span, so a live holder is never
# reclaimed; only a dead pid or a lock older than this (pid reuse /
# crashed holder that never released) is.
LOCK_STALE_AFTER_S = MAX_SPAN_S + MAX_STAGE_TIMEOUT_S
MAX_SUBJECTS = 1000
MAX_ERROR_LEN = 500


def _load_sibling(name):
    """Load a sibling guardian module by path (openswarm pattern).

    Works both as ``python bin/guardian_cycle.py`` and when this file
    is imported by path from tests, where ``bin/`` is not on
    ``sys.path``.
    """
    module = sys.modules.get(name)
    if module is not None:
        return module
    path = os.path.join(os.path.dirname(os.path.realpath(__file__)),
                        name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError("cannot load guardian helper from %s" % path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


host_sample = _load_sibling("guardian_host_sample")
inventory_mod = _load_sibling("guardian_inventory")
observe_mod = _load_sibling("guardian_observe")
admission_mod = _load_sibling("guardian_admission")


class LockHeldError(RuntimeError):
    """A live cycle already holds this state directory's lock."""


class StageTimeoutError(RuntimeError):
    """A stage exceeded its --stage-timeout budget."""


# ---------------------------------------------------------------------------
# Clamps + loop validation
# ---------------------------------------------------------------------------

def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(value)


def clamp_interval(value):
    if not _finite(value):
        return DEFAULT_INTERVAL_S
    return min(max(float(value), 0.0), MAX_INTERVAL_S)


def clamp_max_cycles(value):
    if not _finite(value):
        return 1
    return min(max(int(value), 1), MAX_CYCLES)


def clamp_stage_timeout(value):
    if not _finite(value) or value <= 0:
        return DEFAULT_STAGE_TIMEOUT_S
    return min(float(value), MAX_STAGE_TIMEOUT_S)


def effective_cycle_count(interval, max_cycles):
    """Cycle count after interval/count/span clamps (always >= 1)."""
    interval = clamp_interval(interval)
    count = clamp_max_cycles(max_cycles)
    if interval > 0:
        count = min(count, int(MAX_SPAN_S // interval) + 1)
    return count


def validate_loop(once, interval, max_cycles):
    """Resolve loop args to (interval, count) or raise ValueError.

    ``--interval`` without ``--max-cycles`` is an unbounded loop and
    is refused; ``--once`` conflicts with a multi-cycle loop.
    """
    if interval is not None and max_cycles is None:
        raise ValueError(
            "--interval requires --max-cycles: unbounded loops are "
            "refused (use --once for a single cycle)")
    if once and (interval is not None
                 or (max_cycles is not None and max_cycles > 1)):
        raise ValueError("--once conflicts with --interval/--max-cycles")
    if max_cycles is None:
        return 0.0, 1
    interval = clamp_interval(
        DEFAULT_INTERVAL_S if interval is None else interval)
    return interval, effective_cycle_count(interval, max_cycles)


def validate_subjects(subjects):
    """Deduplicated valid ``kind:id`` keys, or raise ValueError."""
    valid, seen = [], set()
    for subject in subjects or []:
        if inventory_mod._valid_subject_key(subject) is None:
            raise ValueError(
                "invalid subject %r (want kind:id, kind one of %s)"
                % (subject, "/".join(observe_mod.KINDS)))
        if subject not in seen:
            seen.add(subject)
            valid.append(subject)
    if len(valid) > MAX_SUBJECTS:
        raise ValueError("too many subjects (max %d)" % MAX_SUBJECTS)
    return valid


# ---------------------------------------------------------------------------
# Atomic write + lock
# ---------------------------------------------------------------------------

def atomic_write_json(path, payload):
    """Temp file in the same directory + os.replace; no half files."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".guardian-cycle-",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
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


def _pid_alive(pid):
    """True if ``pid`` is a live process (never signals it)."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if sys.platform.startswith("win"):
        # os.kill(pid, 0) would terminate the process on Windows;
        # query the exit code instead.
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                if not kernel32.GetExitCodeProcess(
                        handle, ctypes.byref(code)):
                    return False
                return code.value == 259  # STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return True  # cannot tell: fail closed, treat as held
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def acquire_lock(lock_path, now=None, pid_alive=None,
                 stale_after=LOCK_STALE_AFTER_S):
    """Create the lock or raise LockHeldError; returns the token.

    A lock left by a dead pid, or older than ``stale_after`` seconds,
    is reclaimed. Reclaim is race-safe: the file is unlinked and
    re-created with O_EXCL, so two reclaimers cannot both win.
    """
    if now is None:
        now = datetime.now(timezone.utc).timestamp()
    pid_alive = pid_alive or _pid_alive
    directory = os.path.dirname(os.path.abspath(lock_path))
    os.makedirs(directory, exist_ok=True)
    token = uuid.uuid4().hex
    payload = json.dumps({"pid": os.getpid(), "started_at": now,
                          "token": token}, sort_keys=True) + "\n"
    for _attempt in range(3):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            holder, stale = _lock_holder(lock_path, now, pid_alive,
                                         stale_after)
            if not stale:
                raise LockHeldError(
                    "guardian cycle already running for this state "
                    "directory (lock held by pid %s); refusing to "
                    "overlap" % (holder if holder is not None
                                  else "unknown"))
            try:
                os.unlink(lock_path)
            except FileNotFoundError:
                pass
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        return token
    raise LockHeldError("guardian cycle lock is contended; "
                        "refusing to overlap")


def _lock_holder(lock_path, now, pid_alive, stale_after):
    """(holder_pid, is_stale) for an existing lock file."""
    try:
        with open(lock_path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        data = None
    if not isinstance(data, dict):
        # Half-written or corrupt: reclaim only once stale by mtime,
        # so a live holder mid-write is never stolen from.
        try:
            age = now - os.path.getmtime(lock_path)
        except OSError:
            return None, True
        return None, age > stale_after
    pid = data.get("pid")
    started = data.get("started_at")
    if _finite(started) and now - float(started) > stale_after:
        return pid, True
    if not pid_alive(pid):
        return pid, True
    return pid, False


def release_lock(lock_path, token):
    """Remove the lock only if it is still ours (token match)."""
    try:
        with open(lock_path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return
    if isinstance(data, dict) and data.get("token") == token:
        try:
            os.unlink(lock_path)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# One cycle
# ---------------------------------------------------------------------------

def _error_text(error):
    return ("%s: %s" % (type(error).__name__, error))[:MAX_ERROR_LEN]


def _load_admission_state(path):
    """Strict load: a corrupt state must not silently reset pauses."""
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("admission state is not a JSON object")
    return data


def _run_cycle_locked(state_dir, subjects, policy, drains_path, host_id,
                      disk_path, cpu_window, thresholds, sources,
                      max_subjects, stage_timeout, cycle_now,
                      monotonic_fn, sample_fn, cycle_index):
    paths = {name: os.path.join(state_dir, name) for name in
             (SNAPSHOT_NAME, INVENTORY_NAME, OBSERVATIONS_NAME,
              ADMISSION_STATE_NAME, REPORT_NAME)}
    stages = []
    report = {
        "schema": SCHEMA_REPORT,
        "cycle_index": cycle_index,
        "started_at": cycle_now,
        "status": "failed",
        "failed_stage": None,
        "error": None,
        "subjects": list(subjects),
        "stages": stages,
        "snapshot": None,
        "decisions": [],
        "decision_counts": {"allow": 0, "pause_new": 0},
        "drains": [],
    }
    started_mono = monotonic_fn()

    def run_stage(name, fn):
        stage = {"name": name, "status": "failed", "duration_s": None,
                 "counts": {}}
        stages.append(stage)
        stage_start = monotonic_fn()
        try:
            result, counts = fn()
        except BaseException as error:
            stage["duration_s"] = round(monotonic_fn() - stage_start, 6)
            stage["error"] = _error_text(error)
            raise
        stage["duration_s"] = round(monotonic_fn() - stage_start, 6)
        stage["counts"] = counts
        if stage["duration_s"] > stage_timeout:
            error = StageTimeoutError(
                "stage %s took %.3fs, exceeding --stage-timeout %.3fs"
                % (name, stage["duration_s"], stage_timeout))
            stage["error"] = _error_text(error)
            raise error
        stage["status"] = "ok"
        return result

    try:
        # 1. Sample the real host (injectable for tests).
        def do_sample():
            observation = sample_fn(subject_id=host_id,
                                    disk_path=disk_path,
                                    cpu_window=cpu_window, now=cycle_now)
            if not isinstance(observation, dict) \
                    or observation.get("kind") != "resource":
                raise ValueError("host sample is not a resource "
                                 "observation")
            metrics = [m for m in observe_mod.RESOURCE_METRICS
                       if isinstance(observation.get(m), (int, float))]
            return observation, {
                "subject": "resource:%s" % observation.get("id"),
                "metrics_sampled": len(metrics),
                "metrics_unavailable":
                    len(observation.get("unavailable") or {}),
            }
        observation = run_stage("sample", do_sample)

        # 2. Inventory discovery + merge placeholders (in memory).
        def do_inventory():
            existing = host_sample.load_observations_file(
                paths[OBSERVATIONS_NAME])
            merged = host_sample.merge_observations(existing,
                                                    [observation])
            cycle_sources = list(sources or [])
            if os.path.exists(paths[OBSERVATIONS_NAME]):
                cycle_sources.append(
                    {"type": "observations",
                     "path": paths[OBSERVATIONS_NAME]})
            if drains_path and os.path.exists(drains_path):
                cycle_sources.append({"type": "drains",
                                      "path": drains_path})
            declared = list(subjects)
            host_key = "resource:%s" % host_id
            if host_key not in declared:
                declared.append(host_key)
            cycle_sources.append({"type": "declared",
                                  "subjects": declared})
            inventory = inventory_mod.discover(
                cycle_sources, max_subjects=max_subjects,
                deadline_s=min(stage_timeout,
                               inventory_mod.MAX_DEADLINE_S),
                now=cycle_now)
            payload, merge_report = inventory_mod.merge_placeholders(
                inventory_mod.subject_keys(inventory), merged)
            counts = {
                "subjects_discovered": len(inventory["subjects"]),
                "complete": inventory["complete"],
                "placeholders_added":
                    merge_report["placeholders_added"],
                "already_observed": merge_report["already_observed"],
                "total_observations":
                    merge_report["total_observations"],
            }
            return (inventory, payload), counts
        inventory, observations_payload = run_stage("inventory",
                                                    do_inventory)

        # 3. Observe -> snapshot (drains read-only, never cleared).
        def do_observe():
            drains = observe_mod.load_drains(drains_path)
            snapshot = observe_mod.evaluate(
                observations_payload.get("observations") or [],
                now=cycle_now, thresholds=thresholds, drains=drains)
            counts = {"subjects": len(snapshot["subjects"]),
                      "overall": snapshot["overall"],
                      "counts": snapshot["counts"],
                      "drains": len(drains)}
            return (snapshot, drains), counts
        snapshot, drains = run_stage("observe", do_observe)
        report["drains"] = list(drains)

        # 4. Admission decision per configured subject.
        def do_admission():
            state = _load_admission_state(paths[ADMISSION_STATE_NAME])
            decisions = []
            for subject in subjects:
                decision, state = admission_mod.decide(
                    snapshot, subject, state=state, policy=policy,
                    now=cycle_now)
                decisions.append({
                    "subject": subject,
                    "decision": decision["decision"],
                    "reason": "; ".join(decision.get("reasons") or []),
                    "reasons": decision.get("reasons") or [],
                    "snapshot_state": decision.get("snapshot_state"),
                    "effective_state": decision.get("effective_state"),
                    "snapshot_freshness":
                        decision.get("snapshot_freshness"),
                })
            counts = {"decisions": len(decisions),
                      "allow": sum(1 for d in decisions
                                   if d["decision"] == "allow"),
                      "pause_new": sum(1 for d in decisions
                                       if d["decision"] == "pause_new")}
            return (decisions, state), counts
        decisions, admission_state = run_stage("admission", do_admission)
        report["decisions"] = decisions
        for decision in decisions:
            report["decision_counts"][decision["decision"]] = \
                report["decision_counts"].get(decision["decision"], 0) + 1

        # 5. Persist: only a fully successful cycle writes state,
        # snapshot last so a persist failure keeps the old snapshot.
        def do_persist():
            written = []
            for name, payload in (
                    (OBSERVATIONS_NAME, observations_payload),
                    (INVENTORY_NAME, inventory),
                    (ADMISSION_STATE_NAME, admission_state),
                    (SNAPSHOT_NAME, snapshot)):
                atomic_write_json(paths[name], payload)
                written.append(name)
            return written, {"files_written": written}
        run_stage("persist", do_persist)

        generated_at = snapshot.get("generated_at")
        age = (cycle_now - generated_at
               if _finite(generated_at) else None)
        freshness = decisions[0]["snapshot_freshness"] if decisions \
            else None
        report["snapshot"] = {
            "generated_at": generated_at,
            "age_seconds": age,
            "freshness": freshness,
            "overall": snapshot.get("overall"),
            "counts": snapshot.get("counts"),
            "subjects": len(snapshot.get("subjects") or []),
            "drains": snapshot.get("drains") or [],
        }
        report["status"] = "ok"
    except BaseException as error:  # stage failure: fail closed
        failed = stages[-1] if stages else {"name": "unknown"}
        report["failed_stage"] = failed["name"]
        report["error"] = failed.get("error") or _error_text(error)
        if isinstance(error, (KeyboardInterrupt, SystemExit)):
            report["finished_at"] = cycle_now
            report["duration_s"] = round(monotonic_fn() - started_mono, 6)
            _write_report(paths[REPORT_NAME], report)
            raise
    report["finished_at"] = cycle_now
    report["duration_s"] = round(monotonic_fn() - started_mono, 6)
    _write_report(paths[REPORT_NAME], report)
    return report


def _write_report(path, report):
    """Persist the report; a write failure fails the cycle loudly."""
    try:
        atomic_write_json(path, report)
    except BaseException as error:
        report["status"] = "failed"
        report["failed_stage"] = report["failed_stage"] or "report"
        report["error"] = report["error"] or _error_text(error)


def _prepare(state_dir, subjects, host_id):
    os.makedirs(state_dir, exist_ok=True)
    subjects = validate_subjects(subjects)
    if not subjects:
        subjects = ["resource:%s" % host_id]
    return subjects


def run_cycle(state_dir, subjects=None, policy=None, drains_path=None,
              host_id="local-host", disk_path=None,
              cpu_window=host_sample.DEFAULT_CPU_WINDOW_S,
              thresholds=None, sources=None,
              max_subjects=inventory_mod.MAX_SUBJECTS,
              stage_timeout=DEFAULT_STAGE_TIMEOUT_S, now=None,
              now_fn=None, monotonic_fn=None, sample_fn=None,
              pid_alive_fn=None, cycle_index=0):
    """Run one cycle under the lock; returns the cycle report dict.

    Stage failures are reported (``status: "failed"``), not raised;
    :class:`LockHeldError` and subject validation errors raise.
    """
    subjects = _prepare(state_dir, subjects, host_id)
    if drains_path is None:
        drains_path = os.path.join(state_dir, DRAINS_NAME)
    cycle_now = now if now is not None else (
        now_fn() if now_fn else datetime.now(timezone.utc).timestamp())
    lock_path = os.path.join(state_dir, LOCK_NAME)
    token = acquire_lock(lock_path, now=cycle_now, pid_alive=pid_alive_fn)
    try:
        return _run_cycle_locked(
            state_dir, subjects, policy, drains_path, host_id, disk_path,
            cpu_window, thresholds, sources, max_subjects,
            clamp_stage_timeout(stage_timeout), cycle_now,
            monotonic_fn or time.monotonic,
            sample_fn or host_sample.sample_host, cycle_index)
    finally:
        release_lock(lock_path, token)


def run_cycles(state_dir, interval=0.0, max_cycles=1, sleep_fn=None,
               now=None, now_fn=None, **cycle_kwargs):
    """Run a bounded loop under one lock; returns the report list.

    Stops at the first failed cycle (fail loud, never spin on a
    broken pipeline). ``now`` is the base epoch for cycle 0; later
    cycles advance by ``interval`` (replay/testing), otherwise each
    cycle reads ``now_fn`` / the wall clock.
    """
    host_id = cycle_kwargs.get("host_id", "local-host")
    subjects = _prepare(state_dir, cycle_kwargs.pop("subjects", None),
                        host_id)
    drains_path = cycle_kwargs.pop("drains_path", None) or \
        os.path.join(state_dir, DRAINS_NAME)
    stage_timeout = clamp_stage_timeout(
        cycle_kwargs.pop("stage_timeout", DEFAULT_STAGE_TIMEOUT_S))
    monotonic_fn = cycle_kwargs.pop("monotonic_fn", None) \
        or time.monotonic
    sample_fn = cycle_kwargs.pop("sample_fn", None) \
        or host_sample.sample_host
    pid_alive_fn = cycle_kwargs.pop("pid_alive_fn", None)
    interval = clamp_interval(interval)
    count = effective_cycle_count(interval, max_cycles)
    sleep_fn = sleep_fn or time.sleep
    base_now = now if now is not None else (
        now_fn() if now_fn else datetime.now(timezone.utc).timestamp())
    lock_path = os.path.join(state_dir, LOCK_NAME)
    token = acquire_lock(lock_path, now=base_now, pid_alive=pid_alive_fn)
    reports = []
    try:
        for index in range(count):
            if index:
                sleep_fn(interval)
            if now is not None:
                cycle_now = base_now + index * interval
            elif now_fn:
                cycle_now = now_fn()
            else:
                cycle_now = datetime.now(timezone.utc).timestamp()
            report = _run_cycle_locked(
                state_dir, subjects, cycle_kwargs.get("policy"),
                drains_path, host_id, cycle_kwargs.get("disk_path"),
                cycle_kwargs.get(
                    "cpu_window", host_sample.DEFAULT_CPU_WINDOW_S),
                cycle_kwargs.get("thresholds"),
                cycle_kwargs.get("sources"),
                cycle_kwargs.get("max_subjects",
                                 inventory_mod.MAX_SUBJECTS),
                stage_timeout, cycle_now, monotonic_fn, sample_fn, index)
            reports.append(report)
            if report["status"] != "ok":
                break
        return reports
    finally:
        release_lock(lock_path, token)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _sources_from_args(args):
    sources = []
    for source_type, paths in (
            ("backends-dir", args.backends_dir),
            ("custom-backends", args.custom_backends),
            ("lanes", args.lanes),
            ("fleet", args.fleet),
            ("state", args.probe_state),
            ("observations", args.observations)):
        for path in paths:
            sources.append({"type": source_type, "path": path})
    return sources


def main(argv=None, sample_fn=None, sleep_fn=None, now_fn=None,
         monotonic_fn=None, pid_alive_fn=None):
    parser = argparse.ArgumentParser(
        prog="guardian_cycle",
        description="Guardian single-cycle pipeline (M53): sample -> "
                    "inventory -> observe -> admission, bounded, "
                    "lock-guarded, atomic, fail-closed. Exit 0 ok "
                    "(pause_new is a valid outcome), 1 stage failure, "
                    "2 usage/config error, 4 lock held.")
    parser.add_argument("--state-dir", required=True,
                        help="state directory holding snapshot.json, "
                             "inventory.json, observations.json, "
                             "admission-state.json, report.json, "
                             "cycle.lock (created if absent)")
    parser.add_argument("--subject", action="append", default=[],
                        help="configured admission subject kind:id "
                             "(repeatable; default resource:<host-id>)")
    parser.add_argument("--policy",
                        help="optional admission policy JSON file")
    parser.add_argument("--drains",
                        help="manual-drain state file, read-only "
                             "(default <state-dir>/drains.json); "
                             "never cleared here")
    parser.add_argument("--host-id", default="local-host",
                        help="sampled resource subject id "
                             "(never the hostname)")
    parser.add_argument("--disk-path",
                        help="filesystem to measure (default: cwd)")
    parser.add_argument("--cpu-window", type=float,
                        default=host_sample.DEFAULT_CPU_WINDOW_S,
                        help="cpu delta window seconds (clamped 0..5)")
    parser.add_argument("--once", action="store_true",
                        help="run a single cycle (the default)")
    parser.add_argument("--interval", type=float,
                        help="seconds between cycles (clamped 0..3600); "
                             "requires --max-cycles")
    parser.add_argument("--max-cycles", type=int,
                        help="cycle cap for the bounded loop "
                             "(clamped 1..1000, span capped at 86400s)")
    parser.add_argument("--stage-timeout", type=float,
                        default=DEFAULT_STAGE_TIMEOUT_S,
                        help="per-stage timeout seconds (clamped, "
                             "default 30); overrun fails the cycle "
                             "and keeps the previous snapshot")
    parser.add_argument("--stale-after", type=float,
                        help="observe freshness window seconds")
    parser.add_argument("--warn-pct", type=float,
                        help="resource warning threshold pct (default 85)")
    parser.add_argument("--crit-pct", type=float,
                        help="resource critical threshold pct (default 95)")
    parser.add_argument("--max-subjects", type=int,
                        default=inventory_mod.MAX_SUBJECTS,
                        help="inventory subject cap (clamped to %d)"
                             % inventory_mod.MAX_SUBJECTS)
    parser.add_argument("--now", type=float,
                        help="epoch seconds override for cycle 0 "
                             "(testing/replay)")
    parser.add_argument("--backends-dir", action="append", default=[],
                        help="inventory source: backend definitions dir")
    parser.add_argument("--custom-backends", action="append", default=[],
                        help='inventory source: {"backends": [{"id": ...}]}')
    parser.add_argument("--lanes", action="append", default=[],
                        help='inventory source: {"lanes": [{"name": ...}]}')
    parser.add_argument("--fleet", action="append", default=[],
                        help='inventory source: {"hosts": [{"name": ...}]}')
    parser.add_argument("--probe-state", action="append", default=[],
                        help="inventory source: probe state JSON "
                             "(top-level provider keys)")
    parser.add_argument("--observations", action="append", default=[],
                        help="inventory source: existing observations "
                             "JSON file")
    args = parser.parse_args(argv)

    try:
        interval, count = validate_loop(args.once, args.interval,
                                        args.max_cycles)
        subjects = validate_subjects(args.subject)
    except ValueError as error:
        print("guardian_cycle: %s" % error, file=sys.stderr)
        return 2

    policy = None
    if args.policy:
        try:
            with open(args.policy, encoding="utf-8") as handle:
                policy = json.load(handle)
            if not isinstance(policy, dict):
                raise ValueError("policy is not a JSON object")
        except (OSError, ValueError) as error:
            print("guardian_cycle: cannot load policy: %s" % error,
                  file=sys.stderr)
            return 2

    thresholds = {}
    if args.stale_after:
        thresholds["stale_after_seconds"] = args.stale_after
    if args.warn_pct:
        thresholds["resource_warn_pct"] = args.warn_pct
    if args.crit_pct:
        thresholds["resource_crit_pct"] = args.crit_pct

    try:
        reports = run_cycles(
            args.state_dir, interval=interval, max_cycles=count,
            sleep_fn=sleep_fn, now=args.now, now_fn=now_fn,
            subjects=subjects, policy=policy, drains_path=args.drains,
            host_id=args.host_id, disk_path=args.disk_path,
            cpu_window=args.cpu_window, thresholds=thresholds,
            sources=_sources_from_args(args),
            max_subjects=args.max_subjects,
            stage_timeout=args.stage_timeout,
            monotonic_fn=monotonic_fn, sample_fn=sample_fn,
            pid_alive_fn=pid_alive_fn)
    except LockHeldError as error:
        print("guardian_cycle: %s" % error, file=sys.stderr)
        return 4
    except ValueError as error:
        print("guardian_cycle: %s" % error, file=sys.stderr)
        return 2

    status = "ok" if reports and all(r["status"] == "ok"
                                      for r in reports) else "failed"
    print(json.dumps({"schema": SCHEMA_RUN, "status": status,
                      "cycles_run": len(reports),
                      "cycles": reports}, sort_keys=True))
    return 0 if status == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
