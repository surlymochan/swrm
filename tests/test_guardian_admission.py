"""M43 slice 1 tests: guardian admission decisions (#322)."""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "bin"))

import guardian_admission as ga  # noqa: E402
import guardian_observe as go  # noqa: E402


def snapshot(state, generated_at, subject="lane:lane-1", drains=None):
    kind, _, subject_id = subject.partition(":")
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


class DecideTest(unittest.TestCase):
    def run_seq(self, states, policy=None, subject="lane:lane-1",
                start=1000.0, step=60.0):
        state = None
        decisions = []
        for i, snap_state in enumerate(states):
            decision, state = ga.decide(
                snapshot(snap_state, start + i * step, subject=subject),
                subject, state=state, policy=policy,
                now=start + i * step)
            decisions.append(decision)
        return decisions, state

    def test_ok_allows(self):
        decisions, _ = self.run_seq(["ok"])
        self.assertEqual(decisions[0]["decision"], "allow")

    def test_down_pauses_immediately(self):
        decisions, _ = self.run_seq(["down"])
        self.assertEqual(decisions[0]["decision"], "pause_new")

    def test_drained_pauses_and_never_cleared_by_decision(self):
        snap = snapshot("drained", 1000.0, drains=["lane:lane-1"])
        decision, state = ga.decide(snap, "lane:lane-1", now=1000.0)
        self.assertEqual(decision["decision"], "pause_new")
        # Decision state carries no drain-clearing side effect.
        self.assertNotIn("drains", json.dumps(state))

    def test_degraded_needs_hysteresis_then_pauses(self):
        decisions, _ = self.run_seq(["degraded", "degraded"])
        self.assertEqual(decisions[0]["decision"], "allow")
        self.assertEqual(decisions[1]["decision"], "pause_new")

    def test_unknown_and_stale_pause_by_default(self):
        for snap_state in ("unknown", "stale"):
            decisions, _ = self.run_seq([snap_state, snap_state])
            self.assertEqual(decisions[1]["decision"], "pause_new",
                             snap_state)

    def test_soft_state_allow_with_warning_only_by_policy(self):
        policy = {"pause_states": ["degraded"]}
        decisions, _ = self.run_seq(["unknown", "unknown"], policy=policy)
        self.assertEqual(decisions[1]["decision"], "allow")
        self.assertTrue(any("warning" in r
                            for r in decisions[1]["reasons"]))

    def test_hard_state_cannot_be_allowed_by_policy(self):
        policy = {"pause_states": []}
        decisions, _ = self.run_seq(["down"], policy=policy)
        self.assertEqual(decisions[0]["decision"], "pause_new")

    def test_missing_subject_pauses(self):
        snap = snapshot("ok", 1000.0, subject="lane:other")
        decision, _ = ga.decide(snap, "lane:lane-1", now=1000.0,
                                policy={"bad_threshold": 1})
        self.assertEqual(decision["decision"], "pause_new")
        self.assertEqual(decision["snapshot_state"], "unknown")

    def test_recovery_needs_good_threshold_and_cooldown(self):
        # Pause at t=1060 (cooldown until 1360); good snapshots at
        # 1120/1180 meet good_threshold but cooldown holds the pause;
        # next good at 1400 releases.
        state = None
        seq = [("degraded", 1000.0), ("degraded", 1060.0),
               ("ok", 1120.0), ("ok", 1180.0), ("ok", 1400.0)]
        decisions = []
        for snap_state, ts in seq:
            decision, state = ga.decide(snapshot(snap_state, ts),
                                        "lane:lane-1", state=state, now=ts)
            decisions.append(decision["decision"])
        self.assertEqual(decisions, ["allow", "pause_new", "pause_new",
                                     "pause_new", "allow"])

    def test_flapping_does_not_toggle(self):
        decisions, _ = self.run_seq(
            ["degraded", "ok", "degraded", "ok", "degraded", "ok"])
        self.assertEqual([d["decision"] for d in decisions],
                         ["allow"] * 6)

    def test_budget_holds_release_but_not_hard_pause(self):
        policy = {"bad_threshold": 1, "good_threshold": 1,
                  "cooldown_seconds": 0, "budget_max_transitions": 2,
                  "budget_window_seconds": 3600}
        # pause, allow (budget spent), soft pause held by budget,
        # hard down pause overrides budget.
        decisions, _ = self.run_seq(
            ["degraded", "ok", "degraded", "down"], policy=policy)
        self.assertEqual([d["decision"] for d in decisions],
                         ["pause_new", "allow", "allow", "pause_new"])

    def test_same_snapshot_idempotent(self):
        snap = snapshot("degraded", 1000.0)
        first, state = ga.decide(snap, "lane:lane-1", now=1000.0)
        second, state = ga.decide(snap, "lane:lane-1", state=state,
                                  now=1005.0)
        self.assertEqual(first, second)
        self.assertEqual(second["consecutive_bad"], 1)

    def test_state_persists_across_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            snap_path = os.path.join(tmp, "snapshot.json")
            state_path = os.path.join(tmp, "state.json")
            with open(snap_path, "w", encoding="utf-8") as handle:
                json.dump(snapshot("degraded", 1000.0), handle)
            first = ga.decide_and_persist(snap_path, "lane:lane-1",
                                          state_path, now=1000.0)
            self.assertEqual(first["decision"], "allow")
            with open(snap_path, "w", encoding="utf-8") as handle:
                json.dump(snapshot("degraded", 1060.0), handle)
            # Fresh call reads persisted counters (restart) and pauses.
            second = ga.decide_and_persist(snap_path, "lane:lane-1",
                                           state_path, now=1060.0)
            self.assertEqual(second["decision"], "pause_new")
            with open(state_path, encoding="utf-8") as handle:
                persisted = json.load(handle)
            self.assertEqual(persisted["schema"], ga.SCHEMA_STATE)

    def test_consumes_real_observe_snapshot(self):
        # End-to-end with stage 1: 429 provider + drained lane.
        snap = go.evaluate([
            {"kind": "provider", "id": "provider-a", "ts": 1000.0,
             "http_status": 429},
            {"kind": "lane", "id": "lane-1", "ts": 1000.0,
             "status": "running"},
        ], now=1000.0, drains=["lane:lane-1"])
        lane_decision, _ = ga.decide(snap, "lane:lane-1", now=1000.0)
        self.assertEqual(lane_decision["decision"], "pause_new")
        state = None
        for ts in (1000.0, 1060.0):
            snap["generated_at"] = ts
            decision, state = ga.decide(snap, "provider:provider-a",
                                        state=state, now=ts)
        self.assertEqual(decision["decision"], "pause_new")
        self.assertEqual(decision["snapshot_state"], "degraded")

    def test_cli_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            snap_path = os.path.join(tmp, "snapshot.json")
            state_path = os.path.join(tmp, "state.json")
            with open(snap_path, "w", encoding="utf-8") as handle:
                json.dump(snapshot("down", 1000.0), handle)
            rc = ga.main(["decide", "--snapshot", snap_path,
                          "--subject", "lane:lane-1",
                          "--state", state_path, "--now", "1000"])
            self.assertEqual(rc, 3)


if __name__ == "__main__":
    unittest.main()
