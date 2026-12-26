"""M72 tests: supervised history retention with exact checkpoint
(#467/#468). Synthetic ledger rows carry every count family the
summary aggregates, so compaction exactness is checked field by
field, not just on cycle totals."""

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


def fake_sample(**kwargs):
    return {"kind": "resource", "id": "local-host",
            "ts": kwargs.get("now"), "mem_pct": 40.0,
            "disk_pct": 50.0, "sources": {"mem_pct": "fixture"},
            "unavailable": {}}


def cycle_entry(index, status="ok", fingerprint=None):
    entry = {
        "schema": gc.SCHEMA_HISTORY, "kind": "cycle",
        "cycle_index": index, "started_at": NOW + index * 60,
        "finished_at": NOW + index * 60 + 1.5, "status": status,
        "duration_s": 1.25 + index * 0.001,
        "failed_stage": "sample" if status != "ok" else None,
        "error": "boom" if status != "ok" else None,
        "decision_counts": {"allow": 1},
        "consecutive_failures": 1 if status != "ok" else 0,
        "next_wait_s": 60.0,
        "fingerprint_counts": {
            "new": 1, "repeat": index, "resolved": 0,
            "malformed": 0, "diagnosis_done": 1,
            "diagnosis_failed": index % 2, "diagnosis_skipped": 0,
            "flap": index % 3, "unresolved_total": index},
        "recovery_counts": {"candidates": 2, "planned": 1,
                            "skipped": 1, "truncated": 0},
        "recovery_audit_counts": {
            "rows": 10 + index, "corrupt_lines": 0,
            "orphans": 1 if fingerprint else 0, "anomalies": 0,
            "plans_consumed": index, "paired_results": index,
            "legacy_results": 0,
            "findings": 1 if fingerprint else 0,
            "findings_streak": index if fingerprint else 0,
            "findings_unchanged_streak": index if fingerprint else 0,
            "findings_escalated": 1 if index >= 3 and fingerprint
            else 0,
            "escalation_hook_fired": 1 if index == 3 else 0,
            "escalation_hook_failed": 0,
            "escalation_hook_attempts": min(index, 2)},
        "recovery_audit_findings_fingerprint": fingerprint,
    }
    return entry


def stop_entry(reason="completed"):
    return {"schema": gc.SCHEMA_HISTORY, "kind": "supervisor_stop",
            "reason": reason, "cycles_run": 3, "at": NOW}


def rich_entries():
    entries = [cycle_entry(0), cycle_entry(1, fingerprint="aaaa"),
               cycle_entry(2, status="failed", fingerprint="aaaa"),
               stop_entry("max_consecutive_failures"),
               cycle_entry(3, fingerprint="bbbb"),
               cycle_entry(4, fingerprint="bbbb"),
               cycle_entry(5), stop_entry()]
    return entries


class RetentionTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "state")
        self.history = os.path.join(self.state, "history.jsonl")

    def write_history(self, entries):
        os.makedirs(self.state, exist_ok=True)
        with open(self.history, "w", encoding="utf-8") as fh:
            for entry in entries:
                fh.write(json.dumps(entry, sort_keys=True) + "\n")

    def physical(self):
        return gc.read_history(self.history)


class TestExactCompaction(RetentionTestBase):
    def test_summary_exact_after_compaction(self):
        entries = rich_entries()
        self.write_history(entries)
        before = gc.summarize_history(entries)
        self.assertNotIn("history_pruned_entries", before)
        count = gc.compact_history(self.history, 4, now=NOW)
        self.assertEqual(count, 4)
        physical = self.physical()
        self.assertEqual(len(physical), 4)
        self.assertEqual(physical[0]["kind"], "history_checkpoint")
        self.assertEqual(physical[1:], entries[-3:])
        after = gc.summarize_history(physical)
        pruned = after.pop("history_pruned_entries")
        self.assertEqual(pruned, len(entries) - 3)
        self.assertEqual(after, before)
        # No temp litter from the atomic rewrite.
        self.assertEqual(
            [n for n in os.listdir(self.state)
             if n.endswith(".tmp")], [])

    def test_repeated_compaction_stays_exact(self):
        entries = rich_entries()
        self.write_history(entries)
        gc.compact_history(self.history, 4, now=NOW)
        more = [cycle_entry(6, fingerprint="cccc"),
                cycle_entry(7, status="failed"), stop_entry()]
        for entry in more:
            gc.append_history(self.history, entry)
        logical = entries + more
        before = gc.summarize_history(logical)
        gc.compact_history(self.history, 3, now=NOW)
        physical = self.physical()
        self.assertEqual(len(physical), 3)
        after = gc.summarize_history(physical)
        after.pop("history_pruned_entries")
        self.assertEqual(after, before)

    def test_within_bound_is_noop_and_corrupt_raises(self):
        entries = rich_entries()[:3]
        self.write_history(entries)
        raw = Path(self.history).read_bytes()
        self.assertEqual(gc.compact_history(self.history, 5), 3)
        self.assertEqual(Path(self.history).read_bytes(), raw)
        with open(self.history, "a", encoding="utf-8") as fh:
            fh.write("{not json\n")
        raw = Path(self.history).read_bytes()
        with self.assertRaises(ValueError):
            gc.compact_history(self.history, 2, now=NOW)
        self.assertEqual(Path(self.history).read_bytes(), raw)


class TestSupervisedRetention(RetentionTestBase):
    def supervise(self, **kwargs):
        kwargs.setdefault("sample_fn", fake_sample)
        kwargs.setdefault("sleep_fn", lambda s: None)
        kwargs.setdefault("now", NOW)
        kwargs.setdefault("policy", POLICY)
        kwargs.setdefault("interval", 10.0)
        return gc.run_supervised(self.state, **kwargs)

    def test_loop_bounded_and_summary_exact(self):
        result = self.supervise(max_cycles=8, history_max_entries=5)
        self.assertEqual(result["status"], "ok")
        physical = self.physical()
        self.assertLessEqual(len(physical), 5)
        self.assertEqual(physical[0]["kind"], "history_checkpoint")
        summary = gc.summarize_history(physical)
        self.assertEqual(summary["cycles"], 8)
        self.assertEqual(summary["cycles_ok"], 8)
        self.assertEqual(summary["entries"], 9)  # 8 cycles + stop
        self.assertEqual(summary["supervisor_stops"], 1)
        self.assertEqual(summary["last_stop_reason"], "completed")
        self.assertGreater(summary["history_pruned_entries"], 0)

    def test_default_unbounded_no_checkpoint(self):
        self.supervise(max_cycles=4)
        physical = self.physical()
        self.assertEqual(len(physical), 5)
        self.assertTrue(all(e["kind"] != "history_checkpoint"
                            for e in physical))
        self.assertNotIn("history_pruned_entries",
                         gc.summarize_history(physical))

    def test_oversized_stock_compacted_before_cycles(self):
        self.write_history(rich_entries())
        self.supervise(max_cycles=1, history_max_entries=4)
        physical = self.physical()
        self.assertLessEqual(len(physical), 4)
        summary = gc.summarize_history(physical)
        self.assertEqual(summary["cycles"], 7)  # 6 stock + 1 new
        self.assertEqual(summary["entries"], 10)

    def test_corrupt_stock_fails_closed_zero_cycles(self):
        os.makedirs(self.state)
        with open(self.history, "w", encoding="utf-8") as fh:
            fh.write("{not json\n")
        calls = []

        def sample(**kwargs):
            calls.append(1)
            return fake_sample(**kwargs)

        with self.assertRaises(ValueError):
            self.supervise(max_cycles=2, history_max_entries=5,
                           sample_fn=sample)
        self.assertEqual(calls, [])
        self.assertEqual(Path(self.history).read_text(),
                         "{not json\n")


class TestConfig(RetentionTestBase):
    def test_validate_bounds(self):
        self.assertIsNone(gc.validate_history_max_entries(None))
        self.assertEqual(gc.validate_history_max_entries(2), 2)
        for bad in (0, 1, -3, True, 2.5, "5",
                    gc.MAX_HISTORY_MAX_ENTRIES + 1):
            with self.assertRaises(ValueError):
                gc.validate_history_max_entries(bad)

    def test_cli_config_errors_exit_2(self):
        for argv in (
                ["--state-dir", self.state, "--loop",
                 "--max-cycles", "1", "--history-max-entries", "1"],
                ["--state-dir", self.state, "--once",
                 "--history-max-entries", "5"],
                ["--state-dir", self.state, "--history-summary",
                 "--history-max-entries", "5"]):
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = gc.main(argv, sample_fn=fake_sample,
                               sleep_fn=lambda s: None)
            self.assertEqual(code, 2, argv)
            self.assertIn("history-max-entries", stderr.getvalue())
        self.assertFalse(os.path.exists(self.history))


if __name__ == "__main__":
    unittest.main()
