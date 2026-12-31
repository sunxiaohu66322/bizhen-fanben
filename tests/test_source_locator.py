"""原文定位器与局部回读上下文单测（行号/偏移/锚点/关键词/资产/角色/事件 + 预算上限）。"""

from __future__ import annotations

import json
import unittest

from tests.adaptive_test_support import CHAPTER_SENTENCES, FakeLLM, create_task, resolve_cfg, seed_book
from tests.fake_adaptive_store import FakeStore

from app.services.adaptive import locator, modes, plot, preprocess


def _seed_long_book(store: FakeStore, book_id: int = 2, chapters: int = 30,
                    lines_per_chapter: int = 80) -> dict:
    """生成 30 章 × 80 行的合成书稿，用于验证上下文预算与章节扩展上限。"""

    blocks = []
    for number in range(1, chapters + 1):
        body_lines = [f"第{number}章 合成章节"]
        for i in range(1, lines_per_chapter):
            body_lines.append(f"第{i}行正文内容，用于验证物理行号与上下文窗口。")
        blocks.append("\n".join(body_lines))
    raw = "\n\n".join(blocks)
    store.add_book(book_id, title="合成长书")
    records = preprocess.build_chapter_records(raw)
    snapshot = store.get_or_create_snapshot(
        book_id=book_id, source_hash=records["source_hash"], source_path="memory",
        total_chapters=records["total_chapters"], total_chars=records["total_chars"],
        total_lines=records["total_lines"],
    )
    store.replace_chapters(int(snapshot["id"]), book_id, records["chapters"])
    store.mark_all_scanned(int(snapshot["id"]), book_id)
    return snapshot


class ResolveLocatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = FakeStore()
        self.snapshot, self.records = seed_book(self.store)
        self.snap_id = int(self.snapshot["id"])
        self.cfg = resolve_cfg(self.store, 1)

    def test_line_range_and_char_offset(self) -> None:
        result = locator.resolve_locator(
            store=self.store, book_id=1, snapshot_id=self.snap_id,
            locator={"type": "line_range", "start_line": 2, "end_line": 3},
        )
        self.assertEqual(result["status"], "resolved")
        target = result["targets"][0]
        self.assertEqual(target["chapter_id"], "ch_0001")
        self.assertEqual((target["start_line"], target["end_line"]), (2, 3))

        first = self.records["chapters"][0]
        offset = first["start_offset"] + first["text"].index(CHAPTER_SENTENCES[1])
        by_offset = locator.resolve_locator(
            store=self.store, book_id=1, snapshot_id=self.snap_id,
            locator={"type": "char_offset", "start_offset": offset, "end_offset": offset + 5},
        )
        self.assertEqual(by_offset["status"], "resolved")
        self.assertEqual(by_offset["targets"][0]["chapter_id"], "ch_0001")
        self.assertEqual(by_offset["targets"][0]["start_line"], 2)

    def test_text_anchor_keyword_and_unresolved(self) -> None:
        anchor = locator.resolve_locator(
            store=self.store, book_id=1, snapshot_id=self.snap_id,
            locator={"type": "text_anchor", "text": "后山古钟忽然无风自鸣"},
        )
        self.assertEqual(anchor["status"], "resolved")
        target = anchor["targets"][0]
        self.assertEqual(target["chapter_id"], "ch_0003")
        self.assertEqual(target["match"], "text_anchor")
        self.assertGreaterEqual(target["start_line"], 1)

        # 常见词在多段出现 → 模糊定位，状态 ambiguous
        vague = locator.resolve_locator(
            store=self.store, book_id=1, snapshot_id=self.snap_id,
            locator={"type": "natural_language", "query": "林舟"},
        )
        self.assertEqual(vague["status"], "ambiguous")
        self.assertGreater(len(vague["targets"]), 1)
        self.assertTrue(all(t.get("paragraph_id") for t in vague["targets"]))

        missing = locator.resolve_locator(
            store=self.store, book_id=1, snapshot_id=self.snap_id,
            locator={"type": "natural_language", "query": "紫电雷龙破空而来"},
        )
        self.assertEqual(missing["status"], "target_unresolved")
        self.assertEqual(missing["targets"], [])
        self.assertIn("不会默认重读全书", missing["note"])

    def test_character_alias_asset_event_and_composite(self) -> None:
        self.store.upsert_asset(
            book_id=1, snapshot_id=self.snap_id, asset_type="character_profile", key="林舟",
            title="人物 林舟",
            content={"name": "林舟", "aliases": ["小林"], "identity": "外门杂役"},
            scope={"kind": "range", "chapters": [1, 7]}, status="supported",
            evidence_refs=[], source_hash=self.snapshot["source_hash"],
        )
        ref = self.store.verify_excerpt(self.snap_id, CHAPTER_SENTENCES[5], chapter_id="ch_0005")
        self.assertIsNotNone(ref)
        style_asset = self.store.upsert_asset(
            book_id=1, snapshot_id=self.snap_id, asset_type="style_profile", key="style_profile",
            title="文风画像", content={"features": []},
            scope={"kind": "sampled", "chapters": [1, 5]}, status="provisional",
            evidence_refs=[ref], source_hash=self.snapshot["source_hash"],
        )
        # 用别名定位角色
        by_character = locator.resolve_locator(
            store=self.store, book_id=1, snapshot_id=self.snap_id,
            locator={"type": "character_name", "name": "小林"},
        )
        self.assertIn(by_character["status"], ("resolved", "ambiguous"))
        self.assertTrue(by_character["targets"])
        self.assertTrue(all(t["match"] == "character_name" for t in by_character["targets"]))
        self.assertIn("ch_0001", {t["chapter_id"] for t in by_character["targets"]})
        # 用资产 ID 定位证据行
        by_asset = locator.resolve_locator(
            store=self.store, book_id=1, snapshot_id=self.snap_id,
            locator={"type": "asset_id", "asset_id": style_asset["asset_id"]},
        )
        self.assertEqual(by_asset["status"], "resolved")
        self.assertEqual(by_asset["targets"][0]["chapter_id"], "ch_0005")
        self.assertEqual(by_asset["targets"][0]["match"], "asset_evidence")
        # 事件描述定位（先略读产生事件）
        plot.run_plot_skim(store=self.store, llm=FakeLLM(), book_id=1, snapshot_id=self.snap_id,
                           task=create_task(self.store, 1, self.snap_id, "PLOT_SKIM"), config=self.cfg)
        by_event = locator.resolve_locator(
            store=self.store, book_id=1, snapshot_id=self.snap_id,
            locator={"type": "event_description", "description": "关键事件", "keywords": ["关键事件"]},
        )
        self.assertTrue(by_event["targets"])
        self.assertTrue(all(t["match"] == "event" for t in by_event["targets"]))
        # 组合定位器
        composite = locator.resolve_locator(
            store=self.store, book_id=1, snapshot_id=self.snap_id,
            locator={"type": "composite", "items": [
                {"type": "line_range", "start_line": 2, "end_line": 2},
                {"type": "chapter_range", "start_chapter": 4, "end_chapter": 4},
            ]},
        )
        self.assertIn(composite["status"], ("resolved", "ambiguous"))
        self.assertEqual({t["chapter_id"] for t in composite["targets"]}, {"ch_0001", "ch_0004"})

    def test_llm_rank_only_reorders_candidates(self) -> None:
        calls: list[dict] = []

        def locate(variables, _llm):
            calls.append(variables)
            candidates = json.loads(variables["candidates"])
            picked = next((c for c in candidates if c["chapter_id"] == "ch_0003"), candidates[0])
            return {"selected": [{
                "chapter_id": picked["chapter_id"], "paragraph_id": picked.get("paragraph_id") or "",
                "start_line": picked["start_line"], "end_line": picked["end_line"],
                "score": 0.95, "why": "最相关",
            }]}

        llm = FakeLLM({"SOURCE_TARGET_LOCATE": locate})
        result = locator.resolve_locator(
            store=self.store, book_id=1, snapshot_id=self.snap_id,
            locator={"type": "natural_language", "query": "后山古钟"}, llm=llm,
        )
        self.assertEqual(len(calls), 1)
        self.assertIn("llm_ranked", result["used"])
        # 排序只重排候选，不引入候选外的新位置
        original = locator.resolve_locator(
            store=self.store, book_id=1, snapshot_id=self.snap_id,
            locator={"type": "natural_language", "query": "后山古钟"},
        )
        allowed = {(t["chapter_id"], t["start_line"], t["end_line"]) for t in original["targets"]}
        for target in result["targets"]:
            self.assertIn((target["chapter_id"], target["start_line"], target["end_line"]), allowed)


class ContextBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = FakeStore()
        self.snapshot = _seed_long_book(self.store)
        self.snap_id = int(self.snapshot["id"])
        self.cfg = modes.resolve_config(db_config=None, global_config=None, overrides={})
        self.chapters = self.store.list_chapters(self.snap_id)
        self.assertEqual(len(self.chapters), 30)

    def _target(self, chapter_number: int, line: int) -> list[dict]:
        chapter = next(c for c in self.chapters if int(c["chapter_number"]) == chapter_number)
        return [{"chapter_id": chapter["chapter_id"], "chapter_number": chapter_number,
                 "start_line": line, "end_line": line}]

    def test_window_before_after_100_lines_and_chapter_clip(self) -> None:
        chapter = next(c for c in self.chapters if int(c["chapter_number"]) == 15)
        center = int(chapter["start_line"]) + 40
        ctx = locator.build_context(store=self.store, snapshot_id=self.snap_id,
                                    targets=self._target(15, center), config=self.cfg, expand=False)
        window = ctx["windows"][0]
        self.assertEqual(window["chapter_id"], chapter["chapter_id"])
        self.assertGreaterEqual(window["start_line"], int(chapter["start_line"]))
        self.assertLessEqual(window["end_line"], int(chapter["end_line"]))
        # 目标行在窗口内，且前后不超过 100 行
        self.assertLessEqual(window["start_line"], center)
        self.assertGreaterEqual(window["end_line"], center)
        self.assertLessEqual(center - window["start_line"], 100)
        self.assertLessEqual(window["end_line"] - center, 100)
        self.assertEqual(ctx["lines_used"], window["end_line"] - window["start_line"] + 1)
        self.assertFalse(ctx["expanded"])
        self.assertIn(f"{center}:", ctx["context_text"])

    def test_expand_reads_two_chapters_each_side(self) -> None:
        ctx = locator.build_context(store=self.store, snapshot_id=self.snap_id,
                                    targets=self._target(15, int(self.chapters[14]["start_line"]) + 5),
                                    config=self.cfg, expand=True)
        touched = {int(c["chapter_number"]) for c in self.chapters if c["chapter_id"] in ctx["chapters_touched"]}
        self.assertEqual(touched, {13, 14, 15, 16, 17})
        self.assertTrue(ctx["expanded"])
        # 边界章节不会越界
        edge = locator.build_context(store=self.store, snapshot_id=self.snap_id,
                                     targets=self._target(1, 2), config=self.cfg, expand=True)
        touched_edge = {int(c["chapter_number"]) for c in self.chapters if c["chapter_id"] in edge["chapters_touched"]}
        self.assertEqual(touched_edge, {1, 2, 3})

    def test_max_context_lines_cap_and_truncation(self) -> None:
        chapter = next(c for c in self.chapters if int(c["chapter_number"]) == 15)
        center = int(chapter["start_line"]) + 40
        ctx = locator.build_context(store=self.store, snapshot_id=self.snap_id,
                                    targets=self._target(15, center), config=self.cfg,
                                    expand=True, max_total_lines=250)
        self.assertLessEqual(ctx["lines_used"], 250)
        self.assertTrue(ctx["truncated"])
        self.assertLessEqual(ctx["max_lines"], 250)

    def test_expanded_chapters_capped_at_20(self) -> None:
        cfg = modes.resolve_config(db_config=None, global_config=None, overrides={
            "repair": {"max_expanded_chapters": 5},
        })
        ctx = locator.build_context(store=self.store, snapshot_id=self.snap_id,
                                    targets=self._target(15, int(self.chapters[14]["start_line"]) + 5),
                                    config=cfg, expand=True, max_total_lines=5000)
        touched = {int(c["chapter_number"]) for c in self.chapters if c["chapter_id"] in ctx["chapters_touched"]}
        # 5 章上限优先于 ±2 章扩展
        self.assertLessEqual(len(touched), 5)

    def test_source_lines_reads_physical_lines(self) -> None:
        chapter = self.chapters[2]
        start = int(chapter["start_line"])
        data = locator.source_lines(self.store, self.snap_id, start_line=start, end_line=start + 3)
        self.assertEqual(data["start_line"], start)
        self.assertEqual(data["end_line"], start + 3)
        self.assertEqual(len(data["segments"]), 1)
        lines = data["segments"][0]["lines"]
        self.assertEqual(len(lines), 4)
        self.assertEqual(lines[0]["line"], start)
        self.assertIn("第3章 合成章节", lines[0]["text"])
        # max_lines 截断
        limited = locator.source_lines(self.store, self.snap_id, start_line=start, end_line=start + 100,
                                       max_lines=5)
        self.assertEqual(len(limited["segments"][0]["lines"]), 5)


if __name__ == "__main__":
    unittest.main()
