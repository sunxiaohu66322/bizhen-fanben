"""补充（只补未覆盖章节）步骤级测试：跳过已做过内容，不重做、不覆盖已有成果。"""
from __future__ import annotations

import unittest

from tests.adaptive_test_support import FakeLLM, create_task, resolve_cfg, seed_book
from app.services.adaptive import outline_range, plot, style
from tests.fake_adaptive_store import FakeStore


class SupplementStepsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = FakeStore()
        self.snapshot, _ = seed_book(self.store)
        self.snap_id = int(self.snapshot["id"])

    def test_outline_supplement_skips_existing_and_only_selected(self) -> None:
        self.store.upsert_asset(
            book_id=1, snapshot_id=self.snap_id, asset_type="chapter_outline",
            key="ch_0002", title="第2章 简明细纲",
            content={"chapter_number": 2, "summary": "旧的细纲，不要动"},
            scope={"kind": "range", "chapters": [2, 2]}, status="supported",
        )
        task = create_task(self.store, 1, self.snap_id, "OUTLINE_RANGE",
                           payload={"chapter_numbers": [2, 4, 5]})
        llm = FakeLLM()
        cfg = resolve_cfg(self.store, 1, {"outline": {"batch_chapters": 6}})
        result = outline_range.run_outline_range(
            store=self.store, llm=llm, book_id=1, snapshot_id=self.snap_id,
            task=task, config=cfg, chapter_start=2, chapter_end=5, chapter_numbers=[2, 4, 5])
        self.assertEqual(result["chaptersOutlined"], 2)
        calls = llm.calls_of("CHAPTER_OUTLINE_BRIEF")
        self.assertEqual(len(calls), 1)
        self.assertEqual(int(calls[0]["variables"]["chapter_start"]), 4)
        self.assertEqual(int(calls[0]["variables"]["chapter_end"]), 5)
        by_key = {a["asset_key"]: a for a in self.store.list_assets(1, asset_type="chapter_outline")}
        self.assertEqual((by_key["ch_0002"]["content"] or {}).get("summary"), "旧的细纲，不要动")
        self.assertIn("ch_0004", by_key)
        self.assertIn("ch_0005", by_key)
        self.assertNotIn("ch_0003", by_key)

    def test_plot_supplement_only_selected_chapters_keep_others(self) -> None:
        cfg = resolve_cfg(self.store, 1, {"plot_skimming": {"batch_chapters": 3, "use_prefetch_skip": False}})
        # 预置：第 1-5 章已略读过（有事件 + skimmed 标记），第 6 章没做过
        old_events = [{
            "event_id": f"ev_old_{n}", "chapter_id": f"ch_{n:04d}", "chapter_number": n,
            "summary": f"旧事件 {n}", "characters": ["林舟"], "cause": "", "result": "",
            "state_changes": [], "unresolved": [], "evidence_refs": [], "confidence": "high",
        } for n in range(1, 6)]
        self.store.replace_events_range(book_id=1, snapshot_id=self.snap_id,
                                        chapter_start=1, chapter_end=5, events=old_events)
        for n in range(1, 6):
            self.store.mark_read_state(self.snap_id, 1, f"ch_{n:04d}", skimmed=True)
        before = {(e["chapter_number"], e["summary"]) for e in self.store.list_events(1)}
        task = create_task(self.store, 1, self.snap_id, "PLOT_SKIM",
                           payload={"chapter_numbers": [6]})
        llm = FakeLLM()
        res = plot.run_plot_skim(store=self.store, llm=llm, book_id=1,
                                 snapshot_id=self.snap_id, task=task, config=cfg)
        self.assertEqual(res["events"], 1)
        calls = llm.calls_of("PLOT_SKIM_EXTRACTION")
        self.assertEqual(len(calls), 1)
        self.assertEqual((calls[0]["variables"]["range_start"], calls[0]["variables"]["range_end"]), (6, 6))
        after = {(e["chapter_number"], e["summary"]) for e in self.store.list_events(1)}
        self.assertTrue(before.issubset(after))

    def test_style_supplement_keeps_old_profile_and_only_samples_new(self) -> None:
        self.store.upsert_asset(
            book_id=1, snapshot_id=self.snap_id, asset_type="style_profile", key="style_profile",
            title="文风画像",
            content={"features": [{"dimension": "sentence_length", "finding": "原有特征"}],
                     "sample_chapters": [1, 2, 3]},
            scope={"kind": "sampled", "chapters": [1, 2, 3]}, status="supported",
        )
        # 该章之前标过 sampled（例如上次没产出通过校验的观察），补充模式仍要处理指定缺章
        self.store.mark_read_state(self.snap_id, 1, "ch_0006", sampled=True)
        task = create_task(self.store, 1, self.snap_id, "STYLE_SAMPLE",
                           payload={"chapter_numbers": [6]})
        llm = FakeLLM()
        cfg = resolve_cfg(self.store, 1, {"style_sampling": {"batch_size": 5}})
        result = style.run_style_sample(store=self.store, llm=llm, book_id=1,
                                        snapshot_id=self.snap_id, task=task, config=cfg)
        sample_calls = llm.calls_of("STYLE_SAMPLE_ANALYSIS")
        self.assertEqual(len(sample_calls), 1)
        self.assertEqual(int(sample_calls[0]["variables"]["chapter_number"]), 6)
        self.assertEqual(result["samples"], 4)
        profile = self.store.get_asset(result["styleProfileAssetId"])
        self.assertEqual(sorted(profile["content"]["sample_chapters"]), [1, 2, 3, 6])
        merge_calls = llm.calls_of("STYLE_FEATURE_MERGE")
        self.assertEqual(len(merge_calls), 1)
        self.assertIn("原有特征", merge_calls[0]["variables"]["existing_profile"])


if __name__ == "__main__":
    unittest.main()
