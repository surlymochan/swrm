"""M84 slice 1 tests: snapshot semantic corruption fail-closed (#528).

The snapshot admission decides from was trusted semantically: an
unrecognised subject state was neither hard, soft-bad nor good, so
decide() held the current decision (allow for a fresh subject);
duplicate ok-then-down entries resolved first-match; the snapshot
drains list was ignored when the subject entry existed. Every case
below paused only after the fix.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "bin"))

import guardian_admission as ga  # noqa: E402

NOW = 1000.0
SUBJECT = "lane:lane-1"


def entry(state="ok", kind="lane", subject_id="lane-1", **extra):
    base = {"kind": kind, "id": subject_id, "state": state,
            "observed_at": NOW, "reasons": ["fixture"]}
    base.update(extra)
    return base


def snap(subjects, drains=None, generated_at=NOW):
    snapshot = {"schema": "guardian-observe/1",
                "generated_at": generated_at, "subjects": subjects}
    if drains is not None:
        snapshot["drains"] = drains
    return snapshot


class MalformedStateTest(unittest.TestCase):
    def test_controls_unchanged(self):
        decision, _ = ga.decide(snap([entry("ok")], drains=[]),
                                SUBJECT, now=NOW)
        self.assertEqual(decision["decision"], "allow")
        decision, _ = ga.decide(snap([entry("down")], drains=[]),
                                SUBJECT, now=NOW)
        self.assertEqual(decision["decision"], "pause_new")

    def test_unrecognised_states_pause_immediately(self):
        for bad in ("banana", "Down", "ok ", "", 123, True, ["ok"],
                    {"s": "ok"}):
            decision, _ = ga.decide(snap([entry(bad)], drains=[]),
                                    SUBJECT, now=NOW)
            self.assertEqual(decision["decision"], "pause_new", bad)
            self.assertEqual(decision["snapshot_state"], "unknown", bad)
            self.assertTrue(any("snapshot_corrupt" in r
                                for r in decision["reasons"]), bad)

    def test_missing_state_pauses_immediately(self):
        broken = entry()
        del broken["state"]
        decision, _ = ga.decide(snap([broken], drains=[]), SUBJECT, now=NOW)
        self.assertEqual(decision["decision"], "pause_new")
        self.assertEqual(decision["snapshot_state"], "unknown")

    def test_policy_allow_with_warning_cannot_override(self):
        policy = {"pause_states": []}
        decision, _ = ga.decide(snap([entry("banana")], drains=[]),
                                SUBJECT, policy=policy, now=NOW)
        self.assertEqual(decision["decision"], "pause_new")

    def test_budget_cannot_hold_corrupt_pause(self):
        policy = {"bad_threshold": 1, "good_threshold": 1,
                  "cooldown_seconds": 0, "budget_max_transitions": 2,
                  "budget_window_seconds": 3600}
        state = None
        seq = [snap([entry("degraded")], drains=[], generated_at=NOW),
               snap([entry("ok")], drains=[], generated_at=NOW + 60),
               snap([entry("banana")], drains=[], generated_at=NOW + 120)]
        decisions = []
        for i, snapshot in enumerate(seq):
            decision, state = ga.decide(snapshot, SUBJECT, state=state,
                                        policy=policy, now=NOW + i * 60)
            decisions.append(decision["decision"])
        self.assertEqual(decisions, ["pause_new", "allow", "pause_new"])


class DuplicateEntryTest(unittest.TestCase):
    def test_duplicate_either_order_pauses(self):
        for subjects in ([entry("ok"), entry("down")],
                         [entry("down"), entry("ok")],
                         [entry("ok"), entry("ok")]):
            decision, _ = ga.decide(snap(subjects, drains=[]),
                                    SUBJECT, now=NOW)
            self.assertEqual(decision["decision"], "pause_new", subjects)
            self.assertTrue(any("duplicate" in r
                                for r in decision["reasons"]))

    def test_other_subject_duplicate_does_not_block(self):
        subjects = [entry("ok"),
                    entry("down", subject_id="lane-2"),
                    entry("ok", subject_id="lane-2")]
        decision, _ = ga.decide(snap(subjects, drains=[]), SUBJECT, now=NOW)
        self.assertEqual(decision["decision"], "allow")


class DrainsAuthoritativeTest(unittest.TestCase):
    def test_drains_list_overrides_ok_entry(self):
        decision, _ = ga.decide(snap([entry("ok")], drains=[SUBJECT]),
                                SUBJECT, now=NOW)
        self.assertEqual(decision["decision"], "pause_new")
        self.assertEqual(decision["snapshot_state"], "drained")

    def test_drains_for_other_subject_does_not_block(self):
        decision, _ = ga.decide(snap([entry("ok")], drains=["lane:lane-2"]),
                                SUBJECT, now=NOW)
        self.assertEqual(decision["decision"], "allow")

    def test_malformed_drains_pause(self):
        for drains in ("lane:lane-1", [123], [None], {"lane:lane-1": True},
                       42):
            decision, _ = ga.decide(snap([entry("ok")], drains=drains),
                                    SUBJECT, now=NOW)
            self.assertEqual(decision["decision"], "pause_new", drains)
            self.assertTrue(any("snapshot_corrupt" in r
                                for r in decision["reasons"]), drains)

    def test_down_entry_keeps_down_label_when_also_drained(self):
        decision, _ = ga.decide(snap([entry("down")], drains=[SUBJECT]),
                                SUBJECT, now=NOW)
        self.assertEqual(decision["decision"], "pause_new")
        self.assertEqual(decision["snapshot_state"], "down")

    def test_malformed_state_still_corrupt_when_drained(self):
        decision, _ = ga.decide(snap([entry("banana")], drains=[SUBJECT]),
                                SUBJECT, now=NOW)
        self.assertEqual(decision["decision"], "pause_new")
        self.assertTrue(any("snapshot_corrupt" in r
                            for r in decision["reasons"]))

    def test_absent_drains_field_is_legacy_no_drains(self):
        decision, _ = ga.decide(snap([entry("ok")]), SUBJECT, now=NOW)
        self.assertEqual(decision["decision"], "allow")


class SubjectsShapeTest(unittest.TestCase):
    def test_subjects_not_a_list_pauses_immediately(self):
        for subjects in ({"lane:lane-1": entry()}, "lane:lane-1", 42, None):
            decision, _ = ga.decide(snap(subjects, drains=[]),
                                    SUBJECT, now=NOW)
            self.assertEqual(decision["decision"], "pause_new", subjects)

    def test_non_string_kind_or_id_pauses(self):
        decision, _ = ga.decide(
            snap([entry("ok", subject_id=1)], drains=[]),
            "lane:1", now=NOW)
        self.assertEqual(decision["decision"], "pause_new")
        self.assertTrue(any("non-string" in r for r in decision["reasons"]))

    def test_absent_subject_keeps_hysteresis(self):
        # Genuinely absent: unknown soft state, first snapshot holds.
        decision, _ = ga.decide(
            snap([entry("ok", subject_id="lane-2")], drains=[]),
            SUBJECT, now=NOW)
        self.assertEqual(decision["decision"], "allow")
        self.assertEqual(decision["snapshot_state"], "unknown")

    def test_non_list_reasons_do_not_crash(self):
        decision, _ = ga.decide(
            snap([entry("ok", reasons=42)], drains=[]), SUBJECT, now=NOW)
        self.assertEqual(decision["decision"], "allow")


class CacheMaskingTest(unittest.TestCase):
    def test_cached_allow_never_masks_corrupt_same_stamp(self):
        policy = {"pause_states": []}
        decision, state = ga.decide(
            snap([entry("unknown")], drains=[]), SUBJECT,
            policy=policy, now=NOW)
        self.assertEqual(decision["decision"], "allow")
        decision, _ = ga.decide(
            snap([entry("banana")], drains=[]), SUBJECT, state=state,
            policy=policy, now=NOW)
        self.assertEqual(decision["decision"], "pause_new")

    def test_cached_allow_never_masks_drain_same_stamp(self):
        decision, state = ga.decide(snap([entry("ok")], drains=[]),
                                    SUBJECT, now=NOW)
        self.assertEqual(decision["decision"], "allow")
        decision, _ = ga.decide(snap([entry("ok")], drains=[SUBJECT]),
                                SUBJECT, state=state, now=NOW)
        self.assertEqual(decision["decision"], "pause_new")
        self.assertEqual(decision["snapshot_state"], "drained")

    def test_recovery_after_corrupt_needs_good_threshold(self):
        state = None
        seq = [snap([entry("banana")], drains=[], generated_at=NOW),
               snap([entry("ok")], drains=[], generated_at=NOW + 60),
               snap([entry("ok")], drains=[], generated_at=NOW + 400)]
        decisions = []
        for i, snapshot in enumerate(seq):
            decision, state = ga.decide(
                snapshot, SUBJECT, state=state,
                now=[NOW, NOW + 60, NOW + 400][i])
            decisions.append(decision["decision"])
        self.assertEqual(decisions, ["pause_new", "pause_new", "allow"])


class CliTest(unittest.TestCase):
    def test_cli_corrupt_snapshot_exits_3_pause(self):
        with tempfile.TemporaryDirectory() as tmp:
            snap_path = os.path.join(tmp, "snapshot.json")
            state_path = os.path.join(tmp, "state.json")
            with open(snap_path, "w", encoding="utf-8") as handle:
                json.dump(snap([entry("banana")], drains=[]), handle)
            proc = subprocess.run(
                [sys.executable,
                 os.path.join(os.path.dirname(__file__), "..", "bin",
                              "guardian_admission.py"),
                 "decide", "--snapshot", snap_path, "--subject", SUBJECT,
                 "--state", state_path, "--now", str(NOW)],
                capture_output=True, text=True)
            self.assertEqual(proc.returncode, 3, proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["decision"],
                             "pause_new")


if __name__ == "__main__":
    unittest.main()
