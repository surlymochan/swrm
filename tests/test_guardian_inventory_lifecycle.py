"""Guardian stage-10 inventory lifecycle coverage (M51 slice 1 #362)."""
import importlib.util
import json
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
NOW = 1_730_000_000.0


def inv(subjects, complete=True):
    return {"schema": inventory.SCHEMA, "complete": complete,
            "subjects": [{"subject": key, "sources": src}
                         for key, src in subjects]}


def placeholder(kind, subject_id):
    return inventory.placeholder_observation(kind, subject_id)


class LifecycleCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def write(self, name, payload):
        path = self.dir / name
        if isinstance(payload, str):
            path.write_text(payload, encoding="utf-8")
        else:
            path.write_text(json.dumps(payload), encoding="utf-8")
        return str(path)

    def cli(self, *argv):
        return subprocess.run(
            [sys.executable, str(ROOT / "bin" / "guardian_inventory.py")]
            + list(argv), capture_output=True, text=True)


class DiffTests(LifecycleCase):
    def test_added_removed_kept_and_source_changes(self):
        prev = inv([("provider:a", ["backends-dir"]),
                    ("provider:b", ["state"]),
                    ("lane:x", ["lanes"])])
        curr = inv([("provider:a", ["backends-dir", "state"]),
                    ("provider:c", ["custom-backends"]),
                    ("lane:x", ["lanes"])])
        diff = inventory.diff_inventories(prev, curr)
        self.assertEqual([e["subject"] for e in diff["added"]],
                         ["provider:c"])
        self.assertEqual(diff["added"][0]["sources"], ["custom-backends"])
        self.assertEqual([e["subject"] for e in diff["removed"]],
                         ["provider:b"])
        self.assertEqual(diff["removed"][0]["sources"], ["state"])
        self.assertEqual(diff["kept"], ["lane:x", "provider:a"])
        self.assertEqual(diff["source_changes"], [{
            "subject": "provider:a",
            "previous_sources": ["backends-dir"],
            "current_sources": ["backends-dir", "state"]}])
        self.assertTrue(diff["removals_trusted"])
        self.assertEqual(diff["counts"], {"added": 1, "removed": 1,
                                           "kept": 2, "source_changes": 1})

    def test_incomplete_current_never_trusts_removals(self):
        prev = inv([("provider:a", ["state"]), ("provider:b", ["state"])])
        curr = inv([("provider:a", ["state"])], complete=False)
        diff = inventory.diff_inventories(prev, curr)
        self.assertFalse(diff["current_complete"])
        self.assertFalse(diff["removals_trusted"])
        self.assertEqual([e["subject"] for e in diff["removed"]],
                         ["provider:b"])

    def test_malformed_entries_ignored_not_invented(self):
        prev = {"complete": True, "subjects": [
            {"subject": "provider:a", "sources": ["state"]},
            {"subject": "bogus", "sources": []}, "junk", None]}
        curr = inv([("provider:a", ["state"])])
        diff = inventory.diff_inventories(prev, curr)
        self.assertEqual(diff["kept"], ["provider:a"])
        self.assertEqual(diff["removed"], [])

    def test_diff_cli_read_only_and_error_shape(self):
        prev = self.write("prev.json", inv([("provider:a", ["state"])]))
        curr = self.write("curr.json", inv([], complete=True))
        proc = self.cli("diff", "--prev", prev, "--curr", curr)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        diff = json.loads(proc.stdout)
        self.assertEqual([e["subject"] for e in diff["removed"]],
                         ["provider:a"])
        bad = self.write("bad.json", "{not json")
        proc = self.cli("diff", "--prev", bad, "--curr", curr)
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(json.loads(proc.stdout)["status"], "error")


class PrunePureTests(LifecycleCase):
    def payload(self):
        return {"observations": [
            placeholder("provider", "gone"),
            placeholder("provider", "here"),
            {"kind": "provider", "id": "gone", "ts": NOW,
             "status": "ok"},
            {"kind": "resource", "id": "host-a", "ts": NOW,
             "mem_pct": 50.0},
            {"kind": "lane", "id": "lane-1", "placeholder": True,
             "source": "someone-else"},
            "junk-entry",
        ], "extra": "preserved"}

    def test_prunes_only_absent_placeholders_keeps_real_verbatim(self):
        payload, report = inventory.prune_placeholders(
            ["provider:here", "resource:host-a"], self.payload())
        self.assertEqual(report["pruned_subjects"], ["provider:gone"])
        self.assertEqual(report["placeholders_kept"], 1)
        # Real observation for the vanished subject is evidence: kept
        # verbatim and reported orphaned, never deleted.
        self.assertEqual(report["orphaned_real_subjects"],
                         ["lane:lane-1", "provider:gone"])
        kept = payload["observations"]
        self.assertIn({"kind": "provider", "id": "gone", "ts": NOW,
                       "status": "ok"}, kept)
        self.assertIn({"kind": "resource", "id": "host-a", "ts": NOW,
                       "mem_pct": 50.0}, kept)
        # A placeholder-shaped entry from another source is not ours.
        self.assertIn({"kind": "lane", "id": "lane-1",
                       "placeholder": True, "source": "someone-else"}, kept)
        self.assertIn("junk-entry", kept)
        self.assertEqual(payload["extra"], "preserved")

    def test_incomplete_inventory_prunes_nothing(self):
        payload, report = inventory.prune_placeholders(
            [], self.payload(), complete=False)
        self.assertEqual(report["placeholders_pruned"], 0)
        self.assertIn("refused", report)
        self.assertEqual(len(payload["observations"]), 6)

    def test_list_payload_and_invalid_subjects(self):
        payload, report = inventory.prune_placeholders(
            ["provider:here", "nonsense", "provider:bad id"],
            [placeholder("provider", "gone"),
             placeholder("provider", "here")])
        self.assertEqual(report["invalid_subjects"], 2)
        self.assertEqual(report["pruned_subjects"], ["provider:gone"])
        self.assertEqual(payload["observations"],
                         [placeholder("provider", "here")])


class PruneFileTests(LifecycleCase):
    def seed(self):
        return self.write("obs.json", {"observations": [
            placeholder("provider", "gone"),
            placeholder("provider", "here"),
            {"kind": "resource", "id": "host-a", "ts": NOW,
             "mem_pct": 50.0}]})

    def test_prune_writes_ledger_and_is_idempotent(self):
        path = self.seed()
        ledger = str(self.dir / "tombstones.jsonl")
        report = inventory.prune_into_file(
            ["provider:here", "resource:host-a"], path,
            ledger_path=ledger, now=NOW)
        self.assertEqual(report["status"], "ok")
        self.assertTrue(report["written"])
        self.assertEqual(report["tombstones_appended"], 1)
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        self.assertEqual([e["id"] for e in data["observations"]],
                         ["here", "host-a"])
        rows = [json.loads(line) for line in
                Path(ledger).read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows, [{
            "schema": inventory.SCHEMA_TOMBSTONE,
            "subject": "provider:gone",
            "reason": "absent-from-complete-inventory",
            "pruned_at": NOW}])
        before = Path(path).read_bytes()
        again = inventory.prune_into_file(
            ["provider:here", "resource:host-a"], path,
            ledger_path=ledger, now=NOW)
        self.assertEqual(again["placeholders_pruned"], 0)
        self.assertFalse(again["written"])
        self.assertEqual(Path(path).read_bytes(), before)
        self.assertEqual(len(Path(ledger).read_text(
            encoding="utf-8").splitlines()), 1)

    def test_dry_run_and_refusal_leave_file_byte_identical(self):
        path = self.seed()
        before = Path(path).read_bytes()
        dry = inventory.prune_into_file(["provider:here"], path,
                                        dry_run=True)
        self.assertEqual(dry["pruned_subjects"], ["provider:gone"])
        self.assertFalse(dry["written"])
        refused = inventory.prune_into_file([], path, complete=False)
        self.assertEqual(refused["status"], "refused")
        self.assertFalse(refused["written"])
        self.assertEqual(Path(path).read_bytes(), before)

    def test_corrupt_or_missing_target_untouched(self):
        bad = self.write("bad.json", "{broken")
        report = inventory.prune_into_file([], bad)
        self.assertEqual(report["status"], "error")
        self.assertEqual(Path(bad).read_text(encoding="utf-8"), "{broken")
        missing = str(self.dir / "absent.json")
        report = inventory.prune_into_file([], missing)
        self.assertEqual(report["status"], "error")
        self.assertFalse(Path(missing).exists())

    def test_prune_cli_end_to_end_with_sources(self):
        backends = self.dir / "backends"
        backends.mkdir()
        (backends / "here.json").write_text(
            json.dumps({"id": "here"}), encoding="utf-8")
        path = self.seed()
        proc = self.cli("prune", "--backends-dir", str(backends),
                        "--subject", "resource:host-a",
                        "--into", path, "--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["pruned_subjects"],
                         ["provider:gone"])
        proc = self.cli("prune", "--backends-dir", str(backends),
                        "--subject", "resource:host-a", "--into", path)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertTrue(report["written"])
        # Incomplete sweep (missing source) refuses with exit 2.
        proc = self.cli("prune", "--lanes",
                        str(self.dir / "nope.json"), "--into", path)
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(json.loads(proc.stdout)["status"], "refused")


if __name__ == "__main__":
    unittest.main()
