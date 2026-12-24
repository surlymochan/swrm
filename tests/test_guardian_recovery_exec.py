"""M48 slice 2 tests: bounded recovery executor (#348)."""

import contextlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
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
        self.assertEqual(len(rows), 3)  # marker + started + action row
        self.assertEqual(rows[1]["result"], "action_started")
        self.assertEqual(rows[0]["result"], "plan_consumed")
        row = rows[2]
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
        # A newly minted plan (different plan_fingerprint, same
        # action fingerprint) is still cooldown-bound (M63 replay
        # of the identical plan is covered separately).
        fresh = plan_with([reschedule()])
        fresh["generated_at"] = NOW + 60
        outcome = executor.execute_plan(
            fresh, policy=policy(),
            ledger_path=self.ledger, now=NOW + 60)
        self.assertEqual(outcome["results"][0]["result"], "rejected")
        self.assertIn("cooldown", outcome["results"][0]["reason"])
        self.assertEqual(len(self.read_ledger()), 4)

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
        self.assertEqual(len(self.read_ledger()), 3)

    def test_failure_recorded_not_retried(self):
        argv = [sys.executable, "-c", "import sys; sys.exit(3)"]
        outcome = executor.execute_plan(
            plan_with([reschedule()]), policy=policy(argv=argv),
            ledger_path=self.ledger, now=NOW)
        row = outcome["results"][0]
        self.assertEqual(row["result"], "failed")
        self.assertEqual(row["exit_code"], 3)
        self.assertEqual(len(self.read_ledger()), 3)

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
        self.assertEqual(len(self.read_ledger()), 3)
        rc = executor.main(["--plan", plan_path,
                            "--ledger", self.ledger, "--now", str(NOW)])
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.read_ledger()), 3)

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

    # M63 single-consumption anti-replay (#423)
    def marker_policy(self, marker, **overrides):
        argv = [sys.executable, "-c",
                "open(%r, 'a').write('ran\\n')" % marker]
        return policy(argv=argv, cooldown_s=0, **overrides)

    def marker_lines(self, marker):
        if not os.path.exists(marker):
            return 0
        with open(marker, encoding="utf-8") as handle:
            return len(handle.read().splitlines())

    def test_first_execution_consumes_and_marks_ledger(self):
        marker = os.path.join(self.tmp.name, "ran")
        plan = plan_with([reschedule()])
        outcome = executor.execute_plan(
            plan, policy=self.marker_policy(marker),
            ledger_path=self.ledger, now=NOW)
        self.assertEqual(outcome["counts"]["executed"], 1)
        pfp = executor.plan_fingerprint(plan)
        self.assertEqual(outcome["plan_fingerprint"], pfp)
        rows = self.read_ledger()
        self.assertEqual([r["result"] for r in rows],
                         ["plan_consumed", "action_started",
                          "executed"])
        self.assertTrue(all(r["plan_fingerprint"] == pfp
                            for r in rows))
        self.assertEqual(self.marker_lines(marker), 1)

    def test_replay_same_plan_rejected_zero_actions(self):
        marker = os.path.join(self.tmp.name, "ran")
        plan = plan_with([reschedule()])
        pol = self.marker_policy(marker)
        executor.execute_plan(plan, policy=pol,
                              ledger_path=self.ledger, now=NOW)
        # cooldown_s=0 and still inside the freshness window: only
        # single-consumption can block this replay.
        outcome = executor.execute_plan(
            plan, policy=pol, ledger_path=self.ledger, now=NOW + 10)
        self.assertEqual(outcome["counts"]["executed"], 0)
        self.assertEqual(outcome["counts"]["rejected"], 1)
        self.assertIn("already consumed",
                      outcome["results"][0]["reason"])
        self.assertEqual(self.marker_lines(marker), 1)
        rows = self.read_ledger()
        self.assertEqual(rows[-1]["result"], "rejected")
        self.assertEqual(rows[-1]["plan_fingerprint"],
                         executor.plan_fingerprint(plan))

    def test_dry_run_does_not_consume_then_real_executes(self):
        marker = os.path.join(self.tmp.name, "ran")
        plan = plan_with([reschedule()])
        pol = self.marker_policy(marker)
        outcome = executor.execute_plan(
            plan, policy=pol, ledger_path=self.ledger,
            dry_run=True, now=NOW)
        self.assertEqual(outcome["counts"]["would_execute"], 1)
        self.assertFalse(os.path.exists(self.ledger))
        outcome = executor.execute_plan(
            plan, policy=pol, ledger_path=self.ledger, now=NOW)
        self.assertEqual(outcome["counts"]["executed"], 1)
        self.assertEqual(self.marker_lines(marker), 1)

    def test_dry_run_of_consumed_plan_rejected_writes_nothing(self):
        marker = os.path.join(self.tmp.name, "ran")
        plan = plan_with([reschedule()])
        pol = self.marker_policy(marker)
        executor.execute_plan(plan, policy=pol,
                              ledger_path=self.ledger, now=NOW)
        with open(self.ledger, "rb") as handle:
            before = handle.read()
        outcome = executor.execute_plan(
            plan, policy=pol, ledger_path=self.ledger,
            dry_run=True, now=NOW + 10)
        self.assertEqual(outcome["counts"]["would_execute"], 0)
        self.assertEqual(outcome["counts"]["rejected"], 1)
        with open(self.ledger, "rb") as handle:
            self.assertEqual(handle.read(), before)

    def test_changed_plan_content_new_fingerprint_executes(self):
        marker = os.path.join(self.tmp.name, "ran")
        pol = self.marker_policy(marker)
        plan = plan_with([reschedule()])
        executor.execute_plan(plan, policy=pol,
                              ledger_path=self.ledger, now=NOW)
        changed = plan_with([reschedule(episode=NOW - 300)])
        changed["generated_at"] = NOW + 10
        self.assertNotEqual(executor.plan_fingerprint(plan),
                            executor.plan_fingerprint(changed))
        outcome = executor.execute_plan(
            changed, policy=pol, ledger_path=self.ledger,
            now=NOW + 10)
        self.assertEqual(outcome["counts"]["executed"], 1)
        self.assertEqual(self.marker_lines(marker), 2)

    def test_hook_failure_still_consumes_no_replay(self):
        marker = os.path.join(self.tmp.name, "ran")
        argv = [sys.executable, "-c",
                "open(%r, 'a').write('ran\\n'); "
                "import sys; sys.exit(3)" % marker]
        pol = policy(argv=argv, cooldown_s=0)
        plan = plan_with([reschedule()])
        outcome = executor.execute_plan(
            plan, policy=pol, ledger_path=self.ledger, now=NOW)
        self.assertEqual(outcome["counts"]["failed"], 1)
        outcome = executor.execute_plan(
            plan, policy=pol, ledger_path=self.ledger, now=NOW + 10)
        self.assertEqual(outcome["counts"]["rejected"], 1)
        self.assertIn("already consumed",
                      outcome["results"][0]["reason"])
        self.assertEqual(self.marker_lines(marker), 1)

    def test_all_rejected_before_hook_does_not_consume(self):
        marker = os.path.join(self.tmp.name, "ran")
        plan = plan_with([reschedule()])
        outcome = executor.execute_plan(
            plan, policy=policy(hooks={}, cooldown_s=0),
            ledger_path=self.ledger, now=NOW)
        self.assertEqual(outcome["counts"]["rejected"], 1)
        self.assertNotIn("plan_consumed",
                         [r["result"] for r in self.read_ledger()])
        outcome = executor.execute_plan(
            plan, policy=self.marker_policy(marker),
            ledger_path=self.ledger, now=NOW + 10)
        self.assertEqual(outcome["counts"]["executed"], 1)

    def test_corrupt_ledger_fails_closed_zero_actions(self):
        marker = os.path.join(self.tmp.name, "ran")
        with open(self.ledger, "w", encoding="utf-8") as handle:
            handle.write('{"result": "executed"}\nnot json\n')
        with self.assertRaises(ValueError):
            executor.execute_plan(
                plan_with([reschedule()]),
                policy=self.marker_policy(marker),
                ledger_path=self.ledger, now=NOW)
        self.assertEqual(self.marker_lines(marker), 0)
        with open(self.ledger, "w", encoding="utf-8") as handle:
            handle.write('[1, 2]\n')
        with self.assertRaises(ValueError):
            executor.execute_plan(
                plan_with([reschedule()]),
                policy=self.marker_policy(marker),
                ledger_path=self.ledger, now=NOW)
        self.assertEqual(self.marker_lines(marker), 0)

    def test_legacy_ledger_rows_tolerated(self):
        marker = os.path.join(self.tmp.name, "ran")
        legacy = {"schema": "guardian-recovery-ledger/1",
                  "action": "reschedule_unsent",
                  "fingerprint": "abc123abc123",
                  "subject": "lane:old", "result": "executed",
                  "executed_at": NOW - 100000}
        with open(self.ledger, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(legacy) + "\n")
        outcome = executor.execute_plan(
            plan_with([reschedule()]),
            policy=self.marker_policy(marker),
            ledger_path=self.ledger, now=NOW)
        self.assertEqual(outcome["counts"]["executed"], 1)

    def test_empty_plan_consumes_nothing(self):
        outcome = executor.execute_plan(
            plan_with([]), policy=policy(),
            ledger_path=self.ledger, now=NOW)
        self.assertEqual(outcome["counts"]["planned"], 0)
        self.assertFalse(os.path.exists(self.ledger))

    # M64 ledger cross-process lock (#428)
    def test_concurrent_subprocesses_single_consumption(self):
        marker = os.path.join(self.tmp.name, "ran")
        release = os.path.join(self.tmp.name, "release")
        hook = (
            "import os, sys, time\n"
            "open(%r, 'a').write(sys.argv[1] + '\\n')\n"
            "deadline = time.time() + 60\n"
            "while not os.path.exists(%r) and time.time() < deadline:\n"
            "    time.sleep(0.05)\n" % (marker, release))
        plan = plan_with([reschedule("lane:lane-1"),
                          reschedule("lane:lane-2")])
        plan["generated_at"] = time.time()
        plan_path = os.path.join(self.tmp.name, "plan.json")
        policy_path = os.path.join(self.tmp.name, "policy.json")
        with open(plan_path, "w", encoding="utf-8") as handle:
            json.dump(plan, handle)
        with open(policy_path, "w", encoding="utf-8") as handle:
            json.dump(policy(
                argv=[sys.executable, "-c", hook, "{subject}"],
                cooldown_s=0), handle)
        argv = [sys.executable,
                str(ROOT / "bin" / "guardian_recovery_exec.py"),
                "--plan", plan_path, "--policy", policy_path,
                "--ledger", self.ledger]
        procs = [subprocess.Popen(argv, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True)
                 for _ in range(2)]
        try:
            # The winner blocks inside its first hook (barrier file
            # absent); the loser must be refused as already consumed
            # while the winner is still executing -- proof the lock
            # is not held across hooks. If anti-replay were broken,
            # both would block in hooks and neither would exit.
            deadline = time.time() + 60
            exited = []
            while time.time() < deadline:
                exited = [p for p in procs if p.poll() is not None]
                if exited:
                    break
                time.sleep(0.05)
            self.assertEqual(len(exited), 1)
            loser = exited[0]
            winner = procs[1] if loser is procs[0] else procs[0]
            self.assertIsNone(winner.poll())
            # Winner is in (or just entering) its first hook: at
            # most one marker line so far, second action not run.
            self.assertLessEqual(self.marker_lines(marker), 1)
        finally:
            with open(release, "w", encoding="utf-8") as handle:
                handle.write("go\n")
        outputs = [p.communicate(timeout=60) for p in procs]
        self.assertEqual(sorted(p.returncode for p in procs), [0, 1])
        loser_out = outputs[procs.index(loser)][0]
        self.assertIn("already consumed", loser_out)
        with open(marker, encoding="utf-8") as handle:
            self.assertEqual(sorted(handle.read().splitlines()),
                             ["lane:lane-1", "lane:lane-2"])
        rows = self.read_ledger()  # every row parses as JSON
        self.assertEqual(rows[0]["result"], "plan_consumed")
        self.assertEqual(
            sum(1 for r in rows if r["result"] == "plan_consumed"), 1)
        self.assertEqual(
            sum(1 for r in rows if r["result"] == "executed"), 2)
        self.assertEqual(
            sum(1 for r in rows if r["result"] == "rejected"), 2)
        self.assertTrue(os.path.exists(self.ledger + ".lock"))

    def test_lock_timeout_fails_closed_zero_execution(self):
        marker = os.path.join(self.tmp.name, "ran")
        lock_path = self.ledger + ".lock"
        holder = open(lock_path, "a+", encoding="utf-8")
        try:
            executor._flock(holder, executor.LOCK_EX)
            started = time.monotonic()
            with self.assertRaises(executor.LedgerLockTimeout) as ctx:
                executor.execute_plan(
                    plan_with([reschedule()]),
                    policy=self.marker_policy(marker),
                    ledger_path=self.ledger, now=NOW,
                    lock_timeout_seconds=0.3)
            self.assertGreaterEqual(time.monotonic() - started, 0.3)
            self.assertIn(lock_path, str(ctx.exception))
            self.assertIn("0.3", str(ctx.exception))
            # Dry-run snapshot read is locked too: also fails closed.
            with self.assertRaises(executor.LedgerLockTimeout):
                executor.execute_plan(
                    plan_with([reschedule()]),
                    policy=self.marker_policy(marker),
                    ledger_path=self.ledger, dry_run=True, now=NOW,
                    lock_timeout_seconds=0.3)
            # CLI surfaces the timeout as exit 2.
            plan_path = os.path.join(self.tmp.name, "plan.json")
            policy_path = os.path.join(self.tmp.name, "policy.json")
            with open(plan_path, "w", encoding="utf-8") as handle:
                json.dump(plan_with([reschedule()]), handle)
            with open(policy_path, "w", encoding="utf-8") as handle:
                json.dump(self.marker_policy(marker), handle)
            rc = executor.main(
                ["--plan", plan_path, "--policy", policy_path,
                 "--ledger", self.ledger, "--now", str(NOW),
                 "--lock-timeout-seconds", "0.3"])
            self.assertEqual(rc, 2)
        finally:
            executor._flock(holder, executor.LOCK_UN)
            holder.close()
        # Zero hooks, zero ledger rows while the lock was held.
        self.assertEqual(self.marker_lines(marker), 0)
        self.assertFalse(os.path.exists(self.ledger))
        # Lock released: execution works again.
        outcome = executor.execute_plan(
            plan_with([reschedule()]),
            policy=self.marker_policy(marker),
            ledger_path=self.ledger, now=NOW,
            lock_timeout_seconds=1.0)
        self.assertEqual(outcome["counts"]["executed"], 1)

    def test_invalid_lock_timeout_values_fail_loud(self):
        self.assertEqual(executor.validate_lock_timeout(None),
                         executor.DEFAULT_LOCK_TIMEOUT_S)
        self.assertEqual(executor.validate_lock_timeout(0), 0.0)
        for bad in (True, -1, float("inf"), float("nan"), 3600.1,
                    "5"):
            with self.assertRaises(ValueError):
                executor.execute_plan(
                    plan_with([reschedule()]), policy=policy(),
                    ledger_path=self.ledger, now=NOW,
                    lock_timeout_seconds=bad)
        self.assertFalse(os.path.exists(self.ledger))
        plan_path = os.path.join(self.tmp.name, "plan.json")
        with open(plan_path, "w", encoding="utf-8") as handle:
            json.dump(plan_with([reschedule()]), handle)
        rc = executor.main(
            ["--plan", plan_path, "--ledger", self.ledger,
             "--now", str(NOW), "--lock-timeout-seconds=-1"])
        self.assertEqual(rc, 2)

    def test_dry_run_creates_lock_sidecar_not_ledger(self):
        marker = os.path.join(self.tmp.name, "ran")
        outcome = executor.execute_plan(
            plan_with([reschedule()]),
            policy=self.marker_policy(marker),
            ledger_path=self.ledger, dry_run=True, now=NOW)
        self.assertEqual(outcome["counts"]["would_execute"], 1)
        self.assertFalse(os.path.exists(self.ledger))
        self.assertTrue(os.path.exists(self.ledger + ".lock"))
        self.assertEqual(self.marker_lines(marker), 0)
        # Dry-run did not consume: real execution still succeeds.
        outcome = executor.execute_plan(
            plan_with([reschedule()]),
            policy=self.marker_policy(marker),
            ledger_path=self.ledger, now=NOW)
        self.assertEqual(outcome["counts"]["executed"], 1)

    def test_result_append_lock_timeout_fails_loud(self):
        marker = os.path.join(self.tmp.name, "ran")
        real_lock = executor.ledger_lock
        calls = []

        @contextlib.contextmanager
        def flaky_lock(path, timeout=None):
            calls.append(path)
            # Lock calls: 1 decision+marker, 2 action_started
            # write-ahead, 3 result append (M65) -- fail the third.
            if len(calls) <= 2:
                with real_lock(path, timeout):
                    yield path + ".lock"
            else:
                raise executor.LedgerLockTimeout(
                    "recovery ledger lock %s.lock is held by another "
                    "process and was not released within 0.3 s"
                    % path)

        with unittest.mock.patch.object(executor, "ledger_lock",
                                        flaky_lock):
            with self.assertRaises(executor.LedgerLockTimeout) as ctx:
                executor.execute_plan(
                    plan_with([reschedule()]),
                    policy=self.marker_policy(marker),
                    ledger_path=self.ledger, now=NOW)
        self.assertIn("result rows were not appended",
                      str(ctx.exception))
        # Hook ran and consumption is durable (no replay possible);
        # the started row is durable, only the result row missing.
        self.assertEqual(self.marker_lines(marker), 1)
        self.assertEqual([r["result"] for r in self.read_ledger()],
                         ["plan_consumed", "action_started"])

    # M65 crash durability (#433)
    def test_row_order_marker_rejected_started_result(self):
        marker = os.path.join(self.tmp.name, "ran")
        bad = reschedule("lane:lane-9")
        bad["fingerprint"] = "0" * 12
        plan = plan_with([reschedule("lane:lane-1"), bad,
                          reschedule("lane:lane-2")])
        outcome = executor.execute_plan(
            plan, policy=self.marker_policy(marker),
            ledger_path=self.ledger, now=NOW)
        self.assertEqual(outcome["counts"]["executed"], 2)
        self.assertEqual(outcome["counts"]["rejected"], 1)
        rows = self.read_ledger()
        self.assertEqual(
            [r["result"] for r in rows],
            ["plan_consumed", "rejected", "action_started",
             "executed", "action_started", "executed"])
        started = [r for r in rows if r["result"] == "action_started"]
        self.assertEqual([r["subject"] for r in started],
                         ["lane:lane-1", "lane:lane-2"])
        self.assertTrue(all(r["argv"] for r in started))
        self.assertEqual(self.marker_lines(marker), 2)

    def test_started_without_result_counts_for_cooldown(self):
        # Simulate an executor killed mid-hook: marker + started,
        # no result row. The same fingerprint must stay in
        # cooldown for a freshly minted plan.
        marker = os.path.join(self.tmp.name, "ran")
        entry = reschedule()
        rows = [
            {"schema": executor.LEDGER_SCHEMA, "action": None,
             "fingerprint": None, "plan_fingerprint": "deadbeef",
             "subject": None, "work_item": None,
             "executed_at": NOW, "duration_s": 0.0,
             "exit_code": None, "result": "plan_consumed",
             "reason": "fixture"},
            {"schema": executor.LEDGER_SCHEMA,
             "action": entry["action"],
             "fingerprint": entry["fingerprint"],
             "plan_fingerprint": "deadbeef",
             "subject": entry["subject"], "work_item": None,
             "executed_at": NOW, "duration_s": 0.0,
             "exit_code": None, "result": "action_started",
             "reason": "fixture"}]
        with open(self.ledger, "w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row) + "\n")
        fresh = plan_with([reschedule()])
        fresh["generated_at"] = NOW + 60
        outcome = executor.execute_plan(
            fresh, policy=policy(argv=[sys.executable, "-c",
                                       "open(%r, 'a').write('x')"
                                       % marker]),
            ledger_path=self.ledger, now=NOW + 60)
        self.assertEqual(outcome["counts"]["executed"], 0)
        self.assertEqual(outcome["results"][0]["result"], "rejected")
        self.assertIn("cooldown", outcome["results"][0]["reason"])
        self.assertEqual(self.marker_lines(marker), 0)

    def test_started_append_failure_runs_zero_hooks(self):
        marker = os.path.join(self.tmp.name, "ran")
        real_lock = executor.ledger_lock
        calls = []

        @contextlib.contextmanager
        def flaky_lock(path, timeout=None):
            calls.append(path)
            if len(calls) == 1:
                with real_lock(path, timeout):
                    yield path + ".lock"
            else:
                raise executor.LedgerLockTimeout(
                    "recovery ledger lock %s.lock is held" % path)

        plan = plan_with([reschedule("lane:lane-1"),
                          reschedule("lane:lane-2")])
        with unittest.mock.patch.object(executor, "ledger_lock",
                                        flaky_lock):
            with self.assertRaises(executor.LedgerLockTimeout) as ctx:
                executor.execute_plan(
                    plan, policy=self.marker_policy(marker),
                    ledger_path=self.ledger, now=NOW)
        self.assertIn("action_started write-ahead failed",
                      str(ctx.exception))
        self.assertEqual(self.marker_lines(marker), 0)
        self.assertEqual([r["result"] for r in self.read_ledger()],
                         ["plan_consumed"])

    def test_result_append_failure_stops_later_hooks(self):
        marker = os.path.join(self.tmp.name, "ran")
        real_lock = executor.ledger_lock
        calls = []

        @contextlib.contextmanager
        def flaky_lock(path, timeout=None):
            calls.append(path)
            if len(calls) <= 2:
                with real_lock(path, timeout):
                    yield path + ".lock"
            else:
                raise executor.LedgerLockTimeout(
                    "recovery ledger lock %s.lock is held" % path)

        plan = plan_with([reschedule("lane:lane-1"),
                          reschedule("lane:lane-2")])
        with unittest.mock.patch.object(executor, "ledger_lock",
                                        flaky_lock):
            with self.assertRaises(executor.LedgerLockTimeout):
                executor.execute_plan(
                    plan, policy=self.marker_policy(marker),
                    ledger_path=self.ledger, now=NOW)
        # First hook ran, second never started.
        self.assertEqual(self.marker_lines(marker), 1)
        self.assertEqual([r["result"] for r in self.read_ledger()],
                         ["plan_consumed", "action_started"])

    def test_all_rejected_recorded_immediately_no_marker(self):
        outcome = executor.execute_plan(
            plan_with([reschedule()]),
            policy=policy(hooks={}, cooldown_s=0),
            ledger_path=self.ledger, now=NOW)
        self.assertEqual(outcome["counts"]["rejected"], 1)
        self.assertEqual([r["result"] for r in self.read_ledger()],
                         ["rejected"])

    def test_corrupt_ledger_releases_lock(self):
        with open(self.ledger, "w", encoding="utf-8") as handle:
            handle.write("not json\n")
        with self.assertRaises(ValueError):
            executor.execute_plan(
                plan_with([reschedule()]), policy=policy(),
                ledger_path=self.ledger, now=NOW,
                lock_timeout_seconds=1.0)
        os.remove(self.ledger)
        outcome = executor.execute_plan(
            plan_with([reschedule()]), policy=policy(),
            ledger_path=self.ledger, now=NOW,
            lock_timeout_seconds=1.0)
        self.assertEqual(outcome["counts"]["executed"], 1)


if __name__ == "__main__":
    unittest.main()
