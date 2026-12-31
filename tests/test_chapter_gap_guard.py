# -*- coding: utf-8 -*-
"""切章完整性守卫：章节标题行永远不当广告置空；覆盖率判定的范围解析。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.api.routes import oneclick
from app.services.adaptive import pre_clean
from tests.fake_adaptive_store import FakeStore

TEXT = (
    "下载自搜书吧：www.soushu2024.com\n"
    "第1章 开始\n"
    "他把门推开，屋里很静。\n"
    "第2章 卡住\n"
    "她抬头看他，没有说话。\n"
    "第3章 姐弟\n"
    "雨下了一整夜。\n"
)


class ChapterGapGuardTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.src = Path(self._tmp.name) / "book.txt"
        self.src.write_text(TEXT, encoding="utf-8")
        self.store = FakeStore()
        self.store.add_book(1, title="测试书", source_path=str(self.src))
        self.settings = SimpleNamespace(
            llm_small_base_url="http://127.0.0.1:9/v1", llm_small_model="stub",
            llm_small_api_key="x", llm_small_timeout_seconds=5,
        )

    def test_model_cannot_blank_chapter_headings(self):
        # 本地模型把 第1章/第2章/第3章 三行判成广告 —— 三行都不能被置空
        with patch.object(pre_clean, "_ask_batch", return_value=({2, 4, 6}, "")):
            result = pre_clean.run_pre_clean(
                store=self.store, settings=self.settings, book_id=1, source_path=self.src)
        self.assertEqual(result["total_chapters"], 3)
        self.assertEqual(result["ad_lines_removed"], 1)
        self.assertTrue(result["chapter_gap"]["ok"])
        self.assertEqual(result["chapter_gap"]["lost_chapter_numbers"], [])
        cleaned = Path(result["cleaned_text_path"]).read_text(encoding="utf-8")
        self.assertIn("第2章 卡住", cleaned)
        self.assertIn("第3章 姐弟", cleaned)
        self.assertNotIn("soushu", cleaned)
        snap = self.store.latest_snapshot(1)
        self.assertTrue(((snap.get("meta") or {}).get("chapter_gap") or {}).get("ok"))

    def test_range_helpers_cover_chapter_numbers(self):
        self.assertEqual(oneclick._numbers_from_range([3, 5]), {3, 4, 5})
        self.assertEqual(oneclick._numbers_from_range([5, 3]), set())
        self.assertEqual(oneclick._numbers_from_range({"lo": 1, "hi": 2}), {1, 2})
        self.assertEqual(oneclick._numbers_from_range(None), set())


if __name__ == "__main__":
    unittest.main()
