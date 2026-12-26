"""M73 tests: bounded recovery-ledger retention (#473)."""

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


def load(name):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "bin" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


executor = load("guardian_recovery_exec")
audit_mod = load("guardian_recovery_audit")
planner = executor.planner

NOW = 1_797_000_000.0
HORIZON = executor.CONSUMED_RETENTION_HORIZON_S


def plan_with(actions, generated_at=NOW):
    return {"schema": planner.SCHEMA, "generated_at": generated_at,
            "policy": dict(planner.DEFAULT_POLICY), "actions": actions,
            "skipped": [], "truncated": 0,
            "counts": {"candidates": len(actions),
                       "planned": len(actions), "skipped": 0}}


def reschedule(subject="lane:lane-1", episode=NOW - 600):
    return {"subject": subject, "action": "reschedule_unsent",
            "fingerprint": planner._fingerprint(
                subject, "reschedule_unsent", episode),
            "reason": "fixture",
            "evidence": {"episode_started_at": episode,
                         "episode_ended_at": NOW - 60, "blocked": 1},
            "planned_at": NOW}


def policy(**overrides):
    base = {"max_actions": 5, "cooldown_s": 900,
            "per_subject_cap": 2,
            "allowed_actions": ["reschedule_unsent", "restart_lane"],
            "hooks": {"reschedule_unsent": {
                "argv": [sys.executable, "-c", "pass"],
                "timeout_s": 10}}}
    base.update(overrides)
    return base


def row(result, pfp, fp, ts, subject="lane:lane-1",
        action="reschedule_unsent"):
    return {"schema": executor.LEDGER_SCHEMA, "result": result,
            "plan_fingerprint": pfp, "fingerprint": fp,
            "subject": subject, "action": action,
            "work_item": None, "executed_at": ts,
            "duration_s": 0.0, "exit_code": 0}


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger = os.path.join(self.tmp.name, "recovery.jsonl")

    def write_rows(self, rows, blanks=0):
        with open(self.ledger, "w", encoding="utf-8") as handle:
            for item in rows:
                handle.write(json.dumps(item, sort_keys=True) + "\n")
            handle.write("\n" * blanks)

    def read_rows(self):
        with open(self.ledger, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle
                    if line.strip()]

    def physical_lines(self):
        with open(self.ledger, encoding="utf-8") as handle:
            return len(handle.readlines())

    def audit(self, plan=None, now=NOW):
        return audit_mod.audit_ledger(
            self.ledger, now=now, cooldown_s=900, plan=plan)

    def execute(self, plan, now=NOW, **kwargs):
        kwargs.setdefault("policy", policy())
        kwargs.setdefault("ledger_path", self.ledger)
        return executor.execute_plan(plan, now=now, **kwargs)

    def test_validate_bounds(self):
        self.assertIsNone(executor.validate_ledger_max_entries(None))
        self.assertEqual(executor.validate_ledger_max_entries(2), 2)
        for bad in (0, 1, -3, True, 2.5, "8",
                    executor.MAX_LEDGER_MAX_ENTRIES + 1):
            with self.assertRaises(ValueError):
                executor.validate_ledger_max_entries(bad)

    def test_default_unchanged_no_retention_field(self):
        outcome = self.execute(plan_with([reschedule()]))
        self.assertNotIn("ledger_retention", outcome)
        rows = self.read_rows()
        self.assertEqual([r["result"] for r in rows],
                         ["plan_consumed", "action_started",
                          "executed"])
        report = self.audit()
        self.assertNotIn("pruned_rows", report["counts"])
        self.assertTrue(report["clean"])

    def test_config_errors_fail_loud(self):
        plan = plan_with([reschedule()])
        with self.assertRaises(ValueError):  # no policy
            executor.execute_plan(
                plan, policy=None, ledger_path=self.ledger,
                now=NOW, ledger_max_entries=8)
        with self.assertRaises(ValueError):  # dry-run
            self.execute(plan, dry_run=True, ledger_max_entries=8)
        with self.assertRaises(ValueError):  # no ledger
            executor.execute_plan(
                plan, policy=policy(), ledger_path=None,
                now=NOW, ledger_max_entries=8)
        with self.assertRaises(ValueError):  # bad bound
            self.execute(plan, ledger_max_entries=1)
        self.assertFalse(os.path.exists(self.ledger))

    def seed_many_plans(self, count=10, start=NOW - 5000):
        rows = []
        for i in range(count):
            pfp = "plan%012d" % i
            fp = "fp%010d" % i
            ts = start + i * 100
            rows.append(row("plan_consumed", pfp, None, ts,
                            subject=None, action=None))
            rows.append(row("action_started", pfp, fp, ts + 1))
            rows.append(row("executed", pfp, fp, ts + 2))
        return rows

    def test_stock_compaction_bounds_and_audit_exact(self):
        rows = self.seed_many_plans(10)
        # One orphan started + one rejected + a blank line.
        rows.append(row("action_started", "planorphan00",
                        "fporphan0000", NOW - 4000))
        rows.append(row("rejected", "planreject00",
                        "fpreject0000", NOW - 3900))
        self.write_rows(rows, blanks=1)
        before = self.audit()
        self.assertEqual(before["counts"]["rows"], 32)
        self.assertEqual(before["counts"]["orphans"], 1)

        outcome = self.execute(plan_with([]), ledger_max_entries=8)
        retention = outcome["ledger_retention"]
        self.assertTrue(retention["compacted"])
        self.assertLessEqual(self.physical_lines(), 8)
        stored = self.read_rows()
        self.assertEqual(stored[0]["result"], "ledger_checkpoint")
        self.assertEqual(retention["pruned_rows"], 25)

        after = self.audit()
        for key in ("rows", "blank_lines", "by_result",
                    "plans_consumed", "paired_results",
                    "legacy_results", "orphans", "anomalies"):
            self.assertEqual(after["counts"][key],
                             before["counts"][key], key)
        self.assertEqual(after["counts"]["pruned_rows"], 25)
        self.assertEqual(after["orphans"], before["orphans"])
        self.assertEqual(
            sorted((a["line"], a["kind"]) for a in after["anomalies"]),
            sorted((a["line"], a["kind"])
                   for a in before["anomalies"]))
        self.assertEqual(after["clean"], before["clean"])

    def test_repeated_compaction_still_exact(self):
        self.write_rows(self.seed_many_plans(20))
        before = self.audit()
        self.execute(plan_with([]), ledger_max_entries=8)
        self.execute(plan_with([]), ledger_max_entries=6)
        self.assertLessEqual(self.physical_lines(), 6)
        after = self.audit()
        self.assertEqual(after["counts"]["rows"],
                         before["counts"]["rows"])
        self.assertEqual(after["counts"]["by_result"],
                         before["counts"]["by_result"])
        self.assertEqual(after["counts"]["plans_consumed"], 20)
        self.assertEqual(after["counts"]["paired_results"], 20)
        self.assertTrue(after["clean"])

    def test_replay_and_cooldown_survive_compaction(self):
        plan = plan_with([reschedule()])
        first = self.execute(plan, ledger_max_entries=4)
        self.assertEqual(first["counts"]["executed"], 1)
        # Pad with other plans so the first plan is pruned.
        self.write_rows(self.read_rows()
                        + self.seed_many_plans(6, start=NOW + 10))
        self.execute(plan_with([]), now=NOW + 700,
                     ledger_max_entries=6)
        stored = self.read_rows()
        self.assertEqual(stored[0]["result"], "ledger_checkpoint")
        self.assertIn(executor.plan_fingerprint(plan),
                      stored[0]["consumed"])
        # Replay inside freshness: refused, zero hooks.
        replay = self.execute(plan, now=NOW + 800,
                              ledger_max_entries=6)
        self.assertEqual(replay["counts"]["executed"], 0)
        self.assertEqual(replay["counts"]["rejected"], 1)
        self.assertIn("already consumed",
                      replay["results"][0]["reason"])
        # Fresh plan, same action fingerprint, inside cooldown
        # of the pruned execution: refused.
        fresh = plan_with([reschedule()], generated_at=NOW + 800)
        cooled = self.execute(fresh, now=NOW + 800,
                              ledger_max_entries=6)
        self.assertEqual(cooled["counts"]["executed"], 0)
        self.assertIn("cooldown", cooled["results"][0]["reason"])

    def test_orphan_cooldown_and_cross_boundary_pairing(self):
        rows = self.seed_many_plans(8)
        rows.append(row("action_started", "planorphan00",
                        "fporphan0000", NOW - 100))
        self.write_rows(rows)
        self.execute(plan_with([]), ledger_max_entries=5)
        report = self.audit()
        self.assertEqual(report["counts"]["orphans"], 1)
        self.assertEqual(report["orphans"][0]["fingerprint"],
                         "fporphan0000")
        # A result appended later pairs with the pruned
        # started row: orphan resolves, paired count exact.
        with open(self.ledger, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(row(
                "executed", "planorphan00", "fporphan0000",
                NOW - 50), sort_keys=True) + "\n")
        report = self.audit()
        self.assertEqual(report["counts"]["orphans"], 0)
        self.assertEqual(report["counts"]["paired_results"], 9)
        self.assertTrue(report["clean"])

    def test_plan_check_exact_after_compaction(self):
        plan = plan_with([reschedule()])
        self.execute(plan)
        self.write_rows(self.read_rows()
                        + self.seed_many_plans(6, start=NOW + 10))
        before = self.audit(plan=plan, now=NOW + 700)
        self.execute(plan_with([]), now=NOW + 700,
                     ledger_max_entries=6)
        after = self.audit(plan=plan, now=NOW + 700)
        self.assertEqual(after["plan_check"], before["plan_check"])
        self.assertTrue(after["plan_check"]["plan_consumed"])
        self.assertEqual(
            after["plan_check"]["actions"][0]["status"], "executed")

    def test_consumed_expiry_only_past_safety_horizon(self):
        old = NOW - HORIZON - 100
        rows = [row("plan_consumed", "planold00000", None, old,
                    subject=None, action=None),
                row("action_started", "planold00000",
                    "fpold0000000", old + 1),
                row("executed", "planold00000", "fpold0000000",
                    old + 2)]
        rows += self.seed_many_plans(6, start=NOW - 1000)
        self.write_rows(rows)
        outcome = self.execute(plan_with([]), ledger_max_entries=6)
        retention = outcome["ledger_retention"]
        self.assertEqual(retention["expired_consumed_plans"], 1)
        self.assertEqual(retention["expired_plans"], 1)
        stored = self.read_rows()
        self.assertNotIn("planold00000", stored[0]["consumed"])
        report = self.audit()
        self.assertEqual(report["counts"]["expired_consumed_plans"], 1)
        # Aggregate counts still cover the pruned history.
        self.assertEqual(report["counts"]["rows"], 21)
        self.assertEqual(report["counts"]["by_result"]["executed"], 7)
        # Cooldown state for the old fingerprint is retained.
        self.assertIn("fpold0000000",
                      stored[0]["latest_executed_at"])

    def test_consumed_within_horizon_never_expires(self):
        recent = NOW - HORIZON + 100
        rows = [row("plan_consumed", "planrecent00", None, recent,
                    subject=None, action=None),
                row("action_started", "planrecent00",
                    "fprecent0000", recent + 1),
                row("executed", "planrecent00", "fprecent0000",
                    recent + 2)]
        rows += self.seed_many_plans(6, start=NOW - 1000)
        self.write_rows(rows)
        outcome = self.execute(plan_with([]), ledger_max_entries=6)
        self.assertEqual(
            outcome["ledger_retention"]["expired_consumed_plans"], 0)
        self.assertIn("planrecent00",
                      self.read_rows()[0]["consumed"])

    def test_corrupt_stock_fails_closed_bytes_unchanged(self):
        self.write_rows(self.seed_many_plans(6))
        with open(self.ledger, "a", encoding="utf-8") as handle:
            handle.write("{not json\n")
        with open(self.ledger, "rb") as handle:
            before = handle.read()
        with self.assertRaises(ValueError):
            self.execute(plan_with([reschedule()]),
                         ledger_max_entries=6)
        with open(self.ledger, "rb") as handle:
            self.assertEqual(handle.read(), before)

    def test_malformed_checkpoint_fails_closed_and_audits(self):
        self.write_rows(self.seed_many_plans(6))
        self.execute(plan_with([]), ledger_max_entries=6)
        stored = self.read_rows()
        stored[0]["consumed"] = ["not", "a", "map"]
        self.write_rows(stored)
        with self.assertRaises(ValueError):
            self.execute(plan_with([reschedule()]),
                         ledger_max_entries=6)
        report = self.audit()
        self.assertFalse(report["clean"])
        self.assertIn("malformed_checkpoint",
                      [a["kind"] for a in report["anomalies"]])

    def test_execution_appends_stay_bounded(self):
        self.write_rows(self.seed_many_plans(10))
        outcome = self.execute(plan_with([reschedule()]),
                               ledger_max_entries=5)
        self.assertEqual(outcome["counts"]["executed"], 1)
        self.assertLessEqual(self.physical_lines(), 5)
        self.assertLessEqual(
            outcome["ledger_retention"]["physical_after"], 5)
        report = self.audit()
        self.assertEqual(report["counts"]["rows"], 33)
        self.assertTrue(report["clean"])

    def test_anomalies_preserved_across_compaction(self):
        rows = self.seed_many_plans(6)
        rows.append(row("plan_consumed", "plan%012d" % 0, None,
                        NOW - 300, subject=None, action=None))
        rows.append(row("mystery", "planmystery0", "fpmystery00",
                        NOW - 200))
        rows.append(row("executed", "planlost0000", "fplost00000",
                        NOW - 100))
        self.write_rows(rows)
        before = self.audit()
        kinds_before = sorted(a["kind"] for a in before["anomalies"])
        self.assertIn("duplicate_plan_consumed", kinds_before)
        self.assertIn("unknown_result", kinds_before)
        self.assertIn("result_without_started", kinds_before)
        self.execute(plan_with([]), ledger_max_entries=5)
        after = self.audit()
        self.assertEqual(sorted(a["kind"] for a in after["anomalies"]),
                         kinds_before)
        self.assertEqual(after["counts"]["anomalies"],
                         before["counts"]["anomalies"])
        self.assertFalse(after["clean"])

    def test_cli_config_error_exit_2(self):
        plan_path = os.path.join(self.tmp.name, "plan.json")
        policy_path = os.path.join(self.tmp.name, "policy.json")
        with open(plan_path, "w", encoding="utf-8") as handle:
            json.dump(plan_with([reschedule()]), handle)
        with open(policy_path, "w", encoding="utf-8") as handle:
            json.dump(policy(), handle)
        proc = subprocess.run(
            [sys.executable,
             str(ROOT / "bin" / "guardian_recovery_exec.py"),
             "--plan", plan_path, "--policy", policy_path,
             "--ledger", self.ledger, "--dry-run",
             "--ledger-max-entries", "8"],
            capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("dry-run", proc.stdout)


if __name__ == "__main__":
    unittest.main()
