"""M45 slice 1 (#332): guardian admission gate for batch + graph dispatch.

M44 put the guardian gate into single `openswarm run` only. Batch cards
dispatched unchecked, and `run --graph` accepted the --guardian-* flags
(they live on the run parser) but silently ignored them. This slice wires
the same apply_guardian_gate decision into execute_batch per card, so
batch and graph (which rides the batch scheduler) gate identically:
snapshot re-read per card (a mid-batch drain blocks later cards, in-flight
untouched), pause_new/unreadable blocks the card with row + ledger record
and M4 dependent blocking, bypass recorded, no flags = byte-identical.
Flags ride on the batch spec so detached/resumed batches gate the same.

Run: python3 -m unittest tests.test_guardian_batch_gate
"""
import argparse
import io
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _load  # noqa: E402
import test_batch  # noqa: E402  (FakeFleetFixture)

xs = _load.load()
# FakeFleetFixture.run_batch executes test_batch.xs.cmd_batch; patch fxs.
fxs = test_batch.xs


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


class BatchGuardianGateUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_path = os.path.join(self.tmp.name, "state.json")

    def write(self, name, payload):
        path = os.path.join(self.tmp.name, name)
        with open(path, "w", encoding="utf-8") as handle:
            if isinstance(payload, str):
                handle.write(payload)
            else:
                json.dump(payload, handle)
        return path

    def spec(self, **overrides):
        values = {"guardian_snapshot": None, "guardian_subject": None,
                  "guardian_state": self.state_path,
                  "guardian_policy": None, "skip_guardian": False}
        values.update(overrides)
        return values

    def test_no_flags_no_gate_no_record(self):
        self.assertEqual(xs.batch_guardian_gate({}), (None, False))
        self.assertEqual(xs.batch_guardian_gate(self.spec()), (None, False))

    def test_ok_allows_drained_blocks(self):
        ok = self.write("ok.json", snapshot("ok", time.time() - 10.0))
        record, blocked = xs.batch_guardian_gate(self.spec(
            guardian_snapshot=ok, guardian_subject="lane:lane-1"))
        self.assertFalse(blocked)
        self.assertEqual(record["decision"], "allow")
        drained = self.write("drained.json", snapshot(
            "drained", time.time() - 5.0, drains=["lane:lane-1"]))
        record, blocked = xs.batch_guardian_gate(self.spec(
            guardian_snapshot=drained, guardian_subject="lane:lane-1"))
        self.assertTrue(blocked)
        self.assertEqual(record["decision"], "pause_new")
        self.assertEqual(record["snapshot_state"], "drained")

    def test_unreadable_and_usage_error_fail_loud(self):
        record, blocked = xs.batch_guardian_gate(self.spec(
            guardian_snapshot=os.path.join(self.tmp.name, "missing.json"),
            guardian_subject="lane:lane-1"))
        self.assertTrue(blocked)
        self.assertEqual(record["error_class"], "guardian_snapshot_unreadable")
        record, blocked = xs.batch_guardian_gate(self.spec(
            guardian_snapshot=self.write("ok.json", snapshot("ok"))))
        self.assertTrue(blocked)
        self.assertEqual(record["error_class"], "guardian_usage_error")

    def test_skip_bypasses_and_records(self):
        record, blocked = xs.batch_guardian_gate(self.spec(skip_guardian=True))
        self.assertFalse(blocked)
        self.assertEqual(record["decision"], "bypassed")

    # M52 slice 2 (#370): expired snapshot + custom policy at batch entry.
    def test_expired_ok_blocks_and_policy_relax_tighten(self):
        expired = self.write("expired.json",
                             snapshot("ok", time.time() - 3600.0))
        record, blocked = xs.batch_guardian_gate(self.spec(
            guardian_snapshot=expired, guardian_subject="lane:lane-1"))
        self.assertTrue(blocked)
        self.assertEqual(record["decision"], "pause_new")
        self.assertEqual(record["snapshot_freshness"], "stale")
        self.assertEqual(record["max_snapshot_age_seconds"], 300)
        relaxed = self.write("relaxed.json",
                             {"max_snapshot_age_seconds": 7200})
        record, blocked = xs.batch_guardian_gate(self.spec(
            guardian_snapshot=expired, guardian_subject="lane:lane-1",
            guardian_policy=relaxed,
            guardian_state=os.path.join(self.tmp.name, "state2.json")))
        self.assertFalse(blocked)
        self.assertEqual(record["decision"], "allow")
        self.assertEqual(record["max_snapshot_age_seconds"], 7200)
        fresh = self.write("fresh.json", snapshot("ok", time.time() - 60.0))
        tightened = self.write("tightened.json",
                               {"max_snapshot_age_seconds": 30})
        record, blocked = xs.batch_guardian_gate(self.spec(
            guardian_snapshot=fresh, guardian_subject="lane:lane-1",
            guardian_policy=tightened,
            guardian_state=os.path.join(self.tmp.name, "state3.json")))
        self.assertTrue(blocked)
        self.assertEqual(record["decision"], "pause_new")
        self.assertEqual(record["snapshot_freshness"], "stale")
        self.assertEqual(record["max_snapshot_age_seconds"], 30)

    def test_spec_fields_from_args(self):
        args = argparse.Namespace(
            guardian_snapshot="s.json", guardian_subject="lane:lane-1",
            guardian_state="st.json", guardian_policy="p.json",
            skip_guardian=True)
        self.assertEqual(xs.guardian_spec_fields(args), {
            "guardian_snapshot": "s.json", "guardian_subject": "lane:lane-1",
            "guardian_state": "st.json", "guardian_policy": "p.json",
            "skip_guardian": True})
        # Pre-M45 args without the attributes default to ungated.
        self.assertEqual(xs.guardian_spec_fields(argparse.Namespace()), {
            "guardian_snapshot": None, "guardian_subject": None,
            "guardian_state": None, "guardian_policy": None,
            "skip_guardian": False})


class BatchGuardianGateTests(test_batch.FakeFleetFixture, unittest.TestCase):
    def ledger_entries(self):
        path = self.data / "ledger.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()
                if line.strip()]

    def write_snapshot(self, state, **kwargs):
        path = self.root / "snapshot.json"
        path.write_text(json.dumps(snapshot(state, **kwargs)))
        return str(path)

    def guardian_args(self, state="ok", **kwargs):
        return dict(no_health_gate=True,
                    guardian_snapshot=self.write_snapshot(state, **kwargs),
                    guardian_subject="lane:lane-1",
                    guardian_state=str(self.root / "guardian-state.json"),
                    guardian_policy=None, skip_guardian=False)

    def launch_counter(self):
        orig = fxs.batch_launch
        patcher = mock.patch.object(fxs, "batch_launch", side_effect=orig)
        counter = patcher.start()
        self.addCleanup(patcher.stop)
        return counter

    def test_no_flags_dispatches_without_guardian_record(self):
        (self.cards / "one.md").write_text("first card")
        rc, summary, _ = self.run_batch(no_health_gate=True)
        self.assertEqual(rc, 0)
        self.assertEqual(summary["cards"][0]["status"], "done")
        self.assertNotIn("guardian_gate", summary["cards"][0])
        self.assertEqual(
            [e for e in self.ledger_entries() if "guardian_gate" in e], [])

    def test_ok_dispatches_and_records_decision_and_spec(self):
        (self.cards / "one.md").write_text("first card")
        (self.cards / "two.md").write_text("second card")
        rc, summary, _ = self.run_batch(**self.guardian_args("ok"))
        self.assertEqual(rc, 0)
        for row in summary["cards"]:
            self.assertEqual(row["status"], "done")
            self.assertEqual(row["guardian_gate"]["decision"], "allow")
            self.assertEqual(row["guardian_gate"]["action"], "allowed")
        spec = json.loads((self.data / "batches" / summary["id"]
                           / "spec.json").read_text())
        self.assertEqual(spec["guardian_subject"], "lane:lane-1")
        self.assertTrue(spec["guardian_snapshot"].endswith("snapshot.json"))

    def test_drained_blocks_every_card_without_exec(self):
        (self.cards / "one.md").write_text("first card")
        (self.cards / "two.md").write_text("second card")
        counter = self.launch_counter()
        rc, summary, _ = self.run_batch(**self.guardian_args(
            "drained", drains=["lane:lane-1"]))
        self.assertEqual(rc, 1)
        self.assertEqual(counter.call_count, 0)
        for row in summary["cards"]:
            self.assertEqual(row["status"], "blocked")
            self.assertEqual(row["blocked_by"], "guardian-gate")
            self.assertNotIn("run_id", row)
            self.assertEqual(row["guardian_gate"]["decision"], "pause_new")
        blocked = [e for e in self.ledger_entries()
                   if e.get("blocked_by") == "guardian-gate"]
        self.assertEqual(len(blocked), 2)
        for entry in blocked:
            self.assertEqual(entry["status"], "blocked")
            self.assertTrue(entry["batch_guardian_gate"])
            self.assertEqual(entry["guardian_gate"]["snapshot_state"],
                             "drained")

    def test_blocked_card_blocks_its_dependents(self):
        (self.cards / "one.md").write_text("first card")
        (self.cards / "two.md").write_text("depends_on: one.md\nsecond card")
        rc, summary, _ = self.run_batch(**self.guardian_args("down"))
        self.assertEqual(rc, 1)
        statuses = {row["card"]: row["status"] for row in summary["cards"]}
        self.assertEqual(statuses, {"one.md": "blocked", "two.md": "blocked"})

    def test_skip_guardian_bypasses_and_records_per_card(self):
        (self.cards / "one.md").write_text("first card")
        args = self.guardian_args("down")
        args["skip_guardian"] = True
        rc, summary, _ = self.run_batch(**args)
        self.assertEqual(rc, 0)
        row = summary["cards"][0]
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["guardian_gate"]["decision"], "bypassed")

    def test_expired_snapshot_blocks_every_card_without_exec(self):
        # M52 slice 2 (#370): an expired ok snapshot pauses the batch;
        # a relaxed policy on the spec lets the same snapshot dispatch.
        (self.cards / "one.md").write_text("first card")
        counter = self.launch_counter()
        args = self.guardian_args(
            "ok", generated_at=time.time() - 3600.0)
        rc, summary, _ = self.run_batch(**args)
        self.assertEqual(rc, 1)
        self.assertEqual(counter.call_count, 0)
        row = summary["cards"][0]
        self.assertEqual(row["status"], "blocked")
        self.assertEqual(row["guardian_gate"]["decision"], "pause_new")
        self.assertEqual(row["guardian_gate"]["snapshot_freshness"],
                         "stale")
        blocked = [e for e in self.ledger_entries()
                   if e.get("blocked_by") == "guardian-gate"]
        self.assertEqual(len(blocked), 1)
        self.assertEqual(
            blocked[0]["guardian_gate"]["snapshot_freshness"], "stale")
        self.assertEqual(
            blocked[0]["guardian_gate"]["max_snapshot_age_seconds"], 300)

    def test_unreadable_snapshot_blocks_without_exec(self):
        (self.cards / "one.md").write_text("first card")
        counter = self.launch_counter()
        args = self.guardian_args("ok")
        args["guardian_snapshot"] = str(self.root / "missing.json")
        rc, summary, _ = self.run_batch(**args)
        self.assertEqual(rc, 1)
        self.assertEqual(counter.call_count, 0)
        row = summary["cards"][0]
        self.assertEqual(row["status"], "blocked")
        self.assertEqual(row["guardian_gate"]["error_class"],
                         "guardian_snapshot_unreadable")


class GraphGuardianDryRunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.graph = os.path.join(self.tmp.name, "graph.json")
        with open(self.graph, "w", encoding="utf-8") as handle:
            json.dump({"version": 1,
                       "defaults": {"backend": "codex", "verify": "true"},
                       "cards": [{"id": "a", "task": "do a"}]}, handle)
        self.state_path = os.path.join(self.tmp.name, "state.json")

    def write_snapshot(self, state, **kwargs):
        path = os.path.join(self.tmp.name, "snapshot.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(snapshot(state, **kwargs), handle)
        return path

    def args(self, **overrides):
        values = {"graph": self.graph, "prompt": None, "task_file": None,
                  "verify": None, "verify_evalid": False,
                  "no_worktree": False, "card_type": None,
                  "backends_file": None, "dry_run": True,
                  "backend": None, "guardian_snapshot": None,
                  "guardian_subject": None,
                  "guardian_state": self.state_path,
                  "guardian_policy": None, "skip_guardian": False}
        values.update(overrides)
        return argparse.Namespace(**values)

    def dry_run(self, **overrides):
        out = io.StringIO()
        with redirect_stdout(out):
            xs.cmd_run_graph(self.args(**overrides), xs.load_policy(),
                             custom_backends=[])
        return json.loads(out.getvalue())

    def test_dry_run_without_flags_has_no_guardian_record(self):
        out = self.dry_run()
        self.assertTrue(out["ok"])
        self.assertNotIn("guardian_gate", out)

    def test_dry_run_ok_shows_allow_without_persisting(self):
        out = self.dry_run(
            guardian_snapshot=self.write_snapshot("ok"),
            guardian_subject="lane:lane-1")
        self.assertTrue(out["ok"])
        self.assertEqual(out["guardian_gate"]["decision"], "allow")
        self.assertTrue(out["guardian_gate"]["dry_run"])
        self.assertFalse(os.path.exists(self.state_path))

    def test_dry_run_drained_fails_loud_without_persisting(self):
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(ValueError):
            xs.cmd_run_graph(
                self.args(guardian_snapshot=self.write_snapshot("drained"),
                          guardian_subject="lane:lane-1"),
                xs.load_policy(), custom_backends=[])
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["guardian_gate"]["decision"], "pause_new")
        self.assertFalse(os.path.exists(self.state_path))

    def test_dry_run_expired_fails_loud_relaxed_policy_allows(self):
        # M52 slice 2 (#370): graph entry honours freshness + policy.
        expired = self.write_snapshot(
            "ok", generated_at=time.time() - 3600.0)
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(ValueError):
            xs.cmd_run_graph(
                self.args(guardian_snapshot=expired,
                          guardian_subject="lane:lane-1"),
                xs.load_policy(), custom_backends=[])
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["guardian_gate"]["decision"], "pause_new")
        self.assertEqual(payload["guardian_gate"]["snapshot_freshness"],
                         "stale")
        self.assertFalse(os.path.exists(self.state_path))
        policy_path = os.path.join(self.tmp.name, "policy.json")
        with open(policy_path, "w", encoding="utf-8") as handle:
            json.dump({"max_snapshot_age_seconds": 7200}, handle)
        out = self.dry_run(guardian_snapshot=expired,
                           guardian_subject="lane:lane-1",
                           guardian_policy=policy_path)
        self.assertTrue(out["ok"])
        self.assertEqual(out["guardian_gate"]["decision"], "allow")
        self.assertEqual(
            out["guardian_gate"]["max_snapshot_age_seconds"], 7200)
        self.assertFalse(os.path.exists(self.state_path))


if __name__ == "__main__":
    unittest.main()
