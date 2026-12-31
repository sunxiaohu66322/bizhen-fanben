"""失败章节补跑：失败不标记已完成；重跑只补未分析章节（不重做已成功章节）。"""

from __future__ import annotations

import unittest

from tests.adaptive_test_support import (
    FakeLLM,
    create_task,
    default_handlers,
    resolve_cfg,
    seed_book,
)

from app.services.adaptive import plot, style
from tests.fake_adaptive_store import FakeStore


class PlotResumeTests(unittest.TestCase):
    def test_failed_batch_not_marked_and_rerun_only_failed(self) -> None:
        store = FakeStore()
        snapshot, _ = seed_book(store)
        snap_id = int(snapshot["id"])
        cfg = resolve_cfg(store, 1, {"plot_skimming": {"batch_chapters": 3}})
        base = default_handlers()

        def blocked_batch(variables, llm):
            if int(variables.get("range_start") or 0) == 4:
                raise RuntimeError("content policy blocked")
            return base["PLOT_SKIM_EXTRACTION"](variables, llm)

        task1 = create_task(store, 1, snap_id, "PLOT_SKIM")
        result1 = plot.run_plot_skim(store=store, llm=FakeLLM({"PLOT_SKIM_EXTRACTION": blocked_batch}),
                                     book_id=1, snapshot_id=snap_id, task=task1, config=cfg)
        self.assertEqual(result1["failedChapters"], 3)
        self.assertEqual({x["chapter_number"] for x in result1["failed_chapters"]}, {4, 5, 6})
        states = store.read_states(snap_id)
        for cid in ("ch_0004", "ch_0005", "ch_0006"):
            self.assertFalse(states[cid].get("skimmed"), cid)
        for cid in ("ch_0001", "ch_0002", "ch_0003"):
            self.assertTrue(states[cid].get("skimmed"), cid)
        self.assertTrue(store.list_events(1))  # 失败没清空已写入的事件

        task2 = create_task(store, 1, snap_id, "PLOT_SKIM")
        llm2 = FakeLLM()
        result2 = plot.run_plot_skim(store=store, llm=llm2, book_id=1, snapshot_id=snap_id,
                                     task=task2, config=cfg)
        self.assertEqual(result2["failedChapters"], 0)
        ranges = [c["input_range"] for c in llm2.calls_of("PLOT_SKIM_EXTRACTION")]
        self.assertIn("ch_0004-0006", ranges)
        self.assertNotIn("ch_0001-0003", ranges)
        states = store.read_states(snap_id)
        for cid in ("ch_0004", "ch_0005", "ch_0006"):
            self.assertTrue(states[cid].get("skimmed"), cid)

    def test_rerun_skips_fully_skimmed_batches(self) -> None:
        store = FakeStore()
        snapshot, _ = seed_book(store)
        snap_id = int(snapshot["id"])
        cfg = resolve_cfg(store, 1, {"plot_skimming": {"batch_chapters": 3}})
        task1 = create_task(store, 1, snap_id, "PLOT_SKIM")
        plot.run_plot_skim(store=store, llm=FakeLLM(), book_id=1, snapshot_id=snap_id,
                           task=task1, config=cfg)
        task2 = create_task(store, 1, snap_id, "PLOT_SKIM")
        llm2 = FakeLLM()
        result = plot.run_plot_skim(store=store, llm=llm2, book_id=1, snapshot_id=snap_id,
                                    task=task2, config=cfg)
        self.assertEqual(result["failedChapters"], 0)
        self.assertEqual(llm2.calls_of("PLOT_SKIM_EXTRACTION"), [])


class StyleResumeTests(unittest.TestCase):
    def test_failed_chapter_not_marked_and_rerun_only_that_chapter(self) -> None:
        store = FakeStore()
        snapshot, _ = seed_book(store)
        snap_id = int(snapshot["id"])
        cfg = resolve_cfg(store, 1)
        base = default_handlers()

        def blocked_chapter(variables, llm):
            if int(variables.get("chapter_number") or 0) == 3:
                raise RuntimeError("content policy blocked")
            return base["STYLE_SAMPLE_ANALYSIS"](variables, llm)

        task1 = create_task(store, 1, snap_id, "STYLE_SAMPLE")
        result1 = style.run_style_sample(
            store=store, llm=FakeLLM({"STYLE_SAMPLE_ANALYSIS": blocked_chapter}),
            book_id=1, snapshot_id=snap_id, task=task1, config=cfg)
        self.assertEqual(result1["failedChapters"], 1)
        self.assertEqual(result1["failed_chapters"][0]["chapter_number"], 3)
        self.assertEqual(result1["samples"], 5)
        states = store.read_states(snap_id)
        self.assertFalse(states["ch_0003"].get("sampled"))
        for cid in ("ch_0001", "ch_0002", "ch_0004", "ch_0005", "ch_0006"):
            self.assertTrue(states[cid].get("sampled"), cid)

        task2 = create_task(store, 1, snap_id, "STYLE_SAMPLE")
        llm2 = FakeLLM()
        result2 = style.run_style_sample(store=store, llm=llm2, book_id=1, snapshot_id=snap_id,
                                         task=task2, config=cfg)
        self.assertEqual(result2["failedChapters"], 0)
        self.assertEqual(result2["samples"], 6)
        calls = llm2.calls_of("STYLE_SAMPLE_ANALYSIS")
        self.assertEqual(len(calls), 1)
        self.assertEqual(int(calls[0]["variables"]["chapter_number"]), 3)
        states = store.read_states(snap_id)
        self.assertTrue(states["ch_0003"].get("sampled"))


if __name__ == "__main__":
    unittest.main()
