"""M48 slice 2 tests: bounded recovery executor (#348)."""

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bin"))
spec = importlib.util.spec_from_file_location(
    "guardian_recovery_exec", ROOT / "bin" / "guardian_recovery_exec.py")
executor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(executor)
planner = executor.planner

NOW = 1_797_000_000.0


def plan_with(actions):
    return {"schema": planner.SCHEMA, "generated_at": NOW,
            "policy": dict(planner.DEFAULT_POLICY), "actions": actions,
            "skipped": [], "truncated": 0,
            "counts": {"candidates": len(actions),
                       "planned": len(actions), "skipped": 0}}


def reschedule(subject="lane:lane-1", episode=NOW - 600, work_item=None):
    if work_item:
        evidence = {"work_item": work_item,
                    "submission_state": "unsent"}
        seed = "work:%s" % work_item
    else:
        evidence = {"episode_started_at": episode,
                    "episode_ended_at": NOW - 60, "blocked": 1}
        seed = episode
    return {"subject": subject, "action": "reschedule_unsent",
            "fingerprint": planner._fingerprint(
                subject, "reschedule_unsent", seed),
            "reason": "fixture", "evidence": evidence,
            "planned_at": NOW}


def policy(argv=None, **overrides):
    base = {"max_actions": 5, "cooldown_s": 900, "per_subject_cap": 2,
            "allowed_actions": ["reschedule_unsent", "restart_lane"],
            "hooks": {"reschedule_unsent": {
                "argv": argv or [sys.executable, "-c",
                                 "import sys; print(sys.argv[1])",
                                 "{subject}"],
                "timeout_s": 10}}}
    base.update(overrides)
    return base


class RecoveryExecTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger = os.path.join(self.tmp.name, "recovery.jsonl")

    def read_ledger(self):
        with open(self.ledger, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def test_executes_plan_action_and_appends_ledger(self):
        outcome = executor.execute_plan(
            plan_with([reschedule()]), policy=policy(),
            ledger_path=self.ledger, now=NOW)
        self.assertEqual(outcome["counts"]["executed"], 1)
        rows = self.read_ledger()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        for field in ("action", "fingerprint", "subject", "result",
                      "duration_s", "executed_at"):
            self.assertIn(field, row)
        self.assertEqual(row["result"], "executed")
        self.assertEqual(row["exit_code"], 0)
        self.assertIn("lane:lane-1", row["stdout_tail"])

    def test_no_policy_executes_nothing(self):
        outcome = executor.execute_plan(
            plan_with([reschedule()]), policy=None,
            ledger_path=self.ledger, now=NOW)
        self.assertEqual(outcome["counts"]["executed"], 0)
        self.assertFalse(os.path.exists(self.ledger))

    def test_no_hook_rejected_nothing_runs(self):
        outcome = executor.execute_plan(
            plan_with([reschedule()]),
            policy=policy(hooks={}), ledger_path=self.ledger, now=NOW)
        self.assertEqual(outcome["results"][0]["result"], "rejected")
        self.assertIn("no command hook", outcome["results"][0]["reason"])

    def test_kill_and_unknown_actions_rejected(self):
        for bad in ("kill", "kill_inflight", "drain_clear"):
            entry = reschedule()
            entry["action"] = bad
            outcome = executor.execute_plan(
                plan_with([entry]), policy=policy(),
                ledger_path=self.ledger, now=NOW)
            self.assertEqual(outcome["results"][0]["result"], "rejected")
            self.assertEqual(outcome["counts"]["executed"], 0)

    def test_action_outside_allowed_actions_rejected(self):
        outcome = executor.execute_plan(
            plan_with([reschedule()]),
            policy=policy(allowed_actions=["restart_lane"]),
            ledger_path=self.ledger, now=NOW)
        self.assertEqual(outcome["results"][0]["result"], "rejected")
        self.assertIn("allowed_actions", outcome["results"][0]["reason"])

    def test_tampered_fingerprint_rejected(self):
        entry = reschedule()
        entry["fingerprint"] = "0" * 12
        outcome = executor.execute_plan(
            plan_with([entry]), policy=policy(),
            ledger_path=self.ledger, now=NOW)
        self.assertEqual(outcome["results"][0]["result"], "rejected")
        self.assertIn("fingerprint mismatch",
                      outcome["results"][0]["reason"])

    def test_unverifiable_fingerprint_rejected(self):
        entry = reschedule()
        entry["evidence"] = {"blocked": 1}
        outcome = executor.execute_plan(
            plan_with([entry]), policy=policy(),
            ledger_path=self.ledger, now=NOW)
        self.assertEqual(outcome["results"][0]["result"], "rejected")
        self.assertIn("cannot be re-validated",
                      outcome["results"][0]["reason"])

    def test_max_actions_budget_rejects_beyond(self):
        actions = [reschedule(episode=NOW - 600 - i) for i in range(3)]
        outcome = executor.execute_plan(
            plan_with(actions), policy=policy(max_actions=1),
            ledger_path=self.ledger, now=NOW)
        results = [r["result"] for r in outcome["results"]]
        self.assertEqual(results, ["executed", "rejected", "rejected"])
        self.assertIn("max_actions", outcome["results"][1]["reason"])

    def test_per_subject_cap_rejects_beyond(self):
        actions = [reschedule(episode=NOW - 600 - i) for i in range(3)]
        outcome = executor.execute_plan(
            plan_with(actions), policy=policy(per_subject_cap=1),
            ledger_path=self.ledger, now=NOW)
        results = [r["result"] for r in outcome["results"]]
        self.assertEqual(results, ["executed", "rejected", "rejected"])
        self.assertIn("per_subject_cap", outcome["results"][1]["reason"])

    def test_cooldown_rejects_repeat_from_ledger(self):
        executor.execute_plan(plan_with([reschedule()]), policy=policy(),
                              ledger_path=self.ledger, now=NOW)
        outcome = executor.execute_plan(
            plan_with([reschedule()]), policy=policy(),
            ledger_path=self.ledger, now=NOW + 60)
        self.assertEqual(outcome["results"][0]["result"], "rejected")
        self.assertIn("cooldown", outcome["results"][0]["reason"])
        self.assertEqual(len(self.read_ledger()), 2)

    def test_shell_metachar_subject_is_single_argv_no_injection(self):
        marker = os.path.join(self.tmp.name, "pwned")
        evil = "lane:x; touch %s; $(touch %s)" % (marker, marker)
        entry = reschedule(subject=evil)
        argv = [sys.executable, "-c",
                "import sys; print(sys.argv[1])", "{subject}"]
        outcome = executor.execute_plan(
            plan_with([entry]), policy=policy(argv=argv),
            ledger_path=self.ledger, now=NOW)
        self.assertEqual(outcome["counts"]["executed"], 1)
        self.assertFalse(os.path.exists(marker))
        self.assertIn(evil, outcome["results"][0]["stdout_tail"])

    def test_work_item_placeholder(self):
        entry = reschedule(work_item="wi-42")
        argv = [sys.executable, "-c",
                "import sys; print(sys.argv[1], sys.argv[2])",
                "{subject}", "{work_item}"]
        outcome = executor.execute_plan(
            plan_with([entry]), policy=policy(argv=argv),
            ledger_path=self.ledger, now=NOW)
        self.assertEqual(outcome["counts"]["executed"], 1)
        self.assertIn("wi-42", outcome["results"][0]["stdout_tail"])
        self.assertEqual(outcome["results"][0]["work_item"], "wi-42")

    def test_timeout_recorded_not_retried(self):
        argv = [sys.executable, "-c", "import time; time.sleep(5)"]
        pol = policy(argv=argv)
        pol["hooks"]["reschedule_unsent"]["timeout_s"] = 0.2
        outcome = executor.execute_plan(
            plan_with([reschedule()]), policy=pol,
            ledger_path=self.ledger, now=NOW)
        self.assertEqual(outcome["results"][0]["result"], "timeout")
        self.assertEqual(len(self.read_ledger()), 1)

    def test_failure_recorded_not_retried(self):
        argv = [sys.executable, "-c", "import sys; sys.exit(3)"]
        outcome = executor.execute_plan(
            plan_with([reschedule()]), policy=policy(argv=argv),
            ledger_path=self.ledger, now=NOW)
        row = outcome["results"][0]
        self.assertEqual(row["result"], "failed")
        self.assertEqual(row["exit_code"], 3)
        self.assertEqual(len(self.read_ledger()), 1)

    def test_dry_run_executes_nothing_writes_no_ledger(self):
        marker = os.path.join(self.tmp.name, "ran")
        argv = [sys.executable, "-c",
                "open(%r, 'w').write('x')" % marker]
        outcome = executor.execute_plan(
            plan_with([reschedule()]), policy=policy(argv=argv),
            ledger_path=self.ledger, dry_run=True, now=NOW)
        self.assertEqual(outcome["results"][0]["result"],
                         "would_execute")
        self.assertFalse(os.path.exists(marker))
        self.assertFalse(os.path.exists(self.ledger))

    def test_execution_requires_ledger(self):
        with self.assertRaises(ValueError):
            executor.execute_plan(plan_with([reschedule()]),
                                  policy=policy(), now=NOW)

    def test_malformed_plan_and_policy_fail_loud(self):
        with self.assertRaises(ValueError):
            executor.execute_plan({"schema": "nope", "actions": []},
                                  policy=policy(),
                                  ledger_path=self.ledger, now=NOW)
        with self.assertRaises(ValueError):
            executor.execute_plan(
                plan_with([reschedule()]),
                policy=policy(hooks={"kill": {"argv": ["true"]}}),
                ledger_path=self.ledger, now=NOW)
        with self.assertRaises(ValueError):
            executor.execute_plan(
                plan_with([reschedule()]),
                policy=policy(argv=["echo", "{prompt}"]),
                ledger_path=self.ledger, now=NOW)
        with self.assertRaises(ValueError):
            executor.execute_plan(
                plan_with([reschedule()]),
                policy=policy(argv="echo hi"),
                ledger_path=self.ledger, now=NOW)

    def test_cli_dry_run_and_execute(self):
        plan_path = os.path.join(self.tmp.name, "plan.json")
        policy_path = os.path.join(self.tmp.name, "policy.json")
        with open(plan_path, "w", encoding="utf-8") as handle:
            json.dump(plan_with([reschedule()]), handle)
        with open(policy_path, "w", encoding="utf-8") as handle:
            json.dump(policy(), handle)
        rc = executor.main(["--plan", plan_path, "--policy", policy_path,
                            "--ledger", self.ledger, "--dry-run",
                            "--now", str(NOW)])
        self.assertEqual(rc, 0)
        self.assertFalse(os.path.exists(self.ledger))
        rc = executor.main(["--plan", plan_path, "--policy", policy_path,
                            "--ledger", self.ledger, "--now", str(NOW)])
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.read_ledger()), 1)
        rc = executor.main(["--plan", plan_path,
                            "--ledger", self.ledger, "--now", str(NOW)])
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.read_ledger()), 1)

    # M62 plan freshness gate
    def test_stale_plan_rejected_and_recorded(self):
        plan = plan_with([reschedule()])
        plan["generated_at"] = NOW - 901
        outcome = executor.execute_plan(
            plan, policy=policy(), ledger_path=self.ledger, now=NOW)
        self.assertEqual(outcome["counts"]["executed"], 0)
        self.assertEqual(outcome["counts"]["rejected"], 1)
        self.assertIn("stale plan", outcome["results"][0]["reason"])
        rows = self.read_ledger()
        self.assertEqual(rows[0]["result"], "rejected")

    def test_stale_plan_dry_run_rejected_no_ledger(self):
        plan = plan_with([reschedule()])
        plan["generated_at"] = NOW - 100000
        outcome = executor.execute_plan(
            plan, policy=policy(), ledger_path=self.ledger,
            dry_run=True, now=NOW)
        self.assertEqual(outcome["counts"]["would_execute"], 0)
        self.assertEqual(outcome["counts"]["rejected"], 1)
        self.assertFalse(os.path.exists(self.ledger))

    def test_future_and_malformed_generated_at_rejected(self):
        for bad in (NOW + 3600, None, "soon", float("inf"), True):
            plan = plan_with([reschedule()])
            plan["generated_at"] = bad
            outcome = executor.execute_plan(
                plan, policy=policy(), ledger_path=self.ledger,
                dry_run=True, now=NOW)
            self.assertEqual(outcome["counts"]["rejected"], 1, bad)
            self.assertEqual(outcome["counts"]["would_execute"], 0, bad)

    def test_small_future_skew_and_boundary_age_ok(self):
        for generated in (NOW + 30, NOW - 900):
            plan = plan_with([reschedule()])
            plan["generated_at"] = generated
            outcome = executor.execute_plan(
                plan, policy=policy(), ledger_path=self.ledger,
                dry_run=True, now=NOW)
            self.assertEqual(outcome["counts"]["would_execute"], 1,
                             generated)

    def test_empty_stale_plan_not_rejected(self):
        plan = plan_with([])
        plan["generated_at"] = NOW - 100000
        outcome = executor.execute_plan(
            plan, policy=policy(), ledger_path=self.ledger, now=NOW)
        self.assertEqual(outcome["counts"]["rejected"], 0)

    def test_max_plan_age_policy_override_and_validation(self):
        plan = plan_with([reschedule()])
        plan["generated_at"] = NOW - 5000
        outcome = executor.execute_plan(
            plan, policy=policy(max_plan_age_s=7200),
            ledger_path=self.ledger, dry_run=True, now=NOW)
        self.assertEqual(outcome["counts"]["would_execute"], 1)
        for bad in (0, -1, 86401, "900", float("nan")):
            with self.assertRaises(ValueError):
                planner.merge_policy({"max_plan_age_s": bad})
        self.assertEqual(
            planner.merge_policy({})["max_plan_age_s"], 900)


if __name__ == "__main__":
    unittest.main()
