"""M93 slice 1 (#574): corrupt host-sample observations merge fail-loud.

Merging rewrites the whole observations file, so a semantically
corrupt source/target accepted here was persisted back to disk --
duplicate keys dropped subjects last-wins, NaN came back as invalid
JSON, a missing merge source silently merged nothing, and a fresh
stored entry with a string ts was displaced by a stale incoming one
(ts compared as 0). Refused merges leave the target byte-identical;
the CLI exits 2 with a strict-JSON error, never a traceback.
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


def load(name):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "bin" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sampler = load("guardian_host_sample")
VALID_SRC = {"observations": [
    {"kind": "resource", "id": "h1", "ts": 2000, "mem_pct": 50}]}
VALID_TGT = {"observations": [
    {"kind": "lane", "id": "a", "ts": 1000, "status": "idle"}]}


def strict_loads(text):
    def reject(token):
        raise ValueError(token)
    return json.loads(text, parse_constant=reject)


class MergeCorruptionCliTests(unittest.TestCase):
    def run_merge(self, src_text, tgt_text):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        src = os.path.join(tmp.name, "src.json")
        tgt = os.path.join(tmp.name, "tgt.json")
        if src_text is not None:
            Path(src).write_text(src_text, encoding="utf-8")
        if tgt_text is not None:
            Path(tgt).write_text(tgt_text, encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, str(ROOT / "bin" / "guardian_host_sample.py"),
             "merge", "--from", src, "--into", tgt],
            capture_output=True, text=True, timeout=30)
        after = Path(tgt).read_text(encoding="utf-8") \
            if os.path.exists(tgt) else None
        return proc, after

    def assert_refused(self, src_text, tgt_text):
        proc, after = self.run_merge(src_text, tgt_text)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertIn("error", strict_loads(proc.stdout))
        self.assertEqual(after, tgt_text)  # byte-identical

    def test_duplicate_keys_in_target_refused(self):
        self.assert_refused(
            json.dumps(VALID_SRC),
            '{"observations":[{"kind":"lane","id":"a","ts":1000}],'
            '"observations":[]}')

    def test_duplicate_keys_in_source_refused(self):
        self.assert_refused(
            '{"observations":[],"observations":'
            '[{"kind":"resource","id":"h1","ts":2000}]}',
            json.dumps(VALID_TGT))

    def test_nan_ts_in_target_refused(self):
        self.assert_refused(
            json.dumps(VALID_SRC),
            '{"observations":[{"kind":"lane","id":"a","ts":NaN}]}')

    def test_nan_metric_in_source_refused(self):
        self.assert_refused(
            '{"observations":[{"kind":"resource","id":"h1","ts":2000,'
            '"mem_pct":NaN}]}',
            json.dumps(VALID_TGT))

    def test_infinity_in_source_refused(self):
        self.assert_refused(
            '{"observations":[{"kind":"resource","id":"h1",'
            '"ts":Infinity}]}',
            json.dumps(VALID_TGT))

    def test_missing_source_refused(self):
        self.assert_refused(None, json.dumps(VALID_TGT))

    def test_bool_ts_refused(self):
        tgt = {"observations": [
            {"kind": "lane", "id": "a", "ts": True, "status": "idle"}]}
        self.assert_refused(json.dumps(VALID_SRC), json.dumps(tgt))

    def test_unparsable_ts_refused(self):
        tgt = {"observations": [
            {"kind": "lane", "id": "a", "ts": "soon"}]}
        self.assert_refused(json.dumps(VALID_SRC), json.dumps(tgt))

    def test_list_kind_dict_id_refused(self):
        src = {"observations": [
            {"kind": ["lane"], "id": {"x": 1}, "ts": 2000}]}
        self.assert_refused(json.dumps(src), json.dumps(VALID_TGT))

    def test_numeric_id_refused(self):
        src = {"observations": [{"kind": "lane", "id": 42, "ts": 2000}]}
        self.assert_refused(json.dumps(src), json.dumps(VALID_TGT))

    def test_junk_entries_refused(self):
        src = {"observations": [None, 42, "junk"]}
        self.assert_refused(json.dumps(src), json.dumps(VALID_TGT))

    def test_string_metric_refused(self):
        src = {"observations": [
            {"kind": "resource", "id": "h1", "ts": 2000,
             "mem_pct": "99"}]}
        self.assert_refused(json.dumps(src), json.dumps(VALID_TGT))

    def test_negative_metric_refused(self):
        src = {"observations": [
            {"kind": "resource", "id": "h1", "ts": 2000,
             "mem_pct": -1}]}
        self.assert_refused(json.dumps(src), json.dumps(VALID_TGT))

    def test_observations_not_a_list_refused_no_traceback(self):
        self.assert_refused(json.dumps(VALID_SRC),
                            '{"observations":"lane:a"}')

    def test_malformed_json_refused_no_traceback(self):
        self.assert_refused(json.dumps(VALID_SRC), '{"observations":[')

    def test_valid_merge_preserved(self):
        proc, after = self.run_merge(json.dumps(VALID_SRC),
                                     json.dumps(VALID_TGT))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        keys = {(o["kind"], o["id"])
                for o in strict_loads(after)["observations"]}
        self.assertEqual(keys, {("lane", "a"), ("resource", "h1")})

    def test_missing_target_bootstraps(self):
        proc, after = self.run_merge(json.dumps(VALID_SRC), None)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(strict_loads(after)["observations"]), 1)

    def test_extra_top_level_target_keys_preserved(self):
        tgt = dict(VALID_TGT, generated_at=123, complete=True)
        proc, after = self.run_merge(json.dumps(VALID_SRC),
                                     json.dumps(tgt))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = strict_loads(after)
        self.assertEqual(payload["generated_at"], 123)
        self.assertEqual(payload["complete"], True)
        self.assertEqual(len(payload["observations"]), 2)

    def test_string_ts_fresh_not_displaced_by_stale(self):
        src = {"observations": [
            {"kind": "lane", "id": "a", "ts": 1000, "status": "idle"}]}
        tgt = {"observations": [
            {"kind": "lane", "id": "a", "ts": "9999999999",
             "status": "running"}]}
        proc, after = self.run_merge(json.dumps(src), json.dumps(tgt))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        entries = strict_loads(after)["observations"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["status"], "running")

    def test_iso_ts_fresh_not_displaced_by_stale(self):
        src = {"observations": [
            {"kind": "lane", "id": "a", "ts": 1000, "status": "idle"}]}
        tgt = {"observations": [
            {"kind": "lane", "id": "a",
             "ts": "2999-01-01T00:00:00Z", "status": "running"}]}
        proc, after = self.run_merge(json.dumps(src), json.dumps(tgt))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        entries = strict_loads(after)["observations"]
        self.assertEqual(entries[0]["status"], "running")


class MergeCorruptionLibraryTests(unittest.TestCase):
    def test_keyless_and_unknown_kind_entries_preserved(self):
        existing = {"observations": [
            {"note": "operator annotation"},
            {"kind": "future-kind", "id": "x", "ts": 1000}]}
        merged = sampler.merge_observations(
            existing, VALID_SRC["observations"])
        self.assertEqual(len(merged["observations"]), 3)
        self.assertIn({"note": "operator annotation"},
                      merged["observations"])

    def test_placeholder_entry_preserved(self):
        existing = {"observations": [
            {"kind": "lane", "id": "a", "placeholder": True}]}
        merged = sampler.merge_observations(
            existing, VALID_SRC["observations"])
        self.assertEqual(len(merged["observations"]), 2)

    def test_merge_into_file_corrupt_new_entry_raises_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "obs.json")
            Path(target).write_text(json.dumps(VALID_TGT),
                                    encoding="utf-8")
            with self.assertRaises(sampler.ObservationsError):
                sampler.merge_into_file(target, [
                    {"kind": "resource", "id": "h1", "ts": float("nan")}])
            self.assertEqual(Path(target).read_text(encoding="utf-8"),
                             json.dumps(VALID_TGT))

    def test_load_missing_require_exists_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "nope.json")
            self.assertEqual(sampler.load_observations_file(missing),
                             {"observations": []})
            with self.assertRaises(sampler.ObservationsError):
                sampler.load_observations_file(missing,
                                               require_exists=True)


if __name__ == "__main__":
    unittest.main()
