#!/usr/bin/env python3
"""Guardian stage 7 slice 2: bounded recovery executor (M48, #348).

Executes only actions present in a slice-1 plan file
(``guardian-recovery-plan/1``), after re-validating every action
against the explicit policy bounds. Command hooks come only from the
explicit policy config; they run as an argv array (never a shell),
with ``{subject}`` / ``{work_item}`` placeholders substituted inside a
single argv element. Each attempt (executed, failed, timed out or
rejected) is appended to a recovery ledger JSONL; failures are
recorded and never retried beyond the plan budget. ``--dry-run``
validates and reports what would run, executes nothing and writes no
ledger. Without a policy (or without a hook for an action) nothing
executes: opt-in, default behaviour unchanged.

Hard guardrails:

- Unknown / ``kill``-class actions, actions outside
  ``allowed_actions``, tampered fingerprints, actions beyond
  ``max_actions`` / ``per_subject_cap``, and same-fingerprint repeats
  inside ``cooldown_s`` (per the existing recovery ledger) are
  rejected and recorded, never executed.
- Fingerprints are recomputed from subject + action + episode start
  (or work-item id) exactly as the planner minted them; an action
  whose fingerprint cannot be recomputed is rejected.
- Hooks are argv arrays from policy only; placeholder values are
  substituted as data inside one argv element, so shell metacharacters
  in a subject or work-item id can never inject a command.
- Per-action timeout; a timeout is a recorded failure, not a retry.
- Plan freshness (M62): a plan whose ``generated_at`` is missing,
  non-numeric, non-finite, more than 60s in the future, or older
  than policy ``max_plan_age_s`` (default 900) is stale -- every
  action is rejected and recorded, nothing executes. The timeline
  a stale plan was minted against may no longer hold.
- Single consumption (M63): a plan is identified by its
  ``plan_fingerprint`` (stable hash of the canonical plan content:
  schema + ``generated_at`` + actions; distinct from the per-action
  ``fingerprint``). Immediately before the first hook really runs, a
  write-ahead ``plan_consumed`` marker is appended to the recovery
  ledger and fsynced. Replaying the identical plan afterwards is
  rejected wholesale -- zero hooks, recorded, non-zero exit -- even
  inside the freshness window and with ``cooldown_s`` 0. Once
  consumption starts the plan stays consumed even if hooks fail or
  time out (no automatic replay of a partially-applied plan; mint a
  new plan instead); a plan whose actions are all rejected before
  any hook runs is not consumed. ``--dry-run`` never consumes and
  writes no ledger, but reports an already-consumed plan as
  rejected. A corrupt ledger line (non-JSON / non-object) fails
  closed: nothing executes. Legacy ledger rows without
  ``plan_fingerprint`` are tolerated. This is on by default for the
  real-execution path, which already requires an explicit policy
  and ledger; without a policy nothing runs, as before.
- Ledger cross-process lock (M64): whenever a ledger path is in
  play (real execution, and ``--dry-run`` reading a ledger
  snapshot), ledger access is serialised by a ``<ledger>.lock``
  sidecar exclusive lock (the ``guardian_fingerprint.py`` pattern:
  fcntl/msvcrt, bounded polling wait, lock file never unlinked,
  fd non-inheritable), including when the ledger file does not
  exist yet -- two concurrent first executions cannot both observe
  "not consumed". The lock covers only (a) reading ledger state,
  deciding every action and appending the write-ahead
  ``plan_consumed`` marker, and separately (b) appending the
  result rows; hooks run unlocked, so a concurrent second executor
  immediately sees the consumed plan and is refused instead of
  blocking behind hook execution, and concurrent appends never
  interleave. ``--dry-run`` holds the lock only while reading its
  snapshot, writes no ledger rows and never consumes, but may
  create the ``.lock`` sidecar file. The bounded wait is
  ``--lock-timeout-seconds`` (default 30, range [0, 3600], strict
  validation, no "never lock" / "wait forever" setting); on
  timeout nothing executes and no ledger row is written (fail
  closed), and the error names the lock path and timeout. If the
  result-row append cannot acquire the lock after hooks ran, that
  also fails loud: the consumption marker is already durable, so
  the plan cannot replay, but the result rows are missing.
- Crash durability (M65): ledger rows are never batched to the
  end of the plan. Rejected rows are appended inside the decision
  critical section (with the consumption marker when one is
  written). Immediately before each hook starts, an
  ``action_started`` write-ahead row (plan/action fingerprints,
  subject, argv) is appended and fsynced under the ledger lock;
  if that append fails, the hook and every later hook do not run
  (fail closed). Immediately after each hook finishes, its result
  row is appended under the lock; if that append fails, later
  hooks do not run and the error is loud. An executor killed
  mid-plan therefore leaves the marker, a started row for every
  hook that may have run, and a result row for every hook that
  finished -- and because ``action_started`` carries the action
  fingerprint and ``executed_at``, a crashed action still counts
  for per-fingerprint cooldown, so a fresh plan cannot re-run it
  inside the cooldown window. A started row with no matching
  result row means "outcome uncertain; do not assume it ran or
  did not run".

- Bounded ledger retention (M73): opt-in ``--ledger-max-entries N``
  bounds the ledger to N physical lines. Inside the M64 lock,
  before deciding and again after this plan's appends, an
  oversized ledger is atomically compacted (temp + fsync +
  replace) to one ``ledger_checkpoint`` row plus the newest
  N-1 rows. The checkpoint carries the pruned prefix's exact
  safety state -- consumed plan fingerprints (M63 anti-replay),
  per-fingerprint latest ``executed_at`` (cooldown, including
  M65 started rows) -- and the exact audit aggregate (counts,
  pending started rows, anomalies, pruned plan row references),
  so compaction changes no decision and no audit finding.
  Consumed-plan identity expires only once it is provably
  irrelevant: a plan consumed more than ``MAX_PLAN_AGE_S`` +
  future-skew (86460s) ago would be rejected as stale under
  every legal policy (its ``generated_at`` was at most 60s
  ahead of consumption), so dropping it cannot enable a
  replay; expiries are counted in the checkpoint, never
  silent. Cooldown state never expires (``cooldown_s`` has
  no policy cap). A corrupt ledger or malformed checkpoint
  fails closed before anything executes and is never
  destroyed by retention. Without the flag, behaviour and
  outcome shape are exactly pre-M73.
- Checkpoint state horizon (M74): M73 bounds physical lines,
  but the checkpoint row itself grew monotonically -- the
  cooldown map, pending orphans, anomalies, legacy refs and
  per-row pruned-plan refs never expired. Opt-in
  ``--ledger-state-horizon-seconds H`` (only with
  ``--ledger-max-entries``) expires that state once it is
  provably decision-irrelevant: the policy ``cooldown_s``
  must be <= H (else config error, exit 2, nothing runs),
  and a cooldown entry older than H can never trigger the
  ``now - last < cooldown_s`` rejection under any such
  policy, so dropping it changes no decision. Orphan /
  anomaly / legacy / pruned-plan detail older than H expires
  the same way; every expiry is counted in the checkpoint
  and surfaced by the audit, never silent, and state with
  no finite timestamp never expires. The checkpoint records
  ``cooldown_horizon_s``; any later run (including
  ``--dry-run`` and runs without the flag) whose policy
  cooldown exceeds the recorded horizon fails closed,
  because expired cooldown state cannot prove "not
  cooling". Consumed-plan anti-replay expiry is unchanged
  (M73 horizon). Without the flag, cooldown state still
  never expires and behaviour is exactly M73.

- Bounded hook execution (M75): a hook's stdout/stderr are
  drained streaming and only a bounded tail buffer is kept
  (the recorded tail is still the last ``TAIL_CHARS``
  characters), with total observed bytes counted; output
  beyond the buffer is discarded and marked
  ``hook_output_truncated`` on the result row, so a spewing
  hook cannot OOM the executor mid-plan (previously the
  whole output was captured in memory before tailing). The
  hook runs in its own session/process group with stdin
  from DEVNULL; on timeout the whole group is terminated
  (SIGTERM, bounded grace, then SIGKILL), so a child the
  hook spawned cannot act after the ledger recorded
  ``timeout`` -- previously only the direct child was
  killed and grandchildren survived. After the hook exits,
  draining waits only a bounded grace, so a grandchild
  holding the pipes cannot stall the executor. Small-output
  hooks keep exactly the pre-M75 result shape; spawn
  failure and non-zero exit semantics are unchanged.
  (Windows has no process groups in stdlib: the hook gets
  a new process group and timeout terminates the hook
  itself; tree reclamation there is best-effort.)
- Torn-tail recovery (M81): a crash can tear the final ledger
  append (partial line, no newline). Exactly that one
  unterminated, unparsable final line is dropped and counted
  (``torn_tail_dropped``) instead of bricking every later
  execution, compaction and audit; a valid unterminated final
  row is accepted. Dropping it cannot weaken safety: appends
  are write-ahead, so the torn row never took effect -- a torn
  ``plan_consumed`` marker means no hook ran yet, a torn
  ``action_started`` means its hook did not start (the intact
  marker still blocks replay), and a torn result row leaves
  the intact started row carrying cooldown and the audit
  orphan. Decisions over the intact prefix are therefore
  identical. Appends repair the tail first under the M64 lock
  (truncate torn, seal valid) and write each batch as one
  binary write + fsync; compaction drops the torn tail and
  records the cumulative count on the checkpoint (only when
  > 0). Newline-terminated corruption anywhere, including the
  last line, and mid-ledger corruption still fail closed with
  zero hooks: a complete corrupt line is tampering or disk
  damage, not a crash tear.

Stdlib only, no network, no LLM. No existing subcommand signature,
CLI name, bin path, ``OPENSWARM_*`` variable or SKILL contract
changes; this is a new standalone entry, like the planner.
"""

import argparse
import collections
import contextlib
try:
    import fcntl
except ImportError:  # Windows: no fcntl; _flock() falls back to msvcrt.
    fcntl = None
    import msvcrt
import hashlib
import json
import os
import re
import math
import signal
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import guardian_recovery as planner  # noqa: E402

SCHEMA = "guardian-recovery-exec/1"
LEDGER_SCHEMA = "guardian-recovery-ledger/1"
MAX_PLAN_ACTIONS = 1000
MAX_TIMEOUT_S = 3600
DEFAULT_TIMEOUT_S = 60
TAIL_CHARS = 500
# M75 bounded hook execution: per-stream tail buffer kept in
# memory while draining (comfortably decodes TAIL_CHARS even
# for 4-byte UTF-8), the SIGTERM grace before SIGKILLing a
# timed-out hook's process group, and the drain grace after
# the hook exits before a pipe-holding grandchild is cut off.
HOOK_TAIL_BUFFER_BYTES = 8192
HOOK_KILL_GRACE_S = 2.0
HOOK_DRAIN_GRACE_S = 1.0
_HOOK_READ_CHUNK = 65536
MAX_FUTURE_SKEW_S = 60
DEFAULT_LOCK_TIMEOUT_S = 30.0
MAX_LOCK_TIMEOUT_S = 3600.0
LOCK_POLL_INTERVAL_S = 0.05
# M73 ledger retention bounds: at least a checkpoint plus one
# retained row; the cap keeps a typo from silently disabling
# the bound the operator asked for (M72 history pattern).
MIN_LEDGER_MAX_ENTRIES = 2
MAX_LEDGER_MAX_ENTRIES = 1000000
# M74 state-horizon bounds: at least a second of retained
# state; the cap (one year) keeps a typo from silently
# disabling the expiry the operator asked for.
MIN_STATE_HORIZON_S = 1
MAX_STATE_HORIZON_S = 31536000
CHECKPOINT_RESULT = "ledger_checkpoint"
# A consumed plan may be forgotten only after this horizon:
# max_plan_age_s is capped at planner.MAX_PLAN_AGE_S and a
# plan's generated_at may be at most MAX_FUTURE_SKEW_S ahead
# of consumption, so past the horizon every replay is stale
# under every legal policy (M62 + M63 proof in module doc).
CONSUMED_RETENTION_HORIZON_S = planner.MAX_PLAN_AGE_S \
    + MAX_FUTURE_SKEW_S
_RESULT_RESULTS = ("executed", "failed", "timeout")
_KNOWN_RESULTS = _RESULT_RESULTS + (
    "rejected", "plan_consumed", "action_started")
_PLACEHOLDER = re.compile(r"\{([^{}]*)\}")
_ALLOWED_PLACEHOLDERS = ("subject", "work_item")


class LedgerLockTimeout(ValueError):
    """Ledger lock not acquired within the bounded wait (M64).

    Fail loud (exit 2): proceeding unlocked would let two
    executors both observe "not consumed" and double-run hooks,
    and blocking forever would stall behind a stuck peer.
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

    Mirrors ``guardian_fingerprint._flock`` (M58): POSIX uses
    flock(2) via fcntl; Windows has no flock, so msvcrt.locking
    on byte 0 is the closest equivalent. Non-blocking contention
    is normalised to BlockingIOError on both platforms.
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
    """Validated lock wait seconds or raise ValueError (M64).

    ``None`` means the default bounded wait. Illegal values
    (bool, negative, non-finite, non-numeric, beyond the bound)
    fail loud; they are never silently clamped, and there is no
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
def ledger_lock(ledger_path, timeout_seconds=None):
    """Hold the ``<ledger>.lock`` sidecar lock (M64, #428).

    Polls a non-blocking exclusive lock until ``timeout_seconds``
    (default DEFAULT_LOCK_TIMEOUT_S) elapses, then raises
    LedgerLockTimeout naming the lock path and timeout. The lock
    file is created if absent and never unlinked. The lock is
    released on exit however the body ends; the fd is
    non-inheritable (PEP 446) and hooks run with close_fds, so a
    hook child cannot keep the lock alive past this process.
    """
    timeout = validate_lock_timeout(timeout_seconds)
    lock_path = ledger_path + ".lock"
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
                    raise LedgerLockTimeout(
                        "recovery ledger lock %s is held by another "
                        "process and was not released within %g s; "
                        "refusing to proceed unlocked (nothing "
                        "executed, no ledger rows written)"
                        % (lock_path, timeout))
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


def _validate_hooks(policy):
    hooks = policy.get("hooks")
    if hooks is None:
        return {}
    if not isinstance(hooks, dict):
        raise ValueError("policy hooks must be a JSON object")
    validated = {}
    for action, hook in hooks.items():
        if action not in planner.ACTIONS:
            raise ValueError(
                "policy hook action %r is not one of %s"
                % (action, list(planner.ACTIONS)))
        if not isinstance(hook, dict):
            raise ValueError("policy hook %s must be a JSON object" % action)
        argv = hook.get("argv")
        if not isinstance(argv, list) or not argv or \
                any(not isinstance(part, str) or not part for part in argv):
            raise ValueError(
                "policy hook %s argv must be a non-empty list of "
                "non-empty strings" % action)
        for part in argv:
            for name in _PLACEHOLDER.findall(part):
                if name not in _ALLOWED_PLACEHOLDERS:
                    raise ValueError(
                        "policy hook %s placeholder {%s} not allowed; "
                        "only {subject} and {work_item}" % (action, name))
        timeout = hook.get("timeout_s", DEFAULT_TIMEOUT_S)
        if isinstance(timeout, bool) or \
                not isinstance(timeout, (int, float)) or \
                timeout <= 0 or timeout > MAX_TIMEOUT_S:
            raise ValueError(
                "policy hook %s timeout_s must be a number in (0, %d]"
                % (action, MAX_TIMEOUT_S))
        validated[action] = {"argv": list(argv),
                             "timeout_s": float(timeout)}
    return validated


def _expected_fingerprint(action_entry):
    evidence = action_entry.get("evidence")
    if not isinstance(evidence, dict):
        return None
    if evidence.get("work_item"):
        seed = "work:%s" % evidence["work_item"]
    elif evidence.get("episode_started_at") is not None:
        seed = evidence["episode_started_at"]
    else:
        return None
    return planner._fingerprint(
        action_entry.get("subject"), action_entry.get("action"), seed)


def plan_fingerprint(plan):
    """Stable identity of one minted plan (M63).

    Hash of the canonical plan content (schema + ``generated_at`` +
    actions). Distinct from the per-action ``fingerprint`` (subject
    + action + episode): two plans carrying the same actions but
    minted at different times are different plans, and any content
    change changes this fingerprint.
    """
    canonical = json.dumps(
        {"schema": plan.get("schema"),
         "generated_at": plan.get("generated_at"),
         "actions": plan.get("actions")},
        sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _ledger_state(ledger_path, cooldown_s=None):
    """(latest executed_at by fingerprint, consumed fps, torn).

    A corrupt line (non-JSON or non-object) raises ``ValueError``:
    if the ledger cannot be read back whole, "not consumed" cannot
    be proven, so execution fails closed (M63). Legacy rows without
    ``plan_fingerprint`` simply contribute no consumption marker.
    Every row carrying a fingerprint and ``executed_at`` counts
    toward cooldown, including M65 ``action_started`` rows: an
    action whose executor crashed mid-hook is still cooling down.
    An M73 ``ledger_checkpoint`` row contributes its pruned
    prefix's consumed set and cooldown map exactly; a malformed
    checkpoint fails closed the same way. The one exception is
    the M81 torn final line: write-ahead append order proves it
    never took effect, so it is dropped and counted in ``torn``
    and the intact prefix decides exactly as before.
    """
    latest = {}
    consumed = set()
    entries, _blank, torn = _read_ledger_entries(ledger_path)
    for entry in entries:
        if entry.get("result") == CHECKPOINT_RESULT:
            seed = _checkpoint_seed(entry)
            horizon = seed["cooldown_horizon_s"]
            if horizon is not None and cooldown_s is not None \
                    and cooldown_s > horizon:
                raise ValueError(
                    "recovery ledger checkpoint expired cooldown "
                    "state beyond a %gs horizon (M74) but policy "
                    "cooldown_s is %gs; expired state cannot prove "
                    "an action is not cooling, failing closed, "
                    "nothing executes" % (horizon, cooldown_s))
            consumed.update(seed["consumed"])
            for fingerprint, ts in seed["latest"].items():
                if fingerprint not in latest \
                        or ts > latest[fingerprint]:
                    latest[fingerprint] = ts
            continue
        if entry.get("result") == "plan_consumed" \
                and entry.get("plan_fingerprint"):
            consumed.add(entry["plan_fingerprint"])
        fingerprint = entry.get("fingerprint")
        ts = entry.get("executed_at")
        if fingerprint and isinstance(ts, (int, float)) \
                and not isinstance(ts, bool):
            if fingerprint not in latest or ts > latest[fingerprint]:
                latest[fingerprint] = float(ts)
    return latest, consumed, torn


def _parse_ledger_line(raw, ledger_path, lineno):
    """One terminated ledger line (bytes) -> entry dict, or raise."""
    try:
        entry = json.loads(raw.decode("utf-8"))
    except ValueError:
        raise ValueError(
            "recovery ledger %s line %d is corrupt (not "
            "JSON); failing closed, nothing executes"
            % (ledger_path, lineno))
    if not isinstance(entry, dict):
        raise ValueError(
            "recovery ledger %s line %d is corrupt (not a "
            "JSON object); failing closed, nothing executes"
            % (ledger_path, lineno))
    return entry


def _ledger_tail(fd, size):
    """(offset, tail bytes) of the unterminated final segment.

    Scans backwards in growing chunks so repairing a torn tail
    on a huge ledger (or a huge checkpoint row) stays cheap.
    ``tail`` is empty when the file ends with a newline.
    """
    chunk = 65536
    while True:
        start = max(0, size - chunk)
        os.lseek(fd, start, os.SEEK_SET)
        data = b""
        while len(data) < size - start:
            piece = os.read(fd, size - start - len(data))
            if not piece:
                break
            data += piece
        cut = data.rfind(b"\n")
        if cut >= 0:
            return start + cut + 1, data[cut + 1:]
        if start == 0:
            return 0, data
        chunk *= 4


def _append_ledger_rows(ledger_path, rows):
    """Append rows as one binary write + fsync; return torn count.

    Caller must hold the M64 ledger lock. Torn-tail repair
    (M81): appending onto a crash-torn partial line would seal
    a permanently corrupt merged line, so an unterminated tail
    is first truncated back to the last newline when it does
    not parse as an entry, or sealed with the missing newline
    when it does. The whole batch is one ``os.write`` (looped
    only on short writes), so a crash can tear at most the
    final line, which the read path then drops.
    """
    parent = os.path.dirname(os.path.abspath(ledger_path))
    os.makedirs(parent, exist_ok=True)
    payload = "".join(
        json.dumps(record, sort_keys=True) + "\n"
        for record in rows).encode("utf-8")
    # O_BINARY: tail repair does byte-exact lseek/read/truncate;
    # Windows text mode would translate \n and shift offsets.
    fd = os.open(ledger_path, os.O_CREAT | os.O_APPEND | os.O_RDWR
                 | getattr(os, "O_BINARY", 0))
    torn = 0
    try:
        size = os.fstat(fd).st_size
        if size:
            offset, tail = _ledger_tail(fd, size)
            if tail.strip():
                try:
                    _parse_ledger_line(tail.strip(), ledger_path, 0)
                except ValueError:
                    os.ftruncate(fd, offset)
                    torn = 1
                else:
                    os.write(fd, b"\n")
        written = os.write(fd, payload)
        while written < len(payload):  # short write: finish it
            written += os.write(fd, payload[written:])
        os.fsync(fd)
    finally:
        os.close(fd)
    return torn

# ---------------------------------------------------------------------------
# Bounded ledger retention (M73, #473): exact safety checkpoint
# ---------------------------------------------------------------------------

def validate_ledger_max_entries(value):
    """Opt-in ledger bound (M73) or raise ValueError.

    ``None`` (the default) means unbounded, exactly pre-M73. A
    given value must be an integer in
    [MIN_LEDGER_MAX_ENTRIES, MAX_LEDGER_MAX_ENTRIES]: anything
    else is a config error (exit 2), never a silent clamp,
    because clamping a retention bound either destroys ledger
    history the operator meant to keep or keeps history they
    meant to bound.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) \
            or not MIN_LEDGER_MAX_ENTRIES <= value \
            <= MAX_LEDGER_MAX_ENTRIES:
        raise ValueError(
            "--ledger-max-entries must be an integer between %d "
            "and %d" % (MIN_LEDGER_MAX_ENTRIES,
                        MAX_LEDGER_MAX_ENTRIES))
    return value


def validate_ledger_state_horizon(value):
    """Opt-in checkpoint state horizon seconds (M74).

    ``None`` (the default) means state never expires, exactly
    M73. A given value must be an integer in
    [MIN_STATE_HORIZON_S, MAX_STATE_HORIZON_S]: anything else
    is a config error (exit 2), never a silent clamp, because
    clamping a horizon either expires safety state earlier
    than the operator proved safe or keeps state they meant
    to bound.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) \
            or not MIN_STATE_HORIZON_S <= value \
            <= MAX_STATE_HORIZON_S:
        raise ValueError(
            "--ledger-state-horizon-seconds must be an integer "
            "between %d and %d" % (MIN_STATE_HORIZON_S,
                                   MAX_STATE_HORIZON_S))
    return value


def _is_finite_number(value):
    return isinstance(value, (int, float)) \
        and not isinstance(value, bool) and math.isfinite(value)


def _empty_seed():
    return {"pruned_rows": 0, "blank_lines": 0, "by_result": {},
            "consumed": {}, "latest": {}, "paired_results": 0,
            "legacy_results": [], "pending_started": [],
            "anomalies": [], "plan_row_counts": {},
            "pruned_plans": {}, "first_started_at": None,
            "last_executed_at": None,
            "expired_consumed_plans": 0, "expired_plans": 0,
            "cooldown_horizon_s": None,
            "expired_cooldown_fingerprints": 0,
            "expired_orphans": 0, "expired_anomalies": 0,
            "expired_legacy_results": 0, "expired_plan_refs": 0,
            "expired_plan_ref_counts": {},
            "torn_tail_dropped": 0}


def _row_ref(entry, line, with_argv=False):
    ref = {"line": line, "result": entry.get("result"),
           "action": entry.get("action"),
           "subject": entry.get("subject"),
           "fingerprint": entry.get("fingerprint"),
           "plan_fingerprint": entry.get("plan_fingerprint"),
           "executed_at": entry.get("executed_at")}
    if with_argv:
        ref["argv"] = entry.get("argv")
    return ref


def _checkpoint_seed(entry):
    """Validated seed dict from a checkpoint row, or ValueError.

    A malformed checkpoint is treated like a corrupt ledger
    line: if the safety state cannot be read back whole,
    "not consumed" cannot be proven, so execution fails
    closed (M63/M73). The audit catches this and reports a
    ``malformed_checkpoint`` anomaly instead of raising.
    """
    def bad(field):
        raise ValueError(
            "recovery ledger checkpoint field %r is malformed; "
            "failing closed, nothing executes" % field)

    def count(field):
        value = entry.get(field)
        if isinstance(value, bool) or not isinstance(value, int) \
                or value < 0:
            bad(field)
        return value

    def count_map(field):
        value = entry.get(field)
        if not isinstance(value, dict) or any(
                not isinstance(k, str) or isinstance(v, bool)
                or not isinstance(v, int) or v < 0
                for k, v in value.items()):
            bad(field)
        return dict(value)

    def ref_list(field, with_argv=False):
        value = entry.get(field)
        if not isinstance(value, list):
            bad(field)
        refs = []
        for ref in value:
            if not isinstance(ref, dict) \
                    or isinstance(ref.get("line"), bool) \
                    or not isinstance(ref.get("line"), int):
                bad(field)
            refs.append(dict(ref))
        return refs

    seed = _empty_seed()
    seed["pruned_rows"] = count("pruned_rows")
    seed["blank_lines"] = count("blank_lines")
    seed["by_result"] = count_map("by_result")
    seed["plan_row_counts"] = count_map("plan_row_counts")
    seed["paired_results"] = count("paired_results")
    seed["expired_consumed_plans"] = count("expired_consumed_plans")
    seed["expired_plans"] = count("expired_plans")
    # M74 fields are optional: an M73 checkpoint has none and
    # reads exactly as before. Present-but-malformed fails
    # closed like every other checkpoint field.
    for field in ("expired_cooldown_fingerprints",
                  "expired_orphans", "expired_anomalies",
                  "expired_legacy_results", "expired_plan_refs"):
        if field in entry:
            seed[field] = count(field)
    if "expired_plan_ref_counts" in entry:
        seed["expired_plan_ref_counts"] = \
            count_map("expired_plan_ref_counts")
    # M81 field is optional: a pre-M81 checkpoint has none and
    # reads exactly as before. Present-but-malformed fails
    # closed like every other checkpoint field.
    if "torn_tail_dropped" in entry:
        seed["torn_tail_dropped"] = count("torn_tail_dropped")
    if "cooldown_horizon_s" in entry:
        horizon = entry.get("cooldown_horizon_s")
        if horizon is not None and (
                not _is_finite_number(horizon) or horizon <= 0):
            bad("cooldown_horizon_s")
        seed["cooldown_horizon_s"] = \
            float(horizon) if horizon is not None else None
    consumed = entry.get("consumed")
    if not isinstance(consumed, dict):
        bad("consumed")
    for pfp, info in consumed.items():
        if not isinstance(pfp, str) or not isinstance(info, dict) \
                or isinstance(info.get("line"), bool) \
                or not isinstance(info.get("line"), int) \
                or not (info.get("consumed_at") is None
                        or _is_finite_number(info.get("consumed_at"))):
            bad("consumed")
        seed["consumed"][pfp] = {
            "line": info["line"],
            "consumed_at": info.get("consumed_at")}
    latest = entry.get("latest_executed_at")
    if not isinstance(latest, dict) or any(
            not isinstance(k, str) or not _is_finite_number(v)
            for k, v in latest.items()):
        bad("latest_executed_at")
    seed["latest"] = {k: float(v) for k, v in latest.items()}
    seed["legacy_results"] = ref_list("legacy_results")
    seed["pending_started"] = ref_list("pending_started", True)
    anomalies = entry.get("anomalies")
    if not isinstance(anomalies, list) or any(
            not isinstance(item, dict) for item in anomalies):
        bad("anomalies")
    seed["anomalies"] = [dict(item) for item in anomalies]
    pruned_plans = entry.get("pruned_plans")
    if not isinstance(pruned_plans, dict):
        bad("pruned_plans")
    for pfp, refs in pruned_plans.items():
        if not isinstance(pfp, str) or not isinstance(refs, list) \
                or any(not isinstance(ref, dict)
                       or isinstance(ref.get("line"), bool)
                       or not isinstance(ref.get("line"), int)
                       for ref in refs):
            bad("pruned_plans")
        seed["pruned_plans"][pfp] = [dict(ref) for ref in refs]
    for field in ("first_started_at", "last_executed_at"):
        value = entry.get(field)
        if value is not None and not _is_finite_number(value):
            bad(field)
        seed[field] = float(value) if value is not None else None
    return seed


def _merge_seeds(seeds):
    """Merge checkpoint seeds in ledger order into one seed."""
    merged = _empty_seed()
    for seed in seeds:
        merged["pruned_rows"] += seed["pruned_rows"]
        merged["blank_lines"] += seed["blank_lines"]
        for key, value in seed["by_result"].items():
            merged["by_result"][key] = \
                merged["by_result"].get(key, 0) + value
        for key, value in seed["plan_row_counts"].items():
            merged["plan_row_counts"][key] = \
                merged["plan_row_counts"].get(key, 0) + value
        for pfp, info in seed["consumed"].items():
            if pfp not in merged["consumed"]:
                merged["consumed"][pfp] = dict(info)
        for fp, ts in seed["latest"].items():
            if fp not in merged["latest"] \
                    or ts > merged["latest"][fp]:
                merged["latest"][fp] = ts
        merged["paired_results"] += seed["paired_results"]
        merged["legacy_results"].extend(seed["legacy_results"])
        merged["pending_started"].extend(seed["pending_started"])
        merged["anomalies"].extend(seed["anomalies"])
        for pfp, refs in seed["pruned_plans"].items():
            merged["pruned_plans"].setdefault(pfp, []).extend(refs)
        if seed["first_started_at"] is not None and (
                merged["first_started_at"] is None
                or seed["first_started_at"]
                < merged["first_started_at"]):
            merged["first_started_at"] = seed["first_started_at"]
        if seed["last_executed_at"] is not None:
            merged["last_executed_at"] = seed["last_executed_at"]
        merged["torn_tail_dropped"] += seed["torn_tail_dropped"]
        merged["expired_consumed_plans"] += \
            seed["expired_consumed_plans"]
        merged["expired_plans"] += seed["expired_plans"]
        for field in ("expired_cooldown_fingerprints",
                      "expired_orphans", "expired_anomalies",
                      "expired_legacy_results",
                      "expired_plan_refs"):
            merged[field] += seed[field]
        for key, value in \
                seed["expired_plan_ref_counts"].items():
            merged["expired_plan_ref_counts"][key] = \
                merged["expired_plan_ref_counts"].get(key, 0) \
                + value
        if seed["cooldown_horizon_s"] is not None and (
                merged["cooldown_horizon_s"] is None
                or seed["cooldown_horizon_s"]
                < merged["cooldown_horizon_s"]):
            merged["cooldown_horizon_s"] = \
                seed["cooldown_horizon_s"]
    merged["pending_started"].sort(key=lambda ref: ref["line"])
    return merged


def _seed_from_prefix(entries, blank_lines, now,
                      state_horizon_s=None, torn_tail_dropped=0):
    """Exact seed for a pruned prefix (M73).

    ``entries`` are parsed rows in ledger order carrying
    logical ``_line`` numbers; existing checkpoint rows merge
    their seeds, plain rows are folded in with the audit's
    own classification rules (field shape, duplicate
    consumption, FIFO started/result pairing, legacy
    results), so the audit report over checkpoint + tail
    reproduces the unpruned report. Plan identity older
    than the safety horizon expires here (counted, never
    silent); pending started rows, anomalies and cooldown
    state never expire.
    """
    seeds = []
    plain = []
    for entry in entries:
        if entry.get("result") == CHECKPOINT_RESULT:
            seeds.append(_checkpoint_seed(entry))
        else:
            plain.append(entry)
    seed = _merge_seeds(seeds)
    # M81: a torn tail dropped by this compaction joins the
    # cumulative count earlier checkpoints recorded.
    seed["torn_tail_dropped"] += torn_tail_dropped
    seed["blank_lines"] += blank_lines
    seed["pruned_rows"] += len(plain)

    first_started = seed["first_started_at"]
    for entry in plain:
        if entry.get("result") == "action_started" \
                and _is_finite_number(entry.get("executed_at")):
            ts = float(entry["executed_at"])
            if first_started is None or ts < first_started:
                first_started = ts
    seed["first_started_at"] = first_started

    # Legacy results from an earlier checkpoint are
    # reclassified against the overall first started row: a
    # started row pruned later but timestamped earlier
    # (regression) can turn a legacy result into an anomaly.
    legacy = []
    for ref in seed["legacy_results"]:
        ts = ref.get("executed_at")
        if first_started is None or (_is_finite_number(ts)
                                     and float(ts) < first_started):
            legacy.append(ref)
        else:
            seed["anomalies"].append(
                dict(ref, kind="result_without_started"))
    seed["legacy_results"] = legacy

    pending = collections.defaultdict(collections.deque)
    for ref in seed["pending_started"]:
        pending[(ref.get("plan_fingerprint"),
                 ref.get("fingerprint"))].append(ref)
    previous_ts = seed["last_executed_at"]
    for entry in plain:
        line = entry["_line"]
        result = entry.get("result")
        key = result if isinstance(result, str) else "<missing>"
        seed["by_result"][key] = seed["by_result"].get(key, 0) + 1
        pfp = entry.get("plan_fingerprint")
        if pfp:
            seed["plan_row_counts"][pfp] = \
                seed["plan_row_counts"].get(pfp, 0) + 1
            if entry.get("fingerprint"):
                seed["pruned_plans"].setdefault(pfp, []).append(
                    _row_ref(entry, line))
        ts = entry.get("executed_at")
        if result not in _KNOWN_RESULTS:
            seed["anomalies"].append(
                dict(_row_ref(entry, line), kind="unknown_result"))
        if not _is_finite_number(ts):
            seed["anomalies"].append(dict(
                _row_ref(entry, line),
                kind="missing_executed_at"))
        else:
            if previous_ts is not None and float(ts) < previous_ts:
                seed["anomalies"].append(dict(
                    _row_ref(entry, line),
                    kind="timestamp_regression",
                    previous_executed_at=previous_ts))
            previous_ts = float(ts)
        if result in ("action_started",) + _RESULT_RESULTS \
                + ("rejected",):
            if not entry.get("fingerprint") \
                    or not entry.get("subject") \
                    or not entry.get("action"):
                seed["anomalies"].append(dict(
                    _row_ref(entry, line),
                    kind="missing_action_fields"))
        if result == "plan_consumed":
            if not pfp:
                seed["anomalies"].append(dict(
                    _row_ref(entry, line),
                    kind="missing_plan_fingerprint"))
            elif pfp in seed["consumed"]:
                seed["anomalies"].append(dict(
                    _row_ref(entry, line),
                    kind="duplicate_plan_consumed",
                    first_line=seed["consumed"][pfp]["line"]))
            else:
                seed["consumed"][pfp] = {
                    "line": line,
                    "consumed_at": float(ts)
                    if _is_finite_number(ts) else None}
        fingerprint = entry.get("fingerprint")
        if fingerprint and _is_finite_number(ts):
            if fingerprint not in seed["latest"] \
                    or float(ts) > seed["latest"][fingerprint]:
                seed["latest"][fingerprint] = float(ts)
        pair_key = (pfp, fingerprint)
        if result == "action_started":
            pending[pair_key].append(
                _row_ref(entry, line, with_argv=True))
        elif result in _RESULT_RESULTS:
            if pending.get(pair_key):
                pending[pair_key].popleft()
                seed["paired_results"] += 1
            elif first_started is None or (
                    _is_finite_number(ts)
                    and float(ts) < first_started):
                seed["legacy_results"].append(_row_ref(entry, line))
            else:
                seed["anomalies"].append(dict(
                    _row_ref(entry, line),
                    kind="result_without_started"))
    seed["last_executed_at"] = previous_ts
    seed["pending_started"] = sorted(
        (ref for queue in pending.values() for ref in queue),
        key=lambda ref: ref["line"])

    # State-horizon expiry (M74): only with an explicit
    # horizon, which the caller has already proven >= the
    # policy cooldown, so an expired cooldown entry could
    # not have rejected anything. Detail state (orphans,
    # anomalies, legacy refs, pruned-plan refs) expires on
    # the same horizon; every drop is counted. State with
    # no finite timestamp has no proof of age and never
    # expires.
    if state_horizon_s is not None:
        if seed["cooldown_horizon_s"] is None or \
                state_horizon_s < seed["cooldown_horizon_s"]:
            seed["cooldown_horizon_s"] = float(state_horizon_s)

        def _expired(ts):
            return _is_finite_number(ts) and \
                now - float(ts) > state_horizon_s

        kept_latest = {}
        for fp, ts in seed["latest"].items():
            if _expired(ts):
                seed["expired_cooldown_fingerprints"] += 1
            else:
                kept_latest[fp] = ts
        seed["latest"] = kept_latest
        kept_pending = []
        for ref in seed["pending_started"]:
            if _expired(ref.get("executed_at")):
                seed["expired_orphans"] += 1
            else:
                kept_pending.append(ref)
        seed["pending_started"] = kept_pending
        kept_anomalies = []
        for item in seed["anomalies"]:
            if _expired(item.get("executed_at")):
                seed["expired_anomalies"] += 1
            else:
                kept_anomalies.append(item)
        seed["anomalies"] = kept_anomalies
        kept_legacy = []
        for ref in seed["legacy_results"]:
            if _expired(ref.get("executed_at")):
                seed["expired_legacy_results"] += 1
            else:
                kept_legacy.append(ref)
        seed["legacy_results"] = kept_legacy
        for pfp in list(seed["pruned_plans"]):
            kept_refs = []
            for ref in seed["pruned_plans"][pfp]:
                if _expired(ref.get("executed_at")):
                    seed["expired_plan_refs"] += 1
                    seed["expired_plan_ref_counts"][pfp] = \
                        seed["expired_plan_ref_counts"].get(
                            pfp, 0) + 1
                else:
                    kept_refs.append(ref)
            if kept_refs:
                seed["pruned_plans"][pfp] = kept_refs
            else:
                del seed["pruned_plans"][pfp]

    # Safety-horizon expiry of plan identity (see module
    # doc): only when the newest evidence for the plan is
    # older than the horizon and no orphan is pending.
    pending_plans = {ref.get("plan_fingerprint")
                     for ref in seed["pending_started"]}
    for pfp in sorted(set(seed["consumed"])
                      | set(seed["pruned_plans"])):
        if pfp in pending_plans:
            continue
        stamps = []
        info = seed["consumed"].get(pfp)
        if info is not None:
            if info["consumed_at"] is None:
                continue  # no proof; never expire
            stamps.append(info["consumed_at"])
        refs = seed["pruned_plans"].get(pfp, [])
        if any(not _is_finite_number(ref.get("executed_at"))
               for ref in refs):
            continue
        stamps.extend(float(ref["executed_at"]) for ref in refs)
        if not stamps or now - max(stamps) \
                <= CONSUMED_RETENTION_HORIZON_S:
            continue
        if seed["consumed"].pop(pfp, None) is not None:
            seed["expired_consumed_plans"] += 1
        if seed["pruned_plans"].pop(pfp, None) is not None:
            seed["expired_plans"] += 1
        seed["plan_row_counts"].pop(pfp, None)
        seed["expired_plan_ref_counts"].pop(pfp, None)
    return seed


def _checkpoint_row(seed, now):
    row = {
        "schema": LEDGER_SCHEMA, "result": CHECKPOINT_RESULT,
        "action": None, "fingerprint": None,
        "plan_fingerprint": None, "subject": None,
        "work_item": None, "executed_at": None,
        "compacted_at": now,
        "pruned_rows": seed["pruned_rows"],
        "blank_lines": seed["blank_lines"],
        "by_result": seed["by_result"],
        "consumed": seed["consumed"],
        "latest_executed_at": seed["latest"],
        "paired_results": seed["paired_results"],
        "legacy_results": seed["legacy_results"],
        "pending_started": seed["pending_started"],
        "anomalies": seed["anomalies"],
        "plan_row_counts": seed["plan_row_counts"],
        "pruned_plans": seed["pruned_plans"],
        "first_started_at": seed["first_started_at"],
        "last_executed_at": seed["last_executed_at"],
        "expired_consumed_plans": seed["expired_consumed_plans"],
        "expired_plans": seed["expired_plans"],
        "reason": "bounded retention checkpoint (M73): exact "
                  "safety state and audit aggregate of the "
                  "pruned prefix"}
    # M74 fields ride along only once a horizon has applied,
    # so a horizon-free checkpoint is byte-shaped as M73.
    if seed["cooldown_horizon_s"] is not None or \
            seed["expired_cooldown_fingerprints"] or \
            seed["expired_orphans"] or seed["expired_anomalies"] \
            or seed["expired_legacy_results"] or \
            seed["expired_plan_refs"]:
        row.update({
            "cooldown_horizon_s": seed["cooldown_horizon_s"],
            "expired_cooldown_fingerprints":
                seed["expired_cooldown_fingerprints"],
            "expired_orphans": seed["expired_orphans"],
            "expired_anomalies": seed["expired_anomalies"],
            "expired_legacy_results":
                seed["expired_legacy_results"],
            "expired_plan_refs": seed["expired_plan_refs"],
            "expired_plan_ref_counts":
                seed["expired_plan_ref_counts"]})
    # M81 field rides along only once a torn tail was dropped,
    # so a tear-free checkpoint is byte-shaped as before.
    if seed["torn_tail_dropped"]:
        row["torn_tail_dropped"] = seed["torn_tail_dropped"]
    return row


def _read_ledger_entries(ledger_path):
    """(entries, blank_lines, torn_tail_dropped); strict.

    Entries carry physical ``_line`` numbers. A missing file
    is an empty ledger. Corruption raises -- with one
    exception (M81): a torn final line (unterminated and
    unparsable / non-object / torn UTF-8) is the expected
    artifact of a crashed write-ahead append and never took
    effect, so it is dropped and counted instead of bricking
    every later execution and compaction. A valid
    unterminated final row is accepted. Newline-terminated
    corruption anywhere, including the last line, still
    raises: a complete corrupt line is tampering or disk
    damage, not a crash tear.
    """
    entries = []
    blank = 0
    if not ledger_path or not os.path.exists(ledger_path):
        return entries, blank, 0
    with open(ledger_path, "rb") as handle:
        raw = handle.read()
    if not raw:
        return entries, blank, 0
    terminated = raw.endswith(b"\n")
    lines = raw.split(b"\n")
    if terminated:
        lines.pop()  # split artifact after the final newline
    for lineno, line in enumerate(lines, 1):
        stripped = line.strip()
        if not stripped:
            blank += 1
            continue
        if lineno == len(lines) and not terminated:
            try:
                entry = _parse_ledger_line(
                    stripped, ledger_path, lineno)
            except ValueError:
                return entries, blank, 1
        else:
            entry = _parse_ledger_line(
                stripped, ledger_path, lineno)
        entry = dict(entry)
        entry["_line"] = lineno
        entries.append(entry)
    return entries, blank, 0


def _logical_lines(entries):
    """Assign logical ``_line`` numbers in place (M73).

    A checkpoint row represents ``pruned_rows`` logical rows
    and is not itself counted; plain rows after it continue
    the numbering the unpruned ledger had, so audit line
    references stay stable across compaction.
    """
    counter = 0
    for entry in entries:
        if entry.get("result") == CHECKPOINT_RESULT:
            counter += _checkpoint_seed(entry)["pruned_rows"]
            entry["_line"] = counter
        else:
            counter += 1
            entry["_line"] = counter
    return counter


def compact_ledger(ledger_path, max_entries, now=None,
                   state_horizon_s=None):
    """Bound the ledger to ``max_entries`` physical lines.

    Caller must hold the M64 ledger lock. Returns an info
    dict; a ledger already within bound (or missing) is
    untouched. Corrupt input raises before anything is
    written, so a damaged ledger is never destroyed by
    retention. The rewrite is temp + fsync + os.replace in
    the same directory, so a crash leaves the old or the
    new ledger, never a half file. A torn final line (M81)
    is dropped by the rewrite and recorded cumulatively on
    the checkpoint; terminated corruption still raises with
    the file untouched.
    """
    validate_ledger_max_entries(max_entries)
    state_horizon_s = validate_ledger_state_horizon(
        state_horizon_s)
    if now is None:
        now = time.time()
    entries, blank, torn = _read_ledger_entries(ledger_path)
    physical_before = len(entries) + blank + torn
    info = {"max_entries": max_entries,
            "physical_before": physical_before,
            "physical_after": physical_before,
            "pruned_rows": 0, "compacted": False,
            "expired_consumed_plans": 0, "expired_plans": 0,
            "state_horizon_s": state_horizon_s,
            "expired_cooldown_fingerprints": 0,
            "expired_orphans": 0, "expired_anomalies": 0,
            "expired_legacy_results": 0,
            "expired_plan_refs": 0,
            "torn_tail_present": torn,
            "torn_tail_dropped": 0}
    for entry in entries:
        if entry.get("result") == CHECKPOINT_RESULT:
            seed = _checkpoint_seed(entry)
            info["pruned_rows"] += seed["pruned_rows"]
            info["expired_consumed_plans"] += \
                seed["expired_consumed_plans"]
            info["expired_plans"] += seed["expired_plans"]
            for field in ("expired_cooldown_fingerprints",
                          "expired_orphans", "expired_anomalies",
                          "expired_legacy_results",
                          "expired_plan_refs"):
                info[field] += seed[field]
    if physical_before <= max_entries:
        return info
    _logical_lines(entries)
    keep = max_entries - 1
    prefix, tail = entries[:-keep], entries[-keep:]
    # Blank lines are dropped by the rewrite; their logical
    # count is preserved in the checkpoint.
    seed = _seed_from_prefix(prefix, blank, now,
                             state_horizon_s=state_horizon_s,
                             torn_tail_dropped=torn)
    checkpoint = _checkpoint_row(seed, now)
    directory = os.path.dirname(os.path.abspath(ledger_path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=directory, prefix=".guardian-recovery-",
        suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(checkpoint, sort_keys=True)
                         + "\n")
            for entry in tail:
                row = {k: v for k, v in entry.items()
                       if k != "_line"}
                handle.write(json.dumps(row, sort_keys=True)
                             + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, ledger_path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:  # make the rename itself durable where supported
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass
    info.update({
        "torn_tail_dropped": torn,
        "physical_after": 1 + len(tail),
        "pruned_rows": seed["pruned_rows"],
        "compacted": True,
        "expired_consumed_plans": seed["expired_consumed_plans"],
        "expired_plans": seed["expired_plans"],
        "expired_cooldown_fingerprints":
            seed["expired_cooldown_fingerprints"],
        "expired_orphans": seed["expired_orphans"],
        "expired_anomalies": seed["expired_anomalies"],
        "expired_legacy_results": seed["expired_legacy_results"],
        "expired_plan_refs": seed["expired_plan_refs"]})
    return info


def _plan_freshness_rejection(plan, bounds, now):
    """Reason string when the plan is stale, else None (M62).

    Empty plans are never stale: nothing would execute anyway.
    """
    if not plan.get("actions"):
        return None
    generated = plan.get("generated_at")
    if isinstance(generated, bool) or \
            not isinstance(generated, (int, float)) or \
            not math.isfinite(generated):
        return ("plan generated_at missing or malformed (%r); "
                "freshness cannot be verified, nothing executes"
                % (generated,))
    age = now - float(generated)
    if age < -MAX_FUTURE_SKEW_S:
        return ("plan generated_at %.0fs in the future (skew bound "
                "%ds); nothing executes" % (-age, MAX_FUTURE_SKEW_S))
    if age > bounds["max_plan_age_s"]:
        return ("plan is %.0fs old, beyond max_plan_age_s %.0fs; "
                "stale plan, nothing executes"
                % (age, bounds["max_plan_age_s"]))
    return None


def _substitute(argv, subject, work_item):
    return [part.replace("{subject}", subject)
                .replace("{work_item}", work_item or "")
            for part in argv]


def _tail(text):
    if not text:
        return ""
    return text[-TAIL_CHARS:]


class _HookStreamSink:
    """Bounded tail sink for one hook stream (M75).

    Keeps only the last ``HOOK_TAIL_BUFFER_BYTES`` bytes and
    counts every observed byte, so executor memory is
    independent of hook output volume.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._tail = bytearray()
        self.total_bytes = 0
        self.discarded = False

    def feed(self, chunk):
        with self._lock:
            self.total_bytes += len(chunk)
            self._tail.extend(chunk)
            overflow = len(self._tail) - HOOK_TAIL_BUFFER_BYTES
            if overflow > 0:
                del self._tail[:overflow]
                self.discarded = True

    def snapshot(self):
        with self._lock:
            return (bytes(self._tail), self.total_bytes,
                    self.discarded)


def _drain_hook_stream(stream, sink):
    """Drain one hook pipe into ``sink`` until EOF (M75)."""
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
    """Signal the hook's whole process group (M75).

    POSIX: the hook leads its own session/group, so killpg
    reaches children it spawned. Windows stdlib has no
    killpg; terminate/kill the hook itself (best-effort).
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


def _run_hook_bounded(argv, timeout_s):
    """Run one hook with bounded output and tree timeout (M75).

    Returns a dict: ``returncode`` (None on timeout),
    ``timed_out``, ``stdout_tail`` / ``stderr_tail`` (last
    ``TAIL_CHARS`` characters), ``stdout_bytes`` /
    ``stderr_bytes`` (observed totals) and ``truncated``
    (output was discarded past the tail buffer, or a stream
    was still open at the drain-grace cutoff). Raises
    ``OSError`` when the hook cannot start, as before.
    """
    popen_kwargs = {}
    if os.name == "posix":
        popen_kwargs["start_new_session"] = True
    elif hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
        popen_kwargs["creationflags"] = \
            subprocess.CREATE_NEW_PROCESS_GROUP
    proc = subprocess.Popen(
        argv, shell=False, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        **popen_kwargs)
    sinks = {"stdout": _HookStreamSink(),
             "stderr": _HookStreamSink()}
    readers = []
    for name in ("stdout", "stderr"):
        reader = threading.Thread(
            target=_drain_hook_stream,
            args=(getattr(proc, name), sinks[name]),
            daemon=True)
        reader.start()
        readers.append(reader)
    timed_out = False
    try:
        returncode = proc.wait(timeout=timeout_s)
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
    # grandchild inheriting the pipes must not stall us.
    deadline = time.monotonic() + HOOK_DRAIN_GRACE_S
    for reader in readers:
        reader.join(max(0.0, deadline - time.monotonic()))
    truncated = any(reader.is_alive() for reader in readers)
    for name in ("stdout", "stderr"):
        try:
            getattr(proc, name).close()
        except OSError:
            pass
    outcome = {"returncode": returncode, "timed_out": timed_out}
    for name in ("stdout", "stderr"):
        tail_bytes, total, discarded = sinks[name].snapshot()
        # Universal-newline translation, as the pre-M75
        # text-mode capture did (Windows hooks emit CRLF);
        # byte counts stay raw observed bytes.
        text = tail_bytes.decode("utf-8", "replace") \
            .replace("\r\n", "\n").replace("\r", "\n")
        outcome[name + "_tail"] = _tail(text)
        outcome[name + "_bytes"] = total
        truncated = truncated or discarded
    outcome["truncated"] = truncated
    return outcome


def execute_plan(plan, policy=None, ledger_path=None, dry_run=False,
                 now=None, lock_timeout_seconds=None,
                 ledger_max_entries=None,
                 ledger_state_horizon_seconds=None):
    """Execute a bounded recovery plan. Returns a result dict.

    ``policy=None`` executes nothing. Malformed plan/policy raises
    ``ValueError`` (fail loud). Execution requires ``ledger_path``
    unless ``dry_run``; dry-run writes no ledger rows (it may
    create the ``<ledger>.lock`` sidecar, M64).
    ``lock_timeout_seconds`` bounds the ledger-lock wait (default
    DEFAULT_LOCK_TIMEOUT_S); illegal values raise ``ValueError``
    and a lock timeout raises ``LedgerLockTimeout`` with nothing
    executed. ``ledger_max_entries`` (M73) opts into bounded
    ledger retention; it requires a policy and a ledger and is
    refused on ``dry_run`` (which writes no ledger), all as
    ``ValueError`` config errors. The outcome gains a
    ``ledger_retention`` summary only when retention is on.
    """
    lock_timeout = validate_lock_timeout(lock_timeout_seconds)
    ledger_max_entries = validate_ledger_max_entries(
        ledger_max_entries)
    ledger_state_horizon_seconds = \
        validate_ledger_state_horizon(
            ledger_state_horizon_seconds)
    if ledger_state_horizon_seconds is not None and \
            ledger_max_entries is None:
        raise ValueError(
            "--ledger-state-horizon-seconds requires "
            "--ledger-max-entries: state expiry happens during "
            "bounded-retention compaction")
    if ledger_max_entries is not None:
        if policy is None:
            raise ValueError(
                "--ledger-max-entries requires a policy: without "
                "one the executor runs nothing and never touches "
                "the ledger")
        if dry_run:
            raise ValueError(
                "--ledger-max-entries cannot combine with "
                "--dry-run: dry-run writes no ledger rows")
        if not ledger_path:
            raise ValueError(
                "--ledger-max-entries requires a recovery ledger "
                "path (--ledger)")
    if now is None:
        now = time.time()
    if not isinstance(plan, dict) or plan.get("schema") != planner.SCHEMA:
        raise ValueError("plan schema must be %r" % planner.SCHEMA)
    actions = plan.get("actions")
    if not isinstance(actions, list):
        raise ValueError("plan actions must be a list")
    if len(actions) > MAX_PLAN_ACTIONS:
        raise ValueError("plan actions exceed cap %d" % MAX_PLAN_ACTIONS)

    pfp = plan_fingerprint(plan)
    if policy is None:
        return {"schema": SCHEMA, "generated_at": now, "dry_run": dry_run,
                "plan_fingerprint": pfp,
                "policy": None, "results": [],
                "counts": {"planned": len(actions), "executed": 0,
                           "failed": 0, "rejected": 0},
                "note": "no policy configured; executor runs nothing "
                        "by default"}
    bounds = planner.merge_policy(policy)
    if ledger_state_horizon_seconds is not None and \
            bounds["cooldown_s"] > ledger_state_horizon_seconds:
        raise ValueError(
            "policy cooldown_s %g exceeds "
            "--ledger-state-horizon-seconds %d: expiring "
            "cooldown state inside the cooldown window would "
            "silently weaken it; raise the horizon or lower "
            "the cooldown (nothing executed, ledger untouched)"
            % (bounds["cooldown_s"],
               ledger_state_horizon_seconds))
    hooks = _validate_hooks(policy)
    if not dry_run and not ledger_path:
        raise ValueError(
            "execution requires a recovery ledger path (--ledger); "
            "use --dry-run to validate without executing")
    torn_tail_dropped = 0

    def decide():
        """Read ledger state and decide every action (no hooks).

        Runs under the ledger lock when a ledger path is in play
        (M64), so the consumed/cooldown snapshot and the caller's
        write-ahead consumption marker are one critical section.
        Returns (results, queue): results holds every action's
        record in plan order; queue holds (record, hook, argv) for
        actions that will really run (empty on dry-run).
        """
        nonlocal torn_tail_dropped
        prior, consumed, torn_tail_dropped = _ledger_state(
            ledger_path, cooldown_s=bounds["cooldown_s"])
        stale_reason = _plan_freshness_rejection(plan, bounds, now)
        replay_reason = None
        if actions and pfp in consumed:
            replay_reason = (
                "plan %s already consumed (single-consumption, M63); "
                "replay refused, nothing executes -- mint a new plan"
                % pfp)
        results = []
        queue = []
        per_subject = {}
        attempts = 0
        for entry in actions:
            if not isinstance(entry, dict):
                raise ValueError("plan action malformed: %r" % (entry,))
            subject = entry.get("subject")
            action = entry.get("action")
            fingerprint = entry.get("fingerprint")
            evidence = entry.get("evidence") \
                if isinstance(entry.get("evidence"), dict) else {}
            work_item = evidence.get("work_item")
            record = {"schema": LEDGER_SCHEMA, "action": action,
                      "fingerprint": fingerprint,
                      "plan_fingerprint": pfp,
                      "subject": subject,
                      "work_item": work_item, "executed_at": now,
                      "duration_s": 0.0, "exit_code": None}

            def reject(reason, record=record):
                record["result"] = "rejected"
                record["reason"] = reason
                results.append(record)

            if replay_reason is not None:
                reject(replay_reason)
                continue
            if stale_reason is not None:
                reject(stale_reason)
                continue
            if action not in planner.ACTIONS:
                reject("unknown or kill-class action %r; never executed"
                       % (action,))
                continue
            if action not in bounds["allowed_actions"]:
                reject("action %s not in policy allowed_actions %s"
                       % (action, bounds["allowed_actions"]))
                continue
            if not subject or not isinstance(subject, str):
                reject("action subject missing or malformed")
                continue
            expected = _expected_fingerprint(entry)
            if expected is None:
                reject("fingerprint cannot be re-validated: evidence "
                       "has no episode_started_at or work_item")
                continue
            if fingerprint != expected:
                reject("fingerprint mismatch: plan carries %r, "
                       "recomputed %r; tampered or stale plan"
                       % (fingerprint, expected))
                continue
            last = prior.get(fingerprint)
            if last is not None and now - last < bounds["cooldown_s"]:
                reject("same fingerprint executed %.0fs ago, inside "
                       "cooldown %.0fs"
                       % (now - last, bounds["cooldown_s"]))
                continue
            if per_subject.get(subject, 0) >= bounds["per_subject_cap"]:
                reject("per_subject_cap %d reached"
                       % bounds["per_subject_cap"])
                continue
            if attempts >= bounds["max_actions"]:
                reject("max_actions budget %d exhausted"
                       % bounds["max_actions"])
                continue
            hook = hooks.get(action)
            if hook is None:
                reject("no command hook configured for %s; nothing "
                       "runs by default" % action)
                continue

            argv = _substitute(hook["argv"], subject, work_item)
            record["argv"] = argv
            attempts += 1
            per_subject[subject] = per_subject.get(subject, 0) + 1
            results.append(record)
            if dry_run:
                record["result"] = "would_execute"
                record["reason"] = "dry-run: validated, not executed"
            else:
                queue.append((record, hook, argv))
        return results, queue

    retention_start = None
    if ledger_path:
        # Critical section 1 (M64): snapshot + decision + write-ahead
        # consumption marker under the sidecar lock; released before
        # any hook runs so a concurrent executor is refused at once.
        with ledger_lock(ledger_path, lock_timeout):
            if ledger_max_entries is not None:
                # M73: bound a stock oversized ledger before
                # deciding, under the same lock, so the
                # decision snapshot reads the checkpointed
                # state. Corrupt stock raises here: fail
                # closed, zero hooks, file untouched.
                retention_start = compact_ledger(
                    ledger_path, ledger_max_entries, now=now,
                    state_horizon_s=ledger_state_horizon_seconds)
            results, queue = decide()
            if not dry_run:
                # Write-ahead (M63): the plan is consumed from the
                # moment the first hook starts, even if it fails or
                # this process dies mid-plan. If the marker cannot
                # be written, the OSError propagates and no hook
                # runs (fail closed). Rejected rows ride in the
                # same append (M65): a crash must not lose the
                # refusal record either. A plan with no queue is
                # not consumed, but its rejections are still
                # recorded immediately.
                rows = []
                if queue:
                    rows.append({
                        "schema": LEDGER_SCHEMA, "action": None,
                        "fingerprint": None, "plan_fingerprint": pfp,
                        "subject": None, "work_item": None,
                        "executed_at": now, "duration_s": 0.0,
                        "exit_code": None, "result": "plan_consumed",
                        "reason": "plan consumption started; "
                                  "identical plan will not execute "
                                  "again (M63)"})
                rows.extend(r for r in results
                            if r.get("result") == "rejected")
                if rows:
                    _append_ledger_rows(ledger_path, rows)
    else:
        # Dry-run without a ledger: no snapshot to protect.
        results, queue = decide()

    for record, hook, argv in queue:
        # Write-ahead per action (M65): durable evidence that this
        # hook may have run, before it runs. Failure is fail
        # closed: this hook and every later hook do not run.
        record["executed_at"] = time.time()
        try:
            with ledger_lock(ledger_path, lock_timeout):
                torn_tail_dropped += _append_ledger_rows(
                    ledger_path, [{
                    "schema": LEDGER_SCHEMA,
                    "action": record["action"],
                    "fingerprint": record["fingerprint"],
                    "plan_fingerprint": pfp,
                    "subject": record["subject"],
                    "work_item": record["work_item"],
                    "executed_at": record["executed_at"],
                    "duration_s": 0.0, "exit_code": None,
                    "argv": argv, "result": "action_started",
                    "reason": "hook starting; a started row with "
                              "no result row means the outcome is "
                              "uncertain (M65)"}])
        except (LedgerLockTimeout, OSError) as error:
            raise LedgerLockTimeout(
                "%s; action_started write-ahead failed, so the "
                "hook for %s %s and every later hook did not run "
                "(plan consumption is already recorded)"
                % (error, record["action"], record["subject"])) \
                from error
        started = time.monotonic()
        try:
            hook_outcome = _run_hook_bounded(argv, hook["timeout_s"])
            record["stdout_tail"] = hook_outcome["stdout_tail"]
            record["stderr_tail"] = hook_outcome["stderr_tail"]
            if hook_outcome["truncated"]:
                # M75: output was discarded past the bounded
                # tail buffer (or a stream outlived the drain
                # grace); counts are observed bytes. Absent
                # for small-output hooks (pre-M75 shape).
                record["hook_output_truncated"] = True
                record["stdout_bytes"] = \
                    hook_outcome["stdout_bytes"]
                record["stderr_bytes"] = \
                    hook_outcome["stderr_bytes"]
            if hook_outcome["timed_out"]:
                record["result"] = "timeout"
                record["reason"] = "hook exceeded timeout_s %.3g; " \
                                   "recorded, not retried" \
                                   % hook["timeout_s"]
            else:
                record["exit_code"] = hook_outcome["returncode"]
                if hook_outcome["returncode"] == 0:
                    record["result"] = "executed"
                    record["reason"] = "hook exited 0"
                else:
                    record["result"] = "failed"
                    record["reason"] = \
                        "hook exited %d; recorded, not retried" \
                        % hook_outcome["returncode"]
        except OSError as error:
            record["result"] = "failed"
            record["reason"] = "hook could not start: %s; recorded, " \
                               "not retried" % error
        record["duration_s"] = round(time.monotonic() - started, 6)
        # Incremental result append (M65): this hook's outcome is
        # durable before the next hook starts, serialised under
        # the ledger lock (M64) so concurrent executors' rows
        # never interleave. Failure fails loud and stops the plan:
        # running later hooks without a durable record of this one
        # would break the audit chain.
        try:
            with ledger_lock(ledger_path, lock_timeout):
                torn_tail_dropped += _append_ledger_rows(
                    ledger_path, [record])
        except (LedgerLockTimeout, OSError) as error:
            raise LedgerLockTimeout(
                "%s; hooks already ran and plan consumption is "
                "recorded, but the result rows were not appended "
                "for %s %s; later hooks did not run"
                % (error, record["action"], record["subject"])) \
                from error

    retention = None
    if ledger_max_entries is not None:
        # M73: this plan's own appends may have pushed the
        # ledger back over the bound; compact again under the
        # lock so the physical bound holds when execution
        # returns. Failure is loud: hooks already ran and
        # consumption is recorded, but retention did not land.
        try:
            with ledger_lock(ledger_path, lock_timeout):
                retention_end = compact_ledger(
                    ledger_path, ledger_max_entries, now=now,
                    state_horizon_s=ledger_state_horizon_seconds)
        except (LedgerLockTimeout, OSError, ValueError) as error:
            raise LedgerLockTimeout(
                "%s; hooks already ran and plan consumption is "
                "recorded, but bounded ledger retention "
                "compaction failed" % (error,)) from error
        retention = {
            "max_entries": ledger_max_entries,
            "physical_before": retention_start["physical_before"],
            "physical_after": retention_end["physical_after"],
            "pruned_rows": retention_end["pruned_rows"],
            "compacted": bool(retention_start["compacted"]
                              or retention_end["compacted"]),
            "expired_consumed_plans":
                retention_end["expired_consumed_plans"],
            "expired_plans": retention_end["expired_plans"]}
        if ledger_state_horizon_seconds is not None:
            retention.update({
                "state_horizon_s": ledger_state_horizon_seconds,
                "expired_cooldown_fingerprints":
                    retention_end["expired_cooldown_fingerprints"],
                "expired_orphans":
                    retention_end["expired_orphans"],
                "expired_anomalies":
                    retention_end["expired_anomalies"],
                "expired_legacy_results":
                    retention_end["expired_legacy_results"],
                "expired_plan_refs":
                    retention_end["expired_plan_refs"]})
    counts = {"planned": len(actions),
              "executed": sum(1 for r in results
                              if r["result"] == "executed"),
              "failed": sum(1 for r in results
                            if r["result"] in ("failed", "timeout")),
              "rejected": sum(1 for r in results
                              if r["result"] == "rejected"),
              "would_execute": sum(1 for r in results
                                   if r["result"] == "would_execute")}
    outcome = {"schema": SCHEMA, "generated_at": now,
               "dry_run": dry_run,
               "plan_fingerprint": pfp,
               "policy": bounds,
               "ledger": None if dry_run else ledger_path,
               "results": results, "counts": counts}
    if retention is not None:
        outcome["ledger_retention"] = retention
    # M81: surface a dropped/repaired torn tail only when one
    # was present, so clean-ledger outcomes are shape-identical.
    # A start-compaction that dropped the stock tail counts too
    # (the decision snapshot then reads the healed ledger).
    torn_total = torn_tail_dropped
    if retention_start is not None \
            and retention_start["compacted"]:
        torn_total = max(
            torn_total, retention_start["torn_tail_dropped"])
    if torn_total:
        outcome["ledger_torn_tail_dropped"] = torn_total
    return outcome


def _load_json(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Guardian stage 7 recovery executor: executes "
                    "only plan-file actions within policy bounds")
    parser.add_argument("--plan", required=True,
                        help="guardian-recovery-plan/1 JSON path")
    parser.add_argument("--policy",
                        help="explicit recovery policy JSON with hooks "
                             "(optional; without it nothing executes)")
    parser.add_argument("--ledger",
                        help="recovery ledger JSONL to append results to "
                             "(required unless --dry-run)")
    parser.add_argument("--dry-run", action="store_true",
                        help="validate and report only; execute nothing, "
                             "write no ledger")
    parser.add_argument("--now", type=float,
                        help="epoch seconds override (testing)")
    parser.add_argument(
        "--ledger-max-entries", type=int,
        help="opt-in bounded ledger retention (M73): compact "
             "the ledger to at most N physical lines via an "
             "exact safety checkpoint; requires --policy and "
             "--ledger, refused with --dry-run")
    parser.add_argument(
        "--ledger-state-horizon-seconds", type=int,
        help="opt-in checkpoint state horizon (M74): expire "
             "cooldown/orphan/anomaly/legacy/pruned-plan state "
             "older than H seconds during retention compaction; "
             "requires --ledger-max-entries and policy "
             "cooldown_s <= H")
    parser.add_argument(
        "--lock-timeout-seconds", type=float,
        default=DEFAULT_LOCK_TIMEOUT_S,
        help="bounded wait for the <ledger>.lock cross-process "
             "lock (M64; default %g, range [0, %g]; on timeout "
             "nothing executes and no ledger rows are written)"
             % (DEFAULT_LOCK_TIMEOUT_S, MAX_LOCK_TIMEOUT_S))
    args = parser.parse_args(argv)

    try:
        plan = _load_json(args.plan)
        policy = _load_json(args.policy) if args.policy else None
        outcome = execute_plan(
            plan, policy=policy, ledger_path=args.ledger,
            dry_run=args.dry_run, now=args.now,
            lock_timeout_seconds=args.lock_timeout_seconds,
            ledger_max_entries=args.ledger_max_entries,
            ledger_state_horizon_seconds=
            args.ledger_state_horizon_seconds)
    except (OSError, ValueError) as error:
        print(json.dumps({"schema": SCHEMA, "error": str(error)},
                         sort_keys=True))
        return 2
    print(json.dumps(outcome, indent=2, sort_keys=True))
    if outcome["counts"]["failed"] or outcome["counts"]["rejected"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
