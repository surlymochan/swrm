"""Guardian stage-9 inventory coverage (M50 slice 1 #357, slice 2 #359)."""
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
observe = load("guardian_observe")
admission = load("guardian_admission")
NOW = 1_730_000_000.0


class InventoryCase(unittest.TestCase):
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

    def keys(self, result):
        return [entry["subject"] for entry in result["subjects"]]


class ParserTests(InventoryCase):
    def test_each_namespace_format(self):
        cases = [
            (inventory.parse_custom_backends,
             {"backends": [{"id": "echo"}]}, [("provider", "echo")]),
            (inventory.parse_lanes,
             {"lanes": [{"name": "lane-1"}]}, [("lane", "lane-1")]),
            (inventory.parse_fleet,
             {"hosts": [{"name": "host-a"}]},
             [("resource", "host-a"), ("reachability", "host-a")]),
            (inventory.parse_state,
             {"generated_at": 1, "generated_at_local": "x", "codex": {}},
             [("provider", "codex")]),
            (inventory.parse_observations,
             {"observations": [{"kind": "lane", "id": "lane-1"}]},
             [("lane", "lane-1")]),
            (inventory.parse_drains,
             {"drains": ["lane:lane-1"]}, [("lane", "lane-1")]),
        ]
        for parser, payload, expected in cases:
            found, skipped = parser(payload)
            self.assertEqual(found, expected, parser.__name__)
            self.assertEqual(skipped, 0, parser.__name__)

    def test_wrong_shape_is_format_error_not_empty(self):
        for parser in (inventory.parse_custom_backends, inventory.parse_lanes,
                       inventory.parse_fleet, inventory.parse_state,
                       inventory.parse_observations, inventory.parse_drains):
            found, _ = parser("not a registry")
            self.assertIsNone(found, parser.__name__)

    def test_invalid_ids_skipped_and_counted(self):
        found, skipped = inventory.parse_lanes({"lanes": [
            {"name": "ok-1"}, {"name": "has space"}, {"name": "has:colon"},
            {"name": ""}, {"name": 7}, {"other": "x"}, "junk",
            {"name": "x" * 129}]})
        self.assertEqual(found, [("lane", "ok-1")])
        self.assertEqual(skipped, 7)

    def test_declared_subjects_validate_kind_and_id(self):
        found, skipped = inventory.parse_declared(
            ["resource:local-host", "bogus:x", "lane:", "nocolon", 7])
        self.assertEqual(found, [("resource", "local-host")])
        self.assertEqual(skipped, 4)


class DiscoverTests(InventoryCase):
    def test_dedupe_provenance_and_stable_order(self):
        backends = self.dir / "backends"
        backends.mkdir()
        (backends / "codex.json").write_text(
            json.dumps({"id": "codex"}), encoding="utf-8")
        (backends / "pi.json").write_text(
            json.dumps({"id": "pi"}), encoding="utf-8")
        (backends / "notes.txt").write_text("ignored", encoding="utf-8")
        state = self.write("state.json",
                           {"generated_at": 1, "codex": {}, "claude": {}})
        lanes = self.write("lanes.json", {"lanes": [{"name": "lane-1"}]})
        result = inventory.discover([
            {"type": "state", "path": state},
            {"type": "lanes", "path": lanes},
            {"type": "backends-dir", "path": str(backends)},
        ], now=NOW)
        self.assertTrue(result["complete"])
        self.assertEqual(self.keys(result), [
            "lane:lane-1", "provider:claude", "provider:codex",
            "provider:pi"])
        codex = [e for e in result["subjects"]
                 if e["subject"] == "provider:codex"][0]
        self.assertEqual(codex["namespaces"], ["backends-dir", "state"])
        self.assertEqual(result["counts"], {"lane": 1, "provider": 3})
        # Discovery is not health.
        self.assertTrue(all(e["health"] == "unknown"
                            for e in result["subjects"]))
        self.assertEqual(inventory.subject_keys(result), self.keys(result))

    def test_corrupt_and_missing_sources_isolated(self):
        good = self.write("lanes.json", {"lanes": [{"name": "lane-1"}]})
        bad = self.write("fleet.json", "{not json")
        result = inventory.discover([
            {"type": "fleet", "path": bad},
            {"type": "lanes", "path": good},
            {"type": "state", "path": str(self.dir / "absent.json")},
        ], now=NOW)
        self.assertFalse(result["complete"])
        self.assertEqual(self.keys(result), ["lane:lane-1"])
        statuses = {r["type"]: r["status"] for r in result["sources"]}
        self.assertEqual(statuses, {"fleet": "error", "lanes": "ok",
                                    "state": "missing"})
        # No file paths leak into the output.
        self.assertNotIn(str(self.dir), json.dumps(result))

    def test_corrupt_backend_definition_skipped_not_fatal(self):
        backends = self.dir / "backends"
        backends.mkdir()
        (backends / "a.json").write_text("{broken", encoding="utf-8")
        (backends / "b.json").write_text(
            json.dumps({"id": "pi"}), encoding="utf-8")
        result = inventory.discover(
            [{"type": "backends-dir", "path": str(backends)}], now=NOW)
        self.assertEqual(self.keys(result), ["provider:pi"])
        self.assertEqual(result["sources"][0]["skipped"], 1)

    def test_subject_cap_truncates_and_marks_incomplete(self):
        result = inventory.discover(
            [{"type": "declared",
              "subjects": ["lane:lane-%d" % i for i in range(5)]}],
            max_subjects=3, now=NOW)
        self.assertEqual(len(result["subjects"]), 3)
        self.assertTrue(result["subjects_truncated"])
        self.assertFalse(result["complete"])

    def test_source_cap_and_unknown_type(self):
        sources = [{"type": "declared", "subjects": ["lane:lane-1"]}] * 40
        result = inventory.discover(sources, now=NOW)
        self.assertTrue(result["sources_truncated"])
        self.assertEqual(len(result["sources"]), inventory.MAX_SOURCES)
        result = inventory.discover([{"type": "nope", "path": "x"}], now=NOW)
        self.assertEqual(result["sources"][0]["status"], "error")
        self.assertFalse(result["complete"])

    def test_deadline_skips_remaining_sources(self):
        ticks = iter([0.0, 0.0, 100.0, 100.0])
        result = inventory.discover([
            {"type": "declared", "subjects": ["lane:lane-1"]},
            {"type": "declared", "subjects": ["lane:lane-2"]},
        ], deadline_s=1.0, now=NOW, clock=lambda: next(ticks))
        self.assertEqual(self.keys(result), ["lane:lane-1"])
        self.assertEqual(result["sources"][1]["status"], "skipped_deadline")
        self.assertFalse(result["complete"])

    def test_non_regular_file_refused(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("no mkfifo on this platform")
        fifo = self.dir / "lanes.json"
        os.mkfifo(str(fifo))
        result = inventory.discover(
            [{"type": "lanes", "path": str(fifo)}], now=NOW)
        self.assertEqual(result["sources"][0]["status"], "error")
        self.assertEqual(result["subjects"], [])


class CliTests(InventoryCase):
    def test_discover_cli_stdout_and_out_file(self):
        lanes = self.write("lanes.json", {"lanes": [{"name": "lane-1"}]})
        proc = subprocess.run(
            [sys.executable, str(ROOT / "bin" / "guardian_inventory.py"),
             "discover", "--lanes", lanes,
             "--subject", "resource:local-host", "--now", str(NOW)],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["schema"], "guardian-inventory/1")
        self.assertEqual([e["subject"] for e in payload["subjects"]],
                         ["lane:lane-1", "resource:local-host"])
        out = self.dir / "inventory.json"
        proc = subprocess.run(
            [sys.executable, str(ROOT / "bin" / "guardian_inventory.py"),
             "discover", "--lanes", lanes, "--out", str(out)],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(out.read_text(encoding="utf-8"))
                         ["subjects"][0]["subject"], "lane:lane-1")


class MergeTests(InventoryCase):
    def test_placeholder_is_unknown_for_every_kind(self):
        placeholders = [inventory.placeholder_observation(kind, "x-1")
                        for kind in inventory.KINDS]
        for placeholder in placeholders:
            self.assertNotIn("ts", placeholder)
            self.assertTrue(placeholder["placeholder"])
        snapshot = observe.evaluate(placeholders, now=NOW)
        self.assertEqual(len(snapshot["subjects"]), 4)
        self.assertEqual(snapshot["counts"], {"unknown": 4})
        # No timestamp -> never stale, however old the snapshot is.
        later = observe.evaluate(placeholders, now=NOW + 10_000_000)
        self.assertEqual(later["counts"], {"unknown": 4})

    def test_merge_adds_only_unobserved_and_preserves_existing(self):
        real = {"kind": "provider", "id": "codex", "ts": NOW,
                "quota_remaining": 5, "quota_supported": True}
        keyless = {"note": "kept verbatim"}
        payload, report = inventory.merge_placeholders(
            ["provider:codex", "provider:echo", "lane:lane-1",
             "provider:echo", "bogus:x"],
            {"observations": [real, keyless], "other": 1})
        self.assertEqual(payload["other"], 1)
        self.assertEqual(payload["observations"][:2], [real, keyless])
        self.assertEqual(report["discovered"], 3)
        self.assertEqual(report["invalid_subjects"], 1)
        self.assertEqual(report["existing_subjects"], 1)
        self.assertEqual(report["already_observed"], 1)
        self.assertEqual(report["added_subjects"],
                         ["lane:lane-1", "provider:echo"])
        self.assertEqual(report["total_observations"], 4)
        self.assertFalse(report["truncated"])

    def test_merge_is_idempotent_in_memory_and_on_disk(self):
        target = self.write("obs.json", {"observations": [
            {"kind": "lane", "id": "lane-1", "ts": NOW,
             "status": "running"}]})
        subjects = ["lane:lane-1", "provider:echo"]
        first = inventory.merge_into_file(subjects, target)
        self.assertEqual(first["placeholders_added"], 1)
        self.assertTrue(first["written"])
        bytes_after_first = Path(target).read_bytes()
        second = inventory.merge_into_file(subjects, target)
        self.assertEqual(second["placeholders_added"], 0)
        self.assertEqual(second["already_observed"], 2)
        self.assertFalse(second["written"])
        self.assertEqual(Path(target).read_bytes(), bytes_after_first)

    def test_merge_creates_missing_target(self):
        target = str(self.dir / "new-obs.json")
        report = inventory.merge_into_file(["lane:lane-1"], target)
        self.assertTrue(report["written"])
        payload = json.loads(Path(target).read_text(encoding="utf-8"))
        self.assertEqual(payload["observations"],
                         [inventory.placeholder_observation("lane", "lane-1")])

    def test_corrupt_or_wrong_shape_target_refused_untouched(self):
        for name, content in (("bad.json", "{not json"),
                              ("shape.json", json.dumps({"nope": []})),
                              ("scalar.json", "42")):
            target = self.write(name, content)
            before = Path(target).read_bytes()
            report = inventory.merge_into_file(["lane:lane-1"], target)
            self.assertEqual(report["status"], "error", name)
            self.assertFalse(report["written"], name)
            self.assertEqual(Path(target).read_bytes(), before, name)
            self.assertNotIn(str(self.dir), json.dumps(report), name)

    def test_oversized_and_non_regular_target_refused(self):
        target = self.write("big.json", {"observations": []})
        original = inventory.MAX_FILE_BYTES
        inventory.MAX_FILE_BYTES = 4
        try:
            report = inventory.merge_into_file(["lane:lane-1"], target)
        finally:
            inventory.MAX_FILE_BYTES = original
        self.assertEqual(report["status"], "error")
        self.assertEqual(report["error"], "file exceeds size cap")
        if hasattr(os, "mkfifo"):
            fifo = self.dir / "fifo.json"
            os.mkfifo(str(fifo))
            report = inventory.merge_into_file(["lane:lane-1"], str(fifo))
            self.assertEqual(report["status"], "error")
            self.assertEqual(report["error"], "not a regular file")

    def test_placeholder_cap_truncates_and_marks_incomplete(self):
        existing = {"observations": [
            {"kind": "lane", "id": "lane-%d" % i, "ts": NOW}
            for i in range(inventory.MAX_MERGED_OBSERVATIONS - 1)]}
        payload, report = inventory.merge_placeholders(
            ["provider:a", "provider:b"], existing)
        self.assertEqual(report["placeholders_added"], 1)
        self.assertTrue(report["truncated"])
        self.assertEqual(len(payload["observations"]),
                         inventory.MAX_MERGED_OBSERVATIONS)

    def test_incomplete_discovery_carried_into_report(self):
        target = str(self.dir / "obs.json")
        report = inventory.merge_into_file(
            ["lane:lane-1"], target, complete=False)
        self.assertEqual(report["status"], "incomplete")
        self.assertFalse(report["complete"])
        self.assertEqual(report["placeholders_added"], 1)


class MergeEndToEndTests(InventoryCase):
    def run_cli(self, *argv):
        return subprocess.run(
            [sys.executable, str(ROOT / "bin" / "guardian_inventory.py")]
            + list(argv), capture_output=True, text=True, timeout=60)

    def test_discover_merge_observe_admission_chain(self):
        lanes = self.write("lanes.json", {"lanes": [{"name": "lane-1"}]})
        target = self.write("obs.json", {"observations": [
            {"kind": "provider", "id": "codex", "ts": NOW,
             "quota_remaining": 5, "quota_supported": True}]})
        # Discover alone writes nothing.
        proc = self.run_cli("discover", "--lanes", lanes,
                            "--subject", "provider:codex")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(json.loads(
            Path(target).read_text(encoding="utf-8"))["observations"]), 1)
        # Explicit merge adds the lane placeholder only.
        proc = self.run_cli("merge", "--lanes", lanes,
                            "--subject", "provider:codex",
                            "--into", target)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["discovered"], 2)
        self.assertEqual(report["already_observed"], 1)
        self.assertEqual(report["added_subjects"], ["lane:lane-1"])
        self.assertNotIn(str(self.dir), proc.stdout)
        # Re-run is idempotent through the CLI too.
        proc = self.run_cli("merge", "--lanes", lanes,
                            "--subject", "provider:codex",
                            "--into", target)
        self.assertEqual(json.loads(proc.stdout)["placeholders_added"], 0)
        # Observe: placeholder explicit unknown, real observation kept.
        observations = json.loads(
            Path(target).read_text(encoding="utf-8"))["observations"]
        snapshot = observe.evaluate(observations, now=NOW)
        states = {"%s:%s" % (s["kind"], s["id"]): s["state"]
                  for s in snapshot["subjects"]}
        self.assertEqual(states, {"lane:lane-1": "unknown",
                                  "provider:codex": "ok"})
        # Admission: unknown pauses under existing semantics
        # (bad_threshold consecutive snapshots, default policy).
        state = None
        for offset in (0, 60):
            snap = observe.evaluate(observations, now=NOW + offset)
            decision, state = admission.decide(
                snap, "lane:lane-1", state=state, now=NOW + offset)
        self.assertEqual(decision["decision"], "pause_new")
        self.assertEqual(decision["snapshot_state"], "unknown")

    def test_merge_from_inventory_file_and_corrupt_target_exit(self):
        lanes = self.write("lanes.json", {"lanes": [{"name": "lane-1"}]})
        inv = self.dir / "inventory.json"
        proc = self.run_cli("discover", "--lanes", lanes,
                            "--out", str(inv))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        target = str(self.dir / "obs.json")
        proc = self.run_cli("merge", "--inventory", str(inv),
                            "--into", target)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["added_subjects"],
                         ["lane:lane-1"])
        bad = self.write("bad.json", "{broken")
        proc = self.run_cli("merge", "--inventory", str(inv),
                            "--into", bad)
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(Path(bad).read_text(encoding="utf-8"), "{broken")


if __name__ == "__main__":
    unittest.main()
