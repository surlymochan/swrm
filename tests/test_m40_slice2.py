"""M40 slice 2 (#306): lesson injection-effectiveness accounting.

`lessons stats` aggregates the ledger's `lessons_injected` field into
per-lesson injection counts plus the recorded outcome distribution of the
runs that received each lesson. Read-only; empty/missing data is reported
as empty, never invented.
"""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _load

xs = _load.load()


def entry(lessons, status="done", exec_pass=True, ts=1000.0, **extra):
    row = {"id": extra.pop("id", "run"), "ts": ts, "status": status,
           "lessons_injected": lessons}
    if exec_pass is not None:
        row["exec_pass"] = exec_pass
    row.update(extra)
    return row


class ComputeLessonStatsTests(unittest.TestCase):
    def test_aggregates_injections_and_outcome_distribution(self):
        result = xs.compute_lesson_stats([
            entry(["L-0001", "L-0002"], status="done", exec_pass=True, ts=10),
            entry(["L-0001"], status="failed", exec_pass=False, ts=20),
            entry(["L-0001", "L-0002"], status="partial", exec_pass=None, ts=30),
            entry([], status="done", exec_pass=True, ts=40),
        ])
        self.assertEqual(result["totals"], {
            "entries": 4, "entries_with_field": 4, "entries_missing_field": 0,
            "runs_with_lessons": 3, "runs_without_lessons": 1,
            "injections": 5, "malformed_lesson_ids": 0})
        rows = {row["id"]: row for row in result["lessons"]}
        self.assertEqual([row["id"] for row in result["lessons"]], ["L-0001", "L-0002"])
        self.assertEqual(rows["L-0001"]["injections"], 3)
        self.assertEqual(rows["L-0001"]["statuses"],
                         {"done": 1, "failed": 1, "partial": 1})
        self.assertEqual(rows["L-0001"]["exec_pass"],
                         {"true": 1, "false": 1, "unknown": 1})
        self.assertEqual(rows["L-0001"]["first_ts"], 10)
        self.assertEqual(rows["L-0001"]["last_ts"], 30)
        self.assertEqual(rows["L-0002"]["injections"], 2)
        self.assertEqual(rows["L-0002"]["statuses"], {"done": 1, "partial": 1})
        self.assertEqual(result["baseline"]["with_lessons"],
                         {"runs": 3, "statuses": {"done": 1, "failed": 1, "partial": 1}})
        self.assertEqual(result["baseline"]["without_lessons"],
                         {"runs": 1, "statuses": {"done": 1}})

    def test_sort_is_injections_desc_then_id(self):
        result = xs.compute_lesson_stats([
            entry(["L-0009", "L-0003"]), entry(["L-0009"]), entry(["L-0007"])])
        self.assertEqual([row["id"] for row in result["lessons"]],
                         ["L-0009", "L-0003", "L-0007"])

    def test_duplicate_id_in_one_entry_counts_once(self):
        result = xs.compute_lesson_stats([entry(["L-0001", "L-0001"])])
        self.assertEqual(result["lessons"][0]["injections"], 1)
        self.assertEqual(result["totals"]["injections"], 1)

    def test_empty_ledger_reports_empty(self):
        result = xs.compute_lesson_stats([])
        self.assertEqual(result["lessons"], [])
        self.assertEqual(result["totals"]["entries"], 0)
        text = xs.lesson_stats_text(result, "/tmp/ledger.jsonl")
        self.assertIn("no lesson injections recorded in ledger", text)
        self.assertIn("ledger entries: 0", text)

    def test_entries_without_injections_report_empty_not_invented(self):
        result = xs.compute_lesson_stats([entry([]), entry([], status="failed")])
        self.assertEqual(result["lessons"], [])
        self.assertEqual(result["totals"]["runs_without_lessons"], 2)
        self.assertIn("no lesson injections recorded in ledger",
                      xs.lesson_stats_text(result, "ledger.jsonl"))

    def test_old_entries_missing_or_malformed_field_are_counted_not_guessed(self):
        result = xs.compute_lesson_stats([
            {"id": "old-1", "status": "done"},                      # pre-field entry
            {"id": "old-2", "status": "failed", "lessons_injected": None},
            {"id": "old-3", "status": "done", "lessons_injected": "L-0001"},
            entry(["L-0001", 42, "", None], status="done"),
            "not-a-dict",
        ])
        self.assertEqual(result["totals"]["entries"], 4)
        self.assertEqual(result["totals"]["entries_with_field"], 1)
        self.assertEqual(result["totals"]["entries_missing_field"], 3)
        self.assertEqual(result["totals"]["malformed_lesson_ids"], 3)
        self.assertEqual([row["id"] for row in result["lessons"]], ["L-0001"])
        # Missing-field entries join neither baseline group.
        self.assertEqual(result["baseline"]["with_lessons"]["runs"], 1)
        self.assertEqual(result["baseline"]["without_lessons"]["runs"], 0)

    def test_missing_status_and_ts_are_unknown_not_invented(self):
        row = entry(["L-0001"], exec_pass=None)
        del row["status"], row["ts"]
        result = xs.compute_lesson_stats([row])
        lesson = result["lessons"][0]
        self.assertEqual(lesson["statuses"], {"unknown": 1})
        self.assertEqual(lesson["exec_pass"], {"true": 0, "false": 0, "unknown": 1})
        self.assertIsNone(lesson["first_ts"])
        self.assertIsNone(lesson["last_ts"])


class LessonsStatsCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="openswarm-m40s2-")
        self.root = Path(self.tmp.name)
        self.ledger = self.root / "ledger.jsonl"
        self.constants = {key: getattr(xs, key) for key in ("DATA", "LEDGER")}
        xs.DATA = str(self.root / "data")
        xs.LEDGER = str(self.ledger)

    def tearDown(self):
        for key, value in self.constants.items():
            setattr(xs, key, value)
        self.tmp.cleanup()

    def write_ledger(self, rows):
        self.ledger.write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    def run_stats(self, *args):
        original_argv = sys.argv
        try:
            sys.argv = ["openswarm", "lessons", "stats", *args]
            output = io.StringIO()
            with mock.patch.object(xs, "load_policy", return_value={}), \
                    contextlib.redirect_stdout(output):
                xs.main()
            return output.getvalue()
        finally:
            sys.argv = original_argv

    def test_cli_text_and_json(self):
        self.write_ledger([
            entry(["L-0001", "L-0002"], status="done"),
            entry(["L-0001"], status="failed", exec_pass=False),
            entry([], status="done"),
        ])
        text = self.run_stats()
        self.assertIn("lesson injection stats", text)
        self.assertIn("L-0001", text)
        self.assertIn("done=1 failed=1", text)
        self.assertIn("runs with lessons: 2", text)
        payload = json.loads(self.run_stats("--json"))
        self.assertEqual(payload["ledger"], str(self.ledger))
        self.assertEqual(payload["totals"]["injections"], 3)
        self.assertEqual(payload["lessons"][0]["id"], "L-0001")

    def test_cli_missing_ledger_file_reports_empty(self):
        text = self.run_stats()
        self.assertIn("no lesson injections recorded in ledger", text)
        self.assertIn("ledger entries: 0", text)

    def test_cli_ledger_flag_overrides_default(self):
        other = self.root / "other.jsonl"
        other.write_text(json.dumps(entry(["L-7777"])) + "\n", encoding="utf-8")
        payload = json.loads(self.run_stats("--ledger", str(other), "--json"))
        self.assertEqual(payload["ledger"], str(other))
        self.assertEqual([row["id"] for row in payload["lessons"]], ["L-7777"])

    def test_cli_is_read_only(self):
        self.write_ledger([entry(["L-0001"])])
        before = self.ledger.read_bytes()
        self.run_stats()
        self.run_stats("--json")
        self.assertEqual(self.ledger.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
