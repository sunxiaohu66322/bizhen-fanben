# -*- coding: utf-8 -*-
"""年龄锚定器独立阶段：顺序（原文切章 → 年龄锚定器 → 预处理）、快照 meta 与状态卡片。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.api.routes import oneclick
from app.services.adaptive import age_anchor_stage as stage
from app.services.adaptive import pre_clean
from app.services.adaptive import runner
from app.services.adaptive import source_clean as sc
from tests.adaptive_test_support import SAMPLE_TEXT
from tests.fake_adaptive_store import FakeStore

BOOK_TEXT = SAMPLE_TEXT.replace("清晨的山雾还未散去", "她才十六岁，还在上高中。\n清晨的山雾还未散去")


class AgeAnchorStageTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.src = Path(self._tmp.name) / "book.txt"
        self.src.write_text(BOOK_TEXT, encoding="utf-8")
        self.store = FakeStore()
        self.store.add_book(1, title="测试书", source_path=str(self.src))

    def test_stage_order_and_dependencies(self):
        self.assertEqual(runner.STEP_ALIASES["age_anchor"], "AGE_ANCHOR")
        self.assertEqual(runner.STEP_ALIASES["年龄锚定器"], "AGE_ANCHOR")
        i = runner.DEFAULT_FAST_STEPS.index("AGE_ANCHOR")
        self.assertEqual(runner.DEFAULT_FAST_STEPS[i - 1], "PREPROCESS")
        self.assertEqual(runner.DEFAULT_FAST_STEPS[i + 1], "PRE_CLEAN")
        self.assertEqual(runner.STEP_DEPENDS["AGE_ANCHOR"], ("PREPROCESS",))
        self.assertIn("AGE_ANCHOR", runner.STEP_DEPENDS["PRE_CLEAN"])
        self.assertEqual(runner.TASK_LABELS["AGE_ANCHOR"], "年龄锚定器")
        self.assertLess(runner.task_priority("AGE_ANCHOR"), runner.task_priority("PREPROCESS"))
        self.assertGreater(runner.task_priority("AGE_ANCHOR"), runner.task_priority("PRE_CLEAN"))
        self.assertEqual(runner.task_lane("AGE_ANCHOR"), "small")

    def test_preprocess_no_longer_runs_age_anchor(self):
        with patch.object(sc, "run_age_anchor",
                          side_effect=AssertionError("PREPROCESS 不应再调用年龄锚定器")):
            result = runner.preprocess_book(self.store, 1)
        self.assertFalse(result["cleaning"]["enabled"])
        snap = self.store.latest_snapshot(1)
        self.assertIsNotNone(snap)
        meta = snap.get("meta") or {}
        self.assertFalse(meta["cleaning"]["enabled"])
        self.assertFalse((meta.get("age_anchor") or {}).get("done"))
        self.assertFalse(oneclick._step_done("AGE_ANCHOR", snap, {}))
        assessment = oneclick.assess_book(self.store, 1)
        self.assertIn("AGE_ANCHOR", assessment["missing_steps"])
        step = next(s for s in assessment["steps"] if s["key"] == "AGE_ANCHOR")
        self.assertFalse(step["done"])
        order = [s["key"] for s in assessment["steps"]]
        self.assertEqual(order.index("AGE_ANCHOR"), order.index("PREPROCESS") + 1)
        self.assertEqual(order.index("PRE_CLEAN"), order.index("AGE_ANCHOR") + 1)

    def test_age_anchor_stage_creates_snapshot_and_meta(self):
        runner.preprocess_book(self.store, 1)

        def fake_run(text, work, **kw):
            return text.replace("十六岁", "二十二岁"), {
                "status": "done", "changes": 1, "llm_model": kw.get("llm_model") or "stub"}

        with patch.object(sc, "run_age_anchor", fake_run):
            result = stage.run_age_anchor_stage(
                store=self.store, settings=SimpleNamespace(), book_id=1, source_path=self.src)
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["changes"], 1)
        self.assertTrue(result["line_count_preserved"])
        self.assertEqual(result["total_paragraphs"],
                         sum(1 for line in BOOK_TEXT.split("\n") if line.strip()))
        snap = self.store.latest_snapshot(1)
        anchor = (snap.get("meta") or {}).get("age_anchor") or {}
        self.assertTrue(anchor["done"])
        self.assertEqual(anchor["changes"], 1)
        self.assertTrue(Path(anchor["cleaned_text_path"]).is_file())
        self.assertTrue(oneclick._step_done("AGE_ANCHOR", snap, {}))
        text_in, path_in = pre_clean._resolve_input(self.store, 1, self.src)
        self.assertEqual(path_in, anchor["cleaned_text_path"])
        self.assertIn("二十二岁", text_in)
        assessment = oneclick.assess_book(self.store, 1)
        self.assertNotIn("AGE_ANCHOR", assessment["missing_steps"])
        step = next(s for s in assessment["steps"] if s["key"] == "AGE_ANCHOR")
        self.assertTrue(step["done"])


    def test_execute_task_dispatches_age_anchor(self):
        runner.preprocess_book(self.store, 1)
        task = self.store.create_task(
            book_id=1, snapshot_id=None, task_type="AGE_ANCHOR",
            reading_mode="adaptive_fast", target_range={}, priority=195,
            meta={"payload": {}})

        def fake_run(text, work, **kw):
            return text.replace("十六岁", "二十二岁"), {
                "status": "done", "changes": 1, "llm_model": "stub"}

        with patch.object(sc, "run_age_anchor", fake_run):
            result = runner.execute_task(self.store, SimpleNamespace(), task["task_id"],
                                         payload={}, llm_client=None)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["result"]["changes"], 1)
        done_task = self.store.get_task(task["task_id"])
        self.assertEqual(done_task["status"], "completed")
        latest = self.store.latest_snapshot(1)
        self.assertTrue((latest.get("meta") or {}).get("age_anchor", {}).get("done"))


if __name__ == "__main__":
    unittest.main()
