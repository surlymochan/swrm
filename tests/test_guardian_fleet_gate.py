"""M45 slice 2 (#333): guardian admission gate for `fleet exec`.

M44 gated single `openswarm run`; M45 slice 1 gated batch/graph cards.
`fleet exec` still forwarded a `run` to any host unchecked. This slice
puts the same apply_guardian_gate decision on the fleet exec invocation
(flags before the host, like the M25 health-gate flags, never forwarded):
pause_new / unreadable inputs refuse the forward with a controller-ledger
record flagged fleet_guardian_gate, --skip-guardian bypasses with the
bypass recorded, no flags = byte-identical forwarding. Guardian flags
with a non-run forwarded command fail loud instead of being silently
ignored. A forwarded dry run decides without persisting admission state.

Run: python3 -m unittest tests.test_guardian_fleet_gate
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _load  # noqa: E402

xs = _load.load()
STUB = pathlib.Path(_load.HERE) / "fixtures" / "fake_fleet_openswarm.py"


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


class FleetGuardianGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="openswarm-fleet-guardian-")
        self.root = pathlib.Path(self.tmp.name)
        self.task = self.root / "task.md"
        self.task.write_text("task one")
        with open(_load.FIXTURE_STATE) as handle:
            state = json.load(handle)
        now = time.time()
        state["codex"]["limits"] = {"codex": {"windows": {
            "seven_day": xs.window_stats(30, 10080, now + 100 * 3600)}}}
        (self.root / "state.json").write_text(json.dumps(state))
        STUB.chmod(0o755)
        self.config([{"name": "local", "kind": "local",
                      "openswarm": str(STUB)}])
        # Pin weighted routing and the health gate off: these tests pin
        # the guardian gate's forwarding/refusal, nothing else.
        (self.root / "policy.local.json").write_text(json.dumps({
            "codex": {"require_default_model": False},
            "routing": {"weighted": False,
                        "health_gate": {"enabled": False,
                                        "timeout_seconds": 10,
                                        "on_unknown": "allow"}}}))
        self.patch = mock.patch.object(xs, "DATA", str(self.root))
        self.patch.start()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.patch.stop)
        self.state_path = self.root / "guardian-state.json"

    def config(self, hosts):
        (self.root / "fleet.json").write_text(json.dumps({"hosts": hosts}))

    def run_cli(self, *argv):
        env = {**os.environ, "OPENSWARM_HOME": str(self.root),
               "OPENSWARM_STATE_FILE": str(self.root / "state.json")}
        return subprocess.run(
            [sys.executable,
             str(pathlib.Path(_load.ROOT) / "bin" / "openswarm"), *argv],
            env=env, capture_output=True, text=True, timeout=120)

    def exec_run(self, *extra):
        command = ["run", "--task-file", str(self.task), "--card-type", "fix",
                   "--cwd", str(self.root), "--budget-minutes", "5", *extra]
        return self.run_cli("fleet", "exec", "local", "--", *command)

    def start_events(self):
        path = self.root / "calls.jsonl"
        if not path.exists():
            return []
        events = [json.loads(line) for line in path.read_text().splitlines()
                  if line.strip()]
        return [event for event in events if event["event"] == "start"]

    def ledger_entries(self):
        path = self.root / "ledger.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()
                if line.strip()]

    def write_snapshot(self, state, **kwargs):
        path = self.root / "snapshot.json"
        path.write_text(json.dumps(snapshot(state, **kwargs)))
        return str(path)

    def guardian_flags(self, state="ok", **kwargs):
        return ["--guardian-snapshot", self.write_snapshot(state, **kwargs),
                "--guardian-subject", "lane:lane-1",
                "--guardian-state", str(self.state_path)]

    def exec_guarded(self, flags, *extra):
        command = ["run", "--task-file", str(self.task), "--card-type", "fix",
                   "--cwd", str(self.root), "--budget-minutes", "5", *extra]
        return self.run_cli("fleet", "exec", *flags, "local", "--", *command)

    def guardian_entries(self):
        return [entry for entry in self.ledger_entries()
                if entry.get("fleet_guardian_gate")]

    def test_no_flags_forwards_without_guardian_record(self):
        proc = self.exec_run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(self.start_events()), 1)
        self.assertEqual(self.guardian_entries(), [])
        self.assertEqual(self.ledger_entries(), [])

    def test_ok_forwards_and_records_allow(self):
        proc = self.exec_guarded(self.guardian_flags("ok"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        starts = self.start_events()
        self.assertEqual(len(starts), 1)
        # Flags are controller-side only: the stub's run parser rejects
        # unknown flags, so a forwarded --guardian-* would have failed.
        entries = self.guardian_entries()
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry["status"], "dispatched")
        self.assertEqual(entry["host"], "local")
        self.assertEqual(entry["guardian_gate"]["decision"], "allow")
        self.assertEqual(entry["guardian_gate"]["action"], "allowed")
        self.assertEqual(entry["guardian_gate"]["subject"], "lane:lane-1")

    def test_drained_refuses_without_forward_and_records(self):
        proc = self.exec_guarded(self.guardian_flags(
            "drained", drains=["lane:lane-1"]))
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("guardian gate blocked dispatch", proc.stderr)
        self.assertEqual(self.start_events(), [])
        entries = self.guardian_entries()
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry["status"], "blocked")
        self.assertEqual(entry["blocked_by"], "guardian-gate")
        self.assertEqual(entry["error_class"], "guardian_blocked")
        self.assertEqual(entry["guardian_gate"]["decision"], "pause_new")
        self.assertEqual(entry["guardian_gate"]["snapshot_state"], "drained")

    def test_unreadable_snapshot_refuses_without_forward(self):
        flags = ["--guardian-snapshot", str(self.root / "missing.json"),
                 "--guardian-subject", "lane:lane-1",
                 "--guardian-state", str(self.state_path)]
        proc = self.exec_guarded(flags)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(self.start_events(), [])
        entries = self.guardian_entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["status"], "blocked")
        self.assertEqual(entries[0]["error_class"],
                         "guardian_snapshot_unreadable")

    def test_snapshot_without_subject_is_usage_error(self):
        flags = ["--guardian-snapshot", self.write_snapshot("ok"),
                 "--guardian-state", str(self.state_path)]
        proc = self.exec_guarded(flags)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(self.start_events(), [])
        entries = self.guardian_entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["error_class"], "guardian_usage_error")

    def test_skip_guardian_bypasses_drained_and_records(self):
        flags = self.guardian_flags("drained", drains=["lane:lane-1"])
        proc = self.exec_guarded([*flags, "--skip-guardian"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(self.start_events()), 1)
        entries = self.guardian_entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["status"], "dispatched")
        self.assertEqual(entries[0]["guardian_gate"]["decision"], "bypassed")

    def test_guardian_flags_with_non_run_command_fail_loud(self):
        echo = self.root / "echo-stub"
        echo.write_text("#!/usr/bin/env python3\n"
                        "import json, sys\nprint(json.dumps(sys.argv[1:]))\n")
        echo.chmod(0o755)
        self.config([{"name": "local", "kind": "local",
                      "openswarm": str(echo)}])
        proc = self.run_cli("fleet", "exec", *self.guardian_flags("ok"),
                            "local", "--", "lane", "status")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("silently ignored", proc.stderr)
        self.assertEqual(proc.stdout, "")

    def test_dry_run_ok_forwards_without_record_or_state(self):
        echo = self.root / "echo-stub"
        echo.write_text("#!/usr/bin/env python3\n"
                        "import json, sys\nprint(json.dumps(sys.argv[1:]))\n")
        echo.chmod(0o755)
        self.config([{"name": "local", "kind": "local",
                      "openswarm": str(echo)}])
        proc = self.run_cli(
            "fleet", "exec", *self.guardian_flags("ok"), "local", "--",
            "run", "--dry-run", "--task-file", str(self.task),
            "--card-type", "fix", "--cwd", str(self.root),
            "--budget-minutes", "5")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        forwarded = json.loads(proc.stdout)
        self.assertFalse(any(arg.startswith("--guardian")
                             for arg in forwarded))
        self.assertEqual(self.guardian_entries(), [])
        self.assertFalse(self.state_path.exists())

    def test_dry_run_drained_refused_and_recorded_without_state(self):
        proc = self.exec_guarded(
            self.guardian_flags("drained", drains=["lane:lane-1"]),
            "--dry-run")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(self.start_events(), [])
        entries = self.guardian_entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["status"], "blocked")
        self.assertFalse(self.state_path.exists())

    # M52 slice 2 (#370): expired snapshot + custom policy at fleet entry.
    def write_policy(self, max_age):
        path = self.root / ("policy-%s.json" % max_age)
        path.write_text(json.dumps({"max_snapshot_age_seconds": max_age}))
        return str(path)

    def test_expired_ok_refuses_without_forward_and_records(self):
        proc = self.exec_guarded(self.guardian_flags(
            "ok", generated_at=time.time() - 3600.0))
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(self.start_events(), [])
        entries = self.guardian_entries()
        self.assertEqual(len(entries), 1)
        gate = entries[0]["guardian_gate"]
        self.assertEqual(gate["decision"], "pause_new")
        self.assertEqual(gate["snapshot_state"], "ok")
        self.assertEqual(gate["snapshot_freshness"], "stale")
        self.assertGreater(gate["snapshot_age_seconds"], 300)
        self.assertEqual(gate["max_snapshot_age_seconds"], 300)

    def test_relaxed_policy_forwards_same_expired_snapshot(self):
        flags = self.guardian_flags(
            "ok", generated_at=time.time() - 3600.0)
        proc = self.exec_guarded(
            [*flags, "--guardian-policy", self.write_policy(7200)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(self.start_events()), 1)
        gate = self.guardian_entries()[0]["guardian_gate"]
        self.assertEqual(gate["decision"], "allow")
        self.assertEqual(gate["max_snapshot_age_seconds"], 7200)

    def test_tightened_policy_refuses_fresh_snapshot(self):
        flags = self.guardian_flags(
            "ok", generated_at=time.time() - 60.0)
        proc = self.exec_guarded(
            [*flags, "--guardian-policy", self.write_policy(30)])
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(self.start_events(), [])
        gate = self.guardian_entries()[0]["guardian_gate"]
        self.assertEqual(gate["decision"], "pause_new")
        self.assertEqual(gate["snapshot_freshness"], "stale")
        self.assertEqual(gate["max_snapshot_age_seconds"], 30)

    def test_guardian_entry_skipped_by_routing_stats(self):
        entry = {"id": "fleet-local-x", "backend": "codex", "model": "m",
                 "status": "blocked", "fleet_guardian_gate": True,
                 "guardian_gate": {"decision": "pause_new"}}
        weights = xs.compute_routing_weights([entry], 8)
        self.assertEqual(weights["entries"], [])


if __name__ == "__main__":
    unittest.main()
