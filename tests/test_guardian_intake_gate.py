"""M46 slice 1 (#337): guardian admission gate for intake dispatch.

M44 gated single `run`, M45 batch/graph/fleet exec; the automatic
intake entry points (intake_dispatch / intake_dispatch_batch /
intake_dispatch_fleet) still dispatched unchecked, so a drained /
pause_new subject kept accepting Mandates. policy.dispatch.guardian
(optional; absent = ungated, byte-identical) wires the exact M44
decision (apply_guardian_gate) into all three modes before any
Assignment exists: blocked = no exec, no reroute, no caps consumed,
record on the intake ledger + Ticket/Decision; skip=true is the
explicit recorded bypass; a manual drain is never cleared here.

Run: python3 -m unittest tests.test_guardian_intake_gate
"""
import copy
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest
from unittest import mock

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


def trig(trigger_id, number=1):
    return {"id": trigger_id, "source": "github",
            "thread": {"repo": "surlymochan/swrm", "kind": "issue",
                       "number": number},
            "author": "surlymochan", "author_is_bot": False,
            "body": "@openswarm fix the flaky test in fleet dispatch",
            "created_at": "2026-12-16T01:00:00Z"}


class IntakeGuardianBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="openswarm-m46s1-")
        self.addCleanup(self.tmp.cleanup)
        self.data = pathlib.Path(self.tmp.name) / "data"
        self.data.mkdir()
        patcher = mock.patch.object(xs, "DATA", str(self.data))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.state_path = str(pathlib.Path(self.tmp.name) / "gstate.json")
        self._seq = 0

    def write_snapshot(self, state, name="snapshot.json", **kwargs):
        path = pathlib.Path(self.tmp.name) / name
        path.write_text(json.dumps(snapshot(state, **kwargs)))
        return str(path)

    def policy(self, mode="run", guardian="drained", **overrides):
        # Each scenario gets its own snapshot timestamp + admission
        # state file: M43 decisions are idempotent per snapshot, so
        # reusing either would replay the previous scenario's verdict.
        self._seq += 1
        generated_at = time.time() - 100.0 + self._seq
        state_path = str(pathlib.Path(self.tmp.name)
                         / f"gstate-{self._seq}.json")
        self.state_path = state_path
        policy = xs.default_intake_policy()
        policy["accept_mode"] = "on"
        dispatch = {"mode": mode}
        if guardian == "drained":
            dispatch["guardian"] = {
                "snapshot": self.write_snapshot(
                    "drained", generated_at=generated_at,
                    drains=["lane:lane-1"]),
                "subject": "lane:lane-1", "state": state_path}
        elif guardian == "ok":
            dispatch["guardian"] = {
                "snapshot": self.write_snapshot(
                    "ok", generated_at=generated_at),
                "subject": "lane:lane-1", "state": state_path}
        elif guardian == "bypass":
            dispatch["guardian"] = {
                "snapshot": self.write_snapshot(
                    "drained", generated_at=generated_at,
                    drains=["lane:lane-1"]),
                "subject": "lane:lane-1", "state": state_path,
                "skip": True}
        elif guardian in ("expired", "expired_relaxed", "tightened"):
            # M52 slice 2 (#370): freshness + custom policy at intake.
            age = 60.0 if guardian == "tightened" else 3600.0
            cfg = {"snapshot": self.write_snapshot(
                       "ok", generated_at=time.time() - age),
                   "subject": "lane:lane-1", "state": state_path}
            if guardian != "expired":
                max_age = 30 if guardian == "tightened" else 7200
                policy_path = pathlib.Path(self.tmp.name) / (
                    "gpolicy-%d.json" % self._seq)
                policy_path.write_text(json.dumps(
                    {"max_snapshot_age_seconds": max_age}))
                cfg["policy"] = str(policy_path)
            dispatch["guardian"] = cfg
        elif guardian is not None:
            dispatch["guardian"] = guardian
        policy["dispatch"] = dispatch
        policy.update(overrides)
        return policy

    def seed_ticket(self, trigger):
        decision = {"decision": "accept", "strength": "explicit",
                    "rules": ["admission:listed_mentioned:explicit"],
                    "policy_version": 1}
        ticket = xs.new_intake_ticket(trigger, decision)
        mandate = xs.new_intake_mandate(ticket, trigger, decision)
        state = xs.load_intake_state(str(self.data))
        state["tickets"].append(ticket)
        state["mandates"].append(mandate)
        xs.save_intake_state(state, str(self.data))
        return ticket, decision

    def ledger(self, kind=None):
        return xs.intake_ledger_entries(str(self.data), kind=kind)

    def state(self):
        return xs.load_intake_state(str(self.data))

    def runner(self, mode):
        calls = []

        def run_runner(ticket, trigger, decision, policy, data_dir, cwd):
            calls.append(ticket["id"])
            return {"run_id": "run-1", "status": "done",
                    "result": {"id": "run-1", "status": "done"}}

        def batch_runner(ticket, trigger, decision, policy, data_dir,
                         cards_dir, cwd):
            calls.append(ticket["id"])
            return {"batch_id": "batch-1", "status": "finished",
                    "summary": {"id": "batch-1", "state": "finished",
                                "cards": []}}

        def fleet_runner(ticket, trigger, decision, policy, data_dir,
                         cards_dir, cwd):
            calls.append(ticket["id"])
            return {"fleet_id": "fleet-1", "status": "finished",
                    "summary": {"id": "fleet-1", "state": "finished",
                                "cards": []}}

        fn = {"run": run_runner, "batch": batch_runner,
              "fleet": fleet_runner}[mode]
        fn.calls = calls
        return fn

    def dispatch(self, mode, ticket, trigger, decision, policy, runner):
        kw = {"policy": policy, "data_dir": str(self.data)}
        if mode == "run":
            return xs.intake_dispatch(ticket, trigger, decision,
                                      dispatch_runner=runner, **kw)
        if mode == "batch":
            return xs.intake_dispatch_batch(ticket, trigger, decision,
                                            batch_runner=runner, **kw)
        return xs.intake_dispatch_fleet(ticket, trigger, decision,
                                        fleet_runner=runner, **kw)


class ValidationTests(IntakeGuardianBase):
    def test_unconfigured_is_none_and_valid(self):
        policy = xs.default_intake_policy()
        xs.validate_intake_policy(policy)
        self.assertIsNone(xs.intake_dispatch_config(policy)["guardian"])
        self.assertEqual(
            xs.intake_guardian_gate(policy, str(self.data)), (None, False))

    def test_valid_guardian_normalizes(self):
        policy = self.policy(guardian="ok")
        xs.validate_intake_policy(policy)
        cfg = xs.intake_dispatch_config(policy)["guardian"]
        self.assertEqual(cfg["subject"], "lane:lane-1")
        self.assertFalse(cfg["skip"])
        self.assertIsNone(cfg["policy"])

    def test_unknown_key_refused_loudly(self):
        policy = self.policy(guardian={"snapshot": "s.json",
                                       "subject": "lane:lane-1",
                                       "snaphot": "typo.json"})
        with self.assertRaisesRegex(ValueError, "unknown key"):
            xs.validate_intake_policy(policy)

    def test_bad_types_refused(self):
        for guardian in ("yes", ["snapshot"],
                         {"snapshot": 3}, {"subject": ""},
                         {"state": ["x"]}, {"policy": False},
                         {"skip": "true"}, {"skip": 1}):
            policy = self.policy(guardian=guardian)
            with self.assertRaises(ValueError, msg=repr(guardian)):
                xs.validate_intake_policy(policy)

    def test_gate_unit_states(self):
        record, blocked = xs.intake_guardian_gate(
            self.policy(guardian="ok"), str(self.data))
        self.assertFalse(blocked)
        self.assertEqual(record["decision"], "allow")
        self.assertEqual(record["source"],
                         "intake policy dispatch.guardian")

        record, blocked = xs.intake_guardian_gate(
            self.policy(guardian="drained"), str(self.data))
        self.assertTrue(blocked)
        self.assertEqual(record["decision"], "pause_new")
        self.assertEqual(record["snapshot_state"], "drained")

        record, blocked = xs.intake_guardian_gate(
            self.policy(guardian={"snapshot": "/nonexistent/s.json",
                                  "subject": "lane:lane-1",
                                  "state": self.state_path}),
            str(self.data))
        self.assertTrue(blocked)
        self.assertEqual(record["error_class"],
                         "guardian_snapshot_unreadable")

        record, blocked = xs.intake_guardian_gate(
            self.policy(guardian={"snapshot": self.write_snapshot("ok")}),
            str(self.data))
        self.assertTrue(blocked)
        self.assertEqual(record["error_class"], "guardian_usage_error")

        record, blocked = xs.intake_guardian_gate(
            self.policy(guardian="bypass"), str(self.data))
        self.assertFalse(blocked)
        self.assertEqual(record["decision"], "bypassed")
        self.assertIn("dispatch.guardian.skip=true", record["reason"])


class ThreeModeGateTests(IntakeGuardianBase):
    def test_blocked_all_modes_no_exec_no_assignment(self):
        for mode in ("run", "batch", "fleet"):
            with self.subTest(mode=mode):
                self.setUp()
                trigger = trig("t-blocked-" + mode)
                ticket, decision = self.seed_ticket(trigger)
                runner = self.runner(mode)
                outcome = self.dispatch(mode, ticket, trigger, decision,
                                        self.policy(mode=mode), runner)
                self.assertTrue(outcome["guardian_blocked"])
                self.assertEqual(outcome["status"], "blocked")
                self.assertIsNone(outcome["assignment"])
                self.assertEqual(runner.calls, [])
                self.assertEqual(self.state()["assignments"], [])
                blocked_entries = self.ledger("intake_guardian_gate_blocked")
                self.assertEqual(len(blocked_entries), 1)
                entry = blocked_entries[0]
                self.assertEqual(entry["ticket_id"], ticket["id"])
                self.assertEqual(entry["dispatch_mode"], mode)
                self.assertEqual(entry["guardian_gate"]["decision"],
                                 "pause_new")
                self.assertTrue(entry["guardian_gate"]["snapshot"])
                self.assertIn("guardian gate blocked", entry["reason"])
                # Ticket + Decision carry the same record.
                stored = self.state()["tickets"][0]
                self.assertEqual(stored["guardian_gate"]["decision"],
                                 "pause_new")
                self.assertEqual(decision["guardian_gate"]["decision"],
                                 "pause_new")
                # No dispatch ledger kinds at all.
                kinds = [e["kind"] for e in self.ledger()]
                self.assertNotIn("assignment_created", kinds)
                self.assertNotIn("dispatch_started", kinds)
                self.assertNotIn("batch_dispatch_started", kinds)
                self.assertNotIn("fleet_dispatch_started", kinds)

    def test_allow_all_modes_dispatches_and_records(self):
        for mode in ("run", "batch", "fleet"):
            with self.subTest(mode=mode):
                self.setUp()
                trigger = trig("t-allow-" + mode)
                ticket, decision = self.seed_ticket(trigger)
                runner = self.runner(mode)
                outcome = self.dispatch(
                    mode, ticket, trigger, decision,
                    self.policy(mode=mode, guardian="ok"), runner)
                self.assertEqual(runner.calls, [ticket["id"]])
                self.assertEqual(outcome["guardian_gate"]["decision"],
                                 "allow")
                self.assertEqual(len(self.state()["assignments"]), 1)
                entries = self.ledger("intake_guardian_gate")
                self.assertEqual(len(entries), 1)
                self.assertFalse(entries[0]["blocked"])
                stored = self.state()["tickets"][0]
                self.assertEqual(stored["guardian_gate"]["decision"],
                                 "allow")

    def test_bypass_all_modes_dispatches_and_records(self):
        for mode in ("run", "batch", "fleet"):
            with self.subTest(mode=mode):
                self.setUp()
                trigger = trig("t-bypass-" + mode)
                ticket, decision = self.seed_ticket(trigger)
                runner = self.runner(mode)
                outcome = self.dispatch(
                    mode, ticket, trigger, decision,
                    self.policy(mode=mode, guardian="bypass"), runner)
                self.assertEqual(runner.calls, [ticket["id"]])
                self.assertEqual(outcome["guardian_gate"]["decision"],
                                 "bypassed")
                entries = self.ledger("intake_guardian_gate")
                self.assertEqual(len(entries), 1)
                self.assertEqual(
                    entries[0]["guardian_gate"]["decision"], "bypassed")

    def test_unconfigured_all_modes_no_guardian_record(self):
        for mode in ("run", "batch", "fleet"):
            with self.subTest(mode=mode):
                self.setUp()
                trigger = trig("t-plain-" + mode)
                ticket, decision = self.seed_ticket(trigger)
                runner = self.runner(mode)
                outcome = self.dispatch(
                    mode, ticket, trigger, decision,
                    self.policy(mode=mode, guardian=None), runner)
                self.assertEqual(runner.calls, [ticket["id"]])
                self.assertNotIn("guardian_gate", outcome)
                self.assertNotIn("guardian_gate", decision)
                self.assertEqual(
                    [e for e in self.ledger()
                     if "guardian" in e["kind"]], [])
                self.assertNotIn("guardian_gate",
                                 self.state()["tickets"][0])

    def test_expired_blocks_all_modes_no_exec(self):
        for mode in ("run", "batch", "fleet"):
            with self.subTest(mode=mode):
                self.setUp()
                trigger = trig("t-expired-" + mode)
                ticket, decision = self.seed_ticket(trigger)
                runner = self.runner(mode)
                outcome = self.dispatch(
                    mode, ticket, trigger, decision,
                    self.policy(mode=mode, guardian="expired"), runner)
                self.assertTrue(outcome["guardian_blocked"])
                self.assertEqual(runner.calls, [])
                self.assertEqual(self.state()["assignments"], [])
                gate = outcome["guardian_gate"]
                self.assertEqual(gate["decision"], "pause_new")
                self.assertEqual(gate["snapshot_state"], "ok")
                self.assertEqual(gate["snapshot_freshness"], "stale")
                self.assertEqual(gate["max_snapshot_age_seconds"], 300)

    def test_relaxed_policy_allows_tightened_blocks(self):
        trigger = trig("t-relaxed")
        ticket, decision = self.seed_ticket(trigger)
        runner = self.runner("run")
        outcome = self.dispatch(
            "run", ticket, trigger, decision,
            self.policy(guardian="expired_relaxed"), runner)
        self.assertEqual(runner.calls, [ticket["id"]])
        self.assertEqual(outcome["guardian_gate"]["decision"], "allow")
        self.assertEqual(
            outcome["guardian_gate"]["max_snapshot_age_seconds"], 7200)

        self.setUp()
        trigger = trig("t-tightened")
        ticket, decision = self.seed_ticket(trigger)
        runner = self.runner("run")
        outcome = self.dispatch(
            "run", ticket, trigger, decision,
            self.policy(guardian="tightened"), runner)
        self.assertTrue(outcome["guardian_blocked"])
        self.assertEqual(runner.calls, [])
        self.assertEqual(outcome["guardian_gate"]["decision"], "pause_new")
        self.assertEqual(
            outcome["guardian_gate"]["snapshot_freshness"], "stale")
        self.assertEqual(
            outcome["guardian_gate"]["max_snapshot_age_seconds"], 30)

    def test_unreadable_snapshot_blocks(self):
        trigger = trig("t-unreadable")
        ticket, decision = self.seed_ticket(trigger)
        runner = self.runner("run")
        policy = self.policy(guardian={
            "snapshot": str(self.data / "missing.json"),
            "subject": "lane:lane-1", "state": self.state_path})
        outcome = self.dispatch("run", ticket, trigger, decision,
                                policy, runner)
        self.assertTrue(outcome["guardian_blocked"])
        self.assertEqual(outcome["guardian_gate"]["error_class"],
                         "guardian_snapshot_unreadable")
        self.assertEqual(runner.calls, [])

    def test_drain_never_cleared_and_blocks_again(self):
        trigger = trig("t-drain-1")
        ticket, decision = self.seed_ticket(trigger)
        policy = self.policy()
        snap_path = policy["dispatch"]["guardian"]["snapshot"]
        before = pathlib.Path(snap_path).read_text()
        outcome = self.dispatch("run", ticket, trigger, decision,
                                policy, self.runner("run"))
        self.assertTrue(outcome["guardian_blocked"])
        # Snapshot (with its drain) is untouched; a second Mandate on
        # another thread is still blocked by the same drain.
        self.assertEqual(pathlib.Path(snap_path).read_text(), before)
        trigger2 = trig("t-drain-2", number=2)
        ticket2, decision2 = self.seed_ticket(trigger2)
        outcome2 = self.dispatch("run", ticket2, trigger2, decision2,
                                 policy, self.runner("run"))
        self.assertTrue(outcome2["guardian_blocked"])


class CapsTests(IntakeGuardianBase):
    def test_blocked_dispatch_consumes_no_caps(self):
        caps = {"max_dispatches_per_thread": 1,
                "max_budget_minutes_per_thread": 10}
        trigger = trig("t-caps-blocked")
        ticket, decision = self.seed_ticket(trigger)
        policy = self.policy(caps=copy.deepcopy(caps))
        outcome = self.dispatch("run", ticket, trigger, decision,
                                policy, self.runner("run"))
        self.assertTrue(outcome["guardian_blocked"])
        ok, _reason, usage = xs.intake_caps_check(
            trigger["thread"], self.state(), policy, 10)
        self.assertTrue(ok)
        self.assertEqual(usage["dispatches"], 0)
        self.assertEqual(usage["budget_minutes"], 0)
        # The same thread can still spend its one dispatch afterwards.
        trigger2 = trig("t-caps-allow")
        ticket2, decision2 = self.seed_ticket(trigger2)
        allow_policy = self.policy(guardian="ok",
                                   caps=copy.deepcopy(caps))
        outcome2 = self.dispatch("run", ticket2, trigger2, decision2,
                                 allow_policy, self.runner("run"))
        self.assertEqual(outcome2["status"], "done")
        ok, _reason, usage = xs.intake_caps_check(
            trigger["thread"], self.state(), allow_policy, 10)
        self.assertFalse(ok)
        self.assertEqual(usage["dispatches"], 1)
        self.assertEqual(usage["budget_minutes"], 10)


class IngestWiringTests(IntakeGuardianBase):
    def ingest(self, mode, guardian, trigger_id="t-ingest"):
        policy = self.policy(mode=mode, guardian=guardian)
        runner = self.runner(mode)
        channel_calls = []

        def channel(repo, number, body):
            channel_calls.append((repo, number))
            return {"id": 1, "html_url": "https://example.invalid/1"}

        kw = {"policy": policy, "data_dir": str(self.data),
              "channel_poster": channel}
        kw[{"run": "dispatch_runner", "batch": "batch_runner",
            "fleet": "fleet_runner"}[mode]] = runner
        # Pin the shipped health gate off: this suite gates on the
        # guardian decision, not on this host's backend login state.
        with mock.patch.object(xs, "intake_health_gate_check",
                               return_value=(None, False)):
            result = xs.intake_ingest_trigger(trig(trigger_id), **kw)
        return result, runner, channel_calls

    def test_ingest_blocked_all_modes(self):
        for mode in ("run", "batch", "fleet"):
            with self.subTest(mode=mode):
                self.setUp()
                result, runner, channel_calls = self.ingest(
                    mode, "drained", "t-ingest-blocked-" + mode)
                self.assertFalse(result["dispatched"])
                self.assertTrue(result["guardian_blocked"])
                self.assertEqual(result["guardian_gate"]["decision"],
                                 "pause_new")
                self.assertEqual(
                    result["decision"]["guardian_gate"]["decision"],
                    "pause_new")
                self.assertIn("guardian gate blocked",
                              result["dispatch_note"])
                self.assertEqual(runner.calls, [])
                self.assertEqual(channel_calls, [])
                self.assertEqual(self.state()["assignments"], [])
                self.assertEqual(
                    len(self.ledger("intake_guardian_gate_blocked")), 1)
                stored = self.state()["tickets"][0]
                self.assertEqual(stored["guardian_gate"]["decision"],
                                 "pause_new")

    def test_ingest_allow_and_bypass_and_unconfigured(self):
        result, runner, _ = self.ingest("run", "ok", "t-ingest-ok")
        self.assertTrue(result["dispatched"])
        self.assertEqual(result["guardian_gate"]["decision"], "allow")
        self.assertEqual(len(runner.calls), 1)

        self.setUp()
        result, runner, _ = self.ingest("run", "bypass", "t-ingest-bypass")
        self.assertTrue(result["dispatched"])
        self.assertEqual(result["guardian_gate"]["decision"], "bypassed")

        self.setUp()
        result, runner, _ = self.ingest("run", None, "t-ingest-plain")
        self.assertTrue(result["dispatched"])
        self.assertNotIn("guardian_gate", result)
        self.assertEqual(
            [e for e in self.ledger() if "guardian" in e["kind"]], [])


if __name__ == "__main__":
    unittest.main()
