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

Stdlib only, no network, no LLM. No existing subcommand signature,
CLI name, bin path, ``OPENSWARM_*`` variable or SKILL contract
changes; this is a new standalone entry, like the planner.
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
import os
import re
import math
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import guardian_recovery as planner  # noqa: E402

SCHEMA = "guardian-recovery-exec/1"
LEDGER_SCHEMA = "guardian-recovery-ledger/1"
MAX_PLAN_ACTIONS = 1000
MAX_TIMEOUT_S = 3600
DEFAULT_TIMEOUT_S = 60
TAIL_CHARS = 500
MAX_FUTURE_SKEW_S = 60
DEFAULT_LOCK_TIMEOUT_S = 30.0
MAX_LOCK_TIMEOUT_S = 3600.0
LOCK_POLL_INTERVAL_S = 0.05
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


def _ledger_state(ledger_path):
    """(action fingerprint -> latest executed_at, consumed plan fps).

    A corrupt line (non-JSON or non-object) raises ``ValueError``:
    if the ledger cannot be read back whole, "not consumed" cannot
    be proven, so execution fails closed (M63). Legacy rows without
    ``plan_fingerprint`` simply contribute no consumption marker.
    Every row carrying a fingerprint and ``executed_at`` counts
    toward cooldown, including M65 ``action_started`` rows: an
    action whose executor crashed mid-hook is still cooling down.
    """
    latest = {}
    consumed = set()
    if not ledger_path or not os.path.exists(ledger_path):
        return latest, consumed
    with open(ledger_path, encoding="utf-8") as handle:
        for lineno, line in enumerate(handle, 1):
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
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
            if entry.get("result") == "plan_consumed" \
                    and entry.get("plan_fingerprint"):
                consumed.add(entry["plan_fingerprint"])
            fingerprint = entry.get("fingerprint")
            ts = entry.get("executed_at")
            if fingerprint and isinstance(ts, (int, float)) \
                    and not isinstance(ts, bool):
                if fingerprint not in latest or ts > latest[fingerprint]:
                    latest[fingerprint] = float(ts)
    return latest, consumed


def _append_ledger_rows(ledger_path, rows):
    parent = os.path.dirname(os.path.abspath(ledger_path))
    os.makedirs(parent, exist_ok=True)
    with open(ledger_path, "a", encoding="utf-8") as handle:
        for record in rows:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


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


def execute_plan(plan, policy=None, ledger_path=None, dry_run=False,
                 now=None, lock_timeout_seconds=None):
    """Execute a bounded recovery plan. Returns a result dict.

    ``policy=None`` executes nothing. Malformed plan/policy raises
    ``ValueError`` (fail loud). Execution requires ``ledger_path``
    unless ``dry_run``; dry-run writes no ledger rows (it may
    create the ``<ledger>.lock`` sidecar, M64).
    ``lock_timeout_seconds`` bounds the ledger-lock wait (default
    DEFAULT_LOCK_TIMEOUT_S); illegal values raise ``ValueError``
    and a lock timeout raises ``LedgerLockTimeout`` with nothing
    executed.
    """
    lock_timeout = validate_lock_timeout(lock_timeout_seconds)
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
    hooks = _validate_hooks(policy)
    if not dry_run and not ledger_path:
        raise ValueError(
            "execution requires a recovery ledger path (--ledger); "
            "use --dry-run to validate without executing")
    def decide():
        """Read ledger state and decide every action (no hooks).

        Runs under the ledger lock when a ledger path is in play
        (M64), so the consumed/cooldown snapshot and the caller's
        write-ahead consumption marker are one critical section.
        Returns (results, queue): results holds every action's
        record in plan order; queue holds (record, hook, argv) for
        actions that will really run (empty on dry-run).
        """
        prior, consumed = _ledger_state(ledger_path)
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

    if ledger_path:
        # Critical section 1 (M64): snapshot + decision + write-ahead
        # consumption marker under the sidecar lock; released before
        # any hook runs so a concurrent executor is refused at once.
        with ledger_lock(ledger_path, lock_timeout):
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
                _append_ledger_rows(ledger_path, [{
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
            proc = subprocess.run(
                argv, shell=False, timeout=hook["timeout_s"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True)
            record["exit_code"] = proc.returncode
            record["stdout_tail"] = _tail(proc.stdout)
            record["stderr_tail"] = _tail(proc.stderr)
            if proc.returncode == 0:
                record["result"] = "executed"
                record["reason"] = "hook exited 0"
            else:
                record["result"] = "failed"
                record["reason"] = "hook exited %d; recorded, not " \
                                   "retried" % proc.returncode
        except subprocess.TimeoutExpired as error:
            record["result"] = "timeout"
            record["reason"] = "hook exceeded timeout_s %.3g; " \
                               "recorded, not retried" % hook["timeout_s"]
            record["stdout_tail"] = _tail(
                error.stdout.decode("utf-8", "replace")
                if isinstance(error.stdout, bytes) else error.stdout)
            record["stderr_tail"] = _tail(
                error.stderr.decode("utf-8", "replace")
                if isinstance(error.stderr, bytes) else error.stderr)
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
                _append_ledger_rows(ledger_path, [record])
        except (LedgerLockTimeout, OSError) as error:
            raise LedgerLockTimeout(
                "%s; hooks already ran and plan consumption is "
                "recorded, but the result rows were not appended "
                "for %s %s; later hooks did not run"
                % (error, record["action"], record["subject"])) \
                from error

    counts = {"planned": len(actions),
              "executed": sum(1 for r in results
                              if r["result"] == "executed"),
              "failed": sum(1 for r in results
                            if r["result"] in ("failed", "timeout")),
              "rejected": sum(1 for r in results
                              if r["result"] == "rejected"),
              "would_execute": sum(1 for r in results
                                   if r["result"] == "would_execute")}
    return {"schema": SCHEMA, "generated_at": now, "dry_run": dry_run,
            "plan_fingerprint": pfp,
            "policy": bounds, "ledger": None if dry_run else ledger_path,
            "results": results, "counts": counts}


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
            lock_timeout_seconds=args.lock_timeout_seconds)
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
