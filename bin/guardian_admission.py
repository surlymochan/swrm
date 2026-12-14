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
  subject is idempotent: counters and budget are not double-counted.

Stdlib only, opt-in, bounded input, no network, no LLM. No existing
subcommand signature, CLI name, bin path, ``OPENSWARM_*`` variable or
SKILL contract changes.
"""

import argparse
import json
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
}


def _num(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def merge_policy(policy=None):
    """Return a validated policy dict (defaults + bounded overrides)."""
    merged = dict(DEFAULT_POLICY)
    merged["pause_states"] = list(DEFAULT_POLICY["pause_states"])
    if isinstance(policy, dict):
        states = policy.get("pause_states")
        if isinstance(states, list):
            merged["pause_states"] = [s for s in states if s in SOFT_STATES]
        for key in ("bad_threshold", "good_threshold",
                    "budget_max_transitions"):
            value = _num(policy.get(key))
            if value is not None and 1 <= value <= 1000:
                merged[key] = int(value)
        for key in ("cooldown_seconds", "budget_window_seconds"):
            value = _num(policy.get(key))
            if value is not None and 0 <= value <= 86400 * 7:
                merged[key] = value
    return merged


def _subject_entry(snapshot, subject):
    """Find ``kind:id`` in a snapshot; return (entry, state)."""
    subjects = snapshot.get("subjects") if isinstance(snapshot, dict) else None
    if isinstance(subjects, list):
        for entry in subjects[:MAX_SUBJECTS]:
            if not isinstance(entry, dict):
                continue
            key = "%s:%s" % (entry.get("kind"), entry.get("id"))
            if key == subject:
                return entry, str(entry.get("state") or "unknown")
    drains = snapshot.get("drains") if isinstance(snapshot, dict) else None
    if isinstance(drains, list) and subject in drains:
        return None, "drained"
    return None, "unknown"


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
    # Idempotency: same snapshot re-decided returns the stored decision
    # without recounting hysteresis or budget.
    if (generated_at is not None
            and entry.get("last_snapshot_at") == generated_at
            and isinstance(entry.get("last_decision"), dict)):
        return entry["last_decision"], state

    snap_entry, snap_state = _subject_entry(snapshot, subject)
    reasons = []
    if snap_entry is None:
        reasons.append("subject not in snapshot; treated as %s" % snap_state)
    elif snap_entry.get("reasons"):
        reasons.extend(str(r)[:200] for r in snap_entry["reasons"][:5])

    hard = snap_state in HARD_PAUSE_STATES
    soft_bad = snap_state in pol["pause_states"]
    good = snap_state == "ok" or (snap_state in SOFT_STATES and not soft_bad)
    if snap_state in SOFT_STATES and not soft_bad:
        reasons.append("state %s allowed by policy (warning)" % snap_state)

    if hard or soft_bad:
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

    # Action budget: cap transitions per window. Entering a hard pause
    # always overrides; any other transition over budget is held.
    transitions = [t for t in (entry.get("transitions") or [])
                   if isinstance(t, (int, float))
                   and now - t < pol["budget_window_seconds"]]
    entry["transitions"] = transitions
    if desired != current:
        over_budget = len(transitions) >= pol["budget_max_transitions"]
        if over_budget and not (desired == "pause_new" and hard):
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
        "underlying_state": (snap_entry or {}).get("underlying_state"),
        "snapshot_generated_at": generated_at,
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
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".guardian-", suffix=".tmp")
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


def load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default


def decide_and_persist(snapshot_path, subject, state_path, policy=None,
                       now=None):
    snapshot = load_json(snapshot_path, default={})
    state = load_json(state_path)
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

    policy = load_json(args.policy) if args.policy else None
    decision = decide_and_persist(args.snapshot, args.subject, args.state,
                                  policy=policy, now=args.now)
    print(json.dumps(decision, sort_keys=True))
    return 0 if decision["decision"] == "allow" else 3


if __name__ == "__main__":
    sys.exit(main())
