"""M62 slice 2 (#419): guardian_cycle --recovery-plan-out handoff.

Fake sampler + fake clocks, same fixture style as
test_guardian_cycle_recovery. The plan file must be the exact
guardian-recovery-plan/1 object from the report's recovery
section (executor-consumable, generated_at included), written
atomically each cycle; a write failure fails the cycle
fail-closed before persist; without the option nothing changes.
No ports, no network; the executor is only driven directly by
the test (dry-run), never by the cycle.
"""

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "guardian_cycle", ROOT / "bin" / "guardian_cycle.py")
gc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gc)
spec = importlib.util.spec_from_file_location(
    "guardian_recovery_exec",
    ROOT / "bin" / "guardian_recovery_exec.py")
executor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(executor)

NOW = 1_730_000_000.0
POLICY = {"bad_threshold": 1, "good_threshold": 1,
          "cooldown_seconds": 0}
RECOVERY_POLICY = {"max_actions": 5, "cooldown_s": 900,
                   "per_subject_cap": 2}
DEFAULT_REPORT_KEYS = {
    "schema", "cycle_index", "started_at", "status", "failed_stage",
    "error", "subjects", "stages", "snapshot", "decisions",
    "decision_counts", "drains", "finished_at", "duration_s",
}


def fake_sample(subject_id="local-host", disk_path=None, cpu_window=0,
                now=None):
    return {"kind": "resource", "id": subject_id, "ts": now,
            "mem_pct": 40.0, "disk_pct": 50.0,
            "sources": {"mem_pct": "fixture"}, "unavailable": {}}


def gate_event(subject, decision, state, ts):
    return {"guardian_gate": {"subject": subject,
                              "decision": decision,
                              "snapshot_state": state,
                              "decided_at": ts}}


class PlanOutBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "state")
        self.ledger = os.path.join(self.tmp.name, "gate.jsonl")
        self.policy_path = os.path.join(self.tmp.name,
                                        "recovery-policy.json")
        self.plan_out = os.path.join(self.tmp.name, "handoff",
                                     "recovery-plan.json")
        rows = [
            gate_event("lane:alpha", "pause_new", "down", NOW - 3600),
            gate_event("lane:alpha", "pause_new", "down", NOW - 3500),
            gate_event("lane:beta", "pause_new", "degraded",
                       NOW - 7200),
            gate_event("lane:beta", "pause_new", "degraded",
                       NOW - 7100),
            gate_event("lane:beta", "allow", "ok", NOW - 7000),
            gate_event("lane:gamma", "pause_new", "drained",
                       NOW - 3600),
        ]
        with open(self.ledger, "w", encoding="utf-8") as fh:
            fh.write("\n".join(json.dumps(r) for r in rows) + "\n")
        with open(self.policy_path, "w", encoding="utf-8") as fh:
            json.dump(RECOVERY_POLICY, fh)
        os.makedirs(self.state)
        with open(os.path.join(self.state, "drains.json"), "w",
                  encoding="utf-8") as fh:
            json.dump({"drains": ["resource:host-a"]}, fh)

    def run_one(self, **kwargs):
        kwargs.setdefault("sample_fn", fake_sample)
        kwargs.setdefault("now", NOW)
        kwargs.setdefault("policy", POLICY)
        kwargs.setdefault("host_id", "host-a")
        kwargs.setdefault("subjects", ["resource:host-a"])
        return gc.run_cycle(self.state, **kwargs)

    def run_enabled(self, **kwargs):
        kwargs.setdefault("recovery_policy", self.policy_path)
        kwargs.setdefault("recovery_ledgers", [self.ledger])
        kwargs.setdefault("recovery_plan_out", self.plan_out)
        return self.run_one(**kwargs)

    def read_plan_out(self):
        with open(self.plan_out, encoding="utf-8") as fh:
            return json.load(fh)

    def read_bytes(self, name):
        with open(os.path.join(self.state, name), "rb") as fh:
            return fh.read()


class ConfigTests(PlanOutBase):
    def test_plan_out_without_policy_is_config_error(self):
        with self.assertRaises(ValueError):
            self.run_one(recovery_plan_out=self.plan_out)
        self.assertFalse(os.path.exists(self.plan_out))
        self.assertFalse(os.path.exists(
            os.path.join(self.state, "report.json")))

    def test_plan_out_without_policy_cli_exit_2(self):
        with contextlib.redirect_stderr(io.StringIO()):
            code = gc.main(
                ["--state-dir", self.state,
                 "--recovery-plan-out", self.plan_out],
                sample_fn=fake_sample)
        self.assertEqual(code, 2)
        self.assertFalse(os.path.exists(self.plan_out))

    def test_empty_plan_out_is_config_error(self):
        with self.assertRaises(ValueError):
            self.run_enabled(recovery_plan_out="  ")


class PlanFileTests(PlanOutBase):
    def test_plan_file_matches_report_recovery_exactly(self):
        report = self.run_enabled()
        self.assertEqual(report["status"], "ok")
        # No new report keys beyond the M61 recovery section.
        self.assertEqual(set(report),
                         DEFAULT_REPORT_KEYS | {"recovery"})
        plan = self.read_plan_out()
        self.assertEqual(plan, report["recovery"])
        self.assertEqual(plan["schema"], "guardian-recovery-plan/1")
        self.assertEqual(plan["generated_at"], NOW)
        self.assertEqual(plan["counts"],
                         {"candidates": 2, "planned": 2, "skipped": 1})
        # Atomic write leaves no temp files behind.
        self.assertEqual(os.listdir(os.path.dirname(self.plan_out)),
                         ["recovery-plan.json"])

    def test_plan_file_consumed_by_executor_dry_run(self):
        self.run_enabled()
        plan = self.read_plan_out()
        hook = {"argv": [sys.executable, "-c", "pass"],
                "timeout_s": 10}
        policy = dict(RECOVERY_POLICY,
                      allowed_actions=["restart_lane",
                                       "reschedule_unsent"],
                      hooks={"restart_lane": hook,
                             "reschedule_unsent": hook})
        outcome = executor.execute_plan(
            plan, policy=policy, dry_run=True, now=NOW)
        self.assertEqual(outcome["counts"]["planned"], 2)
        self.assertEqual(outcome["counts"]["would_execute"], 2)
        self.assertEqual(outcome["counts"]["rejected"], 0)

    def test_multi_cycle_overwrites_with_latest_plan(self):
        result = gc.run_supervised(
            self.state, interval=60, max_cycles=3,
            sample_fn=fake_sample, now=NOW, policy=POLICY,
            host_id="host-a", subjects=["resource:host-a"],
            recovery_policy=self.policy_path,
            recovery_ledgers=[self.ledger],
            recovery_plan_out=self.plan_out,
            sleep_fn=lambda seconds: None)
        self.assertEqual(result["status"], "ok")
        plans = [c["recovery"] for c in result["cycles"]]
        self.assertEqual([p["generated_at"] for p in plans],
                         [NOW, NOW + 60, NOW + 120])
        self.assertEqual([p["counts"]["planned"] for p in plans],
                         [2, 0, 0])
        # The file holds the latest cycle's plan, exactly.
        self.assertEqual(self.read_plan_out(), plans[-1])
        # History/summary shapes gain no new keys.
        entries = gc.read_history(
            os.path.join(self.state, "history.jsonl"))
        for entry in entries:
            if entry["kind"] == "cycle":
                self.assertEqual(
                    set(entry["recovery_counts"]),
                    {"candidates", "planned", "skipped", "truncated"})
        summary = gc.summarize_history(entries)
        self.assertEqual(set(summary["recovery"]),
                         {"cycles", "totals"})


class FailClosedTests(PlanOutBase):
    def test_write_failure_fails_cycle_keeps_prior_state(self):
        good = self.run_enabled()
        self.assertEqual(good["status"], "ok")
        state_before = self.read_bytes("admission-state.json")
        snapshot_before = self.read_bytes("snapshot.json")
        plan_before = self.read_plan_out()
        blocker = os.path.join(self.tmp.name, "blocker")
        with open(blocker, "w", encoding="utf-8") as fh:
            fh.write("a file, not a directory")
        bad_out = os.path.join(blocker, "recovery-plan.json")
        report = self.run_enabled(now=NOW + 60,
                                  recovery_plan_out=bad_out)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["failed_stage"], "recovery")
        self.assertNotIn("recovery", report)
        self.assertEqual(report["decision_counts"]["pause_new"], 1)
        self.assertEqual(self.read_bytes("admission-state.json"),
                         state_before)
        self.assertEqual(self.read_bytes("snapshot.json"),
                         snapshot_before)
        # The previous good plan file is untouched.
        self.assertEqual(self.read_plan_out(), plan_before)
        self.assertIsNone(gc.recovery_counts_of(report))


class DefaultUnchangedTests(PlanOutBase):
    def test_recovery_without_plan_out_writes_no_file(self):
        report = self.run_enabled(recovery_plan_out=None)
        self.assertEqual(report["status"], "ok")
        self.assertIn("recovery", report)
        self.assertFalse(os.path.exists(self.plan_out))
        self.assertEqual(set(report),
                         DEFAULT_REPORT_KEYS | {"recovery"})

    def test_default_cycle_writes_no_file_no_new_keys(self):
        report = self.run_one()
        self.assertEqual(report["status"], "ok")
        self.assertEqual(set(report), DEFAULT_REPORT_KEYS)
        self.assertFalse(os.path.exists(self.plan_out))
        self.assertFalse(os.path.exists(
            os.path.dirname(self.plan_out)))


if __name__ == "__main__":
    unittest.main()
