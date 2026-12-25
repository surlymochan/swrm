"""M59 slice 1 (#403): guardian_cycle opt-in fingerprint stage.

Fake sampler + fake clocks throughout (same fixture style as
test_guardian_cycle): a manual drain on the sampled host produces
the pause_new decision, removing it produces allow. The diagnosis
hook is injected via fingerprint_hook_runner except for one CLI
test that runs a real argv hook subprocess. No ports, no network.
"""

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "guardian_cycle", ROOT / "bin" / "guardian_cycle.py")
gc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gc)
gf = gc.fingerprint_mod

NOW = 1_730_000_000.0
POLICY = {"bad_threshold": 1, "good_threshold": 1,
          "cooldown_seconds": 0}
HOOK = ["/bin/diagnose", "{fingerprint}"]
DEFAULT_REPORT_KEYS = {
    "schema", "cycle_index", "started_at", "status", "failed_stage",
    "error", "subjects", "stages", "snapshot", "decisions",
    "decision_counts", "drains", "finished_at", "duration_s",
}
DEFAULT_STAGES = ["sample", "inventory", "observe", "admission",
                  "persist"]
ENABLED_STAGES = ["sample", "inventory", "observe", "admission",
                  "fingerprint", "persist"]


def fake_sample(mem_pct=40.0):
    def sample(subject_id="local-host", disk_path=None, cpu_window=0,
               now=None):
        return {"kind": "resource", "id": subject_id, "ts": now,
                "mem_pct": mem_pct, "disk_pct": 50.0,
                "sources": {"mem_pct": "fixture"},
                "unavailable": {}}
    return sample


class FingerprintCycleBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "state")
        self.registry = os.path.join(self.tmp.name, "registry.json")
        self.hook_calls = []

    def hook_runner(self, argv, context, timeout):
        self.hook_calls.append((argv, context, timeout))
        return {"returncode": 0, "output": b"diagnosed"}

    def drain(self, subjects=("resource:host-a",)):
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(self.state, "drains.json"), "w",
                  encoding="utf-8") as fh:
            json.dump({"drains": list(subjects)}, fh)

    def undrain(self):
        self.drain(subjects=())

    def run_one(self, state=None, **kwargs):
        kwargs.setdefault("sample_fn", fake_sample())
        kwargs.setdefault("now", NOW)
        kwargs.setdefault("policy", POLICY)
        kwargs.setdefault("host_id", "host-a")
        kwargs.setdefault("subjects", ["resource:host-a"])
        return gc.run_cycle(state or self.state, **kwargs)

    def run_enabled(self, state=None, **kwargs):
        kwargs.setdefault("fingerprint_registry", self.registry)
        kwargs.setdefault("fingerprint_hook_argv", HOOK)
        kwargs.setdefault("fingerprint_hook_runner", self.hook_runner)
        return self.run_one(state=state, **kwargs)

    def registry_entries(self):
        with open(self.registry, encoding="utf-8") as fh:
            return json.load(fh)["entries"]

    def only_entry(self):
        entries = self.registry_entries()
        self.assertEqual(len(entries), 1)
        return next(iter(entries.values()))

    def read_bytes(self, name, state=None):
        with open(os.path.join(state or self.state, name), "rb") as fh:
            return fh.read()


class DefaultDisabledTests(FingerprintCycleBase):
    def test_default_cycle_unchanged_no_fingerprint_stage_or_key(self):
        self.drain()
        report = self.run_one()
        self.assertEqual(report["status"], "ok")
        self.assertEqual([s["name"] for s in report["stages"]],
                         DEFAULT_STAGES)
        self.assertEqual(set(report), DEFAULT_REPORT_KEYS)
        self.assertNotIn("fingerprint", report)
        # The pause happened but nothing was registered anywhere.
        self.assertEqual(report["decision_counts"]["pause_new"], 1)
        self.assertFalse(os.path.exists(self.registry))
        with open(os.path.join(self.state, "report.json"),
                  encoding="utf-8") as fh:
            self.assertEqual(set(json.load(fh)), DEFAULT_REPORT_KEYS)


class EnabledStageTests(FingerprintCycleBase):
    def test_pause_registers_and_hook_fires_once(self):
        self.drain()
        report = self.run_enabled()
        self.assertEqual(report["status"], "ok")
        self.assertEqual([s["name"] for s in report["stages"]],
                         ENABLED_STAGES)
        self.assertEqual(set(report),
                         DEFAULT_REPORT_KEYS | {"fingerprint"})
        summary = report["fingerprint"]
        self.assertEqual(summary["schema"], "guardian-fingerprint-scan/1")
        self.assertEqual(summary["scanned_at"], NOW)
        self.assertEqual(summary["counts"]["new"], 1)
        self.assertEqual(summary["counts"]["pause_new"], 1)
        self.assertEqual(summary["counts"]["diagnosis_done"], 1)
        stage = report["stages"][4]
        self.assertEqual(stage["status"], "ok")
        self.assertEqual(stage["counts"], summary["counts"])
        entry = self.only_entry()
        self.assertEqual(entry["subject"], "resource:host-a")
        self.assertEqual(entry["status"], "unresolved")
        self.assertEqual(entry["episode"], 1)
        self.assertEqual(entry["seen_count"], 1)
        self.assertEqual(entry["diagnosis"]["status"], "done")
        self.assertEqual(len(self.hook_calls), 1)
        argv, context, _timeout = self.hook_calls[0]
        self.assertEqual(argv, ["/bin/diagnose", entry["fingerprint"]])
        self.assertEqual(context["subject"], "resource:host-a")
        # Persist still ran after the fingerprint stage.
        self.assertTrue(os.path.exists(
            os.path.join(self.state, "admission-state.json")))

    def test_repeat_does_not_retrigger_hook(self):
        self.drain()
        self.run_enabled()
        report = self.run_enabled(now=NOW + 60)
        self.assertEqual(report["status"], "ok")
        counts = report["fingerprint"]["counts"]
        self.assertEqual((counts["new"], counts["repeat"]), (0, 1))
        self.assertEqual(len(self.hook_calls), 1)
        entry = self.only_entry()
        self.assertEqual(entry["seen_count"], 2)
        self.assertEqual(entry["episode"], 1)

    def test_allow_resolves_episode(self):
        self.drain()
        self.run_enabled()
        self.undrain()
        report = self.run_enabled(now=NOW + 60)
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["decisions"][0]["decision"], "allow")
        counts = report["fingerprint"]["counts"]
        self.assertEqual(counts["resolved"], 1)
        self.assertEqual(counts["unresolved_total"], 0)
        entry = self.only_entry()
        self.assertEqual(entry["status"], "resolved")
        self.assertEqual(entry["resolved_at"], NOW + 60)
        self.assertEqual(len(self.hook_calls), 1)

    def test_no_hook_registers_with_skipped_diagnosis(self):
        self.drain()
        report = self.run_one(fingerprint_registry=self.registry)
        self.assertEqual(report["status"], "ok")
        self.assertEqual(
            report["fingerprint"]["counts"]["diagnosis_skipped"], 1)
        self.assertEqual(self.only_entry()["diagnosis"]["status"],
                         "skipped")


class FailClosedTests(FingerprintCycleBase):
    def test_corrupt_registry_fails_cycle_and_keeps_prior_state(self):
        self.drain()
        first = self.run_enabled()
        self.assertEqual(first["status"], "ok")
        good_snapshot = self.read_bytes("snapshot.json")
        good_admission = self.read_bytes("admission-state.json")
        with open(self.registry, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        report = self.run_enabled(now=NOW + 60)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["failed_stage"], "fingerprint")
        self.assertIn("corrupt", report["error"])
        # Persist never ran: prior admission state/snapshot intact,
        # corrupt registry not overwritten, no summary claimed.
        self.assertEqual([s["name"] for s in report["stages"]],
                         ENABLED_STAGES[:-1])
        self.assertNotIn("fingerprint", report)
        self.assertEqual(self.read_bytes("snapshot.json"), good_snapshot)
        self.assertEqual(self.read_bytes("admission-state.json"),
                         good_admission)
        with open(self.registry, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "{not json")
        with open(os.path.join(self.state, "report.json"),
                  encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["failed_stage"],
                             "fingerprint")
        self.assertEqual(len(self.hook_calls), 1)


class ConfigValidationTests(FingerprintCycleBase):
    PASSTHROUGH_KWARGS = (
        {"fingerprint_hook_argv": HOOK},
        {"fingerprint_reopen_cooldown_seconds": 60},
        {"fingerprint_resolved_retention_seconds": 3600},
        {"fingerprint_lock_timeout_seconds": 5},
        {"fingerprint_diagnosis_timeout": 30},
    )
    PASSTHROUGH_CLI = (
        ["--fingerprint-hook-json", '["/bin/diagnose"]'],
        ["--fingerprint-reopen-cooldown-seconds", "60"],
        ["--fingerprint-resolved-retention-seconds", "3600"],
        ["--fingerprint-lock-timeout-seconds", "5"],
        ["--fingerprint-diagnosis-timeout", "30"],
    )

    def test_passthrough_without_registry_raises_before_any_work(self):
        for kwargs in self.PASSTHROUGH_KWARGS:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError) as caught:
                    self.run_one(**kwargs)
                self.assertIn("--fingerprint-registry",
                              str(caught.exception))
        # Validation precedes state-dir preparation and the lock.
        self.assertFalse(os.path.exists(self.state))

    def test_passthrough_without_registry_cli_exit_2(self):
        for extra in self.PASSTHROUGH_CLI:
            with self.subTest(extra=extra):
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    code = gc.main(
                        ["--state-dir", self.state, "--once"] + extra,
                        sample_fn=fake_sample())
                self.assertEqual(code, 2)
                self.assertIn("--fingerprint-registry",
                              stderr.getvalue())
        self.assertFalse(os.path.exists(
            os.path.join(self.state, "snapshot.json")))

    def test_illegal_hook_cli_exit_2(self):
        for hook_json in ("not json", "[]", '[""]', "[42]",
                          '["/bin/hook", "{bogus}"]', "null",
                          '"/bin/hook"'):
            with self.subTest(hook_json=hook_json):
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    code = gc.main(
                        ["--state-dir", self.state, "--once",
                         "--fingerprint-registry", self.registry,
                         "--fingerprint-hook-json", hook_json],
                        sample_fn=fake_sample())
                self.assertEqual(code, 2)
        self.assertFalse(os.path.exists(self.registry))
        self.assertFalse(os.path.exists(
            os.path.join(self.state, "snapshot.json")))

    def test_illegal_values_cli_exit_2(self):
        cases = (
            ["--fingerprint-reopen-cooldown-seconds", "-5"],
            ["--fingerprint-resolved-retention-seconds", "-5"],
            # Retention must exceed cooldown (M57 rule, passthrough).
            ["--fingerprint-reopen-cooldown-seconds", "600",
             "--fingerprint-resolved-retention-seconds", "600"],
            ["--fingerprint-lock-timeout-seconds", "-1"],
            ["--fingerprint-diagnosis-timeout", "0"],
        )
        for extra in cases:
            with self.subTest(extra=extra):
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    code = gc.main(
                        ["--state-dir", self.state, "--once",
                         "--fingerprint-registry", self.registry]
                        + extra,
                        sample_fn=fake_sample())
                self.assertEqual(code, 2)
        self.assertFalse(os.path.exists(self.registry))

    def test_illegal_hook_argv_run_cycle_raises(self):
        with self.assertRaises(ValueError):
            self.run_enabled(fingerprint_hook_argv=["/bin/hook",
                                                    "{bogus}"])
        self.assertFalse(os.path.exists(self.state))


class StageBudgetTests(FingerprintCycleBase):
    """Budget = stage_timeout + lock timeout + diagnosis timeout."""

    def run_with_clock_advance(self, advance, state):
        clock = {"now": 0.0}

        def runner(argv, context, timeout):
            clock["now"] += advance
            return {"returncode": 0, "output": b"slow diagnosis"}

        os.makedirs(state, exist_ok=True)
        with open(os.path.join(state, "drains.json"), "w",
                  encoding="utf-8") as fh:
            json.dump({"drains": ["resource:host-a"]}, fh)
        return self.run_one(
            state=state, stage_timeout=5.0,
            monotonic_fn=lambda: clock["now"],
            fingerprint_registry=os.path.join(state, "registry.json"),
            fingerprint_hook_argv=HOOK,
            fingerprint_hook_runner=runner,
            fingerprint_lock_timeout_seconds=10.0,
            fingerprint_diagnosis_timeout=120.0)

    def test_long_hook_within_extended_budget_not_killed(self):
        # 100s of hook time >> 5s stage timeout, but within
        # 5 + 10 (lock) + 120 (diagnosis) = 135s.
        state = os.path.join(self.tmp.name, "state-long")
        report = self.run_with_clock_advance(100.0, state)
        self.assertEqual(report["status"], "ok")
        stage = report["stages"][4]
        self.assertEqual(stage["name"], "fingerprint")
        self.assertEqual(stage["duration_s"], 100.0)
        self.assertEqual(stage["status"], "ok")

    def test_hook_beyond_extended_budget_fails_closed(self):
        state = os.path.join(self.tmp.name, "state-over")
        report = self.run_with_clock_advance(136.0, state)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["failed_stage"], "fingerprint")
        self.assertIn("135.000s", report["error"])
        # Persist did not run. The registry scan itself already
        # persisted before the boundary check (stage timeouts are
        # enforced at stage boundaries, as for every stage).
        self.assertEqual([s["name"] for s in report["stages"]],
                         ENABLED_STAGES[:-1])
        self.assertFalse(os.path.exists(
            os.path.join(state, "admission-state.json")))
        with open(os.path.join(state, "registry.json"),
                  encoding="utf-8") as fh:
            entries = json.load(fh)["entries"]
        self.assertEqual(len(entries), 1)


class LoopPassthroughTests(FingerprintCycleBase):
    def test_run_cycles_passthrough(self):
        self.drain()
        reports = gc.run_cycles(
            self.state, interval=30.0, max_cycles=2,
            sleep_fn=lambda s: None, now=NOW, policy=POLICY,
            sample_fn=fake_sample(), host_id="host-a",
            subjects=["resource:host-a"],
            fingerprint_registry=self.registry,
            fingerprint_hook_argv=HOOK,
            fingerprint_hook_runner=self.hook_runner)
        self.assertEqual([r["status"] for r in reports], ["ok", "ok"])
        self.assertEqual(
            [r["fingerprint"]["counts"]["new"] for r in reports],
            [1, 0])
        self.assertEqual(
            [r["fingerprint"]["counts"]["repeat"] for r in reports],
            [0, 1])
        self.assertEqual(len(self.hook_calls), 1)

    def test_run_supervised_passthrough_hook_once_across_cycles(self):
        self.drain()
        result = gc.run_supervised(
            self.state, interval=10.0, max_cycles=3, now=NOW,
            policy=POLICY, sample_fn=fake_sample(), host_id="host-a",
            subjects=["resource:host-a"],
            sleep_fn=lambda s: None,
            fingerprint_registry=self.registry,
            fingerprint_hook_argv=HOOK,
            fingerprint_hook_runner=self.hook_runner)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["cycles_ok"], 3)
        self.assertTrue(all("fingerprint" in r
                            for r in result["cycles"]))
        self.assertEqual(len(self.hook_calls), 1)
        self.assertEqual(self.only_entry()["seen_count"], 3)

    def test_loop_config_error_raises_before_lock(self):
        with self.assertRaises(ValueError):
            gc.run_supervised(
                self.state, interval=10.0, max_cycles=2, now=NOW,
                policy=POLICY, sample_fn=fake_sample(),
                sleep_fn=lambda s: None,
                fingerprint_hook_argv=HOOK)
        self.assertFalse(os.path.exists(self.state))


class HistoryLedgerTests(FingerprintCycleBase):
    """M60 slice 1 (#408): fingerprint counts in the supervision
    history ledger + summary aggregation."""

    def history_entries(self):
        return gc.read_history(
            os.path.join(self.state, "history.jsonl"))

    def cycle_entries(self):
        return [e for e in self.history_entries()
                if e["kind"] == "cycle"]

    def run_supervised(self, max_cycles=3, sleep_fn=None, **kwargs):
        kwargs.setdefault("fingerprint_registry", self.registry)
        kwargs.setdefault("fingerprint_hook_argv", HOOK)
        kwargs.setdefault("fingerprint_hook_runner", self.hook_runner)
        return gc.run_supervised(
            self.state, interval=10.0, max_cycles=max_cycles,
            now=NOW, policy=POLICY, sample_fn=fake_sample(),
            host_id="host-a", subjects=["resource:host-a"],
            sleep_fn=sleep_fn or (lambda s: None), **kwargs)

    def test_supervised_history_carries_counts_and_summary(self):
        self.drain()
        result = self.run_supervised()
        self.assertEqual(result["status"], "ok")
        entries = self.cycle_entries()
        self.assertEqual(
            [e["fingerprint_counts"]["new"] for e in entries],
            [1, 0, 0])
        self.assertEqual(
            [e["fingerprint_counts"]["repeat"] for e in entries],
            [0, 1, 1])
        self.assertEqual(
            [e["fingerprint_counts"]["diagnosis_done"]
             for e in entries], [1, 0, 0])
        self.assertEqual(
            [e["fingerprint_counts"]["unresolved_total"]
             for e in entries], [1, 1, 1])
        # Compact: counts only, no episode lists in the ledger.
        for entry in entries:
            self.assertTrue(all(
                isinstance(v, int)
                for v in entry["fingerprint_counts"].values()))
        summary = gc.summarize_history(self.history_entries())
        self.assertEqual(summary["fingerprint"], {
            "cycles": 3,
            "totals": {"new": 1, "repeat": 2, "resolved": 0,
                       "malformed": 0, "diagnosis_done": 1,
                       "diagnosis_failed": 0,
                       "diagnosis_skipped": 0},
            "last_unresolved_total": 1,
            "max_unresolved_total": 1,
        })
        self.assertEqual(len(self.hook_calls), 1)

    def test_resolve_cycle_aggregates_and_unresolved_drops(self):
        self.drain()
        waits = []

        def sleep_then_undrain(seconds):
            waits.append(seconds)
            if len(waits) == 1:
                self.undrain()

        result = self.run_supervised(sleep_fn=sleep_then_undrain)
        self.assertEqual(result["status"], "ok")
        summary = gc.summarize_history(self.history_entries())
        totals = summary["fingerprint"]["totals"]
        self.assertEqual(totals["new"], 1)
        self.assertEqual(totals["resolved"], 1)
        self.assertEqual(summary["fingerprint"]
                         ["last_unresolved_total"], 0)
        self.assertEqual(summary["fingerprint"]
                         ["max_unresolved_total"], 1)

    def test_default_supervised_history_unchanged(self):
        self.drain()
        result = gc.run_supervised(
            self.state, interval=10.0, max_cycles=2, now=NOW,
            policy=POLICY, sample_fn=fake_sample(), host_id="host-a",
            subjects=["resource:host-a"], sleep_fn=lambda s: None)
        self.assertEqual(result["status"], "ok")
        for entry in self.cycle_entries():
            self.assertNotIn("fingerprint_counts", entry)
        summary = gc.summarize_history(self.history_entries())
        self.assertNotIn("fingerprint", summary)

    def test_failed_fingerprint_cycle_records_no_counts(self):
        self.drain()
        with open(self.registry, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        result = self.run_supervised(max_cycles=1)
        self.assertEqual(result["status"], "failed")
        entries = self.cycle_entries()
        self.assertEqual(entries[0]["failed_stage"], "fingerprint")
        self.assertNotIn("fingerprint_counts", entries[0])
        summary = gc.summarize_history(self.history_entries())
        self.assertNotIn("fingerprint", summary)
        self.assertEqual(summary["failures_by_stage"],
                         {"fingerprint": 1})

    def test_pre_m60_ledger_summary_has_no_fingerprint_block(self):
        entries = [
            {"kind": "cycle", "status": "ok", "started_at": 1.0,
             "duration_s": 0.5, "consecutive_failures": 0},
            {"kind": "supervisor_stop", "reason": "completed"},
        ]
        summary = gc.summarize_history(entries)
        self.assertNotIn("fingerprint", summary)
        self.assertEqual(summary["cycles"], 1)

    def test_malformed_counts_ignored_per_field(self):
        entries = [
            {"kind": "cycle", "status": "ok",
             "fingerprint_counts": "bogus"},
            {"kind": "cycle", "status": "ok",
             "fingerprint_counts": {"new": "1", "repeat": True,
                                    "resolved": -1,
                                    "malformed": 2.5}},
            {"kind": "cycle", "status": "ok",
             "fingerprint_counts": {"new": 2, "repeat": "x",
                                    "unresolved_total": 3,
                                    "flap": 1, "pruned": 4}},
        ]
        summary = gc.summarize_history(entries)
        block = summary["fingerprint"]
        self.assertEqual(block["cycles"], 1)
        self.assertEqual(block["totals"]["new"], 2)
        self.assertEqual(block["totals"]["repeat"], 0)
        self.assertEqual(block["totals"]["flap"], 1)
        self.assertEqual(block["totals"]["pruned"], 4)
        self.assertEqual(block["last_unresolved_total"], 3)

    def test_optional_totals_absent_when_never_reported(self):
        entries = [{"kind": "cycle", "status": "ok",
                    "fingerprint_counts": {"new": 1}}]
        totals = gc.summarize_history(entries)["fingerprint"]["totals"]
        self.assertNotIn("flap", totals)
        self.assertNotIn("pruned", totals)


class CliEnabledTests(FingerprintCycleBase):
    def test_cli_real_hook_runs_once_across_two_cycles(self):
        self.drain()
        marker = os.path.join(self.tmp.name, "hook-marker.txt")
        hook_json = json.dumps([
            sys.executable, "-c",
            "import sys; open(sys.argv[1], 'a').write('ran\\n')",
            marker])
        argv = ["--state-dir", self.state, "--once",
                "--subject", "resource:host-a", "--host-id", "host-a",
                "--fingerprint-registry", self.registry,
                "--fingerprint-hook-json", hook_json]
        for now in (NOW, NOW + 60):
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = gc.main(argv + ["--now", str(now)],
                               sample_fn=fake_sample())
            self.assertEqual(code, 0)
            payload = json.loads(stdout.getvalue())
            cycle = payload["cycles"][0]
            self.assertEqual([s["name"] for s in cycle["stages"]],
                             ENABLED_STAGES)
            self.assertIn("fingerprint", cycle)
        with open(marker, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "ran\n")
        self.assertEqual(self.only_entry()["diagnosis"]["status"],
                         "done")
        self.assertEqual(self.only_entry()["seen_count"], 2)


class ScanPayloadTests(FingerprintCycleBase):
    """The extracted core + scan_files delegation keep M55-M58
    behaviour (full registry semantics live in
    test_guardian_fingerprint)."""

    DECISION = {"subject": "lane:lane-1", "decision": "pause_new",
                "effective_state": "down",
                "reasons": ["state down pauses new assignments"]}

    def test_scan_payload_registers_in_memory_decisions(self):
        summary = gf.scan_payload([self.DECISION], self.registry,
                                  now=NOW)
        self.assertEqual(summary["counts"]["new"], 1)
        self.assertEqual(self.only_entry()["subject"], "lane:lane-1")

    def test_scan_payload_corrupt_registry_raises_not_overwritten(self):
        with open(self.registry, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        with self.assertRaises(gf.RegistryError):
            gf.scan_payload([self.DECISION], self.registry, now=NOW)
        with open(self.registry, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "{not json")

    def test_scan_files_delegation_and_error_order_unchanged(self):
        missing = os.path.join(self.tmp.name, "missing.json")
        with self.assertRaises(OSError):
            gf.scan_files(missing, self.registry, now=NOW)
        # Config validation still wins over the decisions-file error.
        with self.assertRaises(ValueError):
            gf.scan_files(missing, self.registry, now=NOW,
                          hook_argv=["/bin/hook", "{bogus}"])
        decisions = os.path.join(self.tmp.name, "decisions.json")
        with open(decisions, "w", encoding="utf-8") as fh:
            json.dump([self.DECISION], fh)
        summary = gf.scan_files(decisions, self.registry, now=NOW)
        self.assertEqual(summary["counts"]["new"], 1)


class HookRetryCycleTests(FingerprintCycleBase):
    """M71 slice 1 (#463): cycle passthrough of bounded retry."""

    def plan_runner(self, plan):
        def runner(argv, context, timeout):
            self.hook_calls.append((argv, context, timeout))
            code = plan[min(len(self.hook_calls) - 1,
                            len(plan) - 1)]
            return {"returncode": code, "output": b"out"}
        return runner

    def test_failed_hook_retried_next_cycle_then_deduped(self):
        self.drain()
        runner = self.plan_runner([7, 0])
        kwargs = dict(fingerprint_hook_runner=runner,
                      fingerprint_hook_max_attempts=3,
                      fingerprint_hook_retry_after_cycles=1)
        report = self.run_enabled(now=NOW, **kwargs)
        self.assertEqual(report["status"], "ok")
        self.assertEqual(
            report["fingerprint"]["counts"]["diagnosis_failed"], 1)
        report = self.run_enabled(now=NOW + 60, **kwargs)
        self.assertEqual(len(self.hook_calls), 2)
        self.assertEqual(
            report["fingerprint"]["counts"]["diagnosis_done"], 1)
        diag = self.only_entry()["diagnosis"]
        self.assertEqual((diag["status"], diag["attempts"]),
                         ("done", 2))
        self.run_enabled(now=NOW + 120, **kwargs)
        self.assertEqual(len(self.hook_calls), 2)

    def test_retry_config_errors_exit_2_and_raise(self):
        self.drain()
        # Retry options without registry: passthrough error.
        with self.assertRaises(ValueError):
            self.run_one(fingerprint_hook_max_attempts=3)
        # Retry options without hook argv.
        with self.assertRaises(ValueError):
            self.run_one(fingerprint_registry=self.registry,
                         fingerprint_hook_max_attempts=3)
        # Cooldown without attempt bound.
        with self.assertRaises(ValueError):
            self.run_enabled(
                fingerprint_hook_retry_after_cycles=2)
        # CLI: retry flag without registry/hook exits 2.
        with contextlib.redirect_stderr(io.StringIO()):
            rc = gc.main(["--state-dir", self.state,
                          "--fingerprint-hook-max-attempts", "3"])
        self.assertEqual(rc, 2)

if __name__ == "__main__":
    unittest.main()
