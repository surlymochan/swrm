"""M90 slice 1 (#558): timeline semantic corruption handling.

Corrupt guardian records must be counted malformed, never coerced or
trusted; persisted state / window / subject filter fail loud. Legacy
shapes (pre-M52 no freshness, bypass/error without ts/state, entry-ts
fallback) are preserved.

Run: python3 -m unittest tests.test_guardian_timeline_corruption
"""

import importlib.util
import json
import os
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_module():
    path = os.path.join(ROOT, "bin", "guardian_timeline.py")
    spec = importlib.util.spec_from_file_location("guardian_timeline", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gt = load_module()


def entry(record_over=None, **row_over):
    record = {"subject": "lane:lane-1", "decision": "pause_new",
              "snapshot_state": "drained", "decided_at": 1000.0}
    record.update(record_over or {})
    row = {"id": "run-x", "ts": 1000.0, "guardian_gate": record}
    row.update(row_over)
    return row


class CorruptionCase(unittest.TestCase):
    def ledger(self, rows):
        fd, path = tempfile.mkstemp(suffix=".jsonl")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(row if isinstance(row, str)
                             else json.dumps(row))
                handle.write("\n")
        self.addCleanup(os.unlink, path)
        return path

    def timeline(self, rows, **kw):
        return gt.build_timeline([self.ledger(rows)], **kw)

    def assert_corrupt(self, rows, **kw):
        timeline = self.timeline(rows, **kw)
        self.assertEqual(timeline["totals"]["guardian_events"], 0)
        self.assertEqual(timeline["totals"]["malformed_lines"], len(rows))
        self.assertEqual(
            timeline["totals"]["corrupt_guardian_events"], len(rows))
        self.assertEqual(timeline["subjects"], [])
        return timeline


class TestCorruptRecordsCounted(CorruptionCase):
    def test_bad_timestamps(self):
        for ts in (float("nan"), float("inf"), -5.0, "1000", True):
            with self.subTest(ts=ts):
                self.assert_corrupt(
                    [entry({"decided_at": ts}, ts=ts)])

    def test_corrupt_decided_at_not_masked_by_entry_ts(self):
        self.assert_corrupt([entry({"decided_at": "soon"})])

    def test_allow_pause_require_timestamp(self):
        self.assert_corrupt([entry({"decided_at": None}, ts=None)])
        self.assert_corrupt([entry(
            {"decision": "allow", "snapshot_state": "ok",
             "decided_at": None}, ts=None)])

    def test_bad_subjects(self):
        for subject in (123, ["lane:x"], " lane:lane-1 ", "lane1",
                        "lane:", ":lane-1", "", "lane:" + "x" * 300,
                        "lane:lane 1", None):
            with self.subTest(subject=subject):
                self.assert_corrupt([entry({"subject": subject})])

    def test_bad_snapshot_states(self):
        for state in ("dwon", ["down"], 3, None, "DOWN"):
            with self.subTest(state=state):
                self.assert_corrupt([entry({"snapshot_state": state})])

    def test_bad_freshness(self):
        cases = [
            {"snapshot_freshness": "freshh",
             "snapshot_age_seconds": 5.0, "max_snapshot_age_seconds": 300},
            {"snapshot_freshness": 42, "snapshot_age_seconds": "old",
             "max_snapshot_age_seconds": True},
            {"snapshot_freshness": "fresh",
             "snapshot_age_seconds": -99999.0,
             "max_snapshot_age_seconds": 300},
            {"snapshot_freshness": "fresh",
             "snapshot_age_seconds": 500.0,
             "max_snapshot_age_seconds": 300},
            {"snapshot_freshness": "stale",
             "snapshot_age_seconds": 5.0, "max_snapshot_age_seconds": 300},
            {"snapshot_freshness": "stale",
             "snapshot_age_seconds": 3600.0,
             "max_snapshot_age_seconds": -1},
            {"snapshot_freshness": "stale",
             "snapshot_age_seconds": 3600.0,
             "max_snapshot_age_seconds": "300"},
            {"snapshot_age_seconds": 5.0},
            {"snapshot_freshness": "fresh",
             "max_snapshot_age_seconds": 300},
            {"snapshot_freshness": "missing",
             "snapshot_age_seconds": 5.0, "max_snapshot_age_seconds": 300},
            {"snapshot_freshness": "disabled",
             "snapshot_age_seconds": 5.0, "max_snapshot_age_seconds": 300},
            {"snapshot_freshness": "future",
             "snapshot_age_seconds": 5.0, "max_snapshot_age_seconds": 300},
        ]
        for record in cases:
            with self.subTest(record=record):
                self.assert_corrupt([entry(record)])

    def test_bad_flags_and_kind_and_dry_run(self):
        self.assert_corrupt([entry(batch_guardian_gate="false")])
        self.assert_corrupt([entry(fleet_guardian_gate=1)])
        self.assert_corrupt([entry(kind=123)])
        self.assert_corrupt([entry({"dry_run": "false"})])

    def test_bogus_decision_and_non_dict_gate_are_malformed(self):
        self.assert_corrupt([{"guardian_gate": {
            "subject": "lane:lane-1", "decision": "ALLOW",
            "snapshot_state": "ok", "decided_at": 1.0}}])
        self.assert_corrupt([{"guardian_gate": "pause_new"}])
        self.assert_corrupt([{"guardian_gate": None}])

    def test_corrupt_mixed_with_valid(self):
        timeline = self.timeline([
            entry(), entry({"subject": 123}),
            entry({"decision": "allow", "snapshot_state": "ok",
                   "decided_at": 1600.0})])
        self.assertEqual(timeline["totals"]["guardian_events"], 2)
        self.assertEqual(timeline["totals"]["malformed_lines"], 1)
        self.assertEqual(timeline["totals"]["corrupt_guardian_events"], 1)
        episode = timeline["subjects"][0]["pause_episodes"][0]
        self.assertEqual(episode["duration_seconds"], 600.0)


class TestLegacyPreserved(CorruptionCase):
    def test_pre_m52_no_freshness(self):
        timeline = self.timeline([entry()])
        note = timeline["subjects"][0]["notifications"][0]
        self.assertIsNone(note["snapshot_freshness"])
        self.assertIsNone(note["snapshot_age_seconds"])
        self.assertIsNone(note["max_snapshot_age_seconds"])

    def test_bypass_and_error_without_ts_or_state(self):
        timeline = self.timeline([
            entry(),
            entry({"decision": "bypassed", "snapshot_state": None,
                   "decided_at": None}, ts=None),
            entry({"decision": "error", "snapshot_state": None,
                   "decided_at": None}, ts=None)])
        subject = timeline["subjects"][0]
        self.assertEqual(subject["totals"]["bypassed"], 1)
        self.assertEqual(subject["totals"]["error"], 1)
        self.assertTrue(subject["pause_episodes"][0]["open"])
        self.assertEqual(subject["pause_episodes"][0]["bypassed"], 1)

    def test_entry_ts_fallback_and_int_timestamps(self):
        timeline = self.timeline([
            entry({"decided_at": None}, ts=1000),
            entry({"decision": "allow", "snapshot_state": "ok",
                   "decided_at": 1600}, ts=1600)])
        episode = timeline["subjects"][0]["pause_episodes"][0]
        self.assertEqual(episode["duration_seconds"], 600.0)

    def test_valid_freshness_variants(self):
        for record in (
                {"snapshot_freshness": "fresh",
                 "snapshot_age_seconds": 5.0,
                 "max_snapshot_age_seconds": 300},
                {"snapshot_freshness": "stale",
                 "snapshot_age_seconds": 3600.0,
                 "max_snapshot_age_seconds": 300},
                {"snapshot_freshness": "missing",
                 "snapshot_age_seconds": None,
                 "max_snapshot_age_seconds": 300},
                {"snapshot_freshness": "invalid",
                 "snapshot_age_seconds": None,
                 "max_snapshot_age_seconds": 300},
                {"snapshot_freshness": "future",
                 "snapshot_age_seconds": -120.0,
                 "max_snapshot_age_seconds": 300},
                {"snapshot_freshness": "disabled",
                 "snapshot_age_seconds": 5.0,
                 "max_snapshot_age_seconds": None},
                {"snapshot_freshness": "disabled",
                 "snapshot_age_seconds": None,
                 "max_snapshot_age_seconds": None}):
            with self.subTest(record=record):
                timeline = self.timeline([entry(record)])
                self.assertEqual(timeline["totals"]["guardian_events"], 1)
                self.assertEqual(timeline["totals"]["malformed_lines"], 0)

    def test_non_guardian_still_counted_separately(self):
        timeline = self.timeline([{"id": "plain", "ts": 1}, entry()])
        self.assertEqual(timeline["inputs"][0]["non_guardian"], 1)
        self.assertEqual(timeline["totals"]["malformed_lines"], 0)


class TestStateAndWindowFailLoud(CorruptionCase):
    def test_corrupt_state_raises(self):
        states = [
            {"subjects": {"lane:lane-1": {"decision": "ALLOW"}}},
            {"subjects": {"lane:lane-1": {"decision": 1}}},
            {"subjects": {"lane:lane-1": {"decision": ["allow"]}}},
            {"subjects": []},
            [],
            {"schema": "other/9",
             "subjects": {"lane:lane-1": {"decision": "allow"}}},
            {"subjects": {"lane:lane-1": "allow"}},
            {"subjects": {"bad subject": {"decision": "allow"}}},
        ]
        for state in states:
            with self.subTest(state=state):
                with self.assertRaises(gt.TimelineStateError):
                    self.timeline([entry()], state=state)

    def test_valid_state_still_wins(self):
        state = {"schema": "guardian-admission-state/1",
                 "subjects": {"lane:lane-1": {"decision": "allow",
                                              "consecutive_bad": 0}}}
        timeline = self.timeline([entry()], state=state)
        self.assertEqual(timeline["subjects"][0]["current_decision"],
                         "allow")

    def test_bad_window_and_subject_filter_raise(self):
        for kw in ({"since": float("nan")}, {"until": float("inf")},
                   {"since": 2000.0, "until": 1000.0},
                   {"since": -1.0}, {"subject": "no-colon"},
                   {"subject": 123}):
            with self.subTest(kw=kw):
                with self.assertRaises(ValueError):
                    self.timeline([entry()], **kw)

    def test_cli_corrupt_state_exit_2(self):
        ledger = self.ledger([entry()])
        fd, state_path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"subjects": {"lane:lane-1": {"decision": "ALLOW"}}},
                      handle)
        self.addCleanup(os.unlink, state_path)
        self.assertEqual(
            gt.main(["--ledger", ledger, "--state", state_path]), 2)

    def test_cli_bad_window_exit_2(self):
        ledger = self.ledger([entry()])
        self.assertEqual(
            gt.main(["--ledger", ledger, "--since", "nan"]), 2)


if __name__ == "__main__":
    unittest.main()
