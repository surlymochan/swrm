"""M40 slice 1 (#307): keyword relevance ranking + preview ranking reasons."""
import contextlib
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _load

xs = _load.load()


class KeywordRankingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="openswarm-m40-")
        self.root = Path(self.tmp.name)
        self.lessons = self.root / "lessons"
        self.lessons.mkdir()
        self.policy = {"knowledge": {"repo": str(self.root)}}

    def tearDown(self):
        self.tmp.cleanup()

    def write_lesson(self, name, lesson_id, rule, guard="L2", card_types="[]", paths="[]", backends="[]"):
        (self.lessons / name).write_text(
            f"id: {lesson_id}\ndate: 2026-12-13\nrule: {rule}\nguard_level: {guard}\napplies_to:\n"
            f"  card_types: {card_types}\n  paths: {paths}\n  backends: {backends}\n",
            encoding="utf-8")

    def test_keyword_relevance_outranks_specificity(self):
        # Specific (3 dims) but keyword-irrelevant vs global but on-topic.
        self.write_lesson("specific.yaml", "L-0001", "unrelated zebra guidance",
                          card_types="[fix]", paths="[src/*.py]", backends="[codex]")
        self.write_lesson("relevant.yaml", "L-0002",
                          "Validate the archive path before extraction")
        block, ids, details = xs.select_lessons_detailed(
            self.policy, "fix", "codex",
            card_text="Fix archive extraction: validate path handling in src/widget.py")
        self.assertEqual(ids, ["L-0002", "L-0001"])
        self.assertGreater(details[0]["keyword_score"], 0)
        self.assertEqual(details[1]["keyword_score"], 0)
        self.assertIn("archive", details[0]["keywords"])

    def test_tokenization_normalizes_case_punctuation_and_stopwords(self):
        tokens = xs.lesson_keyword_tokens("Validate, the ARCHIVE-path! before extraction.")
        self.assertEqual(tokens, {"validate", "archive", "path", "extraction"})

    def test_no_signal_preserves_legacy_specificity_order(self):
        self.write_lesson("global.yaml", "L-0001", "general rule")
        self.write_lesson("specific.yaml", "L-0002", "specific rule", card_types="[fix]",
                          paths="[src/*.py]", backends="[codex]")
        self.write_lesson("l3.yaml", "L-0006", "reminder rule", guard="L3", card_types="[fix]")
        for card_text in ("", "zzz qqq nothing overlaps here"):
            with self.subTest(card_text=card_text):
                _block, ids = xs.select_lessons(self.policy, "fix", "codex", card_text,
                                                paths=["src/widget.py"])
                self.assertEqual(ids, ["L-0002", "L-0006", "L-0001"])

    def test_keyword_score_never_bypasses_hard_filters(self):
        card = "validate archive extraction path"
        self.write_lesson("l1.yaml", "L-0001", card, guard="L1")
        self.write_lesson("wrong-type.yaml", "L-0002", card, card_types="[docs]")
        self.write_lesson("wrong-backend.yaml", "L-0003", card, backends="[pi]")
        self.write_lesson("wrong-path.yaml", "L-0004", card, paths="[tests/*.py]")
        self.write_lesson("ok.yaml", "L-0005", "plain guidance")
        _block, ids, details = xs.select_lessons_detailed(self.policy, "fix", "codex", card)
        self.assertEqual(ids, ["L-0005"])
        self.assertEqual([d["id"] for d in details], ["L-0005"])

    def test_budget_truncation_follows_keyword_order(self):
        for index in range(14):
            self.write_lesson(f"{index:02}.yaml", f"L-{index:04}", "short")
        # Lowest legacy rank (largest id) but the only keyword-relevant one.
        self.write_lesson("relevant.yaml", "L-9999", "archive extraction checklist")
        _block, ids, details = xs.select_lessons_detailed(
            self.policy, "fix", "codex", "archive extraction work")
        self.assertEqual(len(ids), xs.LESSONS_MAX_COUNT)
        self.assertEqual(ids[0], "L-9999")
        truncated = [d for d in details if not d["included"]]
        self.assertEqual(len(truncated), 3)
        self.assertTrue(all("max 12 lessons" in d["truncated"] for d in truncated))

    def test_char_budget_truncation_is_reported(self):
        for index in range(15):
            self.write_lesson(f"{index:02}.yaml", f"L-{index:04}", "x" * 280)
        _block, ids, details = xs.select_lessons_detailed(self.policy, "fix", "codex")
        self.assertEqual(len(ids), 10)
        truncated = [d for d in details if not d["included"]]
        self.assertTrue(truncated)
        self.assertTrue(all("max 3000 chars" in d["truncated"] for d in truncated))

    def test_preview_prints_ranking_reasons_and_truncated(self):
        for index in range(13):
            self.write_lesson(f"{index:02}.yaml", f"L-{index:04}", "short")
        self.write_lesson("relevant.yaml", "L-9999", "archive extraction checklist",
                          card_types="[fix]")
        old_argv = sys.argv
        try:
            sys.argv = ["openswarm", "lessons", "preview", "--card-type", "fix",
                        "--backend", "codex", "--card-text", "archive extraction work"]
            output = io.StringIO()
            with mock.patch.object(xs, "load_policy", return_value=self.policy), \
                    contextlib.redirect_stdout(output):
                xs.main()
        finally:
            sys.argv = old_argv
        text = output.getvalue()
        self.assertIn("Lesson ranking", text)
        self.assertIn("[L-9999] included rank=1 keyword_score=2", text)
        self.assertIn("keywords=archive,extraction", text)
        self.assertIn("dims=card_types=fix", text)
        self.assertIn("truncated (budget: max 12 lessons)", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
