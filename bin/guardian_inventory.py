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

M51 (stage 10) closes the lifecycle loop merge opened: without it a
subject removed from every registry keeps its placeholder forever,
``unknown`` and paused, indistinguishable from a real subject nobody
feeds, and inventory only ever grows.

- ``diff`` is read-only: added / removed / kept subjects between two
  inventories, with source attribution. Removals are marked trusted
  only when the newer inventory is ``complete`` -- an incomplete
  sweep must never look like a mass disappearance.
- ``prune`` is the explicit counterpart of ``merge``: it removes
  ONLY exact inventory placeholders (``placeholder: true``,
  ``source: "guardian-inventory"``) whose subject is absent from a
  fresh complete inventory, and refuses to write anything on an
  incomplete one. Real observations are evidence: never removed,
  kept verbatim, and reported as orphaned when their subject has
  vanished. A drained subject is discovered through the drains
  source, hence present, hence never pruned; drains themselves are
  never touched. Writes are atomic and happen only when something
  was removed, so an idempotent re-run is byte-identical.
  ``--dry-run`` reports without writing; ``--ledger`` appends one
  JSONL tombstone per pruned placeholder so removal stays auditable
  (and reversible by re-running merge if the subject returns).

M51 slice 2 (#364) wires the lifecycle into one bounded periodic
``refresh`` cycle -- discover -> diff -> merge/prune -- reusing the
M49 collector pattern: clamped interval / cycle count / total span,
an explicit finite loop, no daemon. Budgets are hard stops, checked
before a cycle is applied, so nothing is ever half-applied: total
placeholder changes (added + pruned) and overall wall-clock time
bound the run on top of the per-cycle discovery deadline. An
incomplete cycle still merges the subjects it found but never
prunes; ``--dry-run`` reports every cycle and writes nothing.

M92 (stage 51, #568) hardens the persisted-inventory trust surface:
the ``complete`` flag is the only guard letting prune delete and
diff trust removals, so a semantically corrupt inventory file
(non-bool ``complete``, malformed/duplicate/inconsistent subjects,
completeness contradicting its own source reports or truncation
flags) is refused fail-loud instead of being truthiness-trusted.
Only the exact placeholder shape is prunable -- a placeholder that
gained evidence fields is real evidence. JSON is strict in
(duplicate keys, NaN/Infinity tokens are corrupt) and out
(``allow_nan=False``); padded ids are skipped, never rewritten.
"""

import argparse
import json
import math
import os
import stat
import sys
import tempfile
import time
from datetime import datetime, timezone

SCHEMA = "guardian-inventory/1"
SCHEMA_MERGE = "guardian-inventory-merge/1"
SCHEMA_DIFF = "guardian-inventory-diff/1"
SCHEMA_PRUNE = "guardian-inventory-prune/1"
SCHEMA_TOMBSTONE = "guardian-inventory-tombstone/1"
SCHEMA_REFRESH = "guardian-inventory-refresh/1"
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
# Bounded periodic refresh (M51 slice 2), mirroring the M49 collector
# clamps: interval, cycle count, and total span are all clamped, the
# loop is explicit and finite, and nothing here daemonizes. The
# change budget bounds total placeholders added + pruned across the
# run; the time budget bounds overall wall-clock elapsed.
DEFAULT_INTERVAL_S = 60.0
MAX_INTERVAL_S = 3600.0
DEFAULT_MAX_CYCLES = 1
MAX_CYCLES = 1000
MAX_REFRESH_SPAN_S = 86400.0
DEFAULT_MAX_CHANGES = 1000
MAX_CHANGES = 1000
DEFAULT_BUDGET_S = 86400.0
MAX_BUDGET_S = 86400.0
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
    text = value
    if not text or len(text) > MAX_ID_LEN or text != text.strip():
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

def _strict_json_loads(text):
    """json.loads rejecting duplicate keys and NaN/Infinity (M92)."""
    def _object(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError("duplicate key")
            obj[key] = value
        return obj
    def _constant(name):
        raise ValueError("non-finite constant %s" % name)
    return json.loads(text, object_pairs_hook=_object,
                      parse_constant=_constant)


def _finite_number(value):
    return (isinstance(value, (int, float))
            and not isinstance(value, bool) and math.isfinite(value))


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
        return _strict_json_loads(raw.decode("utf-8")), None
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
    if not _finite_number(value):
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
    elif not _finite_number(now):
        raise ValueError("now must be a finite epoch number")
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
    subjects = (inventory or {}).get("subjects")
    if not isinstance(subjects, list):
        return []
    return sorted({entry["subject"] for entry in subjects
                   if isinstance(entry, dict)
                   and _valid_subject_key(entry.get("subject"))})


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
            json.dump(payload, handle, indent=2, sort_keys=True,
                      allow_nan=False)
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
    report["complete"] = complete is True and not report["truncated"]
    report["status"] = "ok" if report["complete"] else "incomplete"
    if report["placeholders_added"] or not os.path.exists(path):
        _atomic_write_json(path, merged)
        report["written"] = True
    else:
        report["written"] = False
    return report



# ---------------------------------------------------------------------------
# M51 slice 1: refresh diff + stale placeholder pruning
# ---------------------------------------------------------------------------

def _subject_sources(inventory):
    """Map subject key -> sorted source labels, valid entries only."""
    result = {}
    entries = (inventory or {}).get("subjects")
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        if _valid_subject_key(entry.get("subject")) is None:
            continue
        sources = entry.get("sources")
        result[entry["subject"]] = sorted(
            label for label in sources if isinstance(label, str)) \
            if isinstance(sources, list) else []
    return result


def diff_inventories(previous, current):
    """Pure refresh diff between two inventory dicts. Read-only.

    ``removals_trusted`` is true only when ``current`` is complete:
    a subject missing from an incomplete sweep may simply be behind
    the source that failed, so its disappearance is reported but
    never trusted (and ``prune`` refuses to act on it).
    """
    prev = _subject_sources(previous)
    curr = _subject_sources(current)
    current_complete = (current or {}).get("complete") is True
    added = [{"subject": key, "sources": curr[key]}
             for key in sorted(curr.keys() - prev.keys())]
    removed = [{"subject": key, "sources": prev[key]}
               for key in sorted(prev.keys() - curr.keys())]
    kept = sorted(prev.keys() & curr.keys())
    source_changes = [
        {"subject": key, "previous_sources": prev[key],
         "current_sources": curr[key]}
        for key in kept if prev[key] != curr[key]]
    return {
        "schema": SCHEMA_DIFF,
        "previous_complete": (previous or {}).get("complete") is True,
        "current_complete": current_complete,
        "removals_trusted": current_complete,
        "added": added,
        "removed": removed,
        "kept": kept,
        "source_changes": source_changes,
        "counts": {"added": len(added), "removed": len(removed),
                   "kept": len(kept),
                   "source_changes": len(source_changes)},
    }


def _is_inventory_placeholder(entry):
    """True only for the exact placeholder shape merge writes.

    Extra fields mean the entry gained evidence (timestamp, status,
    metrics); it is then a real observation and never prunable (M92).
    """
    return (isinstance(entry, dict)
            and set(entry) == {"kind", "id", "placeholder", "source"}
            and entry.get("placeholder") is True
            and entry.get("source") == "guardian-inventory"
            and entry.get("kind") in KINDS
            and _valid_id(entry.get("id")) is not None)


def prune_placeholders(present_subjects, existing_payload, complete=True):
    """Drop stale inventory placeholders. Pure.

    A placeholder is stale only when its subject is absent from
    ``present_subjects`` AND the inventory behind that set is
    ``complete``; on an incomplete inventory nothing is removed and
    the report says why. Every non-placeholder entry is kept
    verbatim; subjects holding real observations but absent from the
    inventory are reported as orphaned, never deleted. Returns
    (payload, report).
    """
    if isinstance(existing_payload, dict):
        payload = dict(existing_payload)
        current = existing_payload.get("observations")
        current = list(current) if isinstance(current, list) else []
    elif isinstance(existing_payload, list):
        payload, current = {}, list(existing_payload)
    else:
        payload, current = {}, []
    present, invalid = set(), 0
    for key in present_subjects or []:
        if _valid_subject_key(key) is None:
            invalid += 1
        else:
            present.add(key)

    kept_entries, pruned, orphaned = [], [], set()
    placeholders_present = 0
    for entry in current:
        if _is_inventory_placeholder(entry):
            key = "%s:%s" % (entry["kind"], _valid_id(entry["id"]))
            if key in present:
                placeholders_present += 1
                kept_entries.append(entry)
            elif complete is True:
                pruned.append(key)
            else:
                kept_entries.append(entry)
            continue
        kept_entries.append(entry)
        if isinstance(entry, dict) and entry.get("kind") in KINDS:
            subject_id = _valid_id(entry.get("id"))
            if subject_id is not None:
                key = "%s:%s" % (entry["kind"], subject_id)
                if key not in present:
                    orphaned.add(key)
    payload["observations"] = kept_entries
    report = {
        "schema": SCHEMA_PRUNE,
        "complete": complete is True,
        "invalid_subjects": invalid,
        "present_subjects": len(present),
        "placeholders_kept": placeholders_present,
        "placeholders_pruned": len(pruned),
        "pruned_subjects": sorted(pruned),
        "orphaned_real_subjects": sorted(orphaned),
        "total_observations": len(kept_entries),
    }
    if complete is not True:
        report["refused"] = ("inventory incomplete: absence is not "
                             "trusted, nothing pruned")
    return payload, report


def _append_tombstones(path, subjects, now=None):
    """Append one JSONL tombstone per pruned subject. Returns count."""
    if not subjects:
        return 0
    if now is None:
        now = datetime.now(timezone.utc).timestamp()
    elif not _finite_number(now):
        raise ValueError("now must be a finite epoch number")
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    lines = "".join(json.dumps({
        "schema": SCHEMA_TOMBSTONE,
        "subject": key,
        "reason": "absent-from-complete-inventory",
        "pruned_at": now,
    }, sort_keys=True, allow_nan=False) + "\n" for key in subjects)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(lines)
    return len(subjects)


def prune_into_file(subjects, path, complete=True, dry_run=False,
                    ledger_path=None, now=None):
    """Prune stale placeholders from the observations file at ``path``.

    Same target-isolation rules as merge: a corrupt, oversized,
    non-regular, or wrong-shape target is left untouched. Writes
    atomically and only when a placeholder was actually removed, so
    an idempotent re-run (and every dry run / refusal) leaves the
    file byte-identical. Tombstones are appended only for removals
    that were actually written.
    """
    payload, error = _load_merge_target(path)
    if error is not None:
        return {"schema": SCHEMA_PRUNE, "status": "error",
                "error": error, "complete": False, "written": False,
                "placeholders_pruned": 0}
    if not os.path.exists(path):
        return {"schema": SCHEMA_PRUNE, "status": "error",
                "error": "missing", "complete": False, "written": False,
                "placeholders_pruned": 0}
    pruned_payload, report = prune_placeholders(subjects, payload,
                                                complete=complete)
    report["dry_run"] = bool(dry_run)
    report["written"] = False
    report["tombstones_appended"] = 0
    if complete is not True:
        report["status"] = "refused"
        return report
    report["status"] = "ok"
    if report["placeholders_pruned"] and not dry_run:
        _atomic_write_json(path, pruned_payload)
        report["written"] = True
        if ledger_path:
            report["tombstones_appended"] = _append_tombstones(
                ledger_path, report["pruned_subjects"], now=now)
    return report


# ---------------------------------------------------------------------------
# M51 slice 2: bounded periodic refresh (discover -> diff -> merge/prune)
# ---------------------------------------------------------------------------

def clamp_interval(value):
    """Seconds between refresh cycles, clamped (M49 collector pattern)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return DEFAULT_INTERVAL_S
    if value != value:  # NaN
        return DEFAULT_INTERVAL_S
    return min(max(float(value), 0.0), MAX_INTERVAL_S)


def clamp_max_cycles(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return DEFAULT_MAX_CYCLES
    if value != value:  # NaN
        return DEFAULT_MAX_CYCLES
    return min(max(int(value), 1), MAX_CYCLES)


def effective_cycle_count(interval, max_cycles):
    """Cycle count after interval/count/span clamps (always >= 1)."""
    interval = clamp_interval(interval)
    count = clamp_max_cycles(max_cycles)
    if interval > 0:
        span_cap = int(MAX_REFRESH_SPAN_S // interval) + 1
        count = min(count, span_cap)
    return count


def clamp_max_changes(value):
    """Total placeholders added + pruned allowed across one run."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return DEFAULT_MAX_CHANGES
    if value != value:  # NaN
        return DEFAULT_MAX_CHANGES
    return min(max(int(value), 0), MAX_CHANGES)


def clamp_budget_s(value):
    """Overall wall-clock budget for one refresh run, in seconds."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return DEFAULT_BUDGET_S
    if value != value:  # NaN
        return DEFAULT_BUDGET_S
    return min(max(float(value), 0.0), MAX_BUDGET_S)


def refresh_cycles(discover_fn, into_path, interval=DEFAULT_INTERVAL_S,
                   max_cycles=DEFAULT_MAX_CYCLES,
                   max_changes=DEFAULT_MAX_CHANGES,
                   budget_s=DEFAULT_BUDGET_S, dry_run=False,
                   ledger_path=None, inventory_out=None,
                   prev_inventory=None, sleep=None, clock=None, now=None):
    """Run bounded discover -> diff -> merge/prune cycles.

    ``discover_fn(cycle_index)`` returns one inventory dict per cycle
    (the CLI wires it to ``discover`` over the named sources; tests
    inject inventories). Each applied cycle merges placeholders for
    present subjects and prunes stale ones in a single atomic
    observations write; an incomplete cycle merges what it found but
    never prunes. Budgets are checked before a cycle is applied --
    change budget against the cycle's planned added + pruned, time
    budget against elapsed wall clock before cycles after the first
    -- so an over-budget cycle is reported and stopped, never
    half-applied. ``dry_run`` plans every cycle against the evolving
    in-memory payload and writes nothing (no observations, ledger,
    or inventory-out). Returns the refresh report; output carries no
    file paths.
    """
    interval = clamp_interval(interval)
    planned_cycles = effective_cycle_count(interval, max_cycles)
    max_changes = clamp_max_changes(max_changes)
    budget_s = clamp_budget_s(budget_s)
    sleep = sleep or time.sleep
    clock = clock or time.monotonic
    started = clock()

    payload, error = _load_merge_target(into_path)
    report = {
        "schema": SCHEMA_REFRESH,
        "status": "ok",
        "dry_run": bool(dry_run),
        "interval_s": interval,
        "max_cycles": clamp_max_cycles(max_cycles),
        "cycles_planned": planned_cycles,
        "max_changes": max_changes,
        "budget_s": budget_s,
        "cycles": [],
        "cycles_run": 0,
        "changes_applied": 0,
        "stopped_reason": None,
    }
    if error is not None:
        report["status"] = "error"
        report["error"] = error
        report["stopped_reason"] = "target_unreadable"
        return report

    previous = prev_inventory if isinstance(prev_inventory, dict) else {
        "schema": SCHEMA, "complete": True, "subjects": []}
    any_incomplete = False
    for index in range(planned_cycles):
        if index:
            if clock() - started >= budget_s:
                report["stopped_reason"] = "time_budget_exhausted"
                break
            sleep(interval)
            if clock() - started >= budget_s:
                report["stopped_reason"] = "time_budget_exhausted"
                break
        inventory = discover_fn(index)
        complete = (inventory or {}).get("complete") is True
        subjects = subject_keys(inventory)
        diff = diff_inventories(previous, inventory)
        merged, merge_report = merge_placeholders(subjects, payload)
        final, prune_report = prune_placeholders(
            subjects, merged, complete=complete)
        planned_changes = (merge_report["placeholders_added"]
                           + prune_report["placeholders_pruned"])
        cycle = {
            "cycle": index + 1,
            "complete": complete,
            "subjects": len(subjects),
            "diff": {
                "added": [entry["subject"] for entry in diff["added"]],
                "removed": [entry["subject"]
                            for entry in diff["removed"]],
                "kept": diff["counts"]["kept"],
                "removals_trusted": diff["removals_trusted"],
            },
            "placeholders_added": merge_report["placeholders_added"],
            "added_subjects": merge_report["added_subjects"],
            "placeholders_pruned": prune_report["placeholders_pruned"],
            "pruned_subjects": prune_report["pruned_subjects"],
            "orphaned_real_subjects":
                prune_report["orphaned_real_subjects"],
            "prune_status": "ok" if complete else "refused_incomplete",
            "written": False,
            "tombstones_appended": 0,
            "total_observations": prune_report["total_observations"],
        }
        if report["changes_applied"] + planned_changes > max_changes:
            cycle["applied"] = False
            report["cycles"].append(cycle)
            report["stopped_reason"] = "change_budget_exhausted"
            break
        cycle["applied"] = True
        if not complete:
            any_incomplete = True
        if not dry_run and (planned_changes
                            or not os.path.exists(into_path)):
            _atomic_write_json(into_path, final)
            cycle["written"] = True
            if ledger_path and prune_report["pruned_subjects"]:
                cycle["tombstones_appended"] = _append_tombstones(
                    ledger_path, prune_report["pruned_subjects"], now=now)
        if not dry_run and inventory_out:
            _atomic_write_json(inventory_out, inventory)
        payload = final
        previous = inventory
        report["changes_applied"] += planned_changes
        report["cycles"].append(cycle)
        report["cycles_run"] += 1

    if report["stopped_reason"] in ("change_budget_exhausted",
                                    "time_budget_exhausted"):
        report["status"] = "budget_exhausted"
    elif any_incomplete:
        report["status"] = "incomplete"
    return report


def validate_inventory(data):
    """Semantic validation of a persisted inventory (M92, #568).

    Returns an error reason or None. The ``complete`` flag guards
    deletion (prune) and trusted removals (diff), so anything
    semantically corrupt -- non-bool complete, malformed, duplicate
    or self-inconsistent subjects, completeness contradicting the
    file's own source reports / truncation flags -- is refused
    rather than truthiness-trusted. A merely incomplete inventory
    (complete false) is valid: it merges, and prune refuses on it.
    """
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        return "unexpected inventory format"
    if not isinstance(data.get("complete"), bool):
        return "corrupt inventory: complete is not a boolean"
    if "generated_at" in data and not _finite_number(data["generated_at"]):
        return "corrupt inventory: generated_at is not finite"
    subjects = data.get("subjects")
    if not isinstance(subjects, list):
        return "corrupt inventory: subjects is not a list"
    seen = set()
    for entry in subjects:
        if not isinstance(entry, dict):
            return "corrupt inventory: subject entry is not an object"
        parsed = _valid_subject_key(entry.get("subject"))
        if parsed is None:
            return "corrupt inventory: invalid subject key"
        if entry["subject"] in seen:
            return "corrupt inventory: duplicate subject"
        seen.add(entry["subject"])
        if "kind" in entry and entry["kind"] != parsed[0]:
            return "corrupt inventory: subject kind mismatch"
        if "id" in entry and entry["id"] != parsed[1]:
            return "corrupt inventory: subject id mismatch"
        if "health" in entry and entry["health"] != "unknown":
            return "corrupt inventory: subject health is not unknown"
        for field in ("namespaces", "sources"):
            if field in entry and (not isinstance(entry[field], list)
                                   or not all(isinstance(v, str)
                                              for v in entry[field])):
                return "corrupt inventory: subject %s malformed" % field
    if data["complete"]:
        for flag in ("sources_truncated", "subjects_truncated"):
            if data.get(flag) is True:
                return ("corrupt inventory: complete but %s" % flag)
        reports = data.get("sources")
        if reports is not None:
            if not isinstance(reports, list):
                return "corrupt inventory: sources is not a list"
            for report in reports:
                if not isinstance(report, dict) \
                        or report.get("status") != "ok":
                    return ("corrupt inventory: complete but a source "
                            "did not report ok")
    return None


def _load_inventory_file(path):
    """Load and shape-check an inventory JSON. (data, error)."""
    data, error = _read_json_file(path)
    if error is not None:
        return None, error
    error = validate_inventory(data)
    if error is not None:
        return None, error
    return data, None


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
        description="Multi-namespace guardian inventory discovery, "
                    "explicit placeholder merge/prune, and bounded "
                    "periodic refresh (M50/M51).")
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
    diff = sub.add_parser(
        "diff",
        help="read-only refresh diff between two inventory files")
    diff.add_argument("--prev", required=True,
                      help="previous inventory JSON from discover")
    diff.add_argument("--curr", required=True,
                      help="current inventory JSON from discover")
    prune = sub.add_parser(
        "prune",
        help="explicitly remove inventory placeholders whose subject "
             "is absent from a complete inventory (real observations "
             "are never removed; refuses on incomplete inventory)")
    _add_source_args(prune)
    prune.add_argument("--inventory",
                       help="inventory JSON from a previous discover run "
                            "(may be combined with sources)")
    prune.add_argument("--into", required=True,
                       help="observations JSON file to prune")
    prune.add_argument("--dry-run", action="store_true",
                       help="report what would be pruned, write nothing")
    prune.add_argument("--ledger",
                       help="append JSONL tombstones for pruned "
                            "placeholders to this file")
    refresh = sub.add_parser(
        "refresh",
        help="bounded periodic refresh: discover -> diff -> "
             "merge/prune cycles (no daemon; incomplete cycles "
             "never prune; budgets stop before applying)")
    _add_source_args(refresh)
    refresh.add_argument("--into", required=True,
                         help="observations JSON file to refresh "
                              "(created if absent)")
    refresh.add_argument("--prev",
                         help="previous inventory JSON for the first "
                              "cycle's diff (default: empty)")
    refresh.add_argument("--inventory-out",
                         help="write each applied cycle's inventory "
                              "JSON here (for the next run's --prev)")
    refresh.add_argument("--interval", type=float,
                         default=DEFAULT_INTERVAL_S,
                         help="seconds between cycles (clamped 0..3600)")
    refresh.add_argument("--max-cycles", type=int,
                         default=DEFAULT_MAX_CYCLES,
                         help="cycle count cap (clamped 1..1000; total "
                              "span also capped at 86400s)")
    refresh.add_argument("--max-changes", type=int,
                         default=DEFAULT_MAX_CHANGES,
                         help="total placeholders added + pruned cap "
                              "across the run (clamped 0..1000; "
                              "over-budget cycle is not applied)")
    refresh.add_argument("--budget-seconds", type=float,
                         default=DEFAULT_BUDGET_S,
                         help="overall wall-clock budget seconds "
                              "(clamped 0..86400)")
    refresh.add_argument("--dry-run", action="store_true",
                         help="report every cycle, write nothing")
    refresh.add_argument("--ledger",
                         help="append JSONL tombstones for pruned "
                              "placeholders to this file")
    args = parser.parse_args(argv)
    for field in ("now", "deadline"):
        value = getattr(args, field, None)
        if value is not None and not _finite_number(value):
            print(json.dumps(
                {"status": "error",
                 "error": "--%s must be a finite number" % field},
                sort_keys=True))
            return 2

    if args.command == "diff":
        previous, error = _load_inventory_file(args.prev)
        if error is None:
            current, error = _load_inventory_file(args.curr)
        if error is not None:
            print(json.dumps(
                {"schema": SCHEMA_DIFF, "status": "error",
                 "error": error}, sort_keys=True, allow_nan=False))
            return 2
        print(json.dumps(diff_inventories(previous, current),
                         indent=2, sort_keys=True, allow_nan=False))
        return 0

    sources = _sources_from_args(args)
    if args.command == "refresh":
        if not sources:
            parser.error("refresh needs at least one source")
        prev_inventory = None
        if args.prev:
            prev_inventory, error = _load_inventory_file(args.prev)
            if error is not None:
                print(json.dumps(
                    {"schema": SCHEMA_REFRESH, "status": "error",
                     "error": error, "cycles_run": 0}, sort_keys=True))
                return 2
        report = refresh_cycles(
            lambda _index: _discover_from_args(args, sources),
            args.into, interval=args.interval,
            max_cycles=args.max_cycles, max_changes=args.max_changes,
            budget_s=args.budget_seconds, dry_run=args.dry_run,
            ledger_path=args.ledger, inventory_out=args.inventory_out,
            prev_inventory=prev_inventory, now=args.now)
        print(json.dumps(report, sort_keys=True, allow_nan=False))
        return 0 if report["status"] == "ok" else 2
    if args.command == "discover":
        if not sources:
            parser.error("discover needs at least one source")
        inventory = _discover_from_args(args, sources)
        text = json.dumps(inventory, indent=2, sort_keys=True,
                          allow_nan=False) + "\n"
        if args.out:
            with open(args.out, "w", encoding="utf-8") as handle:
                handle.write(text)
            print(json.dumps({"complete": inventory["complete"],
                              "subjects": len(inventory["subjects"]),
                              "counts": inventory["counts"]},
                             sort_keys=True, allow_nan=False))
        else:
            sys.stdout.write(text)
        return 0

    # merge / prune: the only writing paths, explicit commands only.
    schema = SCHEMA_MERGE if args.command == "merge" else SCHEMA_PRUNE
    subjects, complete = [], True
    if args.inventory:
        data, error = _load_inventory_file(args.inventory)
        if error is not None:
            report = {"schema": schema, "status": "error",
                      "error": error,
                      "complete": False, "written": False}
            if args.command == "merge":
                report["placeholders_added"] = 0
            else:
                report["placeholders_pruned"] = 0
            print(json.dumps(report, sort_keys=True, allow_nan=False))
            return 2
        subjects.extend(subject_keys(data))
        complete = complete and data.get("complete") is True
    if sources:
        inventory = _discover_from_args(args, sources)
        subjects.extend(subject_keys(inventory))
        complete = complete and inventory["complete"]
    if not args.inventory and not sources:
        parser.error("%s needs --inventory and/or at least one source"
                     % args.command)
    if args.command == "merge":
        report = merge_into_file(subjects, args.into, complete=complete)
    else:
        report = prune_into_file(subjects, args.into, complete=complete,
                                 dry_run=args.dry_run,
                                 ledger_path=args.ledger,
                                 now=args.now)
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 2 if report["status"] in ("error", "refused") else 0

if __name__ == "__main__":
    sys.exit(main())
