"""M47 slice 1 (#342): guardian recovery timeline + notification dedup.

Stages 1-5 write a durable guardian record at every gated entry point;
this aggregator turns those records into per-subject pause episodes and
deduped notifications without writing anything.

Run: python3 -m unittest tests.test_guardian_timeline
"""

import importlib.util
import json
import os
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_module():
    path = os.path.join(ROOT, "bin", "guardian_timeline.py")
    spec = importlib.util.spec_from_file_location("guardian_timeline", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gt = load_module()


def entry(subject="lane:lane-1", decision="pause_new", state="drained",
          ts=1000.0, freshness="__absent__", age=None, max_age=None,
          **flags):
    record = {"subject": subject, "decision": decision,
              "snapshot_state": state, "decided_at": ts}
    if freshness != "__absent__":
        record["snapshot_freshness"] = freshness
        record["snapshot_age_seconds"] = age
        record["max_snapshot_age_seconds"] = max_age
    row = {"id": "run-x", "ts": ts, "guardian_gate": record}
    row.update(flags)
    return row


class TimelineCase(unittest.TestCase):
    def ledger(self, rows):
        fd, path = tempfile.mkstemp(suffix=".jsonl")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(row if isinstance(row, str)
                             else json.dumps(row))
                handle.write("\n")
        self.addCleanup(os.unlink, path)
        return path

    def subject(self, timeline, name="lane:lane-1"):
        matches = [s for s in timeline["subjects"] if s["subject"] == name]
        self.assertEqual(len(matches), 1)
        return matches[0]


class TestDedup(TimelineCase):
    def test_storm_collapses_to_one_notification(self):
        rows = [entry(ts=1000.0 + i) for i in range(100)]
        timeline = gt.build_timeline([self.ledger(rows)])
        subject = self.subject(timeline)
        self.assertEqual(len(subject["notifications"]), 1)
        note = subject["notifications"][0]
        self.assertEqual(note["repeats"], 100)
        self.assertEqual(note["first_ts"], 1000.0)
        self.assertEqual(note["last_ts"], 1099.0)
        self.assertTrue(note["fingerprint"])
        self.assertEqual(subject["totals"]["pause_new"], 100)

    def test_state_change_breaks_dedup(self):
        rows = [entry(ts=1000.0), entry(ts=1010.0, state="down"),
                entry(ts=1020.0, state="down")]
        subject = self.subject(gt.build_timeline([self.ledger(rows)]))
        self.assertEqual(
            [(n["snapshot_state"], n["repeats"])
             for n in subject["notifications"]],
            [("drained", 1), ("down", 2)])


class TestEpisodes(TimelineCase):
    def test_closed_episode_duration_and_counts(self):
        rows = [entry(ts=1000.0),
                entry(ts=1100.0, decision="bypassed", state=None),
                entry(ts=1200.0),
                entry(ts=1600.0, decision="allow", state="ok")]
        subject = self.subject(gt.build_timeline([self.ledger(rows)]))
        self.assertEqual(len(subject["pause_episodes"]), 1)
        episode = subject["pause_episodes"][0]
        self.assertFalse(episode["open"])
        self.assertEqual(episode["duration_seconds"], 600.0)
        self.assertEqual(episode["blocked"], 2)
        self.assertEqual(episode["bypassed"], 1)
        self.assertEqual(subject["current_decision"], "allow")

    def test_open_episode_never_silently_closed(self):
        rows = [entry(ts=1000.0), entry(ts=1100.0, decision="error",
                                        state=None)]
        subject = self.subject(gt.build_timeline([self.ledger(rows)]))
        episode = subject["pause_episodes"][0]
        self.assertTrue(episode["open"])
        self.assertIsNone(episode["ended_at"])
        self.assertIsNone(episode["duration_seconds"])
        self.assertEqual(subject["current_decision"], "pause_new")

    def test_error_does_not_open_episode(self):
        rows = [entry(ts=1000.0, decision="error", state=None)]
        subject = self.subject(gt.build_timeline([self.ledger(rows)]))
        self.assertEqual(subject["pause_episodes"], [])
        self.assertEqual(subject["totals"]["error"], 1)
        self.assertIsNone(subject["current_decision"])

    def test_two_episodes(self):
        rows = [entry(ts=1000.0),
                entry(ts=1100.0, decision="allow", state="ok"),
                entry(ts=2000.0, state="down")]
        subject = self.subject(gt.build_timeline([self.ledger(rows)]))
        self.assertEqual(len(subject["pause_episodes"]), 2)
        self.assertFalse(subject["pause_episodes"][0]["open"])
        self.assertTrue(subject["pause_episodes"][1]["open"])
        self.assertEqual(subject["pause_episodes"][1]["snapshot_states"],
                         ["down"])


class TestAttribution(TimelineCase):
    def test_entry_points(self):
        rows = [
            entry(ts=1000.0),
            entry(ts=1010.0, batch_guardian_gate=True),
            entry(ts=1020.0, fleet_guardian_gate=True),
            entry(ts=1030.0, kind="intake_guardian_gate_blocked"),
            entry(ts=1040.0, kind="intake_guardian_gate",
                  decision="allow", state="ok"),
        ]
        subject = self.subject(gt.build_timeline([self.ledger(rows)]))
        by_point = subject["by_entry_point"]
        self.assertEqual(by_point["run"]["pause_new"], 1)
        self.assertEqual(by_point["batch"]["pause_new"], 1)
        self.assertEqual(by_point["fleet"]["pause_new"], 1)
        self.assertEqual(by_point["intake"]["pause_new"], 1)
        self.assertEqual(by_point["intake"]["allow"], 1)

    def test_malformed_and_non_guardian_counted(self):
        rows = [entry(ts=1000.0), "{not json", {"id": "plain", "ts": 1},
                {"guardian_gate": {"decision": "bogus"}}, ""]
        timeline = gt.build_timeline([self.ledger(rows)])
        # M90: a guardian_gate record with a bogus decision is corrupt,
        # counted malformed -- no longer hidden as non_guardian.
        self.assertEqual(timeline["totals"]["malformed_lines"], 2)
        self.assertEqual(timeline["totals"]["corrupt_guardian_events"], 1)
        self.assertEqual(timeline["totals"]["guardian_events"], 1)
        self.assertEqual(timeline["inputs"][0]["non_guardian"], 1)

    def test_subject_filter_and_window(self):
        rows = [entry(ts=1000.0),
                entry(ts=2000.0, subject="lane:lane-2"),
                entry(ts=3000.0, decision="allow", state="ok")]
        timeline = gt.build_timeline([self.ledger(rows)],
                                     subject="lane:lane-1", until=2500.0)
        self.assertEqual([s["subject"] for s in timeline["subjects"]],
                         ["lane:lane-1"])
        self.assertEqual(timeline["totals"]["events_in_window"], 1)
        self.assertTrue(
            self.subject(timeline)["pause_episodes"][0]["open"])

    def test_state_wins_for_current_decision(self):
        rows = [entry(ts=1000.0, decision="allow", state="ok")]
        state = {"schema": "guardian-admission-state/1",
                 "subjects": {"lane:lane-1": {"decision": "pause_new"}}}
        subject = self.subject(gt.build_timeline([self.ledger(rows)],
                                                 state=state))
        self.assertEqual(subject["current_decision"], "pause_new")

    def test_multiple_ledgers_merge_in_time_order(self):
        first = self.ledger([entry(ts=2000.0, decision="allow",
                                   state="ok")])
        second = self.ledger([entry(ts=1000.0)])
        subject = self.subject(gt.build_timeline([first, second]))
        episode = subject["pause_episodes"][0]
        self.assertEqual(episode["duration_seconds"], 1000.0)


class TestFreshnessVisibility(TimelineCase):
    """M52 slice 2 (#370): freshness fields survive aggregation."""

    def test_notification_and_episode_carry_freshness(self):
        rows = [
            entry(ts=1000.0, state="ok", freshness="stale",
                  age=3600.0, max_age=300),
            entry(ts=1100.0, state="ok", freshness="stale",
                  age=3700.0, max_age=300),
            entry(ts=1200.0, decision="allow", state="ok",
                  freshness="fresh", age=5.0, max_age=300),
        ]
        subject = self.subject(gt.build_timeline([self.ledger(rows)]))
        notes = subject["notifications"]
        self.assertEqual(len(notes), 2)
        self.assertEqual(notes[0]["snapshot_freshness"], "stale")
        self.assertEqual(notes[0]["snapshot_age_seconds"], 3700.0)
        self.assertEqual(notes[0]["max_snapshot_age_seconds"], 300)
        self.assertEqual(notes[0]["repeats"], 2)
        self.assertEqual(notes[1]["snapshot_freshness"], "fresh")
        episode = subject["pause_episodes"][0]
        self.assertEqual(episode["snapshot_freshnesses"], ["stale"])
        self.assertEqual(episode["snapshot_age_seconds"], 3700.0)
        self.assertEqual(episode["max_snapshot_age_seconds"], [300])
        self.assertEqual(subject["latest_snapshot_freshness"], "fresh")
        self.assertEqual(subject["latest_snapshot_age_seconds"], 5.0)
        self.assertEqual(subject["latest_max_snapshot_age_seconds"], 300)

    def test_expired_pause_not_folded_with_down_pause(self):
        # Same decision + same snapshot_state, different freshness:
        # an expired-evidence pause and a fresh down pause are
        # different operator events and must not dedupe together.
        rows = [
            entry(ts=1000.0, state="down", freshness="stale",
                  age=3600.0, max_age=300),
            entry(ts=1100.0, state="down", freshness="fresh",
                  age=5.0, max_age=300),
            entry(ts=1200.0, state="down", freshness="fresh",
                  age=105.0, max_age=300),
        ]
        subject = self.subject(gt.build_timeline([self.ledger(rows)]))
        notes = subject["notifications"]
        self.assertEqual(
            [(n["snapshot_freshness"], n["repeats"]) for n in notes],
            [("stale", 1), ("fresh", 2)])
        self.assertNotEqual(notes[0]["fingerprint"],
                            notes[1]["fingerprint"])
        episode = subject["pause_episodes"][0]
        self.assertEqual(episode["snapshot_freshnesses"],
                         ["stale", "fresh"])

    def test_policy_change_breaks_dedup(self):
        rows = [
            entry(ts=1000.0, state="ok", freshness="stale",
                  age=3600.0, max_age=300),
            entry(ts=1100.0, state="ok", freshness="stale",
                  age=3700.0, max_age=1800),
        ]
        subject = self.subject(gt.build_timeline([self.ledger(rows)]))
        self.assertEqual(
            [n["max_snapshot_age_seconds"]
             for n in subject["notifications"]], [300, 1800])

    def test_legacy_records_without_freshness_are_null(self):
        rows = [entry(ts=1000.0), entry(ts=1100.0),
                entry(ts=1200.0, decision="allow", state="ok")]
        subject = self.subject(gt.build_timeline([self.ledger(rows)]))
        note = subject["notifications"][0]
        self.assertIsNone(note["snapshot_freshness"])
        self.assertIsNone(note["snapshot_age_seconds"])
        self.assertIsNone(note["max_snapshot_age_seconds"])
        self.assertEqual(note["repeats"], 2)
        episode = subject["pause_episodes"][0]
        self.assertEqual(episode["snapshot_freshnesses"], [])
        self.assertIsNone(episode["snapshot_age_seconds"])
        self.assertEqual(episode["max_snapshot_age_seconds"], [])
        self.assertIsNone(subject["latest_snapshot_freshness"])
        self.assertIsNone(subject["latest_snapshot_age_seconds"])
        self.assertIsNone(subject["latest_max_snapshot_age_seconds"])

    def test_malformed_freshness_values_are_counted_corrupt(self):
        # M90 contract narrowing: malformed freshness used to degrade
        # to nulls; a semantically corrupt guardian record is now
        # counted malformed and never trusted (see #557).
        row = entry(ts=1000.0, freshness=42, age="old", max_age=True)
        timeline = gt.build_timeline([self.ledger([row])])
        self.assertEqual(timeline["totals"]["guardian_events"], 0)
        self.assertEqual(timeline["totals"]["corrupt_guardian_events"], 1)
        self.assertEqual(timeline["subjects"], [])


class TestCli(TimelineCase):
    def test_unreadable_ledger_fails_loud(self):
        self.assertEqual(gt.main(["--ledger", "/nonexistent/x.jsonl"]), 2)

    def test_cli_happy_path(self):
        path = self.ledger([entry(ts=1000.0)])
        self.assertEqual(gt.main(["--ledger", path]), 0)


if __name__ == "__main__":
    unittest.main()
