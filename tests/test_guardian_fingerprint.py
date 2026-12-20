"""M55 slice 1 (#383): guardian failure fingerprint registry.

Run: python3 -m unittest tests.test_guardian_fingerprint
"""

import importlib.util
import json
import os
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_module():
    path = os.path.join(ROOT, "bin", "guardian_fingerprint.py")
    spec = importlib.util.spec_from_file_location(
        "guardian_fingerprint", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gf = load_module()


def decision(subject="lane:lane-1", decision="pause_new", state="down",
             reasons=("state down pauses new assignments immediately",)):
    return {
        "schema": "guardian-admission/1",
        "subject": subject,
        "decision": decision,
        "snapshot_state": state,
        "effective_state": state,
        "reasons": list(reasons),
    }


class FingerprintCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.registry_path = os.path.join(self.dir, "registry.json")
        self.decisions_path = os.path.join(self.dir, "decisions.json")

    def write_decisions(self, payload):
        with open(self.decisions_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)

    def run_scan(self, payload, now=1000.0):
        self.write_decisions(payload)
        return gf.scan_files(self.decisions_path, self.registry_path,
                             now=now)

    def registry(self):
        with open(self.registry_path, encoding="utf-8") as handle:
            return json.load(handle)

    def only_entry(self):
        entries = self.registry()["entries"]
        self.assertEqual(len(entries), 1)
        return next(iter(entries.values()))


class TestRegistration(FingerprintCase):
    def test_first_pause_registers_unresolved_episode_1(self):
        summary = self.run_scan([decision()], now=1000.0)
        self.assertEqual(summary["counts"]["new"], 1)
        self.assertEqual(summary["counts"]["repeat"], 0)
        self.assertEqual(summary["counts"]["unresolved_total"], 1)
        entry = self.only_entry()
        self.assertEqual(entry["subject"], "lane:lane-1")
        self.assertEqual(entry["state"], "down")
        self.assertEqual(entry["status"], "unresolved")
        self.assertEqual(entry["episode"], 1)
        self.assertEqual(entry["seen_count"], 1)
        self.assertEqual(entry["first_seen"], 1000.0)
        self.assertEqual(entry["last_seen"], 1000.0)
        self.assertIsNone(entry["resolved_at"])
        self.assertEqual(entry["diagnosis"]["status"], "pending")
        self.assertEqual(summary["new"], [entry["fingerprint"]])

    def test_repeat_poll_counts_without_new_entry(self):
        self.run_scan([decision()], now=1000.0)
        summary = self.run_scan([decision()], now=1060.0)
        self.assertEqual(summary["counts"]["new"], 0)
        self.assertEqual(summary["counts"]["repeat"], 1)
        entry = self.only_entry()
        self.assertEqual(entry["seen_count"], 2)
        self.assertEqual(entry["first_seen"], 1000.0)
        self.assertEqual(entry["last_seen"], 1060.0)
        self.assertEqual(entry["episode"], 1)

    def test_allow_never_registers(self):
        summary = self.run_scan(
            [decision(decision="allow", state="ok", reasons=())])
        self.assertEqual(summary["counts"]["new"], 0)
        self.assertEqual(self.registry()["entries"], {})

    def test_allow_resolves_unresolved_entry(self):
        self.run_scan([decision()], now=1000.0)
        summary = self.run_scan(
            [decision(decision="allow", state="ok", reasons=())],
            now=2000.0)
        self.assertEqual(summary["counts"]["resolved"], 1)
        self.assertEqual(summary["counts"]["unresolved_total"], 0)
        entry = self.only_entry()
        self.assertEqual(entry["status"], "resolved")
        self.assertEqual(entry["resolved_at"], 2000.0)
        self.assertEqual(summary["resolved"], [entry["fingerprint"]])

    def test_reappearance_after_resolved_starts_new_episode(self):
        self.run_scan([decision()], now=1000.0)
        self.run_scan([decision()], now=1060.0)
        self.run_scan([decision(decision="allow", state="ok",
                                 reasons=())], now=2000.0)
        summary = self.run_scan([decision()], now=3000.0)
        self.assertEqual(summary["counts"]["new"], 1)
        entry = self.only_entry()
        self.assertEqual(entry["episode"], 2)
        self.assertEqual(entry["status"], "unresolved")
        self.assertEqual(entry["seen_count"], 1)
        self.assertEqual(entry["first_seen"], 3000.0)
        self.assertIsNone(entry["resolved_at"])
        self.assertEqual(entry["diagnosis"]["status"], "pending")

    def test_pause_and_allow_same_subject_pause_wins(self):
        self.run_scan([decision()], now=1000.0)
        summary = self.run_scan(
            [decision(),
             decision(decision="allow", state="ok", reasons=())],
            now=1060.0)
        self.assertEqual(summary["counts"]["resolved"], 0)
        self.assertEqual(summary["counts"]["repeat"], 1)
        self.assertEqual(self.only_entry()["status"], "unresolved")

    def test_distinct_subjects_and_states_distinct_fingerprints(self):
        summary = self.run_scan([
            decision(subject="lane:a"),
            decision(subject="lane:b"),
            decision(subject="lane:a", state="drained",
                     reasons=("state drained pauses",)),
        ])
        self.assertEqual(summary["counts"]["new"], 3)
        self.assertEqual(len(self.registry()["entries"]), 3)

    def test_single_decision_and_cycle_report_shapes(self):
        summary = self.run_scan(decision(), now=1000.0)
        self.assertEqual(summary["counts"]["new"], 1)
        cycle_report = {"schema": "guardian-cycle/1", "decisions": [{
            "subject": "lane:lane-1", "decision": "pause_new",
            "reason": "state down pauses new assignments immediately",
            "reasons": ["state down pauses new assignments immediately"],
            "snapshot_state": "down", "effective_state": "down",
        }]}
        summary = self.run_scan(cycle_report, now=1060.0)
        self.assertEqual(summary["counts"]["repeat"], 1)
        self.assertEqual(self.only_entry()["seen_count"], 2)


class TestFingerprintStability(FingerprintCase):
    def test_volatile_numbers_do_not_change_fingerprint(self):
        # Admission reasons embed ages/counts/thresholds that change
        # every poll; normalization collapses digit runs to '#'.
        first = gf.fingerprint_for(
            "lane:a", "stale",
            ["snapshot_stale: age 301s exceeds max 300; "
             "effective state stale"])
        second = gf.fingerprint_for(
            "lane:a", "stale",
            ["snapshot_stale: age 9999s exceeds max 300; "
             "effective state stale"])
        self.assertEqual(first, second)

    def test_case_and_whitespace_normalized(self):
        self.assertEqual(
            gf.fingerprint_for("lane:a", "down", "State  DOWN\npauses"),
            gf.fingerprint_for("lane:a", "down", "state down pauses"))

    def test_different_words_different_fingerprint(self):
        self.assertNotEqual(
            gf.fingerprint_for("lane:a", "down", "disk full"),
            gf.fingerprint_for("lane:a", "down", "cpu saturated"))

    def test_reason_detail_change_still_repeat_not_new(self):
        self.run_scan([decision(
            state="stale",
            reasons=("snapshot_stale: age 301s exceeds max 300",))],
            now=1000.0)
        summary = self.run_scan([decision(
            state="stale",
            reasons=("snapshot_stale: age 4321s exceeds max 300",))],
            now=1060.0)
        self.assertEqual(summary["counts"]["new"], 0)
        self.assertEqual(summary["counts"]["repeat"], 1)


class TestGuardrails(FingerprintCase):
    def test_corrupt_registry_fails_loud_and_is_not_overwritten(self):
        with open(self.registry_path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        self.write_decisions([decision()])
        with self.assertRaises(gf.RegistryError):
            gf.scan_files(self.decisions_path, self.registry_path,
                          now=1000.0)
        with open(self.registry_path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "{not json")

    def test_wrong_schema_registry_fails_loud(self):
        with open(self.registry_path, "w", encoding="utf-8") as handle:
            json.dump({"schema": "other/9", "entries": {}}, handle)
        self.write_decisions([decision()])
        with self.assertRaises(gf.RegistryError):
            gf.scan_files(self.decisions_path, self.registry_path,
                          now=1000.0)

    def test_malformed_entries_counted_and_skipped(self):
        summary = self.run_scan([
            decision(),
            "not-a-dict",
            {"decision": "pause_new"},               # no subject
            {"subject": "lane:x", "decision": "bogus"},
            {"subject": "", "decision": "pause_new"},
            42,
        ])
        self.assertEqual(summary["counts"]["new"], 1)
        self.assertEqual(summary["counts"]["malformed"], 5)
        self.assertEqual(summary["counts"]["decisions"], 1)

    def test_subject_cap_bounds_input(self):
        payload = [decision(subject="lane:s%d" % i)
                   for i in range(gf.MAX_SUBJECTS + 5)]
        summary = self.run_scan(payload)
        self.assertEqual(summary["counts"]["new"], gf.MAX_SUBJECTS)
        self.assertEqual(summary["counts"]["malformed"], 5)

    def test_long_fields_truncated(self):
        summary = self.run_scan([decision(
            subject="lane:" + "x" * 500,
            reasons=("r" * 5000,))])
        self.assertEqual(summary["counts"]["new"], 1)
        entry = self.only_entry()
        self.assertLessEqual(len(entry["subject"]), gf.MAX_SUBJECT_LEN)
        self.assertLessEqual(len(entry["reason"]), gf.MAX_REASON_LEN)

    def test_registry_survives_reload(self):
        self.run_scan([decision()], now=1000.0)
        registry = gf.load_registry(self.registry_path)
        self.assertEqual(len(registry["entries"]), 1)
        summary = gf.scan([decision()], registry, now=1060.0)
        self.assertEqual(summary["counts"]["repeat"], 1)


class TestCli(FingerprintCase):
    def test_cli_scan_exit_0_and_json_summary(self):
        import contextlib
        import io
        self.write_decisions([decision()])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = gf.main(["scan", "--decisions", self.decisions_path,
                          "--registry", self.registry_path,
                          "--now", "1000"])
        self.assertEqual(rc, 0)
        summary = json.loads(out.getvalue())
        self.assertEqual(summary["counts"]["new"], 1)
        self.assertEqual(summary["scanned_at"], 1000.0)

    def test_cli_corrupt_registry_exit_2(self):
        with open(self.registry_path, "w", encoding="utf-8") as handle:
            handle.write("garbage")
        self.write_decisions([decision()])
        rc = gf.main(["scan", "--decisions", self.decisions_path,
                      "--registry", self.registry_path])
        self.assertEqual(rc, 2)
        with open(self.registry_path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "garbage")

    def test_cli_missing_decisions_exit_2_no_registry_written(self):
        rc = gf.main(["scan", "--decisions",
                      os.path.join(self.dir, "absent.json"),
                      "--registry", self.registry_path])
        self.assertEqual(rc, 2)
        self.assertFalse(os.path.exists(self.registry_path))


if __name__ == "__main__":
    unittest.main()
