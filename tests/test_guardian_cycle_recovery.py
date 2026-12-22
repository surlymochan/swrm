"""M61 slice 1 (#413): guardian_cycle opt-in recovery stage.

Fake sampler + fake clocks (same fixture style as
test_guardian_cycle_fingerprint). The gate ledger fixture carries a
down lane with an open pause episode (restart_lane candidate), a
recovered lane whose closed episode blocked dispatches
(reschedule_unsent candidate) and a manually drained lane (never
planned). The cycle's own subject is drained, so admission pauses
while the planner runs. No ports, no network, no executor.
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
RECOVERY_POLICY = {"max_actions": 5, "cooldown_s": 900,
                   "per_subject_cap": 2}
DEFAULT_REPORT_KEYS = {
    "schema", "cycle_index", "started_at", "status", "failed_stage",
    "error", "subjects", "stages", "snapshot", "decisions",
    "decision_counts", "drains", "finished_at", "duration_s",
}
DEFAULT_STAGES = ["sample", "inventory", "observe", "admission",
                  "persist"]
ENABLED_STAGES = ["sample", "inventory", "observe", "admission",
                  "recovery", "persist"]


def fake_sample(mem_pct=40.0):
    def sample(subject_id="local-host", disk_path=None, cpu_window=0,
               now=None):
        return {"kind": "resource", "id": subject_id, "ts": now,
                "mem_pct": mem_pct, "disk_pct": 50.0,
                "sources": {"mem_pct": "fixture"},
                "unavailable": {}}
    return sample


def gate_event(subject, decision, state, ts):
    return {"guardian_gate": {"subject": subject,
                              "decision": decision,
                              "snapshot_state": state,
                              "decided_at": ts}}


class RecoveryCycleBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "state")
        self.ledger = os.path.join(self.tmp.name, "gate.jsonl")
        self.policy_path = os.path.join(self.tmp.name,
                                        "recovery-policy.json")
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
        self.write_policy(RECOVERY_POLICY)

    def write_policy(self, doc):
        with open(self.policy_path, "w", encoding="utf-8") as fh:
            if isinstance(doc, str):
                fh.write(doc)
            else:
                json.dump(doc, fh)

    def drain(self, subjects=("resource:host-a",)):
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(self.state, "drains.json"), "w",
                  encoding="utf-8") as fh:
            json.dump({"drains": list(subjects)}, fh)

    def run_one(self, state=None, **kwargs):
        kwargs.setdefault("sample_fn", fake_sample())
        kwargs.setdefault("now", NOW)
        kwargs.setdefault("policy", POLICY)
        kwargs.setdefault("host_id", "host-a")
        kwargs.setdefault("subjects", ["resource:host-a"])
        return gc.run_cycle(state or self.state, **kwargs)

    def run_enabled(self, state=None, **kwargs):
        kwargs.setdefault("recovery_policy", self.policy_path)
        kwargs.setdefault("recovery_ledgers", [self.ledger])
        return self.run_one(state=state, **kwargs)

    def read_bytes(self, name, state=None):
        with open(os.path.join(state or self.state, name), "rb") as fh:
            return fh.read()


class DefaultDisabledTests(RecoveryCycleBase):
    def test_default_cycle_unchanged_no_recovery_stage_or_key(self):
        self.drain()
        report = self.run_one()
        self.assertEqual(report["status"], "ok")
        self.assertEqual([s["name"] for s in report["stages"]],
                         DEFAULT_STAGES)
        self.assertEqual(set(report), DEFAULT_REPORT_KEYS)
        self.assertNotIn("recovery", report)
        with open(os.path.join(self.state, "report.json"),
                  encoding="utf-8") as fh:
            self.assertEqual(set(json.load(fh)), DEFAULT_REPORT_KEYS)


class EnabledStageTests(RecoveryCycleBase):
    def test_plan_lands_in_report_and_drain_untouched(self):
        self.drain()
        drains_before = self.read_bytes("drains.json")
        report = self.run_enabled()
        self.assertEqual(report["status"], "ok")
        self.assertEqual([s["name"] for s in report["stages"]],
                         ENABLED_STAGES)
        self.assertEqual(report["decision_counts"]["pause_new"], 1)
        plan = report["recovery"]
        self.assertEqual(plan["schema"], "guardian-recovery-plan/1")
        self.assertEqual(
            [(a["subject"], a["action"]) for a in plan["actions"]],
            [("lane:alpha", "restart_lane"),
             ("lane:beta", "reschedule_unsent")])
        self.assertEqual(plan["counts"],
                         {"candidates": 2, "planned": 2, "skipped": 1})
        self.assertEqual(plan["truncated"], 0)
        # The drained lane is skipped, never planned; the cycle's
        # own drain file is byte-identical afterwards.
        self.assertEqual([s["subject"] for s in plan["skipped"]],
                         ["lane:gamma"])
        self.assertIn("manual drain", plan["skipped"][0]["reason"])
        self.assertEqual(self.read_bytes("drains.json"),
                         drains_before)
        stage = [s for s in report["stages"]
                 if s["name"] == "recovery"][0]
        self.assertEqual(stage["counts"],
                         {"candidates": 2, "planned": 2, "skipped": 1,
                          "truncated": 0})
        # No file paths leak into the report.
        self.assertNotIn(self.tmp.name, json.dumps(report))

    def test_plan_matches_independent_recompute(self):
        self.drain()
        report = self.run_enabled()
        with open(os.path.join(self.state, "admission-state.json"),
                  encoding="utf-8") as fh:
            admission_state = json.load(fh)
        timeline = gc.timeline_mod.build_timeline(
            [self.ledger], state=admission_state)
        expected = gc.recovery_mod.plan_recovery(
            timeline, policy=RECOVERY_POLICY, now=NOW)
        self.assertEqual(report["recovery"], expected)

    def test_budget_truncation_counted(self):
        self.drain()
        self.write_policy({"max_actions": 1, "cooldown_s": 900,
                           "per_subject_cap": 2})
        report = self.run_enabled()
        plan = report["recovery"]
        self.assertEqual(plan["counts"]["planned"], 1)
        self.assertEqual(plan["truncated"], 1)
        self.assertEqual(gc.recovery_counts_of(report),
                         {"candidates": 2, "planned": 1, "skipped": 2,
                          "truncated": 1})

    def test_prior_file_cooldown_suppresses_replan(self):
        self.drain()
        first = self.run_enabled()
        prior_path = os.path.join(self.tmp.name, "prior.json")
        with open(prior_path, "w", encoding="utf-8") as fh:
            json.dump([{"fingerprint": a["fingerprint"],
                        "planned_at": a["planned_at"]}
                       for a in first["recovery"]["actions"]], fh)
        second = self.run_enabled(now=NOW + 60,
                                  recovery_prior=prior_path)
        plan = second["recovery"]
        self.assertEqual(plan["counts"]["planned"], 0)
        self.assertEqual(plan["counts"]["candidates"], 2)
        reasons = " ".join(s["reason"] for s in plan["skipped"])
        self.assertIn("cooldown", reasons)

    def test_work_items_uncertain_never_planned(self):
        self.drain()
        items_path = os.path.join(self.tmp.name, "work.json")
        with open(items_path, "w", encoding="utf-8") as fh:
            json.dump([
                {"subject": "lane:beta", "id": "w1",
                 "submission_state": "unsent"},
                {"subject": "lane:beta", "id": "w2",
                 "submission_state": "uncertain"},
            ], fh)
        report = self.run_enabled(recovery_work_items=items_path)
        plan = report["recovery"]
        planned_work = [a["evidence"].get("work_item")
                        for a in plan["actions"]]
        self.assertIn("w1", planned_work)
        self.assertNotIn("w2", planned_work)
        self.assertTrue(any(s.get("work_item") == "w2"
                            for s in plan["skipped"]))


class FailClosedTests(RecoveryCycleBase):
    def test_corrupt_policy_fails_cycle_and_keeps_prior_state(self):
        self.drain()
        good = self.run_enabled()
        self.assertEqual(good["status"], "ok")
        state_before = self.read_bytes("admission-state.json")
        snapshot_before = self.read_bytes("snapshot.json")
        self.write_policy("{not json")
        report = self.run_enabled(now=NOW + 60)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["failed_stage"], "recovery")
        self.assertNotIn("recovery", report)
        # Admission decisions still reported, state not persisted.
        self.assertEqual(report["decision_counts"]["pause_new"], 1)
        self.assertEqual(self.read_bytes("admission-state.json"),
                         state_before)
        self.assertEqual(self.read_bytes("snapshot.json"),
                         snapshot_before)
        self.assertIsNone(gc.recovery_counts_of(report))

    def test_invalid_policy_shape_fails_closed(self):
        self.drain()
        self.write_policy({"max_actions": -1})
        report = self.run_enabled()
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["failed_stage"], "recovery")
        self.assertFalse(os.path.exists(
            os.path.join(self.state, "snapshot.json")))

    def test_unreadable_ledger_fails_closed(self):
        self.drain()
        report = self.run_enabled(
            recovery_ledgers=[os.path.join(self.tmp.name, "nope.jsonl")])
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["failed_stage"], "recovery")
        self.assertFalse(os.path.exists(
            os.path.join(self.state, "snapshot.json")))


class ConfigValidationTests(RecoveryCycleBase):
    def test_passthrough_without_policy_raises_before_any_work(self):
        for kwargs in ({"recovery_ledgers": [self.ledger]},
                       {"recovery_prior": "p.json"},
                       {"recovery_work_items": "w.json"}):
            with self.assertRaises(ValueError):
                self.run_one(**kwargs)
        self.assertFalse(os.path.exists(
            os.path.join(self.state, "report.json")))

    def test_policy_without_ledger_is_config_error(self):
        with self.assertRaises(ValueError):
            self.run_one(recovery_policy=self.policy_path)
        with self.assertRaises(ValueError):
            self.run_one(recovery_policy=self.policy_path,
                          recovery_ledgers=[])

    def test_config_error_cli_exit_2(self):
        for argv in (
                ["--state-dir", self.state,
                 "--recovery-ledger", self.ledger],
                ["--state-dir", self.state,
                 "--recovery-policy", self.policy_path]):
            with contextlib.redirect_stderr(io.StringIO()):
                code = gc.main(argv, sample_fn=fake_sample())
            self.assertEqual(code, 2, argv)

    def test_loop_config_error_raises_before_lock(self):
        with self.assertRaises(ValueError):
            gc.run_supervised(self.state, interval=0, max_cycles=2,
                              sample_fn=fake_sample(), now=NOW,
                              recovery_ledgers=[self.ledger])
        self.assertFalse(os.path.exists(
            os.path.join(self.state, "cycle.lock")))


class SupervisedHistoryTests(RecoveryCycleBase):
    def run_supervised_enabled(self, cycles=3, **kwargs):
        kwargs.setdefault("sample_fn", fake_sample())
        kwargs.setdefault("now", NOW)
        kwargs.setdefault("policy", POLICY)
        kwargs.setdefault("host_id", "host-a")
        kwargs.setdefault("subjects", ["resource:host-a"])
        kwargs.setdefault("recovery_policy", self.policy_path)
        kwargs.setdefault("recovery_ledgers", [self.ledger])
        kwargs.setdefault("sleep_fn", lambda seconds: None)
        return gc.run_supervised(self.state, interval=60,
                                 max_cycles=cycles, **kwargs)

    def history_entries(self):
        return gc.read_history(os.path.join(self.state,
                                            "history.jsonl"))

    def test_cooldown_across_cycles_and_history_counts(self):
        self.drain()
        result = self.run_supervised_enabled(cycles=3)
        self.assertEqual(result["status"], "ok")
        plans = [r["recovery"]["counts"] for r in result["cycles"]]
        # Cycle 0 plans both actions; the in-run prior list makes
        # the planner cooldown suppress re-planning in cycles 1-2.
        self.assertEqual([p["planned"] for p in plans], [2, 0, 0])
        self.assertEqual([p["candidates"] for p in plans], [2, 2, 2])
        entries = [e for e in self.history_entries()
                   if e["kind"] == "cycle"]
        self.assertEqual(
            [e["recovery_counts"] for e in entries],
            [{"candidates": 2, "planned": 2, "skipped": 1,
              "truncated": 0},
             {"candidates": 2, "planned": 0, "skipped": 3,
              "truncated": 0},
             {"candidates": 2, "planned": 0, "skipped": 3,
              "truncated": 0}])
        summary = gc.summarize_history(self.history_entries())
        self.assertEqual(summary["recovery"], {
            "cycles": 3,
            "totals": {"candidates": 6, "planned": 2, "skipped": 7,
                       "truncated": 0}})

    def test_default_supervised_history_unchanged(self):
        self.drain()
        result = gc.run_supervised(
            self.state, interval=60, max_cycles=2,
            sample_fn=fake_sample(), now=NOW, policy=POLICY,
            host_id="host-a", subjects=["resource:host-a"],
            sleep_fn=lambda seconds: None)
        self.assertEqual(result["status"], "ok")
        for entry in self.history_entries():
            self.assertNotIn("recovery_counts", entry)
        summary = gc.summarize_history(self.history_entries())
        self.assertNotIn("recovery", summary)

    def test_failed_recovery_cycle_records_no_counts(self):
        self.drain()
        self.write_policy("{broken")
        result = self.run_supervised_enabled(cycles=1)
        self.assertEqual(result["cycles_failed"], 1)
        entries = [e for e in self.history_entries()
                   if e["kind"] == "cycle"]
        self.assertEqual(entries[0]["failed_stage"], "recovery")
        self.assertNotIn("recovery_counts", entries[0])
        summary = gc.summarize_history(self.history_entries())
        self.assertNotIn("recovery", summary)

    def test_pre_m61_ledger_summary_has_no_recovery_block(self):
        entries = [
            {"kind": "cycle", "status": "ok", "started_at": NOW,
             "duration_s": 0.1, "consecutive_failures": 0,
             "fingerprint_counts": {"new": 1, "unresolved_total": 1}},
            {"kind": "supervisor_stop", "reason": "completed"},
        ]
        summary = gc.summarize_history(entries)
        self.assertNotIn("recovery", summary)
        self.assertIn("fingerprint", summary)

    def test_malformed_counts_ignored_per_field(self):
        entries = [
            {"kind": "cycle", "status": "ok", "started_at": NOW,
             "duration_s": 0.1, "consecutive_failures": 0,
             "recovery_counts": {"candidates": 2, "planned": True,
                                 "skipped": -1, "truncated": "x"}},
            {"kind": "cycle", "status": "ok", "started_at": NOW + 60,
             "duration_s": 0.1, "consecutive_failures": 0,
             "recovery_counts": "junk"},
        ]
        summary = gc.summarize_history(entries)
        self.assertEqual(summary["recovery"], {
            "cycles": 1,
            "totals": {"candidates": 2, "planned": 0, "skipped": 0,
                       "truncated": 0}})


class CombinedStageTests(RecoveryCycleBase):
    def test_fingerprint_then_recovery_stage_order(self):
        self.drain()
        registry = os.path.join(self.tmp.name, "registry.json")
        report = self.run_enabled(fingerprint_registry=registry)
        self.assertEqual(report["status"], "ok")
        self.assertEqual(
            [s["name"] for s in report["stages"]],
            ["sample", "inventory", "observe", "admission",
             "fingerprint", "recovery", "persist"])
        self.assertIn("fingerprint", report)
        self.assertIn("recovery", report)


if __name__ == "__main__":
    unittest.main()
