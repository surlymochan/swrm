#!/usr/bin/env python3
"""Guardian stage 9: multi-namespace inventory discovery (M50, #356).

Slice 1 (#357) is the read-only discoverer; slice 2 (#359) adds the
explicit ``merge`` command that writes unknown placeholder
observations for discovered-but-unobserved subjects into an
observations file. ``guardian_observe``
aggregates observations per ``kind:id`` subject and
``guardian_admission`` pauses subjects missing from the snapshot as
``unknown`` -- but until now nothing enumerated which subjects exist:
resource observations come from the M49 single-host sampler with a
caller-supplied id, and lane/provider/reachability observations are
hand-fed. A lane, host, or provider that nobody feeds is silently
absent, and absence is indistinguishable from nonexistence.

This module enumerates the real registries the repo already keeps,
read-only, and emits one stable, deduplicated subject list in the
existing ``kind:id`` format:

- ``backends-dir``: a directory of backend definitions (``backends/*.json``,
  each with an ``id``) -> ``provider:<id>``
- ``custom-backends``: ``{"backends": [{"id": ...}]}`` -> ``provider:<id>``
- ``lanes``: ``{"lanes": [{"name": ...}]}`` (the lanes file) -> ``lane:<name>``
- ``fleet``: ``{"hosts": [{"name": ...}]}`` -> both host facets,
  ``resource:<name>`` and ``reachability:<name>``
- ``state``: probe state top-level provider keys -> ``provider:<key>``
- ``observations``: an existing observations file -> its subjects as-is
- ``drains``: ``{"drains": ["kind:id"]}`` -> those subjects
- ``declared``: explicit ``kind:id`` subjects from the caller

Honesty rules (UNKNOWN is a first-class state):

- Discovery is not health. Every subject carries ``health: "unknown"``;
  being in the inventory never implies capacity. Judging health stays
  with observe/admission.
- A missing, corrupt, oversized, or non-regular source is isolated:
  it is reported in the per-source report, the remaining sources still
  produce subjects, and the inventory is marked ``complete: false``.
  Nothing is invented to fill the gap.
- Output never contains file paths; sources are identified by type
  (or a caller-supplied label), and error reasons are generic.
- Bounded: source count, per-source entries, total subjects, and
  per-file bytes are all clamped; only regular files are read (a FIFO
  or device cannot block discovery); an overall deadline bounds the
  sweep. Discovery writes no state.

Slice 2 merge rules (explicit command only):

- ``merge`` is the only path that writes, and it writes only the
  observations file named by ``--into``. For each discovered subject
  with no existing observation it appends one placeholder
  ``{"kind", "id", "placeholder": true, "source":
  "guardian-inventory"}`` -- deliberately no timestamp and no metric,
  quota, reachability, or status field, so ``guardian_observe``
  reports it ``unknown`` (missing timestamp) forever rather than
  ``stale``, and a later real observation (which carries a
  timestamp) displaces it under the existing freshest-wins merge.
- Existing observations are never overwritten or rewritten: a
  discovered subject that already has any observation is skipped and
  counted, and every existing entry is preserved verbatim. Re-running
  merge adds nothing and leaves the file byte-identical.
- A corrupt, oversized, non-regular, or wrong-shape target file is
  isolated: merge refuses to write and the target is left untouched,
  rather than destroying records it cannot parse. Writes are atomic
  (temp file holding the complete merged payload, then replace).
"""

import argparse
import json
import os
import stat
import sys
import tempfile
import time
from datetime import datetime, timezone

SCHEMA = "guardian-inventory/1"
SCHEMA_MERGE = "guardian-inventory-merge/1"
# Matches guardian_observe.MAX_OBSERVATIONS: a merged file larger
# than this would be truncated by observe anyway, so placeholders
# stop at the cap and the truncation is reported, never silent.
MAX_MERGED_OBSERVATIONS = 1000
KINDS = ("resource", "reachability", "lane", "provider")
MAX_SOURCES = 32
MAX_ENTRIES_PER_SOURCE = 1000
MAX_SUBJECTS = 1000
MAX_ID_LEN = 128
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_DIR_ENTRIES = 1000
DEFAULT_DEADLINE_S = 10.0
MAX_DEADLINE_S = 60.0
# Probe-state top-level keys that are metadata, not providers.
STATE_META_KEYS = ("generated_at", "generated_at_local")


def _valid_id(value):
    """A subject id usable in ``kind:id`` keys, or None.

    Ids with whitespace, a colon, or control characters would make the
    subject key ambiguous, so they are skipped (and counted), never
    rewritten into a subject nobody declared.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > MAX_ID_LEN:
        return None
    for char in text:
        if char == ":" or char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F:
            return None
    return text


def _valid_subject_key(value):
    """Parse ``kind:id`` into (kind, id), or None."""
    if not isinstance(value, str) or ":" not in value:
        return None
    kind, _, subject_id = value.partition(":")
    if kind not in KINDS:
        return None
    subject_id = _valid_id(subject_id)
    if subject_id is None:
        return None
    return kind, subject_id


# ---------------------------------------------------------------------------
# Pure per-format parsers: parsed JSON -> ([(kind, id)], skipped_count)
# ---------------------------------------------------------------------------

def _collect(raw_values):
    """Validate (kind, raw_id) pairs into subjects, counting skips."""
    subjects, skipped = [], 0
    for kind, raw in raw_values:
        subject_id = _valid_id(raw)
        if subject_id is None:
            skipped += 1
        else:
            subjects.append((kind, subject_id))
    return subjects, skipped


def parse_backend_entry(data):
    """One backend definition object -> provider subject."""
    if not isinstance(data, dict):
        return [], 1
    return _collect([("provider", data.get("id"))])


def parse_custom_backends(data):
    if not isinstance(data, dict) or not isinstance(data.get("backends"), list):
        return None, 0
    return _collect([
        ("provider", entry.get("id") if isinstance(entry, dict) else None)
        for entry in data["backends"]])


def parse_lanes(data):
    if not isinstance(data, dict) or not isinstance(data.get("lanes"), list):
        return None, 0
    return _collect([
        ("lane", entry.get("name") if isinstance(entry, dict) else None)
        for entry in data["lanes"]])


def parse_fleet(data):
    """Fleet hosts yield both host facets observe knows about."""
    if not isinstance(data, dict) or not isinstance(data.get("hosts"), list):
        return None, 0
    raw = []
    for entry in data["hosts"]:
        name = entry.get("name") if isinstance(entry, dict) else None
        raw.append(("resource", name))
        raw.append(("reachability", name))
    subjects, skipped = _collect(raw)
    # Each invalid host was counted once per facet; report hosts skipped.
    return subjects, skipped // 2


def parse_state(data):
    """Probe state: top-level keys other than metadata are providers."""
    if not isinstance(data, dict):
        return None, 0
    return _collect([
        ("provider", key) for key in data if key not in STATE_META_KEYS])


def parse_observations(data):
    if isinstance(data, dict):
        data = data.get("observations")
    if not isinstance(data, list):
        return None, 0
    subjects, skipped = [], 0
    for entry in data:
        if not isinstance(entry, dict) or entry.get("kind") not in KINDS:
            skipped += 1
            continue
        subject_id = _valid_id(entry.get("id"))
        if subject_id is None:
            skipped += 1
        else:
            subjects.append((entry["kind"], subject_id))
    return subjects, skipped


def parse_drains(data):
    if isinstance(data, dict):
        data = data.get("drains")
    if not isinstance(data, list):
        return None, 0
    subjects, skipped = [], 0
    for entry in data:
        parsed = _valid_subject_key(entry)
        if parsed is None:
            skipped += 1
        else:
            subjects.append(parsed)
    return subjects, skipped


def parse_declared(values):
    subjects, skipped = [], 0
    for entry in values or []:
        parsed = _valid_subject_key(entry)
        if parsed is None:
            skipped += 1
        else:
            subjects.append(parsed)
    return subjects, skipped


_FILE_PARSERS = {
    "custom-backends": parse_custom_backends,
    "lanes": parse_lanes,
    "fleet": parse_fleet,
    "state": parse_state,
    "observations": parse_observations,
    "drains": parse_drains,
}
SOURCE_TYPES = tuple(_FILE_PARSERS) + ("backends-dir", "declared")


# ---------------------------------------------------------------------------
# Bounded, isolated source reading
# ---------------------------------------------------------------------------

def _read_json_file(path):
    """Read one regular JSON file with a byte cap.

    Returns (data, error_reason). Reasons are generic and never carry
    the path. Non-regular files are refused so a FIFO/device cannot
    block discovery.
    """
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return None, "missing"
    except OSError:
        return None, "unreadable"
    if not stat.S_ISREG(info.st_mode):
        return None, "not a regular file"
    if info.st_size > MAX_FILE_BYTES:
        return None, "file exceeds size cap"
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_FILE_BYTES + 1)
    except OSError:
        return None, "unreadable"
    if len(raw) > MAX_FILE_BYTES:
        return None, "file exceeds size cap"
    try:
        return json.loads(raw.decode("utf-8")), None
    except (ValueError, UnicodeDecodeError):
        return None, "invalid JSON"


def _read_backends_dir(path):
    """Enumerate ``*.json`` backend definitions in a directory.

    Returns (subjects, skipped, error_reason, truncated). One corrupt
    definition is skipped and counted; it does not poison the rest.
    """
    try:
        names = sorted(os.listdir(path))
    except FileNotFoundError:
        return [], 0, "missing", False
    except OSError:
        return [], 0, "unreadable", False
    truncated = len(names) > MAX_DIR_ENTRIES
    subjects, skipped = [], 0
    for name in names[:MAX_DIR_ENTRIES]:
        if not name.endswith(".json"):
            continue
        data, error = _read_json_file(os.path.join(path, name))
        if error is not None:
            skipped += 1
            continue
        found, bad = parse_backend_entry(data)
        subjects.extend(found)
        skipped += bad
    return subjects, skipped, None, truncated


def _clamp(value, low, high, default):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return max(low, min(high, value))


def discover(sources, max_subjects=MAX_SUBJECTS,
             deadline_s=DEFAULT_DEADLINE_S, now=None, clock=None):
    """Enumerate subjects from ``sources`` into an inventory dict.

    Each source is ``{"type": ..., "path": ...}`` (or ``{"type":
    "declared", "subjects": ["kind:id", ...]}``), with an optional
    caller ``label``. Pure apart from reading the named files; writes
    nothing. ``clock`` is injectable for deadline tests.
    """
    if now is None:
        now = datetime.now(timezone.utc).timestamp()
    clock = clock or time.monotonic
    max_subjects = int(_clamp(max_subjects, 1, MAX_SUBJECTS, MAX_SUBJECTS))
    deadline_s = float(_clamp(deadline_s, 0.0, MAX_DEADLINE_S,
                               DEFAULT_DEADLINE_S))
    started = clock()
    raw_sources = list(sources or [])
    sources_truncated = len(raw_sources) > MAX_SOURCES

    merged = {}  # "kind:id" -> {"kind","id","namespaces":set,"sources":set}
    reports = []
    complete = not sources_truncated
    subjects_truncated = False

    for index, source in enumerate(raw_sources[:MAX_SOURCES]):
        if not isinstance(source, dict):
            reports.append({"label": "source-%d" % index, "type": "unknown",
                            "status": "error", "entries": 0, "skipped": 0,
                            "error": "malformed source spec"})
            complete = False
            continue
        source_type = source.get("type")
        label = source.get("label")
        if not isinstance(label, str) or not label.strip():
            label = source_type if isinstance(source_type, str) else "unknown"
        label = label.strip()[:64]
        report = {"label": label, "type": source_type, "status": "ok",
                  "entries": 0, "skipped": 0}
        if clock() - started > deadline_s:
            report["status"] = "skipped_deadline"
            report["error"] = "discovery deadline exceeded"
            reports.append(report)
            complete = False
            continue

        truncated = False
        if source_type == "declared":
            found, skipped = parse_declared(source.get("subjects"))
        elif source_type == "backends-dir":
            found, skipped, error, truncated = _read_backends_dir(
                source.get("path") or "")
            if error is not None:
                report["status"] = "missing" if error == "missing" else "error"
                report["error"] = error
                found, skipped = [], 0
        elif source_type in _FILE_PARSERS:
            data, error = _read_json_file(source.get("path") or "")
            if error is not None:
                report["status"] = "missing" if error == "missing" else "error"
                report["error"] = error
                found, skipped = [], 0
            else:
                found, skipped = _FILE_PARSERS[source_type](data)
                if found is None:
                    report["status"] = "error"
                    report["error"] = "unexpected %s format" % source_type
                    found, skipped = [], 0
        else:
            report["status"] = "error"
            report["error"] = "unknown source type"
            found, skipped = [], 0

        if len(found) > MAX_ENTRIES_PER_SOURCE:
            found = found[:MAX_ENTRIES_PER_SOURCE]
            truncated = True
        report["entries"] = len(found)
        report["skipped"] = skipped
        if truncated:
            report["truncated"] = True
            if report["status"] == "ok":
                report["status"] = "truncated"
        if report["status"] != "ok":
            complete = False
        reports.append(report)

        for kind, subject_id in found:
            key = "%s:%s" % (kind, subject_id)
            entry = merged.get(key)
            if entry is None:
                if len(merged) >= max_subjects:
                    subjects_truncated = True
                    continue
                entry = merged[key] = {"kind": kind, "id": subject_id,
                                       "namespaces": set(), "sources": set()}
            entry["namespaces"].add(source_type)
            entry["sources"].add(label)

    if subjects_truncated:
        complete = False
    subjects = []
    counts = {}
    for key in sorted(merged):
        entry = merged[key]
        subjects.append({
            "subject": key,
            "kind": entry["kind"],
            "id": entry["id"],
            # Discovery is not health; observe/admission judge that.
            "health": "unknown",
            "namespaces": sorted(entry["namespaces"]),
            "sources": sorted(entry["sources"]),
        })
        counts[entry["kind"]] = counts.get(entry["kind"], 0) + 1
    return {
        "schema": SCHEMA,
        "generated_at": now,
        "complete": complete,
        "subjects": subjects,
        "counts": counts,
        "sources": reports,
        "limits": {
            "max_sources": MAX_SOURCES,
            "max_entries_per_source": MAX_ENTRIES_PER_SOURCE,
            "max_subjects": max_subjects,
            "max_file_bytes": MAX_FILE_BYTES,
            "deadline_seconds": deadline_s,
        },
        "sources_truncated": sources_truncated,
        "subjects_truncated": subjects_truncated,
    }


def subject_keys(inventory):
    """Sorted ``kind:id`` keys from an inventory dict (slice-2 input)."""
    subjects = (inventory or {}).get("subjects") or []
    return sorted(entry["subject"] for entry in subjects
                  if isinstance(entry, dict)
                  and _valid_subject_key(entry.get("subject")))


# ---------------------------------------------------------------------------
# Slice 2: explicit merge into an observations file
# ---------------------------------------------------------------------------

def placeholder_observation(kind, subject_id):
    """Unknown placeholder for a discovered-but-unobserved subject.

    No timestamp and no health-bearing field: observe reports
    ``unknown`` (missing timestamp) and admission pauses under the
    existing unknown semantics. Nothing here implies capacity.
    """
    return {"kind": kind, "id": subject_id, "placeholder": True,
            "source": "guardian-inventory"}


def _existing_subject_keys(observations):
    keys = set()
    for entry in observations:
        if not isinstance(entry, dict) or entry.get("kind") not in KINDS:
            continue
        subject_id = _valid_id(entry.get("id"))
        if subject_id is not None:
            keys.add("%s:%s" % (entry["kind"], subject_id))
    return keys


def merge_placeholders(subjects, existing_payload):
    """Append unknown placeholders for unobserved subjects. Pure.

    ``subjects`` is an iterable of ``kind:id`` keys;
    ``existing_payload`` is a list or ``{"observations": [...]}``
    (other top-level keys are preserved). Existing entries are kept
    verbatim and never overwritten; a subject with any existing
    observation is skipped and counted. Returns (payload, report).
    """
    if isinstance(existing_payload, dict):
        payload = dict(existing_payload)
        current = existing_payload.get("observations")
        current = list(current) if isinstance(current, list) else []
    elif isinstance(existing_payload, list):
        payload, current = {}, list(existing_payload)
    else:
        payload, current = {}, []
    existing_keys = _existing_subject_keys(current)

    discovered, invalid = [], 0
    seen = set()
    for key in subjects or []:
        if _valid_subject_key(key) is None:
            invalid += 1
        elif key not in seen:
            seen.add(key)
            discovered.append(key)
    discovered.sort()

    added, already, truncated = [], 0, False
    merged = list(current)
    for key in discovered:
        if key in existing_keys:
            already += 1
            continue
        if len(merged) >= MAX_MERGED_OBSERVATIONS:
            truncated = True
            continue
        kind, subject_id = _valid_subject_key(key)
        merged.append(placeholder_observation(kind, subject_id))
        added.append(key)
    payload["observations"] = merged
    report = {
        "schema": SCHEMA_MERGE,
        "discovered": len(discovered),
        "invalid_subjects": invalid,
        "existing_subjects": len(existing_keys),
        "already_observed": already,
        "placeholders_added": len(added),
        "added_subjects": added,
        "total_observations": len(merged),
        "truncated": truncated,
    }
    return payload, report


def _load_merge_target(path):
    """Load the observations file to merge into.

    Returns (payload, error_reason). A missing file is an empty
    payload; a corrupt, oversized, non-regular, or wrong-shape file
    is an error -- merge must never destroy records it cannot parse.
    """
    data, error = _read_json_file(path)
    if error == "missing":
        return {"observations": []}, None
    if error is not None:
        return None, error
    if isinstance(data, list):
        return {"observations": data}, None
    if isinstance(data, dict) and isinstance(data.get("observations"), list):
        return data, None
    return None, "unexpected observations format"


def _atomic_write_json(path, payload):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".guardian-",
                               suffix=".tmp")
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


def merge_into_file(subjects, path, complete=True):
    """Merge placeholders into the observations file at ``path``.

    Writes atomically, and only when something was added or the file
    does not exist yet, so an idempotent re-run leaves the file
    byte-identical. Returns the merge report; on an unreadable target
    the report carries ``status: "error"`` and nothing is written.
    ``complete`` is the discovery completeness, carried through so an
    incomplete inventory is never reported as a full merge.
    """
    payload, error = _load_merge_target(path)
    if error is not None:
        return {"schema": SCHEMA_MERGE, "status": "error",
                "error": error, "complete": False, "written": False,
                "placeholders_added": 0}
    merged, report = merge_placeholders(subjects, payload)
    report["complete"] = bool(complete) and not report["truncated"]
    report["status"] = "ok" if report["complete"] else "incomplete"
    if report["placeholders_added"] or not os.path.exists(path):
        _atomic_write_json(path, merged)
        report["written"] = True
    else:
        report["written"] = False
    return report



def _add_source_args(parser):
    parser.add_argument("--backends-dir", action="append", default=[],
                        help="directory of backend definition JSON files")
    parser.add_argument("--custom-backends", action="append", default=[],
                        help='JSON file: {"backends": [{"id": ...}]}')
    parser.add_argument("--lanes", action="append", default=[],
                        help='lanes JSON file: {"lanes": [{"name": ...}]}')
    parser.add_argument("--fleet", action="append", default=[],
                        help='fleet JSON file: {"hosts": [{"name": ...}]}')
    parser.add_argument("--state", action="append", default=[],
                        help="probe state JSON file (top-level provider keys)")
    parser.add_argument("--observations", action="append", default=[],
                        help="existing observations JSON file (source)")
    parser.add_argument("--drains", action="append", default=[],
                        help='manual-drain state file: {"drains": ["kind:id"]}')
    parser.add_argument("--subject", action="append", default=[],
                        help="declared subject kind:id (repeatable)")
    parser.add_argument("--max-subjects", type=int,
                        help="subject cap (clamped to %d)" % MAX_SUBJECTS)
    parser.add_argument("--deadline", type=float,
                        help="overall deadline seconds (clamped to %.0f)"
                             % MAX_DEADLINE_S)
    parser.add_argument("--now", type=float, help="epoch seconds override")


def _sources_from_args(args):
    sources = []
    for source_type, paths in (
            ("backends-dir", args.backends_dir),
            ("custom-backends", args.custom_backends),
            ("lanes", args.lanes),
            ("fleet", args.fleet),
            ("state", args.state),
            ("observations", args.observations),
            ("drains", args.drains)):
        for path in paths:
            sources.append({"type": source_type, "path": path})
    if args.subject:
        sources.append({"type": "declared", "subjects": args.subject})
    return sources


def _discover_from_args(args, sources):
    return discover(
        sources,
        max_subjects=args.max_subjects if args.max_subjects else MAX_SUBJECTS,
        deadline_s=args.deadline if args.deadline is not None
        else DEFAULT_DEADLINE_S,
        now=args.now)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="guardian_inventory",
        description="Multi-namespace guardian inventory discovery and "
                    "explicit placeholder merge (M50).")
    sub = parser.add_subparsers(dest="command", required=True)
    disc = sub.add_parser("discover",
                          help="enumerate subjects from sources (read-only)")
    _add_source_args(disc)
    disc.add_argument("--out", help="write inventory JSON here "
                                     "(default: stdout; no state is written)")
    merge = sub.add_parser(
        "merge",
        help="explicitly merge discovered subjects into an observations "
             "file as unknown placeholders (never overwrites existing "
             "observations)")
    _add_source_args(merge)
    merge.add_argument("--inventory",
                       help="inventory JSON from a previous discover run "
                            "(may be combined with sources)")
    merge.add_argument("--into", required=True,
                       help="observations JSON file to merge into "
                            "(created if absent)")
    args = parser.parse_args(argv)

    sources = _sources_from_args(args)
    if args.command == "discover":
        if not sources:
            parser.error("discover needs at least one source")
        inventory = _discover_from_args(args, sources)
        text = json.dumps(inventory, indent=2, sort_keys=True) + "\n"
        if args.out:
            with open(args.out, "w", encoding="utf-8") as handle:
                handle.write(text)
            print(json.dumps({"complete": inventory["complete"],
                              "subjects": len(inventory["subjects"]),
                              "counts": inventory["counts"]}, sort_keys=True))
        else:
            sys.stdout.write(text)
        return 0

    # merge: the only writing path, and only on this explicit command.
    subjects, complete = [], True
    if args.inventory:
        data, error = _read_json_file(args.inventory)
        if error is not None or not isinstance(data, dict) \
                or data.get("schema") != SCHEMA:
            print(json.dumps(
                {"schema": SCHEMA_MERGE, "status": "error",
                 "error": error or "unexpected inventory format",
                 "complete": False, "written": False,
                 "placeholders_added": 0}, sort_keys=True))
            return 2
        subjects.extend(subject_keys(data))
        complete = complete and bool(data.get("complete"))
    if sources:
        inventory = _discover_from_args(args, sources)
        subjects.extend(subject_keys(inventory))
        complete = complete and inventory["complete"]
    if not args.inventory and not sources:
        parser.error("merge needs --inventory and/or at least one source")
    report = merge_into_file(subjects, args.into, complete=complete)
    print(json.dumps(report, sort_keys=True))
    return 2 if report["status"] == "error" else 0

if __name__ == "__main__":
    sys.exit(main())
