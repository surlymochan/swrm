"""M39 slice 2 (#301): `run --graph` execution through the batch scheduler.

A valid graph dispatches in topo order with stacked bases and per-card
backend/verify; a failed card blocks its dependents (transitively) and
they are never dispatched; an illegal graph is rejected by the slice 1
validator with zero dispatch and zero state. Dispatch goes through the
fake fleet stub (no network, no real executor), exactly like test_batch.
"""
import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import _load

xs = _load.load()
ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "bin" / "openswarm"
STUB = Path(_load.HERE) / "fixtures" / "fake_fleet_openswarm.py"


class GraphFixture:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="openswarm-graph-")
        self.root = Path(self.tmp.name)
        self.data = self.root / "planner"
        self.data.mkdir()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "maintenance.auto", "false")
        self.git("config", "gc.auto", "0")
        (self.repo / "base").write_text("base")
        self.git("add", "base")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
                 "commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD")
        STUB.chmod(0o755)
        hosts = [{"name": "local", "kind": "local", "openswarm": str(STUB),
                  "repos": {"project": str(self.repo)}}]
        (self.data / "fleet.json").write_text(json.dumps({"hosts": hosts}))
        self.patches = [mock.patch.object(xs, "DATA", str(self.data)),
                        mock.patch.object(xs, "LEDGER", str(self.data / "ledger.jsonl")),
                        mock.patch.object(xs, "host_run", side_effect=self.transport)]
        for patch in self.patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(self.tmp.cleanup)

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.repo), *args], stderr=subprocess.PIPE).decode().strip()

    def transport(self, host, command, timeout=60, input=None):
        proc = subprocess.run(["sh", "-c", command], capture_output=True, input=input,
                              timeout=timeout,
                              env={**os.environ, "OPENSWARM_HOME": str(self.data)})
        return proc.returncode, proc.stdout, proc.stderr

    def write_graph(self, data, name="graph.json"):
        path = self.root / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return str(path)

    def args(self, graph, **fields):
        values = dict(graph=graph, prompt=None, task_file=None, verify=None,
                      verify_evalid=False, no_worktree=False, dry_run=False,
                      detach=False, cwd=str(self.repo), base=None, backend=None,
                      model=None, effort=None, card_type=None, rework_of=None,
                      paths=[], scope="repo", backends_file=None, budget_minutes=1,
                      health_gate=False, no_health_gate=True, skip_health_gate=False)
        values.update(fields)
        return argparse.Namespace(**values)

    def run_graph(self, graph, **fields):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as exited:
            xs.cmd_run_graph(self.args(graph, **fields), xs.load_policy())
        summaries = list((self.data / "batches").glob("*/summary.json"))
        self.assertEqual(len(summaries), 1)
        return exited.exception.code, json.loads(summaries[0].read_text()), output.getvalue()

    def starts(self):
        calls = self.data / "calls.jsonl"
        if not calls.exists():
            return []
        return [json.loads(line) for line in calls.read_text().splitlines()
                if json.loads(line)["event"] == "start"]

    def ledger(self):
        path = self.data / "ledger.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def card(card_id, task=None, **fields):
    entry = {"id": card_id, "task": task or f"do {card_id}"}
    entry.update(fields)
    return entry


class GraphRunTests(GraphFixture, unittest.TestCase):
    def test_topo_order_stacked_bases_and_ledger(self):
        # Declared out of order on purpose: dispatch must follow topo order
        # (a -> b -> c -> d), not declaration order.
        graph = self.write_graph({
            "version": 1,
            "defaults": {"backend": "codex", "verify": "true"},
            "cards": [
                card("d", depends_on=["b", "c"], verify="true # d"),
                card("b", depends_on=["a"], verify="true # b"),
                card("a", verify="true # a"),
                card("c", depends_on=["a"], backend="pi", verify="true # c"),
            ]})
        rc, summary, output = self.run_graph(graph)
        self.assertEqual(rc, 0)
        result = json.loads(output[output.index("{"):])
        self.assertEqual(result["order"], ["a", "b", "c", "d"])
        rows = {row["card"]: row for row in summary["cards"]}
        self.assertEqual([rows[name]["status"] for name in "abcd"], ["done"] * 4)
        # Dispatch order on the wire is topo order, per-card verify/backend.
        starts = self.starts()
        self.assertEqual([s["card"].strip().splitlines()[0] for s in starts],
                         ["do a", "do b", "do c", "do d"])
        self.assertEqual([s["args"]["verify"] for s in starts],
                         ["true # a", "true # b", "true # c", "true # d"])
        self.assertEqual([s["args"]["backend"] for s in starts],
                         ["codex", "codex", "pi", "codex"])
        # Stacked bases: successors start from dependency commits; d stacks
        # on both b and c and starts from the latest (c).
        self.assertEqual(rows["b"]["stacked_on"], {"a": rows["a"]["commit"]})
        self.assertEqual(rows["b"]["base"], rows["a"]["commit"])
        self.assertEqual(rows["d"]["stacked_on"],
                         {"b": rows["b"]["commit"], "c": rows["c"]["commit"]})
        # Diamond: d's base is a synthetic merge of b and c, so neither
        # branch's work is dropped from d's worktree.
        parents = self.git("rev-list", "--parents", "-n", "1", rows["d"]["base"]).split()[1:]
        self.assertEqual(sorted(parents),
                         sorted([rows["b"]["commit"], rows["c"]["commit"]]))
        for dep in ("b", "c"):
            rc_anc = subprocess.run(
                ["git", "-C", str(self.repo), "merge-base", "--is-ancestor",
                 rows[dep]["commit"], rows["d"]["commit"]]).returncode
            self.assertEqual(rc_anc, 0, f"{dep} commit must be an ancestor of d")
        # Ledger: graph start, one dispatch per card (order + stacked_on),
        # graph finish with per-card outcomes.
        ledger = self.ledger()
        dispatched = [e for e in ledger if e.get("graph_dispatch") and e.get("card")]
        self.assertEqual([e["card"] for e in dispatched], ["a", "b", "c", "d"])
        self.assertEqual([e["order"] for e in dispatched], [0, 1, 2, 3])
        by_card = {e["card"]: e for e in dispatched}
        self.assertEqual(by_card["d"]["stacked_on"], rows["d"]["stacked_on"])
        self.assertEqual(by_card["d"]["run_id"], rows["d"]["run_id"])
        finished = [e for e in ledger if e.get("graph_dispatch") and e["status"] == "finished"]
        self.assertEqual(len(finished), 1)
        self.assertEqual([c["status"] for c in finished[0]["graph_cards"]], ["done"] * 4)

    def test_failed_card_blocks_dependents_transitively(self):
        graph = self.write_graph({
            "version": 1,
            "defaults": {"backend": "codex", "verify": "true"},
            "cards": [
                card("a", task="FAIL a"),
                card("b", depends_on=["a"]),
                card("c", depends_on=["b"]),
                card("d"),
            ]})
        rc, summary, _ = self.run_graph(graph)
        self.assertEqual(rc, 1)
        rows = {row["card"]: row for row in summary["cards"]}
        self.assertEqual(rows["a"]["status"], "failed")
        self.assertEqual(rows["b"]["status"], "blocked")
        self.assertEqual(rows["b"]["blocked_by"], "a")
        self.assertEqual(rows["c"]["status"], "blocked")
        self.assertEqual(rows["c"]["blocked_by"], "b")
        self.assertEqual(rows["d"]["status"], "done")
        # Blocked cards are never dispatched.
        self.assertEqual(sorted(s["card"].strip().splitlines()[0] for s in self.starts()),
                         ["FAIL a", "do d"])
        # Blocking is in the ledger with its cause.
        blocked = [e for e in self.ledger() if e.get("status") == "blocked"]
        self.assertEqual({e["card"]: e["blocked_by"] for e in blocked},
                         {"b": "a", "c": "b"})
        finished = [e for e in self.ledger()
                    if e.get("graph_dispatch") and e["status"] == "finished"]
        self.assertEqual({c["card"]: c["status"] for c in finished[0]["graph_cards"]},
                         {"a": "failed", "b": "blocked", "c": "blocked", "d": "done"})

    def test_illegal_graph_dispatches_nothing_and_writes_no_state(self):
        graph = self.write_graph({
            "version": 1,
            "defaults": {"backend": "codex", "verify": "true"},
            "cards": [card("a", depends_on=["b"]), card("b", depends_on=["a"])]})
        with self.assertRaisesRegex(ValueError, "cycle"):
            xs.cmd_run_graph(self.args(graph), xs.load_policy())
        self.assertFalse((self.data / "batches").exists())
        self.assertEqual(self.ledger(), [])
        self.assertEqual(self.starts(), [])

    def test_missing_task_is_rejected_before_dispatch(self):
        graph = self.write_graph({
            "version": 1,
            "defaults": {"backend": "codex", "verify": "true"},
            "cards": [{"id": "a"}]})
        with self.assertRaisesRegex(ValueError, "without a task.*a"):
            xs.cmd_run_graph(self.args(graph), xs.load_policy())
        self.assertFalse((self.data / "batches").exists())

    def test_dry_run_prints_plan_without_state(self):
        graph = self.write_graph({
            "version": 1,
            "defaults": {"verify": "true"},
            "cards": [card("b", depends_on=["a"]), card("a", backend="pi")]})
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            xs.cmd_run_graph(self.args(graph, dry_run=True, backend="codex"),
                             xs.load_policy())
        plan = json.loads(output.getvalue())
        self.assertEqual(plan["order"], ["a", "b"])
        # Card backend wins; --backend fills cards without one.
        self.assertEqual([c["backend"] for c in plan["cards"]], ["pi", "codex"])
        self.assertFalse((self.data / "batches").exists())
        self.assertEqual(self.ledger(), [])

    def test_conflicting_flags_are_rejected(self):
        graph = self.write_graph({
            "version": 1, "defaults": {"backend": "codex", "verify": "true"},
            "cards": [card("a")]})
        for fields in ({"prompt": "x"}, {"task_file": "x.md"}, {"verify": "true"},
                       {"verify_evalid": True}, {"no_worktree": True}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                xs.cmd_run_graph(self.args(graph, **fields), xs.load_policy())
        self.assertFalse((self.data / "batches").exists())


class GraphCliTests(unittest.TestCase):
    def run_cli(self, *argv):
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "OPENSWARM_HOME": tmp}
            return subprocess.run([sys.executable, str(CLI), *argv],
                                  capture_output=True, text=True, env=env, timeout=60)

    def test_cli_illegal_graph_exits_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "graph.json"
            path.write_text(json.dumps({
                "version": 1, "defaults": {"backend": "codex", "verify": "true"},
                "cards": [{"id": "a", "task": "x", "depends_on": ["ghost"]}]}))
            proc = self.run_cli("run", "--graph", str(path), "--cwd", tmp)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("ghost", proc.stderr)

    def test_cli_dry_run_valid_graph_exits_0(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "graph.yaml"
            path.write_text("version: 1\ndefaults:\n  backend: codex\n  verify: 'true'\n"
                            "cards:\n  - id: a\n    task: do a\n")
            proc = self.run_cli("run", "--graph", str(path), "--cwd", tmp, "--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["order"], ["a"])


if __name__ == "__main__":
    unittest.main()
