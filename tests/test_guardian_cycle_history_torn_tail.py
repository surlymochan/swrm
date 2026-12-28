"""M80 tests: history ledger torn-tail recovery (#507/#508).

A crash can tear the final append (partial line, no newline).
That artifact must self-recover on read / append / compact /
supervised restart, while newline-terminated corruption --
mid-ledger or last line -- keeps failing closed.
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


def fake_sample(**kwargs):
    return {"kind": "resource", "id": "local-host",
            "ts": kwargs.get("now"), "mem_pct": 40.0,
            "disk_pct": 50.0, "sources": {"mem_pct": "fixture"},
            "unavailable": {}}


def cycle_entry(index, status="ok"):
    return {"schema": gc.SCHEMA_HISTORY, "kind": "cycle",
            "cycle_index": index, "started_at": NOW + index * 60,
            "finished_at": NOW + index * 60 + 1.5, "status": status,
            "duration_s": 1.25, "failed_stage": None, "error": None,
            "decision_counts": {"allow": 1},
            "consecutive_failures": 0, "next_wait_s": 60.0}


class TornTailBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "state")
        os.makedirs(self.state)
        self.history = os.path.join(self.state, "history.jsonl")

    def write_raw(self, raw):
        Path(self.history).write_bytes(raw)

    def write_entries(self, entries, torn=b""):
        raw = b"".join(
            (json.dumps(e, sort_keys=True) + "\n").encode()
            for e in entries) + torn
        self.write_raw(raw)
        return raw

    def supervise(self, **kwargs):
        kwargs.setdefault("sample_fn", fake_sample)
        kwargs.setdefault("sleep_fn", lambda s: None)
        kwargs.setdefault("now", NOW)
        kwargs.setdefault("policy", POLICY)
        kwargs.setdefault("interval", 10.0)
        return gc.run_supervised(self.state, **kwargs)


class TestRead(TornTailBase):
    def test_torn_tail_dropped_prefix_returned(self):
        entries = [cycle_entry(i) for i in range(3)]
        self.write_entries(entries, torn=b'{"at": 1, "kind": "cyc')
        self.assertEqual(gc.read_history(self.history), entries)
        scanned, torn = gc._scan_history(self.history)
        self.assertEqual((scanned, torn), (entries, 1))

    def test_valid_unterminated_tail_accepted(self):
        entries = [cycle_entry(i) for i in range(2)]
        tail = cycle_entry(2)
        self.write_entries(
            entries,
            torn=json.dumps(tail, sort_keys=True).encode())
        self.assertEqual(gc.read_history(self.history),
                         entries + [tail])

    def test_non_object_unterminated_tail_dropped(self):
        entries = [cycle_entry(0)]
        self.write_entries(entries, torn=b"42")
        self.assertEqual(gc.read_history(self.history), entries)

    def test_torn_only_file_is_empty(self):
        self.write_raw(b'{"kind": "cyc')
        self.assertEqual(gc.read_history(self.history), [])

    def test_terminated_corrupt_last_line_raises(self):
        self.write_entries([cycle_entry(0)], torn=b"{not json\n")
        with self.assertRaises(ValueError):
            gc.read_history(self.history)

    def test_mid_ledger_corruption_raises(self):
        raw = (json.dumps(cycle_entry(0)) + "\nNOTJSON\n"
               + json.dumps(cycle_entry(1)) + "\n").encode()
        self.write_raw(raw)
        with self.assertRaises(ValueError):
            gc.read_history(self.history)

    def test_clean_and_missing_unchanged(self):
        self.assertEqual(gc.read_history(self.history), [])
        entries = [cycle_entry(i) for i in range(2)]
        self.write_entries(entries)
        self.assertEqual(gc._scan_history(self.history),
                         (entries, 0))


class TestAppendRepair(TornTailBase):
    def test_append_truncates_torn_tail(self):
        entries = [cycle_entry(i) for i in range(3)]
        self.write_entries(entries, torn=b'{"kind": "cyc')
        gc.append_history(self.history, cycle_entry(3))
        self.assertEqual(gc.read_history(self.history),
                         entries + [cycle_entry(3)])
        self.assertTrue(Path(self.history).read_bytes()
                        .endswith(b"\n"))

    def test_append_seals_valid_unterminated_tail(self):
        entries = [cycle_entry(0)]
        tail = cycle_entry(1)
        self.write_entries(
            entries, torn=json.dumps(tail, sort_keys=True).encode())
        gc.append_history(self.history, cycle_entry(2))
        self.assertEqual(gc.read_history(self.history),
                         entries + [tail, cycle_entry(2)])

    def test_append_to_torn_only_file(self):
        self.write_raw(b'{"kind": "cyc')
        gc.append_history(self.history, cycle_entry(0))
        self.assertEqual(gc.read_history(self.history),
                         [cycle_entry(0)])

    def test_append_clean_ledger_byte_shape(self):
        gc.append_history(self.history, cycle_entry(0))
        gc.append_history(self.history, cycle_entry(1))
        expected = b"".join(
            (json.dumps(cycle_entry(i), sort_keys=True) + "\n")
            .encode() for i in range(2))
        self.assertEqual(Path(self.history).read_bytes(), expected)

    def test_large_torn_tail_beyond_chunk(self):
        entries = [cycle_entry(0)]
        self.write_entries(entries, torn=b'{"pad": "' + b"x" * 200000)
        gc.append_history(self.history, cycle_entry(1))
        self.assertEqual(gc.read_history(self.history),
                         entries + [cycle_entry(1)])


class TestCompactAndSummary(TornTailBase):
    def test_compact_drops_torn_and_records_it(self):
        entries = [cycle_entry(i) for i in range(6)]
        self.write_entries(entries, torn=b'{"kind": "cyc')
        before = gc.summarize_history(entries)
        self.assertEqual(
            gc.compact_history(self.history, 3, now=NOW), 3)
        physical = gc.read_history(self.history)
        self.assertEqual(physical[0]["kind"], "history_checkpoint")
        self.assertEqual(physical[0]["torn_tail_dropped"], 1)
        after = gc.summarize_history(physical)
        self.assertEqual(after.pop("torn_tail_dropped"), 1)
        after.pop("history_pruned_entries")
        self.assertEqual(after, before)

    def test_compact_clean_checkpoint_shape_unchanged(self):
        self.write_entries([cycle_entry(i) for i in range(6)])
        gc.compact_history(self.history, 3, now=NOW)
        physical = gc.read_history(self.history)
        self.assertNotIn("torn_tail_dropped", physical[0])
        self.assertNotIn("torn_tail_dropped",
                         gc.summarize_history(physical))

    def test_repeated_compaction_torn_count_cumulative(self):
        self.write_entries([cycle_entry(i) for i in range(6)],
                           torn=b'{"kind": "cyc')
        gc.compact_history(self.history, 3, now=NOW)
        with open(self.history, "ab") as fh:
            fh.write(b'{"kind": "cyc')
        for i in range(6, 10):
            gc.append_history(self.history, cycle_entry(i))
        # append repaired the second tear, so no new drop is
        # recorded; the first stays cumulative through compaction
        gc.compact_history(self.history, 3, now=NOW)
        physical = gc.read_history(self.history)
        self.assertEqual(physical[0]["torn_tail_dropped"], 1)
        self.assertEqual(
            gc.summarize_history(physical)["torn_tail_dropped"], 1)

    def test_history_summary_cli_surfaces_torn(self):
        entries = [cycle_entry(i) for i in range(2)]
        self.write_entries(entries, torn=b'{"kind": "cyc')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = gc.main(["--state-dir", self.state,
                          "--history-summary"])
        self.assertEqual(rc, 0)
        summary = json.loads(out.getvalue())
        self.assertEqual(summary["cycles"], 2)
        self.assertEqual(summary["torn_tail_dropped"], 1)

    def test_history_summary_cli_clean_shape(self):
        self.write_entries([cycle_entry(0)])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = gc.main(["--state-dir", self.state,
                          "--history-summary"])
        self.assertEqual(rc, 0)
        self.assertNotIn("torn_tail_dropped",
                         json.loads(out.getvalue()))


class TestSupervised(TornTailBase):
    def test_retention_restart_on_torn_stock(self):
        self.write_entries([cycle_entry(i) for i in range(3)],
                           torn=b'{"kind": "cyc')
        result = self.supervise(max_cycles=2,
                                history_max_entries=5)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["cycles_run"], 2)
        entries = gc.read_history(self.history)
        summary = gc.summarize_history(entries)
        self.assertEqual(summary["cycles"], 5)  # 3 stock + 2 new

    def test_default_restart_on_torn_stock_self_repairs(self):
        self.write_entries([cycle_entry(0)], torn=b'{"kind": "cyc')
        result = self.supervise(max_cycles=1)
        self.assertEqual(result["status"], "ok")
        entries = gc.read_history(self.history)
        self.assertEqual([e["kind"] for e in entries],
                         ["cycle", "cycle", "supervisor_stop"])

    def test_terminated_corrupt_stock_still_fail_closed(self):
        self.write_raw(b"{not json\n")
        calls = []

        def sample(**kwargs):
            calls.append(1)
            return fake_sample(**kwargs)

        with self.assertRaises(ValueError):
            self.supervise(max_cycles=2, history_max_entries=5,
                           sample_fn=sample)
        self.assertEqual(calls, [])
        self.assertEqual(Path(self.history).read_bytes(),
                         b"{not json\n")


if __name__ == "__main__":
    unittest.main()
