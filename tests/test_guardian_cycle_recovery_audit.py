"""M67 slice 1 (#443) + M68 slice 1 (#448): guardian_cycle opt-in
recovery-audit stage and findings persistence/streak/escalation.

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


if __name__ == "__main__":
    unittest.main()
