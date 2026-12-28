#!/usr/bin/env python3
"""Guardian stage 14/15/16: failure fingerprint registry + one-shot
 diagnosis hook (M55, #382/#383/#384), reopen-cooldown flap
 damping (M56, #387/#388) and resolved retention/GC with
 tombstones (M57, #392/#393).

The guardian re-decides the same failure every poll cycle. Without a
durable fingerprint registry, any downstream alerting or (optional,
slice 2) LLM diagnosis would re-fire on every poll -- a notification
storm. This module consumes admission decisions and maintains a
persistent registry of *failure fingerprints* so each distinct
failure is registered once per episode:

- Input: admission decision JSON as produced by
  ``bin/guardian_admission.py`` (``guardian-admission/1``: ``subject``,
  ``decision`` allow/pause_new, ``effective_state``/``snapshot_state``,
  ``reasons`` list). A single decision object, a list of decisions, or
  a cycle report object carrying a ``decisions`` list (the
  ``guardian_cycle.py`` report shape, whose entries carry ``reason``
  plus ``reasons``) are all accepted.
- Only ``pause_new`` subjects are registered. ``allow`` subjects are
  never registered; an ``allow`` for a subject with unresolved
  entries marks them ``resolved`` and closes the episode. If a
  subject appears as both pause_new and allow in one scan, the pause
  wins (fail-closed) and nothing resolves.
- Fingerprint: ``sha256(subject + state + normalized_reason)``
  truncated to 16 hex chars. ``state`` is the decision's
  ``effective_state`` (falling back to ``snapshot_state``, then
  ``unknown``). Reason normalization (the stability contract):
  lower-cased, every run of digits (with optional decimal part)
  collapsed to ``#``, whitespace collapsed, truncated. So volatile
  details -- ages, counts, thresholds, cooldown timestamps embedded
  in admission reasons -- do not mint a new fingerprint each poll,
  while a genuinely different failure mode (different words) does.
- Registry: one JSON file, written atomically (temp file in the same
  directory + ``os.replace`` + fsync, the guardian_cycle pattern).
  Each entry records fingerprint/subject/state/reason (normalized)/
  first_seen/last_seen/seen_count/episode/status
  (unresolved/resolved)/resolved_at plus a ``diagnosis`` placeholder
  (``status: pending``) that slice 2's one-shot hook fills in.
  ``seen_count`` and ``first_seen`` are per-episode: a resolved
  fingerprint that reappears starts ``episode + 1`` with
  ``seen_count`` reset to 1 and a fresh ``pending`` diagnosis.
- Guardrails: a corrupt or unreadable registry fails loud (exit 2)
  and is never silently rebuilt or overwritten -- losing the
  registry would re-fire every diagnosis. Input is bounded
  (subject count cap, field truncation); malformed decision entries
  are counted and skipped, never fatal. Decisions are only read:
  nothing here clears a manual drain, kills in-flight work, or
  changes an admission decision.

Diagnosis hook (slice 2, #384): an optional hook configured as an
argv list (``--diagnosis-hook-json '["prog", "arg"]'``) runs **at
most once per episode** -- when an unresolved entry's diagnosis is
still ``pending`` and the entry is seen in a scan (a brand-new
episode, or a pending entry registered before the hook was
configured). It never re-fires for the same episode, including
after hook failure/timeout; a resolved fingerprint that reappears
is a new episode and may fire once again. Without a configured
hook, pending entries are marked ``skipped`` (terminal for that
episode) and nothing executes: default zero behaviour change.
The hook runs as an argv array, never a shell, with
``{fingerprint}``/``{subject}``/``{episode}`` placeholders substituted
inside single argv elements, a bounded timeout, and the fingerprint
context as JSON on stdin. Only a sha256 digest of the truncated
output is stored (``diagnosis``: status done/failed/timeout/skipped,
ran_at, exit_code, digest); hook output itself is never persisted.
Hook failure/timeout is recorded and never affects registry
persistence or the scan exit code. At-most-once across crashes:
candidate entries are first persisted with ``diagnosis.status =
running``, so a crash mid-hook leaves a terminal ``running`` record
that is never re-fired, rather than a duplicate diagnosis. At most
MAX_HOOK_RUNS_PER_SCAN hooks run per scan; excess candidates stay
``pending`` for the next scan.

Bounded retry (M71 slice 1, #463): opt-in
``--diagnosis-hook-max-attempts`` (with
``--diagnosis-hook-retry-after-scans``, default 1), mirroring the
M70 recovery-audit escalation-hook retry. Without the options the
M55 at-most-once behaviour and the registry/summary shapes are
exactly unchanged. With them, a failed/timed-out/spawn-error
attempt is retried on a later scan where the entry is seen again,
after the retry-after-scans cooldown, until it succeeds (then
deduped as ``done``) or attempts are exhausted (recorded as
``status: exhausted``, visible in the registry and in
``counts.diagnosis_exhausted``, no further firing). The attempt
count is persisted in the pre-hook ``running`` record before the
hook executes, so a crash mid-hook consumes that attempt: a
leftover ``running`` record counts as an interrupted attempt and
can never push the episode past the bound after a restart. A
pre-M71 ``failed``/``timeout`` record (no attempt count) counts as
one attempt already made. Retry options without a hook, a
cooldown without an attempt bound, and non-integer or < 1 values
are configuration errors (exit 2), never silently ignored.

Bounded hook execution (M77 slice 1, #493): the diagnosis hook
(and, via ``run_hook_bounded``, the guardian_cycle escalation
hook) no longer buffers output whole before truncating, and its
timeout bounds the whole process tree -- streaming prefix sinks
keep only the first ``HOOK_OUTPUT_LIMIT_BYTES`` per stream while
counting totals (digest/truncated semantics byte-identical),
POSIX hooks lead their own process group (SIGTERM -> grace ->
SIGKILL on timeout), and a bounded drain grace keeps a
pipe-holding grandchild from stalling the supervisor or
misclassifying a finished hook as timed out. Mirrors the M75
recovery-hook bounds; no shape or default changes.

Reopen cooldown (M56 slice 1, #388): opt-in
``--reopen-cooldown-seconds`` (default 0). With 0, behaviour is
exactly M55: a resolved fingerprint that reappears always starts a
new episode, and no flap fields are written. With a positive
cooldown, a resolved fingerprint that reappears within the window
(``now - resolved_at <= cooldown``) *restores the same episode*
instead of minting a new one: episode number and ``first_seen`` are
unchanged, ``seen_count`` keeps counting, the diagnosis record is
kept as-is and the hook is not re-triggered by the flap scan (a
still-``pending`` diagnosis stays pending for a later repeat scan;
terminal states stay terminal). The flap is recorded by
incrementing ``flap_count`` and setting ``last_flap_at``; the scan
summary carries a ``flap`` list and ``counts.flap`` distinct from
``new``/``repeat`` (present only when a cooldown is configured).
Reappearance after the window starts a new episode as in M55
(episode + 1, ``seen_count`` reset, fresh ``pending`` diagnosis),
with ``flap_count``/``last_flap_at`` retained cumulatively across
episodes. This closes the flapping loophole in the M55 one-shot
guarantee: a subject oscillating pause/allow inside the window
cannot mint a fresh episode (and a fresh diagnosis) per flap.
The cooldown is bounded-validated (finite, 0..MAX_REOPEN_COOLDOWN_S);
illegal values fail loud (exit 2), never silently clamped.
Registries written before M56 (no flap fields) load unchanged;
flap fields are filled in on demand. Malformed flap fields in an
existing registry fail loud like any other corruption.

Cross-process registry lock (M58 slice 1, #398): ``scan_files``
holds an exclusive advisory lock on the sidecar file
``<registry>.lock`` for the whole scan -- load, scan, the
pre-hook ``running`` persist, hook execution and the final
persist -- following the ``bin/openswarm`` ``_flock`` pattern
(``fcntl.flock`` on POSIX, ``msvcrt.locking`` on Windows). Two
concurrent scanners therefore serialize instead of losing each
other's updates (``seen_count`` under-count) or both observing a
``pending`` diagnosis and firing the one-shot hook twice. The
wait is bounded (``--lock-timeout-seconds``, default 10 s): on
timeout the scan fails loud (exit 2) and writes nothing, rather
than proceeding unlocked or blocking a poll cycle forever. The
lock file is created if absent and never deleted (deleting it
would break mutual exclusion for processes already holding the
unlinked inode); it carries no data. Single-process behaviour,
scan output and the registry format are unchanged. A hook must
not itself scan the same registry: it runs under the lock, so a
nested scan would wait out its own lock timeout and fail loud.

Resolved retention/GC (M57 slice 1, #393): opt-in
``--resolved-retention-seconds`` (default 0). With 0, behaviour is
exactly M56: resolved entries are kept forever and no retention
fields are written. The registry otherwise only ever grows -- one
permanent entry per distinct subject/state/reason ever seen, fully
re-validated and rewritten on every scan. With a positive
retention, a resolved entry older than the window
(``now - resolved_at > retention``) is pruned to a compact
*tombstone* (``tombstones[fingerprint]``: episode, flap_count,
last_flap_at, resolved_at, pruned_at) at the end of the scan; the
summary carries a ``pruned`` list and ``counts.pruned`` /
``counts.tombstones_total`` (present only when a retention is
configured, mirroring the M56 flap fields). Unresolved entries are
never pruned, and a resolved entry whose ``resolved_at`` is
missing or non-finite is kept (fail-safe: never guess an age). A
tombstoned fingerprint that reappears starts episode
``tombstone.episode + 1`` with flap history carried over, consumes
the tombstone, and gets a fresh ``pending`` diagnosis -- pruning
never resets episode numbering or re-fires a diagnosis for an
episode already diagnosed. Retention must be strictly greater
than the reopen cooldown: pruning inside the cooldown window
would forget the resolved episode the flap damping needs and
re-open the M55 one-shot bypass, so ``0 < retention <= cooldown``
fails loud (exit 2), never silently adjusted. Tombstones are
capped at MAX_TOMBSTONES (oldest ``pruned_at`` evicted first), so
the registry file stays bounded. Registries written before M57
(no ``tombstones`` key) load unchanged; malformed tombstones fail
loud like any other corruption.

Cycle wiring (M59 slice 1, #403): ``scan_payload`` is the
``scan_files`` core over an in-memory decisions payload (validate
-> registry lock -> load -> scan -> atomic persist), so
``guardian_cycle`` can feed the current cycle's decisions directly
from its opt-in fingerprint stage; ``scan_files`` reads the
decisions file and delegates, behaviour unchanged.

Exit codes: 0 scan completed (pause_new entries are a valid
outcome), 2 usage error / unreadable or corrupt decisions or
registry file.

Stdlib only, opt-in, no network, no LLM. No existing subcommand
signature, CLI name, bin path, ``OPENSWARM_*`` variable or SKILL
contract changes; this is a new standalone entry.
"""

import argparse
import contextlib
try:
    import fcntl
except ImportError:  # Windows: no fcntl; _flock() falls back to msvcrt.
    fcntl = None
    import msvcrt
import hashlib
import json
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone

SCHEMA_REGISTRY = "guardian-fingerprint-registry/1"
SCHEMA_SCAN = "guardian-fingerprint-scan/1"

MAX_SUBJECTS = 1000
MAX_SUBJECT_LEN = 200
MAX_STATE_LEN = 50
MAX_REASON_LEN = 500
FINGERPRINT_LEN = 16
MAX_REOPEN_COOLDOWN_S = 604800.0  # 7 days
MAX_RESOLVED_RETENTION_S = 31536000.0  # 365 days
MAX_TOMBSTONES = 10000
DEFAULT_LOCK_TIMEOUT_S = 10.0
MAX_LOCK_TIMEOUT_S = 3600.0
LOCK_POLL_INTERVAL_S = 0.05
MAX_HOOK_RUNS_PER_SCAN = 20
DEFAULT_HOOK_TIMEOUT_S = 60.0
MAX_HOOK_TIMEOUT_S = 3600.0
HOOK_OUTPUT_LIMIT_BYTES = 8192
# M77 bounded hook execution (mirrors the M75 recovery-hook bounds):
# grace between SIGTERM and SIGKILL to the hook's process group, and
# the bounded drain wait after exit/timeout so a grandchild holding
# the pipes cannot stall or misclassify the hook.
HOOK_KILL_GRACE_S = 2.0
HOOK_DRAIN_GRACE_S = 1.0
_HOOK_READ_CHUNK = 65536
_PLACEHOLDER = re.compile(r"\{([^{}]*)\}")
_ALLOWED_PLACEHOLDERS = ("fingerprint", "subject", "episode")

_DIGITS = re.compile(r"\d+(?:\.\d+)?")
_WHITESPACE = re.compile(r"\s+")


class RegistryError(ValueError):
    """Registry file exists but is corrupt/unreadable: fail loud."""


class RegistryLockTimeout(RegistryError):
    """Registry lock not acquired within the bounded wait.

    Fail loud (exit 2) and write nothing: proceeding unlocked
    would risk lost updates and a duplicate one-shot hook, and
    blocking forever would stall the poll cycle behind a stuck
    or crashed-but-lock-holding peer.
    """


if fcntl is not None:
    LOCK_EX = fcntl.LOCK_EX
    LOCK_NB = fcntl.LOCK_NB
    LOCK_UN = fcntl.LOCK_UN
else:  # pragma: no cover - exercised on Windows only
    LOCK_EX = 0x1
    LOCK_NB = 0x2
    LOCK_UN = 0x4


def _flock(target, op):
    """Exclusive advisory lock on an open file or fd.

    Mirrors ``bin/openswarm``'s ``_flock``: POSIX uses flock(2)
    via fcntl; Windows has no flock, so msvcrt.locking on byte 0
    is the closest equivalent. Non-blocking contention is
    normalised to BlockingIOError on both platforms.
    """
    if fcntl is not None:
        fcntl.flock(target, op)
        return
    fd = target if isinstance(target, int) else target.fileno()  # noqa: F821 - msvcrt imported above
    try:
        os.lseek(fd, 0, os.SEEK_SET)
    except OSError:
        pass
    if op & LOCK_UN:  # pragma: no cover - Windows only
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        return
    try:  # pragma: no cover - Windows only
        msvcrt.locking(
            fd, msvcrt.LK_NBLCK if op & LOCK_NB else msvcrt.LK_LOCK, 1)
    except OSError as exc:
        if op & LOCK_NB:
            raise BlockingIOError(str(exc)) from exc
        raise


def validate_lock_timeout(value):
    """Validated lock wait seconds or raise ValueError.

    ``None`` means the default bounded wait. Illegal values
    (negative, non-finite, non-numeric, beyond the bound) fail
    loud; they are never silently clamped, and there is no
    "wait forever" or "do not lock" setting.
    """
    if value is None:
        return DEFAULT_LOCK_TIMEOUT_S
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(value) or value < 0 \
            or value > MAX_LOCK_TIMEOUT_S:
        raise ValueError(
            "lock timeout must be a number in [0, %g] seconds"
            % MAX_LOCK_TIMEOUT_S)
    return float(value)


@contextlib.contextmanager
def registry_lock(registry_path, timeout_seconds=None):
    """Hold the ``<registry>.lock`` sidecar lock (M58, #398).

    Polls a non-blocking exclusive lock until ``timeout_seconds``
    (default DEFAULT_LOCK_TIMEOUT_S) elapses, then raises
    RegistryLockTimeout without having written anything. The
    lock file is created if absent and never unlinked. The lock
    is released on exit however the body ends; the fd is
    non-inheritable (PEP 446) and hooks run with close_fds, so a
    hook child cannot keep the lock alive past this process.
    """
    timeout = validate_lock_timeout(timeout_seconds)
    lock_path = registry_path + ".lock"
    directory = os.path.dirname(os.path.abspath(lock_path))
    os.makedirs(directory, exist_ok=True)
    handle = open(lock_path, "a+", encoding="utf-8")
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                _flock(handle, LOCK_EX | LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RegistryLockTimeout(
                        "fingerprint registry lock %s is held by "
                        "another process and was not released "
                        "within %g s; refusing to scan unlocked "
                        "(nothing written)" % (lock_path, timeout))
                time.sleep(min(LOCK_POLL_INTERVAL_S, remaining))
        try:
            yield lock_path
        finally:
            try:
                _flock(handle, LOCK_UN)
            except OSError:
                pass  # closing the fd below releases it anyway
    finally:
        handle.close()


def normalize_reason(reason):
    """Normalize a reason (str or list of str) for fingerprinting.

    Lower-case, digit runs (ages/counts/thresholds/timestamps) become
    ``#``, whitespace collapses, result truncated to MAX_REASON_LEN.
    """
    if isinstance(reason, (list, tuple)):
        text = "; ".join(str(part) for part in reason[:10])
    elif reason is None:
        text = ""
    else:
        text = str(reason)
    text = _DIGITS.sub("#", text.lower())
    text = _WHITESPACE.sub(" ", text).strip()
    return text[:MAX_REASON_LEN]


def fingerprint_for(subject, state, reason):
    """Stable 16-hex fingerprint for subject+state+normalized reason."""
    material = "\x00".join((
        str(subject)[:MAX_SUBJECT_LEN],
        str(state or "unknown").strip().lower()[:MAX_STATE_LEN],
        normalize_reason(reason),
    ))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[
        :FINGERPRINT_LEN]


def _decision_entries(payload):
    """Decision dicts from a single/list/cycle-report payload.

    Returns (entries, malformed_count). Entries beyond MAX_SUBJECTS
    count as malformed (bounded input, never silently processed).
    """
    if isinstance(payload, dict) and isinstance(
            payload.get("decisions"), list):
        raw = payload["decisions"]
    elif isinstance(payload, list):
        raw = payload
    elif isinstance(payload, dict):
        raw = [payload]
    else:
        return [], 1
    malformed = max(0, len(raw) - MAX_SUBJECTS)
    return raw[:MAX_SUBJECTS], malformed


def _parse_decision(entry):
    """(subject, decision, state, reason) or None if malformed."""
    if not isinstance(entry, dict):
        return None
    subject = entry.get("subject")
    decision = entry.get("decision")
    if not isinstance(subject, str) or not subject.strip():
        return None
    if decision not in ("allow", "pause_new"):
        return None
    state = entry.get("effective_state") or entry.get("snapshot_state") \
        or "unknown"
    if not isinstance(state, str) or not state.strip():
        state = "unknown"
    reasons = entry.get("reasons")
    if isinstance(reasons, list) and reasons:
        reason = reasons
    else:
        reason = entry.get("reason") or ""
    return (subject.strip()[:MAX_SUBJECT_LEN], decision,
            state.strip().lower()[:MAX_STATE_LEN], reason)


def _fresh_diagnosis():
    return {"status": "pending", "ran_at": None, "exit_code": None,
            "digest": None}


def empty_registry():
    return {"schema": SCHEMA_REGISTRY, "entries": {}}


def load_registry(path):
    """Load the registry; missing file is empty, corrupt raises.

    A corrupt registry must never be silently rebuilt: that would
    forget every unresolved fingerprint and re-fire downstream
    diagnosis/alerting for failures already seen.
    """
    if not os.path.exists(path):
        return empty_registry()
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as error:
        raise RegistryError(
            "fingerprint registry is unreadable/corrupt (%s); "
            "refusing to overwrite it" % error)
    if not isinstance(data, dict) \
            or data.get("schema") != SCHEMA_REGISTRY \
            or not isinstance(data.get("entries"), dict):
        raise RegistryError(
            "fingerprint registry has an unexpected shape/schema; "
            "refusing to overwrite it")
    for fingerprint, entry in data["entries"].items():
        if not isinstance(entry, dict) \
                or entry.get("fingerprint") != fingerprint \
                or entry.get("status") not in ("unresolved", "resolved"):
            raise RegistryError(
                "fingerprint registry entry %r is malformed; "
                "refusing to overwrite it" % fingerprint)
        # M56 flap fields are optional (pre-M56 registries lack
        # them) but, when present, must be well-formed.
        flap_count = entry.get("flap_count", 0)
        if isinstance(flap_count, bool) \
                or not isinstance(flap_count, int) or flap_count < 0:
            raise RegistryError(
                "fingerprint registry entry %r has a malformed "
                "flap_count; refusing to overwrite it" % fingerprint)
        last_flap_at = entry.get("last_flap_at")
        if last_flap_at is not None and (
                isinstance(last_flap_at, bool)
                or not isinstance(last_flap_at, (int, float))
                or not math.isfinite(last_flap_at)):
            raise RegistryError(
                "fingerprint registry entry %r has a malformed "
                "last_flap_at; refusing to overwrite it" % fingerprint)
        # M71 retry fields are optional (pre-M71 registries and
        # retryless runs lack them) but, when present, must be
        # well-formed: a corrupt attempt count must never reset
        # the bound and re-fire the hook.
        diagnosis = entry.get("diagnosis")
        if isinstance(diagnosis, dict):
            for field in ("attempts", "retry_in_scans"):
                value = diagnosis.get(field)
                if value is not None and (
                        isinstance(value, bool)
                        or not isinstance(value, int) or value < 0):
                    raise RegistryError(
                        "fingerprint registry entry %r has a "
                        "malformed diagnosis.%s; refusing to "
                        "overwrite it" % (fingerprint, field))
    # M57 tombstones are optional (pre-M57 registries lack the key)
    # but, when present, must be well-formed.
    tombstones = data.get("tombstones", {})
    if not isinstance(tombstones, dict):
        raise RegistryError(
            "fingerprint registry tombstones has an unexpected "
            "shape; refusing to overwrite it")
    for fingerprint, tombstone in tombstones.items():
        if not isinstance(tombstone, dict) \
                or tombstone.get("fingerprint") != fingerprint \
                or isinstance(tombstone.get("episode"), bool) \
                or not isinstance(tombstone.get("episode"), int) \
                or tombstone["episode"] < 1 \
                or isinstance(tombstone.get("flap_count", 0), bool) \
                or not isinstance(tombstone.get("flap_count", 0), int) \
                or tombstone.get("flap_count", 0) < 0 \
                or not _finite_number(tombstone.get("pruned_at")):
            raise RegistryError(
                "fingerprint registry tombstone %r is malformed; "
                "refusing to overwrite it" % fingerprint)
        for field in ("last_flap_at", "resolved_at"):
            value = tombstone.get(field)
            if value is not None and not _finite_number(value):
                raise RegistryError(
                    "fingerprint registry tombstone %r has a "
                    "malformed %s; refusing to overwrite it"
                    % (fingerprint, field))
    return data


def _finite_number(value):
    return not isinstance(value, bool) \
        and isinstance(value, (int, float)) \
        and math.isfinite(value)


def atomic_write_json(path, payload):
    """Temp file + file fsync + os.replace + directory fsync (M83).

    Without the directory fsync a power loss can roll back the
    rename itself, resurrecting the previous registry (re-firing
    diagnoses) or losing it entirely -- the one atomic writer the
    M82 durability pass missed.
    """
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory,
                               prefix=".guardian-fingerprint-",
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
    try:  # make the rename itself durable where supported (M83)
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


def validate_hook_argv(hook_argv):
    """Validated argv list or raise ValueError (config error)."""
    if hook_argv is None:
        return None
    if not isinstance(hook_argv, list) or not hook_argv or any(
            not isinstance(part, str) or not part
            for part in hook_argv):
        raise ValueError(
            "diagnosis hook argv must be a non-empty list of "
            "non-empty strings")
    for part in hook_argv:
        for name in _PLACEHOLDER.findall(part):
            if name not in _ALLOWED_PLACEHOLDERS:
                raise ValueError(
                    "diagnosis hook placeholder {%s} is not one of %s"
                    % (name, list(_ALLOWED_PLACEHOLDERS)))
    return list(hook_argv)


def validate_reopen_cooldown(value):
    """Validated reopen cooldown seconds or raise ValueError.

    ``None``/0 means disabled (exact M55 behaviour). Illegal values
    (negative, non-finite, non-numeric, beyond the bound) fail loud;
    they are never silently clamped.
    """
    if value is None:
        return 0.0
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(value) or value < 0 \
            or value > MAX_REOPEN_COOLDOWN_S:
        raise ValueError(
            "reopen cooldown must be a number in [0, %g] seconds"
            % MAX_REOPEN_COOLDOWN_S)
    return float(value)


def validate_resolved_retention(value, reopen_cooldown_seconds=0):
    """Validated resolved retention seconds or raise ValueError.

    ``None``/0 means disabled (exact M56 behaviour). Illegal values
    (negative, non-finite, non-numeric, beyond the bound) fail
    loud. A positive retention must be strictly greater than the
    reopen cooldown: pruning a resolved entry inside the cooldown
    window would forget the episode flap damping restores and
    re-open the one-shot diagnosis bypass, so that combination is
    a configuration error, never silently adjusted.
    """
    if value is None:
        return 0.0
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(value) or value < 0 \
            or value > MAX_RESOLVED_RETENTION_S:
        raise ValueError(
            "resolved retention must be a number in [0, %g] seconds"
            % MAX_RESOLVED_RETENTION_S)
    retention = float(value)
    cooldown = validate_reopen_cooldown(reopen_cooldown_seconds)
    if 0 < retention <= cooldown:
        raise ValueError(
            "resolved retention (%g s) must be greater than the "
            "reopen cooldown (%g s); pruning inside the cooldown "
            "window would defeat flap damping" % (retention, cooldown))
    return retention


def clamp_hook_timeout(value):
    if value is None:
        return DEFAULT_HOOK_TIMEOUT_S
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(value) or value <= 0 \
            or value > MAX_HOOK_TIMEOUT_S:
        raise ValueError(
            "diagnosis hook timeout must be a number in (0, %g]"
            % MAX_HOOK_TIMEOUT_S)
    return float(value)


def validate_hook_retry(hook_argv, max_attempts=None,
                        retry_after_scans=None):
    """Normalized (max_attempts, retry_after_scans) or raise.

    ``(None, None)`` means bounded retry is disabled: exact M55
    at-most-once behaviour. Mirrors the M70 escalation-hook rules:
    retry options require a configured hook, a cooldown without an
    attempt bound is not a bounded retry, and values must be
    integers >= 1 -- illegal values fail loud (exit 2), never
    silently clamped or ignored. ``retry_after_scans`` defaults
    to 1 (retry on the next scan that sees the entry).
    """
    for name, value in (
            ("diagnosis hook max attempts", max_attempts),
            ("diagnosis hook retry-after-scans", retry_after_scans)):
        if value is not None and hook_argv is None:
            raise ValueError(
                "%s requires a diagnosis hook" % name)
        if value is not None and (
                isinstance(value, bool)
                or not isinstance(value, int) or value < 1):
            raise ValueError(
                "%s must be an integer >= 1" % name)
    if retry_after_scans is not None and max_attempts is None:
        raise ValueError(
            "diagnosis hook retry-after-scans requires diagnosis "
            "hook max attempts: a cooldown without an attempt "
            "bound is not a bounded retry")
    if max_attempts is None:
        return None, None
    return max_attempts, (retry_after_scans
                          if retry_after_scans is not None else 1)


class _HookPrefixSink:
    """Bounded prefix sink for one hook stream (M77).

    Keeps only the first ``HOOK_OUTPUT_LIMIT_BYTES`` bytes and
    counts every observed byte, so supervisor memory is
    independent of hook output volume. Keeping the prefix of each
    stream separately reproduces the historical combined digest
    exactly: ``(stdout + stderr)[:limit]`` equals
    ``(stdout_prefix + stderr_prefix)[:limit]``.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._prefix = bytearray()
        self.total_bytes = 0

    def feed(self, chunk):
        with self._lock:
            self.total_bytes += len(chunk)
            room = HOOK_OUTPUT_LIMIT_BYTES - len(self._prefix)
            if room > 0:
                self._prefix.extend(chunk[:room])

    def snapshot(self):
        with self._lock:
            return bytes(self._prefix), self.total_bytes


def _drain_hook_stream(stream, sink):
    """Drain one hook pipe into ``sink`` until EOF (M77)."""
    try:
        fd = stream.fileno()
        while True:
            chunk = os.read(fd, _HOOK_READ_CHUNK)
            if not chunk:
                return
            sink.feed(chunk)
    except OSError:
        return  # pipe closed under us (drain-grace cutoff)


def _signal_hook_tree(proc, sig):
    """Signal the hook's whole process group (M77, M75 pattern).

    POSIX: the hook leads its own session/group, so killpg
    reaches children it spawned. Windows stdlib has no killpg;
    terminate/kill the hook itself (best-effort).
    """
    if os.name == "posix":
        try:
            os.killpg(proc.pid, sig)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass  # group already gone; fall through to proc
    try:
        # signal.SIGKILL does not exist on Windows.
        if sig == getattr(signal, "SIGKILL", None):
            proc.kill()
        else:
            proc.terminate()
    except OSError:
        pass


def run_hook_bounded(argv, timeout, input_bytes):
    """Run one hook with bounded output and tree timeout (M77).

    Shared by the diagnosis hook (here) and the recovery-audit
    escalation hook (``guardian_cycle``). Returns a dict:
    ``returncode`` (None on timeout), ``timed_out``, ``digest``
    (sha256 of ``(stdout + stderr)[:HOOK_OUTPUT_LIMIT_BYTES]``,
    byte-identical to the pre-M77 capture-then-truncate digest),
    ``output_truncated`` (combined observed total over the limit,
    or a stream still open at the drain-grace cutoff) and the
    observed ``stdout_bytes`` / ``stderr_bytes`` totals (lower
    bounds when the drain was cut short). Raises ``OSError`` when
    the hook cannot start, as ``subprocess.run`` did.

    Pre-M77 both hooks used ``subprocess.run`` with PIPE capture:
    output was buffered whole before truncation (a spewing hook
    could OOM the supervisor), timeout killed only the direct
    child (grandchildren survived as orphans), and a grandchild
    holding the pipes past the hook's own exit misclassified a
    successful hook as ``timeout``.
    """
    popen_kwargs = {}
    if os.name == "posix":
        popen_kwargs["start_new_session"] = True
    elif hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
        popen_kwargs["creationflags"] = \
            subprocess.CREATE_NEW_PROCESS_GROUP
    proc = subprocess.Popen(
        argv, shell=False, stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        **popen_kwargs)
    sinks = {"stdout": _HookPrefixSink(),
             "stderr": _HookPrefixSink()}
    readers = []
    for name in ("stdout", "stderr"):
        reader = threading.Thread(
            target=_drain_hook_stream,
            args=(getattr(proc, name), sinks[name]),
            daemon=True)
        reader.start()
        readers.append(reader)

    def feed_stdin():
        try:
            proc.stdin.write(input_bytes)
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            try:
                proc.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass

    writer = threading.Thread(target=feed_stdin, daemon=True)
    writer.start()
    timed_out = False
    try:
        returncode = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        returncode = None
        _signal_hook_tree(proc, signal.SIGTERM)
        try:
            proc.wait(timeout=HOOK_KILL_GRACE_S)
        except subprocess.TimeoutExpired:
            _signal_hook_tree(proc, signal.SIGKILL)
            proc.wait()
    # Bounded drain: normally EOF follows exit at once; a
    # grandchild inheriting the pipes must not stall us or turn
    # a finished hook into a spurious timeout.
    deadline = time.monotonic() + HOOK_DRAIN_GRACE_S
    for reader in readers:
        reader.join(max(0.0, deadline - time.monotonic()))
    truncated = any(reader.is_alive() for reader in readers)
    writer.join(max(0.0, deadline - time.monotonic()))
    for name in ("stdout", "stderr", "stdin"):
        try:
            getattr(proc, name).close()
        except OSError:
            pass
    stdout_prefix, stdout_bytes = sinks["stdout"].snapshot()
    stderr_prefix, stderr_bytes = sinks["stderr"].snapshot()
    combined = (stdout_prefix + stderr_prefix)[
        :HOOK_OUTPUT_LIMIT_BYTES]
    truncated = truncated or (
        stdout_bytes + stderr_bytes > HOOK_OUTPUT_LIMIT_BYTES)
    return {"returncode": returncode, "timed_out": timed_out,
            "digest": hashlib.sha256(combined).hexdigest(),
            "output_truncated": truncated,
            "stdout_bytes": stdout_bytes,
            "stderr_bytes": stderr_bytes}


def _run_hook(hook_argv, entry, timeout, now, runner=None,
              attempt=None, max_attempts=None):
    """Run the diagnosis hook once for ``entry``; return diagnosis.

    Never raises for hook failure/timeout/spawn error: those are
    recorded states, not scan failures. Only a digest of the
    truncated combined output is kept.
    """
    context = {
        "fingerprint": entry["fingerprint"],
        "subject": entry["subject"],
        "state": entry["state"],
        "reason": entry["reason"],
        "episode": entry["episode"],
        "first_seen": entry["first_seen"],
        "seen_count": entry["seen_count"],
    }
    if max_attempts is not None:
        # Bounded retry only (M71): the retryless context shape
        # is unchanged.
        context["attempt"] = attempt
        context["max_attempts"] = max_attempts
    values = {"fingerprint": entry["fingerprint"],
              "subject": entry["subject"],
              "episode": str(entry["episode"])}
    argv = [_PLACEHOLDER.sub(lambda m: values[m.group(1)], part)
            for part in hook_argv]
    diagnosis = {"status": "failed", "ran_at": now,
                 "exit_code": None, "digest": None}
    try:
        if runner is not None:
            proc = runner(argv, context, timeout)
            returncode = proc["returncode"]
            output = proc.get("output") or b""
            if isinstance(output, str):
                output = output.encode("utf-8", "replace")
            diagnosis["exit_code"] = returncode
            diagnosis["status"] = \
                "done" if returncode == 0 else "failed"
            diagnosis["digest"] = hashlib.sha256(
                output[:HOOK_OUTPUT_LIMIT_BYTES]).hexdigest()
            diagnosis["output_truncated"] = \
                len(output) > HOOK_OUTPUT_LIMIT_BYTES
            return diagnosis
        # M77: bounded capture + process-tree timeout; digest and
        # truncated semantics unchanged (see run_hook_bounded).
        result = run_hook_bounded(
            argv, timeout,
            json.dumps(context, sort_keys=True).encode("utf-8"))
    except subprocess.TimeoutExpired as error:
        # Injected runners may still signal timeout this way; the
        # bounded real path reports timed_out instead.
        output = (error.stdout or b"") + (error.stderr or b"")
        if isinstance(output, str):
            output = output.encode("utf-8", "replace")
        diagnosis["status"] = "timeout"
        diagnosis["digest"] = hashlib.sha256(
            output[:HOOK_OUTPUT_LIMIT_BYTES]).hexdigest()
        diagnosis["output_truncated"] = \
            len(output) > HOOK_OUTPUT_LIMIT_BYTES
        return diagnosis
    except Exception as error:  # spawn failure etc.: recorded
        diagnosis["error"] = ("%s: %s" % (type(error).__name__, error)
                              )[:200]
        return diagnosis
    diagnosis["digest"] = result["digest"]
    diagnosis["output_truncated"] = result["output_truncated"]
    if result["timed_out"]:
        diagnosis["status"] = "timeout"
        return diagnosis
    diagnosis["exit_code"] = result["returncode"]
    diagnosis["status"] = \
        "done" if result["returncode"] == 0 else "failed"
    return diagnosis


def scan(payload, registry, now=None, hook_argv=None,
         hook_timeout=None, hook_runner=None, persist_fn=None,
         reopen_cooldown_seconds=0, resolved_retention_seconds=0,
         hook_max_attempts=None, hook_retry_after_scans=None):
    """Apply one poll of decisions to ``registry`` (mutated in place).

    Returns the scan summary dict. ``now`` is epoch seconds
    (injectable). With ``hook_argv`` configured, pending-diagnosis
    entries seen in this scan run the hook at most once per episode
    (see module docstring); ``persist_fn(registry)``, when given, is
    called with candidates marked ``running`` before any hook runs
    (crash-safe at-most-once). Without a hook, pending entries seen
    are marked ``skipped`` and nothing executes.
    ``reopen_cooldown_seconds`` (M56, default 0 = M55 behaviour)
    restores the same episode when a resolved fingerprint reappears
    within the cooldown window; see the module docstring.
    ``resolved_retention_seconds`` (M57, default 0 = M56 behaviour)
    prunes long-resolved entries to tombstones; see the module
    docstring. ``hook_max_attempts`` / ``hook_retry_after_scans``
    (M71, default None = M55 at-most-once) opt into bounded retry
    of failed attempts; see the module docstring.
    """
    hook_argv = validate_hook_argv(hook_argv)
    hook_max_attempts, hook_retry_after_scans = validate_hook_retry(
        hook_argv, hook_max_attempts, hook_retry_after_scans)
    hook_timeout = clamp_hook_timeout(hook_timeout)
    cooldown = validate_reopen_cooldown(reopen_cooldown_seconds)
    retention = validate_resolved_retention(
        resolved_retention_seconds, cooldown)
    if now is None:
        now = datetime.now(timezone.utc).timestamp()
    entries = registry.setdefault("entries", {})
    raw, malformed = _decision_entries(payload)

    pauses = {}   # fingerprint -> (subject, state, normalized reason)
    allows = set()
    pause_count = 0
    allow_count = 0
    for entry in raw:
        parsed = _parse_decision(entry)
        if parsed is None:
            malformed += 1
            continue
        subject, decision, state, reason = parsed
        if decision == "pause_new":
            pause_count += 1
            fingerprint = fingerprint_for(subject, state, reason)
            pauses.setdefault(
                fingerprint,
                (subject, state, normalize_reason(reason)))
        else:
            allow_count += 1
            allows.add(subject)
    paused_subjects = {subject for subject, _s, _r in pauses.values()}
    # A subject paused and allowed in the same scan stays paused.
    allows -= paused_subjects

    tombstones = registry.get("tombstones") or {}
    new, repeat, resolved, flap = [], [], [], []
    for fingerprint, (subject, state, reason) in sorted(pauses.items()):
        existing = entries.get(fingerprint)
        if existing is None:
            # A tombstoned fingerprint continues its episode
            # numbering and flap history; pruning must not reset
            # either (M57). The tombstone is consumed.
            tombstone = tombstones.pop(fingerprint, None)
            entry = {
                "fingerprint": fingerprint,
                "subject": subject,
                "state": state,
                "reason": reason,
                "first_seen": now,
                "last_seen": now,
                "seen_count": 1,
                "episode": (int(tombstone["episode"]) + 1
                            if tombstone else 1),
                "status": "unresolved",
                "resolved_at": None,
                "diagnosis": _fresh_diagnosis(),
            }
            if cooldown > 0 or (tombstone
                                and tombstone.get("flap_count")):
                entry["flap_count"] = int(
                    (tombstone or {}).get("flap_count") or 0)
                entry["last_flap_at"] = (tombstone or {}).get(
                    "last_flap_at")
            entries[fingerprint] = entry
            new.append(fingerprint)
        elif existing["status"] == "resolved" and cooldown > 0 \
                and isinstance(existing.get("resolved_at"),
                               (int, float)) \
                and not isinstance(existing.get("resolved_at"), bool) \
                and math.isfinite(existing["resolved_at"]) \
                and now - existing["resolved_at"] <= cooldown:
            # Flap inside the cooldown window: restore the same
            # episode. Episode/first_seen/diagnosis are untouched,
            # so the one-shot hook cannot re-fire for this episode.
            existing["subject"] = subject
            existing["state"] = state
            existing["reason"] = reason
            existing["last_seen"] = now
            existing["seen_count"] = \
                int(existing.get("seen_count") or 0) + 1
            existing["status"] = "unresolved"
            existing["resolved_at"] = None
            existing["flap_count"] = \
                int(existing.get("flap_count") or 0) + 1
            existing["last_flap_at"] = now
            flap.append(fingerprint)
        elif existing["status"] == "resolved":
            existing.update({
                "subject": subject,
                "state": state,
                "reason": reason,
                "first_seen": now,
                "last_seen": now,
                "seen_count": 1,
                "episode": int(existing.get("episode") or 1) + 1,
                "status": "unresolved",
                "resolved_at": None,
                "diagnosis": _fresh_diagnosis(),
            })
            if cooldown > 0:
                # flap_count/last_flap_at are cumulative across
                # episodes; fill them in for pre-M56 registries.
                existing.setdefault("flap_count", 0)
                existing.setdefault("last_flap_at", None)
            new.append(fingerprint)
        else:
            existing["last_seen"] = now
            existing["seen_count"] = \
                int(existing.get("seen_count") or 0) + 1
            repeat.append(fingerprint)

    for fingerprint, entry in sorted(entries.items()):
        if entry["status"] == "unresolved" \
                and entry.get("subject") in allows:
            entry["status"] = "resolved"
            entry["resolved_at"] = now
            resolved.append(fingerprint)

    # Diagnosis: pending entries seen this scan (new episode or
    # registered before a hook was configured) are the only
    # candidates; terminal states (done/failed/timeout/skipped/
    # running) never re-fire for the same episode. Flap-restored
    # entries are deliberately not candidates: a flap scan never
    # triggers the hook (a still-pending diagnosis waits for a
    # later repeat scan, still at most once for the episode).
    # With bounded retry (M71), failed/timeout entries seen again
    # become candidates once their retry cooldown elapses, until
    # success (done, deduped) or exhaustion; a leftover "running"
    # record (crash mid-hook; the registry lock means no live peer
    # can be running it) counts as an interrupted attempt already
    # consumed, so a restart can never exceed the bound.
    seen = new + repeat
    retry = hook_max_attempts is not None
    diagnosis_results = []
    candidates = []  # (fingerprint, attempt_about_to_run)
    for fingerprint in seen:
        entry = entries[fingerprint]
        diagnosis = entry.get("diagnosis") or {}
        status = diagnosis.get("status")
        if status == "pending":
            candidates.append((fingerprint, 1))
            continue
        if not retry or status not in ("failed", "timeout",
                                       "running"):
            continue
        attempts = diagnosis.get("attempts")
        if not isinstance(attempts, int) \
                or isinstance(attempts, bool) or attempts < 1:
            attempts = 1  # pre-M71 record: one attempt already made
        if attempts >= hook_max_attempts:
            if status != "exhausted":
                diagnosis = dict(diagnosis)
                diagnosis["status"] = "exhausted"
                diagnosis["attempts"] = attempts
                diagnosis["retry_in_scans"] = 0
                entry["diagnosis"] = diagnosis
                diagnosis_results.append({
                    "fingerprint": fingerprint,
                    "episode": entry["episode"],
                    "status": "exhausted",
                    "attempts": attempts})
            continue
        if status == "running":
            # Interrupted attempt: keep its consumed count, mark
            # it failed, and let the stored cooldown govern the
            # retry like any other failed attempt.
            diagnosis = dict(diagnosis)
            diagnosis["status"] = "failed"
            diagnosis["attempts"] = attempts
            diagnosis.setdefault("retry_in_scans",
                                 hook_retry_after_scans)
            diagnosis["error"] = (
                "interrupted: previous attempt left running "
                "(crash mid-hook); attempt counted")
            entry["diagnosis"] = diagnosis
        retry_in = diagnosis.get("retry_in_scans")
        if retry_in is not None and retry_in > 1:
            diagnosis = dict(entry["diagnosis"])
            diagnosis["attempts"] = attempts
            diagnosis["retry_in_scans"] = retry_in - 1
            entry["diagnosis"] = diagnosis
            continue
        candidates.append((fingerprint, attempts + 1))
    if hook_argv is None:
        for fingerprint, _attempt in candidates:
            entries[fingerprint]["diagnosis"] = {
                "status": "skipped", "ran_at": None,
                "exit_code": None, "digest": None}
            diagnosis_results.append({
                "fingerprint": fingerprint,
                "episode": entries[fingerprint]["episode"],
                "status": "skipped"})
    elif candidates:
        runnable = candidates[:MAX_HOOK_RUNS_PER_SCAN]
        for fingerprint, attempt in runnable:
            running = {
                "status": "running", "ran_at": now,
                "exit_code": None, "digest": None}
            if retry:
                # Persist the consumed attempt before executing:
                # a crash mid-hook leaves "running" with the
                # count already incremented, never a free retry.
                running["attempts"] = attempt
                running["retry_in_scans"] = hook_retry_after_scans
            entries[fingerprint]["diagnosis"] = running
        if persist_fn is not None:
            # Persist intent before executing: a crash mid-hook
            # leaves terminal "running", never a duplicate run.
            persist_fn(registry)
        for fingerprint, attempt in runnable:
            entry = entries[fingerprint]
            result = _run_hook(
                hook_argv, entry, hook_timeout, now,
                runner=hook_runner,
                attempt=attempt if retry else None,
                max_attempts=hook_max_attempts)
            if retry:
                result["attempts"] = attempt
                if result["status"] == "done":
                    result["retry_in_scans"] = 0
                elif attempt >= hook_max_attempts:
                    result["status"] = "exhausted"
                    result["retry_in_scans"] = 0
                else:
                    result["retry_in_scans"] = \
                        hook_retry_after_scans
            entry["diagnosis"] = result
            record = {
                "fingerprint": fingerprint,
                "episode": entry["episode"],
                "status": result["status"]}
            if retry:
                record["attempts"] = attempt
            diagnosis_results.append(record)

    # Retention/GC (M57): prune long-resolved entries to
    # tombstones. Runs last, after pause/resolve/diagnosis, so an
    # entry that reappeared or resolved in this scan is never
    # pruned by it. Unresolved entries and entries without a
    # finite resolved_at are always kept.
    pruned = []
    if retention > 0:
        tombstones = registry.setdefault("tombstones", {})
        for fingerprint in sorted(list(entries)):
            entry = entries[fingerprint]
            if entry["status"] != "resolved" \
                    or not _finite_number(entry.get("resolved_at")) \
                    or now - entry["resolved_at"] <= retention:
                continue
            tombstones[fingerprint] = {
                "fingerprint": fingerprint,
                "episode": int(entry.get("episode") or 1),
                "flap_count": int(entry.get("flap_count") or 0),
                "last_flap_at": entry.get("last_flap_at"),
                "resolved_at": entry["resolved_at"],
                "pruned_at": now,
            }
            del entries[fingerprint]
            pruned.append(fingerprint)
        # Bounded tombstones: evict oldest pruned_at first. An
        # evicted tombstone loses episode continuity only; the
        # fingerprint would restart at episode 1 if it ever
        # reappears after MAX_TOMBSTONES newer prunes.
        while len(tombstones) > MAX_TOMBSTONES:
            oldest = min(
                tombstones,
                key=lambda fp: (tombstones[fp].get("pruned_at") or 0,
                                fp))
            del tombstones[oldest]

    summary = {
        "schema": SCHEMA_SCAN,
        "scanned_at": now,
        "counts": {
            "decisions": pause_count + allow_count,
            "pause_new": pause_count,
            "allow": allow_count,
            "new": len(new),
            "repeat": len(repeat),
            "resolved": len(resolved),
            "malformed": malformed,
            "unresolved_total": sum(
                1 for e in entries.values()
                if e["status"] == "unresolved"),
        },
        "new": new,
        "repeat": repeat,
        "resolved": resolved,
        "diagnosis": diagnosis_results,
    }
    if cooldown > 0:
        summary["counts"]["flap"] = len(flap)
        summary["flap"] = flap
    if retention > 0:
        summary["counts"]["pruned"] = len(pruned)
        summary["counts"]["tombstones_total"] = len(
            registry.get("tombstones") or {})
        summary["pruned"] = pruned
    summary["counts"]["diagnosis_done"] = sum(
        1 for r in diagnosis_results if r["status"] == "done")
    summary["counts"]["diagnosis_failed"] = sum(
        1 for r in diagnosis_results
        if r["status"] in ("failed", "timeout"))
    summary["counts"]["diagnosis_skipped"] = sum(
        1 for r in diagnosis_results if r["status"] == "skipped")
    if retry:
        summary["counts"]["diagnosis_exhausted"] = sum(
            1 for r in diagnosis_results
            if r["status"] == "exhausted")
    return summary


def scan_payload(payload, registry_path, now=None,
                 hook_argv=None, hook_timeout=None, hook_runner=None,
                 reopen_cooldown_seconds=0,
                 resolved_retention_seconds=0,
                 lock_timeout_seconds=None,
                 hook_max_attempts=None,
                 hook_retry_after_scans=None):
    """Scan an in-memory decisions payload against the registry.

    This is the ``scan_files`` core without the decisions file
    (M59, #402/#403): ``guardian_cycle`` feeds the current cycle's
    decisions list directly, no intermediate file. Configuration is
    validated first; then the whole sequence -- registry load,
    scan, the pre-hook ``running`` persist, hook execution and the
    final persist -- runs under the ``<registry>.lock``
    cross-process lock (M58, #398), so concurrent scanners
    serialize: no lost updates, and the one-shot hook cannot fire
    twice for one episode. The lock wait is bounded by
    ``lock_timeout_seconds`` (default DEFAULT_LOCK_TIMEOUT_S); on
    timeout RegistryLockTimeout is raised and nothing is written.

    Raises RegistryError / ValueError / OSError without writing
    anything when the registry is unreadable/corrupt or the hook
    configuration is invalid. Hook failure/timeout never prevents
    the registry from persisting and never changes the outcome.
    Returns the scan summary dict.
    """
    hook_argv = validate_hook_argv(hook_argv)
    hook_max_attempts, hook_retry_after_scans = validate_hook_retry(
        hook_argv, hook_max_attempts, hook_retry_after_scans)
    hook_timeout = clamp_hook_timeout(hook_timeout)
    reopen_cooldown_seconds = validate_reopen_cooldown(
        reopen_cooldown_seconds)
    resolved_retention_seconds = validate_resolved_retention(
        resolved_retention_seconds, reopen_cooldown_seconds)
    lock_timeout_seconds = validate_lock_timeout(lock_timeout_seconds)
    with registry_lock(registry_path, lock_timeout_seconds):
        registry = load_registry(registry_path)
        summary = scan(
            payload, registry, now=now, hook_argv=hook_argv,
            hook_timeout=hook_timeout, hook_runner=hook_runner,
            reopen_cooldown_seconds=reopen_cooldown_seconds,
            resolved_retention_seconds=resolved_retention_seconds,
            hook_max_attempts=hook_max_attempts,
            hook_retry_after_scans=hook_retry_after_scans,
            persist_fn=lambda reg: atomic_write_json(
                registry_path, reg))
        atomic_write_json(registry_path, registry)
        return summary


def scan_files(decisions_path, registry_path, now=None,
               hook_argv=None, hook_timeout=None, hook_runner=None,
               reopen_cooldown_seconds=0,
               resolved_retention_seconds=0,
               lock_timeout_seconds=None,
               hook_max_attempts=None,
               hook_retry_after_scans=None):
    """Load decisions + registry, scan, persist registry atomically.

    Reads the decisions file and delegates to :func:`scan_payload`
    (M59, #403); external behaviour and exceptions are unchanged:
    configuration is validated before either file is touched, an
    unreadable/corrupt decisions file raises OSError / ValueError
    without writing anything, and the scan itself runs under the
    ``<registry>.lock`` cross-process lock with the bounded wait
    described there.
    """
    # Validate first, exactly as before the scan_payload split, so
    # a configuration error still wins over a decisions-file error.
    hook_argv = validate_hook_argv(hook_argv)
    hook_max_attempts, hook_retry_after_scans = validate_hook_retry(
        hook_argv, hook_max_attempts, hook_retry_after_scans)
    hook_timeout = clamp_hook_timeout(hook_timeout)
    reopen_cooldown_seconds = validate_reopen_cooldown(
        reopen_cooldown_seconds)
    resolved_retention_seconds = validate_resolved_retention(
        resolved_retention_seconds, reopen_cooldown_seconds)
    lock_timeout_seconds = validate_lock_timeout(lock_timeout_seconds)
    with open(decisions_path, encoding="utf-8") as handle:
        payload = json.load(handle)
    return scan_payload(
        payload, registry_path, now=now, hook_argv=hook_argv,
        hook_timeout=hook_timeout, hook_runner=hook_runner,
        reopen_cooldown_seconds=reopen_cooldown_seconds,
        resolved_retention_seconds=resolved_retention_seconds,
        lock_timeout_seconds=lock_timeout_seconds,
        hook_max_attempts=hook_max_attempts,
        hook_retry_after_scans=hook_retry_after_scans)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="guardian_fingerprint",
        description="Guardian failure fingerprint registry (M55): "
                    "register pause_new admission decisions once per "
                    "episode, resolve on allow. Exit 0 scan done, "
                    "2 unreadable/corrupt input (registry never "
                    "overwritten).")
    sub = parser.add_subparsers(dest="command", required=True)
    scan_cmd = sub.add_parser(
        "scan", help="apply one poll of admission decisions")
    scan_cmd.add_argument("--decisions", required=True,
                          help="admission decision JSON: one decision, "
                               "a list, or a cycle report with a "
                               "decisions list")
    scan_cmd.add_argument("--registry", required=True,
                          help="fingerprint registry JSON "
                               "(created if absent, never silently "
                               "rebuilt if corrupt)")
    scan_cmd.add_argument("--now", type=float,
                          help="epoch seconds override "
                               "(testing/replay)")
    scan_cmd.add_argument(
        "--diagnosis-hook-json",
        help='optional one-shot diagnosis hook as a JSON argv list, '
             'e.g. \'["/path/to/hook", "{fingerprint}"]\'; runs at '
             'most once per episode, never via a shell, context '
             'JSON on stdin. Unset: register only, diagnosis=skipped')
    scan_cmd.add_argument(
        "--reopen-cooldown-seconds", type=float, default=0,
        help="opt-in flap damping (M56): a resolved fingerprint "
             "reappearing within this many seconds restores the "
             "same episode (diagnosis not re-triggered, flap_count "
             "incremented) instead of starting a new episode. "
             "Default 0 = M55 behaviour; max %g; illegal values "
             "exit 2" % MAX_REOPEN_COOLDOWN_S)
    scan_cmd.add_argument(
        "--resolved-retention-seconds", type=float, default=0,
        help="opt-in registry GC (M57): a resolved fingerprint "
             "older than this many seconds is pruned to a compact "
             "tombstone (episode/flap history retained, reappearance "
             "continues episode numbering). Default 0 = keep "
             "forever (M56 behaviour); max %g; must be greater "
             "than --reopen-cooldown-seconds; illegal values exit 2"
             % MAX_RESOLVED_RETENTION_S)
    scan_cmd.add_argument(
        "--lock-timeout-seconds", type=float,
        default=DEFAULT_LOCK_TIMEOUT_S,
        help="bounded wait for the <registry>.lock cross-process "
             "lock held across the whole scan (M58); on timeout "
             "exit 2 and write nothing rather than scan unlocked. "
             "Default %g, max %g; illegal values exit 2"
             % (DEFAULT_LOCK_TIMEOUT_S, MAX_LOCK_TIMEOUT_S))
    scan_cmd.add_argument(
        "--diagnosis-timeout", type=float,
        default=DEFAULT_HOOK_TIMEOUT_S,
        help="diagnosis hook timeout seconds (default %g, max %g)"
             % (DEFAULT_HOOK_TIMEOUT_S, MAX_HOOK_TIMEOUT_S))
    scan_cmd.add_argument(
        "--diagnosis-hook-max-attempts", type=int,
        help="opt-in bounded retry for the diagnosis hook (M71): "
             "a failed/timed-out attempt is retried on later scans "
             "until it succeeds (then deduped) or attempts are "
             "exhausted (recorded as status exhausted); requires "
             "--diagnosis-hook-json. Unset: at most once per "
             "episode (M55 behaviour)")
    scan_cmd.add_argument(
        "--diagnosis-hook-retry-after-scans", type=int,
        help="diagnosis hook retry cooldown in scans that see the "
             "entry (default 1 = next such scan); requires "
             "--diagnosis-hook-max-attempts")
    args = parser.parse_args(argv)

    if args.now is not None and not math.isfinite(args.now):
        print("guardian_fingerprint: --now must be finite",
              file=sys.stderr)
        return 2
    hook_argv = None
    if args.diagnosis_hook_json:
        try:
            hook_argv = validate_hook_argv(
                json.loads(args.diagnosis_hook_json))
        except ValueError as error:
            print("guardian_fingerprint: %s" % error, file=sys.stderr)
            return 2
    try:
        summary = scan_files(
            args.decisions, args.registry, now=args.now,
            hook_argv=hook_argv,
            hook_timeout=args.diagnosis_timeout,
            reopen_cooldown_seconds=args.reopen_cooldown_seconds,
            resolved_retention_seconds=(
                args.resolved_retention_seconds),
            lock_timeout_seconds=args.lock_timeout_seconds,
            hook_max_attempts=args.diagnosis_hook_max_attempts,
            hook_retry_after_scans=(
                args.diagnosis_hook_retry_after_scans))
    except (RegistryError, OSError, ValueError) as error:
        print("guardian_fingerprint: %s" % error, file=sys.stderr)
        return 2
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
