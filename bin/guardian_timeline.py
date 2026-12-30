#!/usr/bin/env python3
"""Guardian stage 6: recovery timeline + notification dedup (M47, #341).

Stages 1-5 (M42-M46, parent #215) observe health, decide admission and
gate every dispatch entry point (run, batch/graph, fleet, intake, MCP).
Each gate writes a durable guardian record, but nothing answered the
operator questions: when did a subject pause, how long was it paused,
how many dispatches were blocked or bypassed meanwhile, and did it
recover? Repeated identical decisions also each look like a fresh
alert -- the notification storm #215 acceptance forbids.

This module is a read-only aggregator over those existing records:

- Inputs are ledger JSONL files (run ledger and/or intake ledger,
  repeatable) plus the optional persisted admission state JSON.
- A guardian event is any ledger entry carrying a ``guardian_gate``
  record. The entry point is attributed from the entry shape:
  ``batch_guardian_gate`` flag -> batch, ``fleet_guardian_gate`` flag
  -> fleet, intake kinds -> intake, anything else -> run (MCP dispatch
  records land in the run ledger, so they count as run).
- Per subject it reports the current decision (persisted state wins
  when present), pause episodes (start/end/duration; an episode still
  open at the last event is marked open, never silently closed),
  blocked/allowed/bypassed/error counts split by entry point, and
  deduped notifications: consecutive identical
  (decision, snapshot_state, snapshot_freshness,
  max_snapshot_age_seconds) events collapse into one notification
  with a repeat count and first/last timestamps, so an
  expired-evidence pause never folds into a fresh down pause.
- Snapshot freshness (M52, #370) is carried through explicitly:
  notifications, pause episodes and the per-subject latest fields
  expose snapshot_freshness / snapshot_age_seconds /
  max_snapshot_age_seconds. Legacy ledger records written before
  the freshness gate lack the fields and surface as null, never
  as a crash or an invented value.
- A bypass is recorded inside an episode but never ends it; only an
  ``allow`` decision closes an episode. An ``error`` decision (gate
  inputs unreadable) blocks dispatch but is not a health pause, so it
  neither opens nor closes an episode.

Safety: read-only -- nothing is written, no drain is cleared, no
in-flight work is touched. Bounded input (line and subject caps),
malformed lines are counted in the output rather than dropped or
fatal, and an unreadable input file fails loud. Stdlib only, no
network, no LLM. No existing subcommand signature, CLI name, bin path,
``OPENSWARM_*`` variable or SKILL contract changes.

Semantic integrity (M90, #557): a ledger entry carrying a
``guardian_gate`` record that is semantically corrupt (bad subject
shape, decision/state/freshness outside their enums, non-finite or
negative timestamps, partial freshness fields, non-bool flags) is
counted malformed (``corrupt_guardian_events``) and never coerced or
trusted -- previously such records were str()-coerced, truncated into
other subjects, masked by timestamp fallback, or emitted with NaN
timestamps as invalid JSON, and this timeline feeds the recovery
planner. The persisted admission state, window bounds and subject
filter fail loud instead of being silently ignored/trusted. Legacy
shapes are preserved: pre-M52 records without freshness fields surface
nulls, bypassed/error records without decided_at/snapshot_state still
count, and an absent decided_at falls back to the entry timestamp.
"""

import argparse
import hashlib
import json
import math
import os
import sys

SCHEMA = "guardian-timeline/1"
STATE_SCHEMA = "guardian-admission-state/1"
MAX_LINES = 200000
MAX_SUBJECTS = 1000
MAX_SUBJECT_LEN = 200
DECISIONS = ("allow", "pause_new", "bypassed", "error")
ENTRY_POINTS = ("run", "batch", "fleet", "intake")
# Every snapshot_state guardian_admission can persist (M84 KNOWN_STATES).
KNOWN_STATES = ("ok", "down", "drained", "degraded", "unknown", "stale")
# Every snapshot_freshness guardian_admission can persist (M52).
FRESHNESS = ("fresh", "stale", "missing", "invalid", "future", "disabled")
# Admission clock-skew policy bound: a fresh age below -3600 cannot be
# produced by the real gate.
MAX_CLOCK_SKEW_BOUND = 3600


class TimelineStateError(ValueError):
    """Persisted admission state / window / filter is malformed (M90)."""


def _num(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _valid_subject(value):
    """kind:id shape exactly as the gates persist it (M90)."""
    if not isinstance(value, str) or not value \
            or len(value) > MAX_SUBJECT_LEN or value != value.strip():
        return False
    if any(ch.isspace() or ord(ch) < 32 for ch in value):
        return False
    kind, sep, subject_id = value.partition(":")
    return bool(sep and kind and subject_id)


def _timestamp(value):
    """(ok, ts): a present timestamp must be finite and >= 0."""
    ts = _num(value)
    if ts is None or not math.isfinite(ts) or ts < 0:
        return False, None
    return True, ts


def _freshness_fields(record):
    """(freshness, age, max_age), or None if semantically corrupt.

    Records predating the M52 freshness gate carry none of the fields
    and surface nulls; partial or inconsistent fields are corruption
    (M90), never silently nulled.
    """
    freshness = record.get("snapshot_freshness")
    age_raw = record.get("snapshot_age_seconds")
    max_raw = record.get("max_snapshot_age_seconds")
    if freshness is None:
        if age_raw is not None or max_raw is not None:
            return None
        return None, None, None
    if freshness not in FRESHNESS:
        return None
    age = _num(age_raw) if age_raw is not None else None
    if age_raw is not None and (age is None or not math.isfinite(age)):
        return None
    max_age = max_raw
    if max_raw is not None and (
            isinstance(max_raw, bool)
            or not isinstance(max_raw, (int, float))
            or not math.isfinite(max_raw) or max_raw <= 0):
        return None
    if freshness == "disabled":
        if max_age is not None:
            return None
    elif max_age is None:
        return None
    if freshness in ("missing", "invalid"):
        if age is not None:
            return None
    elif freshness == "fresh":
        if age is None or age < -MAX_CLOCK_SKEW_BOUND or age > max_age:
            return None
    elif freshness == "stale":
        if age is None or age <= max_age:
            return None
    elif freshness == "future":
        if age is None or age >= 0:
            return None
    return freshness, age, max_age


def _entry_point(entry):
    """Entry point, or None if attribution fields are corrupt."""
    for flag in ("batch_guardian_gate", "fleet_guardian_gate"):
        value = entry.get(flag)
        if value is not None and not isinstance(value, bool):
            return None
    kind = entry.get("kind")
    if kind is not None and not isinstance(kind, str):
        return None
    if entry.get("batch_guardian_gate"):
        return "batch"
    if entry.get("fleet_guardian_gate"):
        return "fleet"
    if (kind or "").startswith("intake_guardian_gate"):
        return "intake"
    return "run"


def _event(entry):
    """Extract one guardian event: (kind, event).

    kind is "event", "non_guardian" (no guardian_gate record), or
    "corrupt" (guardian_gate present but semantically malformed, M90).
    """
    if not isinstance(entry, dict) or "guardian_gate" not in entry:
        return "non_guardian", None
    record = entry.get("guardian_gate")
    if not isinstance(record, dict):
        return "corrupt", None
    decision = record.get("decision")
    if decision not in DECISIONS:
        return "corrupt", None
    subject = record.get("subject")
    if not _valid_subject(subject):
        return "corrupt", None
    snapshot_state = record.get("snapshot_state")
    if decision in ("allow", "pause_new"):
        if snapshot_state not in KNOWN_STATES:
            return "corrupt", None
    elif snapshot_state is not None and snapshot_state not in KNOWN_STATES:
        return "corrupt", None
    dry_run = record.get("dry_run")
    if dry_run is not None and not isinstance(dry_run, bool):
        return "corrupt", None
    # A present decided_at must be valid; only an absent one falls
    # back to the entry timestamp (a corrupt stamp is never masked).
    ts = None
    for value in (record.get("decided_at"), entry.get("ts"),
                  entry.get("created_at")):
        if value is None:
            continue
        ok, ts = _timestamp(value)
        if not ok:
            return "corrupt", None
        break
    if decision in ("allow", "pause_new") and ts is None:
        return "corrupt", None
    fields = _freshness_fields(record)
    if fields is None:
        return "corrupt", None
    freshness, age, max_age = fields
    entry_point = _entry_point(entry)
    if entry_point is None:
        return "corrupt", None
    return "event", {
        "subject": subject,
        "decision": decision,
        "snapshot_state": snapshot_state,
        "snapshot_freshness": freshness,
        "snapshot_age_seconds": age,
        "max_snapshot_age_seconds": max_age,
        "entry_point": entry_point,
        "ts": ts,
        "dry_run": bool(dry_run),
    }


def read_ledger(path):
    """Read one JSONL ledger. Returns (events, stats).

    Raises OSError for an unreadable file (fail loud); malformed lines
    and non-guardian entries are counted, not fatal.
    """
    events = []
    stats = {"path": path, "lines": 0, "malformed": 0,
             "corrupt_guardian_events": 0,
             "non_guardian": 0, "guardian_events": 0, "truncated": False}
    with open(path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if stats["lines"] >= MAX_LINES:
                stats["truncated"] = True
                break
            stats["lines"] += 1
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                stats["malformed"] += 1
                continue
            kind, event = _event(entry)
            if kind == "non_guardian":
                stats["non_guardian"] += 1
                continue
            if kind == "corrupt":
                stats["malformed"] += 1
                stats["corrupt_guardian_events"] += 1
                continue
            stats["guardian_events"] += 1
            events.append(event)
    return events, stats


def _fingerprint(subject, decision, snapshot_state, freshness,
                 max_age, first_ts):
    raw = "%s|%s|%s|%s|%s|%s" % (subject, decision, snapshot_state,
                                  freshness, max_age, first_ts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _subject_timeline(subject, events, state_entry):
    """Build one subject's episodes, notifications and counts.

    ``events`` are this subject's events in timestamp order (events
    without a timestamp keep input order at the end and cannot open or
    close a timed episode boundary -- they still count).
    """
    counts = {point: {decision: 0 for decision in DECISIONS}
              for point in ENTRY_POINTS}
    for event in events:
        counts[event["entry_point"]][event["decision"]] += 1
    totals = {decision: sum(counts[point][decision]
                             for point in ENTRY_POINTS)
              for decision in DECISIONS}

    notifications = []
    for event in events:
        last = notifications[-1] if notifications else None
        if (last is not None
                and last["decision"] == event["decision"]
                and last["snapshot_state"] == event["snapshot_state"]
                and last["snapshot_freshness"]
                == event["snapshot_freshness"]
                and last["max_snapshot_age_seconds"]
                == event["max_snapshot_age_seconds"]):
            last["repeats"] += 1
            if event["ts"] is not None:
                last["last_ts"] = event["ts"]
            if event["snapshot_age_seconds"] is not None:
                # Age grows between repeats; surface the latest.
                last["snapshot_age_seconds"] = \
                    event["snapshot_age_seconds"]
            continue
        notifications.append({
            "decision": event["decision"],
            "snapshot_state": event["snapshot_state"],
            "snapshot_freshness": event["snapshot_freshness"],
            "snapshot_age_seconds": event["snapshot_age_seconds"],
            "max_snapshot_age_seconds":
                event["max_snapshot_age_seconds"],
            "first_ts": event["ts"],
            "last_ts": event["ts"],
            "repeats": 1,
            "fingerprint": _fingerprint(
                subject, event["decision"], event["snapshot_state"],
                event["snapshot_freshness"],
                event["max_snapshot_age_seconds"], event["ts"]),
        })

    episodes = []
    open_episode = None
    for event in events:
        if event["decision"] == "pause_new" and open_episode is None:
            open_episode = {
                "started_at": event["ts"],
                "ended_at": None,
                "open": True,
                "duration_seconds": None,
                "blocked": 0,
                "bypassed": 0,
                "snapshot_states": [],
                "snapshot_freshnesses": [],
                "snapshot_age_seconds": None,
                "max_snapshot_age_seconds": [],
            }
            episodes.append(open_episode)
        if open_episode is not None:
            if event["decision"] == "pause_new":
                open_episode["blocked"] += 1
                state = event["snapshot_state"]
                if state and state not in open_episode["snapshot_states"]:
                    open_episode["snapshot_states"].append(state)
                freshness = event["snapshot_freshness"]
                if freshness and freshness not in \
                        open_episode["snapshot_freshnesses"]:
                    open_episode["snapshot_freshnesses"].append(freshness)
                age = event["snapshot_age_seconds"]
                if age is not None and (
                        open_episode["snapshot_age_seconds"] is None
                        or age > open_episode["snapshot_age_seconds"]):
                    # Worst (oldest) evidence seen during the pause.
                    open_episode["snapshot_age_seconds"] = age
                max_age = event["max_snapshot_age_seconds"]
                if max_age is not None and max_age not in \
                        open_episode["max_snapshot_age_seconds"]:
                    open_episode["max_snapshot_age_seconds"].append(
                        max_age)
            elif event["decision"] == "bypassed":
                open_episode["bypassed"] += 1
            elif event["decision"] == "allow":
                open_episode["ended_at"] = event["ts"]
                open_episode["open"] = False
                if (open_episode["started_at"] is not None
                        and event["ts"] is not None):
                    open_episode["duration_seconds"] = (
                        event["ts"] - open_episode["started_at"])
                open_episode = None

    current = None
    if isinstance(state_entry, dict) and state_entry.get("decision"):
        current = state_entry["decision"]
    elif events:
        for event in reversed(events):
            if event["decision"] in ("allow", "pause_new"):
                current = event["decision"]
                break
    last_change = None
    for note in reversed(notifications):
        if note["decision"] in ("allow", "pause_new"):
            last_change = note["first_ts"]
            break

    latest = events[-1] if events else {}
    return {
        "subject": subject,
        "current_decision": current,
        "latest_snapshot_freshness": latest.get("snapshot_freshness"),
        "latest_snapshot_age_seconds":
            latest.get("snapshot_age_seconds"),
        "latest_max_snapshot_age_seconds":
            latest.get("max_snapshot_age_seconds"),
        "last_change_at": last_change,
        "events": len(events),
        "totals": totals,
        "by_entry_point": {point: counts[point] for point in ENTRY_POINTS
                           if any(counts[point].values())},
        "pause_episodes": episodes,
        "notifications": notifications,
    }


def _validate_state(state):
    """Persisted admission state subjects, fail-loud (M90).

    The state wins over ledger events for current_decision, so a
    corrupt decision must never be trusted verbatim and a malformed
    state must never be silently ignored.
    """
    if state is None:
        return {}
    if not isinstance(state, dict):
        raise TimelineStateError("admission state is not a JSON object")
    schema = state.get("schema")
    if schema is not None and schema != STATE_SCHEMA:
        raise TimelineStateError(
            "admission state schema %r is not %s" % (schema, STATE_SCHEMA))
    subjects = state.get("subjects")
    if not isinstance(subjects, dict):
        raise TimelineStateError(
            "admission state subjects is not a JSON object")
    for name, entry in subjects.items():
        if not _valid_subject(name):
            raise TimelineStateError(
                "admission state subject %r is malformed" % (name,))
        if not isinstance(entry, dict):
            raise TimelineStateError(
                "admission state entry for %s is not a JSON object" % name)
        decision = entry.get("decision")
        if decision is not None and decision not in ("allow", "pause_new"):
            raise TimelineStateError(
                "admission state decision for %s is %r, expected "
                "allow/pause_new" % (name, decision))
    return subjects


def _validate_window(subject, since, until):
    if subject is not None and not _valid_subject(subject):
        raise TimelineStateError("subject filter %r is malformed"
                                 % (subject,))
    for label, value in (("since", since), ("until", until)):
        if value is None:
            continue
        ok, _ts = _timestamp(value)
        if not ok:
            raise TimelineStateError(
                "%s bound %r is not a finite non-negative epoch second"
                % (label, value))
    if since is not None and until is not None and since > until:
        raise TimelineStateError(
            "since bound %r is after until bound %r" % (since, until))


def build_timeline(ledger_paths, state=None, subject=None,
                   since=None, until=None):
    """Aggregate guardian records into a recovery timeline dict.

    Pure apart from reading ``ledger_paths``; raises OSError if a
    ledger file is unreadable, TimelineStateError if the persisted
    state, window bounds or subject filter are malformed (M90).
    """
    _validate_window(subject, since, until)
    state_subjects = _validate_state(state)
    events = []
    inputs = []
    for path in ledger_paths:
        file_events, stats = read_ledger(path)
        inputs.append(stats)
        events.extend(file_events)

    filtered = []
    for event in events:
        if subject and event["subject"] != subject:
            continue
        if since is not None and (event["ts"] is None or event["ts"] < since):
            continue
        if until is not None and (event["ts"] is None or event["ts"] > until):
            continue
        filtered.append(event)
    # Timestamp order; untimestamped events keep input order last.
    filtered.sort(key=lambda e: (e["ts"] is None, e["ts"] or 0))

    by_subject = {}
    for event in filtered:
        by_subject.setdefault(event["subject"], []).append(event)
    subjects_truncated = len(by_subject) > MAX_SUBJECTS
    if subjects_truncated:
        keep = sorted(by_subject)[:MAX_SUBJECTS]
        by_subject = {name: by_subject[name] for name in keep}

    subjects = [
        _subject_timeline(name, by_subject[name], state_subjects.get(name))
        for name in sorted(by_subject)
    ]
    return {
        "schema": SCHEMA,
        "inputs": inputs,
        "subjects_truncated": subjects_truncated,
        "totals": {
            "guardian_events": sum(s["guardian_events"] for s in inputs),
            "events_in_window": len(filtered),
            "malformed_lines": sum(s["malformed"] for s in inputs),
            "corrupt_guardian_events": sum(
                s["corrupt_guardian_events"] for s in inputs),
            "subjects": len(subjects),
            "open_episodes": sum(
                1 for item in subjects
                for episode in item["pause_episodes"] if episode["open"]),
            "notifications": sum(len(item["notifications"])
                                 for item in subjects),
        },
        "subjects": subjects,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Guardian stage 6 recovery timeline (read-only)")
    parser.add_argument("--ledger", action="append", required=True,
                        help="ledger JSONL path (repeatable)")
    parser.add_argument("--state",
                        help="persisted admission state JSON (optional)")
    parser.add_argument("--subject", help="only this kind:id subject")
    parser.add_argument("--since", type=float,
                        help="only events at/after this epoch second")
    parser.add_argument("--until", type=float,
                        help="only events at/before this epoch second")
    args = parser.parse_args(argv)

    state = None
    if args.state:
        try:
            with open(args.state, encoding="utf-8") as handle:
                state = json.load(handle)
        except (OSError, ValueError) as error:
            print(json.dumps({"schema": SCHEMA,
                              "error": "state unreadable: %s" % error},
                             sort_keys=True))
            return 2
    try:
        timeline = build_timeline(args.ledger, state=state,
                                  subject=args.subject,
                                  since=args.since, until=args.until)
    except TimelineStateError as error:
        print(json.dumps({"schema": SCHEMA,
                          "error": "state/window malformed: %s" % error},
                         sort_keys=True))
        return 2
    except OSError as error:
        print(json.dumps({"schema": SCHEMA,
                          "error": "ledger unreadable: %s" % error},
                         sort_keys=True))
        return 2
    print(json.dumps(timeline, indent=2, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
