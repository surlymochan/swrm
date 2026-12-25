"""M55 slice 1 (#383): guardian failure fingerprint registry.

Run: python3 -m unittest tests.test_guardian_fingerprint
"""

import importlib.util
import json
import os
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_module():
    path = os.path.join(ROOT, "bin", "guardian_fingerprint.py")
    spec = importlib.util.spec_from_file_location(
        "guardian_fingerprint", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gf = load_module()


def decision(subject="lane:lane-1", decision="pause_new", state="down",
             reasons=("state down pauses new assignments immediately",)):
    return {
        "schema": "guardian-admission/1",
        "subject": subject,
        "decision": decision,
        "snapshot_state": state,
        "effective_state": state,
        "reasons": list(reasons),
    }


class FingerprintCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.registry_path = os.path.join(self.dir, "registry.json")
        self.decisions_path = os.path.join(self.dir, "decisions.json")

    def write_decisions(self, payload):
        with open(self.decisions_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)

    def run_scan(self, payload, now=1000.0):
        self.write_decisions(payload)
        return gf.scan_files(self.decisions_path, self.registry_path,
                             now=now)

    def registry(self):
        with open(self.registry_path, encoding="utf-8") as handle:
            return json.load(handle)

    def only_entry(self):
        entries = self.registry()["entries"]
        self.assertEqual(len(entries), 1)
        return next(iter(entries.values()))


class TestRegistration(FingerprintCase):
    def test_first_pause_registers_unresolved_episode_1(self):
        summary = self.run_scan([decision()], now=1000.0)
        self.assertEqual(summary["counts"]["new"], 1)
        self.assertEqual(summary["counts"]["repeat"], 0)
        self.assertEqual(summary["counts"]["unresolved_total"], 1)
        entry = self.only_entry()
        self.assertEqual(entry["subject"], "lane:lane-1")
        self.assertEqual(entry["state"], "down")
        self.assertEqual(entry["status"], "unresolved")
        self.assertEqual(entry["episode"], 1)
        self.assertEqual(entry["seen_count"], 1)
        self.assertEqual(entry["first_seen"], 1000.0)
        self.assertEqual(entry["last_seen"], 1000.0)
        self.assertIsNone(entry["resolved_at"])
        self.assertEqual(entry["diagnosis"]["status"], "skipped")
        self.assertEqual(summary["new"], [entry["fingerprint"]])

    def test_repeat_poll_counts_without_new_entry(self):
        self.run_scan([decision()], now=1000.0)
        summary = self.run_scan([decision()], now=1060.0)
        self.assertEqual(summary["counts"]["new"], 0)
        self.assertEqual(summary["counts"]["repeat"], 1)
        entry = self.only_entry()
        self.assertEqual(entry["seen_count"], 2)
        self.assertEqual(entry["first_seen"], 1000.0)
        self.assertEqual(entry["last_seen"], 1060.0)
        self.assertEqual(entry["episode"], 1)

    def test_allow_never_registers(self):
        summary = self.run_scan(
            [decision(decision="allow", state="ok", reasons=())])
        self.assertEqual(summary["counts"]["new"], 0)
        self.assertEqual(self.registry()["entries"], {})

    def test_allow_resolves_unresolved_entry(self):
        self.run_scan([decision()], now=1000.0)
        summary = self.run_scan(
            [decision(decision="allow", state="ok", reasons=())],
            now=2000.0)
        self.assertEqual(summary["counts"]["resolved"], 1)
        self.assertEqual(summary["counts"]["unresolved_total"], 0)
        entry = self.only_entry()
        self.assertEqual(entry["status"], "resolved")
        self.assertEqual(entry["resolved_at"], 2000.0)
        self.assertEqual(summary["resolved"], [entry["fingerprint"]])

    def test_reappearance_after_resolved_starts_new_episode(self):
        self.run_scan([decision()], now=1000.0)
        self.run_scan([decision()], now=1060.0)
        self.run_scan([decision(decision="allow", state="ok",
                                 reasons=())], now=2000.0)
        summary = self.run_scan([decision()], now=3000.0)
        self.assertEqual(summary["counts"]["new"], 1)
        entry = self.only_entry()
        self.assertEqual(entry["episode"], 2)
        self.assertEqual(entry["status"], "unresolved")
        self.assertEqual(entry["seen_count"], 1)
        self.assertEqual(entry["first_seen"], 3000.0)
        self.assertIsNone(entry["resolved_at"])
        self.assertEqual(entry["diagnosis"]["status"], "skipped")

    def test_pause_and_allow_same_subject_pause_wins(self):
        self.run_scan([decision()], now=1000.0)
        summary = self.run_scan(
            [decision(),
             decision(decision="allow", state="ok", reasons=())],
            now=1060.0)
        self.assertEqual(summary["counts"]["resolved"], 0)
        self.assertEqual(summary["counts"]["repeat"], 1)
        self.assertEqual(self.only_entry()["status"], "unresolved")

    def test_distinct_subjects_and_states_distinct_fingerprints(self):
        summary = self.run_scan([
            decision(subject="lane:a"),
            decision(subject="lane:b"),
            decision(subject="lane:a", state="drained",
                     reasons=("state drained pauses",)),
        ])
        self.assertEqual(summary["counts"]["new"], 3)
        self.assertEqual(len(self.registry()["entries"]), 3)

    def test_single_decision_and_cycle_report_shapes(self):
        summary = self.run_scan(decision(), now=1000.0)
        self.assertEqual(summary["counts"]["new"], 1)
        cycle_report = {"schema": "guardian-cycle/1", "decisions": [{
            "subject": "lane:lane-1", "decision": "pause_new",
            "reason": "state down pauses new assignments immediately",
            "reasons": ["state down pauses new assignments immediately"],
            "snapshot_state": "down", "effective_state": "down",
        }]}
        summary = self.run_scan(cycle_report, now=1060.0)
        self.assertEqual(summary["counts"]["repeat"], 1)
        self.assertEqual(self.only_entry()["seen_count"], 2)


class TestFingerprintStability(FingerprintCase):
    def test_volatile_numbers_do_not_change_fingerprint(self):
        # Admission reasons embed ages/counts/thresholds that change
        # every poll; normalization collapses digit runs to '#'.
        first = gf.fingerprint_for(
            "lane:a", "stale",
            ["snapshot_stale: age 301s exceeds max 300; "
             "effective state stale"])
        second = gf.fingerprint_for(
            "lane:a", "stale",
            ["snapshot_stale: age 9999s exceeds max 300; "
             "effective state stale"])
        self.assertEqual(first, second)

    def test_case_and_whitespace_normalized(self):
        self.assertEqual(
            gf.fingerprint_for("lane:a", "down", "State  DOWN\npauses"),
            gf.fingerprint_for("lane:a", "down", "state down pauses"))

    def test_different_words_different_fingerprint(self):
        self.assertNotEqual(
            gf.fingerprint_for("lane:a", "down", "disk full"),
            gf.fingerprint_for("lane:a", "down", "cpu saturated"))

    def test_reason_detail_change_still_repeat_not_new(self):
        self.run_scan([decision(
            state="stale",
            reasons=("snapshot_stale: age 301s exceeds max 300",))],
            now=1000.0)
        summary = self.run_scan([decision(
            state="stale",
            reasons=("snapshot_stale: age 4321s exceeds max 300",))],
            now=1060.0)
        self.assertEqual(summary["counts"]["new"], 0)
        self.assertEqual(summary["counts"]["repeat"], 1)


class TestGuardrails(FingerprintCase):
    def test_corrupt_registry_fails_loud_and_is_not_overwritten(self):
        with open(self.registry_path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        self.write_decisions([decision()])
        with self.assertRaises(gf.RegistryError):
            gf.scan_files(self.decisions_path, self.registry_path,
                          now=1000.0)
        with open(self.registry_path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "{not json")

    def test_wrong_schema_registry_fails_loud(self):
        with open(self.registry_path, "w", encoding="utf-8") as handle:
            json.dump({"schema": "other/9", "entries": {}}, handle)
        self.write_decisions([decision()])
        with self.assertRaises(gf.RegistryError):
            gf.scan_files(self.decisions_path, self.registry_path,
                          now=1000.0)

    def test_malformed_entries_counted_and_skipped(self):
        summary = self.run_scan([
            decision(),
            "not-a-dict",
            {"decision": "pause_new"},               # no subject
            {"subject": "lane:x", "decision": "bogus"},
            {"subject": "", "decision": "pause_new"},
            42,
        ])
        self.assertEqual(summary["counts"]["new"], 1)
        self.assertEqual(summary["counts"]["malformed"], 5)
        self.assertEqual(summary["counts"]["decisions"], 1)

    def test_subject_cap_bounds_input(self):
        payload = [decision(subject="lane:s%d" % i)
                   for i in range(gf.MAX_SUBJECTS + 5)]
        summary = self.run_scan(payload)
        self.assertEqual(summary["counts"]["new"], gf.MAX_SUBJECTS)
        self.assertEqual(summary["counts"]["malformed"], 5)

    def test_long_fields_truncated(self):
        summary = self.run_scan([decision(
            subject="lane:" + "x" * 500,
            reasons=("r" * 5000,))])
        self.assertEqual(summary["counts"]["new"], 1)
        entry = self.only_entry()
        self.assertLessEqual(len(entry["subject"]), gf.MAX_SUBJECT_LEN)
        self.assertLessEqual(len(entry["reason"]), gf.MAX_REASON_LEN)

    def test_registry_survives_reload(self):
        self.run_scan([decision()], now=1000.0)
        registry = gf.load_registry(self.registry_path)
        self.assertEqual(len(registry["entries"]), 1)
        summary = gf.scan([decision()], registry, now=1060.0)
        self.assertEqual(summary["counts"]["repeat"], 1)


class TestCli(FingerprintCase):
    def test_cli_scan_exit_0_and_json_summary(self):
        import contextlib
        import io
        self.write_decisions([decision()])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = gf.main(["scan", "--decisions", self.decisions_path,
                          "--registry", self.registry_path,
                          "--now", "1000"])
        self.assertEqual(rc, 0)
        summary = json.loads(out.getvalue())
        self.assertEqual(summary["counts"]["new"], 1)
        self.assertEqual(summary["scanned_at"], 1000.0)

    def test_cli_corrupt_registry_exit_2(self):
        with open(self.registry_path, "w", encoding="utf-8") as handle:
            handle.write("garbage")
        self.write_decisions([decision()])
        rc = gf.main(["scan", "--decisions", self.decisions_path,
                      "--registry", self.registry_path])
        self.assertEqual(rc, 2)
        with open(self.registry_path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "garbage")

    def test_cli_missing_decisions_exit_2_no_registry_written(self):
        rc = gf.main(["scan", "--decisions",
                      os.path.join(self.dir, "absent.json"),
                      "--registry", self.registry_path])
        self.assertEqual(rc, 2)
        self.assertFalse(os.path.exists(self.registry_path))


class TestDiagnosisHookBoundedRetry(FingerprintCase):
    """M71 slice 1 (#463): opt-in bounded retry, M70 shape."""

    def plan_runner(self, plan):
        calls = []

        def runner(argv, context, timeout):
            calls.append((argv, context, timeout))
            code = plan[min(len(calls) - 1, len(plan) - 1)]
            if code == "timeout":
                import subprocess as sp
                raise sp.TimeoutExpired(argv, timeout, output=b"x")
            if code == "spawn":
                raise OSError("no such hook")
            return {"returncode": code, "output": "out"}
        return calls, runner

    def scan_retry(self, runner, now, max_attempts=3, retry_after=1):
        self.write_decisions([decision()])
        return gf.scan_files(
            self.decisions_path, self.registry_path, now=now,
            hook_argv=["/bin/hook"], hook_runner=runner,
            hook_max_attempts=max_attempts,
            hook_retry_after_scans=retry_after)

    def test_failed_then_success_retries_once_then_deduped(self):
        calls, runner = self.plan_runner([7, 0])
        summary = self.scan_retry(runner, 1000.0)
        self.assertEqual(summary["counts"]["diagnosis_failed"], 1)
        self.assertEqual(summary["counts"]["diagnosis_exhausted"], 0)
        diag = self.only_entry()["diagnosis"]
        self.assertEqual((diag["status"], diag["attempts"]),
                         ("failed", 1))
        summary = self.scan_retry(runner, 1060.0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(summary["counts"]["diagnosis_done"], 1)
        diag = self.only_entry()["diagnosis"]
        self.assertEqual((diag["status"], diag["attempts"],
                          diag["retry_in_scans"]), ("done", 2, 0))
        self.assertEqual(calls[0][1]["attempt"], 1)
        self.assertEqual(calls[1][1]["attempt"], 2)
        self.assertEqual(calls[1][1]["max_attempts"], 3)
        self.scan_retry(runner, 1120.0)
        self.assertEqual(len(calls), 2)  # success deduped

    def test_cooldown_two_waits_one_scan(self):
        calls, runner = self.plan_runner([7, 0])
        self.scan_retry(runner, 1000.0, retry_after=2)
        self.scan_retry(runner, 1060.0, retry_after=2)
        self.assertEqual(len(calls), 1)  # cooldown scan: no fire
        self.assertEqual(
            self.only_entry()["diagnosis"]["retry_in_scans"], 1)
        self.scan_retry(runner, 1120.0, retry_after=2)
        self.assertEqual(len(calls), 2)

    def test_exhausted_visible_and_never_refires(self):
        calls, runner = self.plan_runner([7])
        self.scan_retry(runner, 1000.0, max_attempts=2)
        summary = self.scan_retry(runner, 1060.0, max_attempts=2)
        self.assertEqual(len(calls), 2)
        self.assertEqual(summary["counts"]["diagnosis_exhausted"], 1)
        self.assertEqual(summary["diagnosis"][0]["status"],
                         "exhausted")
        diag = self.only_entry()["diagnosis"]
        self.assertEqual((diag["status"], diag["attempts"],
                          diag["exit_code"]), ("exhausted", 2, 7))
        summary = self.scan_retry(runner, 1120.0, max_attempts=2)
        self.assertEqual(len(calls), 2)
        self.assertEqual(summary["diagnosis"], [])

    def test_timeout_and_spawn_error_count_as_attempts(self):
        calls, runner = self.plan_runner(["timeout", "spawn", 0])
        self.scan_retry(runner, 1000.0)
        self.assertEqual(self.only_entry()["diagnosis"]["status"],
                         "timeout")
        self.scan_retry(runner, 1060.0)
        diag = self.only_entry()["diagnosis"]
        self.assertEqual((diag["status"], diag["attempts"]),
                         ("failed", 2))
        self.scan_retry(runner, 1120.0)
        self.assertEqual(self.only_entry()["diagnosis"]["status"],
                         "done")
        self.assertEqual(len(calls), 3)

    def test_default_unchanged_no_retry_no_new_fields(self):
        calls, runner = self.plan_runner([7, 0])
        self.write_decisions([decision()])
        summary = gf.scan_files(
            self.decisions_path, self.registry_path, now=1000.0,
            hook_argv=["/bin/hook"], hook_runner=runner)
        self.assertNotIn("diagnosis_exhausted", summary["counts"])
        self.assertNotIn("attempt", calls[0][1])
        diag = self.only_entry()["diagnosis"]
        self.assertNotIn("attempts", diag)
        self.assertNotIn("retry_in_scans", diag)
        self.write_decisions([decision()])
        gf.scan_files(self.decisions_path, self.registry_path,
                      now=1060.0, hook_argv=["/bin/hook"],
                      hook_runner=runner)
        self.assertEqual(len(calls), 1)

    def test_leftover_running_consumes_attempt_never_exceeds(self):
        # Crash mid-hook on the final attempt: running persisted
        # with attempts == max; restart marks exhausted, no fire.
        registry = gf.empty_registry()
        gf.scan([decision()], registry, now=1000.0)
        entry = next(iter(registry["entries"].values()))
        entry["diagnosis"] = {"status": "running", "ran_at": 1000.0,
                              "exit_code": None, "digest": None,
                              "attempts": 2, "retry_in_scans": 1}
        calls, runner = self.plan_runner([0])
        summary = gf.scan([decision()], registry, now=1060.0,
                          hook_argv=["/bin/hook"],
                          hook_runner=runner, hook_max_attempts=2,
                          hook_retry_after_scans=1)
        self.assertEqual(len(calls), 0)
        self.assertEqual(entry["diagnosis"]["status"], "exhausted")
        self.assertEqual(summary["counts"]["diagnosis_exhausted"], 1)
        # Crash with attempts left: interrupted attempt counted,
        # retry fires as attempt 2 of 3, not a free extra.
        entry["diagnosis"] = {"status": "running", "ran_at": 1000.0,
                              "exit_code": None, "digest": None,
                              "attempts": 1, "retry_in_scans": 1}
        gf.scan([decision()], registry, now=1120.0,
                hook_argv=["/bin/hook"], hook_runner=runner,
                hook_max_attempts=3, hook_retry_after_scans=1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]["attempt"], 2)
        self.assertEqual(entry["diagnosis"]["attempts"], 2)

    def test_legacy_failed_counts_as_one_attempt(self):
        registry = gf.empty_registry()
        gf.scan([decision()], registry, now=1000.0)
        entry = next(iter(registry["entries"].values()))
        entry["diagnosis"] = {"status": "failed", "ran_at": 1000.0,
                              "exit_code": 7, "digest": "x"}
        calls, runner = self.plan_runner([0])
        gf.scan([decision()], registry, now=1060.0,
                hook_argv=["/bin/hook"], hook_runner=runner,
                hook_max_attempts=2, hook_retry_after_scans=1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]["attempt"], 2)

    def test_config_errors(self):
        for kwargs in ({"hook_max_attempts": 3},
                       {"hook_retry_after_scans": 1,
                        "hook_argv": ["/bin/hook"]},
                       {"hook_max_attempts": 0,
                        "hook_argv": ["/bin/hook"]},
                       {"hook_max_attempts": True,
                        "hook_argv": ["/bin/hook"]},
                       {"hook_max_attempts": 2,
                        "hook_retry_after_scans": 0,
                        "hook_argv": ["/bin/hook"]}):
            with self.assertRaises(ValueError):
                gf.scan([decision()], gf.empty_registry(),
                        now=1000.0, **kwargs)

    def test_cli_retry_flags_and_config_exit_2(self):
        self.write_decisions([decision()])
        rc = gf.main(["scan", "--decisions", self.decisions_path,
                      "--registry", self.registry_path,
                      "--now", "1000",
                      "--diagnosis-hook-max-attempts", "3"])
        self.assertEqual(rc, 2)  # retry without hook
        rc = gf.main(["scan", "--decisions", self.decisions_path,
                      "--registry", self.registry_path,
                      "--now", "1000",
                      "--diagnosis-hook-retry-after-scans", "2"])
        self.assertEqual(rc, 2)  # cooldown without bound

    def test_malformed_attempts_in_registry_fails_loud(self):
        registry = gf.empty_registry()
        gf.scan([decision()], registry, now=1000.0)
        entry = next(iter(registry["entries"].values()))
        entry["diagnosis"] = {"status": "failed", "attempts": "x"}
        with open(self.registry_path, "w", encoding="utf-8") as fh:
            json.dump(registry, fh)
        with self.assertRaises(gf.RegistryError):
            gf.load_registry(self.registry_path)

if __name__ == "__main__":
    unittest.main()


class TestDiagnosisHook(FingerprintCase):
    """M55 slice 2 (#384): one-shot diagnosis hook."""

    def counting_hook(self, exit_code=0, output="diagnosed"):
        calls = []

        def runner(argv, context, timeout):
            calls.append((argv, context, timeout))
            return {"returncode": exit_code, "output": output}
        return calls, runner

    def scan_hook(self, payload, runner, now=1000.0, **kwargs):
        self.write_decisions(payload)
        return gf.scan_files(
            self.decisions_path, self.registry_path, now=now,
            hook_argv=kwargs.pop("hook_argv", ["/bin/hook"]),
            hook_runner=runner, **kwargs)

    def test_new_episode_runs_hook_once_repeat_never(self):
        calls, runner = self.counting_hook()
        summary = self.scan_hook([decision()], runner, now=1000.0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(summary["counts"]["diagnosis_done"], 1)
        entry = self.only_entry()
        self.assertEqual(entry["diagnosis"]["status"], "done")
        self.assertEqual(entry["diagnosis"]["exit_code"], 0)
        self.assertEqual(entry["diagnosis"]["ran_at"], 1000.0)
        self.assertTrue(entry["diagnosis"]["digest"])
        for now in (1060.0, 1120.0):
            summary = self.scan_hook([decision()], runner, now=now)
            self.assertEqual(summary["diagnosis"], [])
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.only_entry()["seen_count"], 3)

    def test_new_episode_after_resolved_runs_again_once(self):
        calls, runner = self.counting_hook()
        self.scan_hook([decision()], runner, now=1000.0)
        self.scan_hook([decision(decision="allow", state="ok",
                                 reasons=())], runner, now=2000.0)
        self.assertEqual(len(calls), 1)
        self.scan_hook([decision()], runner, now=3000.0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][1]["episode"], 2)
        self.scan_hook([decision()], runner, now=3060.0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.only_entry()["episode"], 2)

    def test_no_hook_skipped_zero_execution(self):
        summary = self.run_scan([decision()], now=1000.0)
        self.assertEqual(summary["counts"]["diagnosis_skipped"], 1)
        entry = self.only_entry()
        self.assertEqual(entry["diagnosis"]["status"], "skipped")
        self.assertIsNone(entry["diagnosis"]["ran_at"])
        # skipped is terminal for the episode even if a hook is
        # configured later.
        calls, runner = self.counting_hook()
        self.scan_hook([decision()], runner, now=1060.0)
        self.assertEqual(len(calls), 0)

    def test_pending_from_before_hook_configured_runs_once(self):
        registry = gf.empty_registry()
        gf.scan([decision()], registry, now=1000.0)
        # Simulate a slice-1 registry: diagnosis still pending.
        entry = next(iter(registry["entries"].values()))
        entry["diagnosis"] = {"status": "pending", "ran_at": None,
                              "exit_code": None, "digest": None}
        calls, runner = self.counting_hook()
        gf.scan([decision()], registry, now=1060.0,
                hook_argv=["/bin/hook"], hook_runner=runner)
        self.assertEqual(len(calls), 1)
        gf.scan([decision()], registry, now=1120.0,
                hook_argv=["/bin/hook"], hook_runner=runner)
        self.assertEqual(len(calls), 1)

    def test_hook_failure_recorded_no_retry_registry_persists(self):
        calls, runner = self.counting_hook(exit_code=7)
        summary = self.scan_hook([decision()], runner, now=1000.0)
        self.assertEqual(summary["counts"]["diagnosis_failed"], 1)
        entry = self.only_entry()  # registry persisted despite failure
        self.assertEqual(entry["diagnosis"]["status"], "failed")
        self.assertEqual(entry["diagnosis"]["exit_code"], 7)
        self.scan_hook([decision()], runner, now=1060.0)
        self.assertEqual(len(calls), 1)  # no retry storm

    def test_hook_timeout_recorded_no_retry(self):
        import subprocess as sp
        calls = []

        def runner(argv, context, timeout):
            calls.append(argv)
            raise sp.TimeoutExpired(argv, timeout, output=b"partial")
        summary = self.scan_hook([decision()], runner, now=1000.0)
        self.assertEqual(summary["counts"]["diagnosis_failed"], 1)
        entry = self.only_entry()
        self.assertEqual(entry["diagnosis"]["status"], "timeout")
        self.assertIsNone(entry["diagnosis"]["exit_code"])
        self.assertTrue(entry["diagnosis"]["digest"])
        self.scan_hook([decision()], runner, now=1060.0)
        self.assertEqual(len(calls), 1)

    def test_hook_spawn_error_recorded(self):
        def runner(argv, context, timeout):
            raise FileNotFoundError("no such hook")
        summary = self.scan_hook([decision()], runner, now=1000.0)
        self.assertEqual(summary["counts"]["diagnosis_failed"], 1)
        entry = self.only_entry()
        self.assertEqual(entry["diagnosis"]["status"], "failed")
        self.assertIn("FileNotFoundError", entry["diagnosis"]["error"])

    def test_output_truncated_only_digest_stored(self):
        calls, runner = self.counting_hook(output="x" * 50000)
        self.scan_hook([decision()], runner, now=1000.0)
        entry = self.only_entry()
        self.assertTrue(entry["diagnosis"]["output_truncated"])
        self.assertEqual(len(entry["diagnosis"]["digest"]), 64)
        with open(self.registry_path, encoding="utf-8") as handle:
            self.assertNotIn("xxxx", handle.read())

    def test_placeholders_substituted_inside_argv_elements(self):
        calls, runner = self.counting_hook()
        self.scan_hook(
            [decision()], runner, now=1000.0,
            hook_argv=["/bin/hook", "fp={fingerprint}",
                       "subject={subject}", "ep={episode}"])
        argv, context, _timeout = calls[0]
        entry = self.only_entry()
        self.assertEqual(argv[1], "fp=" + entry["fingerprint"])
        self.assertEqual(argv[2], "subject=lane:lane-1")
        self.assertEqual(argv[3], "ep=1")
        self.assertEqual(context["subject"], "lane:lane-1")
        self.assertEqual(context["state"], "down")

    def test_invalid_hook_config_rejected_before_write(self):
        self.write_decisions([decision()])
        for bad in ([], [""], [42], ["/bin/hook", "{bogus}"],
                    "not-a-list"):
            with self.assertRaises(ValueError):
                gf.scan_files(self.decisions_path, self.registry_path,
                              hook_argv=bad)
        self.assertFalse(os.path.exists(self.registry_path))
        with self.assertRaises(ValueError):
            gf.scan_files(self.decisions_path, self.registry_path,
                          hook_argv=["/bin/hook"], hook_timeout=0)
        with self.assertRaises(ValueError):
            gf.scan_files(self.decisions_path, self.registry_path,
                          hook_argv=["/bin/hook"],
                          hook_timeout=gf.MAX_HOOK_TIMEOUT_S + 1)

    def test_hook_runs_capped_per_scan_excess_stays_pending(self):
        calls, runner = self.counting_hook()
        payload = [decision(subject="lane:s%d" % i)
                   for i in range(gf.MAX_HOOK_RUNS_PER_SCAN + 3)]
        self.scan_hook(payload, runner, now=1000.0)
        self.assertEqual(len(calls), gf.MAX_HOOK_RUNS_PER_SCAN)
        entries = self.registry()["entries"].values()
        pending = [e for e in entries
                   if e["diagnosis"]["status"] == "pending"]
        self.assertEqual(len(pending), 3)
        # Next scan drains the pending remainder, still once each.
        self.scan_hook(payload, runner, now=1060.0)
        self.assertEqual(len(calls), gf.MAX_HOOK_RUNS_PER_SCAN + 3)

    def test_running_intent_persisted_before_hook_executes(self):
        observed = {}

        def runner(argv, context, timeout):
            with open(self.registry_path, encoding="utf-8") as handle:
                registry = json.load(handle)
            entry = next(iter(registry["entries"].values()))
            observed["status_during_hook"] = \
                entry["diagnosis"]["status"]
            return {"returncode": 0, "output": "ok"}
        self.scan_hook([decision()], runner, now=1000.0)
        self.assertEqual(observed["status_during_hook"], "running")
        self.assertEqual(self.only_entry()["diagnosis"]["status"],
                         "done")

    def test_real_subprocess_hook_via_cli(self):
        import contextlib
        import io
        import sys as _sys
        count_path = os.path.join(self.dir, "hook-count.txt")
        script = os.path.join(self.dir, "count_hook.py")
        with open(script, "w", encoding="utf-8") as handle:
            handle.write(
                "import sys\n"
                "sys.stdin.read()\n"
                "with open(%r, 'a') as fh:\n"
                "    fh.write('ran\\n')\n"
                "print('diagnosis output')\n" % count_path)
        hook_json = json.dumps([_sys.executable, script])
        self.write_decisions([decision()])
        for now in ("1000", "1060", "1120"):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = gf.main(["scan", "--decisions",
                              self.decisions_path, "--registry",
                              self.registry_path, "--now", now,
                              "--diagnosis-hook-json", hook_json])
            self.assertEqual(rc, 0)
        with open(count_path, encoding="utf-8") as handle:
            self.assertEqual(handle.read().count("ran"), 1)
        self.assertEqual(self.only_entry()["diagnosis"]["status"],
                         "done")

    def test_cli_invalid_hook_json_exit_2(self):
        self.write_decisions([decision()])
        rc = gf.main(["scan", "--decisions", self.decisions_path,
                      "--registry", self.registry_path,
                      "--diagnosis-hook-json", "{not json"])
        self.assertEqual(rc, 2)
        self.assertFalse(os.path.exists(self.registry_path))


class TestReopenCooldown(FingerprintCase):
    """M56 slice 1 (#388): reopen-cooldown flap damping."""

    def scan_cd(self, payload, now, cooldown=600.0, runner=None):
        self.write_decisions(payload)
        kwargs = {"reopen_cooldown_seconds": cooldown}
        if runner is not None:
            kwargs["hook_argv"] = ["/bin/hook"]
            kwargs["hook_runner"] = runner
        return gf.scan_files(self.decisions_path, self.registry_path,
                             now=now, **kwargs)

    def counting_hook(self):
        calls = []

        def runner(argv, context, timeout):
            calls.append(context)
            return {"returncode": 0, "output": "diagnosed"}
        return calls, runner

    def allow(self):
        return [decision(decision="allow", state="ok", reasons=())]

    def test_flap_within_cooldown_restores_same_episode_no_hook(self):
        calls, runner = self.counting_hook()
        self.scan_cd([decision()], now=1000.0, runner=runner)
        self.scan_cd([decision()], now=1060.0, runner=runner)
        self.scan_cd(self.allow(), now=2000.0, runner=runner)
        self.assertEqual(len(calls), 1)
        summary = self.scan_cd([decision()], now=2300.0, runner=runner)
        self.assertEqual(summary["counts"]["new"], 0)
        self.assertEqual(summary["counts"]["repeat"], 0)
        self.assertEqual(summary["counts"]["flap"], 1)
        entry = self.only_entry()
        self.assertEqual(summary["flap"], [entry["fingerprint"]])
        self.assertEqual(entry["episode"], 1)
        self.assertEqual(entry["first_seen"], 1000.0)
        self.assertEqual(entry["seen_count"], 3)  # keeps counting
        self.assertEqual(entry["status"], "unresolved")
        self.assertIsNone(entry["resolved_at"])
        self.assertEqual(entry["flap_count"], 1)
        self.assertEqual(entry["last_flap_at"], 2300.0)
        self.assertEqual(entry["diagnosis"]["status"], "done")
        self.assertEqual(len(calls), 1)  # hook not re-triggered
        self.assertEqual(summary["diagnosis"], [])

    def test_flap_at_cooldown_boundary_restores(self):
        self.scan_cd([decision()], now=1000.0)
        self.scan_cd(self.allow(), now=2000.0)
        summary = self.scan_cd([decision()], now=2600.0)  # == cooldown
        self.assertEqual(summary["counts"]["flap"], 1)
        self.assertEqual(self.only_entry()["episode"], 1)

    def test_reappearance_after_cooldown_new_episode_hook_again(self):
        calls, runner = self.counting_hook()
        self.scan_cd([decision()], now=1000.0, runner=runner)
        self.scan_cd(self.allow(), now=2000.0, runner=runner)
        self.scan_cd([decision()], now=2300.0, runner=runner)  # flap
        self.scan_cd(self.allow(), now=2400.0, runner=runner)
        summary = self.scan_cd([decision()], now=3001.0, runner=runner)
        self.assertEqual(summary["counts"]["new"], 1)
        self.assertEqual(summary["counts"]["flap"], 0)
        entry = self.only_entry()
        self.assertEqual(entry["episode"], 2)
        self.assertEqual(entry["seen_count"], 1)
        self.assertEqual(entry["first_seen"], 3001.0)
        self.assertEqual(entry["flap_count"], 1)  # cumulative, retained
        self.assertEqual(entry["last_flap_at"], 2300.0)
        self.assertEqual(entry["diagnosis"]["status"], "done")
        self.assertEqual(len(calls), 2)  # once per episode
        self.assertEqual(calls[1]["episode"], 2)

    def test_flap_count_accumulates_across_flaps(self):
        self.scan_cd([decision()], now=1000.0)
        for resolved_at, flap_at in ((1100.0, 1200.0), (1300.0, 1400.0),
                                     (1500.0, 1600.0)):
            self.scan_cd(self.allow(), now=resolved_at)
            summary = self.scan_cd([decision()], now=flap_at)
            self.assertEqual(summary["counts"]["flap"], 1)
        entry = self.only_entry()
        self.assertEqual(entry["episode"], 1)
        self.assertEqual(entry["flap_count"], 3)
        self.assertEqual(entry["last_flap_at"], 1600.0)
        self.assertEqual(entry["seen_count"], 4)
        self.assertEqual(entry["diagnosis"]["status"], "skipped")

    def test_default_zero_cooldown_is_exact_m55_behaviour(self):
        summary = self.run_scan([decision()], now=1000.0)
        self.assertNotIn("flap", summary)
        self.assertNotIn("flap", summary["counts"])
        entry = self.only_entry()
        self.assertNotIn("flap_count", entry)
        self.assertNotIn("last_flap_at", entry)
        self.run_scan(self.allow(), now=1010.0)
        # Even 1s after resolving, default 0 opens a new episode.
        summary = self.run_scan([decision()], now=1011.0)
        self.assertEqual(summary["counts"]["new"], 1)
        entry = self.only_entry()
        self.assertEqual(entry["episode"], 2)
        self.assertEqual(entry["seen_count"], 1)
        self.assertNotIn("flap_count", entry)

    def test_illegal_cooldown_rejected_before_write(self):
        self.write_decisions([decision()])
        for bad in (-1, -0.5, float("nan"), float("inf"), True,
                    "600", gf.MAX_REOPEN_COOLDOWN_S + 1):
            with self.assertRaises(ValueError):
                gf.scan_files(self.decisions_path, self.registry_path,
                              now=1000.0, reopen_cooldown_seconds=bad)
        self.assertFalse(os.path.exists(self.registry_path))
        # Boundary values are legal.
        self.assertEqual(gf.validate_reopen_cooldown(0), 0.0)
        self.assertEqual(gf.validate_reopen_cooldown(None), 0.0)
        self.assertEqual(
            gf.validate_reopen_cooldown(gf.MAX_REOPEN_COOLDOWN_S),
            gf.MAX_REOPEN_COOLDOWN_S)

    def test_cli_illegal_cooldown_exit_2_no_write(self):
        self.write_decisions([decision()])
        for bad in ("-5", "nan", "inf", "999999999"):
            rc = gf.main(["scan", "--decisions", self.decisions_path,
                          "--registry", self.registry_path,
                          "--now", "1000",
                          "--reopen-cooldown-seconds", bad])
            self.assertEqual(rc, 2)
        self.assertFalse(os.path.exists(self.registry_path))

    def test_cli_cooldown_flap_round_trip(self):
        import contextlib
        import io
        self.write_decisions([decision()])
        for now, payload in (("1000", [decision()]),
                             ("1100", self.allow()),
                             ("1200", [decision()])):
            self.write_decisions(payload)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = gf.main(["scan", "--decisions",
                              self.decisions_path, "--registry",
                              self.registry_path, "--now", now,
                              "--reopen-cooldown-seconds", "600"])
            self.assertEqual(rc, 0)
            summary = json.loads(out.getvalue())
        self.assertEqual(summary["counts"]["flap"], 1)
        self.assertEqual(self.only_entry()["episode"], 1)

    def test_pre_m56_registry_without_flap_fields(self):
        # Hand-write an M55-shaped registry: resolved, no flap fields.
        fp = gf.fingerprint_for(
            "lane:lane-1", "down",
            ["state down pauses new assignments immediately"])
        registry = {"schema": gf.SCHEMA_REGISTRY, "entries": {fp: {
            "fingerprint": fp, "subject": "lane:lane-1",
            "state": "down",
            "reason": "state down pauses new assignments immediately",
            "first_seen": 1000.0, "last_seen": 1060.0,
            "seen_count": 2, "episode": 1, "status": "resolved",
            "resolved_at": 2000.0,
            "diagnosis": {"status": "done", "ran_at": 1000.0,
                          "exit_code": 0, "digest": "ab" * 32},
        }}}
        with open(self.registry_path, "w", encoding="utf-8") as handle:
            json.dump(registry, handle)
        summary = self.scan_cd([decision()], now=2300.0)
        self.assertEqual(summary["counts"]["flap"], 1)
        entry = self.only_entry()
        self.assertEqual(entry["episode"], 1)
        self.assertEqual(entry["seen_count"], 3)
        self.assertEqual(entry["flap_count"], 1)
        self.assertEqual(entry["diagnosis"]["status"], "done")

    def test_corrupt_registry_with_cooldown_fails_loud(self):
        with open(self.registry_path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        self.write_decisions([decision()])
        with self.assertRaises(gf.RegistryError):
            gf.scan_files(self.decisions_path, self.registry_path,
                          now=1000.0, reopen_cooldown_seconds=600)
        with open(self.registry_path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "{not json")

    def test_malformed_flap_fields_fail_loud(self):
        fp = gf.fingerprint_for("lane:lane-1", "down", ["x"])
        for bad_entry in ({"flap_count": -1}, {"flap_count": "2"},
                          {"flap_count": True},
                          {"last_flap_at": "soon"},
                          {"last_flap_at": float("nan")}):
            entry = {"fingerprint": fp, "subject": "lane:lane-1",
                     "status": "resolved"}
            entry.update(bad_entry)
            with open(self.registry_path, "w",
                      encoding="utf-8") as handle:
                json.dump({"schema": gf.SCHEMA_REGISTRY,
                           "entries": {fp: entry}}, handle)
            with self.assertRaises(gf.RegistryError):
                gf.load_registry(self.registry_path)


class TestResolvedRetention(FingerprintCase):
    """M57 slice 1 (#393): resolved retention/GC + tombstones."""

    def scan_ret(self, payload, now, retention=3600.0, cooldown=0,
                 runner=None):
        self.write_decisions(payload)
        kwargs = {"resolved_retention_seconds": retention,
                  "reopen_cooldown_seconds": cooldown}
        if runner is not None:
            kwargs["hook_argv"] = ["/bin/hook"]
            kwargs["hook_runner"] = runner
        return gf.scan_files(self.decisions_path, self.registry_path,
                             now=now, **kwargs)

    def counting_hook(self):
        calls = []

        def runner(argv, context, timeout):
            calls.append(context)
            return {"returncode": 0, "output": "diagnosed"}
        return calls, runner

    def allow(self, subject="lane:lane-1"):
        return [decision(subject=subject, decision="allow",
                         state="ok", reasons=())]

    def test_default_zero_retention_is_exact_m56_behaviour(self):
        summary = self.run_scan([decision()], now=1000.0)
        self.assertNotIn("pruned", summary)
        self.assertNotIn("pruned", summary["counts"])
        self.assertNotIn("tombstones_total", summary["counts"])
        self.run_scan(self.allow(), now=1010.0)
        # Resolved entry kept forever without a retention.
        summary = self.run_scan([], now=1010.0 + 10 * 365 * 86400)
        self.assertNotIn("pruned", summary)
        entry = self.only_entry()
        self.assertEqual(entry["status"], "resolved")
        self.assertNotIn("tombstones", self.registry())

    def test_resolved_past_retention_pruned_to_tombstone(self):
        self.scan_ret([decision()], now=1000.0)
        self.scan_ret(self.allow(), now=2000.0)
        # Boundary: exactly retention old is not yet pruned.
        summary = self.scan_ret([], now=5600.0)
        self.assertEqual(summary["counts"]["pruned"], 0)
        self.assertEqual(summary["pruned"], [])
        self.assertEqual(summary["counts"]["tombstones_total"], 0)
        self.assertEqual(self.only_entry()["status"], "resolved")
        summary = self.scan_ret([], now=5601.0)
        self.assertEqual(summary["counts"]["pruned"], 1)
        self.assertEqual(summary["counts"]["tombstones_total"], 1)
        registry = self.registry()
        self.assertEqual(registry["entries"], {})
        fingerprint = summary["pruned"][0]
        tombstone = registry["tombstones"][fingerprint]
        self.assertEqual(tombstone["fingerprint"], fingerprint)
        self.assertEqual(tombstone["episode"], 1)
        self.assertEqual(tombstone["flap_count"], 0)
        self.assertIsNone(tombstone["last_flap_at"])
        self.assertEqual(tombstone["resolved_at"], 2000.0)
        self.assertEqual(tombstone["pruned_at"], 5601.0)

    def test_unresolved_and_fresh_resolved_never_pruned(self):
        self.scan_ret([decision(),
                       decision(subject="lane:lane-2")], now=1000.0)
        self.scan_ret(self.allow("lane:lane-2"), now=5000.0)
        summary = self.scan_ret([], now=5000.0 + 3599.0)
        self.assertEqual(summary["counts"]["pruned"], 0)
        entries = self.registry()["entries"]
        self.assertEqual(len(entries), 2)
        statuses = sorted(e["status"] for e in entries.values())
        self.assertEqual(statuses, ["resolved", "unresolved"])
        # Even far future: unresolved survives, resolved prunes.
        summary = self.scan_ret([], now=5000.0 + 3601.0)
        self.assertEqual(summary["counts"]["pruned"], 1)
        entry = self.only_entry()
        self.assertEqual(entry["subject"], "lane:lane-1")
        self.assertEqual(entry["status"], "unresolved")

    def test_tombstone_reappearance_continues_episode_hook_once(self):
        calls, runner = self.counting_hook()
        self.scan_ret([decision()], now=1000.0, runner=runner)
        self.scan_ret(self.allow(), now=2000.0, runner=runner)
        self.scan_ret([], now=5601.0, runner=runner)
        self.assertEqual(len(calls), 1)
        summary = self.scan_ret([decision()], now=6000.0,
                                runner=runner)
        self.assertEqual(summary["counts"]["new"], 1)
        self.assertEqual(summary["counts"]["pruned"], 0)
        self.assertEqual(summary["counts"]["tombstones_total"], 0)
        entry = self.only_entry()
        self.assertEqual(entry["episode"], 2)  # not reset to 1
        self.assertEqual(entry["seen_count"], 1)
        self.assertEqual(entry["diagnosis"]["status"], "done")
        self.assertEqual(len(calls), 2)  # exactly once per episode
        self.assertEqual(calls[1]["episode"], 2)
        self.assertEqual(self.registry()["tombstones"], {})
        # Repeat scan does not re-fire.
        self.scan_ret([decision()], now=6060.0, runner=runner)
        self.assertEqual(len(calls), 2)

    def test_tombstone_preserves_flap_history(self):
        self.scan_ret([decision()], now=1000.0, cooldown=600.0)
        self.scan_ret(self.allow(), now=1100.0, cooldown=600.0)
        summary = self.scan_ret([decision()], now=1200.0,
                                cooldown=600.0)  # flap
        self.assertEqual(summary["counts"]["flap"], 1)
        self.scan_ret(self.allow(), now=1300.0, cooldown=600.0)
        summary = self.scan_ret([], now=1300.0 + 3601.0,
                                cooldown=600.0)
        self.assertEqual(summary["counts"]["pruned"], 1)
        tombstone = next(iter(
            self.registry()["tombstones"].values()))
        self.assertEqual(tombstone["episode"], 1)
        self.assertEqual(tombstone["flap_count"], 1)
        self.assertEqual(tombstone["last_flap_at"], 1200.0)
        self.scan_ret([decision()], now=6000.0, cooldown=600.0)
        entry = self.only_entry()
        self.assertEqual(entry["episode"], 2)
        self.assertEqual(entry["flap_count"], 1)
        self.assertEqual(entry["last_flap_at"], 1200.0)

    def test_retention_must_exceed_cooldown_fail_loud_no_write(self):
        self.write_decisions([decision()])
        for retention, cooldown in ((600.0, 600.0), (599.0, 600.0),
                                    (1.0, 600.0)):
            with self.assertRaises(ValueError):
                gf.scan_files(
                    self.decisions_path, self.registry_path,
                    now=1000.0, reopen_cooldown_seconds=cooldown,
                    resolved_retention_seconds=retention)
        self.assertFalse(os.path.exists(self.registry_path))
        self.assertEqual(
            gf.validate_resolved_retention(601.0, 600.0), 601.0)
        self.assertEqual(gf.validate_resolved_retention(0, 600.0),
                         0.0)
        self.assertEqual(gf.validate_resolved_retention(None), 0.0)

    def test_illegal_retention_rejected_before_write(self):
        self.write_decisions([decision()])
        for bad in (-1, float("nan"), float("inf"), True, "3600",
                    gf.MAX_RESOLVED_RETENTION_S + 1):
            with self.assertRaises(ValueError):
                gf.scan_files(self.decisions_path, self.registry_path,
                              now=1000.0,
                              resolved_retention_seconds=bad)
        self.assertFalse(os.path.exists(self.registry_path))
        self.assertEqual(
            gf.validate_resolved_retention(
                gf.MAX_RESOLVED_RETENTION_S),
            gf.MAX_RESOLVED_RETENTION_S)

    def test_malformed_resolved_at_kept_fail_safe(self):
        fp = gf.fingerprint_for(
            "lane:lane-1", "down",
            ["state down pauses new assignments immediately"])
        for bad_resolved_at in (None, "long ago", True):
            entry = {"fingerprint": fp, "subject": "lane:lane-1",
                     "state": "down", "reason": "x",
                     "first_seen": 0.0, "last_seen": 0.0,
                     "seen_count": 1, "episode": 3,
                     "status": "resolved",
                     "resolved_at": bad_resolved_at,
                     "diagnosis": {"status": "done", "ran_at": 0.0,
                                   "exit_code": 0, "digest": "d"}}
            with open(self.registry_path, "w",
                      encoding="utf-8") as handle:
                json.dump({"schema": gf.SCHEMA_REGISTRY,
                           "entries": {fp: entry}}, handle)
            summary = self.scan_ret([], now=10 ** 9)
            self.assertEqual(summary["counts"]["pruned"], 0)
            self.assertEqual(self.only_entry()["episode"], 3)

    def test_tombstone_cap_evicts_oldest(self):
        original = gf.MAX_TOMBSTONES
        gf.MAX_TOMBSTONES = 2
        try:
            for index in range(3):
                subject = "lane:lane-%d" % index
                self.scan_ret([decision(subject=subject)],
                              now=1000.0 + index)
                self.scan_ret(self.allow(subject),
                              now=2000.0 + index)
                self.scan_ret([], now=2000.0 + index + 3601.0)
            registry = self.registry()
            self.assertEqual(len(registry["tombstones"]), 2)
            pruned_ats = sorted(
                t["pruned_at"]
                for t in registry["tombstones"].values())
            self.assertEqual(pruned_ats, [5602.0, 5603.0])
        finally:
            gf.MAX_TOMBSTONES = original

    def test_mixed_subjects_prune_retain_cap_evict_reappear(self):
        # M57 slice 2 (#394): one prune scan over mixed subjects --
        # expired resolved prune, unresolved / fresh resolved /
        # resolved_at-missing retain, cap evicts the oldest
        # tombstone, reappearance continues (or, after eviction,
        # restarts) episode numbering with the hook exactly once.
        original = gf.MAX_TOMBSTONES
        gf.MAX_TOMBSTONES = 3
        calls, runner = self.counting_hook()
        try:
            def pause(subject):
                return decision(subject=subject)

            # Old subject reaches a tombstone at episode 2.
            self.scan_ret([pause("lane:old")], now=1000.0,
                          cooldown=600.0, runner=runner)
            self.scan_ret(self.allow("lane:old"), now=1060.0,
                          cooldown=600.0, runner=runner)
            self.scan_ret([], now=4661.0, cooldown=600.0,
                          runner=runner)
            self.scan_ret([pause("lane:old")], now=4700.0,
                          cooldown=600.0, runner=runner)
            self.scan_ret(self.allow("lane:old"), now=4760.0,
                          cooldown=600.0, runner=runner)
            summary = self.scan_ret([], now=8361.0, cooldown=600.0,
                                    runner=runner)
            self.assertEqual(summary["counts"]["tombstones_total"], 1)
            old_tomb = next(iter(
                self.registry()["tombstones"].values()))
            self.assertEqual(old_tomb["episode"], 2)

            expired = ["lane:exp-%d" % i for i in range(3)]
            others = ["lane:unresolved", "lane:fresh", "lane:legacy"]
            self.scan_ret([pause(s) for s in expired + others],
                          now=8400.0, cooldown=600.0, runner=runner)
            self.scan_ret(
                [decision(subject=s, decision="allow", state="ok",
                          reasons=()) for s in expired + ["lane:legacy"]]
                + [pause("lane:unresolved"), pause("lane:fresh")],
                now=8460.0, cooldown=600.0, runner=runner)
            # Legacy entry: resolved_at missing must fail-safe retain.
            registry = self.registry()
            for entry in registry["entries"].values():
                if entry["subject"] == "lane:legacy":
                    entry["resolved_at"] = None
            with open(self.registry_path, "w",
                      encoding="utf-8") as handle:
                json.dump(registry, handle)
            self.scan_ret(
                [decision(subject="lane:fresh", decision="allow",
                          state="ok", reasons=()),
                 pause("lane:unresolved")],
                now=9000.0, cooldown=600.0, runner=runner)

            # Prune scan: expired age 3601 prune (3); fresh age 3061,
            # legacy (no resolved_at) and unresolved retain.
            # 1 old + 3 new tombstones > cap 3: oldest (lane:old)
            # evicted.
            summary = self.scan_ret([pause("lane:unresolved")],
                                    now=12061.0, cooldown=600.0,
                                    runner=runner)
            self.assertEqual(summary["counts"]["pruned"], 3)
            self.assertEqual(summary["counts"]["tombstones_total"], 3)
            registry = self.registry()
            self.assertEqual(
                sorted(e["subject"]
                       for e in registry["entries"].values()),
                ["lane:fresh", "lane:legacy", "lane:unresolved"])
            self.assertEqual(
                sorted(summary["pruned"]),
                sorted(registry["tombstones"]))
            hook_before = len(calls)
            summary = self.scan_ret(
                [pause(expired[0]), pause("lane:old"),
                 pause("lane:unresolved")],
                now=12100.0, cooldown=600.0, runner=runner)
            self.assertEqual(summary["counts"]["new"], 2)
            self.assertEqual(summary["counts"]["tombstones_total"], 2)
            episodes = {e["subject"]: e["episode"]
                        for e in self.registry()["entries"].values()}
            self.assertEqual(episodes[expired[0]], 2)  # continued
            self.assertEqual(episodes["lane:old"], 1)  # evicted: reset
            self.assertEqual(len(calls) - hook_before, 2)
            self.scan_ret([pause(expired[0]), pause("lane:old")],
                          now=12160.0, cooldown=600.0, runner=runner)
            self.assertEqual(len(calls) - hook_before, 2)  # no re-fire
        finally:
            gf.MAX_TOMBSTONES = original

    def test_pre_m57_registry_loads_and_malformed_tombstone_loud(self):
        # No tombstones key: loads unchanged.
        self.run_scan([decision()], now=1000.0)
        self.assertNotIn("tombstones", self.registry())
        fp = gf.fingerprint_for("lane:lane-1", "down", ["x"])
        good = {"fingerprint": fp, "episode": 2, "flap_count": 1,
                "last_flap_at": 10.0, "resolved_at": 20.0,
                "pruned_at": 30.0}
        for bad in (dict(good, episode=0), dict(good, episode="2"),
                    dict(good, episode=True),
                    dict(good, flap_count=-1),
                    dict(good, pruned_at="then"),
                    dict(good, fingerprint="other"),
                    "not-a-dict"):
            with open(self.registry_path, "w",
                      encoding="utf-8") as handle:
                json.dump({"schema": gf.SCHEMA_REGISTRY, "entries": {},
                           "tombstones": {fp: bad}}, handle)
            with self.assertRaises(gf.RegistryError):
                gf.load_registry(self.registry_path)
        with open(self.registry_path, "w", encoding="utf-8") as handle:
            json.dump({"schema": gf.SCHEMA_REGISTRY, "entries": {},
                       "tombstones": []}, handle)
        with self.assertRaises(gf.RegistryError):
            gf.load_registry(self.registry_path)

    def test_cli_retention_flag_and_illegal_combo_exit_2(self):
        self.write_decisions([decision()])
        rc = gf.main(["scan", "--decisions", self.decisions_path,
                      "--registry", self.registry_path,
                      "--now", "1000",
                      "--resolved-retention-seconds", "3600"])
        self.assertEqual(rc, 0)
        rc = gf.main(["scan", "--decisions", self.decisions_path,
                      "--registry", self.registry_path,
                      "--now", "1000",
                      "--reopen-cooldown-seconds", "600",
                      "--resolved-retention-seconds", "600"])
        self.assertEqual(rc, 2)
