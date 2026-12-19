"""M46 slice 2 (#338): guardian admission gate for the MCP dispatch tool.

M44 gated single `run`, M45 batch/graph/fleet exec, M46 slice 1 the
intake entry points; the MCP dispatch tool still dispatched unchecked.
The optional `guardian` argument ({snapshot, subject, state, policy,
skip}) forwards to the child `run` as the --guardian-* flags, so the
exact M44 decision (apply_guardian_gate) runs exactly once before any
exec attempt: blocked = unroutable, no exec, no reroute, decision on
the run ledger + result.json; skip=true is the explicit recorded
bypass; absent/empty guardian is ungated and byte-identical. Strict
validation mirrors intake dispatch.guardian; a manual drain is never
cleared here.

Run: python3 -m unittest tests.test_guardian_mcp_gate
"""
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _load  # noqa: E402

xs = _load.load()


def snapshot(state, generated_at=None, subject="lane:lane-1", drains=None):
    kind, _, subject_id = subject.partition(":")
    if generated_at is None:
        generated_at = time.time()
    return {
        "schema": "guardian-observe/1",
        "generated_at": generated_at,
        "overall": state,
        "subjects": [{
            "kind": kind, "id": subject_id, "state": state,
            "underlying_state": state, "confidence": "high",
            "age_seconds": 0, "observed_at": generated_at,
            "reasons": ["fixture %s" % state],
        }],
        "drains": drains or [],
    }


def call_dispatch(arguments, req_id=1):
    req = {"jsonrpc": "2.0", "id": req_id, "method": "tools/call",
           "params": {"name": "dispatch", "arguments": arguments}}
    return xs.mcp_handle_request(req, xs.load_policy())


def tool_text(response):
    return json.loads(response["result"]["content"][0]["text"])


class McpGuardianBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="openswarm-m46s2-")
        self.addCleanup(self.tmp.cleanup)
        self._seq = 0
        # Route like the M37 dispatch tests: fixture probe state, health
        # gate explicitly skipped, dry run (routes + records, no exec).
        # The guardian gate runs before the dry-run branch in the child.
        old = os.environ.get("OPENSWARM_STATE_FILE")
        os.environ["OPENSWARM_STATE_FILE"] = _load.FIXTURE_STATE
        self.addCleanup(
            lambda: os.environ.pop("OPENSWARM_STATE_FILE", None)
            if old is None else os.environ.__setitem__(
                "OPENSWARM_STATE_FILE", old))

    def guardian(self, kind):
        # Each scenario gets its own snapshot timestamp + admission
        # state file: M43 decisions are idempotent per snapshot, so
        # reusing either would replay the previous scenario's verdict.
        self._seq += 1
        generated_at = time.time() - 100.0 + self._seq
        state_path = str(pathlib.Path(self.tmp.name)
                         / f"gstate-{self._seq}.json")
        if kind == "unconfigured":
            return None
        if kind == "empty":
            return {}
        snap_state = "ok" if kind in (
            "ok", "expired", "expired_relaxed", "tightened") else "drained"
        if kind in ("expired", "expired_relaxed"):
            generated_at = time.time() - 3600.0
        elif kind == "tightened":
            generated_at = time.time() - 60.0
        path = pathlib.Path(self.tmp.name) / f"snapshot-{self._seq}.json"
        path.write_text(json.dumps(snapshot(
            snap_state, generated_at,
            drains=["lane:lane-1"] if snap_state == "drained" else [])))
        cfg = {"snapshot": str(path), "subject": "lane:lane-1",
               "state": state_path}
        if kind == "bypass":
            cfg["skip"] = True
        if kind in ("expired_relaxed", "tightened"):
            # M52 slice 2 (#370): custom policy must reach the child run.
            max_age = 30 if kind == "tightened" else 7200
            policy_path = pathlib.Path(self.tmp.name) / (
                "gpolicy-%d.json" % self._seq)
            policy_path.write_text(json.dumps(
                {"max_snapshot_age_seconds": max_age}))
            cfg["policy"] = str(policy_path)
        return cfg

    def dispatch(self, kind):
        arguments = {"task": "Write one sentence in README about MCP.",
                      "dry_run": True, "skip_health_gate": True}
        guardian = self.guardian(kind)
        if guardian is not None:
            arguments["guardian"] = guardian
        return call_dispatch(arguments)

    def ledger_entry(self, run_id):
        entries = [e for e in xs.ledger_entries() if e.get("id") == run_id]
        self.assertEqual(len(entries), 1)
        return entries[0]

    def result_json(self, run_id):
        return xs.jload(os.path.join(xs.RUNS, run_id, "result.json"), {})


class SchemaTests(unittest.TestCase):
    def test_guardian_is_optional_with_strict_nested_schema(self):
        req = {"jsonrpc": "2.0", "id": 1, "method": "tools/list",
               "params": {}}
        tools = {t["name"]: t for t in
                 xs.mcp_handle_request(req, xs.load_policy())
                 ["result"]["tools"]}
        schema = tools["dispatch"]["inputSchema"]
        self.assertEqual(schema["required"], ["task"])
        guardian = schema["properties"]["guardian"]
        self.assertEqual(guardian["type"], "object")
        self.assertEqual(sorted(guardian["properties"]),
                         ["policy", "skip", "snapshot", "state", "subject"])
        self.assertFalse(guardian["additionalProperties"])


class ValidationTests(McpGuardianBase):
    def test_bad_guardian_refused_loudly_without_dispatch(self):
        runs_before = set(os.listdir(xs.RUNS)) if os.path.isdir(xs.RUNS) else set()
        for guardian, needle in (
                ({"snapshot": "/x.json", "subject": "lane:lane-1",
                  "bogus": 1}, "unknown key"),
                ({"snapshot": 42, "subject": "lane:lane-1"},
                 "guardian.snapshot"),
                ({"snapshot": "  ", "subject": "lane:lane-1"},
                 "guardian.snapshot"),
                ({"snapshot": "/x.json", "subject": "lane:lane-1",
                  "skip": "yes"}, "guardian.skip"),
                ({"state": "/x-state.json"}, "nothing would be gated"),
                ({"policy": "/x-policy.json", "skip": False},
                 "nothing would be gated"),
                ("lane:lane-1", "must be an object")):
            with self.subTest(guardian=guardian):
                resp = call_dispatch({"task": "x", "dry_run": True,
                                      "guardian": guardian})
                self.assertEqual(resp["error"]["code"], -32602)
                self.assertIn(needle, resp["error"]["message"])
        runs_after = set(os.listdir(xs.RUNS)) if os.path.isdir(xs.RUNS) else set()
        self.assertEqual(runs_before, runs_after)


class DispatchGateTests(McpGuardianBase):
    def test_drained_blocks_no_exec_recorded(self):
        resp = self.dispatch("drained")
        self.assertTrue(resp["result"]["isError"])
        out = tool_text(resp)
        run = out["run"]
        self.assertEqual(run["status"], "unroutable")
        self.assertEqual(run["error_class"], "guardian_blocked")
        gate = run["guardian_gate"]
        self.assertEqual(gate["decision"], "pause_new")
        self.assertEqual(gate["action"], "blocked")
        self.assertEqual(gate["subject"], "lane:lane-1")
        # Decision record lands on the run ledger + result.json, and no
        # exec attempt was recorded for the blocked run.
        entry = self.ledger_entry(run["id"])
        self.assertEqual(entry["guardian_gate"]["decision"], "pause_new")
        self.assertEqual(entry["error_class"], "guardian_blocked")
        self.assertEqual(self.result_json(run["id"])["guardian_gate"],
                         gate)
        status = xs.jload(os.path.join(xs.RUNS, run["id"], "status.json"),
                          {})
        self.assertEqual(status.get("state"), "unroutable")

    def test_ok_allows_and_records(self):
        resp = self.dispatch("ok")
        self.assertNotIn("isError", resp["result"], tool_text(resp))
        out = tool_text(resp)
        self.assertTrue(out["dry_run"])
        gate = out["guardian_gate"]
        self.assertEqual(gate["decision"], "allow")
        self.assertEqual(gate["action"], "allowed")
        self.assertEqual(gate["subject"], "lane:lane-1")

    def test_bypass_dispatches_and_records(self):
        resp = self.dispatch("bypass")
        self.assertNotIn("isError", resp["result"], tool_text(resp))
        gate = tool_text(resp)["guardian_gate"]
        self.assertEqual(gate["decision"], "bypassed")
        self.assertIn("--skip-guardian", gate["reason"])

    def test_unconfigured_and_empty_have_no_guardian_record(self):
        for kind in ("unconfigured", "empty"):
            with self.subTest(kind=kind):
                resp = self.dispatch(kind)
                self.assertNotIn("isError", resp["result"],
                                 tool_text(resp))
                self.assertNotIn("guardian_gate", tool_text(resp))

    def test_missing_subject_half_blocks_as_usage_error(self):
        cfg = self.guardian("ok")
        del cfg["subject"]
        resp = call_dispatch({"task": "x", "dry_run": True,
                              "skip_health_gate": True, "guardian": cfg})
        self.assertTrue(resp["result"]["isError"])
        run = tool_text(resp)["run"]
        self.assertEqual(run["status"], "unroutable")
        self.assertEqual(run["error_class"], "guardian_usage_error")
        self.assertEqual(run["guardian_gate"]["decision"], "error")

    def test_unreadable_snapshot_blocks(self):
        cfg = {"snapshot": str(pathlib.Path(self.tmp.name) / "nope.json"),
               "subject": "lane:lane-1",
               "state": str(pathlib.Path(self.tmp.name) / "gstate.json")}
        resp = call_dispatch({"task": "x", "dry_run": True,
                              "skip_health_gate": True, "guardian": cfg})
        self.assertTrue(resp["result"]["isError"])
        run = tool_text(resp)["run"]
        self.assertEqual(run["error_class"], "guardian_snapshot_unreadable")
        self.assertEqual(run["guardian_gate"]["action"], "blocked")

    def test_expired_blocks_no_exec_recorded(self):
        resp = self.dispatch("expired")
        self.assertTrue(resp["result"]["isError"])
        run = tool_text(resp)["run"]
        self.assertEqual(run["status"], "unroutable")
        self.assertEqual(run["error_class"], "guardian_blocked")
        gate = run["guardian_gate"]
        self.assertEqual(gate["decision"], "pause_new")
        self.assertEqual(gate["snapshot_state"], "ok")
        self.assertEqual(gate["snapshot_freshness"], "stale")
        self.assertGreater(gate["snapshot_age_seconds"], 300)
        self.assertEqual(gate["max_snapshot_age_seconds"], 300)
        entry = self.ledger_entry(run["id"])
        self.assertEqual(
            entry["guardian_gate"]["snapshot_freshness"], "stale")

    def test_relaxed_policy_allows_tightened_blocks(self):
        resp = self.dispatch("expired_relaxed")
        self.assertNotIn("isError", resp["result"], tool_text(resp))
        gate = tool_text(resp)["guardian_gate"]
        self.assertEqual(gate["decision"], "allow")
        self.assertEqual(gate["max_snapshot_age_seconds"], 7200)

        resp = self.dispatch("tightened")
        self.assertTrue(resp["result"]["isError"])
        gate = tool_text(resp)["run"]["guardian_gate"]
        self.assertEqual(gate["decision"], "pause_new")
        self.assertEqual(gate["snapshot_freshness"], "stale")
        self.assertEqual(gate["max_snapshot_age_seconds"], 30)

    def test_drain_never_cleared_and_blocks_again(self):
        cfg = self.guardian("drained")
        snap_path = cfg["snapshot"]
        for _ in range(2):
            resp = call_dispatch({"task": "x", "dry_run": True,
                                  "skip_health_gate": True,
                                  "guardian": cfg})
            self.assertTrue(resp["result"]["isError"])
            self.assertEqual(
                tool_text(resp)["run"]["guardian_gate"]["decision"],
                "pause_new")
        on_disk = json.loads(pathlib.Path(snap_path).read_text())
        self.assertEqual(on_disk["drains"], ["lane:lane-1"])


if __name__ == "__main__":
    unittest.main()
