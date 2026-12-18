"""Guardian stage-10 bounded periodic refresh coverage (M51 slice 2 #364)."""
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


def inv(keys, complete=True):
    return {"schema": inventory.SCHEMA, "complete": complete,
            "subjects": [{"subject": key, "sources": ["declared"]}
                         for key in keys]}


class RefreshCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.obs = str(self.dir / "obs.json")
        self.ledger = str(self.dir / "tombstones.jsonl")

    def seed_real(self):
        Path(self.obs).write_text(json.dumps({"observations": [
            {"kind": "resource", "id": "host-a", "ts": NOW,
             "mem_pct": 50.0}]}), encoding="utf-8")

    def subjects_in_file(self):
        data = json.loads(Path(self.obs).read_text(encoding="utf-8"))
        return sorted("%s:%s" % (e["kind"], e["id"])
                      for e in data["observations"])

    def run_cycles(self, inventories, **kwargs):
        kwargs.setdefault("interval", 0)
        kwargs.setdefault("max_cycles", len(inventories))
        kwargs.setdefault("sleep", lambda _s: None)
        return inventory.refresh_cycles(
            lambda index: inventories[min(index, len(inventories) - 1)],
            self.obs, **kwargs)

    def cli(self, *argv):
        return subprocess.run(
            [sys.executable, str(ROOT / "bin" / "guardian_inventory.py")]
            + list(argv), capture_output=True, text=True)


class RefreshCycleTests(RefreshCase):
    def test_two_cycles_subject_appears_then_disappears(self):
        self.seed_real()
        report = self.run_cycles(
            [inv(["provider:a", "provider:b", "resource:host-a"]),
             inv(["provider:a", "provider:c", "resource:host-a"])],
            ledger_path=self.ledger, now=NOW)
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["cycles_run"], 2)
        first, second = report["cycles"]
        self.assertEqual(first["added_subjects"],
                         ["provider:a", "provider:b"])
        self.assertEqual(first["placeholders_pruned"], 0)
        self.assertEqual(second["diff"]["added"], ["provider:c"])
        self.assertEqual(second["diff"]["removed"], ["provider:b"])
        self.assertTrue(second["diff"]["removals_trusted"])
        self.assertEqual(second["pruned_subjects"], ["provider:b"])
        self.assertEqual(second["tombstones_appended"], 1)
        self.assertEqual(report["changes_applied"], 4)
        # Real observation survives both cycles verbatim.
        self.assertEqual(self.subjects_in_file(),
                         ["provider:a", "provider:c", "resource:host-a"])
        data = json.loads(Path(self.obs).read_text(encoding="utf-8"))
        self.assertIn({"kind": "resource", "id": "host-a", "ts": NOW,
                       "mem_pct": 50.0}, data["observations"])
        rows = [json.loads(line) for line in
                Path(self.ledger).read_text(encoding="utf-8").splitlines()]
        self.assertEqual([row["subject"] for row in rows], ["provider:b"])

    def test_incomplete_cycle_merges_found_but_never_prunes(self):
        self.seed_real()
        report = self.run_cycles(
            [inv(["provider:a", "provider:b", "resource:host-a"]),
             inv(["provider:a", "resource:host-a"], complete=False),
             inv(["provider:a", "resource:host-a"])],
            ledger_path=self.ledger, now=NOW)
        self.assertEqual(report["status"], "incomplete")
        self.assertEqual(report["cycles_run"], 3)
        incomplete = report["cycles"][1]
        self.assertEqual(incomplete["prune_status"], "refused_incomplete")
        self.assertEqual(incomplete["placeholders_pruned"], 0)
        self.assertFalse(incomplete["diff"]["removals_trusted"])
        # Only the later complete cycle may prune provider:b.
        self.assertEqual(report["cycles"][2]["pruned_subjects"],
                         ["provider:b"])
        self.assertEqual(self.subjects_in_file(),
                         ["provider:a", "resource:host-a"])

    def test_real_observation_for_vanished_subject_kept_orphaned(self):
        Path(self.obs).write_text(json.dumps({"observations": [
            {"kind": "provider", "id": "gone", "ts": NOW,
             "status": "ok"}]}), encoding="utf-8")
        report = self.run_cycles([inv(["provider:a"])])
        cycle = report["cycles"][0]
        self.assertEqual(cycle["orphaned_real_subjects"], ["provider:gone"])
        self.assertEqual(cycle["placeholders_pruned"], 0)
        self.assertEqual(self.subjects_in_file(),
                         ["provider:a", "provider:gone"])

    def test_change_budget_stops_before_applying_cycle(self):
        self.seed_real()
        report = self.run_cycles(
            [inv(["provider:a", "provider:b", "resource:host-a"]),
             inv(["provider:a", "provider:c", "resource:host-a"])],
            max_changes=3, ledger_path=self.ledger, now=NOW)
        # Cycle 1 applies 2 changes; cycle 2 plans 2 more (add c,
        # prune b) which would exceed the budget of 3: not applied.
        self.assertEqual(report["status"], "budget_exhausted")
        self.assertEqual(report["stopped_reason"],
                         "change_budget_exhausted")
        self.assertEqual(report["cycles_run"], 1)
        self.assertEqual(report["changes_applied"], 2)
        self.assertFalse(report["cycles"][1]["applied"])
        self.assertEqual(self.subjects_in_file(),
                         ["provider:a", "provider:b", "resource:host-a"])
        self.assertFalse(Path(self.ledger).exists())

    def test_time_budget_stops_before_next_cycle(self):
        self.seed_real()
        ticks = iter([0.0, 0.0, 10.0, 10.0, 10.0])
        report = inventory.refresh_cycles(
            lambda _i: inv(["provider:a", "resource:host-a"]),
            self.obs, interval=5, max_cycles=3, budget_s=5,
            sleep=lambda _s: None, clock=lambda: next(ticks))
        self.assertEqual(report["status"], "budget_exhausted")
        self.assertEqual(report["stopped_reason"], "time_budget_exhausted")
        self.assertEqual(report["cycles_run"], 1)

    def test_dry_run_plans_all_cycles_writes_nothing(self):
        self.seed_real()
        before = Path(self.obs).read_bytes()
        inv_out = str(self.dir / "inv.json")
        report = self.run_cycles(
            [inv(["provider:a", "provider:b", "resource:host-a"]),
             inv(["provider:a", "resource:host-a"])],
            dry_run=True, ledger_path=self.ledger,
            inventory_out=inv_out, now=NOW)
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["cycles_run"], 2)
        self.assertEqual(report["cycles"][1]["pruned_subjects"],
                         ["provider:b"])
        self.assertFalse(any(c["written"] for c in report["cycles"]))
        self.assertEqual(Path(self.obs).read_bytes(), before)
        self.assertFalse(Path(self.ledger).exists())
        self.assertFalse(Path(inv_out).exists())

    def test_steady_state_cycles_idempotent_byte_identical(self):
        self.seed_real()
        same = inv(["provider:a", "resource:host-a"])
        first = self.run_cycles([same, same])
        self.assertEqual(first["cycles"][0]["placeholders_added"], 1)
        self.assertEqual(first["cycles"][1]["placeholders_added"], 0)
        self.assertFalse(first["cycles"][1]["written"])
        before = Path(self.obs).read_bytes()
        again = self.run_cycles([same, same])
        self.assertEqual(again["changes_applied"], 0)
        self.assertFalse(any(c["written"] for c in again["cycles"]))
        self.assertEqual(Path(self.obs).read_bytes(), before)

    def test_corrupt_target_refused_untouched(self):
        Path(self.obs).write_text("{broken", encoding="utf-8")
        report = self.run_cycles([inv(["provider:a"])])
        self.assertEqual(report["status"], "error")
        self.assertEqual(report["cycles_run"], 0)
        self.assertEqual(Path(self.obs).read_text(encoding="utf-8"),
                         "{broken")

    def test_prev_inventory_seeds_first_diff_and_inventory_out(self):
        self.seed_real()
        inv_out = str(self.dir / "inv.json")
        report = self.run_cycles(
            [inv(["provider:a", "resource:host-a"])],
            prev_inventory=inv(["provider:old", "resource:host-a"]),
            inventory_out=inv_out)
        diff = report["cycles"][0]["diff"]
        self.assertEqual(diff["added"], ["provider:a"])
        self.assertEqual(diff["removed"], ["provider:old"])
        saved = json.loads(Path(inv_out).read_text(encoding="utf-8"))
        self.assertEqual(inventory.subject_keys(saved),
                         ["provider:a", "resource:host-a"])


class RefreshClampTests(unittest.TestCase):
    def test_clamps_mirror_m49_collector(self):
        self.assertEqual(inventory.clamp_interval(-5), 0.0)
        self.assertEqual(inventory.clamp_interval(99999), 3600.0)
        self.assertEqual(inventory.clamp_interval(float("nan")),
                         inventory.DEFAULT_INTERVAL_S)
        self.assertEqual(inventory.clamp_interval("x"),
                         inventory.DEFAULT_INTERVAL_S)
        self.assertEqual(inventory.clamp_max_cycles(0), 1)
        self.assertEqual(inventory.clamp_max_cycles(10 ** 9), 1000)
        # Span cap: 3600s interval allows at most 25 cycles in 86400s.
        self.assertEqual(inventory.effective_cycle_count(3600, 1000), 25)
        self.assertEqual(inventory.effective_cycle_count(0, 1000), 1000)
        self.assertEqual(inventory.clamp_max_changes(-1), 0)
        self.assertEqual(inventory.clamp_max_changes(10 ** 9), 1000)
        self.assertEqual(inventory.clamp_budget_s(-1), 0.0)
        self.assertEqual(inventory.clamp_budget_s(10 ** 9), 86400.0)


class RefreshCliTests(RefreshCase):
    def test_cli_refresh_two_cycles_over_real_source_dirs(self):
        backends = self.dir / "backends"
        backends.mkdir()
        (backends / "a.json").write_text(
            json.dumps({"id": "a"}), encoding="utf-8")
        self.seed_real()
        proc = self.cli(
            "refresh", "--backends-dir", str(backends),
            "--subject", "resource:host-a", "--into", self.obs,
            "--interval", "0", "--max-cycles", "2",
            "--ledger", self.ledger)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["cycles_run"], 2)
        self.assertEqual(report["cycles"][0]["added_subjects"],
                         ["provider:a"])
        self.assertEqual(report["cycles"][1]["placeholders_added"], 0)
        self.assertNotIn(str(self.dir), proc.stdout)

    def test_cli_incomplete_source_exit_2_never_prunes(self):
        Path(self.obs).write_text(json.dumps({"observations": [
            inventory.placeholder_observation("provider", "b")]}),
            encoding="utf-8")
        proc = self.cli(
            "refresh", "--lanes", str(self.dir / "nope.json"),
            "--subject", "provider:a", "--into", self.obs,
            "--interval", "0", "--max-cycles", "1")
        self.assertEqual(proc.returncode, 2)
        report = json.loads(proc.stdout)
        self.assertEqual(report["status"], "incomplete")
        self.assertEqual(report["cycles"][0]["prune_status"],
                         "refused_incomplete")
        self.assertIn("provider:b", self.subjects_in_file())


if __name__ == "__main__":
    unittest.main()
