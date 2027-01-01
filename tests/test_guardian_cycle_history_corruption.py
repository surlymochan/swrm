"""M94 tests: semantically corrupt history ledger fail-loud (#579).

Duplicate keys / NaN / wrong-typed fields / unknown kind / corrupt
checkpoint must refuse summary (exit 2) and compaction before any
rewrite, ledger byte-identical; valid ledgers, torn tail and exact
compaction are preserved.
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


def cycle(index=0, status="ok", **over):
    entry = {"schema": gc.SCHEMA_HISTORY, "kind": "cycle",
             "cycle_index": index, "started_at": NOW + index,
             "finished_at": NOW + index + 1, "status": status,
             "duration_s": 1.0,
             "failed_stage": None if status == "ok" else "sample",
             "error": None if status == "ok" else "boom",
             "decision_counts": {"allow": 1, "pause_new": 0},
             "consecutive_failures": 0 if status == "ok" else 1,
             "next_wait_s": None}
    entry.update(over)
    return entry


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "state")
        os.makedirs(self.state)
        self.history = os.path.join(self.state, "history.jsonl")

    def write_raw(self, raw):
        Path(self.history).write_bytes(raw)
        return raw

    def write_entries(self, entries):
        return self.write_raw(b"".join(
            (json.dumps(e, sort_keys=True) + "\n").encode()
            for e in entries))

    def summary_cli(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = gc.main(["--state-dir", self.state,
                            "--history-summary"])
        return code, out.getvalue(), err.getvalue()

    def assert_refused(self, raw):
        self.write_raw(raw)
        code, out, err = self.summary_cli()
        self.assertEqual(code, 2, (out, err))
        self.assertEqual(out, "")
        self.assertIn("line", err)
        self.assertEqual(Path(self.history).read_bytes(), raw)
        with self.assertRaises(ValueError):
            gc.compact_history(self.history, 2, now=NOW)
        self.assertEqual(Path(self.history).read_bytes(), raw)


class TestCorruptRefused(Base):
    def test_duplicate_keys(self):
        self.assert_refused(
            b'{"schema":"guardian-history/1","kind":"cycle",'
            b'"cycle_index":0,"started_at":1,"status":"failed",'
            b'"status":"ok","duration_s":1,'
            b'"consecutive_failures":0}\n')

    def test_nan_and_infinity(self):
        for token in (b"NaN", b"Infinity", b"-Infinity"):
            raw = (b'{"schema":"guardian-history/1","kind":"cycle",'
                   b'"cycle_index":0,"started_at":' + token +
                   b',"status":"ok","duration_s":1,'
                   b'"consecutive_failures":0}\n')
            self.assert_refused(raw)

    def test_wrong_typed_and_negative_fields(self):
        for over in ({"duration_s": "1"}, {"started_at": "soon"},
                     {"started_at": True}, {"duration_s": -1},
                     {"consecutive_failures": "2"},
                     {"consecutive_failures": -1},
                     {"failed_stage": ["x"], "status": "failed",
                      "error": "e", "consecutive_failures": 1},
                     {"status": "degraded"},
                     {"status": "ok", "consecutive_failures": 2},
                     {"decision_counts": {"allow": "1"}},
                     {"decision_counts": {"bogus": 1}},
                     {"fingerprint_counts": {"new": -1}},
                     {"fingerprint_counts": {"bogus": 1}},
                     {"recovery_audit_counts": {"findings": 2},
                      "recovery_audit_findings_fingerprint": "aa"},
                     {"recovery_audit_counts": {"rows": 1}}):
            entry = cycle()
            entry.update(over)
            self.assert_refused(
                (json.dumps(entry, sort_keys=True) + "\n").encode())

    def test_unknown_schema_and_kind(self):
        for entry in ({"schema": "other/9", "kind": "cycle"},
                      {"schema": gc.SCHEMA_HISTORY, "kind": "mystery",
                       "payload": "keepme"}):
            self.assert_refused(
                (json.dumps(entry, sort_keys=True) + "\n").encode())

    def test_corrupt_checkpoint(self):
        good = [cycle(i) for i in range(6)]
        self.write_entries(good)
        gc.compact_history(self.history, 3, now=NOW)
        checkpoint = gc.read_history(self.history)[0]
        for mutate in (
                lambda c: c.update(pruned_entries="999"),
                lambda c: c["summary"].update(cycles=999),
                lambda c: c["summary"].update(entries="999"),
                lambda c: c.update(
                    distinct_findings_fingerprints="abc"),
                lambda c: c["summary"].update(bogus=1),
                lambda c: c["summary"].update(
                    failures_by_stage={"sample": 5})):
            import copy
            bad = copy.deepcopy(checkpoint)
            mutate(bad)
            raw = (json.dumps(bad, sort_keys=True) + "\n").encode() \
                + (json.dumps(cycle(9), sort_keys=True)
                   + "\n").encode()
            self.assert_refused(raw)

    def test_corrupt_stop(self):
        entry = {"schema": gc.SCHEMA_HISTORY,
                 "kind": "supervisor_stop", "reason": "completed",
                 "cycles_run": 3, "cycles_ok": 3, "cycles_failed": 1,
                 "at": NOW}
        self.assert_refused(
            (json.dumps(entry, sort_keys=True) + "\n").encode())


class TestValidPreserved(Base):
    def test_valid_summary_and_exact_compaction(self):
        entries = [cycle(0), cycle(1, "failed"), cycle(2),
                   {"schema": gc.SCHEMA_HISTORY,
                    "kind": "supervisor_stop", "reason": "completed",
                    "cycles_run": 3, "cycles_ok": 2,
                    "cycles_failed": 1, "consecutive_failures": 0,
                    "max_consecutive_failures": 1, "at": NOW + 3}]
        self.write_entries(entries)
        code, out, _ = self.summary_cli()
        self.assertEqual(code, 0)
        before = json.loads(out)
        self.assertEqual((before["cycles"], before["cycles_failed"]),
                         (3, 1))
        gc.compact_history(self.history, 2, now=NOW)
        code, out, _ = self.summary_cli()
        self.assertEqual(code, 0)
        after = json.loads(out)
        self.assertEqual(after.pop("history_pruned_entries"), 3)
        self.assertEqual(after, before)
        # Repeated compaction of a generated checkpoint stays valid.
        gc.append_history(self.history, cycle(3))
        gc.append_history(self.history, cycle(4))
        gc.compact_history(self.history, 2, now=NOW)
        code, out, _ = self.summary_cli()
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["cycles"], 5)

    def test_torn_tail_still_recovers(self):
        entries = [cycle(0), cycle(1)]
        raw = b"".join((json.dumps(e, sort_keys=True)
                        + "\n").encode() for e in entries) \
            + b'{"kind": "cyc'
        self.write_raw(raw)
        code, out, _ = self.summary_cli()
        self.assertEqual(code, 0)
        summary = json.loads(out)
        self.assertEqual(summary["cycles"], 2)
        self.assertEqual(summary["torn_tail_dropped"], 1)

    def test_extra_entry_fields_allowed(self):
        entry = cycle(0, future_field={"x": 1})
        self.write_entries([entry])
        code, out, _ = self.summary_cli()
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["cycles_ok"], 1)


if __name__ == "__main__":
    unittest.main()
