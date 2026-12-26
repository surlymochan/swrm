"""M74 tests: checkpoint state-horizon expiry (#478)."""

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
H = 3600  # state horizon; policy cooldown 900 <= H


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


class StateHorizonTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger = os.path.join(self.tmp.name, "recovery.jsonl")

    def write_rows(self, rows):
        with open(self.ledger, "w", encoding="utf-8") as handle:
            for item in rows:
                handle.write(json.dumps(item, sort_keys=True) + "\n")

    def read_rows(self):
        with open(self.ledger, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle
                    if line.strip()]

    def ledger_bytes(self):
        with open(self.ledger, "rb") as handle:
            return handle.read()

    def audit(self, plan=None, now=NOW):
        return audit_mod.audit_ledger(
            self.ledger, now=now, cooldown_s=900, plan=plan)

    def execute(self, plan, now=NOW, **kwargs):
        kwargs.setdefault("policy", policy())
        kwargs.setdefault("ledger_path", self.ledger)
        return executor.execute_plan(plan, now=now, **kwargs)

    def seed_old_plans(self, count, start):
        rows = []
        for i in range(count):
            pfp = "plan%012d" % i
            fp = "fp%010d" % i
            ts = start + i * 10
            rows.append(row("plan_consumed", pfp, None, ts,
                            subject=None, action=None))
            rows.append(row("action_started", pfp, fp, ts + 1))
            rows.append(row("executed", pfp, fp, ts + 2))
        return rows

    def test_validate_bounds(self):
        self.assertIsNone(
            executor.validate_ledger_state_horizon(None))
        self.assertEqual(
            executor.validate_ledger_state_horizon(1), 1)
        for bad in (0, -3, True, 2.5, "3600",
                    executor.MAX_STATE_HORIZON_S + 1):
            with self.assertRaises(ValueError):
                executor.validate_ledger_state_horizon(bad)

    def test_config_errors_fail_loud_bytes_unchanged(self):
        self.write_rows(self.seed_old_plans(4, NOW - 1000))
        before = self.ledger_bytes()
        plan = plan_with([reschedule()])
        with self.assertRaises(ValueError):  # horizon w/o bound
            self.execute(plan, ledger_state_horizon_seconds=H)
        with self.assertRaises(ValueError):  # cooldown > horizon
            self.execute(plan, policy=policy(cooldown_s=H + 1),
                         ledger_max_entries=6,
                         ledger_state_horizon_seconds=H)
        with self.assertRaises(ValueError):  # dry-run
            self.execute(plan, dry_run=True, ledger_max_entries=6,
                         ledger_state_horizon_seconds=H)
        with self.assertRaises(ValueError):  # bad horizon
            self.execute(plan, ledger_max_entries=6,
                         ledger_state_horizon_seconds=0)
        self.assertEqual(self.ledger_bytes(), before)

    def test_default_no_horizon_state_never_expires(self):
        # M73 behaviour: very old cooldown state is retained
        # and the checkpoint carries no M74 fields.
        self.write_rows(self.seed_old_plans(8, NOW - 200000))
        outcome = self.execute(plan_with([]), ledger_max_entries=6)
        self.assertNotIn("state_horizon_s",
                         outcome["ledger_retention"])
        checkpoint = self.read_rows()[0]
        self.assertNotIn("cooldown_horizon_s", checkpoint)
        self.assertEqual(len(checkpoint["latest_executed_at"]), 6)
        report = self.audit()
        self.assertNotIn("cooldown_horizon_s", report["counts"])

    def test_old_state_expires_counted_and_bytes_shrink(self):
        self.write_rows(self.seed_old_plans(30, NOW - 200000))
        outcome = self.execute(
            plan_with([]), ledger_max_entries=6,
            ledger_state_horizon_seconds=H)
        retention = outcome["ledger_retention"]
        self.assertEqual(retention["state_horizon_s"], H)
        # 30 plans pruned into checkpoint minus retained tail:
        # every pruned fingerprint is past the horizon.
        self.assertGreater(
            retention["expired_cooldown_fingerprints"], 20)
        self.assertGreater(retention["expired_plan_refs"], 20)
        checkpoint = self.read_rows()[0]
        self.assertEqual(checkpoint["cooldown_horizon_s"], H)
        self.assertEqual(checkpoint["latest_executed_at"], {})
        self.assertEqual(checkpoint["pruned_plans"], {})
        report = self.audit()
        self.assertEqual(report["counts"]["cooldown_horizon_s"], H)
        self.assertEqual(
            report["counts"]["expired_cooldown_fingerprints"],
            retention["expired_cooldown_fingerprints"])
        # Aggregate history still exact.
        self.assertEqual(report["counts"]["rows"], 90)
        self.assertEqual(report["counts"]["by_result"]["executed"],
                         30)
        self.assertTrue(report["clean"])

    def test_within_horizon_cooldown_and_orphan_retained(self):
        rows = self.seed_old_plans(6, NOW - 1000)
        rows.append(row("action_started", "planorphan00",
                        "fporphan0000", NOW - 500))
        self.write_rows(rows)
        outcome = self.execute(
            plan_with([]), ledger_max_entries=5,
            ledger_state_horizon_seconds=H)
        self.assertEqual(
            outcome["ledger_retention"]
            ["expired_cooldown_fingerprints"], 0)
        self.assertEqual(
            outcome["ledger_retention"]["expired_orphans"], 0)
        report = self.audit()
        self.assertEqual(report["counts"]["orphans"], 1)
        # Fresh plan reusing a pruned fingerprint inside
        # cooldown is still refused.
        fp = "fp%010d" % 0
        action = reschedule()
        action["fingerprint"] = fp
        # Fingerprint must recompute; instead drive cooldown
        # via a real execution then prune it within horizon.
        self.write_rows([])
        plan = plan_with([reschedule()])
        self.execute(plan, ledger_max_entries=4,
                     ledger_state_horizon_seconds=H)
        self.write_rows(self.read_rows()
                        + self.seed_old_plans(6, NOW + 10))
        self.execute(plan_with([]), now=NOW + 700,
                     ledger_max_entries=6,
                     ledger_state_horizon_seconds=H)
        fresh = plan_with([reschedule()], generated_at=NOW + 800)
        cooled = self.execute(fresh, now=NOW + 800,
                              ledger_max_entries=6,
                              ledger_state_horizon_seconds=H)
        self.assertEqual(cooled["counts"]["executed"], 0)
        self.assertIn("cooldown", cooled["results"][0]["reason"])

    def test_expired_fingerprint_can_execute_again(self):
        # Same action executed long ago; after horizon expiry
        # (cooldown 900 <= H) it may run again -- the entry
        # could not have rejected it anyway.
        action = reschedule(episode=NOW - 200000)
        old = NOW - 200000
        rows = [row("plan_consumed", "planold00000", None, old,
                    subject=None, action=None),
                row("action_started", "planold00000",
                    action["fingerprint"], old + 1),
                row("executed", "planold00000",
                    action["fingerprint"], old + 2)]
        rows += self.seed_old_plans(6, NOW - 1000)
        self.write_rows(rows)
        fresh = plan_with([action], generated_at=NOW)
        outcome = self.execute(fresh, ledger_max_entries=6,
                               ledger_state_horizon_seconds=H)
        self.assertEqual(outcome["counts"]["executed"], 1)

    def test_horizon_guard_fails_closed_later(self):
        self.write_rows(self.seed_old_plans(8, NOW - 200000))
        self.execute(plan_with([]), ledger_max_entries=6,
                     ledger_state_horizon_seconds=H)
        before = self.ledger_bytes()
        big = policy(cooldown_s=H + 1)
        with self.assertRaises(ValueError):  # no horizon flag
            self.execute(plan_with([reschedule()]), policy=big)
        with self.assertRaises(ValueError):  # dry-run too
            self.execute(plan_with([reschedule()]), policy=big,
                         dry_run=True)
        with self.assertRaises(ValueError):  # larger horizon
            self.execute(plan_with([reschedule()]), policy=big,
                         ledger_max_entries=6,
                         ledger_state_horizon_seconds=H * 2)
        self.assertEqual(self.ledger_bytes(), before)
        # Cooldown within the recorded horizon still works.
        outcome = self.execute(plan_with([]))
        self.assertEqual(outcome["counts"]["planned"], 0)

    def test_anomaly_orphan_legacy_expiry_counted(self):
        old = NOW - 200000
        rows = [row("executed", "planlegacy00", "fplegacy0000",
                    old)]  # legacy: before any started row
        rows += self.seed_old_plans(6, old + 100)
        rows.append(row("action_started", "planorphan00",
                        "fporphan0000", old + 500))
        rows.append(row("mystery", "planmystery0", "fpmystery00",
                        old + 600))
        tail = self.seed_old_plans(2, NOW - 100)
        for item in tail:  # distinct plans, no duplicate pfp
            item["plan_fingerprint"] += "x"
            if item["fingerprint"]:
                item["fingerprint"] += "x"
        rows += tail
        self.write_rows(rows)
        before = self.audit()
        self.assertEqual(before["counts"]["legacy_results"], 1)
        self.assertEqual(before["counts"]["orphans"], 1)
        self.assertGreaterEqual(before["counts"]["anomalies"], 1)
        outcome = self.execute(
            plan_with([]), ledger_max_entries=5,
            ledger_state_horizon_seconds=H)
        retention = outcome["ledger_retention"]
        self.assertEqual(retention["expired_orphans"], 1)
        self.assertEqual(retention["expired_legacy_results"], 1)
        self.assertGreaterEqual(retention["expired_anomalies"], 1)
        report = self.audit()
        self.assertEqual(report["counts"]["orphans"], 0)
        self.assertEqual(report["counts"]["expired_orphans"], 1)
        # Legacy total stays exact via the expired count.
        self.assertEqual(report["counts"]["legacy_results"], 1)
        self.assertEqual(report["counts"]["expired_legacy_results"],
                         1)
        self.assertEqual(
            report["counts"]["anomalies"]
            + report["counts"]["expired_anomalies"],
            before["counts"]["anomalies"])

    def test_no_timestamp_state_never_expires(self):
        rows = self.seed_old_plans(6, NOW - 200000)
        bad = row("action_started", "planorphan00",
                  "fporphan0000", None)
        rows.append(bad)
        self.write_rows(rows)
        outcome = self.execute(
            plan_with([]), ledger_max_entries=5,
            ledger_state_horizon_seconds=H)
        self.assertEqual(
            outcome["ledger_retention"]["expired_orphans"], 0)
        report = self.audit()
        self.assertEqual(report["counts"]["orphans"], 1)

    def test_plan_check_flags_expired_detail(self):
        # Plan consumed 10000s ago: inside the 86460s
        # anti-replay window but past the 3600s state
        # horizon, so its pruned refs expire while its
        # consumed identity is retained.
        action = reschedule(episode=NOW - 10000)
        plan = plan_with([action], generated_at=NOW - 10000)
        pfp = executor.plan_fingerprint(plan)
        old = NOW - 10000
        rows = [row("plan_consumed", pfp, None, old,
                    subject=None, action=None),
                row("action_started", pfp, action["fingerprint"],
                    old + 1),
                row("executed", pfp, action["fingerprint"],
                    old + 2)]
        rows += self.seed_old_plans(6, NOW - 1000)
        self.write_rows(rows)
        self.execute(plan_with([]), ledger_max_entries=6,
                     ledger_state_horizon_seconds=H)
        report = self.audit(plan=plan)
        self.assertGreater(
            report["plan_check"]["pruned_detail_expired_refs"], 0)
        self.assertGreater(
            report["counts"]["expired_plan_refs"], 0)

    def test_malformed_horizon_fields_fail_closed(self):
        self.write_rows(self.seed_old_plans(8, NOW - 200000))
        self.execute(plan_with([]), ledger_max_entries=6,
                     ledger_state_horizon_seconds=H)
        stored = self.read_rows()
        stored[0]["expired_orphans"] = "many"
        self.write_rows(stored)
        with self.assertRaises(ValueError):
            self.execute(plan_with([reschedule()]))
        report = self.audit()
        self.assertIn("malformed_checkpoint",
                      [a["kind"] for a in report["anomalies"]])

    def test_repeated_compaction_counts_accumulate(self):
        self.write_rows(self.seed_old_plans(20, NOW - 200000))
        first = self.execute(plan_with([]), ledger_max_entries=8,
                             ledger_state_horizon_seconds=H)
        second = self.execute(plan_with([]), ledger_max_entries=6,
                              ledger_state_horizon_seconds=H)
        self.assertGreaterEqual(
            second["ledger_retention"]
            ["expired_cooldown_fingerprints"],
            first["ledger_retention"]
            ["expired_cooldown_fingerprints"])
        report = self.audit()
        self.assertEqual(report["counts"]["rows"], 60)
        self.assertTrue(report["clean"])

    def test_cli_cooldown_over_horizon_exit_2(self):
        plan_path = os.path.join(self.tmp.name, "plan.json")
        policy_path = os.path.join(self.tmp.name, "policy.json")
        with open(plan_path, "w", encoding="utf-8") as handle:
            json.dump(plan_with([reschedule()]), handle)
        with open(policy_path, "w", encoding="utf-8") as handle:
            json.dump(policy(cooldown_s=H + 1), handle)
        proc = subprocess.run(
            [sys.executable,
             str(ROOT / "bin" / "guardian_recovery_exec.py"),
             "--plan", plan_path, "--policy", policy_path,
             "--ledger", self.ledger, "--now", str(NOW),
             "--ledger-max-entries", "6",
             "--ledger-state-horizon-seconds", str(H)],
            capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("cooldown", proc.stdout)
        self.assertFalse(os.path.exists(self.ledger))


if __name__ == "__main__":
    unittest.main()
