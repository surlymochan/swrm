#!/usr/bin/env python3
"""Guardian stage 1: durable observe-only health aggregation (M42, #316/#317).

Normalizes timestamped resource / reachability / lane / provider
observations into one restart-readable snapshot. This module only
observes: it never mutates admission, never starts recovery, and never
clears a manual drain. UNKNOWN and stale are first-class states -- an
expired or unsupported quota is never reported as available capacity.

Manual-drain state (M83, stage 42): only a *missing* drains file
means "no drains". A present-but-corrupt drains file (unparsable,
wrong shape, any malformed entry) raises ``DrainStateError`` and is
never silently dropped or overwritten -- silently clearing a drain
would report the drained subject ok and let admission allow new
work onto it. Recovery is explicit: repair or remove the file.

Input observations are plain dicts (JSON), e.g.::

    {"kind": "resource", "id": "host-a", "ts": 1730000000,
     "cpu_pct": 42, "mem_pct": 71, "disk_pct": 55}
    {"kind": "reachability", "id": "host-a", "ts": ..., "reachable": true}
    {"kind": "lane", "id": "lane-1", "ts": ..., "status": "running"}
    {"kind": "provider", "id": "prov-x", "ts": ...,
     "quota_remaining": 120, "quota_supported": true, "http_status": 200}

``ts`` may be epoch seconds or an ISO-8601 string. Missing timestamps,
missing metrics and unsupported quotas yield ``unknown``; observations
older than the freshness window yield ``stale`` (the underlying state is
preserved in ``underlying_state``). A manually drained subject reports
``drained`` regardless of observations; only the explicit ``drain
--clear`` command removes a drain.
"""

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timezone

MAX_OBSERVATIONS = 1000
MAX_ID_LEN = 128
MAX_REASON_LEN = 200

DEFAULT_THRESHOLDS = {
    "stale_after_seconds": 300,
    "resource_warn_pct": 85,
    "resource_crit_pct": 95,
}
RESOURCE_METRICS = ("cpu_pct", "mem_pct", "swap_pct", "disk_pct", "load_pct")
KINDS = ("resource", "reachability", "lane", "provider")
# Worst-first ordering for the overall roll-up.
STATE_SEVERITY = {"down": 5, "degraded": 4, "stale": 3, "unknown": 2,
                  "drained": 1, "ok": 0}


def _parse_ts(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        try:
            return float(text)
        except ValueError:
            pass
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return None


def _num(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _subject_key(kind, subject_id):
    return "%s:%s" % (kind, subject_id)


def _evaluate_one(obs, now, thresholds):
    kind = obs.get("kind")
    subject_id = str(obs.get("id") or "")[:MAX_ID_LEN]
    reasons = []
    if kind not in KINDS or not subject_id:
        return None
    ts = _parse_ts(obs.get("ts", obs.get("observed_at")))
    if ts is None:
        state, confidence, age = "unknown", "low", None
        reasons.append("missing or unparsable timestamp")
        return {"kind": kind, "id": subject_id, "state": state,
                "underlying_state": state, "confidence": confidence,
                "age_seconds": age, "observed_at": None,
                "reasons": reasons}
    age = now - ts
    clock_skew = age < 0
    if clock_skew:
        age = 0.0
        reasons.append("timestamp in the future (clock skew)")

    if kind == "resource":
        seen = {m: _num(obs.get(m)) for m in RESOURCE_METRICS}
        seen = {m: v for m, v in seen.items() if v is not None}
        if not seen:
            state = "unknown"
            reasons.append("no resource metrics reported")
        else:
            worst = max(seen.values())
            worst_metric = max(seen, key=seen.get)
            if worst >= thresholds["resource_crit_pct"]:
                state = "down"
                reasons.append("%s at %.0f%% (critical)" % (worst_metric, worst))
            elif worst >= thresholds["resource_warn_pct"]:
                state = "degraded"
                reasons.append("%s at %.0f%% (warning)" % (worst_metric, worst))
            else:
                state = "ok"
    elif kind == "reachability":
        reachable = obs.get("reachable")
        if reachable is True:
            state = "ok"
        elif reachable is False:
            state = "down"
            reasons.append("host unreachable")
        else:
            state = "unknown"
            reasons.append("reachability not reported")
    elif kind == "lane":
        status = str(obs.get("status") or "").lower()
        if status in ("running", "idle", "ready", "ok"):
            state = "ok"
        elif status in ("crashed", "exited", "dead", "failed", "down"):
            state = "down"
            reasons.append("lane status %s" % status)
        elif status in ("degraded", "restarting", "starting"):
            state = "degraded"
            reasons.append("lane status %s" % status)
        else:
            state = "unknown"
            reasons.append("lane status not reported" if not status
                           else "unrecognized lane status %s" % status[:32])
    else:  # provider
        http_status = _num(obs.get("http_status"))
        quota = _num(obs.get("quota_remaining"))
        if http_status == 429:
            state = "degraded"
            reasons.append("provider rate limited (HTTP 429)")
        elif quota is not None and quota <= 0:
            state = "down"
            reasons.append("provider quota exhausted")
        elif obs.get("quota_supported") is False:
            state = "unknown"
            reasons.append("quota unsupported by provider; availability unknown")
        elif quota is None:
            state = "unknown"
            reasons.append("quota not reported; availability unknown")
        else:
            state = "ok"

    confidence = "high"
    underlying = state
    if age > thresholds["stale_after_seconds"]:
        state = "stale"
        confidence = "low"
        reasons.append("observation %.0fs old (freshness window %.0fs)"
                       % (age, thresholds["stale_after_seconds"]))
    elif clock_skew or state == "unknown":
        confidence = "medium" if not clock_skew else "low"
    return {"kind": kind, "id": subject_id, "state": state,
            "underlying_state": underlying, "confidence": confidence,
            "age_seconds": round(age, 3), "observed_at": ts,
            "reasons": [r[:MAX_REASON_LEN] for r in reasons]}


def evaluate(observations, now=None, thresholds=None, drains=None):
    """Aggregate observations into a snapshot dict. Pure; no I/O.

    ``drains`` is an iterable of ``kind:id`` keys under manual drain.
    Observation never removes a drain: drained subjects keep reporting
    ``drained`` with their underlying observed state preserved.
    """
    if now is None:
        now = datetime.now(timezone.utc).timestamp()
    merged = dict(DEFAULT_THRESHOLDS)
    if thresholds:
        for key in DEFAULT_THRESHOLDS:
            value = _num(thresholds.get(key))
            if value is not None and value > 0:
                merged[key] = value
    drain_set = set(drains or [])
    raw = list(observations or [])
    truncated = len(raw) > MAX_OBSERVATIONS
    subjects = {}
    skipped = 0
    for obs in raw[:MAX_OBSERVATIONS]:
        if not isinstance(obs, dict):
            skipped += 1
            continue
        result = _evaluate_one(obs, now, merged)
        if result is None:
            skipped += 1
            continue
        key = _subject_key(result["kind"], result["id"])
        previous = subjects.get(key)
        # Keep the freshest observation per subject.
        if previous is None or (result["observed_at"] or 0) >= \
                (previous["observed_at"] or 0):
            subjects[key] = result
    ordered = [subjects[key] for key in sorted(subjects)]
    for subject in ordered:
        if _subject_key(subject["kind"], subject["id"]) in drain_set:
            subject["underlying_state"] = subject["state"]
            subject["state"] = "drained"
            subject["reasons"] = subject["reasons"] + ["manual drain in effect"]
    counts = {}
    for subject in ordered:
        counts[subject["state"]] = counts.get(subject["state"], 0) + 1
    overall = "unknown"
    if ordered:
        overall = max((s["state"] for s in ordered),
                      key=lambda s: STATE_SEVERITY.get(s, 2))
    return {
        "schema": "guardian-observe/1",
        "generated_at": now,
        "overall": overall,
        "subjects": ordered,
        "counts": counts,
        "drains": sorted(drain_set),
        "input_count": len(raw),
        "skipped_count": skipped,
        "truncated": truncated,
        "thresholds": merged,
    }


def _atomic_write_json(path, payload):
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
    try:  # make the rename itself durable where supported (M82)
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


def save_snapshot(path, snapshot):
    _atomic_write_json(path, snapshot)


def load_snapshot(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


class DrainStateError(ValueError):
    """Persisted manual-drain state exists but cannot be trusted (M83).

    Raised instead of silently clearing operator drains (which would
    report drained subjects ok and let admission allow new work);
    the corrupt file is left byte-identical for operator inspection.
    Only explicit removal/repair recovers.
    """


def _valid_drain_key(value):
    """A ``kind:id`` drain key exactly as persisted, or None.

    Mirrors guardian_inventory's subject-key rule: known kind, and an
    id with no whitespace, colon or control characters (such ids
    would make the key ambiguous and could never match a subject).
    No truncation: an overlong id is malformed, not rewritten into
    a drain on a subject nobody declared.
    """
    if not isinstance(value, str) or ":" not in value:
        return None
    kind, _, subject_id = value.partition(":")
    if kind not in KINDS or not subject_id \
            or len(subject_id) > MAX_ID_LEN \
            or subject_id != subject_id.strip():
        return None
    for char in subject_id:
        if char == ":" or char.isspace() or ord(char) < 0x20 \
                or ord(char) == 0x7F:
            return None
    return value


def load_drains(path):
    """Strict drain load: missing -> [] (bootstrap), corrupt -> raise.

    A torn, unparsable, wrong-shape drains file, or one carrying any
    malformed entry, must not silently clear manual drains (M83;
    same fail-closed rule M82 set for admission state). The two
    shapes ever written/read are ``{"drains": ["kind:id", ...]}``
    and a bare list of keys; anything else present on disk is
    corruption, not an empty drain set.
    """
    if not path or not os.path.exists(path):
        return []
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as error:
        raise DrainStateError(
            "guardian manual-drain state %r is corrupt or unreadable: "
            "%s; refusing to silently clear manual drains -- inspect, "
            "repair or explicitly remove the file to recover"
            % (path, error)) from error
    if isinstance(data, dict):
        entries = data.get("drains")
        if not isinstance(entries, list):
            raise DrainStateError(
                "guardian manual-drain state %r has no drains list; "
                "refusing to silently clear manual drains" % (path,))
    elif isinstance(data, list):
        entries = data
    else:
        raise DrainStateError(
            "guardian manual-drain state %r is not an object or list; "
            "refusing to silently clear manual drains" % (path,))
    drains = set()
    for entry in entries:
        key = _valid_drain_key(entry)
        if key is None:
            raise DrainStateError(
                "guardian manual-drain state %r carries malformed "
                "drain entry %r; refusing to silently clear manual "
                "drains" % (path, entry))
        drains.add(key)
    return sorted(drains)


def save_drains(path, drains):
    _atomic_write_json(path, {"drains": sorted(set(drains))})


def observe_and_persist(observations, snapshot_path, drain_path=None,
                        now=None, thresholds=None):
    """Evaluate with persisted drains and write the snapshot atomically.

    Drains are read but never modified here; only ``set_drain`` (the
    explicit manual command) changes them.
    """
    drains = load_drains(drain_path)
    snapshot = evaluate(observations, now=now, thresholds=thresholds,
                        drains=drains)
    save_snapshot(snapshot_path, snapshot)
    return snapshot


def set_drain(drain_path, subject_key, clear=False):
    if _valid_drain_key(subject_key) is None:
        raise ValueError(
            "invalid drain subject %r; expected kind:id with kind in "
            "%s" % (subject_key, list(KINDS)))
    # Strict load first: a corrupt file raises DrainStateError here
    # and is never overwritten, so other drains/evidence survive.
    drains = set(load_drains(drain_path))
    if clear:
        drains.discard(subject_key)
    else:
        drains.add(subject_key)
    save_drains(drain_path, drains)
    return sorted(drains)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="guardian_observe",
        description="Observe-only guardian health aggregation (M42).")
    sub = parser.add_subparsers(dest="command", required=True)
    observe = sub.add_parser("observe", help="aggregate observations into a snapshot")
    observe.add_argument("--input", required=True,
                         help="JSON file: list of observations, or {observations: [...]}")
    observe.add_argument("--snapshot", required=True, help="snapshot output path")
    observe.add_argument("--drains", help="manual-drain state file (read-only here)")
    observe.add_argument("--now", type=float, help="epoch seconds override")
    observe.add_argument("--stale-after", type=float,
                         help="freshness window in seconds")
    observe.add_argument("--warn-pct", type=float,
                         help="resource warning threshold pct "
                              "(default 85)")
    observe.add_argument("--crit-pct", type=float,
                         help="resource critical threshold pct "
                              "(default 95)")
    drain = sub.add_parser("drain", help="set or clear a manual drain (explicit only)")
    drain.add_argument("--drains", required=True)
    drain.add_argument("--subject", required=True, help="kind:id, e.g. lane:lane-1")
    drain.add_argument("--clear", action="store_true")
    show = sub.add_parser("show", help="print a persisted snapshot")
    show.add_argument("--snapshot", required=True)
    args = parser.parse_args(argv)

    try:
        return _run(args)
    except DrainStateError as error:
        # Fail closed (M83): corrupt drain state exits 2 (distinct
        # from success 0), writes no snapshot, leaves bytes intact.
        print(json.dumps({"schema": "guardian-observe/1",
                          "error": str(error)}, sort_keys=True),
              file=sys.stderr)
        return 2
    except ValueError as error:
        print(json.dumps({"schema": "guardian-observe/1",
                          "error": str(error)}, sort_keys=True),
              file=sys.stderr)
        return 2


def _run(args):
    if args.command == "observe":
        with open(args.input, encoding="utf-8") as handle:
            payload = json.load(handle)
        observations = payload.get("observations", []) \
            if isinstance(payload, dict) else payload
        thresholds = {}
        if args.stale_after:
            thresholds["stale_after_seconds"] = args.stale_after
        if args.warn_pct:
            thresholds["resource_warn_pct"] = args.warn_pct
        if args.crit_pct:
            thresholds["resource_crit_pct"] = args.crit_pct
        snapshot = observe_and_persist(
            observations, args.snapshot, drain_path=args.drains,
            now=args.now, thresholds=thresholds)
        print(json.dumps({"overall": snapshot["overall"],
                          "counts": snapshot["counts"],
                          "subjects": len(snapshot["subjects"])},
                         sort_keys=True))
    elif args.command == "drain":
        drains = set_drain(args.drains, args.subject, clear=args.clear)
        print(json.dumps({"drains": drains}, sort_keys=True))
    else:
        print(json.dumps(load_snapshot(args.snapshot), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
