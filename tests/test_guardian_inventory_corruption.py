"""M92 (#569): inventory semantic corruption fail-loud.

The persisted inventory's ``complete`` flag is the only guard letting
prune delete placeholders and diff trust removals. Corrupt values
must be refused (exit 2, target byte-identical), never
truthiness-trusted; only the exact placeholder shape is prunable.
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


inventory = load("guardian_inventory")
SCHEMA = inventory.SCHEMA
PH = {"kind": "lane", "id": "a", "placeholder": True,
      "source": "guardian-inventory"}


class CorruptionCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name

    def write(self, name, obj):
        path = os.path.join(self.dir, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(obj if isinstance(obj, str) else json.dumps(obj))
        return path

    def obs(self, entries=None):
        return self.write("obs.json",
                          {"observations": entries or [dict(PH)]})

    def inv(self, **kw):
        data = {"schema": SCHEMA, "complete": True, "subjects": []}
        data.update(kw)
        return self.write("inv.json", data)

    def run_cli(self, *args):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "bin" / "guardian_inventory.py")]
            + list(args), capture_output=True, text=True)
        return proc.returncode, proc.stdout, proc.stderr

    def assert_prune_refused(self, inv_path):
        target = self.obs()
        before = open(target, "rb").read()
        rc, out, _ = self.run_cli("prune", "--inventory", inv_path,
                                  "--into", target)
        self.assertEqual(rc, 2, out)
        self.assertEqual(open(target, "rb").read(), before)

    # -- complete flag corruption -------------------------------------
    def test_complete_string_false_refused(self):
        self.assert_prune_refused(self.inv(complete="false"))

    def test_complete_int_refused(self):
        self.assert_prune_refused(self.inv(complete=1))

    def test_complete_missing_refused(self):
        path = self.write("inv.json", {"schema": SCHEMA, "subjects": []})
        self.assert_prune_refused(path)

    def test_diff_complete_string_not_trusted(self):
        prev = self.write("p.json", {"schema": SCHEMA, "complete": True,
                                     "subjects": [{"subject": "lane:a"}]})
        curr = self.write("c.json", {"schema": SCHEMA,
                                     "complete": "false", "subjects": []})
        rc, out, _ = self.run_cli("diff", "--prev", prev, "--curr", curr)
        self.assertEqual(rc, 2, out)
        # Pure path also never truthiness-trusts.
        diff = inventory.diff_inventories(
            {"complete": True, "subjects": [{"subject": "lane:a"}]},
            {"complete": "false", "subjects": []})
        self.assertFalse(diff["removals_trusted"])
        self.assertFalse(diff["current_complete"])

    # -- subjects corruption ------------------------------------------
    def test_subjects_dict_refused(self):
        self.assert_prune_refused(self.inv(subjects={"lane:a": 1}))

    def test_subjects_string_refused(self):
        self.assert_prune_refused(self.inv(subjects="lane:a"))

    def test_subject_kind_id_mismatch_refused(self):
        self.assert_prune_refused(self.inv(subjects=[
            {"subject": "lane:a", "kind": "provider", "id": "zzz"}]))

    def test_subject_health_not_unknown_refused(self):
        self.assert_prune_refused(self.inv(subjects=[
            {"subject": "lane:a", "kind": "lane", "id": "a",
             "health": "healthy"}]))

    def test_duplicate_subject_refused(self):
        self.assert_prune_refused(self.inv(subjects=[
            {"subject": "lane:a"}, {"subject": "lane:a"}]))

    def test_invalid_subject_key_refused(self):
        self.assert_prune_refused(self.inv(subjects=[
            {"subject": "bogus:a"}]))

    # -- completeness self-contradiction -------------------------------
    def test_complete_but_source_error_refused(self):
        self.assert_prune_refused(self.inv(sources=[
            {"label": "lanes", "type": "lanes", "status": "error",
             "entries": 0, "skipped": 0}]))

    def test_complete_but_truncated_refused(self):
        self.assert_prune_refused(self.inv(subjects_truncated=True))
        self.assert_prune_refused(self.inv(sources_truncated=True))

    # -- strict JSON ----------------------------------------------------
    def test_duplicate_keys_refused(self):
        path = self.write("inv.json",
                          '{"schema": "%s", "complete": false,'
                          ' "complete": true, "subjects": []}' % SCHEMA)
        self.assert_prune_refused(path)

    def test_nan_generated_at_refused(self):
        path = self.write("inv.json",
                          '{"schema": "%s", "complete": true,'
                          ' "generated_at": NaN, "subjects": []}' % SCHEMA)
        self.assert_prune_refused(path)

    def test_now_nonfinite_rejected(self):
        for value in ("nan", "inf", "-inf"):
            rc, out, _ = self.run_cli("discover", "--subject", "lane:a",
                                      "--now", value)
            self.assertEqual(rc, 2, (value, out))
            self.assertNotIn("NaN", out)
            self.assertNotIn("Infinity", out)

    def test_deadline_nonfinite_rejected(self):
        rc, _, _ = self.run_cli("discover", "--subject", "lane:a",
                                "--deadline", "nan")
        self.assertEqual(rc, 2)

    # -- placeholder exactness / identity -------------------------------
    def test_placeholder_with_evidence_never_pruned(self):
        entry = dict(PH, timestamp=1_700_000_000, status="ok",
                     quota_remaining=5)
        target = self.obs([entry])
        rc, out, _ = self.run_cli("prune", "--inventory", self.inv(),
                                  "--into", target)
        self.assertEqual(rc, 0, out)
        kept = json.load(open(target))["observations"]
        self.assertEqual(kept, [entry])
        self.assertIn("lane:a", json.loads(out)["orphaned_real_subjects"])

    def test_padded_id_skipped_not_rewritten(self):
        lanes = self.write("lanes.json",
                           {"lanes": [{"name": " a "}, {"name": "b"}]})
        rc, out, _ = self.run_cli("discover", "--lanes", lanes)
        self.assertEqual(rc, 0, out)
        subjects = [s["subject"] for s in json.loads(out)["subjects"]]
        self.assertEqual(subjects, ["lane:b"])

    def test_pure_prune_complete_must_be_true(self):
        payload, report = inventory.prune_placeholders(
            [], {"observations": [dict(PH)]}, complete="false")
        self.assertEqual(report["placeholders_pruned"], 0)
        self.assertEqual(len(payload["observations"]), 1)

    # -- controls: valid shapes preserved -------------------------------
    def test_valid_complete_prune_and_incomplete_refusal(self):
        target = self.obs()
        rc, out, _ = self.run_cli(
            "prune", "--inventory", self.inv(complete=False),
            "--into", target)
        self.assertEqual(rc, 2, out)  # refused, nothing deleted
        self.assertEqual(len(json.load(open(target))["observations"]), 1)
        rc, out, _ = self.run_cli("prune", "--inventory", self.inv(),
                                  "--into", target)
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.load(open(target))["observations"], [])

    def test_discover_output_round_trips(self):
        lanes = self.write("lanes.json", {"lanes": [{"name": "a"}]})
        inv_path = os.path.join(self.dir, "inv.json")
        rc, out, _ = self.run_cli("discover", "--lanes", lanes,
                                  "--out", inv_path)
        self.assertEqual(rc, 0, out)
        target = self.obs([])
        rc, out, _ = self.run_cli("merge", "--inventory", inv_path,
                                  "--into", target)
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.load(open(target))["observations"], [PH])
        # Idempotent re-merge is byte-identical.
        before = open(target, "rb").read()
        rc, _, _ = self.run_cli("merge", "--inventory", inv_path,
                                "--into", target)
        self.assertEqual(rc, 0)
        self.assertEqual(open(target, "rb").read(), before)


if __name__ == "__main__":
    unittest.main()
