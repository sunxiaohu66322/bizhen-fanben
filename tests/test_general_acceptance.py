"""通用文学流程验收补充测试：前密后疏抽样、范围细纲增量不重复、部分完成可提前导出。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from tests.adaptive_test_support import (
    CHAPTER_SENTENCES,
    FakeLLM,
    create_task,
    resolve_cfg,
    seed_book,
)
from tests.fake_adaptive_store import FakeStore

from app.services.adaptive import export_pkg, outline_range, preprocess, sampling, style


def _build_long_book_text(chapters: int = 120) -> str:
    blocks = []
    for number in range(1, chapters + 1):
        blocks.append(
            f"第{number}章 测试章节{number}\n"
            f"林舟在第{number}日的清晨练剑，山风清冷。\n"
            f"他收剑入鞘，沿着青石路慢慢走回外门小院。\n"
        )
    return "\n".join(blocks)


def _seed_long_book(store: FakeStore, chapters: int = 120, book_id: int = 1) -> dict:
    text = _build_long_book_text(chapters)
    records = preprocess.build_chapter_records(text)
    store.add_book(book_id, title="长篇测试书", author="测试作者",
                   source_path="memory", converted_path="memory")
    snapshot = store.get_or_create_snapshot(
        book_id=book_id, source_hash=records["source_hash"], source_path="memory",
        total_chapters=records["total_chapters"], total_chars=records["total_chars"],
        total_lines=records["total_lines"],
    )
    store.replace_chapters(int(snapshot["id"]), book_id, records["chapters"])
    store.mark_all_scanned(int(snapshot["id"]), book_id)
    return {"snapshot": snapshot, "records": records}


def _long_outline_handler(variables: dict, _llm: object) -> dict:
    start = int(variables.get("chapter_start") or 1)
    end = int(variables.get("chapter_end") or start)
    chapters = []
    for number in range(start, end + 1):
        chapters.append({
            "chapter_number": number,
            "summary": f"第{number}章：林舟清晨练剑后回院。",
            "key_events": [f"第{number}章练剑"],
            "character_changes": ["林舟坚持修行"],
            "important_setup": [],
            "next_chapter_hook": "新的考验",
            "evidence": [f"林舟在第{number}日的清晨练剑，山风清冷。"],
            "confidence": "high",
        })
    return {"chapters": chapters}


class GeneralAcceptanceTests(unittest.TestCase):
    def test_long_book_front_loaded_sampling_plan(self) -> None:
        store = FakeStore()
        _seed_long_book(store, chapters=120)
        cfg = resolve_cfg(store, 1)
        plan = sampling.sample_plan(120, cfg)
        numbers = [c["chapter_number"] for c in plan["chapters"]]
        # 常规预算 40 章硬上限，计划内章节与批次一致且无重复
        self.assertEqual(len(numbers), 40)
        self.assertEqual(len(set(numbers)), 40)
        self.assertEqual(len(plan["batches"][0]), 20)
        self.assertEqual(sum(len(b) for b in plan["batches"]), 40)
        self.assertEqual(sorted(n for b in plan["batches"] for n in b), sorted(numbers))
        self.assertTrue(all(1 <= n <= 120 for b in plan["batches"] for n in b))
        counts = {"first_third": 0, "second_third": 0, "final_third": 0}
        for item in plan["chapters"]:
            counts[item["phase"]] += 1
        # 前段抽样密度高于中段，中段不低于后段（前密后疏）
        self.assertGreater(counts["first_third"], counts["second_third"])
        self.assertGreater(counts["first_third"], counts["final_third"])
        self.assertGreaterEqual(counts["second_third"], counts["final_third"])
        self.assertEqual(sum(counts.values()), 40)
        self.assertFalse(bool(cfg["style_sampling"]["ending_sampling"]["required"]))
        self.assertFalse(bool(cfg["plot_skimming"]["require_ending"]))
        # 1000 章时阶段配额严格按 0.70 / 0.20 / 0.10
        quota = sampling.allocate_quota(1000, 40, cfg["style_sampling"]["phase_weights"])
        self.assertEqual(quota, {"first_third": 28, "second_third": 8, "final_third": 4})

    def test_incremental_outline_ranges_do_not_regenerate_previous(self) -> None:
        store = FakeStore()
        seeded = _seed_long_book(store, chapters=120)
        snapshot_id = int(seeded["snapshot"]["id"])
        cfg = resolve_cfg(store, 1)
        llm = FakeLLM(handlers={"CHAPTER_OUTLINE_BRIEF": _long_outline_handler})

        outline_range.run_outline_range(
            store=store, llm=llm, book_id=1, snapshot_id=snapshot_id,
            task=create_task(store, 1, snapshot_id, "OUTLINE_RANGE"), config=cfg,
            chapter_start=1, chapter_end=50,
        )
        first_assets = {
            a["asset_key"]: a for a in store.list_assets(1, asset_type="chapter_outline", limit=500)
        }
        self.assertEqual(len(first_assets), 50)
        self.assertEqual(sorted(first_assets), [f"ch_{n:04d}" for n in range(1, 51)])
        self.assertTrue(all(int(a["revision"]) == 1 for a in first_assets.values()))
        first_calls = len(llm.calls)

        outline_range.run_outline_range(
            store=store, llm=llm, book_id=1, snapshot_id=snapshot_id,
            task=create_task(store, 1, snapshot_id, "OUTLINE_RANGE"), config=cfg,
            chapter_start=51, chapter_end=100,
        )
        second_calls = llm.calls[first_calls:]
        self.assertTrue(second_calls)
        # 第二次只请求 51–100 范围（按批），不重复生成 1–50
        ranges = sorted(
            (int(call["variables"]["chapter_start"]), int(call["variables"]["chapter_end"]))
            for call in second_calls
        )
        self.assertEqual(ranges[0][0], 51)
        self.assertEqual(ranges[-1][1], 100)
        for start, end in ranges:
            self.assertGreaterEqual(start, 51)
            self.assertLessEqual(end, 100)
            self.assertLessEqual(start, end)

        all_assets = store.list_assets(1, asset_type="chapter_outline", limit=500)
        self.assertEqual(len(all_assets), 100)
        self.assertEqual(sorted(a["asset_key"] for a in all_assets),
                         [f"ch_{n:04d}" for n in range(1, 101)])
        by_key = {a["asset_key"]: a for a in all_assets}
        for key, before in first_assets.items():
            self.assertEqual(int(by_key[key]["revision"]), 1)
            self.assertEqual(by_key[key]["content"], before["content"])
        ranges = store.list_assets(1, asset_type="chapter_outline_range", limit=10)
        self.assertEqual(sorted(a["asset_key"] for a in ranges), ["range_0001_0050", "range_0051_0100"])
        # 未请求的 101–120 不应被生成（不自动续跑）
        self.assertNotIn("ch_0101", by_key)

    def test_partial_pipeline_can_export_early(self) -> None:
        store = FakeStore()
        snapshot, _records = seed_book(store, title="测试仙途")
        snapshot_id = int(snapshot["id"])
        cfg = resolve_cfg(store, 1)
        llm = FakeLLM()
        # 只完成文风抽样，其余任务（略读/粗纲/细纲/人物）尚未运行
        style.run_style_sample(
            store=store, llm=llm, book_id=1, snapshot_id=snapshot_id,
            task=create_task(store, 1, snapshot_id, "STYLE_SAMPLE"), config=cfg,
        )
        tmp = tempfile.mkdtemp(prefix="general-export-")
        settings = SimpleNamespace(data_converted_dir=tmp)
        res = export_pkg.export_initial(store, book_id=1, settings=settings)
        validation = export_pkg.validate_package(res["zip"])
        self.assertTrue(validation["passed"], validation["errors"])
        manifest = res["manifest"]
        self.assertNotEqual((manifest.get("scope") or {}).get("kind"), "full-book")
        file_paths = {str(item.get("path") if isinstance(item, dict) else item) for item in res["files"]}
        self.assertIn("style-analysis.json", file_paths)
        self.assertIn("yxh-pack.zip", file_paths)
        # 覆盖语义分开：文风已抽样，但细纲/人物尚未生成，不被误记为已完成
        coverage = export_pkg.coverage_snapshot(store, 1, snapshot_id)
        self.assertGreater(coverage.get("style_sample_count", 0), 0)
        self.assertEqual(coverage.get("outline_ranges_completed"), [])


if __name__ == "__main__":
    unittest.main()
