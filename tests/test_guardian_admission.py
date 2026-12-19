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


class SnapshotFreshnessTest(unittest.TestCase):
    """M52 slice 1: expired snapshots fail closed (#367)."""

    def test_fresh_ok_allows_with_age_fields(self):
        decision, _ = ga.decide(snapshot("ok", 1000.0), "lane:lane-1",
                                now=1100.0)
        self.assertEqual(decision["decision"], "allow")
        self.assertEqual(decision["snapshot_freshness"], "fresh")
        self.assertEqual(decision["snapshot_age_seconds"], 100.0)
        self.assertEqual(decision["max_snapshot_age_seconds"], 300)
        self.assertEqual(decision["effective_state"], "ok")
        self.assertEqual(decision["snapshot_state"], "ok")

    def test_age_at_limit_is_fresh_over_limit_pauses(self):
        at, _ = ga.decide(snapshot("ok", 1000.0), "lane:lane-1",
                          now=1300.0)
        self.assertEqual(at["decision"], "allow")
        over, _ = ga.decide(snapshot("ok", 1000.0), "lane:lane-1",
                            now=1300.5)
        self.assertEqual(over["decision"], "pause_new")
        self.assertEqual(over["snapshot_freshness"], "stale")
        self.assertEqual(over["effective_state"], "stale")
        # Original state preserved for audit.
        self.assertEqual(over["snapshot_state"], "ok")
        self.assertEqual(over["underlying_state"], "ok")
        self.assertTrue(any(r.startswith("snapshot_stale")
                            for r in over["reasons"]))

    def test_missing_or_unparseable_generated_at_never_allows(self):
        for generated in (None, "not-a-time", True, float("nan"),
                          float("inf"), {}, []):
            snap = snapshot("ok", 1000.0)
            if generated is None:
                del snap["generated_at"]
            else:
                snap["generated_at"] = generated
            decision, _ = ga.decide(snap, "lane:lane-1", now=1000.0)
            self.assertEqual(decision["decision"], "pause_new", generated)
            self.assertIn(decision["snapshot_freshness"],
                          ("missing", "invalid"))
            self.assertIsNone(decision["snapshot_age_seconds"])
            self.assertEqual(decision["effective_state"], "stale")

    def test_future_timestamp_beyond_skew_pauses_within_skew_ok(self):
        within, _ = ga.decide(snapshot("ok", 1060.0), "lane:lane-1",
                              now=1000.0)
        self.assertEqual(within["decision"], "allow")
        self.assertEqual(within["snapshot_age_seconds"], -60.0)
        beyond, _ = ga.decide(snapshot("ok", 1060.5), "lane:lane-1",
                              now=1000.0)
        self.assertEqual(beyond["decision"], "pause_new")
        self.assertEqual(beyond["snapshot_freshness"], "future")
        self.assertTrue(any(r.startswith("snapshot_future")
                            for r in beyond["reasons"]))

    def test_same_snapshot_idempotent_only_while_fresh(self):
        snap = snapshot("ok", 1000.0)
        first, state = ga.decide(snap, "lane:lane-1", now=1000.0)
        again, state = ga.decide(snap, "lane:lane-1", state=state,
                                 now=1200.0)
        self.assertEqual(first, again)
        # Crossing the age limit must re-decide, not replay the allow.
        crossed, state = ga.decide(snap, "lane:lane-1", state=state,
                                   now=1400.0)
        self.assertEqual(crossed["decision"], "pause_new")
        self.assertEqual(crossed["snapshot_freshness"], "stale")

    def test_same_timestamp_state_change_redecides(self):
        # Coarse clocks can stamp two different snapshots with the
        # same generated_at; idempotency must not replay an allow
        # when the subject state changed (e.g. ok -> drained).
        first, state = ga.decide(snapshot("ok", 1000.0), "lane:lane-1",
                                 now=1000.0)
        self.assertEqual(first["decision"], "allow")
        second, _ = ga.decide(
            snapshot("drained", 1000.0, drains=["lane:lane-1"]),
            "lane:lane-1", state=state, now=1000.0)
        self.assertEqual(second["decision"], "pause_new")
        self.assertEqual(second["snapshot_state"], "drained")

    def test_repeated_expired_decide_no_transition_storm(self):
        snap = snapshot("ok", 1000.0)
        state = None
        decisions = []
        for now in (1400.0, 1500.0, 1600.0, 1700.0):
            decision, state = ga.decide(snap, "lane:lane-1", state=state,
                                        now=now)
            decisions.append(decision)
        self.assertEqual([d["decision"] for d in decisions],
                         ["pause_new"] * 4)
        entry = state["subjects"]["lane:lane-1"]
        self.assertEqual(len(entry["transitions"]), 1)
        self.assertEqual(decisions[-1]["consecutive_bad"],
                         decisions[0]["consecutive_bad"])
        self.assertEqual(decisions[-1]["transitions_in_window"], 1)

    def test_repeated_missing_timestamp_bounded(self):
        snap = snapshot("ok", 1000.0)
        del snap["generated_at"]
        state = None
        for now in (1000.0, 1100.0, 1200.0):
            decision, state = ga.decide(snap, "lane:lane-1", state=state,
                                        now=now)
        self.assertEqual(decision["decision"], "pause_new")
        entry = state["subjects"]["lane:lane-1"]
        self.assertLessEqual(len(entry["transitions"]), 1)
        self.assertEqual(decision["consecutive_bad"], 1)

    def test_fresh_snapshot_recovers_via_threshold_and_cooldown(self):
        policy = {"good_threshold": 2, "cooldown_seconds": 60}
        snap = snapshot("ok", 1000.0)
        decision, state = ga.decide(snap, "lane:lane-1", policy=policy,
                                    now=1400.0)
        self.assertEqual(decision["decision"], "pause_new")
        # Fresh ok snapshots: first below good_threshold, second meets
        # it but cooldown (until 1460) still holds, third releases.
        seq = [(1420.0, "pause_new"), (1440.0, "pause_new"),
               (1470.0, "allow")]
        for ts, expected in seq:
            decision, state = ga.decide(snapshot("ok", ts), "lane:lane-1",
                                        state=state, policy=policy,
                                        now=ts)
            self.assertEqual(decision["decision"], expected, ts)
        self.assertEqual(decision["snapshot_freshness"], "fresh")

    def test_policy_clamp_disable_and_illegal(self):
        # Explicit disable: 0 or null. Old ok then allows (documented
        # opt-out), but hard states still pause.
        for policy in ({"max_snapshot_age_seconds": 0},
                        {"max_snapshot_age_seconds": None}):
            decision, _ = ga.decide(snapshot("ok", 1000.0), "lane:lane-1",
                                    policy=policy, now=99999.0)
            self.assertEqual(decision["decision"], "allow", policy)
            self.assertEqual(decision["snapshot_freshness"], "disabled")
            self.assertIsNone(decision["max_snapshot_age_seconds"])
            down, _ = ga.decide(snapshot("down", 1000.0), "lane:lane-1",
                                policy=policy, now=99999.0)
            self.assertEqual(down["decision"], "pause_new", policy)
        # Illegal values fall back to the 300s default.
        for bad in (-5, "soon", True, float("nan")):
            decision, _ = ga.decide(snapshot("ok", 1000.0), "lane:lane-1",
                                    policy={"max_snapshot_age_seconds": bad},
                                    now=1400.0)
            self.assertEqual(decision["decision"], "pause_new", bad)
            self.assertEqual(decision["max_snapshot_age_seconds"], 300)
        # Oversized values are clamped to the bound, not honoured raw.
        decision, _ = ga.decide(
            snapshot("ok", 1000.0), "lane:lane-1",
            policy={"max_snapshot_age_seconds": 10 ** 12}, now=1000.0)
        self.assertEqual(decision["max_snapshot_age_seconds"], 86400 * 7)
        # A tighter configured limit is honoured.
        decision, _ = ga.decide(
            snapshot("ok", 1000.0), "lane:lane-1",
            policy={"max_snapshot_age_seconds": 30}, now=1031.0)
        self.assertEqual(decision["decision"], "pause_new")
        self.assertEqual(decision["max_snapshot_age_seconds"], 30)

    def test_freshness_pause_not_bypassed_by_soft_policy_or_budget(self):
        # pause_states excluding stale must not allow an expired ok.
        decision, _ = ga.decide(snapshot("ok", 1000.0), "lane:lane-1",
                                policy={"pause_states": []}, now=1400.0)
        self.assertEqual(decision["decision"], "pause_new")
        # Exhausted transition budget must not hold an allow either.
        policy = {"bad_threshold": 1, "good_threshold": 1,
                  "cooldown_seconds": 0, "budget_max_transitions": 2,
                  "budget_window_seconds": 3600}
        state = None
        for snap_state, ts in (("degraded", 1000.0), ("ok", 1060.0)):
            _, state = ga.decide(snapshot(snap_state, ts), "lane:lane-1",
                                 state=state, policy=policy, now=ts)
        decision, _ = ga.decide(snapshot("ok", 1060.0), "lane:lane-1",
                                state=state, policy=policy, now=2000.0)
        self.assertEqual(decision["decision"], "pause_new")
        self.assertEqual(decision["snapshot_freshness"], "stale")

    def test_hard_states_unchanged_and_drain_never_cleared(self):
        for snap_state in ("down", "drained"):
            snap = snapshot(snap_state, 1000.0, drains=["lane:lane-1"])
            decision, state = ga.decide(snap, "lane:lane-1", now=99999.0)
            self.assertEqual(decision["decision"], "pause_new", snap_state)
            self.assertEqual(decision["effective_state"], snap_state)
            self.assertNotIn("drains", json.dumps(state))
        # Fresh drained snapshot still pauses immediately.
        decision, _ = ga.decide(
            snapshot("drained", 1000.0, drains=["lane:lane-1"]),
            "lane:lane-1", now=1000.0)
        self.assertEqual(decision["decision"], "pause_new")
        self.assertEqual(decision["snapshot_freshness"], "fresh")


if __name__ == "__main__":
    unittest.main()
