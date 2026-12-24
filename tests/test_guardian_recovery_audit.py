"""M66 slice 1 tests: recovery ledger audit / orphan reconciliation."""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bin"))
spec = importlib.util.spec_from_file_location(
    "guardian_recovery_audit", ROOT / "bin" / "guardian_recovery_audit.py")
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)
executor = audit.executor
planner = audit.planner

NOW = 1_797_000_000.0


def row(result, subject="lane:lane-1", fingerprint="fp1", pfp="plan1",
        ts=NOW, action="reschedule_unsent", **extra):
    entry = {"schema": executor.LEDGER_SCHEMA, "result": result,
             "action": action, "subject": subject,
             "fingerprint": fingerprint, "plan_fingerprint": pfp,
             "work_item": None, "executed_at": ts, "duration_s": 0.0,
             "exit_code": None}
    entry.update(extra)
    return entry


def marker(pfp="plan1", ts=NOW):
    return row("plan_consumed", subject=None, fingerprint=None,
               pfp=pfp, ts=ts, action=None)


class AuditTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="m66-audit-")
        self.ledger = os.path.join(self.tmp, "recovery.jsonl")

    def write(self, lines):
        with open(self.ledger, "w", encoding="utf-8") as handle:
            for line in lines:
                handle.write(line if isinstance(line, str)
                             else json.dumps(line))
                handle.write("\n")

    def run_audit(self, **kwargs):
        kwargs.setdefault("now", NOW + 100)
        return audit.audit_ledger(self.ledger, **kwargs)

    def test_clean_paired_ledger(self):
        self.write([marker(), row("action_started"),
                    row("executed", ts=NOW + 1)])
        report = self.run_audit()
        self.assertTrue(report["clean"])
        self.assertEqual(report["counts"]["paired_results"], 1)
        self.assertEqual(report["counts"]["orphans"], 0)

    def test_orphan_reported_with_cooldown(self):
        self.write([marker(), row("action_started", argv=["hook", "x"])])
        report = self.run_audit(cooldown_s=900)
        self.assertFalse(report["clean"])
        self.assertEqual(len(report["orphans"]), 1)
        orphan = report["orphans"][0]
        self.assertEqual(orphan["subject"], "lane:lane-1")
        self.assertEqual(orphan["age_s"], 100.0)
        self.assertEqual(orphan["cooldown_until"], NOW + 900)
        self.assertTrue(orphan["still_cooling"])
        self.assertIn("uncertain", orphan["note"])

    def test_orphan_cooldown_expired(self):
        self.write([marker(), row("action_started")])
        report = self.run_audit(now=NOW + 901, cooldown_s=900)
        self.assertFalse(report["orphans"][0]["still_cooling"])

    def test_fifo_pairing_same_fingerprint_two_plans(self):
        # Same action fingerprint in two plans: first plan's result
        # pairs with first started; second plan's started is orphan.
        self.write([
            marker("plan1"), row("action_started", pfp="plan1"),
            row("executed", pfp="plan1", ts=NOW + 1),
            marker("plan2", ts=NOW + 2),
            row("action_started", pfp="plan2", ts=NOW + 3)])
        report = self.run_audit()
        self.assertEqual([o["plan_fingerprint"] for o in report["orphans"]],
                         ["plan2"])
        self.assertEqual(report["counts"]["paired_results"], 1)

    def test_corrupt_lines_collected_rest_still_audited(self):
        self.write([marker(), "{torn", "[1,2]",
                    row("action_started", ts=NOW + 1),
                    row("failed", ts=NOW + 2)])
        report = self.run_audit()
        self.assertFalse(report["clean"])
        self.assertEqual(
            [(c["line"], c["kind"]) for c in report["corrupt"]],
            [(2, "not_json"), (3, "not_object")])
        self.assertEqual(report["counts"]["paired_results"], 1)
        self.assertEqual(report["counts"]["rows"], 3)

    def test_duplicate_consumed_and_consumed_without_actions(self):
        self.write([marker(), marker(ts=NOW + 1),
                    row("action_started", ts=NOW + 2),
                    row("executed", ts=NOW + 3),
                    marker("plan-empty", ts=NOW + 4)])
        kinds = [a["kind"] for a in self.run_audit()["anomalies"]]
        self.assertIn("duplicate_plan_consumed", kinds)
        self.assertIn("consumed_without_actions", kinds)

    def test_unknown_result_and_timestamp_regression(self):
        self.write([marker(), row("mystery", ts=NOW + 5),
                    row("rejected", ts=NOW + 1)])
        kinds = [a["kind"] for a in self.run_audit()["anomalies"]]
        self.assertIn("unknown_result", kinds)
        self.assertIn("timestamp_regression", kinds)

    def test_legacy_results_not_false_positive(self):
        # Pre-M65 rows: results with no started rows at all.
        self.write([row("executed", pfp=None),
                    row("failed", fingerprint="fp2", pfp=None,
                        ts=NOW + 1)])
        report = self.run_audit()
        self.assertTrue(report["clean"])
        self.assertEqual(report["counts"]["legacy_results"], 2)

    def test_result_without_started_after_m65_is_anomaly(self):
        self.write([marker(), row("action_started"),
                    row("executed", ts=NOW + 1),
                    row("executed", fingerprint="fp2",
                        subject="lane:lane-2", ts=NOW + 2)])
        kinds = [a["kind"] for a in self.run_audit()["anomalies"]]
        self.assertIn("result_without_started", kinds)

    def test_missing_ledger_is_clean_empty_and_creates_nothing(self):
        missing = os.path.join(self.tmp, "nope", "recovery.jsonl")
        report = audit.audit_ledger(missing, now=NOW)
        self.assertTrue(report["clean"])
        self.assertFalse(report["ledger_exists"])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "nope")))

    def test_audit_does_not_modify_ledger_bytes(self):
        self.write([marker(), row("action_started")])
        with open(self.ledger, "rb") as handle:
            before = handle.read()
        self.run_audit()
        with open(self.ledger, "rb") as handle:
            self.assertEqual(handle.read(), before)

    def make_plan(self, subjects):
        actions = []
        for subject in subjects:
            episode = NOW - 600
            actions.append({
                "subject": subject, "action": "reschedule_unsent",
                "fingerprint": planner._fingerprint(
                    subject, "reschedule_unsent", episode),
                "reason": "test",
                "evidence": {"episode_started_at": episode},
                "planned_at": NOW})
        return {"schema": planner.SCHEMA, "generated_at": NOW,
                "policy": dict(planner.DEFAULT_POLICY),
                "actions": actions, "skipped": [], "truncated": 0,
                "counts": {"candidates": len(actions),
                           "planned": len(actions), "skipped": 0}}

    def test_plan_check_never_started_and_orphan(self):
        plan = self.make_plan(
            ["lane:lane-1", "lane:lane-2", "lane:lane-3"])
        pfp = executor.plan_fingerprint(plan)
        fps = [a["fingerprint"] for a in plan["actions"]]
        self.write([
            marker(pfp),
            row("action_started", subject="lane:lane-1",
                fingerprint=fps[0], pfp=pfp),
            row("executed", subject="lane:lane-1", fingerprint=fps[0],
                pfp=pfp, ts=NOW + 1),
            row("action_started", subject="lane:lane-2",
                fingerprint=fps[1], pfp=pfp, ts=NOW + 2)])
        report = self.run_audit(plan=plan)
        statuses = [a["status"]
                    for a in report["plan_check"]["actions"]]
        self.assertEqual(statuses,
                         ["executed", "orphan_started", "never_started"])
        self.assertTrue(report["plan_check"]["plan_consumed"])
        self.assertFalse(report["clean"])

    def test_plan_check_all_rejected_is_clean(self):
        plan = self.make_plan(["lane:lane-1"])
        pfp = executor.plan_fingerprint(plan)
        self.write([row("rejected", fingerprint=plan["actions"][0]
                        ["fingerprint"], pfp=pfp)])
        report = self.run_audit(plan=plan)
        self.assertEqual(report["plan_check"]["actions"][0]["status"],
                         "rejected")
        self.assertTrue(report["clean"])

    def test_plan_check_extra_actions_and_missing_marker(self):
        plan = self.make_plan(["lane:lane-1"])
        pfp = executor.plan_fingerprint(plan)
        fp = plan["actions"][0]["fingerprint"]
        self.write([
            row("action_started", fingerprint=fp, pfp=pfp),
            row("executed", fingerprint=fp, pfp=pfp, ts=NOW + 1),
            row("executed", subject="lane:other", fingerprint="fpX",
                pfp=pfp, ts=NOW + 2)])
        report = self.run_audit(plan=plan)
        self.assertTrue(
            report["plan_check"]["missing_consumption_marker"])
        self.assertEqual(len(report["plan_check"]["extra_actions"]), 1)
        self.assertFalse(report["clean"])

    def test_invalid_cooldown_rejected(self):
        self.write([marker()])
        with self.assertRaises(ValueError):
            self.run_audit(cooldown_s=-1)

    def test_cli_exit_codes(self):
        cli = [sys.executable,
               str(ROOT / "bin" / "guardian_recovery_audit.py"),
               "--ledger", self.ledger, "--now", str(NOW + 100)]
        self.write([marker(), row("action_started"),
                    row("executed", ts=NOW + 1)])
        out = subprocess.run(cli, capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertTrue(json.loads(out.stdout)["clean"])
        self.write([marker(), row("action_started")])
        out = subprocess.run(cli, capture_output=True, text=True)
        self.assertEqual(out.returncode, 1)
        out = subprocess.run(cli + ["--cooldown-s", "-5"],
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 2)


if __name__ == "__main__":
    unittest.main()
