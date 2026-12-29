"""M85 slice 1 tests: admission policy corruption fail-loud (#533).

merge_policy used to silently filter/default malformed values,
widening admission vs operator intent: a capitalised pause_states
entry was dropped (degraded subject allowed), a string/zero/bool
bad_threshold fell back to the default, typo'd keys were skipped,
and a non-object policy silently became defaults. The recovery
planner policy already fails loud; admission now matches.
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
BIN = os.path.join(os.path.dirname(__file__), "..", "bin")


def snap(state="degraded"):
    return {"schema": "guardian-observe/1", "generated_at": NOW,
            "subjects": [{"kind": "lane", "id": "lane-1",
                          "state": state, "observed_at": NOW,
                          "reasons": ["fixture"]}]}


GOOD = {"pause_states": ["degraded", "unknown", "stale"],
        "bad_threshold": 1}


class ControlsUnchangedTest(unittest.TestCase):
    def test_no_policy_defaults(self):
        self.assertEqual(ga.merge_policy(None)["bad_threshold"], 2)
        decision, _ = ga.decide(snap("ok"), SUBJECT, now=NOW)
        self.assertEqual(decision["decision"], "allow")

    def test_good_policy_pauses(self):
        decision, _ = ga.decide(snap(), SUBJECT, policy=GOOD, now=NOW)
        self.assertEqual(decision["decision"], "pause_new")

    def test_explicit_empty_pause_states_still_allows(self):
        policy = {"pause_states": [], "bad_threshold": 1}
        decision, _ = ga.decide(snap(), SUBJECT, policy=policy, now=NOW)
        self.assertEqual(decision["decision"], "allow")

    def test_full_valid_policy_round_trips(self):
        policy = dict(GOOD, good_threshold=3, cooldown_seconds=60,
                      budget_max_transitions=4,
                      budget_window_seconds=1800,
                      max_snapshot_age_seconds=120,
                      max_clock_skew_seconds=30)
        merged = ga.merge_policy(policy)
        self.assertEqual(merged["good_threshold"], 3)
        self.assertEqual(merged["cooldown_seconds"], 60.0)
        self.assertEqual(merged["max_snapshot_age_seconds"], 120.0)

    def test_m52_illegal_snapshot_age_keeps_default(self):
        for bad in ("soon", -5, True):
            merged = ga.merge_policy({"max_snapshot_age_seconds": bad})
            self.assertEqual(merged["max_snapshot_age_seconds"], 300)

    def test_duplicate_pause_states_deduped(self):
        merged = ga.merge_policy(
            {"pause_states": ["degraded", "degraded"]})
        self.assertEqual(merged["pause_states"], ["degraded"])


class MalformedPolicyRaisesTest(unittest.TestCase):
    def assert_policy_error(self, policy):
        with self.assertRaises(ga.AdmissionPolicyError):
            ga.merge_policy(policy)
        with self.assertRaises(ValueError):
            ga.decide(snap(), SUBJECT, policy=policy, now=NOW)

    def test_non_object_policy(self):
        for bad in (["degraded"], "degraded", 42, True):
            self.assert_policy_error(bad)

    def test_unknown_key_typo(self):
        self.assert_policy_error({"bad_treshold": 1})
        self.assert_policy_error(dict(GOOD, pause_state=["degraded"]))

    def test_pause_states_malformed(self):
        for bad in ("degraded", ["Degraded"], ["degraded "], ["down"],
                    ["ok"], ["degraded", 123], [None], {"degraded": 1}):
            self.assert_policy_error(
                {"pause_states": bad, "bad_threshold": 1})

    def test_threshold_keys_malformed(self):
        for key in ("bad_threshold", "good_threshold",
                    "budget_max_transitions"):
            for bad in ("1", 0, -1, True, 1.5, 1001, None):
                self.assert_policy_error({key: bad})

    def test_duration_keys_malformed(self):
        for key in ("cooldown_seconds", "budget_window_seconds"):
            for bad in ("0", -5, True, None, float("inf"),
                        float("nan"), 86400 * 7 + 1):
                self.assert_policy_error({key: bad})

    def test_clock_skew_malformed(self):
        for bad in ("60", True, None, float("inf")):
            self.assert_policy_error({"max_clock_skew_seconds": bad})

    def test_clock_skew_numeric_still_clamps(self):
        merged = ga.merge_policy({"max_clock_skew_seconds": 10 ** 9})
        self.assertEqual(merged["max_clock_skew_seconds"],
                         ga.MAX_CLOCK_SKEW_BOUND)


class CliFailLoudTest(unittest.TestCase):
    def _run_admission(self, tmp, policy_doc):
        snap_path = os.path.join(tmp, "snapshot.json")
        state_path = os.path.join(tmp, "state.json")
        policy_path = os.path.join(tmp, "policy.json")
        with open(snap_path, "w", encoding="utf-8") as handle:
            json.dump(snap(), handle)
        with open(policy_path, "w", encoding="utf-8") as handle:
            json.dump(policy_doc, handle)
        proc = subprocess.run(
            [sys.executable,
             os.path.join(BIN, "guardian_admission.py"), "decide",
             "--snapshot", snap_path, "--subject", SUBJECT,
             "--state", state_path, "--policy", policy_path,
             "--now", str(NOW)],
            capture_output=True, text=True, timeout=60)
        return proc, state_path

    def test_corrupt_policy_exit2_state_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, state_path = self._run_admission(
                tmp, {"pause_states": ["Degraded"], "bad_threshold": 1})
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertIn("pause_states", proc.stderr)
            self.assertFalse(os.path.exists(state_path))

    def test_good_policy_cli_still_pauses(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, state_path = self._run_admission(tmp, GOOD)
            self.assertEqual(proc.returncode, 3, proc.stderr)
            self.assertTrue(os.path.exists(state_path))

    def test_cycle_corrupt_policy_config_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy_path = os.path.join(tmp, "policy.json")
            with open(policy_path, "w", encoding="utf-8") as handle:
                json.dump({"bad_treshold": 1}, handle)
            proc = subprocess.run(
                [sys.executable,
                 os.path.join(BIN, "guardian_cycle.py"),
                 "--state-dir", os.path.join(tmp, "state"),
                 "--subject", SUBJECT, "--once",
                 "--policy", policy_path],
                capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertIn("bad_treshold", proc.stderr)


if __name__ == "__main__":
    unittest.main()
