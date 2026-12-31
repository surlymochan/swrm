#!/usr/bin/env python3
"""Guardian stage 25: recovery ledger audit and orphan
reconciliation (M66, #437).

M65 made a crashed executor leave a truthful ledger -- a
``plan_consumed`` marker, a started/result pair per finished hook,
and one orphan ``action_started`` whose outcome is uncertain --
while planned actions that never started leave no row at all.
Until now nothing could answer the operator's next questions
without hand-grepping JSONL: which action is uncertain, how long
is it still cooling down, which planned actions never started,
and is the ledger itself intact (corrupt lines, duplicate plan
consumption, results with no started row)? A corrupt line makes
the executor fail closed with a single line number and no view
of the rest of the ledger.

This tool is that read-only reconciliation:

- Parses the whole ledger; corrupt lines (non-JSON / non-object)
  are collected with line numbers and parsing continues, so one
  bad line does not hide the state of every other row. The one
  exception is the M81 torn final line (unterminated,
  unparsable): the expected artifact of a crashed write-ahead
  append, dropped and counted as ``counts.torn_tail_dropped``
  (live tail plus any checkpoint cumulative, surfaced only
  when present) instead of reported corrupt forever; an orphan
  left by a torn result row remains a finding. Terminated or
  mid-ledger corruption is still collected as corrupt.
- Pairs ``action_started`` rows with result rows
  (``executed`` / ``failed`` / ``timeout``) FIFO by
  ``(plan_fingerprint, fingerprint)``; unmatched started rows are
  orphans, reported with subject, action, fingerprints, age and,
  when ``--cooldown-s`` is given, ``cooldown_until`` /
  ``still_cooling``. An orphan means the hook may or may not
  have run; this tool never resolves one and never writes a
  fabricated result row -- that decision stays with the operator.
- Classifies anomalies: duplicate ``plan_consumed`` for one plan,
  a consumed plan with no other rows (crash between the marker
  and the first started row), unknown ``result`` values, rows
  missing the fields their type requires, timestamps going
  backwards, and result rows with no started row. Pre-M65 legacy
  result rows are not false positives: a result row older than
  the ledger's first ``action_started`` (or any result row in a
  ledger with no started rows at all) is counted as legacy.
- With ``--plan``, cross-checks one minted plan against the
  ledger: per planned action ``executed`` / ``failed`` /
  ``timeout`` / ``rejected`` / ``orphan_started`` /
  ``never_started`` (the M65 crash case: planned, no row at
  all), whether the plan's consumption marker is present, and
  ledger actions for that plan that are not in the plan.

Read-only: no ledger rows are written, no hooks run, nothing is
retried or resolved. The snapshot is read under the M64 ledger
lock (bounded ``--lock-timeout-seconds``) so a concurrent
executor's append cannot tear the read; like ``--dry-run`` this
may create the ``<ledger>.lock`` sidecar. A missing ledger is a
clean empty audit with ``ledger_exists: false`` (no directories
or lock files are created for it). Exit codes: 0 clean, 1
findings (orphans, corrupt lines, anomalies, or -- with
``--plan`` -- never-started / extra actions), 2 usage or I/O
error including lock timeout.

Stdlib only, no network, no LLM. New standalone entry like the
planner and executor; no existing subcommand signature, CLI
name, bin path, ``OPENSWARM_*`` variable or SKILL contract
changes. Since M67 (#442/#443) the supervision loop can run
this audit in process each cycle via the opt-in
``guardian_cycle --recovery-audit-ledger`` stage (findings are
visibility only); it still never invokes the executor.

M91 (stage 50): ledger rows, the cross-checked plan and ``--now``
are semantically validated. A corrupt row (unhashable or mistyped
identity, typo action, uncolonised/padded subject, negative or
huge ``executed_at``, wrong schema, mistyped duration/exit/work
item/argv) is a ``malformed_row`` finding and never pairs, counts
as consumed, or hides as legacy; strict JSON parsing makes
duplicate keys and NaN/Infinity tokens corrupt lines, and the
report is strict JSON out. Malformed plan actions and a malformed
``--now`` fail loud (exit 2) instead of a false clean.
"""

import argparse
import collections
import json
import math
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import guardian_recovery as planner  # noqa: E402
import guardian_recovery_exec as executor  # noqa: E402

SCHEMA = "guardian-recovery-audit/1"
RESULT_RESULTS = ("executed", "failed", "timeout")
KNOWN_RESULTS = RESULT_RESULTS + (
    "rejected", "plan_consumed", "action_started",
    executor.CHECKPOINT_RESULT)
PREVIEW_CHARS = 80
MAX_EPOCH = 253402300799.0  # 9999-12-31; beyond is corruption
FUTURE_SKEW_S = 366 * 86400.0
MAX_FINGERPRINT_LEN = 256


def _is_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, int):
        return abs(value) <= MAX_EPOCH
    return math.isfinite(value) and abs(value) <= MAX_EPOCH


def _valid_ts(value):
    return _is_number(value) and 0 <= value <= MAX_EPOCH


def _valid_subject(value):
    return planner._clean_id(value) is not None \
        and ":" in value and all(value.split(":", 1)) \
        and not any(ch.isspace() for ch in value)


def _valid_fingerprint(value):
    return isinstance(value, str) and bool(value) \
        and value == value.strip() \
        and len(value) <= MAX_FINGERPRINT_LEN


def _strict_loads(text):
    """JSON with duplicate keys and NaN/Infinity rejected."""
    def no_dupes(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError("duplicate key %r" % key)
            obj[key] = value
        return obj

    def no_constant(name):
        raise ValueError("non-strict JSON token %s" % name)

    return json.loads(text, object_pairs_hook=no_dupes,
                      parse_constant=no_constant)


def _row_problems(row):
    """Semantically corrupt field names on one plain ledger row.

    Identity/time fields the executor writes are validated in
    full for started/result rows; rejected rows legitimately
    carry the refused (possibly bogus-action) values sanitized
    to str-or-None by the executor, so only types are checked
    there. Absent schema is legacy; a wrong schema is corrupt.
    """
    problems = []
    result = row.get("result")
    if "schema" in row and row["schema"] != executor.LEDGER_SCHEMA:
        problems.append("schema")
    if row.get("executed_at") is not None \
            and not _valid_ts(row.get("executed_at")):
        problems.append("executed_at")
    if result in ("action_started",) + RESULT_RESULTS:
        if row.get("action") not in planner.ACTIONS:
            problems.append("action")
        if not _valid_subject(row.get("subject")):
            problems.append("subject")
        if not _valid_fingerprint(row.get("fingerprint")):
            problems.append("fingerprint")
    elif result == "rejected":
        for field in ("action", "subject", "fingerprint"):
            value = row.get(field)
            if value is not None and not isinstance(value, str):
                problems.append(field)
    elif result == "plan_consumed":
        for field in ("action", "subject", "fingerprint"):
            if row.get(field) is not None:
                problems.append(field)
    pfp = row.get("plan_fingerprint")
    if pfp is not None and not _valid_fingerprint(pfp):
        problems.append("plan_fingerprint")
    if "duration_s" in row and not (
            _is_number(row["duration_s"]) and row["duration_s"] >= 0):
        problems.append("duration_s")
    exit_code = row.get("exit_code")
    if exit_code is not None and not (
            isinstance(exit_code, int)
            and not isinstance(exit_code, bool)
            and abs(exit_code) <= 4096):
        problems.append("exit_code")
    work_item = row.get("work_item")
    if work_item is not None and planner._clean_id(work_item) is None:
        problems.append("work_item")
    if "argv" in row and not (
            isinstance(row["argv"], list)
            and all(isinstance(arg, str) for arg in row["argv"])):
        problems.append("argv")
    if "reason" in row and not isinstance(row["reason"], str):
        problems.append("reason")
    return problems


def _parse_ledger(ledger_path):
    """(rows, corrupt, blank_lines, torn_tail_dropped).

    Rows carry ``_line`` numbers. Corrupt lines are collected,
    never raised: reporting the rest of the ledger is the point
    of the audit (the executor still fails closed on the same
    file). The M81 torn final line is not corrupt: it is
    dropped and counted, matching the executor's read path.
    """
    rows = []
    corrupt = []
    blank = 0
    torn = 0
    with open(ledger_path, "rb") as handle:
        raw = handle.read()
    if not raw:
        return rows, corrupt, blank, torn
    terminated = raw.endswith(b"\n")
    lines = raw.split(b"\n")
    if terminated:
        lines.pop()  # split artifact after the final newline
    for lineno, raw_line in enumerate(lines, 1):
        line = raw_line.strip()
        if not line:
            blank += 1
            continue
        try:
            entry = _strict_loads(line.decode("utf-8"))
        except ValueError:
            if lineno == len(lines) and not terminated:
                torn = 1
            else:
                corrupt.append({
                    "line": lineno, "kind": "not_json",
                    "preview": line.decode(
                        "utf-8", "replace")[:PREVIEW_CHARS]})
            continue
        if not isinstance(entry, dict):
            if lineno == len(lines) and not terminated:
                torn = 1
            else:
                corrupt.append({
                    "line": lineno, "kind": "not_object",
                    "preview": line.decode(
                        "utf-8", "replace")[:PREVIEW_CHARS]})
            continue
        entry = dict(entry)
        entry["_line"] = lineno
        rows.append(entry)
    return rows, corrupt, blank, torn


def _safe_ref_value(value):
    if isinstance(value, str) or value is None \
            or isinstance(value, bool):
        return value
    if _is_number(value):
        return value
    return None


def _row_ref(row):
    return {"line": row["_line"],
            "result": _safe_ref_value(row.get("result")),
            "action": _safe_ref_value(row.get("action")),
            "subject": _safe_ref_value(row.get("subject")),
            "fingerprint": _safe_ref_value(row.get("fingerprint")),
            "plan_fingerprint": _safe_ref_value(
                row.get("plan_fingerprint")),
            "executed_at": _safe_ref_value(row.get("executed_at"))}


def audit_rows(rows, corrupt, blank_lines, now, cooldown_s=None,
               plan=None, torn_tail_dropped=0):
    """Reconcile parsed ledger rows. Pure; no I/O.

    M73 ``ledger_checkpoint`` rows merge their pruned-prefix
    aggregate with the retained tail; plain rows are reported
    by logical line number (checkpoint pruned rows counted),
    so the report reproduces the unpruned ledger's counts,
    orphans, anomalies and plan check. Without a checkpoint
    the report is exactly pre-M73.
    """
    if not _valid_ts(now):
        raise ValueError("now must be a finite epoch >= 0")
    seeds = []
    plain = []
    malformed = []
    counter = 0
    for row in rows:
        if row.get("result") == executor.CHECKPOINT_RESULT:
            try:
                seed = executor._checkpoint_seed(row)
            except ValueError:
                malformed.append({
                    "line": row["_line"],
                    "result": executor.CHECKPOINT_RESULT,
                    "action": None, "subject": None,
                    "fingerprint": None, "plan_fingerprint": None,
                    "executed_at": None,
                    "kind": "malformed_checkpoint"})
                continue
            seeds.append(seed)
            counter += seed["pruned_rows"]
        else:
            counter += 1
            row = dict(row)
            row["_line"] = counter
            plain.append(row)
    seed = executor._merge_seeds(seeds)
    has_checkpoint = bool(seeds or malformed)

    anomalies = list(seed["anomalies"]) + malformed
    counts = collections.Counter(seed["by_result"])
    first_started_at = seed["first_started_at"]
    # M91: semantically corrupt rows are findings and take no
    # part in pairing, consumption or legacy classification.
    problems_by_line = {}
    for row in plain:
        problems = _row_problems(row)
        if problems:
            problems_by_line[row["_line"]] = problems
    any_started = first_started_at is not None or bool(
        seed["pending_started"]) or any(
            row.get("result") == "action_started" for row in plain)
    for row in plain:
        result = row.get("result")
        counts[result if isinstance(result, str)
               else "<missing>"] += 1
        if result == "action_started" \
                and row["_line"] not in problems_by_line \
                and _valid_ts(row.get("executed_at")):
            ts = float(row["executed_at"])
            if first_started_at is None or ts < first_started_at:
                first_started_at = ts

    # Field-shape and ordering anomalies.
    previous_ts = seed["last_executed_at"]
    for row in plain:
        result = row.get("result")
        ts = row.get("executed_at")
        if result not in KNOWN_RESULTS:
            anomalies.append(dict(_row_ref(row), kind="unknown_result"))
        problems = problems_by_line.get(row["_line"])
        if problems:
            anomalies.append(dict(
                _row_ref(row), kind="malformed_row",
                fields=problems))
        if not _valid_ts(ts):
            if "executed_at" not in (problems or []):
                anomalies.append(
                    dict(_row_ref(row), kind="missing_executed_at"))
        else:
            if float(ts) > now + FUTURE_SKEW_S:
                anomalies.append(dict(
                    _row_ref(row), kind="future_executed_at"))
            if previous_ts is not None and float(ts) < previous_ts:
                anomalies.append(dict(
                    _row_ref(row), kind="timestamp_regression",
                    previous_executed_at=previous_ts))
            previous_ts = float(ts)
        if result in ("action_started",) + RESULT_RESULTS + ("rejected",) \
                and not problems:
            if not row.get("fingerprint") or not row.get("subject") \
                    or not row.get("action"):
                anomalies.append(
                    dict(_row_ref(row), kind="missing_action_fields"))
        if result == "plan_consumed" \
                and not _valid_fingerprint(row.get("plan_fingerprint")) \
                and not problems:
            anomalies.append(
                dict(_row_ref(row), kind="missing_plan_fingerprint"))

    # Plan consumption markers.
    consumed = {pfp: info["line"]
                for pfp, info in seed["consumed"].items()}
    rows_by_plan = collections.Counter(seed["plan_row_counts"])
    for row in plain:
        if row["_line"] in problems_by_line:
            continue
        pfp = row.get("plan_fingerprint")
        if _valid_fingerprint(pfp):
            rows_by_plan[pfp] += 1
        if row.get("result") == "plan_consumed" \
                and _valid_fingerprint(pfp):
            if pfp in consumed:
                anomalies.append(dict(
                    _row_ref(row), kind="duplicate_plan_consumed",
                    first_line=consumed[pfp]))
            else:
                consumed[pfp] = row["_line"]
    for pfp, line in sorted(consumed.items()):
        if rows_by_plan[pfp] == 1:
            anomalies.append({
                "line": line, "result": "plan_consumed", "action": None,
                "subject": None, "fingerprint": None,
                "plan_fingerprint": pfp, "executed_at": None,
                "kind": "consumed_without_actions"})

    # FIFO pairing of started -> result by (plan, action) identity,
    # seeded with the checkpoint's pending started rows so a
    # result retained in the tail still pairs across the cut.
    pending = collections.defaultdict(collections.deque)
    for ref in seed["pending_started"]:
        pending[(ref.get("plan_fingerprint"),
                 ref.get("fingerprint"))].append(
                     dict(ref, _line=ref["line"]))
    legacy_results = 0
    for ref in seed["legacy_results"]:
        ts = ref.get("executed_at")
        if first_started_at is None or (
                _is_number(ts) and float(ts) < first_started_at):
            legacy_results += 1
        else:
            anomalies.append(dict(
                ref, kind="result_without_started"))
    paired = seed["paired_results"]
    for row in plain:
        if row["_line"] in problems_by_line:
            continue
        result = row.get("result")
        key = (row.get("plan_fingerprint"), row.get("fingerprint"))
        if result == "action_started":
            pending[key].append(row)
        elif result in RESULT_RESULTS:
            if pending.get(key):
                pending[key].popleft()
                paired += 1
            elif not any_started or (
                    first_started_at is not None
                    and _valid_ts(row.get("executed_at"))
                    and float(row["executed_at"]) < first_started_at):
                # Legacy only when provably pre-M65: no started
                # row exists, or this result predates the first
                # valid started row. A corrupt started row must
                # not launder a result into legacy.
                legacy_results += 1
            else:
                anomalies.append(
                    dict(_row_ref(row), kind="result_without_started"))

    orphans = []
    for queue in pending.values():
        for row in queue:
            started_at = row.get("executed_at")
            if "line" in row:  # checkpoint pending ref
                # Checkpoint pending ref: already a row ref.
                orphan = {k: row.get(k) for k in (
                    "line", "result", "action", "subject",
                    "fingerprint", "plan_fingerprint",
                    "executed_at")}
                argv = row.get("argv")
                orphan["argv"] = argv if isinstance(argv, list) \
                    and all(isinstance(a, str) for a in argv) else None
            else:
                orphan = dict(_row_ref(row), argv=row.get("argv")
                              if isinstance(row.get("argv"), list)
                              else None)
            orphan["started_at"] = started_at
            orphan["age_s"] = round(now - float(started_at), 3) \
                if _is_number(started_at) else None
            if cooldown_s is not None and _is_number(started_at):
                until = float(started_at) + cooldown_s
                orphan["cooldown_until"] = until
                orphan["still_cooling"] = now < until
            orphan["note"] = ("hook may or may not have run; outcome "
                              "uncertain, not auto-resolved")
            orphans.append(orphan)
    orphans.sort(key=lambda item: item["line"])

    report_counts = {
        "rows": seed["pruned_rows"] + len(plain),
        "blank_lines": blank_lines + seed["blank_lines"],
        "corrupt_lines": len(corrupt),
        "by_result": dict(sorted(counts.items())),
        "plans_consumed": len(consumed),
        "paired_results": paired,
        "legacy_results": legacy_results,
        "orphans": len(orphans),
        "anomalies": len(anomalies)}
    if has_checkpoint:
        report_counts["pruned_rows"] = seed["pruned_rows"]
        report_counts["expired_consumed_plans"] = \
            seed["expired_consumed_plans"]
        report_counts["expired_plans"] = seed["expired_plans"]
        # M74 state-horizon expiries are surfaced, never
        # silent: retained detail plus these counts
        # reproduces the unexpired totals.
        if seed["cooldown_horizon_s"] is not None:
            report_counts["cooldown_horizon_s"] = \
                seed["cooldown_horizon_s"]
        for field in ("expired_cooldown_fingerprints",
                      "expired_orphans", "expired_anomalies",
                      "expired_legacy_results",
                      "expired_plan_refs"):
            if seed[field]:
                report_counts[field] = seed[field]
        if seed["expired_legacy_results"]:
            report_counts["legacy_results"] += \
                seed["expired_legacy_results"]
    # M81: live torn tail plus checkpoint cumulative, surfaced
    # only when present so clean reports are shape-identical.
    torn_total = seed["torn_tail_dropped"] + torn_tail_dropped
    if torn_total:
        report_counts["torn_tail_dropped"] = torn_total
    if problems_by_line:
        report_counts["malformed_rows"] = len(problems_by_line)
    report = {
        "schema": SCHEMA,
        "generated_at": now,
        "counts": report_counts,
        "corrupt": corrupt,
        "orphans": orphans,
        "anomalies": anomalies,
    }

    if plan is not None:
        report["plan_check"] = _plan_check(plain, plan, orphans, seed)
    findings = bool(corrupt or orphans or anomalies) or (
        plan is not None and (
            report["plan_check"]["never_started"]
            or report["plan_check"]["extra_actions"]
            or report["plan_check"]["missing_consumption_marker"]))
    report["clean"] = not findings
    return report


def _plan_check(rows, plan, orphans, seed=None):
    """Cross-check one minted plan against ledger rows for it.

    With an M73 checkpoint ``seed``, pruned rows for the plan
    merge from the checkpoint's retained references, so the
    check stays exact inside the retention horizon.
    """
    if not isinstance(plan, dict) or plan.get("schema") != planner.SCHEMA:
        raise ValueError("plan schema must be %r" % planner.SCHEMA)
    actions = plan.get("actions")
    if not isinstance(actions, list):
        raise ValueError("plan actions must be a list")
    if len(actions) > executor.MAX_PLAN_ACTIONS:
        raise ValueError("plan actions exceed cap %d"
                         % executor.MAX_PLAN_ACTIONS)
    if "generated_at" in plan and not _valid_ts(plan["generated_at"]):
        raise ValueError("plan generated_at malformed")
    for entry in actions:
        if not isinstance(entry, dict) \
                or not _valid_subject(entry.get("subject")) \
                or entry.get("action") not in planner.ACTIONS \
                or not _valid_fingerprint(entry.get("fingerprint")):
            raise ValueError("plan action malformed: %r" % (entry,))
    pfp = executor.plan_fingerprint(plan)
    orphan_lines = {orphan["line"] for orphan in orphans}
    # Multiset of this plan's ledger rows by action fingerprint.
    by_fingerprint = collections.defaultdict(list)
    plan_consumed = bool(seed and pfp in seed["consumed"])
    if seed:
        for ref in seed["pruned_plans"].get(pfp, []):
            by_fingerprint[ref.get("fingerprint")].append(
                dict(ref, _line=ref["line"]))
    for row in rows:
        if row.get("plan_fingerprint") != pfp \
                or _row_problems(row):
            continue
        if row.get("result") == "plan_consumed":
            plan_consumed = True
        elif row.get("fingerprint"):
            by_fingerprint[row["fingerprint"]].append(row)
    for plan_rows in by_fingerprint.values():
        plan_rows.sort(key=lambda r: r["_line"])

    checked = []
    never_started = []
    planned_fingerprints = collections.Counter()
    for entry in actions:
        fingerprint = entry.get("fingerprint")
        planned_fingerprints[fingerprint] += 1
        plan_rows = by_fingerprint.get(fingerprint, [])
        results = [r["result"] for r in plan_rows
                   if r.get("result") in RESULT_RESULTS]
        started = [r for r in plan_rows
                   if r.get("result") == "action_started"]
        if results:
            status = results[-1]
        elif any(r["_line"] in orphan_lines for r in started):
            status = "orphan_started"
        elif any(r.get("result") == "rejected" for r in plan_rows):
            status = "rejected"
        elif started:
            status = "orphan_started"
        else:
            status = "never_started"
        item = {"subject": entry.get("subject"),
                "action": entry.get("action"),
                "fingerprint": fingerprint, "status": status,
                "ledger_lines": [r["_line"] for r in plan_rows]}
        checked.append(item)
        if status == "never_started":
            never_started.append(item)

    extra = []
    for fingerprint, plan_rows in sorted(by_fingerprint.items()):
        if planned_fingerprints.get(fingerprint, 0) == 0:
            extra.extend(_row_ref(row) for row in plan_rows)
    ran = any(r.get("result") in ("action_started",) + RESULT_RESULTS
               for plan_rows in by_fingerprint.values()
               for r in plan_rows)
    check = {"plan_fingerprint": pfp, "plan_consumed": plan_consumed,
            "missing_consumption_marker": ran and not plan_consumed,
            "actions": checked, "never_started": never_started,
            "extra_actions": extra}
    expired_refs = seed["expired_plan_ref_counts"].get(pfp, 0) \
        if seed else 0
    if expired_refs:
        # Pruned detail for this plan expired under the M74
        # state horizon: never_started may mean "detail
        # expired", not "never ran".
        check["pruned_detail_expired_refs"] = expired_refs
    return check

def audit_ledger(ledger_path, now=None, cooldown_s=None, plan=None,
                 lock_timeout_seconds=None):
    """Audit one ledger file read-only. Returns the report dict.

    Raises ValueError for malformed plan/cooldown/lock values and
    ``executor.LedgerLockTimeout`` when the snapshot lock cannot
    be acquired; OSError propagates for unreadable files.
    """
    if now is None:
        now = time.time()
    if not _valid_ts(now):
        raise ValueError("now must be a finite epoch >= 0")
    if cooldown_s is not None and (not _is_number(cooldown_s)
                                   or cooldown_s < 0):
        raise ValueError("cooldown must be a finite number >= 0")
    executor.validate_lock_timeout(lock_timeout_seconds)
    if not os.path.exists(ledger_path):
        report = audit_rows([], [], 0, now, cooldown_s=cooldown_s,
                            plan=plan)
        report["ledger"] = ledger_path
        report["ledger_exists"] = False
        return report
    with executor.ledger_lock(ledger_path, lock_timeout_seconds):
        rows, corrupt, blank, torn = _parse_ledger(ledger_path)
    report = audit_rows(rows, corrupt, blank, now,
                        cooldown_s=cooldown_s, plan=plan,
                        torn_tail_dropped=torn)
    report["ledger"] = ledger_path
    report["ledger_exists"] = True
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Guardian stage 25 recovery ledger audit: "
                    "read-only orphan reconciliation and integrity "
                    "check (never writes rows, never runs hooks)")
    parser.add_argument("--ledger", required=True,
                        help="recovery ledger JSONL to audit")
    parser.add_argument("--plan",
                        help="guardian-recovery-plan/1 JSON to "
                             "cross-check against the ledger")
    parser.add_argument("--cooldown-s", type=float,
                        help="cooldown seconds used to report orphan "
                             "cooldown_until / still_cooling")
    parser.add_argument("--now", type=float,
                        help="epoch seconds override (testing)")
    parser.add_argument(
        "--lock-timeout-seconds", type=float,
        default=executor.DEFAULT_LOCK_TIMEOUT_S,
        help="bounded wait for the <ledger>.lock snapshot lock "
             "(default %g, range [0, %g])"
             % (executor.DEFAULT_LOCK_TIMEOUT_S,
                executor.MAX_LOCK_TIMEOUT_S))
    args = parser.parse_args(argv)
    try:
        plan = None
        if args.plan:
            with open(args.plan, encoding="utf-8") as handle:
                plan = _strict_loads(handle.read())
        report = audit_ledger(
            args.ledger, now=args.now, cooldown_s=args.cooldown_s,
            plan=plan, lock_timeout_seconds=args.lock_timeout_seconds)
    except (OSError, ValueError) as error:
        print(json.dumps({"schema": SCHEMA, "error": str(error)},
                         sort_keys=True, allow_nan=False))
        return 2
    print(json.dumps(report, indent=2, sort_keys=True,
                     allow_nan=False))
    return 0 if report["clean"] else 1


if __name__ == "__main__":
    sys.exit(main())
