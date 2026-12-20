#!/usr/bin/env python3
"""Guardian stage 14: failure fingerprint registry (M55, #382/#383).

The guardian re-decides the same failure every poll cycle. Without a
durable fingerprint registry, any downstream alerting or (optional,
slice 2) LLM diagnosis would re-fire on every poll -- a notification
storm. This module consumes admission decisions and maintains a
persistent registry of *failure fingerprints* so each distinct
failure is registered once per episode:

- Input: admission decision JSON as produced by
  ``bin/guardian_admission.py`` (``guardian-admission/1``: ``subject``,
  ``decision`` allow/pause_new, ``effective_state``/``snapshot_state``,
  ``reasons`` list). A single decision object, a list of decisions, or
  a cycle report object carrying a ``decisions`` list (the
  ``guardian_cycle.py`` report shape, whose entries carry ``reason``
  plus ``reasons``) are all accepted.
- Only ``pause_new`` subjects are registered. ``allow`` subjects are
  never registered; an ``allow`` for a subject with unresolved
  entries marks them ``resolved`` and closes the episode. If a
  subject appears as both pause_new and allow in one scan, the pause
  wins (fail-closed) and nothing resolves.
- Fingerprint: ``sha256(subject + state + normalized_reason)``
  truncated to 16 hex chars. ``state`` is the decision's
  ``effective_state`` (falling back to ``snapshot_state``, then
  ``unknown``). Reason normalization (the stability contract):
  lower-cased, every run of digits (with optional decimal part)
  collapsed to ``#``, whitespace collapsed, truncated. So volatile
  details -- ages, counts, thresholds, cooldown timestamps embedded
  in admission reasons -- do not mint a new fingerprint each poll,
  while a genuinely different failure mode (different words) does.
- Registry: one JSON file, written atomically (temp file in the same
  directory + ``os.replace`` + fsync, the guardian_cycle pattern).
  Each entry records fingerprint/subject/state/reason (normalized)/
  first_seen/last_seen/seen_count/episode/status
  (unresolved/resolved)/resolved_at plus a ``diagnosis`` placeholder
  (``status: pending``) that slice 2's one-shot hook fills in.
  ``seen_count`` and ``first_seen`` are per-episode: a resolved
  fingerprint that reappears starts ``episode + 1`` with
  ``seen_count`` reset to 1 and a fresh ``pending`` diagnosis.
- Guardrails: a corrupt or unreadable registry fails loud (exit 2)
  and is never silently rebuilt or overwritten -- losing the
  registry would re-fire every diagnosis. Input is bounded
  (subject count cap, field truncation); malformed decision entries
  are counted and skipped, never fatal. Decisions are only read:
  nothing here clears a manual drain, kills in-flight work, or
  changes an admission decision.

Exit codes: 0 scan completed (pause_new entries are a valid
outcome), 2 usage error / unreadable or corrupt decisions or
registry file.

Stdlib only, opt-in, no network, no LLM. No existing subcommand
signature, CLI name, bin path, ``OPENSWARM_*`` variable or SKILL
contract changes; this is a new standalone entry.
"""

import argparse
import hashlib
import json
import math
import os
import re
import sys
import tempfile
from datetime import datetime, timezone

SCHEMA_REGISTRY = "guardian-fingerprint-registry/1"
SCHEMA_SCAN = "guardian-fingerprint-scan/1"

MAX_SUBJECTS = 1000
MAX_SUBJECT_LEN = 200
MAX_STATE_LEN = 50
MAX_REASON_LEN = 500
FINGERPRINT_LEN = 16

_DIGITS = re.compile(r"\d+(?:\.\d+)?")
_WHITESPACE = re.compile(r"\s+")


class RegistryError(ValueError):
    """Registry file exists but is corrupt/unreadable: fail loud."""


def normalize_reason(reason):
    """Normalize a reason (str or list of str) for fingerprinting.

    Lower-case, digit runs (ages/counts/thresholds/timestamps) become
    ``#``, whitespace collapses, result truncated to MAX_REASON_LEN.
    """
    if isinstance(reason, (list, tuple)):
        text = "; ".join(str(part) for part in reason[:10])
    elif reason is None:
        text = ""
    else:
        text = str(reason)
    text = _DIGITS.sub("#", text.lower())
    text = _WHITESPACE.sub(" ", text).strip()
    return text[:MAX_REASON_LEN]


def fingerprint_for(subject, state, reason):
    """Stable 16-hex fingerprint for subject+state+normalized reason."""
    material = "\x00".join((
        str(subject)[:MAX_SUBJECT_LEN],
        str(state or "unknown").strip().lower()[:MAX_STATE_LEN],
        normalize_reason(reason),
    ))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[
        :FINGERPRINT_LEN]


def _decision_entries(payload):
    """Decision dicts from a single/list/cycle-report payload.

    Returns (entries, malformed_count). Entries beyond MAX_SUBJECTS
    count as malformed (bounded input, never silently processed).
    """
    if isinstance(payload, dict) and isinstance(
            payload.get("decisions"), list):
        raw = payload["decisions"]
    elif isinstance(payload, list):
        raw = payload
    elif isinstance(payload, dict):
        raw = [payload]
    else:
        return [], 1
    malformed = max(0, len(raw) - MAX_SUBJECTS)
    return raw[:MAX_SUBJECTS], malformed


def _parse_decision(entry):
    """(subject, decision, state, reason) or None if malformed."""
    if not isinstance(entry, dict):
        return None
    subject = entry.get("subject")
    decision = entry.get("decision")
    if not isinstance(subject, str) or not subject.strip():
        return None
    if decision not in ("allow", "pause_new"):
        return None
    state = entry.get("effective_state") or entry.get("snapshot_state") \
        or "unknown"
    if not isinstance(state, str) or not state.strip():
        state = "unknown"
    reasons = entry.get("reasons")
    if isinstance(reasons, list) and reasons:
        reason = reasons
    else:
        reason = entry.get("reason") or ""
    return (subject.strip()[:MAX_SUBJECT_LEN], decision,
            state.strip().lower()[:MAX_STATE_LEN], reason)


def _fresh_diagnosis():
    return {"status": "pending", "ran_at": None, "exit_code": None,
            "digest": None}


def empty_registry():
    return {"schema": SCHEMA_REGISTRY, "entries": {}}


def load_registry(path):
    """Load the registry; missing file is empty, corrupt raises.

    A corrupt registry must never be silently rebuilt: that would
    forget every unresolved fingerprint and re-fire downstream
    diagnosis/alerting for failures already seen.
    """
    if not os.path.exists(path):
        return empty_registry()
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as error:
        raise RegistryError(
            "fingerprint registry is unreadable/corrupt (%s); "
            "refusing to overwrite it" % error)
    if not isinstance(data, dict) \
            or data.get("schema") != SCHEMA_REGISTRY \
            or not isinstance(data.get("entries"), dict):
        raise RegistryError(
            "fingerprint registry has an unexpected shape/schema; "
            "refusing to overwrite it")
    for fingerprint, entry in data["entries"].items():
        if not isinstance(entry, dict) \
                or entry.get("fingerprint") != fingerprint \
                or entry.get("status") not in ("unresolved", "resolved"):
            raise RegistryError(
                "fingerprint registry entry %r is malformed; "
                "refusing to overwrite it" % fingerprint)
    return data


def atomic_write_json(path, payload):
    """Temp file in the same directory + os.replace; no half files."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory,
                               prefix=".guardian-fingerprint-",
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


def scan(payload, registry, now=None):
    """Apply one poll of decisions to ``registry`` (mutated in place).

    Returns the scan summary dict. Pure apart from the registry
    mutation: no I/O. ``now`` is epoch seconds (injectable).
    """
    if now is None:
        now = datetime.now(timezone.utc).timestamp()
    entries = registry.setdefault("entries", {})
    raw, malformed = _decision_entries(payload)

    pauses = {}   # fingerprint -> (subject, state, normalized reason)
    allows = set()
    pause_count = 0
    allow_count = 0
    for entry in raw:
        parsed = _parse_decision(entry)
        if parsed is None:
            malformed += 1
            continue
        subject, decision, state, reason = parsed
        if decision == "pause_new":
            pause_count += 1
            fingerprint = fingerprint_for(subject, state, reason)
            pauses.setdefault(
                fingerprint,
                (subject, state, normalize_reason(reason)))
        else:
            allow_count += 1
            allows.add(subject)
    paused_subjects = {subject for subject, _s, _r in pauses.values()}
    # A subject paused and allowed in the same scan stays paused.
    allows -= paused_subjects

    new, repeat, resolved = [], [], []
    for fingerprint, (subject, state, reason) in sorted(pauses.items()):
        existing = entries.get(fingerprint)
        if existing is None:
            entries[fingerprint] = {
                "fingerprint": fingerprint,
                "subject": subject,
                "state": state,
                "reason": reason,
                "first_seen": now,
                "last_seen": now,
                "seen_count": 1,
                "episode": 1,
                "status": "unresolved",
                "resolved_at": None,
                "diagnosis": _fresh_diagnosis(),
            }
            new.append(fingerprint)
        elif existing["status"] == "resolved":
            existing.update({
                "subject": subject,
                "state": state,
                "reason": reason,
                "first_seen": now,
                "last_seen": now,
                "seen_count": 1,
                "episode": int(existing.get("episode") or 1) + 1,
                "status": "unresolved",
                "resolved_at": None,
                "diagnosis": _fresh_diagnosis(),
            })
            new.append(fingerprint)
        else:
            existing["last_seen"] = now
            existing["seen_count"] = \
                int(existing.get("seen_count") or 0) + 1
            repeat.append(fingerprint)

    for fingerprint, entry in sorted(entries.items()):
        if entry["status"] == "unresolved" \
                and entry.get("subject") in allows:
            entry["status"] = "resolved"
            entry["resolved_at"] = now
            resolved.append(fingerprint)

    return {
        "schema": SCHEMA_SCAN,
        "scanned_at": now,
        "counts": {
            "decisions": pause_count + allow_count,
            "pause_new": pause_count,
            "allow": allow_count,
            "new": len(new),
            "repeat": len(repeat),
            "resolved": len(resolved),
            "malformed": malformed,
            "unresolved_total": sum(
                1 for e in entries.values()
                if e["status"] == "unresolved"),
        },
        "new": new,
        "repeat": repeat,
        "resolved": resolved,
    }


def scan_files(decisions_path, registry_path, now=None):
    """Load decisions + registry, scan, persist registry atomically.

    Raises RegistryError / ValueError / OSError without writing
    anything when either input is unreadable or corrupt.
    """
    with open(decisions_path, encoding="utf-8") as handle:
        payload = json.load(handle)
    registry = load_registry(registry_path)
    summary = scan(payload, registry, now=now)
    atomic_write_json(registry_path, registry)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="guardian_fingerprint",
        description="Guardian failure fingerprint registry (M55): "
                    "register pause_new admission decisions once per "
                    "episode, resolve on allow. Exit 0 scan done, "
                    "2 unreadable/corrupt input (registry never "
                    "overwritten).")
    sub = parser.add_subparsers(dest="command", required=True)
    scan_cmd = sub.add_parser(
        "scan", help="apply one poll of admission decisions")
    scan_cmd.add_argument("--decisions", required=True,
                          help="admission decision JSON: one decision, "
                               "a list, or a cycle report with a "
                               "decisions list")
    scan_cmd.add_argument("--registry", required=True,
                          help="fingerprint registry JSON "
                               "(created if absent, never silently "
                               "rebuilt if corrupt)")
    scan_cmd.add_argument("--now", type=float,
                          help="epoch seconds override "
                               "(testing/replay)")
    args = parser.parse_args(argv)

    if args.now is not None and not math.isfinite(args.now):
        print("guardian_fingerprint: --now must be finite",
              file=sys.stderr)
        return 2
    try:
        summary = scan_files(args.decisions, args.registry, now=args.now)
    except (RegistryError, OSError, ValueError) as error:
        print("guardian_fingerprint: %s" % error, file=sys.stderr)
        return 2
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
