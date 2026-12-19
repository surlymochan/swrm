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
"""

import argparse
import hashlib
import json
import math
import os
import sys

SCHEMA = "guardian-timeline/1"
MAX_LINES = 200000
MAX_SUBJECTS = 1000
MAX_SUBJECT_LEN = 200
DECISIONS = ("allow", "pause_new", "bypassed", "error")
ENTRY_POINTS = ("run", "batch", "fleet", "intake")


def _num(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _freshness_fields(record):
    """(freshness, age, max_age) from a guardian record, null-safe.

    Records predating the M52 freshness gate carry none of the
    fields; malformed values degrade to None rather than crashing
    the read-only aggregation.
    """
    freshness = record.get("snapshot_freshness")
    if not isinstance(freshness, str) or not freshness:
        freshness = None
    else:
        freshness = freshness[:64]
    age = _num(record.get("snapshot_age_seconds"))
    if age is not None and not math.isfinite(age):
        age = None
    max_age = record.get("max_snapshot_age_seconds")
    if isinstance(max_age, bool) or not isinstance(max_age, (int, float)) \
            or not math.isfinite(max_age):
        max_age = None
    return freshness, age, max_age


def _entry_point(entry):
    if entry.get("batch_guardian_gate"):
        return "batch"
    if entry.get("fleet_guardian_gate"):
        return "fleet"
    kind = str(entry.get("kind") or "")
    if kind.startswith("intake_guardian_gate"):
        return "intake"
    return "run"


def _event(entry):
    """Extract one guardian event from a ledger entry, or None."""
    if not isinstance(entry, dict):
        return None
    record = entry.get("guardian_gate")
    if not isinstance(record, dict):
        return None
    decision = record.get("decision")
    if decision not in DECISIONS:
        return None
    subject = str(record.get("subject") or "")[:MAX_SUBJECT_LEN]
    if not subject:
        return None
    ts = _num(record.get("decided_at"))
    if ts is None:
        ts = _num(entry.get("ts"))
    if ts is None:
        ts = _num(entry.get("created_at"))
    freshness, age, max_age = _freshness_fields(record)
    return {
        "subject": subject,
        "decision": decision,
        "snapshot_state": record.get("snapshot_state"),
        "snapshot_freshness": freshness,
        "snapshot_age_seconds": age,
        "max_snapshot_age_seconds": max_age,
        "entry_point": _entry_point(entry),
        "ts": ts,
        "dry_run": bool(record.get("dry_run")),
    }


def read_ledger(path):
    """Read one JSONL ledger. Returns (events, stats).

    Raises OSError for an unreadable file (fail loud); malformed lines
    and non-guardian entries are counted, not fatal.
    """
    events = []
    stats = {"path": path, "lines": 0, "malformed": 0,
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
            event = _event(entry)
            if event is None:
                stats["non_guardian"] += 1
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


def build_timeline(ledger_paths, state=None, subject=None,
                   since=None, until=None):
    """Aggregate guardian records into a recovery timeline dict.

    Pure apart from reading ``ledger_paths``; raises OSError if a
    ledger file is unreadable.
    """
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

    state_subjects = {}
    if isinstance(state, dict) and isinstance(state.get("subjects"), dict):
        state_subjects = state["subjects"]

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
    except OSError as error:
        print(json.dumps({"schema": SCHEMA,
                          "error": "ledger unreadable: %s" % error},
                         sort_keys=True))
        return 2
    print(json.dumps(timeline, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
