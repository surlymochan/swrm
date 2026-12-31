"""M91 slice 1: recovery ledger audit semantic corruption.

The audit is the operator/cycle verdict on ledger integrity; a
semantically corrupt row must be a finding, never a crash, a
false clean, a pairing partner, or legacy-hidden.
"""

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

NOW = 1_797_000_000.0


def row(result, **kw):
    entry = {"schema": executor.LEDGER_SCHEMA, "result": result,
             "action": "reschedule_unsent", "subject": "lane:lane-1",
             "fingerprint": "fp1", "plan_fingerprint": "plan1",
             "work_item": None, "executed_at": NOW, "duration_s": 0.0,
             "exit_code": None}
    entry.update(kw)
    return entry


def marker(**kw):
    return row("plan_consumed", subject=None, fingerprint=None,
               action=None, **kw)


def pair(**kw):
    return [marker(), row("action_started", **kw),
            row("executed", executed_at=NOW + 1,
                **{k: v for k, v in kw.items() if k != "executed_at"})]


class AuditCorruptionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="m91-audit-")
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

    def kinds(self, report):
        return [a["kind"] for a in report["anomalies"]]

    def test_control_clean_and_legacy_preserved(self):
        self.write(pair())
        self.assertTrue(self.run_audit()["clean"])
        # Pre-M65 legacy result (valid row, older than first started).
        self.write([row("executed", executed_at=NOW - 10),
                    marker(), row("action_started"),
                    row("executed", executed_at=NOW + 1)])
        report = self.run_audit()
        self.assertTrue(report["clean"], report)
        self.assertEqual(report["counts"]["legacy_results"], 1)

    def test_unhashable_identity_is_finding_not_crash(self):
        for lines in ([marker(), row("action_started",
                                     fingerprint=["fp1"])],
                      [row("action_started", plan_fingerprint=["p"])],
                      [marker(plan_fingerprint=1),
                       marker(plan_fingerprint="p2")]):
            self.write(lines)
            report = self.run_audit()
            self.assertFalse(report["clean"])
            self.assertIn("malformed_row", self.kinds(report))

    def test_semantic_identity_corruption_not_false_clean(self):
        for kw in ({"subject": {"x": 1}}, {"action": "restart"},
                   {"subject": "lane1"}, {"subject": " lane:lane-1 "},
                   {"fingerprint": 123}, {"schema": "bogus/9"},
                   {"work_item": ["w"]}, {"exit_code": "zero"},
                   {"duration_s": "x"}, {"duration_s": -1}):
            self.write(pair(**kw))
            report = self.run_audit()
            self.assertFalse(report["clean"], kw)
            self.assertIn("malformed_row", self.kinds(report), kw)

    def test_corrupt_rows_do_not_pair(self):
        self.write([marker(), row("action_started", subject={"x": 1}),
                    row("executed", executed_at=NOW + 1)])
        report = self.run_audit()
        self.assertEqual(report["counts"]["paired_results"], 0)
        self.assertFalse(report["clean"])

    def test_timestamp_corruption(self):
        for ts in (-9, 10 ** 400, "1797000000", True, None):
            self.write([marker(), row("action_started", executed_at=ts)])
            report = self.run_audit()
            self.assertFalse(report["clean"], ts)
        # Negative-ts result is not legacy-hidden.
        self.write([row("executed", executed_at=-999999),
                    row("action_started")])
        report = self.run_audit()
        self.assertEqual(report["counts"]["legacy_results"], 0)
        self.assertIn("malformed_row", self.kinds(report))
        # Far-future started row is a finding, age not trusted.
        self.write([marker(), row("action_started",
                                  executed_at=NOW + 10 ** 9)])
        report = self.run_audit(cooldown_s=60)
        self.assertIn("future_executed_at", self.kinds(report))

    def test_strict_json_lines(self):
        nan_line = ('{"result":"executed","action":"reschedule_unsent",'
                    '"subject":"lane:a","fingerprint":"fp1",'
                    '"plan_fingerprint":"plan1","executed_at":NaN}')
        dup_line = ('{"result":"action_started","result":"executed",'
                    '"action":"reschedule_unsent","subject":"lane:a",'
                    '"fingerprint":"fp1","plan_fingerprint":"plan1",'
                    '"executed_at":%r}' % NOW)
        for line in (nan_line, dup_line):
            self.write([marker(), line])
            report = self.run_audit()
            self.assertFalse(report["clean"])
            self.assertEqual(report["counts"]["corrupt_lines"], 1)
            json.dumps(report, allow_nan=False)

    def test_now_validated(self):
        self.write(pair())
        for bad in (float("nan"), float("inf"), -5, "now", True):
            with self.assertRaises(ValueError):
                self.run_audit(now=bad)

    def test_plan_validated_fail_loud(self):
        plan = {"schema": "guardian-recovery-plan/1",
                "generated_at": NOW,
                "actions": [{"subject": "lane:lane-1",
                             "action": "reschedule_unsent",
                             "fingerprint": "fp1"}]}
        pfp = executor.plan_fingerprint(plan)
        self.write([marker(plan_fingerprint=pfp),
                    row("action_started", plan_fingerprint=pfp),
                    row("executed", plan_fingerprint=pfp,
                        executed_at=NOW + 1)])
        self.assertTrue(self.run_audit(plan=plan)["clean"])
        for mutate in (
                lambda p: p["actions"][0].update(fingerprint=["fp1"]),
                lambda p: p["actions"][0].pop("fingerprint"),
                lambda p: p["actions"][0].update(action="bogus"),
                lambda p: p["actions"][0].update(subject=123),
                lambda p: p.update(generated_at=float("nan"))):
            bad = json.loads(json.dumps(plan))
            mutate(bad)
            with self.assertRaises(ValueError):
                self.run_audit(plan=bad)

    def test_cli_strict_output_and_exit_codes(self):
        self.write([marker(), row("action_started", argv="rm -rf")])
        proc = subprocess.run(
            [sys.executable,
             str(ROOT / "bin" / "guardian_recovery_audit.py"),
             "--ledger", self.ledger, "--now", str(NOW + 100)],
            capture_output=True, text=True)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        report = json.loads(
            proc.stdout,
            parse_constant=lambda x: (_ for _ in ()).throw(
                ValueError(x)))
        self.assertFalse(report["clean"])
        proc = subprocess.run(
            [sys.executable,
             str(ROOT / "bin" / "guardian_recovery_audit.py"),
             "--ledger", self.ledger, "--now", "nan"],
            capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2, proc.stderr)


if __name__ == "__main__":
    unittest.main()
