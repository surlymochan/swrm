#!/usr/bin/env python3
"""Guardian stages 12-13/18-20: cycle pipeline + supervision
(M53/M54) with the opt-in fingerprint stage (M59, #402/#403), its
outcomes recorded in the supervision history ledger (M60,
#407/#408), the opt-in plan-only recovery stage (M61,
#412/#413), and the opt-in recovery-ledger audit stage (M67,
#442/#443).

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
5. ``fingerprint`` (opt-in, ``--fingerprint-registry``) -- this
   cycle's decisions feed the M55-M58 failure fingerprint registry
   (``guardian_fingerprint.scan_payload``, in memory, no
   intermediate file) so a ``pause_new`` failure is registered once
   per episode and the one-shot diagnosis hook can fire; then
6. ``recovery`` (opt-in, ``--recovery-policy``) -- the M48
   plan-only recovery planner (``guardian_recovery.plan_recovery``)
   over the M47 timeline aggregated from the ``--recovery-ledger``
   gate ledgers with this cycle's admission state; the bounded
   plan lands in the report's ``recovery`` section. With
   ``--recovery-plan-out`` (M62, #417/#419; only together with
   ``--recovery-policy``) the same plan is also written atomically
   (temp file + ``os.replace``) to that path each cycle as a
   durable handoff the recovery executor can consume directly;
   a write failure fails the cycle fail-closed before persist,
   like a corrupt policy. It executes nothing: no drain is
   cleared, nothing is killed, and the recovery executor is
   never invoked from here; then
7. ``recovery_audit`` (opt-in, ``--recovery-audit-ledger``) --
   the M66 read-only ledger audit
   (``guardian_recovery_audit.audit_ledger``, in process, no
   subprocess) over the recovery executor's ledger, so orphan
   ``action_started`` rows (uncertain outcome), corrupt lines
   and anomalies are visible every cycle instead of only when
   an operator hand-runs the audit. The summary also carries a
   stable ``findings_fingerprint`` over finding identities only
   (M68, #447/#448; null when clean, ages/cooldown excluded), so
   an unchanged finding set is recognisable across cycles.
   Findings are visibility,
   not failure: the cycle still completes, nothing is executed
   or resolved, and no ledger row is written (the audit's lock
   sidecar excepted, as in M66). An audit I/O error or lock
   timeout fails the cycle fail-closed before persist, like
   the fingerprint stage. A missing ledger is a clean empty
   audit (``ledger_exists: false``) and creates nothing; then
8. ``persist``   -- atomic state writes, snapshot last

Without ``--fingerprint-registry`` / ``--recovery-policy`` /
``--recovery-audit-ledger`` the stage list, report keys and
exit codes are exactly the M58 behaviour. The recovery stage's timeline comes from gate ledgers,
never synthesized from admission state (which carries no pause
episodes or blocked counts); enabling it without a ledger, or
giving ``--recovery-ledger`` / ``--recovery-prior`` /
``--recovery-work-items`` / ``--recovery-plan-out`` without the
policy is a configuration error (exit 2) before any cycle runs. The policy / prior /
work-item files are read inside the stage each cycle, so a corrupt
policy or unreadable ledger fails that cycle fail-closed
(``failed_stage`` is ``recovery``; admission state / snapshot are
not persisted) and editing the policy between cycles takes
effect. Actions planned earlier in the same supervised run feed
later cycles as prior actions, so the planner cooldown suppresses
re-planning the same fingerprint cycle after cycle; across
processes ``--recovery-prior`` carries that ledger. When enabled,
the report carries the plan under ``recovery`` and the stage
counts mirror its ``counts`` plus ``truncated``. Diagnosis hook argv,
reopen cooldown, resolved retention, registry lock timeout and
diagnosis timeout and the opt-in diagnosis-hook bounded retry
(M71: ``--fingerprint-hook-max-attempts`` with
``--fingerprint-hook-retry-after-cycles`` cooldown in cycles that
see the entry, default 1; a failed diagnosis hook retries until
it succeeds or attempts are exhausted, ``status: exhausted``)
pass through via ``--fingerprint-*`` options;
giving any of them without the registry, or an illegal value, is a
configuration error (exit 2) detected before any cycle runs. A
fingerprint-stage runtime failure (corrupt registry, lock timeout)
fails the cycle fail-closed like any other stage: ``failed_stage``
is ``fingerprint``, the report is written, and admission state /
snapshot are not persisted. The stage's timeout budget is
``stage_timeout + lock timeout + diagnosis timeout`` so a
legitimately long diagnosis hook is not killed by the plain
per-stage budget; every other stage keeps ``stage_timeout``. When
enabled, the report carries the scan summary under ``fingerprint``
and the stage counts mirror its ``counts``. The recovery-audit
stage (M67) follows the same shape: cooldown / lock-timeout
passthrough via ``--recovery-audit-*`` options (giving any of
them without ``--recovery-audit-ledger``, or an illegal value,
is exit 2 before any cycle), a runtime audit failure
(unreadable ledger, lock timeout) fails the cycle fail-closed
with ``failed_stage`` ``recovery_audit`` and admission state /
snapshot unpersisted, its timeout budget is
``stage_timeout + lock timeout``, and when enabled the report
carries a compact summary under ``recovery_audit`` (counts plus
``findings`` / ``clean`` / ``ledger_exists`` booleans, no file
paths, no orphan/anomaly lists) with the stage counts mirroring
it. Findings alone never fail the cycle and never trigger any
recovery action; resolving an orphan stays an operator decision
outside this loop, and the executor is never invoked here. The
optional M69 escalation hook is a notification only: it receives
the findings fingerprint/streaks/counts, never ledger paths or
orphan lists, and its outcome cannot change admission, the
audit, or the loop's exit status.

State directory layout (``--state-dir``)::

    snapshot.json          latest good guardian-observe snapshot
    inventory.json         latest guardian-inventory discovery
    observations.json      merged observations (sample + placeholders)
    admission-state.json   persisted guardian-admission state
    report.json            latest cycle report (guardian-cycle/1)
    cycle.lock             overlap lock {pid, started_at, token}
    drains.json            default manual-drain file (read-only here)
    recovery-audit-escalation-hook.json
                           M69 escalation-hook dedupe state (only
                           when the hook is configured)

Safety semantics:

- Bounded: ``--once`` (the default) runs one cycle;
  ``--interval`` + ``--max-cycles`` runs a finite loop that stops
  at the first failed cycle. ``--loop`` (M54, #377) is the opt-in
  supervised mode: it also requires ``--max-cycles`` (no resident
  unbounded mode), but a single failed cycle does not kill the
  supervisor -- it waits with capped exponential backoff and
  continues; ``--max-consecutive-failures`` consecutive failures
  stop it fail-closed. Every supervised cycle appends one line to
  the history ledger (``history.jsonl``, atomic append) and the
  supervisor appends a final stop record naming the reason;
  ``--history-summary`` reads the ledger back read-only. When the
  fingerprint stage ran, the cycle's history line also carries its
  compact counts (``fingerprint_counts``, M60) and the summary
  aggregates episode/hook totals plus last/max unresolved; ledgers
  written before M60 (or without the stage) summarize exactly as
  before, with no fingerprint block. Likewise a cycle whose
  recovery-audit stage ran carries ``recovery_audit_counts``
  (M67) plus, since M68, the findings fingerprint and
  findings/unchanged streaks (and ``findings_escalated`` when
  ``--recovery-audit-escalate-after-cycles`` is set); the summary
  aggregates cycles-with-findings, last/max ledger gauges and,
  when present, streak/escalation/fingerprint aggregates under
  ``recovery_audit``; ledgers without those counts summarize
  exactly as before. With ``--recovery-audit-escalation-hook-json``
  (M69, requires the escalation threshold and ``--loop``) the
  first cycle whose identical findings fingerprint crosses the
  threshold fires the hook exactly once -- deduped durably in
  ``recovery-audit-escalation-hook.json`` across supervisor
  restarts, re-armed by a changed fingerprint re-crossing or by
  a clean cycle -- with the context JSON on stdin; hook
  fired/failed join the cycle counts and the summary totals,
  and hook failure/timeout never fails the loop. Opt-in bounded
  retry (M70): ``--recovery-audit-escalation-hook-max-attempts``
  (with ``--recovery-audit-escalation-hook-retry-after-cycles``
  cooldown in escalated cycles, default 1) retries a
  failed/timed-out/spawn-error hook for the same fingerprint
  until it succeeds (then deduped) or attempts are exhausted
  (``status: exhausted``, no further firing); the attempt count
  is persisted in the ``running`` state before each firing, so
  a crash/restart never exceeds the bound, and
  ``escalation_hook_attempts`` joins the cycle counts. Without
  the retry options the M69 one-shot behaviour and state /
  history shapes are exactly as before. A stop
  file (default ``<state-dir>/stop``, never auto-cleared) or
  SIGINT/SIGTERM stops gracefully: the current cycle finishes,
  the wait between cycles is interruptible, and no half-written
  state is left. Interval, cycle count and total span are clamped
  like the M49/M51 loops.
- No overlap: the lock is held for the whole run. A second run on
  the same state directory fails loud (exit 4) and writes nothing.
  The holder renews a ``heartbeat_at`` in the lock payload at cycle
  boundaries and during supervised waits (M78), so a live run that
  legitimately exceeds the stale bound (waits plus cycle time can
  pass 25h within the clamps) is never age-reclaimed. A lock whose
  pid is dead, or whose heartbeat is older than the stale bound
  (hung holder / pid reuse), is reclaimed. Publication is atomic
  (temp payload + hardlink, M79), so the lock path is never
  observable half-written; an unparsable leftover is reclaimed
  once past a short mtime grace, so a crashed acquire cannot
  block restarts for the stale bound, while a fresh unparsable
  lock is still never stolen. Heartbeat renewal is monotonic
  against wall-clock step-back.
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

Exit codes: 0 cycle(s) completed or graceful stop (a
``pause_new`` decision is a valid outcome, carried in the
report), 1 stage failure / consecutive-failure limit / loop
ending on a failed cycle, 2 usage / configuration error, 4 lock
held by a live cycle or supervisor.

Stdlib only, opt-in, no network, no LLM. No existing subcommand
signature, CLI name, bin path, ``OPENSWARM_*`` variable or SKILL
contract changes. Reports carry no file paths.
"""

import argparse
import contextlib
import hashlib
import importlib.util
import json
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone

try:
    import fcntl
except ImportError:  # Windows: no fcntl; _flock() falls back to msvcrt.
    fcntl = None
    import msvcrt

SCHEMA_REPORT = "guardian-cycle/1"
SCHEMA_RUN = "guardian-cycle-run/1"
SCHEMA_SUPERVISE = "guardian-supervise/1"
SCHEMA_HISTORY = "guardian-history/1"
SCHEMA_HISTORY_SUMMARY = "guardian-history-summary/1"
SCHEMA_ESCALATION_CONTEXT = "guardian-recovery-audit-escalation/1"
SCHEMA_ESCALATION_HOOK_STATE = \
    "guardian-recovery-audit-escalation-hook-state/1"

SNAPSHOT_NAME = "snapshot.json"
INVENTORY_NAME = "inventory.json"
OBSERVATIONS_NAME = "observations.json"
ADMISSION_STATE_NAME = "admission-state.json"
REPORT_NAME = "report.json"
LOCK_NAME = "cycle.lock"
DRAINS_NAME = "drains.json"
HISTORY_NAME = "history.jsonl"
ESCALATION_HOOK_STATE_NAME = "recovery-audit-escalation-hook.json"
STOP_NAME = "stop"

DEFAULT_INTERVAL_S = 60.0
MAX_INTERVAL_S = 3600.0
MAX_CYCLES = 1000
MAX_SPAN_S = 86400.0
DEFAULT_STAGE_TIMEOUT_S = 30.0
MAX_STAGE_TIMEOUT_S = 3600.0
# A lock is reclaimable when its pid is dead or its heartbeat is
# older than this bound (hung holder / pid reuse / crashed holder
# that never released). The holder renews the heartbeat at cycle
# boundaries and during supervised waits (M78), so a live run
# longer than the bound -- waits plus cycle duration can exceed it
# within the clamps -- is never age-reclaimed.
LOCK_STALE_AFTER_S = MAX_SPAN_S + MAX_STAGE_TIMEOUT_S
# Supervised waits renew the heartbeat at least this often; far
# below the stale bound, and waits themselves cap at MAX_INTERVAL_S
# / MAX_BACKOFF_S, so boundary renewal alone would suffice -- the
# in-wait renewal keeps the heartbeat fresh even if bounds change.
LOCK_HEARTBEAT_INTERVAL_S = 60.0
# An unparsable lock (empty/partial: a holder that died or failed
# its write inside the old create-then-write window, or external
# corruption) is reclaimable once its mtime is older than this
# grace (M79). Acquire now publishes atomically (temp + link), so
# a new holder never creates a corrupt lock, and the M76 mutex
# means a corrupt lock observed under it has no live writer; the
# grace only protects a hypothetical non-mutex writer mid-write.
# Pre-M79 the bound was LOCK_STALE_AFTER_S (25h), so one crashed
# acquire blocked every restart on the state dir for a day.
LOCK_CORRUPT_GRACE_S = 60.0
MAX_SUBJECTS = 1000
MAX_ERROR_LEN = 500
DEFAULT_BACKOFF_MAX_S = 300.0
MAX_BACKOFF_S = 3600.0
DEFAULT_MAX_CONSECUTIVE_FAILURES = 3
MAX_CONSECUTIVE_FAILURES = 1000
# M72 history retention bounds: at least a checkpoint plus one
# retained entry; the cap keeps a typo from silently disabling
# the bound the operator asked for.
MIN_HISTORY_MAX_ENTRIES = 2
MAX_HISTORY_MAX_ENTRIES = 1000000
HISTORY_CHECKPOINT_KIND = "history_checkpoint"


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
fingerprint_mod = _load_sibling("guardian_fingerprint")
timeline_mod = _load_sibling("guardian_timeline")
recovery_mod = _load_sibling("guardian_recovery")
recovery_audit_mod = _load_sibling("guardian_recovery_audit")
recovery_exec_mod = _load_sibling("guardian_recovery_exec")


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


def validate_loop(once, interval, max_cycles, loop=False):
    """Resolve loop args to (interval, count) or raise ValueError.

    ``--interval`` without ``--max-cycles`` is an unbounded loop and
    is refused; ``--loop`` (supervised mode) likewise requires
    ``--max-cycles``; ``--once`` conflicts with any loop.
    """
    if loop and max_cycles is None:
        raise ValueError(
            "--loop requires --max-cycles: unbounded supervision is "
            "refused (use --once for a single cycle)")
    if interval is not None and max_cycles is None:
        raise ValueError(
            "--interval requires --max-cycles: unbounded loops are "
            "refused (use --once for a single cycle)")
    if once and (loop or interval is not None
                 or (max_cycles is not None and max_cycles > 1)):
        raise ValueError("--once conflicts with --loop/--interval/"
                         "--max-cycles")
    if max_cycles is None:
        return 0.0, 1
    interval = clamp_interval(
        DEFAULT_INTERVAL_S if interval is None else interval)
    return interval, effective_cycle_count(interval, max_cycles)


def clamp_backoff(value, default):
    if not _finite(value) or value < 0:
        return default
    return min(float(value), MAX_BACKOFF_S)


def clamp_max_consecutive_failures(value):
    if not _finite(value):
        return DEFAULT_MAX_CONSECUTIVE_FAILURES
    return min(max(int(value), 1), MAX_CONSECUTIVE_FAILURES)


def backoff_delay(consecutive_failures, base, cap):
    """Capped exponential backoff: base, 2*base, 4*base, ... <= cap."""
    if consecutive_failures < 1 or base <= 0:
        return 0.0
    exponent = min(consecutive_failures - 1, 30)
    return min(cap, base * (2.0 ** exponent))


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


def validate_history_max_entries(value):
    """Opt-in history bound (M72) or raise ValueError.

    None (the default) means unbounded, exactly pre-M72. A given
    value must be an integer in
    [MIN_HISTORY_MAX_ENTRIES, MAX_HISTORY_MAX_ENTRIES]: anything
    else is a config error (exit 2), never a silent clamp, because
    clamping a retention bound either destroys ledger history the
    operator meant to keep or keeps history they meant to bound.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) \
            or not MIN_HISTORY_MAX_ENTRIES <= value \
            <= MAX_HISTORY_MAX_ENTRIES:
        raise ValueError(
            "--history-max-entries must be an integer between %d "
            "and %d" % (MIN_HISTORY_MAX_ENTRIES,
                        MAX_HISTORY_MAX_ENTRIES))
    return value


# ---------------------------------------------------------------------------
# Fingerprint stage config (M59, #403): opt-in, validated up front
# ---------------------------------------------------------------------------

def validate_fingerprint_config(registry=None, hook_argv=None,
                                reopen_cooldown_seconds=None,
                                resolved_retention_seconds=None,
                                lock_timeout_seconds=None,
                                diagnosis_timeout=None,
                                hook_max_attempts=None,
                                hook_retry_after_cycles=None,
                                hook_runner=None):
    """Normalized fingerprint-stage config, or None when disabled.

    ``registry`` (the ``--fingerprint-registry`` path) is the opt-in
    switch. Every other option is a passthrough to
    ``guardian_fingerprint.scan_payload``; giving any of them
    without a registry is a configuration error, never silently
    ignored. Values are validated with the fingerprint module's own
    validators (illegal values raise ValueError). This runs before
    any cycle starts, so a configuration error cannot surface only
    after admission; registry corruption / lock timeout remain
    runtime stage failures (fail-closed). ``hook_runner`` is a
    test-injection passthrough and is not CLI-exposed.
    """
    passthrough = {
        "--fingerprint-hook-json": hook_argv,
        "--fingerprint-reopen-cooldown-seconds":
            reopen_cooldown_seconds,
        "--fingerprint-resolved-retention-seconds":
            resolved_retention_seconds,
        "--fingerprint-lock-timeout-seconds": lock_timeout_seconds,
        "--fingerprint-diagnosis-timeout": diagnosis_timeout,
        "--fingerprint-hook-max-attempts": hook_max_attempts,
        "--fingerprint-hook-retry-after-cycles":
            hook_retry_after_cycles,
    }
    if registry is None:
        given = [name for name, value in passthrough.items()
                 if value is not None]
        if given:
            raise ValueError(
                "%s requires --fingerprint-registry: fingerprint "
                "options are never silently ignored"
                % ", ".join(given))
        return None
    if not isinstance(registry, str) or not registry.strip():
        raise ValueError(
            "--fingerprint-registry must be a non-empty path")
    cooldown = fingerprint_mod.validate_reopen_cooldown(
        reopen_cooldown_seconds)
    hook_argv = fingerprint_mod.validate_hook_argv(hook_argv)
    # M71 bounded retry, validated with the fingerprint module's
    # own rules (retry options require the hook; a cooldown
    # without an attempt bound is not a bounded retry). The
    # cycle surface counts cooldown in cycles; each cycle is one
    # registry scan, so it maps 1:1 to retry-after-scans.
    try:
        hook_max_attempts, hook_retry_after_cycles = \
            fingerprint_mod.validate_hook_retry(
                hook_argv, hook_max_attempts,
                hook_retry_after_cycles)
    except ValueError as error:
        raise ValueError(str(error).replace(
            "diagnosis hook max attempts",
            "--fingerprint-hook-max-attempts").replace(
            "diagnosis hook retry-after-scans",
            "--fingerprint-hook-retry-after-cycles").replace(
            "requires a diagnosis hook",
            "requires --fingerprint-hook-json"))
    return {
        "registry": registry,
        "hook_argv": hook_argv,
        "reopen_cooldown_seconds": cooldown,
        "resolved_retention_seconds":
            fingerprint_mod.validate_resolved_retention(
                resolved_retention_seconds, cooldown),
        "lock_timeout_seconds": fingerprint_mod.validate_lock_timeout(
            lock_timeout_seconds),
        "diagnosis_timeout": fingerprint_mod.clamp_hook_timeout(
            diagnosis_timeout),
        "hook_max_attempts": hook_max_attempts,
        "hook_retry_after_cycles": hook_retry_after_cycles,
        "hook_runner": hook_runner,
    }


# ---------------------------------------------------------------------------
# Recovery stage config (M61, #413): opt-in, validated up front
# ---------------------------------------------------------------------------

def validate_recovery_config(policy_path=None, ledger_paths=None,
                             prior_path=None, work_items_path=None,
                             plan_out_path=None):
    """Normalized recovery-stage config, or None when disabled.

    ``policy_path`` (``--recovery-policy``) is the opt-in switch.
    The planner's canonical input is the M47 timeline aggregated
    from gate ledgers, so at least one ``--recovery-ledger`` is
    required when enabled -- without one the timeline is empty and
    the plan silently always empty, which is a configuration
    error, never a quiet no-op. Giving any passthrough without
    the policy is likewise an error. File *contents* are read
    inside the stage each cycle (corrupt policy / unreadable
    ledger = fail-closed cycle failure, M61 acceptance 3), so
    only the option shape is validated here, before any cycle.
    ``prior_actions`` accumulates this run's planned actions for
    cross-cycle cooldown dedup.
    """
    ledgers = list(ledger_paths or [])
    passthrough = {
        "--recovery-ledger": ledgers or None,
        "--recovery-prior": prior_path,
        "--recovery-work-items": work_items_path,
        "--recovery-plan-out": plan_out_path,
    }
    if policy_path is None:
        given = [name for name, value in passthrough.items()
                 if value is not None]
        if given:
            raise ValueError(
                "%s requires --recovery-policy: recovery options "
                "are never silently ignored" % ", ".join(given))
        return None
    if not isinstance(policy_path, str) or not policy_path.strip():
        raise ValueError("--recovery-policy must be a non-empty path")
    if not ledgers:
        raise ValueError(
            "--recovery-policy requires at least one "
            "--recovery-ledger: the recovery planner consumes the "
            "gate-ledger timeline, and without a ledger the plan "
            "would silently always be empty")
    for name, value in (("--recovery-ledger", ledgers),
                        ("--recovery-prior",
                         [prior_path] if prior_path else []),
                        ("--recovery-work-items",
                         [work_items_path] if work_items_path else []),
                        ("--recovery-plan-out",
                         [plan_out_path] if plan_out_path else [])):
        for path in value:
            if not isinstance(path, str) or not path.strip():
                raise ValueError("%s must be a non-empty path" % name)
    return {
        "policy_path": policy_path,
        "ledger_paths": ledgers,
        "prior_path": prior_path,
        "work_items_path": work_items_path,
        "plan_out_path": plan_out_path,
        "prior_actions": [],
    }


# ---------------------------------------------------------------------------
# Recovery-audit stage config (M67, #443): opt-in, validated up front
# ---------------------------------------------------------------------------

ESCALATION_HOOK_PLACEHOLDERS = ("fingerprint", "findings_streak",
                                "findings_unchanged_streak",
                                "escalate_after_cycles")
_ESCALATION_PLACEHOLDER = re.compile(r"\{([^{}]*)\}")


def validate_escalation_hook_argv(hook_argv):
    """Validated escalation hook argv list or raise ValueError.

    Same shape as the M55 diagnosis hook argv, with this stage's
    own placeholders; an unknown placeholder is a configuration
    error, never passed through literally.
    """
    if hook_argv is None:
        return None
    if not isinstance(hook_argv, list) or not hook_argv or any(
            not isinstance(part, str) or not part
            for part in hook_argv):
        raise ValueError(
            "recovery-audit escalation hook argv must be a "
            "non-empty list of non-empty strings")
    for part in hook_argv:
        for name in _ESCALATION_PLACEHOLDER.findall(part):
            if name not in ESCALATION_HOOK_PLACEHOLDERS:
                raise ValueError(
                    "recovery-audit escalation hook placeholder "
                    "{%s} is not one of %s"
                    % (name, list(ESCALATION_HOOK_PLACEHOLDERS)))
    return list(hook_argv)


def validate_recovery_audit_config(ledger_path=None, cooldown_s=None,
                                   lock_timeout_seconds=None,
                                   escalate_after_cycles=None,
                                   escalation_hook_argv=None,
                                   escalation_hook_timeout_seconds=None,
                                   escalation_hook_max_attempts=None,
                                   escalation_hook_retry_after_cycles=None,
                                   escalation_hook_runner=None):
    """Normalized recovery-audit config, or None when disabled.

    ``ledger_path`` (``--recovery-audit-ledger``) is the opt-in
    switch: the recovery executor's ledger to audit read-only each
    cycle. Cooldown and lock timeout pass through to
    ``guardian_recovery_audit.audit_ledger``; giving either
    without the ledger is a configuration error, never silently
    ignored. Values are validated here, before any cycle (the
    lock timeout with the executor's own M64 validator, so the
    bounds match the audit CLI exactly); ledger readability and
    lock contention remain runtime stage failures (fail-closed).
    A missing ledger is not an error: the audit reports it as a
    clean empty ledger.
    """
    passthrough = {
        "--recovery-audit-cooldown-s": cooldown_s,
        "--recovery-audit-lock-timeout-seconds":
            lock_timeout_seconds,
        "--recovery-audit-escalate-after-cycles":
            escalate_after_cycles,
        "--recovery-audit-escalation-hook-json":
            escalation_hook_argv,
        "--recovery-audit-escalation-hook-timeout-seconds":
            escalation_hook_timeout_seconds,
        "--recovery-audit-escalation-hook-max-attempts":
            escalation_hook_max_attempts,
        "--recovery-audit-escalation-hook-retry-after-cycles":
            escalation_hook_retry_after_cycles,
    }
    if ledger_path is None:
        given = [name for name, value in passthrough.items()
                 if value is not None]
        if given:
            raise ValueError(
                "%s requires --recovery-audit-ledger: "
                "recovery-audit options are never silently ignored"
                % ", ".join(given))
        return None
    if not isinstance(ledger_path, str) or not ledger_path.strip():
        raise ValueError(
            "--recovery-audit-ledger must be a non-empty path")
    if cooldown_s is not None and (not _finite(cooldown_s)
                                   or cooldown_s < 0):
        raise ValueError(
            "--recovery-audit-cooldown-s must be a finite number "
            ">= 0")
    if escalate_after_cycles is not None and (
            isinstance(escalate_after_cycles, bool)
            or not isinstance(escalate_after_cycles, int)
            or escalate_after_cycles < 1):
        raise ValueError(
            "--recovery-audit-escalate-after-cycles must be an "
            "integer >= 1")
    hook_argv = validate_escalation_hook_argv(escalation_hook_argv)
    if hook_argv is not None and escalate_after_cycles is None:
        raise ValueError(
            "--recovery-audit-escalation-hook-json requires "
            "--recovery-audit-escalate-after-cycles: the hook "
            "fires on escalation, and without a threshold it "
            "could never fire")
    if escalation_hook_timeout_seconds is not None \
            and hook_argv is None:
        raise ValueError(
            "--recovery-audit-escalation-hook-timeout-seconds "
            "requires --recovery-audit-escalation-hook-json")
    for name, value in (
            ("--recovery-audit-escalation-hook-max-attempts",
             escalation_hook_max_attempts),
            ("--recovery-audit-escalation-hook-retry-after-cycles",
             escalation_hook_retry_after_cycles)):
        if value is not None and hook_argv is None:
            raise ValueError(
                "%s requires "
                "--recovery-audit-escalation-hook-json" % name)
        if value is not None and (
                isinstance(value, bool)
                or not isinstance(value, int) or value < 1):
            raise ValueError(
                "%s must be an integer >= 1" % name)
    if escalation_hook_retry_after_cycles is not None \
            and escalation_hook_max_attempts is None:
        raise ValueError(
            "--recovery-audit-escalation-hook-retry-after-cycles "
            "requires --recovery-audit-escalation-hook-"
            "max-attempts: a cooldown without an attempt bound "
            "is not a bounded retry")
    if escalation_hook_runner is not None and hook_argv is None:
        raise ValueError(
            "escalation hook runner requires an escalation hook")
    hook_timeout = None
    if hook_argv is not None:
        if escalation_hook_timeout_seconds is None:
            hook_timeout = fingerprint_mod.DEFAULT_HOOK_TIMEOUT_S
        elif not _finite(escalation_hook_timeout_seconds) \
                or escalation_hook_timeout_seconds <= 0 \
                or escalation_hook_timeout_seconds \
                > fingerprint_mod.MAX_HOOK_TIMEOUT_S:
            raise ValueError(
                "--recovery-audit-escalation-hook-timeout-seconds "
                "must be a number in (0, %g]"
                % fingerprint_mod.MAX_HOOK_TIMEOUT_S)
        else:
            hook_timeout = float(escalation_hook_timeout_seconds)
    return {
        "ledger_path": ledger_path,
        "cooldown_s": (float(cooldown_s)
                       if cooldown_s is not None else None),
        "lock_timeout_seconds":
            recovery_exec_mod.validate_lock_timeout(
                lock_timeout_seconds),
        "escalate_after_cycles": escalate_after_cycles,
        "escalation_hook_argv": hook_argv,
        "escalation_hook_timeout_seconds": hook_timeout,
        "escalation_hook_max_attempts":
            escalation_hook_max_attempts,
        "escalation_hook_retry_after_cycles": (
            escalation_hook_retry_after_cycles
            if escalation_hook_retry_after_cycles is not None
            else (1 if escalation_hook_max_attempts is not None
                  else None)),
        "escalation_hook_runner": escalation_hook_runner,
    }


def recovery_audit_findings_fingerprint(audit):
    """Stable identity of one audit's finding set, or None if clean.

    M68 (#447/#448): hash over canonical finding identities only
    (orphan/corrupt/anomaly kind + ledger line + fingerprints),
    sorted; ages, timestamps and cooldown state are excluded, so
    the same unresolved findings yield the identical fingerprint
    cycle after cycle while any added/removed/changed finding
    changes it. Bounded: a 16-hex-char digest, no lists or paths.
    """
    items = []
    for orphan in audit.get("orphans") or []:
        items.append(["orphan", orphan.get("line"),
                      orphan.get("plan_fingerprint"),
                      orphan.get("fingerprint")])
    for corrupt in audit.get("corrupt") or []:
        items.append(["corrupt", corrupt.get("line"),
                      corrupt.get("kind")])
    for anomaly in audit.get("anomalies") or []:
        items.append(["anomaly", anomaly.get("line"),
                      anomaly.get("kind"),
                      anomaly.get("plan_fingerprint"),
                      anomaly.get("fingerprint")])
    if not items:
        return None
    canonical = json.dumps(sorted(items, key=lambda item: json.dumps(
        item, sort_keys=True)), sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Recovery-audit escalation hook (M69, #453; M70, #458 bounded
# retry): durable dedupe, opt-in retry of failed attempts
# ---------------------------------------------------------------------------

def _read_escalation_hook_state(path):
    """Persisted dedupe state dict, None when absent.

    A corrupt/unreadable state raises (ValueError/OSError): the
    caller records it visibly and does not fire, so a lost dedupe
    record can never turn into a notification storm (the M55
    registry rule), while the supervised loop itself never fails
    on hook bookkeeping.
    """
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as handle:
        state = json.load(handle)
    if not isinstance(state, dict) \
            or state.get("schema") != SCHEMA_ESCALATION_HOOK_STATE:
        raise ValueError("escalation hook state schema mismatch")
    notified = state.get("notified_fingerprint")
    if notified is not None and not (isinstance(notified, str)
                                     and notified):
        raise ValueError(
            "escalation hook state notified_fingerprint malformed")
    for key in ("attempts", "retry_in_cycles"):
        value = state.get(key)
        if value is not None and (isinstance(value, bool)
                                  or not isinstance(value, int)
                                  or value < 0):
            raise ValueError(
                "escalation hook state %s malformed" % key)
    return state


def _run_escalation_hook(config, context):
    """Run the escalation hook once; return its outcome dict.

    Never raises for hook failure/timeout/spawn error: those are
    recorded states, not cycle failures (M67 visibility-only
    findings). Only a digest of the truncated combined output is
    kept, mirroring the M55 diagnosis hook.
    """
    values = {
        "fingerprint": context["fingerprint"],
        "findings_streak": str(context["findings_streak"]),
        "findings_unchanged_streak":
            str(context["findings_unchanged_streak"]),
        "escalate_after_cycles":
            str(context["escalate_after_cycles"]),
    }
    argv = [_ESCALATION_PLACEHOLDER.sub(
        lambda match: values[match.group(1)], part)
        for part in config["escalation_hook_argv"]]
    outcome = {"status": "failed", "exit_code": None, "digest": None}
    limit = fingerprint_mod.HOOK_OUTPUT_LIMIT_BYTES
    try:
        runner = config.get("escalation_hook_runner")
        if runner is not None:
            proc = runner(argv, context,
                          config["escalation_hook_timeout_seconds"])
            returncode = proc["returncode"]
            output = proc.get("output") or b""
            if isinstance(output, str):
                output = output.encode("utf-8", "replace")
            outcome["exit_code"] = returncode
            outcome["status"] = \
                "done" if returncode == 0 else "failed"
            outcome["digest"] = hashlib.sha256(
                output[:limit]).hexdigest()
            outcome["output_truncated"] = len(output) > limit
            return outcome
        # M77: bounded capture + process-tree timeout, shared with
        # the diagnosis hook; digest/truncated semantics unchanged.
        result = fingerprint_mod.run_hook_bounded(
            argv, config["escalation_hook_timeout_seconds"],
            json.dumps(context, sort_keys=True).encode("utf-8"))
    except subprocess.TimeoutExpired as error:
        # Injected runners may still signal timeout this way; the
        # bounded real path reports timed_out instead.
        output = (error.stdout or b"") + (error.stderr or b"")
        if isinstance(output, str):
            output = output.encode("utf-8", "replace")
        outcome["status"] = "timeout"
        outcome["digest"] = hashlib.sha256(
            output[:limit]).hexdigest()
        outcome["output_truncated"] = len(output) > limit
        return outcome
    except Exception as error:  # spawn failure etc.: recorded
        outcome["error"] = ("%s: %s" % (type(error).__name__, error)
                            )[:200]
        return outcome
    outcome["digest"] = result["digest"]
    outcome["output_truncated"] = result["output_truncated"]
    if result["timed_out"]:
        outcome["status"] = "timeout"
        return outcome
    outcome["exit_code"] = result["returncode"]
    outcome["status"] = \
        "done" if result["returncode"] == 0 else "failed"
    return outcome


def maybe_fire_escalation_hook(state_dir, config, fingerprint,
                               findings, escalated, findings_streak,
                               findings_unchanged_streak, counts,
                               cycle_index, now):
    """Fire the escalation hook if this cycle crosses over.

    Returns ``(fired, failed, attempts)`` (0/1, 0/1, and the
    current episode's cumulative attempt count), or None when no
    hook is configured (history shape then stays exactly
    pre-M69). ``attempts`` is None unless bounded retry is
    configured (M70), so the default history shape stays exactly
    M69; it is also None when the dedupe state is corrupt and
    the count is unknowable.

    M69 default (no retry options): exactly once per findings
    fingerprint per unresolved episode, deduped durably in
    ``<state-dir>/recovery-audit-escalation-hook.json`` (atomic
    write, under the supervisor's cycle lock), so a restarted
    supervisor whose streaks rebuild and re-escalate the same
    fingerprint does not re-fire -- including after a hook
    failure/timeout, which is recorded and swallowed.

    M70 opt-in bounded retry (``escalation_hook_max_attempts``
    set): a failed/timed-out/spawn-error attempt is retried for
    the same fingerprint on a later escalated cycle, after
    ``escalation_hook_retry_after_cycles`` escalated cycles of
    cooldown (the countdown is persisted, so restarts honour
    it), until an attempt succeeds -- then deduped exactly as
    M69 -- or the attempt bound is exhausted, recorded as
    ``status: exhausted`` with no further firing. The
    ``running`` state, carrying the incremented attempt count,
    is persisted before the hook runs, so a crash mid-hook
    counts that attempt and a restart can never exceed the
    bound; a leftover ``running`` state is treated as a failed
    attempt awaiting its cooldown (or exhausted at the bound).
    A pre-M70 state file counts as one attempt already made.
    Either way a changed fingerprint that re-crosses the
    threshold fires again with a fresh count, a clean cycle
    resets the dedupe, hook failure/timeout and dedupe-state
    I/O errors are visible via ``failed`` and never fail the
    cycle, and a corrupt state suppresses firing rather than
    risking a storm.
    """
    if not config or not config.get("escalation_hook_argv"):
        return None
    max_attempts = config.get("escalation_hook_max_attempts")
    retry = max_attempts is not None
    cooldown = config.get("escalation_hook_retry_after_cycles") or 1
    path = os.path.join(state_dir, ESCALATION_HOOK_STATE_NAME)
    try:
        state = _read_escalation_hook_state(path)
    except (OSError, ValueError):
        return (0, 1, None)
    notified = state.get("notified_fingerprint") if state else None
    # Attempts already made for the notified fingerprint. A
    # pre-M70 state has no count: its single firing is attempt 1.
    prior_attempts = 0
    if state and notified is not None:
        prior_attempts = state.get("attempts")
        if prior_attempts is None:
            prior_attempts = 1
    gauge = prior_attempts if retry else None
    if not findings:
        if notified is not None:
            reset = {
                "schema": SCHEMA_ESCALATION_HOOK_STATE,
                "notified_fingerprint": None,
                "status": "reset",
                "updated_at": now,
            }
            if retry:
                reset["attempts"] = 0
                reset["retry_in_cycles"] = 0
            try:
                atomic_write_json(path, reset)
            except OSError:
                return (0, 1, gauge)
        return (0, 0, 0 if retry else None)
    if not escalated or not fingerprint:
        return (0, 0, gauge if notified == fingerprint
                else (0 if retry else None))
    if notified == fingerprint:
        status = state.get("status") if state else None
        if not retry or status == "done" \
                or status == "exhausted" \
                or prior_attempts >= max_attempts:
            if retry and status not in ("done", "exhausted") \
                    and prior_attempts >= max_attempts:
                # Crash on the final attempt left "running" (or a
                # legacy failure at a bound of 1): make the
                # exhaustion visible, never fire again.
                try:
                    atomic_write_json(path, {
                        "schema": SCHEMA_ESCALATION_HOOK_STATE,
                        "notified_fingerprint": fingerprint,
                        "status": "exhausted",
                        "attempts": prior_attempts,
                        "retry_in_cycles": 0,
                        "updated_at": now,
                    })
                except OSError:
                    return (0, 1, gauge)
            return (0, 0, gauge)
        # Failed/timed-out/leftover-running attempt below the
        # bound: count down the persisted cooldown, one per
        # escalated cycle; fire when it reaches zero. A legacy
        # state has no countdown and is eligible immediately.
        retry_in = state.get("retry_in_cycles")
        if retry_in is not None and retry_in > 1:
            try:
                atomic_write_json(path, dict(
                    state, retry_in_cycles=retry_in - 1,
                    updated_at=now))
            except OSError:
                return (0, 1, gauge)
            return (0, 0, gauge)
        attempt = prior_attempts + 1
    else:
        attempt = 1
    running = {
        "schema": SCHEMA_ESCALATION_HOOK_STATE,
        "notified_fingerprint": fingerprint,
        "status": "running",
        "ran_at": now,
    }
    if retry:
        running["attempts"] = attempt
        running["retry_in_cycles"] = cooldown
    try:
        atomic_write_json(path, running)
    except OSError:
        return (0, 1, gauge if notified == fingerprint
                else (0 if retry else None))
    context = {
        "schema": SCHEMA_ESCALATION_CONTEXT,
        "fingerprint": fingerprint,
        "findings_streak": findings_streak,
        "findings_unchanged_streak": findings_unchanged_streak,
        "escalate_after_cycles": config["escalate_after_cycles"],
        "counts": counts,
        "cycle_index": cycle_index,
        "at": now,
    }
    if retry:
        context["attempt"] = attempt
        context["max_attempts"] = max_attempts
    outcome = _run_escalation_hook(config, context)
    done = outcome["status"] == "done"
    record = {
        "schema": SCHEMA_ESCALATION_HOOK_STATE,
        "notified_fingerprint": fingerprint,
        "status": outcome["status"],
        "exit_code": outcome["exit_code"],
        "digest": outcome["digest"],
        "ran_at": now,
    }
    if retry:
        record["attempts"] = attempt
        record["retry_in_cycles"] = 0 if done else cooldown
        if not done and attempt >= max_attempts:
            record["status"] = "exhausted"
            record["last_outcome"] = outcome["status"]
            record["retry_in_cycles"] = 0
    try:
        atomic_write_json(path, record)
    except OSError:
        # The persisted "running" state already dedupes (and, with
        # retry, already counted this attempt); a failed outcome
        # write must not re-arm beyond the bound.
        pass
    return (1, 0 if done else 1, attempt if retry else None)

def _load_recovery_json(path, what):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


# ---------------------------------------------------------------------------
# History ledger (M54): append-only jsonl, one line per cycle
# ---------------------------------------------------------------------------

def _history_tail(fd, size):
    """(offset_after_last_newline, tail_bytes) for an open ledger.

    Reads backwards in growing chunks so repairing a torn tail
    stays O(tail), not O(ledger), on the unbounded default path.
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


def _parse_history_line(raw, number):
    """One terminated ledger line -> validated entry, or raise.

    Strict JSON (M94): duplicate keys and NaN/Infinity tokens are
    corruption, never a silently dropped first value or a NaN
    re-emitted into the summary. Semantic validation
    (_validate_history_entry) runs here so every file-boundary
    reader -- summary, compaction, supervised retention -- refuses
    the same corrupt ledger before anything is rewritten.
    """
    def _object(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError("duplicate key %r" % key)
            obj[key] = value
        return obj

    def _constant(token):
        raise ValueError("non-finite number %s" % token)

    try:
        entry = json.loads(raw.decode("utf-8"),
                           object_pairs_hook=_object,
                           parse_constant=_constant)
    except ValueError as error:
        raise ValueError(
            "history ledger line %d is not strict JSON: %s"
            % (number, error))
    if not isinstance(entry, dict):
        raise ValueError(
            "history ledger line %d is not a JSON object" % number)
    _validate_history_entry(entry, number)
    return entry


# --- History entry semantic validation (M94) -----------------------
# The summarizer/compactor consume these fields; before M94 a
# semantically corrupt line was silently ignored per-field,
# fabricated into checkpoint totals, crashed the summary with a
# traceback, or was destroyed by the compaction rewrite. Unknown
# extra entry fields stay allowed (forward compatibility); known
# fields, count families and checkpoint summaries -- whose unknown
# keys compaction would silently drop -- are validated exactly.
# Count-key constants are defined below; resolved at call time.

def _hist_bad(number, what):
    raise ValueError(
        "history ledger line %d is corrupt: %s" % (number, what))


def _hist_count(value):
    return isinstance(value, int) and not isinstance(value, bool) \
        and value >= 0


def _hist_time(value):
    return _finite(value) and value >= 0


def _validate_counts(number, entry, field, allowed, binary=()):
    counts = entry.get(field)
    if counts is None and field not in entry:
        return
    if not isinstance(counts, dict) or not counts:
        _hist_bad(number, "%s is not a non-empty object" % field)
    for key, value in counts.items():
        if key not in allowed:
            _hist_bad(number, "%s has unknown key %r" % (field, key))
        if not _hist_count(value):
            _hist_bad(number, "%s.%s is not a count" % (field, key))
        if key in binary and value not in (0, 1):
            _hist_bad(number, "%s.%s is not 0/1" % (field, key))


def _validate_summary(number, summary):
    """A checkpoint's embedded aggregate, exactly as generated."""
    if not isinstance(summary, dict):
        _hist_bad(number, "checkpoint summary is not an object")
    plain = {"schema", "entries", "cycles", "cycles_ok",
             "cycles_failed", "failures_by_stage",
             "max_consecutive_failures", "total_duration_s",
             "first_started_at", "last_started_at", "last_status",
             "last_stop_reason", "supervisor_stops"}
    families = {"fingerprint", "recovery", "recovery_audit"}
    if set(summary) - plain - families:
        _hist_bad(number, "checkpoint summary has unknown keys %r"
                  % sorted(set(summary) - plain - families))
    if summary.get("schema") != SCHEMA_HISTORY_SUMMARY:
        _hist_bad(number, "checkpoint summary schema mismatch")
    for key in ("entries", "cycles", "cycles_ok", "cycles_failed",
                "max_consecutive_failures", "supervisor_stops"):
        if not _hist_count(summary.get(key)):
            _hist_bad(number, "checkpoint summary %s malformed" % key)
    if summary["cycles_ok"] + summary["cycles_failed"] \
            != summary["cycles"]:
        _hist_bad(number, "checkpoint summary cycle totals inconsistent")
    if summary["entries"] != summary["cycles"] \
            + summary["supervisor_stops"]:
        _hist_bad(number, "checkpoint summary entries inconsistent")
    stages = summary.get("failures_by_stage")
    if not isinstance(stages, dict) or any(
            not isinstance(k, str) or not k or not _hist_count(v)
            for k, v in stages.items()):
        _hist_bad(number, "checkpoint summary failures_by_stage malformed")
    if sum(stages.values()) != summary["cycles_failed"]:
        _hist_bad(number, "checkpoint summary failures inconsistent")
    if not _hist_time(summary.get("total_duration_s")):
        _hist_bad(number, "checkpoint summary total_duration_s malformed")
    for key in ("first_started_at", "last_started_at"):
        value = summary.get(key)
        if (value is None) != (summary["cycles"] == 0) \
                or (value is not None and not _hist_time(value)):
            _hist_bad(number, "checkpoint summary %s malformed" % key)
    status = summary.get("last_status")
    if (status is None) != (summary["cycles"] == 0) \
            or status not in (None, "ok", "failed"):
        _hist_bad(number, "checkpoint summary last_status malformed")
    reason = summary.get("last_stop_reason")
    if (reason is None) != (summary["supervisor_stops"] == 0) \
            or reason not in (None, "completed", "stop_requested",
                              "max_consecutive_failures", "interrupted"):
        _hist_bad(number, "checkpoint summary last_stop_reason malformed")
    fp = summary.get("fingerprint")
    if fp is not None:
        if not isinstance(fp, dict) or set(fp) != {
                "cycles", "totals", "last_unresolved_total",
                "max_unresolved_total"} \
                or not _hist_count(fp.get("cycles")) \
                or fp["cycles"] > summary["cycles"]:
            _hist_bad(number, "checkpoint fingerprint summary malformed")
        totals = fp.get("totals")
        if not isinstance(totals, dict) \
                or not set(FINGERPRINT_TOTAL_KEYS) <= set(totals) \
                or set(totals) - set(FINGERPRINT_TOTAL_KEYS
                                      + FINGERPRINT_OPTIONAL_TOTAL_KEYS) \
                or any(not _hist_count(v) for v in totals.values()):
            _hist_bad(number, "checkpoint fingerprint totals malformed")
        for key in ("last_unresolved_total", "max_unresolved_total"):
            if fp.get(key) is not None and not _hist_count(fp[key]):
                _hist_bad(number, "checkpoint fingerprint %s malformed" % key)
    rec = summary.get("recovery")
    if rec is not None:
        totals = rec.get("totals") if isinstance(rec, dict) else None
        if not isinstance(rec, dict) or set(rec) != {"cycles", "totals"} \
                or not _hist_count(rec.get("cycles")) \
                or rec["cycles"] > summary["cycles"] \
                or not isinstance(totals, dict) \
                or set(totals) != set(RECOVERY_COUNT_KEYS) \
                or any(not _hist_count(v) for v in totals.values()):
            _hist_bad(number, "checkpoint recovery summary malformed")
    audit = summary.get("recovery_audit")
    if audit is not None:
        _validate_audit_summary(number, summary, audit)


def _validate_audit_summary(number, summary, audit):
    allowed = {"cycles", "cycles_with_findings", "last", "max",
               "findings_streak_current", "findings_streak_max",
               "findings_unchanged_streak_max", "cycles_escalated",
               "escalation_hook_fired_total",
               "escalation_hook_failed_total",
               "escalation_hook_attempts_max",
               "distinct_findings_fingerprints",
               "last_findings_fingerprint"}
    if not isinstance(audit, dict) or set(audit) - allowed \
            or not _hist_count(audit.get("cycles")) \
            or audit["cycles"] > summary["cycles"] \
            or not _hist_count(audit.get("cycles_with_findings")) \
            or audit["cycles_with_findings"] > audit["cycles"]:
        _hist_bad(number, "checkpoint recovery-audit summary malformed")
    for key in ("last", "max"):
        gauges = audit.get(key)
        if not isinstance(gauges, dict) \
                or set(gauges) - set(RECOVERY_AUDIT_GAUGE_KEYS) \
                or any(not _hist_count(v) for v in gauges.values()):
            _hist_bad(number,
                      "checkpoint recovery-audit %s malformed" % key)
    for key in allowed - {"cycles", "cycles_with_findings", "last",
                          "max", "last_findings_fingerprint"}:
        if key in audit and not _hist_count(audit[key]):
            _hist_bad(number,
                      "checkpoint recovery-audit %s malformed" % key)
    if audit.get("distinct_findings_fingerprints", 0) \
            > audit["cycles_with_findings"]:
        _hist_bad(number, "checkpoint distinct fingerprints inconsistent")
    last_fp = audit.get("last_findings_fingerprint")
    if last_fp is not None and not (isinstance(last_fp, str) and last_fp):
        _hist_bad(number, "checkpoint last fingerprint malformed")


def _validate_history_entry(entry, number):
    if entry.get("schema") != SCHEMA_HISTORY:
        _hist_bad(number, "schema is not %s" % SCHEMA_HISTORY)
    kind = entry.get("kind")
    if kind == "cycle":
        if not _hist_count(entry.get("cycle_index")) \
                or not _hist_time(entry.get("started_at")) \
                or not _hist_count(entry.get("consecutive_failures")):
            _hist_bad(number, "cycle index/start/failures malformed")
        for key in ("finished_at", "duration_s", "next_wait_s"):
            if entry.get(key) is not None and not _hist_time(entry[key]):
                _hist_bad(number, "cycle %s malformed" % key)
        status = entry.get("status")
        if status not in ("ok", "failed"):
            _hist_bad(number, "cycle status malformed")
        stage, error = entry.get("failed_stage"), entry.get("error")
        if status == "ok":
            if stage is not None or error is not None \
                    or entry["consecutive_failures"] != 0:
                _hist_bad(number, "ok cycle carries failure fields")
        elif not (isinstance(stage, str) and stage) \
                or not (error is None or isinstance(error, str)) \
                or entry["consecutive_failures"] < 1:
            _hist_bad(number, "failed cycle fields malformed")
        decisions = entry.get("decision_counts")
        if decisions is not None:
            if not isinstance(decisions, dict) or not decisions \
                    or set(decisions) - {"allow", "pause_new"} \
                    or any(not _hist_count(v)
                           for v in decisions.values()):
                _hist_bad(number, "cycle decision_counts malformed")
        _validate_counts(
            number, entry, "fingerprint_counts",
            FINGERPRINT_TOTAL_KEYS + FINGERPRINT_OPTIONAL_TOTAL_KEYS
            + ("unresolved_total",))
        _validate_counts(number, entry, "recovery_counts",
                         RECOVERY_COUNT_KEYS)
        _validate_counts(
            number, entry, "recovery_audit_counts",
            RECOVERY_AUDIT_COUNT_KEYS + RECOVERY_AUDIT_STREAK_KEYS
            + RECOVERY_AUDIT_HOOK_KEYS,
            binary=("findings", "findings_escalated",
                    "escalation_hook_fired", "escalation_hook_failed"))
        has_audit = "recovery_audit_counts" in entry
        if ("recovery_audit_findings_fingerprint" in entry) != has_audit:
            _hist_bad(number, "audit counts/fingerprint unpaired")
        fp = entry.get("recovery_audit_findings_fingerprint")
        if fp is not None and not (isinstance(fp, str) and fp):
            _hist_bad(number, "audit fingerprint malformed")
    elif kind == "supervisor_stop":
        if entry.get("reason") not in (
                "completed", "stop_requested",
                "max_consecutive_failures", "interrupted") \
                or not _hist_count(entry.get("cycles_run")) \
                or (entry.get("at") is not None
                    and not _hist_time(entry["at"])):
            _hist_bad(number, "supervisor_stop fields malformed")
        for key in ("cycles_ok", "cycles_failed",
                    "consecutive_failures", "max_consecutive_failures"):
            if key in entry and not _hist_count(entry[key]):
                _hist_bad(number, "supervisor_stop %s malformed" % key)
        if "cycles_ok" in entry and "cycles_failed" in entry and \
                entry["cycles_ok"] + entry["cycles_failed"] \
                != entry["cycles_run"]:
            _hist_bad(number, "supervisor_stop totals inconsistent")
    elif kind == HISTORY_CHECKPOINT_KIND:
        if not _hist_count(entry.get("pruned_entries")) \
                or entry["pruned_entries"] < 1 \
                or (entry.get("compacted_at") is not None
                    and not _hist_time(entry["compacted_at"])) \
                or ("torn_tail_dropped" in entry
                    and not _hist_count(entry["torn_tail_dropped"])):
            _hist_bad(number, "checkpoint fields malformed")
        _validate_summary(number, entry.get("summary"))
        if entry["pruned_entries"] != entry["summary"]["entries"]:
            _hist_bad(number, "checkpoint pruned_entries inconsistent")
        distinct = entry.get("distinct_findings_fingerprints")
        if not isinstance(distinct, list) or any(
                not (isinstance(v, str) and v) for v in distinct) \
                or len(set(distinct)) != len(distinct):
            _hist_bad(number, "checkpoint distinct fingerprints malformed")
        audit = entry["summary"].get("recovery_audit") or {}
        if len(distinct) != audit.get("distinct_findings_fingerprints", 0):
            _hist_bad(number, "checkpoint distinct count inconsistent")
    else:
        _hist_bad(number, "unknown kind %r" % (kind,))


def append_history(path, entry):
    """Atomically append one JSON line (O_APPEND + fsync).

    A single ``os.write`` of the whole line keeps concurrent or
    crashed appends from interleaving half-lines; the supervisor
    holds the cycle lock, so appends here are already serialized.
    A write failure raises: a supervisor that cannot keep its
    ledger must fail loud, not run unrecorded.

    Torn-tail repair (M80): a crash can still tear the final
    append (partial line, no newline). Appending onto it would
    seal a permanently corrupt merged line, so before writing,
    an unterminated tail is truncated back to the last newline
    when it does not parse as an entry, or sealed with the
    missing newline when it does. Repair assumes the same lock
    serialization as the append itself.
    """
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    line = (json.dumps(entry, sort_keys=True, allow_nan=False)
            + "\n").encode("utf-8")
    # O_BINARY: tail repair does byte-exact lseek/read/truncate;
    # Windows text mode would translate \n and shift offsets.
    fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_RDWR
                 | getattr(os, "O_BINARY", 0))
    try:
        size = os.fstat(fd).st_size
        if size:
            offset, tail = _history_tail(fd, size)
            if tail.strip():
                try:
                    _parse_history_line(tail.strip(), 0)
                except ValueError:
                    os.ftruncate(fd, offset)
                else:
                    os.write(fd, b"\n")
        written = os.write(fd, line)
        while written < len(line):  # short write: finish the line
            written += os.write(fd, line[written:])
        os.fsync(fd)
    finally:
        os.close(fd)


def _scan_history(path):
    """(entries, torn_tail_dropped) for the ledger at ``path``.

    Missing file is empty. Corruption raises -- with one
    exception (M80): a torn final line (unterminated and
    unparsable / non-object) is the expected artifact of a
    crashed append, so it is dropped and counted instead of
    bricking every later read, compaction and supervised
    restart. A valid unterminated final entry is accepted.
    Newline-terminated corruption anywhere, including the last
    line, still raises: a complete corrupt line is tampering
    or disk damage, not a crash tear.
    """
    if not os.path.exists(path):
        return [], 0
    with open(path, "rb") as handle:
        raw = handle.read()
    if not raw:
        return [], 0
    terminated = raw.endswith(b"\n")
    lines = raw.split(b"\n")
    if terminated:
        lines.pop()  # split artifact after the final newline
    entries = []
    for number, line in enumerate(lines, 1):
        stripped = line.strip()
        if not stripped:
            continue
        if number == len(lines) and not terminated:
            try:
                entries.append(_parse_history_line(stripped, number))
            except ValueError:
                return entries, 1
            continue
        entries.append(_parse_history_line(stripped, number))
    return entries, 0


def read_history(path):
    """Ledger entries in order; missing file is empty, corrupt raises.

    A torn final line from a crashed append is dropped (M80);
    see :func:`_scan_history` for the exact boundary.
    """
    return _scan_history(path)[0]


# Fingerprint count keys recorded per supervised cycle (M60): the
# episode/hook outcomes of the scan summary's ``counts``. The gauge
# ``unresolved_total`` is tracked as last/max, never summed; the
# optional ``flap``/``pruned`` totals appear only when some cycle
# actually reported them (cooldown/retention enabled).
FINGERPRINT_TOTAL_KEYS = ("new", "repeat", "resolved", "malformed",
                          "diagnosis_done", "diagnosis_failed",
                          "diagnosis_skipped")
FINGERPRINT_OPTIONAL_TOTAL_KEYS = ("flap", "pruned")


def _clean_count(value):
    """A ledger count, or None when malformed (bool/float/str/<0)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def fingerprint_counts_of(report):
    """Compact fingerprint counts from a cycle report, or None.

    Only the scan summary's integer ``counts`` are kept (bounded
    ledger lines: no episode lists). A report without the stage --
    default mode, or a cycle that failed before/at fingerprint --
    yields None and its history line stays exactly as pre-M60.
    """
    summary = report.get("fingerprint")
    if not isinstance(summary, dict):
        return None
    counts = summary.get("counts")
    if not isinstance(counts, dict):
        return None
    cleaned = {}
    for key in (FINGERPRINT_TOTAL_KEYS
                + FINGERPRINT_OPTIONAL_TOTAL_KEYS
                + ("unresolved_total",)):
        value = _clean_count(counts.get(key))
        if value is not None:
            cleaned[key] = value
    return cleaned or None


def _summarize_fingerprint(cycles):
    """Fingerprint aggregate over cycle entries, or None.

    None when no entry carries ``fingerprint_counts`` so pre-M60
    ledgers summarize byte-identically. Malformed hand-edited
    fields are ignored per-field, never crash the readback.
    """
    rows = []
    for entry in cycles:
        counts = entry.get("fingerprint_counts")
        if not isinstance(counts, dict):
            continue
        cleaned = {}
        for key in (FINGERPRINT_TOTAL_KEYS
                    + FINGERPRINT_OPTIONAL_TOTAL_KEYS
                    + ("unresolved_total",)):
            value = _clean_count(counts.get(key))
            if value is not None:
                cleaned[key] = value
        if cleaned:
            rows.append(cleaned)
    if not rows:
        return None
    totals = {key: sum(row.get(key, 0) for row in rows)
              for key in FINGERPRINT_TOTAL_KEYS}
    for key in FINGERPRINT_OPTIONAL_TOTAL_KEYS:
        if any(key in row for row in rows):
            totals[key] = sum(row.get(key, 0) for row in rows)
    unresolved = [row["unresolved_total"] for row in rows
                  if "unresolved_total" in row]
    return {
        "cycles": len(rows),
        "totals": totals,
        "last_unresolved_total": unresolved[-1] if unresolved
        else None,
        "max_unresolved_total": max(unresolved) if unresolved
        else None,
    }


# Recovery count keys recorded per supervised cycle (M61): the
# plan's integer counts plus truncation, so the ledger answers how
# much was planned vs held back by cooldown/budget each cycle.
RECOVERY_COUNT_KEYS = ("candidates", "planned", "skipped",
                       "truncated")


def recovery_counts_of(report):
    """Compact recovery counts from a cycle report, or None.

    Only the plan's integer ``counts`` plus ``truncated`` are kept
    (bounded ledger lines: no action lists). A report without the
    stage -- default mode, or a cycle that failed before/at
    recovery -- yields None and its history line stays exactly as
    pre-M61.
    """
    plan = report.get("recovery")
    if not isinstance(plan, dict):
        return None
    counts = plan.get("counts")
    if not isinstance(counts, dict):
        return None
    cleaned = {}
    for key in RECOVERY_COUNT_KEYS:
        value = _clean_count(
            plan.get("truncated") if key == "truncated"
            else counts.get(key))
        if value is not None:
            cleaned[key] = value
    return cleaned or None


def _summarize_recovery(cycles):
    """Recovery aggregate over cycle entries, or None.

    None when no entry carries ``recovery_counts`` so pre-M61
    ledgers summarize byte-identically. Malformed hand-edited
    fields are ignored per-field, never crash the readback.
    """
    rows = []
    for entry in cycles:
        counts = entry.get("recovery_counts")
        if not isinstance(counts, dict):
            continue
        cleaned = {}
        for key in RECOVERY_COUNT_KEYS:
            value = _clean_count(counts.get(key))
            if value is not None:
                cleaned[key] = value
        if cleaned:
            rows.append(cleaned)
    if not rows:
        return None
    return {
        "cycles": len(rows),
        "totals": {key: sum(row.get(key, 0) for row in rows)
                   for key in RECOVERY_COUNT_KEYS},
    }


# Recovery-audit count keys recorded per supervised cycle (M67):
# the audit's ledger gauges plus findings as 0/1. These are
# snapshots of ledger state each cycle, not per-cycle events, so
# the summary reports last/max gauges and cycles-with-findings
# rather than summing the same orphan once per cycle.
_MISSING = object()
RECOVERY_AUDIT_GAUGE_KEYS = ("rows", "corrupt_lines", "orphans",
                             "anomalies", "plans_consumed",
                             "paired_results", "legacy_results")
RECOVERY_AUDIT_COUNT_KEYS = RECOVERY_AUDIT_GAUGE_KEYS + ("findings",)
# M68 streak/escalation integers recorded alongside the gauges by
# the supervised loop (not derivable from a single cycle report).
RECOVERY_AUDIT_STREAK_KEYS = ("findings_streak",
                              "findings_unchanged_streak",
                              "findings_escalated")
# M69 escalation-hook outcome integers recorded per supervised
# cycle only when the hook is configured; M70 adds the current
# episode's cumulative attempt count, only when bounded retry
# is configured.
RECOVERY_AUDIT_HOOK_KEYS = ("escalation_hook_fired",
                            "escalation_hook_failed",
                            "escalation_hook_attempts")


def recovery_audit_counts_of(report):
    """Compact recovery-audit counts from a cycle report, or None.

    Only the summary's integer ``counts`` plus ``findings`` as 0/1
    are kept (bounded ledger lines: no orphan/anomaly lists). A
    report without the stage -- default mode, or a cycle that
    failed before/at recovery_audit -- yields None and its
    history line stays exactly as pre-M67.
    """
    summary = report.get("recovery_audit")
    if not isinstance(summary, dict):
        return None
    counts = summary.get("counts")
    if not isinstance(counts, dict):
        return None
    cleaned = {}
    for key in RECOVERY_AUDIT_GAUGE_KEYS:
        value = _clean_count(counts.get(key))
        if value is not None:
            cleaned[key] = value
    findings = summary.get("findings")
    if isinstance(findings, bool):
        cleaned["findings"] = 1 if findings else 0
    return cleaned or None


def _summarize_recovery_audit(cycles):
    """Recovery-audit aggregate over cycle entries, or None.

    None when no entry carries ``recovery_audit_counts`` so
    pre-M67 ledgers summarize byte-identically. Malformed
    hand-edited fields are ignored per-field, never crash the
    readback.
    """
    rows = []
    fingerprints = []
    for entry in cycles:
        counts = entry.get("recovery_audit_counts")
        if not isinstance(counts, dict):
            continue
        cleaned = {}
        for key in RECOVERY_AUDIT_COUNT_KEYS \
                + RECOVERY_AUDIT_STREAK_KEYS \
                + RECOVERY_AUDIT_HOOK_KEYS:
            value = _clean_count(counts.get(key))
            if value is not None:
                cleaned[key] = value
        if cleaned:
            rows.append(cleaned)
            fingerprint = entry.get(
                "recovery_audit_findings_fingerprint", _MISSING)
            if fingerprint is None or (
                    isinstance(fingerprint, str) and fingerprint):
                fingerprints.append(fingerprint)
            else:
                fingerprints.append(_MISSING)
    if not rows:
        return None
    last = {key: rows[-1][key] for key in RECOVERY_AUDIT_GAUGE_KEYS
            if key in rows[-1]}
    maximum = {}
    for key in RECOVERY_AUDIT_GAUGE_KEYS:
        values = [row[key] for row in rows if key in row]
        if values:
            maximum[key] = max(values)
    summary = {
        "cycles": len(rows),
        "cycles_with_findings": sum(row.get("findings", 0)
                                    for row in rows),
        "last": last,
        "max": maximum,
    }
    # M68 aggregates, only when the new fields are present so
    # pre-M68 ledgers summarize byte-identically; malformed fields
    # were already dropped per-field above.
    streaks = [row["findings_streak"] for row in rows
               if "findings_streak" in row]
    if streaks:
        summary["findings_streak_current"] = streaks[-1]
        summary["findings_streak_max"] = max(streaks)
    unchanged = [row["findings_unchanged_streak"] for row in rows
                 if "findings_unchanged_streak" in row]
    if unchanged:
        summary["findings_unchanged_streak_max"] = max(unchanged)
    escalated = [row["findings_escalated"] for row in rows
                 if "findings_escalated" in row]
    if escalated:
        summary["cycles_escalated"] = sum(escalated)
    # M69 aggregates, only when hook outcome fields are present
    # so pre-M69 / hookless ledgers summarize byte-identically.
    for key, total_key in (
            ("escalation_hook_fired", "escalation_hook_fired_total"),
            ("escalation_hook_failed",
             "escalation_hook_failed_total")):
        values = [row[key] for row in rows if key in row]
        if values:
            summary[total_key] = sum(values)
    # M70: attempts is a per-episode cumulative gauge, so the
    # summary reports its max (never a sum); absent on pre-M70 /
    # retryless ledgers, which summarize byte-identically.
    attempts = [row["escalation_hook_attempts"] for row in rows
                if "escalation_hook_attempts" in row]
    if attempts:
        summary["escalation_hook_attempts_max"] = max(attempts)
    valid_fingerprints = [fp for fp in fingerprints
                          if fp is not _MISSING]
    if valid_fingerprints:
        summary["distinct_findings_fingerprints"] = len(
            {fp for fp in valid_fingerprints if fp is not None})
        summary["last_findings_fingerprint"] = valid_fingerprints[-1]
    return summary


def _summarize_plain(entries):
    """Aggregate over non-checkpoint entries (pure, no I/O)."""
    cycles = [e for e in entries if e.get("kind") == "cycle"]
    stops = [e for e in entries if e.get("kind") == "supervisor_stop"]
    failed = [e for e in cycles if e.get("status") != "ok"]
    by_stage = {}
    for entry in failed:
        stage = entry.get("failed_stage") or "unknown"
        by_stage[stage] = by_stage.get(stage, 0) + 1
    summary = {
        "schema": SCHEMA_HISTORY_SUMMARY,
        "entries": len(entries),
        "cycles": len(cycles),
        "cycles_ok": len(cycles) - len(failed),
        "cycles_failed": len(failed),
        "failures_by_stage": by_stage,
        "max_consecutive_failures": max(
            [e.get("consecutive_failures") or 0 for e in cycles]
            or [0]),
        "total_duration_s": round(sum(
            e.get("duration_s") or 0.0 for e in cycles), 6),
        "first_started_at": (cycles[0].get("started_at")
                             if cycles else None),
        "last_started_at": (cycles[-1].get("started_at")
                            if cycles else None),
        "last_status": cycles[-1].get("status") if cycles else None,
        "last_stop_reason": (stops[-1].get("reason")
                             if stops else None),
        "supervisor_stops": len(stops),
    }
    fingerprint = _summarize_fingerprint(cycles)
    if fingerprint is not None:
        summary["fingerprint"] = fingerprint
    recovery = _summarize_recovery(cycles)
    if recovery is not None:
        summary["recovery"] = recovery
    recovery_audit = _summarize_recovery_audit(cycles)
    if recovery_audit is not None:
        summary["recovery_audit"] = recovery_audit
    return summary




# ---------------------------------------------------------------------------
# History retention (M72, #468): bounded ledger, exact checkpoint
# ---------------------------------------------------------------------------

def _is_checkpoint(entry):
    return isinstance(entry, dict) \
        and entry.get("kind") == HISTORY_CHECKPOINT_KIND


def _distinct_fingerprints(entries):
    """Distinct valid findings fingerprints, mirroring the audit
    summary's row selection (only cycles whose audit counts clean
    to a non-empty row contribute)."""
    found = set()
    for entry in entries:
        if entry.get("kind") != "cycle":
            continue
        counts = entry.get("recovery_audit_counts")
        if not isinstance(counts, dict):
            continue
        cleaned = [key for key in RECOVERY_AUDIT_COUNT_KEYS
                   + RECOVERY_AUDIT_STREAK_KEYS
                   + RECOVERY_AUDIT_HOOK_KEYS
                   if _clean_count(counts.get(key)) is not None]
        if not cleaned:
            continue
        fingerprint = entry.get(
            "recovery_audit_findings_fingerprint")
        if isinstance(fingerprint, str) and fingerprint:
            found.add(fingerprint)
    return found


def _checkpoint_distinct(entry):
    values = entry.get("distinct_findings_fingerprints")
    if not isinstance(values, list):
        return set()
    return {value for value in values
            if isinstance(value, str) and value}


def _int_field(summary, key):
    value = _clean_count(summary.get(key)) \
        if isinstance(summary, dict) else None
    return value or 0


def _merge_fingerprint(base, tail):
    if base is None and tail is None:
        return None
    base = base if isinstance(base, dict) else {}
    tail = tail if isinstance(tail, dict) else {}
    base_totals = base.get("totals") \
        if isinstance(base.get("totals"), dict) else {}
    tail_totals = tail.get("totals") \
        if isinstance(tail.get("totals"), dict) else {}
    totals = {}
    for key in FINGERPRINT_TOTAL_KEYS:
        totals[key] = _int_field(base_totals, key) \
            + _int_field(tail_totals, key)
    for key in FINGERPRINT_OPTIONAL_TOTAL_KEYS:
        if key in base_totals or key in tail_totals:
            totals[key] = _int_field(base_totals, key) \
                + _int_field(tail_totals, key)
    last = tail.get("last_unresolved_total")
    if last is None:
        last = base.get("last_unresolved_total")
    maxima = [value for value in (base.get("max_unresolved_total"),
                                  tail.get("max_unresolved_total"))
              if _clean_count(value) is not None]
    return {
        "cycles": _int_field(base, "cycles")
        + _int_field(tail, "cycles"),
        "totals": totals,
        "last_unresolved_total": last,
        "max_unresolved_total": max(maxima) if maxima else None,
    }


def _merge_recovery(base, tail):
    if base is None and tail is None:
        return None
    base = base if isinstance(base, dict) else {}
    tail = tail if isinstance(tail, dict) else {}
    base_totals = base.get("totals") \
        if isinstance(base.get("totals"), dict) else {}
    tail_totals = tail.get("totals") \
        if isinstance(tail.get("totals"), dict) else {}
    return {
        "cycles": _int_field(base, "cycles")
        + _int_field(tail, "cycles"),
        "totals": {key: _int_field(base_totals, key)
                   + _int_field(tail_totals, key)
                   for key in RECOVERY_COUNT_KEYS},
    }


def _merge_recovery_audit(base, tail, base_distinct, tail_distinct):
    if base is None and tail is None:
        return None
    base = base if isinstance(base, dict) else {}
    tail = tail if isinstance(tail, dict) else {}
    # ``last`` is the final audit row's gauges, even when that row
    # carried none: a tail with any audit row wins outright.
    if _int_field(tail, "cycles") > 0:
        last = tail.get("last") \
            if isinstance(tail.get("last"), dict) else {}
    else:
        last = base.get("last") \
            if isinstance(base.get("last"), dict) else {}
    base_max = base.get("max") \
        if isinstance(base.get("max"), dict) else {}
    tail_max = tail.get("max") \
        if isinstance(tail.get("max"), dict) else {}
    maximum = {}
    for key in RECOVERY_AUDIT_GAUGE_KEYS:
        values = [_clean_count(source.get(key))
                  for source in (base_max, tail_max)]
        values = [value for value in values if value is not None]
        if values:
            maximum[key] = max(values)
    summary = {
        "cycles": _int_field(base, "cycles")
        + _int_field(tail, "cycles"),
        "cycles_with_findings":
            _int_field(base, "cycles_with_findings")
            + _int_field(tail, "cycles_with_findings"),
        "last": dict(last),
        "max": maximum,
    }
    if "findings_streak_current" in tail:
        summary["findings_streak_current"] = \
            tail["findings_streak_current"]
    elif "findings_streak_current" in base:
        summary["findings_streak_current"] = \
            base["findings_streak_current"]
    for key in ("findings_streak_max",
                "findings_unchanged_streak_max",
                "escalation_hook_attempts_max"):
        values = [_clean_count(source.get(key))
                  for source in (base, tail) if key in source]
        values = [value for value in values if value is not None]
        if values:
            summary[key] = max(values)
    for key in ("cycles_escalated", "escalation_hook_fired_total",
                "escalation_hook_failed_total"):
        if key in base or key in tail:
            summary[key] = _int_field(base, key) \
                + _int_field(tail, key)
    distinct = set(base_distinct) | set(tail_distinct)
    if distinct or "distinct_findings_fingerprints" in base \
            or "distinct_findings_fingerprints" in tail:
        summary["distinct_findings_fingerprints"] = len(distinct)
        if "last_findings_fingerprint" in tail:
            summary["last_findings_fingerprint"] = \
                tail["last_findings_fingerprint"]
        else:
            summary["last_findings_fingerprint"] = \
                base.get("last_findings_fingerprint")
    return summary


def _merge_summary(base, tail, base_distinct, tail_distinct):
    """Exact merge of a pruned-prefix summary with a tail summary.

    Every field summarize_history produced over the unpruned
    ledger is reproduced: additive fields sum, gauges take the
    tail's last / the overall max, first/last timestamps keep
    their ends. ``history_pruned_entries`` is recomputed by the
    caller, never carried.
    """
    base = base if isinstance(base, dict) else {}
    failures = {}
    for source in (base, tail):
        stages = source.get("failures_by_stage")
        if isinstance(stages, dict):
            for stage, count in stages.items():
                cleaned = _clean_count(count)
                if isinstance(stage, str) and cleaned is not None:
                    failures[stage] = failures.get(stage, 0) + cleaned
    durations = [source.get("total_duration_s")
                 for source in (base, tail)]
    merged = {
        "schema": SCHEMA_HISTORY_SUMMARY,
        "entries": _int_field(base, "entries")
        + _int_field(tail, "entries"),
        "cycles": _int_field(base, "cycles")
        + _int_field(tail, "cycles"),
        "cycles_ok": _int_field(base, "cycles_ok")
        + _int_field(tail, "cycles_ok"),
        "cycles_failed": _int_field(base, "cycles_failed")
        + _int_field(tail, "cycles_failed"),
        "failures_by_stage": failures,
        "max_consecutive_failures": max(
            _int_field(base, "max_consecutive_failures"),
            _int_field(tail, "max_consecutive_failures")),
        "total_duration_s": round(sum(
            value for value in durations if _finite(value)), 6),
        "first_started_at": base.get("first_started_at")
        if base.get("first_started_at") is not None
        else tail.get("first_started_at"),
        "last_started_at": tail.get("last_started_at")
        if _int_field(tail, "cycles") > 0
        else base.get("last_started_at"),
        "last_status": tail.get("last_status")
        if _int_field(tail, "cycles") > 0
        else base.get("last_status"),
        "last_stop_reason": tail.get("last_stop_reason")
        if _int_field(tail, "supervisor_stops") > 0
        else base.get("last_stop_reason"),
        "supervisor_stops": _int_field(base, "supervisor_stops")
        + _int_field(tail, "supervisor_stops"),
    }
    fingerprint = _merge_fingerprint(
        base.get("fingerprint"), tail.get("fingerprint"))
    if fingerprint is not None:
        merged["fingerprint"] = fingerprint
    recovery = _merge_recovery(
        base.get("recovery"), tail.get("recovery"))
    if recovery is not None:
        merged["recovery"] = recovery
    audit = _merge_recovery_audit(
        base.get("recovery_audit"), tail.get("recovery_audit"),
        base_distinct, tail_distinct)
    if audit is not None:
        merged["recovery_audit"] = audit
    return merged


def summarize_history(entries):
    """Aggregate readback over ledger entries (pure, no I/O).

    Checkpoint entries (M72 retention) merge their pruned-prefix
    aggregate with the retained tail exactly; a ledger without
    checkpoints summarizes byte-identically to pre-M72. The one
    new field, ``history_pruned_entries``, appears only when a
    checkpoint is present so pruning is always visible.
    """
    checkpoints = [e for e in entries if _is_checkpoint(e)]
    rest = [e for e in entries if not _is_checkpoint(e)]
    tail = _summarize_plain(rest)
    if not checkpoints:
        return tail
    base = None
    base_distinct = set()
    pruned = 0
    for checkpoint in checkpoints:
        summary = checkpoint.get("summary")
        summary = summary if isinstance(summary, dict) else {}
        distinct = _checkpoint_distinct(checkpoint)
        if base is None:
            base = summary
            base_distinct = distinct
        else:
            base = _merge_summary(base, summary, base_distinct,
                                  distinct)
            base_distinct |= distinct
        count = _clean_count(checkpoint.get("pruned_entries"))
        pruned += count if count is not None \
            else _int_field(summary, "entries")
    merged = _merge_summary(base, tail, base_distinct,
                            _distinct_fingerprints(rest))
    merged["history_pruned_entries"] = pruned
    torn = sum(count for count in
               (_clean_count(c.get("torn_tail_dropped"))
                for c in checkpoints) if count)
    if torn:
        # M80: torn tails dropped by past compactions stay
        # visible; absent when none, shape unchanged.
        merged["torn_tail_dropped"] = torn
    return merged


def _history_summary(path):
    """Summary of the ledger at ``path`` (M80 torn-tail aware).

    A torn final line is dropped from the aggregate and
    surfaced as ``torn_tail_dropped``; a clean ledger's summary
    is byte-identical to the pre-M80 shape.
    """
    entries, torn_tail_dropped = _scan_history(path)
    summary = summarize_history(entries)
    if torn_tail_dropped:
        summary["torn_tail_dropped"] = (
            summary.get("torn_tail_dropped", 0) + torn_tail_dropped)
    return summary


def compact_history(path, max_entries, now=None):
    """Atomically bound the ledger to ``max_entries`` physical
    lines: one checkpoint aggregating the pruned prefix plus the
    newest ``max_entries - 1`` entries. Returns the physical
    line count after compaction (unchanged when already within
    bound). Corrupt input raises before anything is written, so
    a damaged ledger is never destroyed by retention. Caller
    must hold the supervisor lock (appends are serialized there).
    """
    validate_history_max_entries(max_entries)
    entries, torn_tail_dropped = _scan_history(path)
    if len(entries) <= max_entries:
        return len(entries)
    keep = max_entries - 1
    pruned, tail = entries[:-keep], entries[-keep:]
    summary = summarize_history(pruned)
    summary.pop("history_pruned_entries", None)
    # Carry forward torn tails dropped by earlier compactions
    # (recorded in the pruned checkpoint's summary) so the new
    # checkpoint's count stays cumulative (M80).
    carried = _clean_count(summary.pop("torn_tail_dropped", None))
    torn_tail_dropped += carried or 0
    distinct = set()
    for entry in pruned:
        if _is_checkpoint(entry):
            distinct |= _checkpoint_distinct(entry)
    distinct |= _distinct_fingerprints(
        [e for e in pruned if not _is_checkpoint(e)])
    checkpoint = {
        "schema": SCHEMA_HISTORY,
        "kind": HISTORY_CHECKPOINT_KIND,
        "pruned_entries": summary["entries"],
        "summary": summary,
        "distinct_findings_fingerprints": sorted(distinct),
        "compacted_at": now,
    }
    if torn_tail_dropped:
        # M80: the torn tail compaction dropped stays visible;
        # absent on a clean ledger so the shape is unchanged.
        checkpoint["torn_tail_dropped"] = torn_tail_dropped
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory,
                               prefix=".guardian-history-",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            for entry in [checkpoint] + tail:
                handle.write(json.dumps(entry, sort_keys=True,
                                            allow_nan=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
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
    return max_entries


# ---------------------------------------------------------------------------
# Atomic write + lock
# ---------------------------------------------------------------------------

def atomic_write_json(path, payload):
    """Temp file + file fsync + os.replace + directory fsync (M82)."""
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
    try:  # make the rename itself durable where supported
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


# M95 (#584): a parseable dict lock is not automatically a holder.
# Holder identity and stamps are validated semantically before any
# reclaim/renew/release decision; a corrupt dict follows the M79
# corrupt path (fresh refused untouched, aged past the grace
# reclaimable) instead of being stolen while fresh (invalid pid
# read as a dead holder), blocking for the 25h stale bound
# (token-less lock nobody can release), or crashing the contender
# (huge pid/stamp OverflowError). Bounds are generous: real pids
# fit in a signed 32-bit int on every supported platform, tokens
# are uuid hex, and stamps are epoch seconds (9999-12-31 cap).
LOCK_PID_MAX = 2 ** 31 - 1
LOCK_TOKEN_MAX_LEN = 1024
LOCK_STAMP_MAX = 253402300799.0  # 9999-12-31T23:59:59Z


def _read_lock_file(lock_path):
    """Strict-JSON lock payload, or raise OSError/ValueError.

    Duplicate keys and NaN/Infinity tokens are corruption, never
    last-wins: a duplicated ``pid``/``token`` must not let the
    second value silently replace the holder identity.
    """
    def _object(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError("duplicate key %r" % key)
            obj[key] = value
        return obj

    def _constant(token):
        raise ValueError("non-finite number %s" % token)

    with open(lock_path, encoding="utf-8") as handle:
        return json.load(handle, object_pairs_hook=_object,
                         parse_constant=_constant)


def _valid_lock_stamp(value):
    """Epoch-seconds stamp in range, overflow-safe for huge ints."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, int):
        return 0 <= value <= LOCK_STAMP_MAX
    return math.isfinite(value) and 0.0 <= value <= LOCK_STAMP_MAX


def _lock_corruption(data):
    """Corruption reason for a parsed lock payload, or None.

    Legal shapes: current ``{pid, started_at, heartbeat_at,
    token}`` and pre-M78 without ``heartbeat_at``; extra keys are
    forward compatibility and stay allowed. ``heartbeat_at`` must
    not precede ``started_at`` (acquire stamps both equal, renew
    only moves the heartbeat forward), so freshness can never be
    taken from an inconsistent future start stamp.
    """
    if not isinstance(data, dict):
        return "lock is not a JSON object"
    pid = data.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) \
            or not 1 <= pid <= LOCK_PID_MAX:
        return "lock pid is not a valid process id"
    token = data.get("token")
    if not isinstance(token, str) or not token \
            or len(token) > LOCK_TOKEN_MAX_LEN:
        return "lock token is not a non-empty string"
    if not _valid_lock_stamp(data.get("started_at")):
        return "lock started_at is not a valid stamp"
    if "heartbeat_at" in data:
        if not _valid_lock_stamp(data["heartbeat_at"]):
            return "lock heartbeat_at is not a valid stamp"
        if float(data["heartbeat_at"]) < float(data["started_at"]):
            return "lock heartbeat_at precedes started_at"
    return None


def _pid_alive(pid):
    """True if ``pid`` is a live process (never signals it)."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0 \
            or pid > LOCK_PID_MAX:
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
    except (OSError, OverflowError):
        return False
    return True



# M76: the cycle lock file alone cannot make reclaim atomic --
# check-holder-then-unlink is TOCTOU: a contender that read a stale
# holder could unlink a competitor's freshly reclaimed lock and both
# would believe they hold it (reproduced deterministically, #487).
# Acquire/release critical sections are therefore serialised by a
# ``<lock>.mutex`` sidecar flock (the M64 ledger-lock pattern:
# fcntl/msvcrt, bounded polling wait, sidecar never unlinked, fd
# non-inheritable). The mutex is held only for the brief
# check/unlink/create section, never across a cycle; the kernel
# releases it if the holder dies mid-section.
LOCK_MUTEX_TIMEOUT_S = 30.0
_LOCK_MUTEX_POLL_S = 0.05

if fcntl is not None:
    _FLOCK_EX = fcntl.LOCK_EX
    _FLOCK_NB = fcntl.LOCK_NB
    _FLOCK_UN = fcntl.LOCK_UN
else:  # pragma: no cover - exercised on Windows only
    _FLOCK_EX = 0x1
    _FLOCK_NB = 0x2
    _FLOCK_UN = 0x4


def _flock(handle, op):
    """Exclusive advisory lock; contention -> BlockingIOError."""
    if fcntl is not None:
        fcntl.flock(handle, op)
        return
    fd = handle.fileno()  # noqa: F821 - msvcrt imported above
    try:
        os.lseek(fd, 0, os.SEEK_SET)
    except OSError:
        pass
    if op & _FLOCK_UN:  # pragma: no cover - Windows only
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        return
    try:  # pragma: no cover - Windows only
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    except OSError as exc:
        raise BlockingIOError(str(exc)) from exc


@contextlib.contextmanager
def _lock_mutex(lock_path):
    """Serialise one acquire/release critical section (M76).

    Bounded wait; on timeout raise LockHeldError (fail closed:
    proceeding unserialised could delete another holder's lock).
    The sidecar file may be created and is never unlinked.
    """
    mutex_path = lock_path + ".mutex"
    directory = os.path.dirname(os.path.abspath(mutex_path))
    os.makedirs(directory, exist_ok=True)
    handle = open(mutex_path, "a+", encoding="utf-8")
    try:
        deadline = time.monotonic() + LOCK_MUTEX_TIMEOUT_S
        while True:
            try:
                _flock(handle, _FLOCK_EX | _FLOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LockHeldError(
                        "guardian cycle lock mutex %s was not "
                        "released within %g s; refusing to proceed "
                        "unserialised" % (mutex_path,
                                          LOCK_MUTEX_TIMEOUT_S))
                time.sleep(_LOCK_MUTEX_POLL_S)
        try:
            yield
        finally:
            try:
                _flock(handle, _FLOCK_UN)
            except OSError:
                pass
    finally:
        handle.close()


def _publish_lock(lock_path, payload):
    """Atomically publish the lock payload; FileExists if held.

    The payload is written to a temp file in the same directory,
    fsynced, then hard-linked into place (M79): ``os.link`` fails
    if the lock already exists and the lock path is never
    observable empty or half-written, so a holder that dies or
    fails its write mid-acquire leaves no corrupt lock behind.
    Filesystems without hardlinks fall back to O_EXCL
    create-then-write, unlinking the just-created file if the
    write fails so a failed acquire never leaks its own empty
    lock. The temp file is removed on every path.
    """
    directory = os.path.dirname(os.path.abspath(lock_path))
    fd, tmp = tempfile.mkstemp(dir=directory,
                               prefix=".guardian-lock-",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(tmp, lock_path)
            return
        except FileExistsError:
            raise
        except OSError:
            pass  # no hardlink support: fall through to O_EXCL
        fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
        except BaseException:
            try:
                os.unlink(lock_path)
            except OSError:
                pass
            raise
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def acquire_lock(lock_path, now=None, pid_alive=None,
                 stale_after=LOCK_STALE_AFTER_S):
    """Create the lock or raise LockHeldError; returns the token.

    A lock left by a dead pid, or whose heartbeat (newest of
    ``started_at`` / ``heartbeat_at``) is older than ``stale_after``
    seconds, is reclaimed; a live holder that keeps renewing its
    heartbeat (M78) is never age-reclaimed. Publication is atomic
    (M79, temp + link) and an unparsable leftover is reclaimable
    after LOCK_CORRUPT_GRACE_S. The whole check/unlink/publish
    section runs under the M76 sidecar mutex and the holder is
    re-read inside it, so two reclaimers cannot both win and
    neither can unlink the other's fresh lock.
    """
    if now is None:
        now = datetime.now(timezone.utc).timestamp()
    pid_alive = pid_alive or _pid_alive
    directory = os.path.dirname(os.path.abspath(lock_path))
    os.makedirs(directory, exist_ok=True)
    token = uuid.uuid4().hex
    payload = json.dumps({"pid": os.getpid(), "started_at": now,
                          "heartbeat_at": now,
                          "token": token}, sort_keys=True) + "\n"
    with _lock_mutex(lock_path):
        for _attempt in range(3):
            try:
                _publish_lock(lock_path, payload)
            except FileExistsError:
                holder, stale = _lock_holder(lock_path, now,
                                             pid_alive, stale_after)
                if not stale:
                    raise LockHeldError(
                        "guardian cycle already running for this "
                        "state directory (lock held by pid %s); "
                        "refusing to overlap"
                        % (holder if holder is not None
                           else "unknown"))
                try:
                    os.unlink(lock_path)
                except FileNotFoundError:
                    pass
                continue
            return token
    raise LockHeldError("guardian cycle lock is contended; "
                        "refusing to overlap")


def _lock_holder(lock_path, now, pid_alive, stale_after):
    """(holder_pid, is_stale) for an existing lock file."""
    try:
        data = _read_lock_file(lock_path)
    except (OSError, ValueError):
        data = None
    if _lock_corruption(data) is not None:
        # Half-written or corrupt (M79), including a parseable dict
        # whose pid/token/stamps are semantically invalid (M95):
        # reclaim once past the corrupt grace by mtime. Fresh
        # corrupt is refused untouched so a live holder is never
        # stolen from on the strength of a garbage pid read as
        # dead; aged corrupt has no live writer (atomic publish +
        # mutex, and a live holder renews the mtime) and must not
        # block restarts for the 25h stale bound.
        holder = data.get("pid") if isinstance(data, dict) else None
        if isinstance(holder, bool) or not isinstance(holder, int) \
                or not 1 <= holder <= LOCK_PID_MAX:
            holder = None
        try:
            age = now - os.path.getmtime(lock_path)
        except OSError:
            return holder, True
        return holder, age > LOCK_CORRUPT_GRACE_S
    pid = data["pid"]
    # Freshness is the newest stamp: a renewing holder (M78) stays
    # fresh however old started_at is; a pre-M78 lock file without
    # heartbeat_at keeps exact started_at semantics. Both stamps
    # are validated finite/in-range above, so float() cannot
    # overflow here.
    stamps = [float(data["started_at"])]
    if "heartbeat_at" in data:
        stamps.append(float(data["heartbeat_at"]))
    if now - max(stamps) > stale_after:
        return pid, True
    if not pid_alive(pid):
        return pid, True
    return pid, False


def release_lock(lock_path, token):
    """Remove the lock only if it is still ours (token match).

    The check-and-unlink runs under the M76 sidecar mutex, so a
    lock reclaimed and recreated by a new holder between the token
    check and the unlink can never be deleted by the old holder.
    """
    try:
        with _lock_mutex(lock_path):
            try:
                data = _read_lock_file(lock_path)
            except (OSError, ValueError):
                return
            # Exact unique token match only (M95): a duplicate-key
            # file never reaches here (strict parse), and an empty
            # or non-string token deletes nothing. Other fields
            # may be corrupt -- releasing our own lock is cleanup,
            # not a freshness decision.
            if isinstance(data, dict) \
                    and isinstance(token, str) and token \
                    and data.get("token") == token:
                try:
                    os.unlink(lock_path)
                except OSError:
                    pass
    except LockHeldError:
        # Mutex timeout: leave the lock file; stale reclaim by a
        # later contender is the designed recovery path.
        return


def renew_lock(lock_path, token, now=None):
    """Refresh the holder heartbeat (M78); raise if lock is lost.

    Runs under the M76 sidecar mutex and rewrites the payload
    (temp + fsync + os.replace) preserving pid/started_at/token.
    A missing file or token mismatch means the lock was reclaimed
    or released underneath us: raise LockHeldError so the run
    fails closed instead of continuing as a second writer.
    """
    if now is None:
        now = datetime.now(timezone.utc).timestamp()
    directory = os.path.dirname(os.path.abspath(lock_path))
    with _lock_mutex(lock_path):
        try:
            data = _read_lock_file(lock_path)
        except (OSError, ValueError) as error:
            raise LockHeldError(
                "guardian cycle lock %s lost (unreadable: %s); "
                "refusing to continue unguarded"
                % (lock_path, error))
        corruption = _lock_corruption(data)
        if corruption is not None:
            # M95: never rewrite (and thereby launder) a corrupt
            # lock, and never preserve a corrupted dead pid that
            # would let the next contender reclaim us. Fail
            # closed, file byte-identical.
            raise LockHeldError(
                "guardian cycle lock %s lost (corrupt: %s); "
                "refusing to continue as a second writer"
                % (lock_path, corruption))
        if data["token"] != token:
            raise LockHeldError(
                "guardian cycle lock %s lost (token mismatch); "
                "refusing to continue as a second writer" % lock_path)
        if data["pid"] != os.getpid():
            raise LockHeldError(
                "guardian cycle lock %s lost (pid mismatch); "
                "refusing to continue as a second writer" % lock_path)
        # Monotonic (M79): a wall-clock step backwards must not
        # move the heartbeat backwards -- past the stale bound the
        # heartbeat is the sole freshness evidence, and a stepped
        # renew would let a contender steal a live holder's lock.
        # The floor is started_at for a pre-M78 lock, so the
        # renewed heartbeat never precedes the start (M95).
        existing = data.get("heartbeat_at", data["started_at"])
        data["heartbeat_at"] = max(now, float(existing))
        payload = json.dumps(data, sort_keys=True) + "\n"
        fd, tmp = tempfile.mkstemp(dir=directory,
                                   prefix=".guardian-lock-",
                                   suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, lock_path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


# ---------------------------------------------------------------------------
# One cycle
# ---------------------------------------------------------------------------

def _error_text(error):
    return ("%s: %s" % (type(error).__name__, error))[:MAX_ERROR_LEN]


def _load_admission_state(path):
    """Strict load: a corrupt state must not silently reset pauses.

    Delegates to guardian_admission.load_admission_state (M82) so
    the cycle and dispatch-gate paths share one rule, schema check
    included; missing -> None, corrupt -> AdmissionStateError.
    """
    return admission_mod.load_admission_state(path)


def _run_cycle_locked(state_dir, subjects, policy, drains_path, host_id,
                      disk_path, cpu_window, thresholds, sources,
                      max_subjects, stage_timeout, cycle_now,
                      monotonic_fn, sample_fn, cycle_index,
                      fingerprint=None, recovery=None,
                      recovery_audit=None):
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

    def run_stage(name, fn, timeout=None):
        # ``timeout`` overrides the per-stage budget for this stage
        # only (the fingerprint stage adds its lock + diagnosis
        # budgets, M59); the default is the plain stage timeout.
        budget = stage_timeout if timeout is None else timeout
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
        if stage["duration_s"] > budget:
            error = StageTimeoutError(
                "stage %s took %.3fs, exceeding --stage-timeout %.3fs"
                % (name, stage["duration_s"], budget))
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

        # 5. Fingerprint (opt-in, M59): this cycle's decisions feed
        # the registry in memory. A failure here (corrupt registry,
        # lock timeout, stage-budget overrun) fails the cycle
        # fail-closed before persist, so admission state/snapshot
        # keep their previous good values. The budget adds the
        # bounded lock wait and the diagnosis-hook timeout on top
        # of the plain stage timeout.
        if fingerprint is not None:
            def do_fingerprint():
                summary = fingerprint_mod.scan_payload(
                    decisions, fingerprint["registry"], now=cycle_now,
                    hook_argv=fingerprint["hook_argv"],
                    hook_timeout=fingerprint["diagnosis_timeout"],
                    hook_runner=fingerprint["hook_runner"],
                    reopen_cooldown_seconds=
                    fingerprint["reopen_cooldown_seconds"],
                    resolved_retention_seconds=
                    fingerprint["resolved_retention_seconds"],
                    lock_timeout_seconds=
                    fingerprint["lock_timeout_seconds"],
                    hook_max_attempts=
                    fingerprint["hook_max_attempts"],
                    hook_retry_after_scans=
                    fingerprint["hook_retry_after_cycles"])
                return summary, summary["counts"]
            summary = run_stage(
                "fingerprint", do_fingerprint,
                timeout=stage_timeout
                + fingerprint["lock_timeout_seconds"]
                + fingerprint["diagnosis_timeout"])
            report["fingerprint"] = summary

        # 6. Recovery (opt-in, M61): plan-only. The timeline is
        # aggregated from the gate ledgers with this cycle's
        # admission state (current decisions), never synthesized
        # from admission state alone. Policy/prior/work-item files
        # are read here, each cycle: a corrupt policy or unreadable
        # ledger fails the cycle fail-closed before persist, so
        # admission state/snapshot keep their previous good values
        # and the decisions above are not polluted. Nothing is
        # executed, no drain is cleared, the executor is not
        # invoked. Planned actions accumulate into the run's prior
        # list so the planner cooldown suppresses re-planning the
        # same fingerprint in later cycles of this run.
        if recovery is not None:
            def do_recovery():
                policy_doc = _load_recovery_json(
                    recovery["policy_path"], "recovery policy")
                prior = []
                if recovery["prior_path"]:
                    prior = _load_recovery_json(
                        recovery["prior_path"], "recovery prior")
                    if not isinstance(prior, list):
                        raise ValueError(
                            "recovery prior must be a JSON list")
                prior = prior + list(recovery["prior_actions"])
                work_items = None
                if recovery["work_items_path"]:
                    work_items = _load_recovery_json(
                        recovery["work_items_path"],
                        "recovery work items")
                timeline = timeline_mod.build_timeline(
                    recovery["ledger_paths"], state=admission_state)
                plan = recovery_mod.plan_recovery(
                    timeline, policy=policy_doc, now=cycle_now,
                    prior_actions=prior, work_items=work_items)
                if recovery.get("plan_out_path"):
                    # M62 durable handoff: the exact plan object
                    # (guardian-recovery-plan/1, generated_at
                    # included) is written atomically inside the
                    # recovery stage, before persist. A write
                    # failure therefore fails the cycle
                    # fail-closed exactly like a corrupt policy:
                    # admission state / snapshot keep their
                    # previous good values, and the prior-action
                    # accumulation below never runs. The executor
                    # is still never invoked from here.
                    atomic_write_json(recovery["plan_out_path"], plan)
                counts = dict(plan["counts"])
                counts["truncated"] = plan["truncated"]
                return plan, counts
            plan = run_stage("recovery", do_recovery)
            report["recovery"] = plan
            recovery["prior_actions"].extend(
                {"fingerprint": action["fingerprint"],
                 "planned_at": action["planned_at"]}
                for action in plan["actions"])

        # 7. Recovery audit (opt-in, M67): read-only visibility
        # over the recovery executor's ledger, reusing the M66
        # audit in process. Findings (orphan / corrupt / anomaly)
        # are reported, never acted on: the cycle still completes,
        # no orphan is resolved, no ledger row is written, and the
        # executor is never invoked. An audit I/O error or lock
        # timeout raises here and fails the cycle fail-closed
        # before persist, so admission state/snapshot keep their
        # previous good values. The budget adds the bounded lock
        # wait on top of the plain stage timeout, like the
        # fingerprint stage. The report summary is compact counts
        # plus booleans only: no file paths, no orphan lists.
        if recovery_audit is not None:
            def do_recovery_audit():
                audit = recovery_audit_mod.audit_ledger(
                    recovery_audit["ledger_path"], now=cycle_now,
                    cooldown_s=recovery_audit["cooldown_s"],
                    lock_timeout_seconds=
                    recovery_audit["lock_timeout_seconds"])
                audit_counts = audit["counts"]
                counts = {key: audit_counts[key]
                          for key in RECOVERY_AUDIT_GAUGE_KEYS}
                findings = not audit["clean"]
                summary = {
                    "schema": "guardian-recovery-audit-summary/1",
                    "ledger_exists": audit["ledger_exists"],
                    "clean": audit["clean"],
                    "findings": findings,
                    "findings_fingerprint":
                        recovery_audit_findings_fingerprint(audit),
                    "counts": counts,
                }
                ages = [orphan["age_s"] for orphan in audit["orphans"]
                        if _finite(orphan.get("age_s"))]
                summary["oldest_orphan_age_s"] = (
                    max(ages) if ages else None)
                if recovery_audit["cooldown_s"] is not None:
                    summary["orphans_still_cooling"] = sum(
                        1 for orphan in audit["orphans"]
                        if orphan.get("still_cooling") is True)
                stage_counts = dict(counts)
                stage_counts["findings"] = findings
                stage_counts["ledger_exists"] = audit["ledger_exists"]
                return summary, stage_counts
            audit_summary = run_stage(
                "recovery_audit", do_recovery_audit,
                timeout=stage_timeout
                + recovery_audit["lock_timeout_seconds"])
            report["recovery_audit"] = audit_summary

        # 8. Persist: only a fully successful cycle writes state,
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
              pid_alive_fn=None, cycle_index=0,
              fingerprint_registry=None, fingerprint_hook_argv=None,
              fingerprint_reopen_cooldown_seconds=None,
              fingerprint_resolved_retention_seconds=None,
              fingerprint_lock_timeout_seconds=None,
              fingerprint_diagnosis_timeout=None,
              fingerprint_hook_max_attempts=None,
              fingerprint_hook_retry_after_cycles=None,
              fingerprint_hook_runner=None,
              recovery_policy=None, recovery_ledgers=None,
              recovery_prior=None, recovery_work_items=None,
              recovery_plan_out=None,
              recovery_audit_ledger=None,
              recovery_audit_cooldown_s=None,
              recovery_audit_lock_timeout_seconds=None,
              recovery_audit_escalate_after_cycles=None,
              recovery_audit_escalation_hook_argv=None,
              recovery_audit_escalation_hook_timeout_seconds=None,
              recovery_audit_escalation_hook_max_attempts=None,
              recovery_audit_escalation_hook_retry_after_cycles=None,
              recovery_audit_escalation_hook_runner=None):
    """Run one cycle under the lock; returns the cycle report dict.

    Stage failures are reported (``status: "failed"``), not raised;
    :class:`LockHeldError`, subject validation errors and
    fingerprint configuration errors raise (the last before any
    cycle work, M59).
    """
    fingerprint = validate_fingerprint_config(
        registry=fingerprint_registry, hook_argv=fingerprint_hook_argv,
        reopen_cooldown_seconds=fingerprint_reopen_cooldown_seconds,
        resolved_retention_seconds=
        fingerprint_resolved_retention_seconds,
        lock_timeout_seconds=fingerprint_lock_timeout_seconds,
        diagnosis_timeout=fingerprint_diagnosis_timeout,
        hook_max_attempts=fingerprint_hook_max_attempts,
        hook_retry_after_cycles=
        fingerprint_hook_retry_after_cycles,
        hook_runner=fingerprint_hook_runner)
    recovery = validate_recovery_config(
        policy_path=recovery_policy, ledger_paths=recovery_ledgers,
        prior_path=recovery_prior,
        work_items_path=recovery_work_items,
        plan_out_path=recovery_plan_out)
    recovery_audit = validate_recovery_audit_config(
        ledger_path=recovery_audit_ledger,
        cooldown_s=recovery_audit_cooldown_s,
        lock_timeout_seconds=recovery_audit_lock_timeout_seconds,
        escalate_after_cycles=recovery_audit_escalate_after_cycles,
        escalation_hook_argv=recovery_audit_escalation_hook_argv,
        escalation_hook_timeout_seconds=
        recovery_audit_escalation_hook_timeout_seconds,
        escalation_hook_max_attempts=
        recovery_audit_escalation_hook_max_attempts,
        escalation_hook_retry_after_cycles=
        recovery_audit_escalation_hook_retry_after_cycles,
        escalation_hook_runner=
        recovery_audit_escalation_hook_runner)
    if recovery_audit and recovery_audit["escalation_hook_argv"]:
        raise ValueError(
            "recovery-audit escalation hook requires the "
            "supervised loop (run_supervised / --loop): "
            "escalation is a cross-cycle signal a single cycle "
            "cannot produce")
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
            sample_fn or host_sample.sample_host, cycle_index,
            fingerprint=fingerprint, recovery=recovery,
            recovery_audit=recovery_audit)
    finally:
        release_lock(lock_path, token)


def _loop_context(state_dir, cycle_kwargs, supervised=False):
    """Shared per-loop setup for run_cycles / run_supervised."""
    cycle_kwargs = dict(cycle_kwargs)
    host_id = cycle_kwargs.get("host_id", "local-host")
    # Fingerprint config is validated before the state dir is
    # prepared or the lock taken: a configuration error must not
    # surface only after the first cycle's admission (M59).
    fingerprint = validate_fingerprint_config(
        registry=cycle_kwargs.pop("fingerprint_registry", None),
        hook_argv=cycle_kwargs.pop("fingerprint_hook_argv", None),
        reopen_cooldown_seconds=cycle_kwargs.pop(
            "fingerprint_reopen_cooldown_seconds", None),
        resolved_retention_seconds=cycle_kwargs.pop(
            "fingerprint_resolved_retention_seconds", None),
        lock_timeout_seconds=cycle_kwargs.pop(
            "fingerprint_lock_timeout_seconds", None),
        diagnosis_timeout=cycle_kwargs.pop(
            "fingerprint_diagnosis_timeout", None),
        hook_max_attempts=cycle_kwargs.pop(
            "fingerprint_hook_max_attempts", None),
        hook_retry_after_cycles=cycle_kwargs.pop(
            "fingerprint_hook_retry_after_cycles", None),
        hook_runner=cycle_kwargs.pop("fingerprint_hook_runner", None))
    recovery = validate_recovery_config(
        policy_path=cycle_kwargs.pop("recovery_policy", None),
        ledger_paths=cycle_kwargs.pop("recovery_ledgers", None),
        prior_path=cycle_kwargs.pop("recovery_prior", None),
        work_items_path=cycle_kwargs.pop("recovery_work_items", None),
        plan_out_path=cycle_kwargs.pop("recovery_plan_out", None))
    recovery_audit = validate_recovery_audit_config(
        ledger_path=cycle_kwargs.pop("recovery_audit_ledger", None),
        cooldown_s=cycle_kwargs.pop("recovery_audit_cooldown_s",
                                    None),
        lock_timeout_seconds=cycle_kwargs.pop(
            "recovery_audit_lock_timeout_seconds", None),
        escalate_after_cycles=cycle_kwargs.pop(
            "recovery_audit_escalate_after_cycles", None),
        escalation_hook_argv=cycle_kwargs.pop(
            "recovery_audit_escalation_hook_argv", None),
        escalation_hook_timeout_seconds=cycle_kwargs.pop(
            "recovery_audit_escalation_hook_timeout_seconds", None),
        escalation_hook_max_attempts=cycle_kwargs.pop(
            "recovery_audit_escalation_hook_max_attempts", None),
        escalation_hook_retry_after_cycles=cycle_kwargs.pop(
            "recovery_audit_escalation_hook_retry_after_cycles",
            None),
        escalation_hook_runner=cycle_kwargs.pop(
            "recovery_audit_escalation_hook_runner", None))
    if recovery_audit and recovery_audit["escalation_hook_argv"] \
            and not supervised:
        raise ValueError(
            "recovery-audit escalation hook requires the "
            "supervised loop (run_supervised / --loop): "
            "escalation is a cross-cycle signal a bounded "
            "non-supervised loop cannot produce")
    return {
        "fingerprint": fingerprint,
        "recovery": recovery,
        "recovery_audit": recovery_audit,
        "subjects": _prepare(state_dir,
                             cycle_kwargs.pop("subjects", None),
                             host_id),
        "drains_path": cycle_kwargs.pop("drains_path", None) or
            os.path.join(state_dir, DRAINS_NAME),
        "stage_timeout": clamp_stage_timeout(cycle_kwargs.pop(
            "stage_timeout", DEFAULT_STAGE_TIMEOUT_S)),
        "monotonic_fn": cycle_kwargs.pop("monotonic_fn", None)
            or time.monotonic,
        "sample_fn": cycle_kwargs.pop("sample_fn", None)
            or host_sample.sample_host,
        "pid_alive_fn": cycle_kwargs.pop("pid_alive_fn", None),
        "host_id": host_id,
        "kwargs": cycle_kwargs,
    }


def _execute_cycle(state_dir, ctx, cycle_now, index):
    kwargs = ctx["kwargs"]
    return _run_cycle_locked(
        state_dir, ctx["subjects"], kwargs.get("policy"),
        ctx["drains_path"], ctx["host_id"], kwargs.get("disk_path"),
        kwargs.get("cpu_window", host_sample.DEFAULT_CPU_WINDOW_S),
        kwargs.get("thresholds"), kwargs.get("sources"),
        kwargs.get("max_subjects", inventory_mod.MAX_SUBJECTS),
        ctx["stage_timeout"], cycle_now, ctx["monotonic_fn"],
        ctx["sample_fn"], index, fingerprint=ctx["fingerprint"],
        recovery=ctx["recovery"],
        recovery_audit=ctx["recovery_audit"])


def _base_now(now, now_fn):
    if now is not None:
        return now
    return now_fn() if now_fn else datetime.now(timezone.utc).timestamp()


def run_cycles(state_dir, interval=0.0, max_cycles=1, sleep_fn=None,
               now=None, now_fn=None, **cycle_kwargs):
    """Run a bounded loop under one lock; returns the report list.

    Stops at the first failed cycle (fail loud, never spin on a
    broken pipeline). ``now`` is the base epoch for cycle 0; later
    cycles advance by ``interval`` (replay/testing), otherwise each
    cycle reads ``now_fn`` / the wall clock. For failure-tolerant
    continuous supervision use :func:`run_supervised` (``--loop``).
    """
    ctx = _loop_context(state_dir, cycle_kwargs)
    interval = clamp_interval(interval)
    count = effective_cycle_count(interval, max_cycles)
    sleep_fn = sleep_fn or time.sleep
    base_now = _base_now(now, now_fn)
    lock_path = os.path.join(state_dir, LOCK_NAME)
    token = acquire_lock(lock_path, now=base_now,
                         pid_alive=ctx["pid_alive_fn"])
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
            # M78: renew the lock heartbeat (real wall clock, not
            # the replay cycle clock) so a long bounded run is
            # never age-reclaimed; losing the lock fails closed.
            renew_lock(lock_path, token)
            report = _execute_cycle(state_dir, ctx, cycle_now, index)
            reports.append(report)
            if report["status"] != "ok":
                break
        return reports
    finally:
        release_lock(lock_path, token)


def run_supervised(state_dir, interval=DEFAULT_INTERVAL_S,
                   max_cycles=1, backoff_base=None, backoff_max=None,
                   max_consecutive_failures=
                   DEFAULT_MAX_CONSECUTIVE_FAILURES,
                   history_path=None, history_max_entries=None,
                   stop_path=None,
                   stop_requested_fn=None, sleep_fn=None, now=None,
                   now_fn=None, **cycle_kwargs):
    """Continuous bounded supervision under one lock (M54, #377).

    Unlike :func:`run_cycles`, a failed cycle does not stop the
    supervisor: it waits ``backoff_delay`` (capped exponential,
    base defaults to ``interval``) and continues. Reaching
    ``max_consecutive_failures`` consecutive failures stops
    fail-closed. A stop file (default ``<state-dir>/stop``) or
    ``stop_requested_fn()`` (signal flag) stops gracefully at the
    next cycle boundary; the wait between cycles is interruptible
    when the real sleep is used. Every cycle appends one history
    ledger line and the run appends a final ``supervisor_stop``
    record. Returns a summary dict with the cycle reports.

    ``history_max_entries`` (M72, opt-in) bounds the history
    ledger's physical lines via exact checkpoint compaction
    under the supervisor lock; None keeps the pre-M72 unbounded
    ledger byte-identical. A corrupt pre-existing ledger with
    retention on fails closed before any cycle runs.
    """
    validate_history_max_entries(history_max_entries)
    ctx = _loop_context(state_dir, cycle_kwargs, supervised=True)
    interval = clamp_interval(interval)
    count = effective_cycle_count(interval, max_cycles)
    base = clamp_backoff(
        interval if backoff_base is None else backoff_base,
        interval if interval > 0 else 1.0)
    cap = clamp_backoff(
        DEFAULT_BACKOFF_MAX_S if backoff_max is None else backoff_max,
        DEFAULT_BACKOFF_MAX_S)
    cap = max(cap, base)
    failure_limit = clamp_max_consecutive_failures(
        max_consecutive_failures)
    history_path = history_path or os.path.join(state_dir, HISTORY_NAME)
    stop_path = stop_path or os.path.join(state_dir, STOP_NAME)
    base_now = _base_now(now, now_fn)
    lock_path = os.path.join(state_dir, LOCK_NAME)
    token = acquire_lock(lock_path, now=base_now,
                         pid_alive=ctx["pid_alive_fn"])

    def stop_requested():
        if stop_requested_fn is not None and stop_requested_fn():
            return True
        return os.path.exists(stop_path)

    def wait(seconds):
        if seconds <= 0:
            return
        if sleep_fn is not None:
            sleep_fn(seconds)
            return
        deadline = time.monotonic() + seconds
        next_renew = time.monotonic() + LOCK_HEARTBEAT_INTERVAL_S
        while not stop_requested():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            if time.monotonic() >= next_renew:
                # M78: keep the heartbeat fresh through long
                # interval/backoff waits.
                renew_lock(lock_path, token)
                next_renew = (time.monotonic()
                              + LOCK_HEARTBEAT_INTERVAL_S)
            time.sleep(min(remaining, 0.2))

    reports = []
    consecutive = 0
    worst_consecutive = 0
    # M68 findings persistence across supervised cycles.
    audit_findings_streak = 0
    audit_unchanged_streak = 0
    audit_last_fingerprint = None
    audit_prev_findings = False
    stop_reason = "completed"
    virtual_now = base_now
    history_count = None
    try:
        if history_max_entries is not None:
            # Fail closed on a corrupt stock ledger and bound an
            # already-oversized one before the first cycle; the
            # count is then tracked in memory (appends here are
            # the only writers, serialized by the lock).
            history_count = len(read_history(history_path))
            if history_count > history_max_entries:
                history_count = compact_history(
                    history_path, history_max_entries, now=base_now)
        for index in range(count):
            if stop_requested():
                stop_reason = "stop_requested"
                break
            if now is not None:
                cycle_now = virtual_now
            elif now_fn:
                cycle_now = now_fn()
            else:
                cycle_now = datetime.now(timezone.utc).timestamp()
            # M78: boundary heartbeat renewal (real wall clock);
            # a lost lock raises and fails the run closed.
            renew_lock(lock_path, token)
            try:
                report = _execute_cycle(state_dir, ctx, cycle_now,
                                        index)
            except (KeyboardInterrupt, SystemExit):
                append_history(history_path, {
                    "schema": SCHEMA_HISTORY,
                    "kind": "supervisor_stop",
                    "reason": "interrupted",
                    "cycles_run": len(reports),
                    "consecutive_failures": consecutive,
                    "at": cycle_now,
                })
                if history_max_entries is not None:
                    try:
                        compact_history(history_path,
                                        history_max_entries,
                                        now=cycle_now)
                    except Exception:
                        pass  # the interrupt itself must propagate
                raise
            reports.append(report)
            if report["status"] == "ok":
                consecutive = 0
            else:
                consecutive += 1
                worst_consecutive = max(worst_consecutive, consecutive)
            last = index == count - 1
            limit_hit = consecutive >= failure_limit
            if last or limit_hit:
                next_wait = None
            elif report["status"] == "ok":
                next_wait = interval
            else:
                next_wait = backoff_delay(consecutive, base, cap)
            history_entry = {
                "schema": SCHEMA_HISTORY,
                "kind": "cycle",
                "cycle_index": index,
                "started_at": report["started_at"],
                "finished_at": report.get("finished_at"),
                "status": report["status"],
                "duration_s": report.get("duration_s"),
                "failed_stage": report.get("failed_stage"),
                "error": report.get("error"),
                "decision_counts": report.get("decision_counts"),
                "consecutive_failures": consecutive,
                "next_wait_s": next_wait,
            }
            # M60: fingerprint outcomes join the ledger (compact
            # counts only) so supervision audit does not depend on
            # the overwritten per-cycle report. Absent stage =>
            # absent key, pre-M60 line shape unchanged.
            fp_counts = fingerprint_counts_of(report)
            if fp_counts is not None:
                history_entry["fingerprint_counts"] = fp_counts
            # M61: same for the plan-only recovery stage (compact
            # counts only). Absent stage => absent key.
            rec_counts = recovery_counts_of(report)
            if rec_counts is not None:
                history_entry["recovery_counts"] = rec_counts
            # M67: same for the read-only recovery-audit stage
            # (compact integer counts only). Absent stage =>
            # absent key, pre-M67 line shape unchanged. Findings
            # do not fail the cycle, so a findings cycle records
            # status ok with findings=1 here.
            audit_counts = recovery_audit_counts_of(report)
            if audit_counts is None:
                # Stage absent/failed: the streak breaks, so the
                # next findings cycle starts again at 1.
                audit_findings_streak = 0
                audit_unchanged_streak = 0
                audit_last_fingerprint = None
                audit_prev_findings = False
            else:
                fingerprint = (report.get("recovery_audit") or {}).get(
                    "findings_fingerprint")
                if not (isinstance(fingerprint, str)
                        and fingerprint):
                    fingerprint = None
                if audit_counts.get("findings") == 1:
                    audit_findings_streak += 1
                    if audit_prev_findings and fingerprint is not None \
                            and fingerprint == audit_last_fingerprint:
                        audit_unchanged_streak += 1
                    else:
                        audit_unchanged_streak = 1
                    audit_prev_findings = True
                else:
                    audit_findings_streak = 0
                    audit_unchanged_streak = 0
                    audit_prev_findings = False
                audit_last_fingerprint = fingerprint
                audit_counts["findings_streak"] = \
                    audit_findings_streak
                audit_counts["findings_unchanged_streak"] = \
                    audit_unchanged_streak
                escalate_after = (ctx["recovery_audit"] or {}).get(
                    "escalate_after_cycles")
                if escalate_after is not None:
                    audit_counts["findings_escalated"] = 1 if (
                        audit_counts.get("findings") == 1
                        and audit_unchanged_streak
                        >= escalate_after) else 0
                # M69: one-shot escalation hook. Fired/failed join
                # the counts only when the hook is configured, so
                # hookless history lines stay exactly pre-M69;
                # M70 attempts joins only with bounded retry.
                hook_result = maybe_fire_escalation_hook(
                    state_dir, ctx["recovery_audit"], fingerprint,
                    audit_counts.get("findings") == 1,
                    audit_counts.get("findings_escalated") == 1,
                    audit_findings_streak,
                    audit_unchanged_streak,
                    {key: audit_counts[key]
                     for key in RECOVERY_AUDIT_GAUGE_KEYS
                     if key in audit_counts},
                    index, cycle_now)
                if hook_result is not None:
                    audit_counts["escalation_hook_fired"] = \
                        hook_result[0]
                    audit_counts["escalation_hook_failed"] = \
                        hook_result[1]
                    if hook_result[2] is not None:
                        audit_counts[
                            "escalation_hook_attempts"] = \
                            hook_result[2]
                history_entry["recovery_audit_counts"] = audit_counts
                history_entry[
                    "recovery_audit_findings_fingerprint"] = fingerprint
            append_history(history_path, history_entry)
            if history_max_entries is not None:
                history_count += 1
                if history_count > history_max_entries:
                    history_count = compact_history(
                        history_path, history_max_entries,
                        now=cycle_now)
            if limit_hit:
                stop_reason = "max_consecutive_failures"
                break
            if last:
                break
            wait(next_wait)
            virtual_now = cycle_now + next_wait
        append_history(history_path, {
            "schema": SCHEMA_HISTORY,
            "kind": "supervisor_stop",
            "reason": stop_reason,
            "cycles_run": len(reports),
            "cycles_ok": sum(1 for r in reports
                             if r["status"] == "ok"),
            "cycles_failed": sum(1 for r in reports
                                 if r["status"] != "ok"),
            "consecutive_failures": consecutive,
            "max_consecutive_failures": worst_consecutive,
            "at": (reports[-1].get("finished_at") if reports
                   else base_now),
        })
        if history_max_entries is not None:
            history_count += 1
            if history_count > history_max_entries:
                compact_history(history_path, history_max_entries,
                                now=base_now)
    finally:
        release_lock(lock_path, token)
    if stop_reason == "stop_requested":
        status = "stopped"
    elif stop_reason == "max_consecutive_failures" or consecutive:
        status = "failed"
    else:
        status = "ok"
    return {
        "schema": SCHEMA_SUPERVISE,
        "status": status,
        "stop_reason": stop_reason,
        "cycles_run": len(reports),
        "cycles_ok": sum(1 for r in reports if r["status"] == "ok"),
        "cycles_failed": sum(1 for r in reports
                             if r["status"] != "ok"),
        "consecutive_failures": consecutive,
        "max_consecutive_failures": worst_consecutive,
        "failure_limit": failure_limit,
        "interval_s": interval,
        "backoff_base_s": base,
        "backoff_max_s": cap,
        "cycles": reports,
    }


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
        description="Guardian cycle pipeline + supervision "
                    "(M53/M54, fingerprint M59, recovery M61, "
                    "recovery audit M67): "
                    "sample -> inventory -> observe -> admission "
                    "-> [fingerprint] -> [recovery] "
                    "-> [recovery_audit] -> persist, "
                    "bounded, "
                    "lock-guarded, atomic, fail-closed. "
                    "--loop supervises continuously "
                    "with backoff + history ledger. Exit 0 ok or "
                    "graceful stop (pause_new is a valid outcome), "
                    "1 failure, 2 usage/config error, 4 lock held.")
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
    parser.add_argument("--loop", action="store_true",
                        help="supervised continuous mode (M54): "
                             "requires --max-cycles; a failed cycle "
                             "backs off and continues instead of "
                             "stopping; writes history.jsonl")
    parser.add_argument("--backoff-base", type=float,
                        help="first failure wait seconds, doubling "
                             "per consecutive failure (default: "
                             "--interval, clamped 0..3600)")
    parser.add_argument("--backoff-max", type=float,
                        help="backoff cap seconds (default 300, "
                             "clamped 0..3600)")
    parser.add_argument("--max-consecutive-failures", type=int,
                        default=DEFAULT_MAX_CONSECUTIVE_FAILURES,
                        help="stop fail-closed after this many "
                             "consecutive failed cycles (default 3)")
    parser.add_argument("--history-file",
                        help="history ledger path (default "
                             "<state-dir>/history.jsonl)")
    parser.add_argument("--stop-file",
                        help="graceful-stop file (default "
                             "<state-dir>/stop); checked at cycle "
                             "boundaries, never auto-cleared")
    parser.add_argument("--history-max-entries", type=int,
                        help="opt-in history ledger bound (M72, "
                             "--loop only): compact to a checkpoint "
                             "plus the newest entries so physical "
                             "lines never exceed this count; summary "
                             "stays exact")
    parser.add_argument("--history-summary", action="store_true",
                        help="print the history ledger summary and "
                             "exit (read-only, runs no cycle)")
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
    parser.add_argument("--fingerprint-registry",
                        help="opt-in fingerprint stage (M59): failure "
                             "fingerprint registry JSON path; each "
                             "cycle's decisions are scanned into it "
                             "after admission, before persist "
                             "(created if absent, never silently "
                             "rebuilt if corrupt; a scan failure "
                             "fails the cycle and keeps the previous "
                             "admission state/snapshot). Unset: no "
                             "fingerprint stage, behaviour unchanged")
    parser.add_argument("--fingerprint-hook-json",
                        help='one-shot diagnosis hook as a JSON argv '
                             'list, e.g. \'["/path/to/hook", '
                             '"{fingerprint}"]\'; requires '
                             '--fingerprint-registry')
    parser.add_argument("--fingerprint-reopen-cooldown-seconds",
                        type=float,
                        help="fingerprint flap damping window "
                             "seconds (default 0 = off); requires "
                             "--fingerprint-registry")
    parser.add_argument("--fingerprint-resolved-retention-seconds",
                        type=float,
                        help="fingerprint resolved-entry retention "
                             "seconds (default 0 = keep forever); "
                             "requires --fingerprint-registry")
    parser.add_argument("--fingerprint-lock-timeout-seconds",
                        type=float,
                        help="bounded wait for the fingerprint "
                             "registry lock (default %g); requires "
                             "--fingerprint-registry"
                             % fingerprint_mod.DEFAULT_LOCK_TIMEOUT_S)
    parser.add_argument("--fingerprint-diagnosis-timeout", type=float,
                        help="diagnosis hook timeout seconds "
                             "(default %g); requires "
                             "--fingerprint-registry"
                             % fingerprint_mod.DEFAULT_HOOK_TIMEOUT_S)
    parser.add_argument("--fingerprint-hook-max-attempts", type=int,
                        help="opt-in bounded retry for the "
                             "fingerprint diagnosis hook (M71): a "
                             "failed/timed-out attempt is retried "
                             "on later cycles until it succeeds "
                             "(then deduped) or attempts are "
                             "exhausted (status exhausted); "
                             "requires --fingerprint-registry and "
                             "--fingerprint-hook-json. Unset: at "
                             "most once per episode")
    parser.add_argument("--fingerprint-hook-retry-after-cycles",
                        type=int,
                        help="diagnosis hook retry cooldown in "
                             "cycles that see the entry (default "
                             "1 = next such cycle); requires "
                             "--fingerprint-hook-max-attempts")
    parser.add_argument("--recovery-policy",
                        help="opt-in recovery stage (M61): recovery "
                             "policy JSON path for the plan-only "
                             "planner; each cycle plans bounded "
                             "recovery actions into the report "
                             "after admission (and fingerprint), "
                             "before persist. Executes nothing, "
                             "never clears drains. A corrupt policy "
                             "fails the cycle and keeps the "
                             "previous admission state/snapshot. "
                             "Unset: no recovery stage, behaviour "
                             "unchanged")
    parser.add_argument("--recovery-ledger", action="append",
                        default=[],
                        help="gate ledger JSONL for the recovery "
                             "timeline (repeatable; at least one "
                             "required with --recovery-policy)")
    parser.add_argument("--recovery-prior",
                        help="prior planned/executed actions JSON "
                             "list for recovery cooldown dedup "
                             "across runs; requires "
                             "--recovery-policy")
    parser.add_argument("--recovery-work-items",
                        help="work items JSON list with "
                             "submission_state for the recovery "
                             "planner; requires --recovery-policy")
    parser.add_argument("--recovery-plan-out",
                        help="durable plan handoff (M62): write each "
                             "cycle's recovery plan atomically "
                             "(temp file + replace) to this path, "
                             "in the exact guardian-recovery-plan/1 "
                             "format the recovery executor "
                             "consumes; a write failure fails the "
                             "cycle and keeps the previous "
                             "admission state/snapshot. Requires "
                             "--recovery-policy; unset: no plan "
                             "file, behaviour unchanged. The "
                             "executor is never invoked here")
    parser.add_argument("--recovery-audit-ledger",
                        help="opt-in recovery-audit stage (M67): "
                             "recovery executor ledger JSONL to "
                             "audit read-only each cycle after "
                             "admission (and fingerprint/recovery), "
                             "before persist; orphan/corrupt/"
                             "anomaly findings land in the report "
                             "and history as compact counts and "
                             "never fail the cycle, resolve "
                             "anything, or write ledger rows. An "
                             "unreadable ledger or lock timeout "
                             "fails the cycle and keeps the "
                             "previous admission state/snapshot; "
                             "a missing ledger is a clean empty "
                             "audit. Unset: no audit stage, "
                             "behaviour unchanged. The executor "
                             "is never invoked here")
    parser.add_argument("--recovery-audit-cooldown-s", type=float,
                        help="cooldown seconds used to report how "
                             "many orphans are still cooling; "
                             "requires --recovery-audit-ledger")
    parser.add_argument(
        "--recovery-audit-lock-timeout-seconds", type=float,
        help="bounded wait for the audit snapshot lock "
             "(default %g, range [0, %g]); requires "
             "--recovery-audit-ledger"
             % (recovery_exec_mod.DEFAULT_LOCK_TIMEOUT_S,
                recovery_exec_mod.MAX_LOCK_TIMEOUT_S))
    parser.add_argument(
        "--recovery-audit-escalate-after-cycles", type=int,
        help="escalation threshold (M68): in supervised history, "
             "mark findings_escalated once the identical findings "
             "fingerprint has persisted this many consecutive "
             "cycles; requires --recovery-audit-ledger; "
             "visibility only, never fails a cycle")
    parser.add_argument(
        "--recovery-audit-escalation-hook-json",
        help="one-shot escalation hook as a JSON argv list, e.g. "
             "'[\"/path/to/hook\", \"{fingerprint}\"]' (M69): "
             "fires exactly once when the identical findings "
             "fingerprint first crosses "
             "--recovery-audit-escalate-after-cycles, deduped "
             "durably across supervisor restarts, re-armed by a "
             "changed fingerprint or a clean cycle; context JSON "
             "on stdin, placeholders {fingerprint}/"
             "{findings_streak}/{findings_unchanged_streak}/"
             "{escalate_after_cycles}; hook failure/timeout is "
             "recorded in history and never fails the loop; "
             "requires --recovery-audit-ledger, "
             "--recovery-audit-escalate-after-cycles and --loop")
    parser.add_argument(
        "--recovery-audit-escalation-hook-timeout-seconds",
        type=float,
        help="escalation hook timeout seconds (default %g, "
             "range (0, %g]); requires "
             "--recovery-audit-escalation-hook-json"
             % (fingerprint_mod.DEFAULT_HOOK_TIMEOUT_S,
                fingerprint_mod.MAX_HOOK_TIMEOUT_S))
    parser.add_argument(
        "--recovery-audit-escalation-hook-max-attempts", type=int,
        help="bounded retry for the escalation hook (M70): "
             "maximum attempts per findings fingerprint episode "
             "(integer >= 1); a failed/timed-out/spawn-error "
             "attempt is retried on a later escalated cycle "
             "until it succeeds or attempts are exhausted "
             "(recorded as status exhausted); requires "
             "--recovery-audit-escalation-hook-json; unset: "
             "M69 one-shot behaviour, failure is not retried")
    parser.add_argument(
        "--recovery-audit-escalation-hook-retry-after-cycles",
        type=int,
        help="escalation hook retry cooldown in escalated cycles "
             "(M70, integer >= 1, default 1 = next escalated "
             "cycle); requires "
             "--recovery-audit-escalation-hook-max-attempts")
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

    if args.history_max_entries is not None:
        try:
            validate_history_max_entries(args.history_max_entries)
            if args.history_summary or not args.loop:
                raise ValueError(
                    "--history-max-entries requires --loop: "
                    "retention bounds the supervised ledger a "
                    "single cycle or read-only summary never "
                    "writes")
        except ValueError as error:
            print("guardian_cycle: %s" % error, file=sys.stderr)
            return 2

    if args.history_summary:
        history_path = args.history_file or os.path.join(
            args.state_dir, HISTORY_NAME)
        try:
            summary = _history_summary(history_path)
        except (OSError, ValueError) as error:
            print("guardian_cycle: %s" % error, file=sys.stderr)
            return 2
        print(json.dumps(summary, sort_keys=True, allow_nan=False))
        return 0

    try:
        interval, count = validate_loop(args.once, args.interval,
                                        args.max_cycles,
                                        loop=args.loop)
        subjects = validate_subjects(args.subject)
        # Fingerprint config errors (passthrough without registry,
        # illegal hook/cooldown/retention/timeouts) exit 2 before
        # any cycle runs (M59); registry corruption and lock
        # timeout stay runtime stage failures.
        fingerprint_hook_argv = None
        if args.fingerprint_hook_json is not None:
            fingerprint_hook_argv = fingerprint_mod.validate_hook_argv(
                json.loads(args.fingerprint_hook_json))
            if fingerprint_hook_argv is None:
                raise ValueError(
                    "--fingerprint-hook-json must be a JSON argv "
                    "list, not null")
        validate_fingerprint_config(
            registry=args.fingerprint_registry,
            hook_argv=fingerprint_hook_argv,
            reopen_cooldown_seconds=
            args.fingerprint_reopen_cooldown_seconds,
            resolved_retention_seconds=
            args.fingerprint_resolved_retention_seconds,
            lock_timeout_seconds=args.fingerprint_lock_timeout_seconds,
            diagnosis_timeout=args.fingerprint_diagnosis_timeout,
            hook_max_attempts=args.fingerprint_hook_max_attempts,
            hook_retry_after_cycles=
            args.fingerprint_hook_retry_after_cycles)
        validate_recovery_config(
            policy_path=args.recovery_policy,
            ledger_paths=args.recovery_ledger,
            prior_path=args.recovery_prior,
            work_items_path=args.recovery_work_items,
            plan_out_path=args.recovery_plan_out)
        escalation_hook_argv = None
        if args.recovery_audit_escalation_hook_json is not None:
            escalation_hook_argv = validate_escalation_hook_argv(
                json.loads(
                    args.recovery_audit_escalation_hook_json))
            if escalation_hook_argv is None:
                raise ValueError(
                    "--recovery-audit-escalation-hook-json must "
                    "be a JSON argv list, not null")
        validate_recovery_audit_config(
            ledger_path=args.recovery_audit_ledger,
            cooldown_s=args.recovery_audit_cooldown_s,
            lock_timeout_seconds=
            args.recovery_audit_lock_timeout_seconds,
            escalate_after_cycles=
            args.recovery_audit_escalate_after_cycles,
            escalation_hook_argv=escalation_hook_argv,
            escalation_hook_timeout_seconds=
            args.recovery_audit_escalation_hook_timeout_seconds,
            escalation_hook_max_attempts=
            args.recovery_audit_escalation_hook_max_attempts,
            escalation_hook_retry_after_cycles=
            args.recovery_audit_escalation_hook_retry_after_cycles)
        if escalation_hook_argv is not None and not args.loop:
            raise ValueError(
                "--recovery-audit-escalation-hook-json requires "
                "--loop: escalation is a cross-cycle signal a "
                "single cycle cannot produce")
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
            # Semantic validation at startup (M85): a malformed
            # policy is a config error (exit 2) before any cycle
            # runs, never a silently widened admission gate.
            admission_mod.merge_policy(policy)
        except (OSError, ValueError) as error:
            print("guardian_cycle: cannot load policy: %s" % error,
                  file=sys.stderr)
            return 2

    thresholds = {}
    if args.stale_after is not None:
        thresholds["stale_after_seconds"] = args.stale_after
    if args.warn_pct is not None:
        thresholds["resource_warn_pct"] = args.warn_pct
    if args.crit_pct is not None:
        thresholds["resource_crit_pct"] = args.crit_pct
    try:
        # Threshold validation at startup (M86): a malformed
        # threshold (0/negative/warn>=crit/NaN) is a config error
        # (exit 2) before any cycle runs, never silently defaulted.
        observe_mod.evaluate([], thresholds=thresholds)
    except ValueError as error:
        print("guardian_cycle: invalid thresholds: %s" % error,
              file=sys.stderr)
        return 2

    common = dict(
        sleep_fn=sleep_fn, now=args.now, now_fn=now_fn,
        subjects=subjects, policy=policy, drains_path=args.drains,
        host_id=args.host_id, disk_path=args.disk_path,
        cpu_window=args.cpu_window, thresholds=thresholds,
        sources=_sources_from_args(args),
        max_subjects=args.max_subjects,
        stage_timeout=args.stage_timeout,
        monotonic_fn=monotonic_fn, sample_fn=sample_fn,
        pid_alive_fn=pid_alive_fn,
        fingerprint_registry=args.fingerprint_registry,
        fingerprint_hook_argv=fingerprint_hook_argv,
        fingerprint_reopen_cooldown_seconds=
        args.fingerprint_reopen_cooldown_seconds,
        fingerprint_resolved_retention_seconds=
        args.fingerprint_resolved_retention_seconds,
        fingerprint_lock_timeout_seconds=
        args.fingerprint_lock_timeout_seconds,
        fingerprint_diagnosis_timeout=args.fingerprint_diagnosis_timeout,
        fingerprint_hook_max_attempts=
        args.fingerprint_hook_max_attempts,
        fingerprint_hook_retry_after_cycles=
        args.fingerprint_hook_retry_after_cycles,
        recovery_policy=args.recovery_policy,
        recovery_ledgers=args.recovery_ledger,
        recovery_prior=args.recovery_prior,
        recovery_work_items=args.recovery_work_items,
        recovery_plan_out=args.recovery_plan_out,
        recovery_audit_ledger=args.recovery_audit_ledger,
        recovery_audit_cooldown_s=args.recovery_audit_cooldown_s,
        recovery_audit_lock_timeout_seconds=
        args.recovery_audit_lock_timeout_seconds,
        recovery_audit_escalate_after_cycles=
        args.recovery_audit_escalate_after_cycles,
        recovery_audit_escalation_hook_argv=escalation_hook_argv,
        recovery_audit_escalation_hook_timeout_seconds=
        args.recovery_audit_escalation_hook_timeout_seconds,
        recovery_audit_escalation_hook_max_attempts=
        args.recovery_audit_escalation_hook_max_attempts,
        recovery_audit_escalation_hook_retry_after_cycles=
        args.recovery_audit_escalation_hook_retry_after_cycles)
    try:
        if args.loop:
            stop_flag = {"requested": False}

            def _request_stop(signum, frame):
                stop_flag["requested"] = True

            previous = {}
            for name in ("SIGINT", "SIGTERM"):
                signum = getattr(signal, name, None)
                if signum is None:
                    continue
                try:
                    previous[signum] = signal.signal(signum,
                                                      _request_stop)
                except (ValueError, OSError):
                    pass  # not main thread / unsupported: stop file
            try:
                result = run_supervised(
                    args.state_dir, interval=interval, max_cycles=count,
                    backoff_base=args.backoff_base,
                    backoff_max=args.backoff_max,
                    max_consecutive_failures=
                    args.max_consecutive_failures,
                    history_path=args.history_file,
                    history_max_entries=args.history_max_entries,
                    stop_path=args.stop_file,
                    stop_requested_fn=lambda: stop_flag["requested"],
                    **common)
            finally:
                for signum, handler in previous.items():
                    try:
                        signal.signal(signum, handler)
                    except (ValueError, OSError):
                        pass
            history_path = args.history_file or os.path.join(
                args.state_dir, HISTORY_NAME)
            result["history_summary"] = _history_summary(
                history_path)
            print(json.dumps(result, sort_keys=True))
            return 0 if result["status"] in ("ok", "stopped") else 1
        reports = run_cycles(args.state_dir, interval=interval,
                             max_cycles=count, **common)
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
