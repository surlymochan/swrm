"""M67 slice 1 (#443) + M68 slice 1 (#448) + M69 slice 1 (#453) +
M70 slice 1 (#458): guardian_cycle opt-in recovery-audit stage,
findings persistence/streak/escalation, the one-shot escalation
hook and its opt-in bounded retry.

Fake sampler + fake clocks (same fixture style as
test_guardian_cycle_recovery). The recovery ledger fixtures are
hand-built executor rows (marker / started / result), plus corrupt
lines; the lock-timeout case holds the real M64 ledger lock.
No ports, no network, no executor invocation from the cycle.
"""

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "guardian_cycle", ROOT / "bin" / "guardian_cycle.py")
gc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gc)

NOW = 1_730_000_000.0
POLICY = {"bad_threshold": 1, "good_threshold": 1,
          "cooldown_seconds": 0}
DEFAULT_REPORT_KEYS = {
    "schema", "cycle_index", "started_at", "status", "failed_stage",
    "error", "subjects", "stages", "snapshot", "decisions",
    "decision_counts", "drains", "finished_at", "duration_s",
}
DEFAULT_STAGES = ["sample", "inventory", "observe", "admission",
                  "persist"]
ENABLED_STAGES = ["sample", "inventory", "observe", "admission",
                  "recovery_audit", "persist"]


def fake_sample(mem_pct=40.0):
    def sample(subject_id="local-host", disk_path=None, cpu_window=0,
               now=None):
        return {"kind": "resource", "id": subject_id, "ts": now,
                "mem_pct": mem_pct, "disk_pct": 50.0,
                "sources": {"mem_pct": "fixture"},
                "unavailable": {}}
    return sample


def row(result, subject="lane:lane-1", fingerprint="fp1", pfp="plan1",
        ts=NOW - 100, action="reschedule_unsent", **extra):
    entry = {"schema": gc.recovery_exec_mod.LEDGER_SCHEMA,
             "result": result, "action": action, "subject": subject,
             "fingerprint": fingerprint, "plan_fingerprint": pfp,
             "work_item": None, "executed_at": ts, "duration_s": 0.0,
             "exit_code": None}
    entry.update(extra)
    return entry


def marker(pfp="plan1", ts=NOW - 110):
    return row("plan_consumed", subject=None, fingerprint=None,
               pfp=pfp, ts=ts, action=None)


class AuditCycleBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "state")
        self.ledger = os.path.join(self.tmp.name, "recovery.jsonl")

    def write_ledger(self, lines, path=None):
        with open(path or self.ledger, "w", encoding="utf-8") as fh:
            for line in lines:
                fh.write(line if isinstance(line, str)
                         else json.dumps(line))
                fh.write("\n")

    def append_ledger(self, entry):
        with open(self.ledger, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")

    def ledger_bytes(self):
        with open(self.ledger, "rb") as fh:
            return fh.read()

    def run_one(self, state=None, **kwargs):
        kwargs.setdefault("sample_fn", fake_sample())
        kwargs.setdefault("now", NOW)
        kwargs.setdefault("policy", POLICY)
        kwargs.setdefault("host_id", "host-a")
        kwargs.setdefault("subjects", ["resource:host-a"])
        return gc.run_cycle(state or self.state, **kwargs)

    def run_enabled(self, state=None, **kwargs):
        kwargs.setdefault("recovery_audit_ledger", self.ledger)
        return self.run_one(state=state, **kwargs)

    def read_bytes(self, name, state=None):
        with open(os.path.join(state or self.state, name), "rb") as fh:
            return fh.read()

    def history_entries(self):
        return gc.read_history(os.path.join(self.state,
                                            "history.jsonl"))


class DefaultDisabledTests(AuditCycleBase):
    def test_default_cycle_unchanged_no_audit_stage_or_key(self):
        self.write_ledger([marker(), row("action_started")])
        before = self.ledger_bytes()
        report = self.run_one()
        self.assertEqual(report["status"], "ok")
        self.assertEqual([s["name"] for s in report["stages"]],
                         DEFAULT_STAGES)
        self.assertEqual(set(report), DEFAULT_REPORT_KEYS)
        self.assertNotIn("recovery_audit", report)
        self.assertEqual(self.ledger_bytes(), before)

    def test_default_supervised_history_and_summary_unchanged(self):
        result = gc.run_supervised(
            self.state, interval=0, max_cycles=2, now=NOW,
            sleep_fn=lambda s: None, sample_fn=fake_sample(),
            policy=POLICY, host_id="host-a",
            subjects=["resource:host-a"])
        self.assertEqual(result["status"], "ok")
        for entry in self.history_entries():
            self.assertNotIn("recovery_audit_counts", entry)
        summary = gc.summarize_history(self.history_entries())
        self.assertNotIn("recovery_audit", summary)


class EnabledStageTests(AuditCycleBase):
    def test_clean_ledger_no_findings(self):
        self.write_ledger([marker(), row("action_started"),
                           row("executed", ts=NOW - 90)])
        before = self.ledger_bytes()
        report = self.run_enabled()
        self.assertEqual(report["status"], "ok")
        self.assertEqual([s["name"] for s in report["stages"]],
                         ENABLED_STAGES)
        audit = report["recovery_audit"]
        self.assertEqual(audit["schema"],
                         "guardian-recovery-audit-summary/1")
        self.assertTrue(audit["ledger_exists"])
        self.assertTrue(audit["clean"])
        self.assertFalse(audit["findings"])
        self.assertEqual(audit["counts"], {
            "rows": 3, "corrupt_lines": 0, "orphans": 0,
            "anomalies": 0, "plans_consumed": 1,
            "paired_results": 1, "legacy_results": 0})
        self.assertIsNone(audit["oldest_orphan_age_s"])
        self.assertNotIn("orphans_still_cooling", audit)
        stage = [s for s in report["stages"]
                 if s["name"] == "recovery_audit"][0]
        self.assertEqual(stage["status"], "ok")
        self.assertEqual(stage["counts"]["paired_results"], 1)
        self.assertFalse(stage["counts"]["findings"])
        self.assertTrue(stage["counts"]["ledger_exists"])
        self.assertEqual(self.ledger_bytes(), before)
        # No file paths or orphan lists leak into the report.
        self.assertNotIn(self.tmp.name, json.dumps(report))
        self.assertNotIn("orphans", audit)

    def test_findings_are_visibility_not_failure(self):
        # One orphan + one corrupt line + one anomaly (duplicate
        # consumption marker): cycle still completes and persists,
        # ledger bytes untouched, nothing resolved.
        self.write_ledger([marker(), marker(ts=NOW - 105),
                           row("action_started"), "{torn-half-line"])
        before = self.ledger_bytes()
        report = self.run_enabled(
            recovery_audit_cooldown_s=900)
        self.assertEqual(report["status"], "ok")
        self.assertIsNone(report["failed_stage"])
        audit = report["recovery_audit"]
        self.assertTrue(audit["findings"])
        self.assertFalse(audit["clean"])
        self.assertEqual(audit["counts"]["orphans"], 1)
        self.assertEqual(audit["counts"]["corrupt_lines"], 1)
        self.assertEqual(audit["counts"]["anomalies"], 1)
        self.assertEqual(audit["counts"]["plans_consumed"], 1)
        self.assertEqual(audit["oldest_orphan_age_s"], 100.0)
        self.assertEqual(audit["orphans_still_cooling"], 1)
        # Persist ran: snapshot/admission state exist.
        self.assertTrue(os.path.exists(
            os.path.join(self.state, "snapshot.json")))
        self.assertTrue(os.path.exists(
            os.path.join(self.state, "admission-state.json")))
        self.assertEqual(self.ledger_bytes(), before)

    def test_resolution_clears_findings_next_cycle(self):
        self.write_ledger([marker(), row("action_started")])
        first = self.run_enabled()
        self.assertTrue(first["recovery_audit"]["findings"])
        self.assertEqual(
            first["recovery_audit"]["counts"]["orphans"], 1)
        # Operator-side resolution outside the cycle: the matching
        # result row lands in the ledger.
        self.append_ledger(row("executed", ts=NOW - 90))
        second = self.run_enabled()
        self.assertEqual(second["status"], "ok")
        self.assertFalse(second["recovery_audit"]["findings"])
        self.assertEqual(
            second["recovery_audit"]["counts"]["orphans"], 0)
        self.assertEqual(
            second["recovery_audit"]["counts"]["paired_results"], 1)

    def test_missing_ledger_clean_empty_creates_nothing(self):
        missing = os.path.join(self.tmp.name, "no-dir",
                               "recovery.jsonl")
        report = self.run_enabled(recovery_audit_ledger=missing)
        self.assertEqual(report["status"], "ok")
        audit = report["recovery_audit"]
        self.assertFalse(audit["ledger_exists"])
        self.assertTrue(audit["clean"])
        self.assertFalse(audit["findings"])
        self.assertEqual(audit["counts"]["rows"], 0)
        self.assertFalse(os.path.exists(
            os.path.join(self.tmp.name, "no-dir")))


class FailClosedTests(AuditCycleBase):
    def test_lock_timeout_fails_closed_state_unpolluted(self):
        self.write_ledger([marker(), row("action_started"),
                           row("executed", ts=NOW - 90)])
        good = self.run_enabled()
        self.assertEqual(good["status"], "ok")
        snapshot_before = self.read_bytes("snapshot.json")
        admission_before = self.read_bytes("admission-state.json")
        with gc.recovery_exec_mod.ledger_lock(self.ledger, 5):
            report = self.run_enabled(
                recovery_audit_lock_timeout_seconds=0.1)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["failed_stage"], "recovery_audit")
        self.assertIn("LedgerLockTimeout", report["error"])
        self.assertNotIn("recovery_audit", report)
        self.assertEqual(self.read_bytes("snapshot.json"),
                         snapshot_before)
        self.assertEqual(self.read_bytes("admission-state.json"),
                         admission_before)

    def test_unreadable_ledger_path_fails_closed(self):
        good = self.run_one()
        self.assertEqual(good["status"], "ok")
        snapshot_before = self.read_bytes("snapshot.json")
        ledger_dir = os.path.join(self.tmp.name, "ledger-dir")
        os.makedirs(ledger_dir)
        report = self.run_enabled(recovery_audit_ledger=ledger_dir)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["failed_stage"], "recovery_audit")
        self.assertEqual(self.read_bytes("snapshot.json"),
                         snapshot_before)

    def test_supervised_audit_failure_counts_consecutive(self):
        self.write_ledger([marker(), row("action_started"),
                           row("executed", ts=NOW - 90)])
        with gc.recovery_exec_mod.ledger_lock(self.ledger, 5):
            result = gc.run_supervised(
                self.state, interval=0, max_cycles=2, now=NOW,
                sleep_fn=lambda s: None, sample_fn=fake_sample(),
                policy=POLICY, host_id="host-a",
                subjects=["resource:host-a"],
                recovery_audit_ledger=self.ledger,
                recovery_audit_lock_timeout_seconds=0.1)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["cycles_failed"], 2)
        self.assertEqual(result["max_consecutive_failures"], 2)
        entries = [e for e in self.history_entries()
                   if e["kind"] == "cycle"]
        self.assertEqual([e["failed_stage"] for e in entries],
                         ["recovery_audit", "recovery_audit"])
        self.assertEqual([e["consecutive_failures"] for e in entries],
                         [1, 2])
        # Failed stage => no counts recorded, no summary block.
        for entry in entries:
            self.assertNotIn("recovery_audit_counts", entry)
        summary = gc.summarize_history(self.history_entries())
        self.assertNotIn("recovery_audit", summary)
        self.assertEqual(summary["failures_by_stage"],
                         {"recovery_audit": 2})


class HistoryTests(AuditCycleBase):
    def run_supervised_enabled(self, cycles=2, sleep_fn=None):
        return gc.run_supervised(
            self.state, interval=1, max_cycles=cycles, now=NOW,
            sleep_fn=sleep_fn or (lambda s: None),
            sample_fn=fake_sample(), policy=POLICY, host_id="host-a",
            subjects=["resource:host-a"],
            recovery_audit_ledger=self.ledger)

    def test_history_counts_and_summary_aggregation(self):
        self.write_ledger([marker(), row("action_started"),
                           "{torn"])
        result = self.run_supervised_enabled(cycles=2)
        self.assertEqual(result["status"], "ok")
        entries = [e for e in self.history_entries()
                   if e["kind"] == "cycle"]
        self.assertEqual(len(entries), 2)
        for index, entry in enumerate(entries, 1):
            self.assertEqual(entry["status"], "ok")
            self.assertEqual(entry["recovery_audit_counts"], {
                "rows": 2, "corrupt_lines": 1, "orphans": 1,
                "anomalies": 0, "plans_consumed": 1,
                "paired_results": 0, "legacy_results": 0,
                "findings": 1, "findings_streak": index,
                "findings_unchanged_streak": index})
            self.assertTrue(
                entry["recovery_audit_findings_fingerprint"])
        summary = gc.summarize_history(self.history_entries())
        audit = summary["recovery_audit"]
        self.assertEqual(audit["cycles"], 2)
        self.assertEqual(audit["cycles_with_findings"], 2)
        self.assertEqual(audit["last"]["orphans"], 1)
        self.assertEqual(audit["max"]["orphans"], 1)
        self.assertEqual(audit["max"]["corrupt_lines"], 1)

    def test_summary_last_and_max_after_resolution(self):
        self.write_ledger([marker(), row("action_started")])
        resolved = {"done": False}

        def resolve(_seconds):
            if not resolved["done"]:
                resolved["done"] = True
                self.append_ledger(row("executed", ts=NOW - 90))

        result = self.run_supervised_enabled(cycles=2,
                                             sleep_fn=resolve)
        self.assertEqual(result["status"], "ok")
        summary = gc.summarize_history(self.history_entries())
        audit = summary["recovery_audit"]
        self.assertEqual(audit["cycles"], 2)
        self.assertEqual(audit["cycles_with_findings"], 1)
        self.assertEqual(audit["last"]["orphans"], 0)
        self.assertEqual(audit["last"]["paired_results"], 1)
        self.assertEqual(audit["max"]["orphans"], 1)

    def test_malformed_history_fields_ignored_per_field(self):
        entries = [
            {"kind": "cycle", "status": "ok",
             "recovery_audit_counts": {
                 "orphans": 2, "corrupt_lines": "x", "anomalies": -1,
                 "rows": True, "findings": 1, "paired_results": 3}},
            {"kind": "cycle", "status": "ok",
             "recovery_audit_counts": "not-a-dict"},
            {"kind": "cycle", "status": "ok",
             "recovery_audit_counts": {"orphans": 1.5}},
            {"kind": "supervisor_stop", "reason": "completed"},
        ]
        summary = gc.summarize_history(entries)
        audit = summary["recovery_audit"]
        self.assertEqual(audit["cycles"], 1)
        self.assertEqual(audit["cycles_with_findings"], 1)
        self.assertEqual(audit["last"],
                         {"orphans": 2, "paired_results": 3})
        self.assertEqual(audit["max"],
                         {"orphans": 2, "paired_results": 3})


class ValidationTests(AuditCycleBase):
    def test_passthrough_without_ledger_rejected(self):
        for kwargs in ({"recovery_audit_cooldown_s": 900},
                       {"recovery_audit_lock_timeout_seconds": 1}):
            with self.assertRaises(ValueError):
                self.run_one(**kwargs)

    def test_illegal_values_rejected(self):
        for kwargs in (
                {"recovery_audit_ledger": ""},
                {"recovery_audit_ledger": "  "},
                {"recovery_audit_ledger": self.ledger,
                 "recovery_audit_cooldown_s": -1},
                {"recovery_audit_ledger": self.ledger,
                 "recovery_audit_cooldown_s": float("nan")},
                {"recovery_audit_ledger": self.ledger,
                 "recovery_audit_cooldown_s": True},
                {"recovery_audit_ledger": self.ledger,
                 "recovery_audit_lock_timeout_seconds": -1},
                {"recovery_audit_ledger": self.ledger,
                 "recovery_audit_lock_timeout_seconds": 3601},
                {"recovery_audit_ledger": self.ledger,
                 "recovery_audit_lock_timeout_seconds": "x"}):
            with self.assertRaises(ValueError, msg=repr(kwargs)):
                self.run_one(**kwargs)

    def test_cli_validation_exit_2(self):
        cases = [
            ["--recovery-audit-cooldown-s", "900"],
            ["--recovery-audit-lock-timeout-seconds", "1"],
            ["--recovery-audit-ledger", self.ledger,
             "--recovery-audit-cooldown-s", "-1"],
            ["--recovery-audit-ledger", self.ledger,
             "--recovery-audit-cooldown-s", "nan"],
            ["--recovery-audit-ledger", self.ledger,
             "--recovery-audit-lock-timeout-seconds", "99999"],
        ]
        for extra in cases:
            with contextlib.redirect_stderr(io.StringIO()):
                code = gc.main(
                    ["--state-dir", self.state] + extra,
                    sample_fn=fake_sample())
            self.assertEqual(code, 2, extra)

    def test_cli_enabled_run(self):
        self.write_ledger([marker(), row("action_started")])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = gc.main(
                ["--state-dir", self.state, "--now", str(NOW),
                 "--subject", "resource:host-a",
                 "--host-id", "host-a",
                 "--recovery-audit-ledger", self.ledger,
                 "--recovery-audit-cooldown-s", "900"],
                sample_fn=fake_sample())
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["status"], "ok")
        audit = payload["cycles"][0]["recovery_audit"]
        self.assertTrue(audit["findings"])
        self.assertEqual(audit["counts"]["orphans"], 1)
        self.assertEqual(audit["orphans_still_cooling"], 1)


class FindingsPersistenceTests(AuditCycleBase):
    """M68 (#448): fingerprint identity, streaks, escalation."""

    def run_supervised(self, cycles, sleep_fn=None, **kwargs):
        kwargs.setdefault("recovery_audit_ledger", self.ledger)
        return gc.run_supervised(
            self.state, interval=1, max_cycles=cycles, now=NOW,
            sleep_fn=sleep_fn or (lambda s: None),
            sample_fn=fake_sample(), policy=POLICY, host_id="host-a",
            subjects=["resource:host-a"], **kwargs)

    def cycle_entries(self):
        return [e for e in self.history_entries()
                if e["kind"] == "cycle"]

    def test_fingerprint_stable_across_cycles_and_null_when_clean(self):
        self.write_ledger([marker(), row("action_started")])
        first = self.run_enabled(now=NOW)
        second = self.run_enabled(now=NOW + 3600)
        fp1 = first["recovery_audit"]["findings_fingerprint"]
        fp2 = second["recovery_audit"]["findings_fingerprint"]
        self.assertTrue(fp1)
        self.assertEqual(len(fp1), 16)
        # Age grew by an hour; identity did not change.
        self.assertEqual(fp1, fp2)
        self.assertNotEqual(
            first["recovery_audit"]["oldest_orphan_age_s"],
            second["recovery_audit"]["oldest_orphan_age_s"])
        self.append_ledger(row("executed", ts=NOW - 90))
        third = self.run_enabled(now=NOW + 7200)
        self.assertIsNone(
            third["recovery_audit"]["findings_fingerprint"])

    def test_fingerprint_changes_when_finding_set_changes(self):
        self.write_ledger([marker(), row("action_started")])
        before = self.run_enabled(
        )["recovery_audit"]["findings_fingerprint"]
        with open(self.ledger, "a", encoding="utf-8") as fh:
            fh.write("{torn\n")
        after = self.run_enabled(
        )["recovery_audit"]["findings_fingerprint"]
        self.assertNotEqual(before, after)

    def test_streaks_escalation_and_summary(self):
        self.write_ledger([marker(), row("action_started")])
        calls = {"n": 0}

        def mutate(_seconds):
            calls["n"] += 1
            if calls["n"] == 3:
                # Finding set changes before cycle 4 (index 3).
                with open(self.ledger, "a", encoding="utf-8") as fh:
                    fh.write("{torn\n")
            elif calls["n"] == 4:
                # Operator resolution before cycle 5: rewrite clean.
                self.write_ledger([marker(), row("action_started"),
                                   row("executed", ts=NOW - 90)])

        result = self.run_supervised(
            5, sleep_fn=mutate,
            recovery_audit_escalate_after_cycles=3)
        self.assertEqual(result["status"], "ok")
        entries = self.cycle_entries()
        counts = [e["recovery_audit_counts"] for e in entries]
        self.assertEqual([c["findings_streak"] for c in counts],
                         [1, 2, 3, 4, 0])
        self.assertEqual(
            [c["findings_unchanged_streak"] for c in counts],
            [1, 2, 3, 1, 0])
        self.assertEqual([c["findings_escalated"] for c in counts],
                         [0, 0, 1, 0, 0])
        fps = [e["recovery_audit_findings_fingerprint"]
               for e in entries]
        self.assertEqual(fps[0], fps[1])
        self.assertEqual(fps[1], fps[2])
        self.assertNotEqual(fps[2], fps[3])
        self.assertIsNone(fps[4])
        summary = gc.summarize_history(
            self.history_entries())["recovery_audit"]
        self.assertEqual(summary["cycles_with_findings"], 4)
        self.assertEqual(summary["findings_streak_current"], 0)
        self.assertEqual(summary["findings_streak_max"], 4)
        self.assertEqual(summary["findings_unchanged_streak_max"], 3)
        self.assertEqual(summary["cycles_escalated"], 1)
        self.assertEqual(summary["distinct_findings_fingerprints"], 2)
        self.assertIsNone(summary["last_findings_fingerprint"])

    def test_no_escalation_key_when_option_unset(self):
        self.write_ledger([marker(), row("action_started")])
        self.run_supervised(2)
        for entry in self.cycle_entries():
            self.assertNotIn("findings_escalated",
                             entry["recovery_audit_counts"])
        summary = gc.summarize_history(
            self.history_entries())["recovery_audit"]
        self.assertNotIn("cycles_escalated", summary)

    def test_pre_m68_history_summary_byte_identical(self):
        entries = [
            {"kind": "cycle", "status": "ok",
             "recovery_audit_counts": {"orphans": 1, "findings": 1}},
            {"kind": "cycle", "status": "ok",
             "recovery_audit_counts": {"orphans": 0, "findings": 0}},
        ]
        audit = gc.summarize_history(entries)["recovery_audit"]
        self.assertEqual(set(audit),
                         {"cycles", "cycles_with_findings", "last",
                          "max"})

    def test_malformed_m68_fields_ignored_per_field(self):
        entries = [
            {"kind": "cycle", "status": "ok",
             "recovery_audit_counts": {
                 "orphans": 1, "findings": 1, "findings_streak": "x",
                 "findings_unchanged_streak": 2,
                 "findings_escalated": True},
             "recovery_audit_findings_fingerprint": 42},
            {"kind": "cycle", "status": "ok",
             "recovery_audit_counts": {
                 "orphans": 1, "findings": 1, "findings_streak": 3},
             "recovery_audit_findings_fingerprint": "abc123"},
        ]
        audit = gc.summarize_history(entries)["recovery_audit"]
        self.assertNotIn("cycles_escalated", audit)
        self.assertEqual(audit["findings_streak_current"], 3)
        self.assertEqual(audit["findings_unchanged_streak_max"], 2)
        self.assertEqual(audit["distinct_findings_fingerprints"], 1)
        self.assertEqual(audit["last_findings_fingerprint"], "abc123")

    def test_escalate_validation(self):
        for kwargs in (
                {"recovery_audit_escalate_after_cycles": 3},
                {"recovery_audit_ledger": self.ledger,
                 "recovery_audit_escalate_after_cycles": 0},
                {"recovery_audit_ledger": self.ledger,
                 "recovery_audit_escalate_after_cycles": -2},
                {"recovery_audit_ledger": self.ledger,
                 "recovery_audit_escalate_after_cycles": True},
                {"recovery_audit_ledger": self.ledger,
                 "recovery_audit_escalate_after_cycles": 1.5}):
            with self.assertRaises(ValueError, msg=repr(kwargs)):
                self.run_one(**kwargs)
        for extra in (["--recovery-audit-escalate-after-cycles", "3"],
                      ["--recovery-audit-ledger", self.ledger,
                       "--recovery-audit-escalate-after-cycles", "0"]):
            with contextlib.redirect_stderr(io.StringIO()):
                code = gc.main(["--state-dir", self.state] + extra,
                               sample_fn=fake_sample())
            self.assertEqual(code, 2, extra)
        # Non-integer: argparse itself exits 2.
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                gc.main(["--state-dir", self.state,
                         "--recovery-audit-ledger", self.ledger,
                         "--recovery-audit-escalate-after-cycles", "x"],
                        sample_fn=fake_sample())
        self.assertEqual(ctx.exception.code, 2)



class EscalationHookTests(AuditCycleBase):
    """M69 (#453): one-shot recovery-audit escalation hook."""

    def run_supervised(self, cycles, sleep_fn=None, **kwargs):
        kwargs.setdefault("recovery_audit_ledger", self.ledger)
        kwargs.setdefault("recovery_audit_escalate_after_cycles", 2)
        return gc.run_supervised(
            self.state, interval=1, max_cycles=cycles, now=NOW,
            sleep_fn=sleep_fn or (lambda s: None),
            sample_fn=fake_sample(), policy=POLICY, host_id="host-a",
            subjects=["resource:host-a"], **kwargs)

    def cycle_counts(self):
        return [e["recovery_audit_counts"]
                for e in self.history_entries()
                if e["kind"] == "cycle"]

    def hook_state(self):
        path = os.path.join(self.state,
                            "recovery-audit-escalation-hook.json")
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)

    def recording_runner(self, calls, returncode=0):
        def runner(argv, context, timeout):
            calls.append((argv, context, timeout))
            return {"returncode": returncode, "output": b"ok"}
        return runner

    def test_fires_once_at_threshold_with_context(self):
        self.write_ledger([marker(), row("action_started")])
        calls = []
        result = self.run_supervised(
            4,
            recovery_audit_escalation_hook_argv=[
                "/bin/hook", "{fingerprint}", "{findings_streak}",
                "{findings_unchanged_streak}",
                "{escalate_after_cycles}"],
            recovery_audit_escalation_hook_runner=
            self.recording_runner(calls))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(calls), 1)
        argv, context, timeout = calls[0]
        fingerprint = self.history_entries()[0][
            "recovery_audit_findings_fingerprint"]
        self.assertEqual(argv, ["/bin/hook", fingerprint, "2", "2",
                                "2"])
        self.assertEqual(context["schema"],
                         "guardian-recovery-audit-escalation/1")
        self.assertEqual(context["fingerprint"], fingerprint)
        self.assertEqual(context["findings_streak"], 2)
        self.assertEqual(context["findings_unchanged_streak"], 2)
        self.assertEqual(context["escalate_after_cycles"], 2)
        self.assertEqual(context["counts"]["orphans"], 1)
        self.assertEqual(context["cycle_index"], 1)
        self.assertNotIn("ledger", json.dumps(context))
        self.assertEqual(timeout, 60.0)
        counts = self.cycle_counts()
        self.assertEqual([c["escalation_hook_fired"] for c in counts],
                         [0, 1, 0, 0])
        self.assertEqual(
            [c["escalation_hook_failed"] for c in counts],
            [0, 0, 0, 0])
        state = self.hook_state()
        self.assertEqual(state["notified_fingerprint"], fingerprint)
        self.assertEqual(state["status"], "done")
        summary = gc.summarize_history(
            self.history_entries())["recovery_audit"]
        self.assertEqual(summary["escalation_hook_fired_total"], 1)
        self.assertEqual(summary["escalation_hook_failed_total"], 0)

    def test_restart_does_not_refire_same_fingerprint(self):
        self.write_ledger([marker(), row("action_started")])
        calls = []
        kwargs = {
            "recovery_audit_escalation_hook_argv": ["/bin/hook"],
            "recovery_audit_escalation_hook_runner":
                self.recording_runner(calls),
        }
        self.run_supervised(3, **kwargs)
        self.assertEqual(len(calls), 1)
        # A fresh supervisor process: streaks rebuild from zero and
        # re-escalate the same fingerprint, but durable dedupe
        # suppresses the second firing.
        result = self.run_supervised(3, **kwargs)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(calls), 1)
        counts = self.cycle_counts()
        self.assertEqual(
            [c["findings_escalated"] for c in counts],
            [0, 1, 1, 0, 1, 1])
        self.assertEqual(
            sum(c["escalation_hook_fired"] for c in counts), 1)

    def test_changed_fingerprint_refires_after_recrossing(self):
        self.write_ledger([marker(), row("action_started")])
        calls = []
        sleeps = {"n": 0}

        def mutate(_seconds):
            sleeps["n"] += 1
            if sleeps["n"] == 2:
                with open(self.ledger, "a", encoding="utf-8") as fh:
                    fh.write("{torn\n")

        self.run_supervised(
            5, sleep_fn=mutate,
            recovery_audit_escalation_hook_argv=["/bin/hook"],
            recovery_audit_escalation_hook_runner=
            self.recording_runner(calls))
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(calls[0][1]["fingerprint"],
                            calls[1][1]["fingerprint"])
        self.assertEqual(
            [c["escalation_hook_fired"] for c in self.cycle_counts()],
            [0, 1, 0, 1, 0])

    def test_resolution_resets_dedupe(self):
        self.write_ledger([marker(), row("action_started")])
        calls = []
        sleeps = {"n": 0}

        def mutate(_seconds):
            sleeps["n"] += 1
            if sleeps["n"] == 2:
                self.write_ledger([marker(), row("action_started"),
                                   row("executed", ts=NOW - 90)])
            elif sleeps["n"] == 3:
                self.write_ledger([marker(), row("action_started")])

        self.run_supervised(
            5, sleep_fn=mutate,
            recovery_audit_escalation_hook_argv=["/bin/hook"],
            recovery_audit_escalation_hook_runner=
            self.recording_runner(calls))
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][1]["fingerprint"],
                         calls[1][1]["fingerprint"])
        self.assertEqual(
            [c["escalation_hook_fired"] for c in self.cycle_counts()],
            [0, 1, 0, 0, 1])

    def test_hook_failure_and_timeout_visible_never_fail_loop(self):
        self.write_ledger([marker(), row("action_started")])
        calls = []
        result = self.run_supervised(
            3,
            recovery_audit_escalation_hook_argv=["/bin/hook"],
            recovery_audit_escalation_hook_runner=
            self.recording_runner(calls, returncode=3))
        self.assertEqual(result["status"], "ok")
        counts = self.cycle_counts()
        self.assertEqual([c["escalation_hook_fired"] for c in counts],
                         [0, 1, 0])
        self.assertEqual(
            [c["escalation_hook_failed"] for c in counts], [0, 1, 0])
        self.assertEqual(self.hook_state()["status"], "failed")
        self.assertEqual(self.hook_state()["exit_code"], 3)

        def timing_out(argv, context, timeout):
            raise subprocess.TimeoutExpired(argv, timeout)

        other = os.path.join(self.tmp.name, "state2")
        result = gc.run_supervised(
            other, interval=1, max_cycles=3, now=NOW,
            sleep_fn=lambda s: None, sample_fn=fake_sample(),
            policy=POLICY, host_id="host-a",
            subjects=["resource:host-a"],
            recovery_audit_ledger=self.ledger,
            recovery_audit_escalate_after_cycles=2,
            recovery_audit_escalation_hook_argv=["/bin/hook"],
            recovery_audit_escalation_hook_timeout_seconds=5,
            recovery_audit_escalation_hook_runner=timing_out)
        self.assertEqual(result["status"], "ok")
        entries = gc.read_history(os.path.join(other,
                                               "history.jsonl"))
        counts = [e["recovery_audit_counts"] for e in entries
                  if e["kind"] == "cycle"]
        self.assertEqual(
            [c["escalation_hook_failed"] for c in counts], [0, 1, 0])
        with open(os.path.join(
                other, "recovery-audit-escalation-hook.json"),
                encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["status"], "timeout")

    def test_corrupt_dedupe_state_suppresses_and_is_visible(self):
        self.write_ledger([marker(), row("action_started")])
        os.makedirs(self.state)
        with open(os.path.join(
                self.state, "recovery-audit-escalation-hook.json"),
                "w", encoding="utf-8") as fh:
            fh.write("{corrupt")
        calls = []
        result = self.run_supervised(
            3,
            recovery_audit_escalation_hook_argv=["/bin/hook"],
            recovery_audit_escalation_hook_runner=
            self.recording_runner(calls))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(calls, [])
        counts = self.cycle_counts()
        self.assertEqual([c["escalation_hook_fired"] for c in counts],
                         [0, 0, 0])
        self.assertEqual(
            [c["escalation_hook_failed"] for c in counts], [1, 1, 1])

    def test_no_hook_no_keys_no_state_file(self):
        self.write_ledger([marker(), row("action_started")])
        self.run_supervised(3)
        for counts in self.cycle_counts():
            self.assertNotIn("escalation_hook_fired", counts)
            self.assertNotIn("escalation_hook_failed", counts)
        self.assertFalse(os.path.exists(os.path.join(
            self.state, "recovery-audit-escalation-hook.json")))
        summary = gc.summarize_history(
            self.history_entries())["recovery_audit"]
        self.assertNotIn("escalation_hook_fired_total", summary)
        self.assertNotIn("escalation_hook_failed_total", summary)

    def test_real_subprocess_hook_gets_stdin_context(self):
        self.write_ledger([marker(), row("action_started")])
        out = os.path.join(self.tmp.name, "hook-context.json")
        script = ("import sys; "
                  "open(%r, 'w').write(sys.stdin.read())" % out)
        result = self.run_supervised(
            3,
            recovery_audit_escalation_hook_argv=[
                sys.executable, "-c", script])
        self.assertEqual(result["status"], "ok")
        with open(out, encoding="utf-8") as fh:
            context = json.load(fh)
        self.assertEqual(context["counts"]["orphans"], 1)
        self.assertEqual(context["findings_unchanged_streak"], 2)

    def test_pre_m69_and_malformed_hook_fields_in_summary(self):
        entries = [
            {"kind": "cycle", "status": "ok",
             "recovery_audit_counts": {"orphans": 1, "findings": 1,
                                       "findings_escalated": 1}},
        ]
        audit = gc.summarize_history(entries)["recovery_audit"]
        self.assertNotIn("escalation_hook_fired_total", audit)
        entries[0]["recovery_audit_counts"].update(
            {"escalation_hook_fired": "x",
             "escalation_hook_failed": True})
        audit = gc.summarize_history(entries)["recovery_audit"]
        self.assertNotIn("escalation_hook_fired_total", audit)
        self.assertNotIn("escalation_hook_failed_total", audit)

    def test_hook_validation(self):
        self.write_ledger([marker(), row("action_started")])
        for kwargs in (
                # hook without ledger
                {"recovery_audit_escalation_hook_argv": ["/bin/h"],
                 "recovery_audit_escalate_after_cycles": 2},
                # hook without threshold
                {"recovery_audit_ledger": self.ledger,
                 "recovery_audit_escalation_hook_argv": ["/bin/h"]},
                # timeout without hook
                {"recovery_audit_ledger": self.ledger,
                 "recovery_audit_escalate_after_cycles": 2,
                 "recovery_audit_escalation_hook_timeout_seconds": 5},
                # bad placeholder / argv shapes
                {"recovery_audit_ledger": self.ledger,
                 "recovery_audit_escalate_after_cycles": 2,
                 "recovery_audit_escalation_hook_argv":
                     ["/bin/h", "{subject}"]},
                {"recovery_audit_ledger": self.ledger,
                 "recovery_audit_escalate_after_cycles": 2,
                 "recovery_audit_escalation_hook_argv": []},
                {"recovery_audit_ledger": self.ledger,
                 "recovery_audit_escalate_after_cycles": 2,
                 "recovery_audit_escalation_hook_argv": ["/bin/h"],
                 "recovery_audit_escalation_hook_timeout_seconds": 0},
                {"recovery_audit_ledger": self.ledger,
                 "recovery_audit_escalate_after_cycles": 2,
                 "recovery_audit_escalation_hook_argv": ["/bin/h"],
                 "recovery_audit_escalation_hook_timeout_seconds":
                     99999}):
            with self.assertRaises(ValueError, msg=repr(kwargs)):
                self.run_one(**kwargs)
        # Hook in a single cycle / non-supervised loop: refused.
        with self.assertRaises(ValueError):
            self.run_one(
                recovery_audit_ledger=self.ledger,
                recovery_audit_escalate_after_cycles=2,
                recovery_audit_escalation_hook_argv=["/bin/h"])
        with self.assertRaises(ValueError):
            gc.run_cycles(
                self.state, interval=1, max_cycles=2, now=NOW,
                sleep_fn=lambda s: None, sample_fn=fake_sample(),
                policy=POLICY, host_id="host-a",
                subjects=["resource:host-a"],
                recovery_audit_ledger=self.ledger,
                recovery_audit_escalate_after_cycles=2,
                recovery_audit_escalation_hook_argv=["/bin/h"])
        # CLI: hook without --loop, and malformed JSON, exit 2.
        for extra in (
                ["--recovery-audit-ledger", self.ledger,
                 "--recovery-audit-escalate-after-cycles", "2",
                 "--recovery-audit-escalation-hook-json",
                 '["/bin/h"]'],
                ["--loop", "--max-cycles", "2", "--interval", "1",
                 "--recovery-audit-ledger", self.ledger,
                 "--recovery-audit-escalate-after-cycles", "2",
                 "--recovery-audit-escalation-hook-json", "{bad"],
                ["--loop", "--max-cycles", "2", "--interval", "1",
                 "--recovery-audit-ledger", self.ledger,
                 "--recovery-audit-escalation-hook-json",
                 '["/bin/h"]']):
            with contextlib.redirect_stderr(io.StringIO()):
                code = gc.main(["--state-dir", self.state] + extra,
                               sample_fn=fake_sample())
            self.assertEqual(code, 2, extra)


class EscalationHookRetryTests(AuditCycleBase):
    """M70 (#458): opt-in bounded retry of a failed hook."""

    def run_supervised(self, cycles, sleep_fn=None, **kwargs):
        kwargs.setdefault("recovery_audit_ledger", self.ledger)
        kwargs.setdefault("recovery_audit_escalate_after_cycles", 2)
        kwargs.setdefault("recovery_audit_escalation_hook_argv",
                          ["/bin/hook"])
        return gc.run_supervised(
            self.state, interval=1, max_cycles=cycles, now=NOW,
            sleep_fn=sleep_fn or (lambda s: None),
            sample_fn=fake_sample(), policy=POLICY, host_id="host-a",
            subjects=["resource:host-a"], **kwargs)

    def cycle_counts(self):
        return [e["recovery_audit_counts"]
                for e in self.history_entries()
                if e["kind"] == "cycle"]

    def hook_state(self):
        path = os.path.join(self.state,
                            "recovery-audit-escalation-hook.json")
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)

    def write_hook_state(self, state):
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(
                self.state, "recovery-audit-escalation-hook.json"),
                "w", encoding="utf-8") as fh:
            json.dump(state, fh)

    def sequence_runner(self, calls, outcomes):
        """outcomes: returncodes or exception instances, in order."""
        def runner(argv, context, timeout):
            calls.append((argv, context, timeout))
            outcome = outcomes[min(len(calls) - 1,
                                   len(outcomes) - 1)]
            if isinstance(outcome, BaseException):
                raise outcome
            return {"returncode": outcome, "output": b"out"}
        return runner

    def test_fail_then_succeed_after_cooldown_then_dedupe(self):
        self.write_ledger([marker(), row("action_started")])
        calls = []
        result = self.run_supervised(
            5,
            recovery_audit_escalation_hook_max_attempts=3,
            recovery_audit_escalation_hook_retry_after_cycles=2,
            recovery_audit_escalation_hook_runner=
            self.sequence_runner(calls, [3, 0]))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(calls), 2)
        self.assertEqual([c[1]["attempt"] for c in calls], [1, 2])
        self.assertEqual([c[1]["max_attempts"] for c in calls],
                         [3, 3])
        counts = self.cycle_counts()
        self.assertEqual([c["escalation_hook_fired"] for c in counts],
                         [0, 1, 0, 1, 0])
        self.assertEqual(
            [c["escalation_hook_failed"] for c in counts],
            [0, 1, 0, 0, 0])
        self.assertEqual(
            [c["escalation_hook_attempts"] for c in counts],
            [0, 1, 1, 2, 2])
        state = self.hook_state()
        self.assertEqual(state["status"], "done")
        self.assertEqual(state["attempts"], 2)
        summary = gc.summarize_history(
            self.history_entries())["recovery_audit"]
        self.assertEqual(summary["escalation_hook_fired_total"], 2)
        self.assertEqual(summary["escalation_hook_failed_total"], 1)
        self.assertEqual(summary["escalation_hook_attempts_max"], 2)

    def test_exhaustion_stops_and_survives_restart(self):
        self.write_ledger([marker(), row("action_started")])
        calls = []
        kwargs = {
            "recovery_audit_escalation_hook_max_attempts": 2,
            "recovery_audit_escalation_hook_runner":
                self.sequence_runner(calls, [3]),
        }
        result = self.run_supervised(5, **kwargs)
        self.assertEqual(result["status"], "ok")
        counts = self.cycle_counts()
        # Default cooldown 1: retry on the next escalated cycle.
        self.assertEqual([c["escalation_hook_fired"] for c in counts],
                         [0, 1, 1, 0, 0])
        self.assertEqual(
            [c["escalation_hook_failed"] for c in counts],
            [0, 1, 1, 0, 0])
        self.assertEqual(
            [c["escalation_hook_attempts"] for c in counts],
            [0, 1, 2, 2, 2])
        state = self.hook_state()
        self.assertEqual(state["status"], "exhausted")
        self.assertEqual(state["last_outcome"], "failed")
        self.assertEqual(state["attempts"], 2)
        # Restart: streaks rebuild and re-escalate, still no firing.
        self.run_supervised(3, **kwargs)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.hook_state()["status"], "exhausted")

    def test_timeout_and_spawn_error_are_retried(self):
        self.write_ledger([marker(), row("action_started")])
        for name, first in (
                ("timeout", subprocess.TimeoutExpired(["/bin/h"], 5)),
                ("spawn", OSError("no such file"))):
            with self.subTest(name=name):
                self.state = os.path.join(self.tmp.name,
                                          "state-" + name)
                calls = []
                result = self.run_supervised(
                    4,
                    recovery_audit_escalation_hook_max_attempts=2,
                    recovery_audit_escalation_hook_runner=
                    self.sequence_runner(calls, [first, 0]))
                self.assertEqual(result["status"], "ok")
                self.assertEqual(len(calls), 2)
                counts = self.cycle_counts()
                self.assertEqual(
                    [c["escalation_hook_failed"] for c in counts],
                    [0, 1, 0, 0])
                self.assertEqual(self.hook_state()["status"], "done")
                self.assertEqual(self.hook_state()["attempts"], 2)

    def test_default_without_retry_options_is_exactly_m69(self):
        self.write_ledger([marker(), row("action_started")])
        calls = []
        result = self.run_supervised(
            4,
            recovery_audit_escalation_hook_runner=
            self.sequence_runner(calls, [3, 0]))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(calls), 1)  # failure never retried
        self.assertNotIn("attempt", calls[0][1])
        for counts in self.cycle_counts():
            self.assertNotIn("escalation_hook_attempts", counts)
        state = self.hook_state()
        self.assertEqual(state["status"], "failed")
        self.assertNotIn("attempts", state)
        self.assertNotIn("retry_in_cycles", state)
        summary = gc.summarize_history(
            self.history_entries())["recovery_audit"]
        self.assertNotIn("escalation_hook_attempts_max", summary)

    def test_crash_leftover_running_counts_and_respects_bound(self):
        self.write_ledger([marker(), row("action_started")])
        calls = []
        kwargs = {
            "recovery_audit_escalation_hook_max_attempts": 3,
            "recovery_audit_escalation_hook_retry_after_cycles": 2,
            "recovery_audit_escalation_hook_runner":
                self.sequence_runner(calls, [3, 0]),
        }
        self.run_supervised(2, **kwargs)
        self.assertEqual(len(calls), 1)
        # Simulate a crash mid-second-attempt: running state with
        # the attempt already counted and cooldown persisted.
        state = self.hook_state()
        state.update(status="running", attempts=2,
                     retry_in_cycles=2)
        self.write_hook_state(state)
        result = self.run_supervised(4, **kwargs)
        self.assertEqual(result["status"], "ok")
        # One cooldown escalated cycle, then attempt 3 succeeds.
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][1]["attempt"], 3)
        self.assertEqual(self.hook_state()["status"], "done")
        self.assertEqual(self.hook_state()["attempts"], 3)

    def test_crash_on_final_attempt_never_exceeds_bound(self):
        self.write_ledger([marker(), row("action_started")])
        calls = []
        kwargs = {
            "recovery_audit_escalation_hook_max_attempts": 2,
            "recovery_audit_escalation_hook_runner":
                self.sequence_runner(calls, [0]),
        }
        self.run_supervised(2, **kwargs)
        state = self.hook_state()
        state.update(status="running", attempts=2,
                     retry_in_cycles=1)
        self.write_hook_state(state)
        calls.clear()
        result = self.run_supervised(3, **kwargs)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(calls, [])
        self.assertEqual(self.hook_state()["status"], "exhausted")
        self.assertEqual(self.hook_state()["attempts"], 2)

    def test_legacy_m69_failed_state_counts_as_one_attempt(self):
        self.write_ledger([marker(), row("action_started")])
        calls = []
        self.run_supervised(
            2, recovery_audit_escalation_hook_runner=
            self.sequence_runner(calls, [3]))
        self.assertNotIn("attempts", self.hook_state())
        # Enabling retry afterwards retries the lost notification.
        result = self.run_supervised(
            3,
            recovery_audit_escalation_hook_max_attempts=2,
            recovery_audit_escalation_hook_runner=
            self.sequence_runner(calls, [3, 0]))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][1]["attempt"], 2)
        self.assertEqual(self.hook_state()["status"], "done")

    def test_changed_fingerprint_and_clean_reset_count(self):
        self.write_ledger([marker(), row("action_started")])
        calls = []
        sleeps = {"n": 0}

        def mutate(_seconds):
            sleeps["n"] += 1
            if sleeps["n"] == 2:
                with open(self.ledger, "a", encoding="utf-8") as fh:
                    fh.write("{torn\n")

        self.run_supervised(
            5, sleep_fn=mutate,
            recovery_audit_escalation_hook_max_attempts=3,
            recovery_audit_escalation_hook_runner=
            self.sequence_runner(calls, [3, 0]))
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(calls[0][1]["fingerprint"],
                            calls[1][1]["fingerprint"])
        self.assertEqual([c[1]["attempt"] for c in calls], [1, 1])
        counts = self.cycle_counts()
        self.assertEqual(
            [c["escalation_hook_attempts"] for c in counts],
            [0, 1, 0, 1, 1])

        # Clean cycle resets: same fingerprint can fire afresh.
        self.state = os.path.join(self.tmp.name, "state-clean")
        self.write_ledger([marker(), row("action_started")])
        calls = []
        sleeps = {"n": 0}

        def resolve(_seconds):
            sleeps["n"] += 1
            if sleeps["n"] == 2:
                self.write_ledger([marker(), row("action_started"),
                                   row("executed", ts=NOW - 90)])
            elif sleeps["n"] == 3:
                self.write_ledger([marker(), row("action_started")])

        self.run_supervised(
            5, sleep_fn=resolve,
            recovery_audit_escalation_hook_max_attempts=3,
            recovery_audit_escalation_hook_runner=
            self.sequence_runner(calls, [3, 0]))
        self.assertEqual(len(calls), 2)
        self.assertEqual([c[1]["attempt"] for c in calls], [1, 1])
        counts = self.cycle_counts()
        self.assertEqual(
            [c["escalation_hook_attempts"] for c in counts],
            [0, 1, 0, 0, 1])

    def test_corrupt_attempt_fields_suppress_and_are_visible(self):
        self.write_ledger([marker(), row("action_started")])
        self.write_hook_state({
            "schema":
                "guardian-recovery-audit-escalation-hook-state/1",
            "notified_fingerprint": "abc", "status": "failed",
            "attempts": "two"})
        calls = []
        result = self.run_supervised(
            3,
            recovery_audit_escalation_hook_max_attempts=3,
            recovery_audit_escalation_hook_runner=
            self.sequence_runner(calls, [0]))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(calls, [])
        counts = self.cycle_counts()
        self.assertEqual(
            [c["escalation_hook_failed"] for c in counts], [1, 1, 1])
        for entry in counts:
            self.assertNotIn("escalation_hook_attempts", entry)

    def test_retry_validation_and_summary_shapes(self):
        self.write_ledger([marker(), row("action_started")])
        base = {"recovery_audit_ledger": self.ledger,
                "recovery_audit_escalate_after_cycles": 2,
                "recovery_audit_escalation_hook_argv": ["/bin/h"]}
        for kwargs in (
                # retry options without the hook
                {"recovery_audit_ledger": self.ledger,
                 "recovery_audit_escalate_after_cycles": 2,
                 "recovery_audit_escalation_hook_max_attempts": 2},
                {"recovery_audit_ledger": self.ledger,
                 "recovery_audit_escalate_after_cycles": 2,
                 "recovery_audit_escalation_hook_retry_after_cycles":
                     2},
                # retry options without the ledger
                {"recovery_audit_escalation_hook_max_attempts": 2},
                # cooldown without an attempt bound
                dict(base,
                     recovery_audit_escalation_hook_retry_after_cycles=2),
                # illegal values
                dict(base,
                     recovery_audit_escalation_hook_max_attempts=0),
                dict(base,
                     recovery_audit_escalation_hook_max_attempts=-1),
                dict(base,
                     recovery_audit_escalation_hook_max_attempts=True),
                dict(base,
                     recovery_audit_escalation_hook_max_attempts=1.5),
                dict(base,
                     recovery_audit_escalation_hook_max_attempts="2"),
                dict(base,
                     recovery_audit_escalation_hook_max_attempts=2,
                     recovery_audit_escalation_hook_retry_after_cycles=0),
                dict(base,
                     recovery_audit_escalation_hook_max_attempts=2,
                     recovery_audit_escalation_hook_retry_after_cycles=
                     False)):
            with self.assertRaises(ValueError, msg=repr(kwargs)):
                self.run_one(**kwargs)
        # CLI: same errors exit 2 before any cycle.
        for extra in (
                ["--loop", "--max-cycles", "2", "--interval", "1",
                 "--recovery-audit-ledger", self.ledger,
                 "--recovery-audit-escalate-after-cycles", "2",
                 "--recovery-audit-escalation-hook-max-attempts", "2"],
                ["--loop", "--max-cycles", "2", "--interval", "1",
                 "--recovery-audit-ledger", self.ledger,
                 "--recovery-audit-escalate-after-cycles", "2",
                 "--recovery-audit-escalation-hook-json",
                 '["/bin/h"]',
                 "--recovery-audit-escalation-hook-retry-after-cycles",
                 "2"],
                ["--loop", "--max-cycles", "2", "--interval", "1",
                 "--recovery-audit-ledger", self.ledger,
                 "--recovery-audit-escalate-after-cycles", "2",
                 "--recovery-audit-escalation-hook-json",
                 '["/bin/h"]',
                 "--recovery-audit-escalation-hook-max-attempts",
                 "0"]):
            with contextlib.redirect_stderr(io.StringIO()):
                code = gc.main(["--state-dir", self.state] + extra,
                               sample_fn=fake_sample())
            self.assertEqual(code, 2, extra)
        # Pre-M70 / malformed attempts fields in summary readback.
        entries = [{"kind": "cycle", "status": "ok",
                    "recovery_audit_counts": {
                        "orphans": 1, "findings": 1,
                        "escalation_hook_fired": 1,
                        "escalation_hook_failed": 1}}]
        audit = gc.summarize_history(entries)["recovery_audit"]
        self.assertNotIn("escalation_hook_attempts_max", audit)
        entries[0]["recovery_audit_counts"][
            "escalation_hook_attempts"] = "x"
        audit = gc.summarize_history(entries)["recovery_audit"]
        self.assertNotIn("escalation_hook_attempts_max", audit)


if __name__ == "__main__":
    unittest.main()
