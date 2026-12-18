"""Guardian stage-9 inventory discovery coverage (M50 slice 1, #357)."""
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


if __name__ == "__main__":
    unittest.main()
