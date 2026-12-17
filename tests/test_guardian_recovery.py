"""M48 slice 1 (#347): guardian recovery planner (plan-only) + guardrails.

The planner consumes the M47 timeline aggregate plus an explicit
policy and emits bounded reschedule_unsent / restart_lane actions.
It executes nothing; execution and real evidence are slice 2 (#348).

Run: python3 -m unittest tests.test_guardian_recovery
"""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_module():
    path = os.path.join(ROOT, "bin", "guardian_recovery.py")
    spec = importlib.util.spec_from_file_location("guardian_recovery", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gr = load_module()
NOW = 100000.0
POLICY = {"max_actions": 5, "cooldown_s": 900, "per_subject_cap": 2,
          "allowed_actions": ["reschedule_unsent", "restart_lane"]}


def subject(name="lane:lane-1", decision="pause_new", episodes=None):
    return {"subject": name, "current_decision": decision,
            "pause_episodes": episodes or []}


def episode(started=1000.0, ended=None, blocked=3, states=("down",)):
    return {"started_at": started, "ended_at": ended,
            "open": ended is None,
            "duration_seconds": None if ended is None else ended - started,
            "blocked": blocked, "bypassed": 0,
            "snapshot_states": list(states)}


def timeline(*subjects):
    return {"schema": "guardian-timeline/1", "subjects": list(subjects)}


class TestPlanning(unittest.TestCase):
    def test_restart_lane_for_down_lane_open_episode(self):
        plan = gr.plan_recovery(
            timeline(subject(episodes=[episode()])),
            policy=POLICY, now=NOW)
        self.assertEqual(plan["counts"]["planned"], 1)
        action = plan["actions"][0]
        self.assertEqual(action["action"], "restart_lane")
        self.assertEqual(action["subject"], "lane:lane-1")
        self.assertTrue(action["fingerprint"])
        self.assertIn("down", action["evidence"]["snapshot_states"])

    def test_reschedule_blocked_after_recovery(self):
        plan = gr.plan_recovery(
            timeline(subject(decision="allow",
                             episodes=[episode(ended=2000.0, blocked=4)])),
            policy=POLICY, now=NOW)
        self.assertEqual(plan["counts"]["planned"], 1)
        action = plan["actions"][0]
        self.assertEqual(action["action"], "reschedule_unsent")
        self.assertEqual(action["evidence"]["blocked"], 4)

    def test_no_reschedule_while_still_paused(self):
        plan = gr.plan_recovery(
            timeline(subject(decision="pause_new",
                             episodes=[episode(ended=2000.0)])),
            policy=POLICY, now=NOW)
        self.assertEqual(plan["counts"]["planned"], 0)

    def test_fingerprint_stable_across_calls(self):
        args = dict(policy=POLICY, now=NOW)
        first = gr.plan_recovery(timeline(subject(episodes=[episode()])),
                                 **args)
        second = gr.plan_recovery(timeline(subject(episodes=[episode()])),
                                  **args)
        self.assertEqual(first["actions"][0]["fingerprint"],
                         second["actions"][0]["fingerprint"])

    def test_allowed_actions_filter(self):
        policy = dict(POLICY, allowed_actions=["reschedule_unsent"])
        plan = gr.plan_recovery(
            timeline(subject(episodes=[episode()])),
            policy=policy, now=NOW)
        self.assertEqual(plan["counts"]["planned"], 0)


class TestGuardrails(unittest.TestCase):
    def test_no_policy_empty_plan(self):
        plan = gr.plan_recovery(timeline(subject(episodes=[episode()])),
                                policy=None, now=NOW)
        self.assertEqual(plan["actions"], [])
        self.assertIsNone(plan["policy"])

    def test_manual_drain_never_restarted(self):
        plan = gr.plan_recovery(
            timeline(subject(episodes=[episode(states=("drained",))])),
            policy=POLICY, now=NOW)
        self.assertEqual(plan["counts"]["planned"], 0)
        self.assertTrue(any("manual drain" in s["reason"]
                            for s in plan["skipped"]))

    def test_degraded_open_episode_not_restarted(self):
        plan = gr.plan_recovery(
            timeline(subject(episodes=[episode(states=("degraded",))])),
            policy=POLICY, now=NOW)
        self.assertEqual(plan["counts"]["planned"], 0)

    def test_non_lane_subject_not_restarted(self):
        plan = gr.plan_recovery(
            timeline(subject(name="provider:openai",
                             episodes=[episode()])),
            policy=POLICY, now=NOW)
        self.assertEqual(plan["counts"]["planned"], 0)

    def test_uncertain_and_in_flight_never_rescheduled(self):
        items = [
            {"id": "w-uncertain", "subject": "lane:lane-1",
             "submission_state": "uncertain"},
            {"id": "w-flight", "subject": "lane:lane-1",
             "submission_state": "in_flight"},
            {"id": "w-unsent", "subject": "lane:lane-1",
             "submission_state": "unsent"},
        ]
        plan = gr.plan_recovery(
            timeline(subject(decision="allow")),
            policy=POLICY, now=NOW, work_items=items)
        self.assertEqual(plan["counts"]["planned"], 1)
        self.assertEqual(plan["actions"][0]["evidence"]["work_item"],
                         "w-unsent")
        reasons = " ".join(s["reason"] for s in plan["skipped"])
        self.assertIn("uncertain", reasons)
        self.assertIn("in_flight", reasons)

    def test_unknown_subject_work_item_skipped(self):
        items = [{"id": "w1", "subject": "lane:ghost",
                  "submission_state": "unsent"}]
        plan = gr.plan_recovery(timeline(subject(decision="allow")),
                                policy=POLICY, now=NOW, work_items=items)
        self.assertEqual(plan["counts"]["planned"], 0)
        self.assertTrue(any("unknown subject" in s["reason"]
                            for s in plan["skipped"]))

    def test_planner_never_emits_kill(self):
        plan = gr.plan_recovery(
            timeline(subject(episodes=[episode()])),
            policy=POLICY, now=NOW)
        self.assertNotIn("kill", [a["action"] for a in plan["actions"]])
        self.assertEqual(set(gr.ACTIONS),
                         {"reschedule_unsent", "restart_lane"})


class TestBounds(unittest.TestCase):
    def test_cooldown_dedup(self):
        first = gr.plan_recovery(timeline(subject(episodes=[episode()])),
                                 policy=POLICY, now=NOW)
        prior = [{"fingerprint": first["actions"][0]["fingerprint"],
                  "planned_at": NOW - 60}]
        plan = gr.plan_recovery(timeline(subject(episodes=[episode()])),
                                policy=POLICY, now=NOW,
                                prior_actions=prior)
        self.assertEqual(plan["counts"]["planned"], 0)
        self.assertTrue(any("cooldown" in s["reason"]
                            for s in plan["skipped"]))

    def test_cooldown_expired_replans(self):
        first = gr.plan_recovery(timeline(subject(episodes=[episode()])),
                                 policy=POLICY, now=NOW)
        prior = [{"fingerprint": first["actions"][0]["fingerprint"],
                  "executed_at": NOW - 901}]
        plan = gr.plan_recovery(timeline(subject(episodes=[episode()])),
                                policy=POLICY, now=NOW,
                                prior_actions=prior)
        self.assertEqual(plan["counts"]["planned"], 1)

    def test_budget_truncation_recorded(self):
        subjects = [subject(name="lane:lane-%d" % i,
                            episodes=[episode(started=1000.0 + i)])
                    for i in range(4)]
        policy = dict(POLICY, max_actions=2)
        plan = gr.plan_recovery(timeline(*subjects), policy=policy, now=NOW)
        self.assertEqual(plan["counts"]["planned"], 2)
        self.assertEqual(plan["truncated"], 2)

    def test_per_subject_cap(self):
        episodes = [episode(started=1000.0 + i * 100, ended=1050.0 + i * 100)
                    for i in range(3)]
        policy = dict(POLICY, per_subject_cap=1)
        plan = gr.plan_recovery(
            timeline(subject(decision="allow", episodes=episodes)),
            policy=policy, now=NOW)
        self.assertEqual(plan["counts"]["planned"], 1)
        self.assertEqual(plan["truncated"], 2)


class TestMalformed(unittest.TestCase):
    def test_malformed_timeline_fails_loud(self):
        for bad in (None, [], {"subjects": "nope"},
                    {"subjects": [{"current_decision": "allow"}]},
                    {"subjects": [{"subject": "lane:x",
                                   "pause_episodes": "nope"}]}):
            with self.assertRaises(ValueError):
                gr.plan_recovery(bad, policy=POLICY, now=NOW)

    def test_malformed_policy_fails_loud(self):
        for bad in ("nope", {"max_actions": -1}, {"cooldown_s": "soon"},
                    {"allowed_actions": ["kill"]},
                    {"allowed_actions": []}):
            with self.assertRaises(ValueError):
                gr.plan_recovery(timeline(), policy=bad, now=NOW)

    def test_malformed_work_item_fails_loud(self):
        with self.assertRaises(ValueError):
            gr.plan_recovery(
                timeline(), policy=POLICY, now=NOW,
                work_items=[{"id": "w1", "subject": "lane:x",
                             "submission_state": "maybe"}])


class TestCli(unittest.TestCase):
    def run_cli(self, *argv):
        return subprocess.run(
            [sys.executable, os.path.join(ROOT, "bin",
                                          "guardian_recovery.py"), *argv],
            capture_output=True, text=True, timeout=30)

    def write_json(self, payload):
        fd, path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        self.addCleanup(os.unlink, path)
        return path

    def test_cli_plan_and_no_policy_default(self):
        timeline_path = self.write_json(
            timeline(subject(episodes=[episode()])))
        policy_path = self.write_json(POLICY)
        result = self.run_cli("--timeline", timeline_path,
                              "--policy", policy_path,
                              "--now", str(NOW), "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = json.loads(result.stdout)
        self.assertEqual(plan["counts"]["planned"], 1)

        result = self.run_cli("--timeline", timeline_path,
                              "--now", str(NOW))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["actions"], [])

    def test_cli_malformed_fails_loud(self):
        bad_path = self.write_json({"subjects": "nope"})
        result = self.run_cli("--timeline", bad_path)
        self.assertEqual(result.returncode, 2)
        self.assertIn("error", json.loads(result.stdout))


if __name__ == "__main__":
    unittest.main()
