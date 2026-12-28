"""M81 slice 1 tests: recovery ledger torn-tail recovery (#513)."""

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bin"))
for _name in ("guardian_recovery_exec", "guardian_recovery_audit"):
    _spec = importlib.util.spec_from_file_location(
        _name, ROOT / "bin" / (_name + ".py"))
    _mod = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    globals()[_name] = _mod
executor = guardian_recovery_exec
audit = guardian_recovery_audit
planner = executor.planner

NOW = 1_797_000_000.0


def plan(subject="lane:lane-1", episode=NOW - 600, generated=NOW):
    action = {"subject": subject, "action": "reschedule_unsent",
              "fingerprint": planner._fingerprint(
                  subject, "reschedule_unsent", episode),
              "reason": "fixture",
              "evidence": {"episode_started_at": episode,
                           "episode_ended_at": NOW - 60,
                           "blocked": 1},
              "planned_at": NOW}
    return {"schema": planner.SCHEMA, "generated_at": generated,
            "policy": dict(planner.DEFAULT_POLICY),
            "actions": [action], "skipped": [], "truncated": 0,
            "counts": {"candidates": 1, "planned": 1,
                       "skipped": 0}}


def policy(marker=None):
    argv = [sys.executable, "-c",
            "import sys; open(sys.argv[1], 'a').write('x\\n')",
            marker] if marker else [sys.executable, "-c", "pass"]
    return {"max_actions": 5, "cooldown_s": 900,
            "per_subject_cap": 2,
            "allowed_actions": ["reschedule_unsent"],
            "hooks": {"reschedule_unsent": {"argv": argv,
                                            "timeout_s": 10}}}


class TornTailTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger = os.path.join(self.tmp.name, "recovery.jsonl")
        self.marker = os.path.join(self.tmp.name, "hook-runs.txt")

    def hook_runs(self):
        if not os.path.exists(self.marker):
            return 0
        return len(Path(self.marker).read_text().splitlines())

    def execute(self, p=None, **kwargs):
        kwargs.setdefault("now", NOW)
        return executor.execute_plan(
            p or plan(), policy=policy(self.marker),
            ledger_path=self.ledger, **kwargs)

    def rows(self):
        return [json.loads(line) for line in
                Path(self.ledger).read_text().splitlines()
                if line.strip()]

    def tear_last_line(self, keep=40):
        raw = Path(self.ledger).read_bytes()
        head, _, last = raw.rstrip(b"\n").rpartition(b"\n")
        Path(self.ledger).write_bytes(
            (head + b"\n" if head else b"") + last[:keep])

    def test_torn_result_row_fresh_plan_executes_and_heals(self):
        self.execute()
        self.tear_last_line()  # tear the executed result row
        outcome = self.execute(plan("lane:lane-2", NOW - 500))
        self.assertEqual(outcome["counts"]["executed"], 1)
        self.assertEqual(outcome["ledger_torn_tail_dropped"], 1)
        self.assertEqual(self.hook_runs(), 2)
        results = [r["result"] for r in self.rows()]
        self.assertEqual(results, ["plan_consumed",
                                   "action_started",
                                   "plan_consumed",
                                   "action_started", "executed"])

    def test_torn_result_row_cooldown_and_orphan_survive(self):
        self.execute()
        self.tear_last_line()
        # Same fingerprint, fresh plan: started row still cools.
        outcome = self.execute(plan(generated=NOW + 10),
                               now=NOW + 10)
        self.assertEqual(outcome["counts"]["executed"], 0)
        self.assertEqual(outcome["counts"]["rejected"], 1)
        self.assertIn("cooldown",
                      outcome["results"][0]["reason"])
        self.assertEqual(self.hook_runs(), 1)
        report = audit.audit_ledger(self.ledger, now=NOW + 100)
        self.assertEqual(report["corrupt"], [])
        self.assertEqual(len(report["orphans"]), 1)
        self.assertFalse(report["clean"])

    def test_torn_plan_consumed_plan_executes_once(self):
        # Crash during the decision append: marker torn, no hook
        # ever ran, so the plan is not consumed.
        p = plan()
        pfp = executor.plan_fingerprint(p)
        marker_row = {"schema": executor.LEDGER_SCHEMA,
                      "result": "plan_consumed",
                      "plan_fingerprint": pfp, "executed_at": NOW}
        Path(self.ledger).write_bytes(
            json.dumps(marker_row).encode()[:40])
        outcome = self.execute(p)
        self.assertEqual(outcome["counts"]["executed"], 1)
        self.assertEqual(outcome["ledger_torn_tail_dropped"], 1)
        replay = self.execute(p)
        self.assertEqual(replay["counts"]["executed"], 0)
        self.assertEqual(replay["counts"]["rejected"], 1)
        self.assertEqual(self.hook_runs(), 1)
        self.assertNotIn("ledger_torn_tail_dropped", replay)

    def test_torn_action_started_replay_still_rejected(self):
        self.execute()
        lines = Path(self.ledger).read_bytes().splitlines()
        # Keep marker + torn started row (crash before hook ran
        # is indistinguishable; marker blocks replay either way).
        Path(self.ledger).write_bytes(
            lines[0] + b"\n" + lines[1][:40])
        outcome = self.execute()
        self.assertEqual(outcome["counts"]["executed"], 0)
        self.assertEqual(outcome["counts"]["rejected"], 1)
        self.assertIn("already consumed",
                      outcome["results"][0]["reason"])
        self.assertEqual(self.hook_runs(), 1)

    def test_valid_unterminated_tail_accepted_and_sealed(self):
        self.execute()
        raw = Path(self.ledger).read_bytes()
        Path(self.ledger).write_bytes(raw.rstrip(b"\n"))
        outcome = self.execute(plan("lane:lane-2", NOW - 500))
        self.assertEqual(outcome["counts"]["executed"], 1)
        self.assertNotIn("ledger_torn_tail_dropped", outcome)
        self.assertEqual(len(self.rows()), 6)

    def test_terminated_corrupt_last_line_fails_closed(self):
        self.execute()
        with open(self.ledger, "ab") as handle:
            handle.write(b'{"result": "executed", torn\n')
        before = Path(self.ledger).read_bytes()
        with self.assertRaises(ValueError):
            self.execute(plan("lane:lane-2", NOW - 500))
        self.assertEqual(self.hook_runs(), 1)
        self.assertEqual(Path(self.ledger).read_bytes(), before)

    def test_mid_ledger_corruption_fails_closed(self):
        self.execute()
        lines = Path(self.ledger).read_bytes().splitlines()
        lines[1] = b'{"result": "action_started", torn'
        Path(self.ledger).write_bytes(b"\n".join(lines) + b"\n")
        with self.assertRaises(ValueError):
            self.execute(plan("lane:lane-2", NOW - 500))
        self.assertEqual(self.hook_runs(), 1)

    def test_torn_utf8_tail_dropped(self):
        Path(self.ledger).write_bytes(
            b'{"result": "rejected", "reason": "caf\xc3')
        outcome = self.execute()
        self.assertEqual(outcome["counts"]["executed"], 1)
        self.assertEqual(outcome["ledger_torn_tail_dropped"], 1)
        self.assertEqual(len(self.rows()), 3)

    def test_non_object_torn_tail_dropped(self):
        Path(self.ledger).write_bytes(b'["plan_consumed", "pfp"')
        outcome = self.execute()
        self.assertEqual(outcome["counts"]["executed"], 1)
        self.assertEqual(outcome["ledger_torn_tail_dropped"], 1)

    def test_clean_ledger_outcome_shape_unchanged(self):
        outcome = self.execute()
        self.assertNotIn("ledger_torn_tail_dropped", outcome)
        report = audit.audit_ledger(self.ledger, now=NOW + 100)
        self.assertTrue(report["clean"])
        self.assertNotIn("torn_tail_dropped", report["counts"])

    def test_audit_torn_tail_not_corrupt(self):
        self.execute()
        self.tear_last_line()
        report = audit.audit_ledger(self.ledger, now=NOW + 100)
        self.assertEqual(report["corrupt"], [])
        self.assertEqual(report["counts"]["corrupt_lines"], 0)
        self.assertEqual(report["counts"]["torn_tail_dropped"], 1)
        self.assertEqual(len(report["orphans"]), 1)

    def test_compact_drops_torn_and_checkpoint_records(self):
        for i in range(3):
            self.execute(plan("lane:lane-%d" % i, NOW - 600 + i))
        self.tear_last_line()
        with executor.ledger_lock(self.ledger):
            info = executor.compact_ledger(self.ledger, 4, now=NOW)
        self.assertTrue(info["compacted"])
        self.assertEqual(info["torn_tail_present"], 1)
        self.assertEqual(info["torn_tail_dropped"], 1)
        rows = self.rows()
        self.assertEqual(rows[0]["result"], "ledger_checkpoint")
        self.assertEqual(rows[0]["torn_tail_dropped"], 1)
        report = audit.audit_ledger(self.ledger, now=NOW + 100)
        self.assertEqual(report["counts"]["torn_tail_dropped"], 1)
        self.assertEqual(report["corrupt"], [])
        # Decisions unchanged: replay of a pruned plan rejected.
        outcome = self.execute(plan("lane:lane-0", NOW - 600))
        self.assertEqual(outcome["counts"]["executed"], 0)
        self.assertEqual(outcome["counts"]["rejected"], 1)

    def test_compact_terminated_corrupt_fails_closed(self):
        self.execute()
        with open(self.ledger, "ab") as handle:
            handle.write(b'{"result": "executed", torn\n')
        before = Path(self.ledger).read_bytes()
        with executor.ledger_lock(self.ledger):
            with self.assertRaises(ValueError):
                executor.compact_ledger(self.ledger, 2, now=NOW)
        self.assertEqual(Path(self.ledger).read_bytes(), before)

    def test_retention_execute_over_torn_stock(self):
        for i in range(3):
            self.execute(plan("lane:lane-%d" % i, NOW - 600 + i))
        self.tear_last_line()
        outcome = self.execute(plan("lane:lane-9", NOW - 100),
                               ledger_max_entries=4)
        self.assertEqual(outcome["counts"]["executed"], 1)
        self.assertEqual(outcome["ledger_torn_tail_dropped"], 1)
        report = audit.audit_ledger(self.ledger, now=NOW + 100)
        self.assertEqual(report["counts"]["torn_tail_dropped"], 1)
        self.assertEqual(report["corrupt"], [])

    def test_dry_run_over_torn_tail_surfaces_and_writes_nothing(self):
        self.execute()
        self.tear_last_line()
        before = Path(self.ledger).read_bytes()
        outcome = executor.execute_plan(
            plan("lane:lane-2", NOW - 500),
            policy=policy(self.marker), ledger_path=self.ledger,
            dry_run=True, now=NOW)
        self.assertEqual(outcome["counts"]["would_execute"], 1)
        self.assertEqual(outcome["ledger_torn_tail_dropped"], 1)
        self.assertEqual(Path(self.ledger).read_bytes(), before)
        self.assertEqual(self.hook_runs(), 1)

    def test_malformed_checkpoint_torn_field_fails_closed(self):
        self.execute()
        rows = self.rows()
        checkpoint = dict(rows[0])
        # Build a checkpoint via compaction, then corrupt field.
        with executor.ledger_lock(self.ledger):
            executor.compact_ledger(self.ledger, 2, now=NOW)
        rows = self.rows()
        rows[0]["torn_tail_dropped"] = "one"
        Path(self.ledger).write_text(
            "".join(json.dumps(r) + "\n" for r in rows))
        with self.assertRaises(ValueError):
            self.execute(plan("lane:lane-2", NOW - 500))
        self.assertEqual(self.hook_runs(), 1)


if __name__ == "__main__":
    unittest.main()
