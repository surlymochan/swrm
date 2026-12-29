#!/usr/bin/env python3
"""Guardian stage 2: bounded admission decisions from an M42 snapshot.

Stage 1 (``bin/guardian_observe.py``, #216/#316) normalizes health
signals into a durable snapshot with per-subject states
``ok/degraded/down/unknown/stale/drained``. This module consumes that
snapshot and decides, for a proposed *new* assignment to one named
subject, whether new work may be admitted.

Safety semantics (parent #215, epic #321):

- ``down`` and ``drained`` pause new assignments immediately. A manual
  drain is never cleared by a decision; only the explicit stage-1
  ``drain --clear`` command clears it.
- ``degraded`` pauses by default; ``unknown`` and ``stale`` pause by
  default too -- unknown or stale health is never treated as free
  capacity. A policy may explicitly allow-with-warning for the soft
  states, never for ``down``/``drained``.
- A subject missing from the snapshot is ``unknown`` and pauses.
- Anti-flapping: soft-state pauses need ``bad_threshold`` consecutive
  bad snapshots, release needs ``good_threshold`` consecutive good
  snapshots plus an elapsed cooldown, and pause/allow transitions are
  capped by a persisted action budget per window. Entering a pause for
  a hard state (``down``/``drained``) always overrides the budget;
  releasing never does.
- Decisions only gate *new* assignments. Nothing here kills,
  reschedules, or otherwise touches in-flight or uncertain work.
- Re-deciding the same snapshot (same ``generated_at``) for the same
  subject is idempotent while the snapshot is fresh: counters and
  budget are not double-counted.
- Snapshot freshness (M52, #366/#367): evidence expires. A snapshot
  older than ``max_snapshot_age_seconds`` (default 300, matching
  observe's ``stale_after_seconds``), with a missing/unparseable
  ``generated_at``, or stamped further into the future than
  ``max_clock_skew_seconds`` (default 60) never allows new work: the
  effective state degrades to ``stale`` (original ``snapshot_state``
  and ``underlying_state`` preserved for audit) and the decision is
  ``pause_new`` immediately, regardless of soft-state policy or the
  transition budget. Crossing the age limit re-decides instead of
  replaying a cached allow; repeating the same expired snapshot is
  bounded (one transition, no counter growth). A fresh snapshot
  recovers through the usual ``good_threshold`` + cooldown. The gate
  is disabled only explicitly, with ``max_snapshot_age_seconds`` set
  to ``0`` or ``null`` in policy; disabling never bypasses the hard
  ``down``/``drained`` pause or a manual drain.

- Admission-state durability (M82, #517/#518): the persisted state
  carries hysteresis, cooldown and budget, so a present-but-corrupt
  state file (torn write, wrong schema, non-object) fails closed
  with :class:`AdmissionStateError` and is never overwritten or
  silently reset to a fresh allow; only a *missing* state file
  bootstraps. State writes fsync the temp file and its directory,
  so a power loss cannot tear the state the gate depends on.

- Snapshot semantic integrity (M84, #527/#528): the snapshot is
  decided from, so its semantics are validated, not trusted. A
  matching subject entry whose state is missing or not exactly one
  of the six observe states, duplicate entries for the decided
  subject, a present-but-malformed ``drains`` field, or a
  ``subjects`` field that is not a list fails closed: ``pause_new``
  immediately, with no hysteresis wait, no policy allow-with-warning
  and no budget hold. The snapshot ``drains`` list is authoritative:
  a listed subject pauses as ``drained`` even if its entry still
  says ``ok``. A genuinely absent subject keeps the unknown +
  hysteresis semantics above, and an absent ``drains`` field keeps
  the legacy no-drains reading.

- Policy semantic integrity (M85, #532/#533): the policy tunes how
  strict the gate is, so a malformed policy must never silently
  widen it. ``merge_policy`` fails loud with
  :class:`AdmissionPolicyError` on a non-object policy, unknown keys
  (typos), a ``pause_states`` that is not a list of soft states
  (capitalised/trailing-space/hard-state entries included), and
  threshold/cooldown/budget/skew values of the wrong type or out of
  bounds -- the same fail-loud rule the recovery planner policy
  already follows. An explicit empty ``pause_states`` stays the
  legitimate allow-with-warning opt-out, and the M52
  ``max_snapshot_age_seconds`` illegal-keeps-default rule is
  unchanged. The CLI exits 2 with the state file untouched;
  ``guardian_cycle --policy`` is validated before any cycle runs.

Stdlib only, opt-in, bounded input, no network, no LLM. No existing
subcommand signature, CLI name, bin path, ``OPENSWARM_*`` variable or
SKILL contract changes.
"""

import argparse
import json
import math
import os
import sys
import tempfile
from datetime import datetime, timezone

SCHEMA_STATE = "guardian-admission-state/1"
SCHEMA_DECISION = "guardian-admission/1"
MAX_SUBJECTS = 1000
MAX_SUBJECT_LEN = 200

HARD_PAUSE_STATES = ("down", "drained")
SOFT_STATES = ("degraded", "unknown", "stale")
# Every state guardian_observe can persist (M84). Anything else in a
# snapshot entry is semantic corruption, never a state to hold allow on.
KNOWN_STATES = ("ok",) + HARD_PAUSE_STATES + SOFT_STATES

DEFAULT_POLICY = {
    # Soft states that pause new assignments. Hard states always pause
    # and cannot be removed by policy.
    "pause_states": ["degraded", "unknown", "stale"],
    # Consecutive bad snapshots before a soft-state pause takes effect.
    "bad_threshold": 2,
    # Consecutive good snapshots before a pause is released.
    "good_threshold": 2,
    # Minimum seconds a pause is held once entered.
    "cooldown_seconds": 300,
    # Max pause/allow transitions per subject per budget window.
    "budget_max_transitions": 6,
    "budget_window_seconds": 3600,
    # Max snapshot age before evidence is stale (M52). Default matches
    # guardian_observe's stale_after_seconds. 0 or null disables the
    # freshness gate explicitly; hard states still pause.
    "max_snapshot_age_seconds": 300,
    # Tolerated future clock skew for generated_at (M52).
    "max_clock_skew_seconds": 60,
}

MAX_SNAPSHOT_AGE_BOUND = 86400 * 7
MAX_CLOCK_SKEW_BOUND = 3600


def _num(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


class AdmissionPolicyError(ValueError):
    """Admission policy is present but semantically malformed (M85).

    Raised instead of silently filtering/defaulting values in a way
    that widens admission vs operator intent (a capitalised
    ``pause_states`` entry dropped to an allow, a string
    ``bad_threshold`` ignored back to the default, a typo'd key
    skipped). No decision is held or persisted on a malformed
    policy; the operator fixes the policy and retries.
    """


def merge_policy(policy=None):
    """Return a validated policy dict (defaults + bounded overrides).

    ``None`` means defaults. Anything else must be a JSON object
    whose keys are all known and whose values are well-formed
    (M85); malformed input raises :class:`AdmissionPolicyError`
    rather than silently widening the gate. The one retained
    leniency is M52's: an illegal ``max_snapshot_age_seconds``
    keeps the default, since that can only narrow the freshness
    gate, never widen it.
    """
    merged = dict(DEFAULT_POLICY)
    merged["pause_states"] = list(DEFAULT_POLICY["pause_states"])
    if policy is None:
        return merged
    if not isinstance(policy, dict):
        raise AdmissionPolicyError(
            "admission policy must be a JSON object, got %s; "
            "refusing to fall back to defaults"
            % type(policy).__name__)
    unknown = sorted(set(policy) - set(DEFAULT_POLICY))
    if unknown:
        raise AdmissionPolicyError(
            "admission policy has unknown key(s) %s (known: %s); "
            "refusing to guess intent"
            % (", ".join(unknown), ", ".join(sorted(DEFAULT_POLICY))))
    if "pause_states" in policy:
        states = policy["pause_states"]
        if not isinstance(states, list) or any(
                s not in SOFT_STATES for s in states):
            raise AdmissionPolicyError(
                "admission policy pause_states must be a list drawn "
                "from %s (empty = explicit allow-with-warning), "
                "got %r" % ("/".join(SOFT_STATES), states))
        merged["pause_states"] = list(dict.fromkeys(states))
    for key in ("bad_threshold", "good_threshold",
                "budget_max_transitions"):
        if key in policy:
            value = policy[key]
            if isinstance(value, bool) \
                    or not isinstance(value, int) \
                    or not 1 <= value <= 1000:
                raise AdmissionPolicyError(
                    "admission policy %s must be an int in 1..1000, "
                    "got %r" % (key, value))
            merged[key] = value
    for key in ("cooldown_seconds", "budget_window_seconds"):
        if key in policy:
            value = _num(policy[key])
            if value is None or not math.isfinite(value) \
                    or not 0 <= value <= 86400 * 7:
                raise AdmissionPolicyError(
                    "admission policy %s must be a finite number in "
                    "0..%d, got %r" % (key, 86400 * 7, policy[key]))
            merged[key] = value
    if "max_snapshot_age_seconds" in policy:
        raw = policy.get("max_snapshot_age_seconds")
        value = _num(raw)
        if raw is None or value == 0:
            merged["max_snapshot_age_seconds"] = None  # disabled
        elif value is not None and value > 0 and math.isfinite(value):
            merged["max_snapshot_age_seconds"] = min(
                max(value, 1), MAX_SNAPSHOT_AGE_BOUND)
        # Illegal (negative/non-numeric/bool/non-finite) keeps the
        # default: a typo must never widen or disable the gate.
    if "max_clock_skew_seconds" in policy:
        value = _num(policy["max_clock_skew_seconds"])
        if value is None or not math.isfinite(value):
            raise AdmissionPolicyError(
                "admission policy max_clock_skew_seconds must be a "
                "finite number, got %r"
                % (policy["max_clock_skew_seconds"],))
        merged["max_clock_skew_seconds"] = min(
            max(value, 0), MAX_CLOCK_SKEW_BOUND)
    return merged


def _parse_generated_at(value):
    """Epoch seconds from a snapshot stamp, or None if unparseable."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    if isinstance(value, str):
        try:
            parsed = float(value.strip())
        except ValueError:
            return None
        return parsed if math.isfinite(parsed) else None
    return None


def _freshness(snapshot, pol, now):
    """(status, age_seconds) for a snapshot under the freshness gate.

    status is one of fresh/stale/missing/invalid/future/disabled.
    Age is None when generated_at is missing or unparseable.
    """
    raw = snapshot.get("generated_at") if isinstance(snapshot, dict) else None
    parsed = _parse_generated_at(raw)
    age = None if parsed is None else now - parsed
    if pol["max_snapshot_age_seconds"] is None:
        return "disabled", age
    if raw is None:
        return "missing", None
    if parsed is None:
        return "invalid", None
    if age < -pol["max_clock_skew_seconds"]:
        return "future", age
    if age > pol["max_snapshot_age_seconds"]:
        return "stale", age
    return "fresh", age


def _subject_entry(snapshot, subject):
    """Find ``kind:id`` in a snapshot; return (entry, state, problem).

    ``problem`` is None for a semantically valid reading. Otherwise it
    names the corruption (M84) and the caller fails closed with an
    immediate pause: a state outside the six observe states, duplicate
    entries for the subject, malformed ``subjects``/``drains`` shapes,
    or a matching entry with non-string kind/id must never hold an
    ``allow`` the way an unrecognised state string once did (neither
    hard, soft-bad nor good, so the current decision stood). The
    snapshot ``drains`` list is authoritative over the entry state: a
    listed subject is ``drained`` even if its entry still says ``ok``.
    """
    if not isinstance(snapshot, dict):
        return None, "unknown", "snapshot is not a JSON object"
    drains = snapshot.get("drains")
    drained = False
    if drains is not None:
        if not isinstance(drains, list) or any(
                not isinstance(item, str) for item in drains):
            return None, "unknown", (
                "snapshot drains field is malformed (not a list of "
                "kind:id strings); refusing to guess drain state")
        drained = subject in drains
    subjects = snapshot.get("subjects")
    if not isinstance(subjects, list):
        if drained:
            return None, "drained", None
        return None, "unknown", (
            "snapshot subjects field is not a list; not a "
            "guardian-observe snapshot")
    matches = []
    for entry in subjects[:MAX_SUBJECTS]:
        if not isinstance(entry, dict):
            continue
        kind, subject_id = entry.get("kind"), entry.get("id")
        if isinstance(kind, str) and isinstance(subject_id, str):
            if "%s:%s" % (kind, subject_id) == subject:
                matches.append(entry)
        elif "%s:%s" % (kind, subject_id) == subject:
            return None, "unknown", (
                "snapshot entry for %s has non-string kind/id (%r/%r); "
                "refusing to trust it" % (subject, kind, subject_id))
    if len(matches) > 1:
        return None, "unknown", (
            "snapshot carries %d duplicate entries for %s; refusing "
            "to pick one" % (len(matches), subject))
    if not matches:
        return None, ("drained" if drained else "unknown"), None
    entry = matches[0]
    state = entry.get("state")
    if state not in KNOWN_STATES:
        return entry, "unknown", (
            "snapshot entry for %s has malformed state %r (expected "
            "one of %s); treating as unknown and failing closed"
            % (subject, state, "/".join(KNOWN_STATES)))
    if drained and state not in HARD_PAUSE_STATES:
        # Drain recorded after the entry was computed: the drains
        # list wins over ok/soft states. A hard entry state (down)
        # keeps its own label; both pause immediately either way.
        return entry, "drained", None
    return entry, state, None


def _fresh_entry():
    return {
        "decision": "allow",
        "consecutive_bad": 0,
        "consecutive_good": 0,
        "cooldown_until": None,
        "transitions": [],
        "last_snapshot_at": None,
        "last_decision": None,
    }


def decide(snapshot, subject, state=None, policy=None, now=None):
    """Decide admission for one subject. Returns (decision, new_state).

    ``state`` is the persisted admission state dict (or None);
    ``new_state`` is the updated dict to persist. Pure apart from the
    returned state: no I/O.
    """
    if now is None:
        now = datetime.now(timezone.utc).timestamp()
    subject = str(subject or "")[:MAX_SUBJECT_LEN]
    pol = merge_policy(policy)
    if not isinstance(state, dict) or state.get("schema") != SCHEMA_STATE:
        state = {"schema": SCHEMA_STATE, "subjects": {}}
    subjects = state.get("subjects")
    if not isinstance(subjects, dict):
        subjects = {}
        state["subjects"] = subjects
    entry = subjects.get(subject)
    if not isinstance(entry, dict):
        entry = _fresh_entry()
        if len(subjects) < MAX_SUBJECTS:
            subjects[subject] = entry

    generated_at = snapshot.get("generated_at") if isinstance(snapshot, dict) else None
    freshness, snapshot_age = _freshness(snapshot, pol, now)
    fresh_enough = freshness in ("fresh", "disabled")
    snap_entry, snap_state, snap_problem = _subject_entry(snapshot, subject)
    # Idempotency: same snapshot re-decided returns the stored decision
    # without recounting hysteresis or budget -- but only while the
    # snapshot is still fresh (or the gate is disabled), or when the
    # stored decision already paused for this same expired snapshot
    # under the same limits (bounded repeat, no transition storm).
    # Crossing the age limit after a cached allow must re-decide.
    last = entry.get("last_decision")
    if entry.get("last_snapshot_at") == generated_at \
            and isinstance(last, dict):
        if (fresh_enough and generated_at is not None
                and snap_problem is None
                and last.get("snapshot_freshness") in ("fresh", "disabled")
                and last.get("snapshot_state") == snap_state):
            # Same stamp but a changed subject state (coarse clocks
            # can stamp distinct snapshots identically) re-decides:
            # a cached allow must never mask a new down/drained.
            return last, state
        if (not fresh_enough
                and last.get("decision") == "pause_new"
                and last.get("snapshot_freshness") == freshness
                and last.get("snapshot_state") == snap_state
                and last.get("max_snapshot_age_seconds")
                == pol["max_snapshot_age_seconds"]):
            return last, state

    reasons = []
    if snap_problem is not None:
        reasons.append("snapshot_corrupt: %s" % snap_problem)
    if snap_entry is None:
        if snap_problem is None:
            reasons.append(
                "subject not in snapshot; treated as %s" % snap_state)
    elif isinstance(snap_entry.get("reasons"), list):
        reasons.extend(str(r)[:200] for r in snap_entry["reasons"][:5])

    hard = snap_state in HARD_PAUSE_STATES
    # Semantically corrupt snapshot evidence fails closed the same
    # way (M84): immediate pause, whatever the soft-state policy or
    # hysteresis counters say. snapshot_state already reads unknown.
    corrupt_pause = snap_problem is not None
    # Expired/unverifiable evidence fails closed: effective state is
    # stale and pauses immediately, whatever the soft-state policy
    # says. Hard states keep their own effective state.
    freshness_pause = not fresh_enough
    effective_state = snap_state if hard or fresh_enough else "stale"
    if freshness_pause:
        if freshness == "stale":
            reasons.append(
                "snapshot_stale: age %.0fs exceeds max_snapshot_age_seconds "
                "%.0f; effective state stale (snapshot_state %s preserved)"
                % (snapshot_age, pol["max_snapshot_age_seconds"], snap_state))
        elif freshness == "future":
            reasons.append(
                "snapshot_future: generated_at %.0fs ahead exceeds clock "
                "skew tolerance %.0fs; effective state stale "
                "(snapshot_state %s preserved)"
                % (-snapshot_age, pol["max_clock_skew_seconds"], snap_state))
        else:
            reasons.append(
                "snapshot_%s: generated_at %s; effective state stale "
                "(snapshot_state %s preserved)"
                % (freshness,
                   "missing" if freshness == "missing" else "unparseable",
                   snap_state))
    soft_bad = effective_state in pol["pause_states"] \
        and not freshness_pause and not corrupt_pause
    good = fresh_enough and not corrupt_pause and (
        snap_state == "ok" or (snap_state in SOFT_STATES and not soft_bad))
    if fresh_enough and not corrupt_pause \
            and snap_state in SOFT_STATES and not soft_bad:
        reasons.append("state %s allowed by policy (warning)" % snap_state)

    if hard or soft_bad or freshness_pause or corrupt_pause:
        entry["consecutive_bad"] = int(entry.get("consecutive_bad") or 0) + 1
        entry["consecutive_good"] = 0
    elif good:
        entry["consecutive_good"] = int(entry.get("consecutive_good") or 0) + 1
        entry["consecutive_bad"] = 0

    current = entry.get("decision") or "allow"
    desired = current
    if hard:
        desired = "pause_new"
        reasons.append("state %s pauses new assignments immediately" % snap_state)
    elif corrupt_pause:
        desired = "pause_new"
        reasons.append("corrupt snapshot evidence pauses new assignments "
                       "immediately (fail-closed)")
    elif freshness_pause:
        desired = "pause_new"
        reasons.append("expired snapshot evidence pauses new assignments "
                       "immediately (fail-closed)")
    elif soft_bad and entry["consecutive_bad"] >= pol["bad_threshold"]:
        desired = "pause_new"
        reasons.append("state %s for %d consecutive snapshots (threshold %d)"
                       % (snap_state, entry["consecutive_bad"],
                          pol["bad_threshold"]))
    elif soft_bad:
        reasons.append("state %s below pause threshold (%d/%d); holding %s"
                       % (snap_state, entry["consecutive_bad"],
                          pol["bad_threshold"], current))
    elif good and current == "pause_new":
        cooldown_until = entry.get("cooldown_until")
        if entry["consecutive_good"] < pol["good_threshold"]:
            reasons.append("recovering: %d/%d good snapshots; still paused"
                           % (entry["consecutive_good"], pol["good_threshold"]))
        elif cooldown_until is not None and now < cooldown_until:
            reasons.append("cooldown until %.0f; still paused" % cooldown_until)
        else:
            desired = "allow"
            reasons.append("recovered: %d good snapshots, cooldown elapsed"
                           % entry["consecutive_good"])

    # Action budget: cap transitions per window. Entering a hard or
    # freshness (fail-closed) pause always overrides; any other
    # transition over budget is held.
    transitions = [t for t in (entry.get("transitions") or [])
                   if isinstance(t, (int, float))
                   and now - t < pol["budget_window_seconds"]]
    entry["transitions"] = transitions
    if desired != current:
        over_budget = len(transitions) >= pol["budget_max_transitions"]
        if over_budget and not (desired == "pause_new"
                                and (hard or freshness_pause
                                     or corrupt_pause)):
            reasons.append("action budget exhausted (%d transitions/%ds); "
                           "holding %s" % (len(transitions),
                                           pol["budget_window_seconds"],
                                           current))
            desired = current
        else:
            transitions.append(now)
            if desired == "pause_new":
                entry["cooldown_until"] = now + pol["cooldown_seconds"]
            else:
                entry["cooldown_until"] = None
    entry["decision"] = desired

    decision = {
        "schema": SCHEMA_DECISION,
        "subject": subject,
        "decision": desired,
        "snapshot_state": snap_state,
        "effective_state": effective_state,
        "underlying_state": (snap_entry or {}).get("underlying_state"),
        "snapshot_generated_at": generated_at,
        "snapshot_freshness": freshness,
        "snapshot_age_seconds": snapshot_age,
        "max_snapshot_age_seconds": pol["max_snapshot_age_seconds"],
        "decided_at": now,
        "consecutive_bad": entry["consecutive_bad"],
        "consecutive_good": entry["consecutive_good"],
        "cooldown_until": entry.get("cooldown_until"),
        "transitions_in_window": len(transitions),
        "reasons": reasons,
    }
    entry["last_snapshot_at"] = generated_at
    entry["last_decision"] = decision
    return decision, state


def _atomic_write_json(path, payload):
    """Temp file + file fsync + os.replace + directory fsync (M82).

    Without the fsyncs a power loss can leave a torn or missing
    state file behind a rename that looked atomic.
    """
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".guardian-", suffix=".tmp")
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


def load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default


class AdmissionStateError(ValueError):
    """Persisted admission state exists but cannot be trusted (M82).

    Raised instead of silently resetting hysteresis/cooldown/budget
    to a fresh allow; the corrupt file is left byte-identical for
    operator inspection. Only explicit removal/repair recovers.
    """


class AdmissionInputError(ValueError):
    """Snapshot/policy input exists-or-not but cannot be read (M82)."""


def load_admission_state(path):
    """Strict state load: missing -> None (bootstrap), corrupt -> raise.

    A torn, unparsable, non-object, wrong-schema or
    subjects-not-an-object state must not silently reset pauses
    (same rule guardian_cycle states for its cycle path).
    """
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as error:
        raise AdmissionStateError(
            "guardian admission state %r is corrupt or unreadable: %s; "
            "refusing to reset hysteresis/cooldown/budget -- inspect, "
            "repair or explicitly remove the file to recover"
            % (path, error)) from error
    if not isinstance(data, dict):
        raise AdmissionStateError(
            "guardian admission state %r is not a JSON object; refusing "
            "to reset hysteresis/cooldown/budget" % (path,))
    if data.get("schema") != SCHEMA_STATE:
        raise AdmissionStateError(
            "guardian admission state %r has schema %r, expected %r; "
            "refusing to reset hysteresis/cooldown/budget"
            % (path, data.get("schema"), SCHEMA_STATE))
    if not isinstance(data.get("subjects"), dict):
        raise AdmissionStateError(
            "guardian admission state %r has no subjects object; "
            "refusing to reset hysteresis/cooldown/budget" % (path,))
    return data


def _load_input_json(path, what):
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as error:
        raise AdmissionInputError(
            "guardian %s %r cannot be read: %s" % (what, path, error)
        ) from error
    if not isinstance(data, dict):
        raise AdmissionInputError(
            "guardian %s %r must contain a JSON object" % (what, path))
    return data


def decide_and_persist(snapshot_path, subject, state_path, policy=None,
                       now=None):
    """Decide and persist; corrupt state raises before any write."""
    snapshot = _load_input_json(snapshot_path, "snapshot")
    state = load_admission_state(state_path)
    decision, new_state = decide(snapshot, subject, state=state,
                                 policy=policy, now=now)
    _atomic_write_json(state_path, new_state)
    return decision


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Guardian stage 2 bounded admission decisions")
    sub = parser.add_subparsers(dest="command", required=True)
    dec = sub.add_parser("decide", help="decide admission for one subject")
    dec.add_argument("--snapshot", required=True,
                     help="M42 guardian-observe snapshot JSON")
    dec.add_argument("--subject", required=True, help="kind:id subject key")
    dec.add_argument("--state", required=True,
                     help="persisted admission state JSON (created if absent)")
    dec.add_argument("--policy", help="optional policy JSON file")
    dec.add_argument("--now", type=float,
                     help="epoch seconds override (testing/replay)")
    args = parser.parse_args(argv)

    try:
        policy = _load_input_json(args.policy, "policy") \
            if args.policy else None
        decision = decide_and_persist(args.snapshot, args.subject,
                                      args.state, policy=policy,
                                      now=args.now)
    except (AdmissionStateError, AdmissionInputError,
            AdmissionPolicyError) as error:
        # Fail closed and loud: exit 2 (distinct from allow=0 and
        # pause_new=3); the corrupt state file is left untouched.
        print("guardian-admission: %s" % error, file=sys.stderr)
        return 2
    print(json.dumps(decision, sort_keys=True))
    return 0 if decision["decision"] == "allow" else 3


if __name__ == "__main__":
    sys.exit(main())
