"""任务编排单测：预处理落盘、串行流水线、父子进度、暂停/恢复/取消与状态汇总。"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.adaptive_test_support import FakeLLM, SAMPLE_TEXT
from tests.fake_adaptive_store import FakeStore

from app.services.adaptive import runner


def make_fake_llm_class(handlers=None):
    class _FakeAdaptiveLLM:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.fake = FakeLLM(handlers)

        def ask_json(self, task_id, **kwargs):
            return self.fake.ask_json(task_id, **kwargs)

        def close(self):
            return None

    return _FakeAdaptiveLLM


class PreprocessBookTests(unittest.TestCase):
    def test_preprocess_book_from_file_and_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "book.txt"
            source.write_text(SAMPLE_TEXT, encoding="utf-8")
            store = FakeStore()
            store.add_book(1, title="测试仙途", source_path=str(source))
            result = runner.preprocess_book(store, 1)
            self.assertEqual(result["total_chapters"], 7)
            self.assertEqual(result["line_base"], 1)
            self.assertEqual(result["chapters_replaced"], 7)
            self.assertEqual(result["scanned_marked"], 7)
            self.assertFalse(result["reused_existing_snapshot"])
            self.assertEqual(len(result["duplicate_candidates"]), 1)
            snap_id = result["snapshot_id"]
            chapters = store.list_chapters(snap_id)
            self.assertEqual(chapters[0]["start_line"], 1)
            self.assertEqual(chapters[0]["chapter_id"], "ch_0001")
            states = store.read_states(snap_id)
            self.assertEqual(len(states), 7)
            self.assertTrue(all(st["scanned"] for st in states.values()))

            # 同一文件再次预处理：复用快照，不重复写入章节
            again = runner.preprocess_book(store, 1)
            self.assertEqual(again["snapshot_id"], snap_id)
            self.assertTrue(again["reused_existing_snapshot"])
            self.assertEqual(again["chapters_replaced"], 0)
            self.assertEqual(store.snapshots[snap_id]["total_chapters"], 7)

            # 强制重建
            forced = runner.preprocess_book(store, 1, force=True)
            self.assertEqual(forced["snapshot_id"], snap_id)
            self.assertEqual(forced["chapters_replaced"], 7)
            self.assertFalse(forced["reused_existing_snapshot"])

            # 不存在的书/源文件给出明确错误
            with self.assertRaises(ValueError):
                runner.preprocess_book(store, 999)
            store.add_book(2, title="缺文件", source_path=str(Path(tmp) / "missing.txt"))
            with self.assertRaises(FileNotFoundError):
                runner.preprocess_book(store, 2)


class PipelineRunnerTests(unittest.TestCase):
    def _wait_parent(self, store: FakeStore, parent_id: str, timeout: float = 20.0) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            parent = store.get_task(parent_id) or {}
            if parent.get("status") in ("completed", "failed", "cancelled"):
                return parent
            time.sleep(0.05)
        self.fail(f"pipeline did not finish in {timeout}s: {store.get_task(parent_id)}")

    def test_pipeline_runs_children_serially_and_updates_parent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "book.txt"
            source.write_text(SAMPLE_TEXT, encoding="utf-8")
            store = FakeStore()
            store.add_book(1, title="测试仙途", source_path=str(source))
            settings = SimpleNamespace(data_converted_dir=tmp, llm_model="fake")
            adaptive_runner = runner.AdaptiveRunner(store, settings)
            fake_cls = make_fake_llm_class()
            with patch.object(runner, "AdaptiveLLM", fake_cls):
                submitted = adaptive_runner.enqueue_pipeline(
                    1, steps=["PREPROCESS", "STYLE_SAMPLE", "PLOT_SKIM", "OUTLINE_RANGE"],
                    ranges=[[1, 2]],
                )
                parent_id = submitted["pipeline_task_id"]
                self.assertEqual(submitted["status"], "queued")
                self.assertEqual(len(submitted["child_task_ids"]), 4)
                parent = self._wait_parent(store, parent_id)
            self.assertEqual(parent["status"], "completed")
            progress = parent["progress"]
            self.assertEqual(progress["done"], 4)
            self.assertEqual(progress["total"], 4)
            self.assertEqual(progress["failed"], 0)
            self.assertEqual(progress["steps"], ["PREPROCESS", "STYLE_SAMPLE", "PLOT_SKIM", "OUTLINE_RANGE"])
            self.assertTrue(all(s == "completed" for s in progress["child_statuses"]))
            # 子任务顺序完成（串行）
            created = [t for t in store.tasks.values() if t.get("task_type") != "PIPELINE"]
            self.assertEqual(len(created), 4)
            finished = sorted(created, key=lambda t: str(t.get("finished_at") or ""))
            self.assertEqual([t["task_type"] for t in finished],
                             ["PREPROCESS", "STYLE_SAMPLE", "PLOT_SKIM", "OUTLINE_RANGE"])
            # 子任务产出
            snap = store.latest_snapshot(1)
            self.assertIsNotNone(snap)
            self.assertTrue(store.list_assets(1, asset_type="style_profile"))
            self.assertTrue(store.list_assets(1, asset_type="event_card"))
            self.assertEqual(len(store.list_assets(1, asset_type="chapter_outline")), 2)

            # 状态汇总：进度语义分开
            status = runner.status_snapshot(store, 1, settings=settings)
            self.assertEqual(status["reading_mode"], "adaptive_fast")
            self.assertEqual(status["snapshot"]["id"], snap["id"])
            prog = status["progress"]
            for key in ("source_scan_coverage", "plot_skim_coverage", "actual_text_read_ratio",
                        "style_sample_count", "profile_status", "global_outline_status",
                        "outline_ranges_completed", "outline_chapters_generated",
                        "content_index_coverage", "pending_review_count", "corrected_asset_count",
                        "stale_asset_count", "unresolved_conflict_count"):
                self.assertIn(key, prog)
            self.assertEqual(prog["source_scan_coverage"], 1.0)
            self.assertGreater(prog["plot_skim_coverage"], 0.0)
            self.assertEqual(prog["style_sample_count"], 6)
            self.assertEqual(prog["profile_status"], "provisional")
            self.assertEqual(prog["outline_ranges_completed"], [[1, 2]])
            self.assertEqual(prog["outline_chapters_generated"], 2)
            self.assertEqual(status["assets"]["by_type"].get("style_profile"), 1)
            self.assertEqual(len(status["tasks"]), 5)  # 父任务 + 4 子任务

    def test_pause_resume_cancel_and_book_controls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "book.txt"
            source.write_text(SAMPLE_TEXT, encoding="utf-8")
            store = FakeStore()
            store.add_book(1, title="测试仙途", source_path=str(source))
            settings = SimpleNamespace(data_converted_dir=tmp, llm_model="fake")
            adaptive_runner = runner.AdaptiveRunner(store, settings)
            task = adaptive_runner.create_task(1, "PLOT_SKIM", payload={})
            self.assertEqual(task["status"], "pending")
            paused = adaptive_runner.pause_task(task["task_id"])
            self.assertEqual(paused["status"], "paused")
            resumed = adaptive_runner.resume_task(task["task_id"])
            self.assertEqual(resumed["status"], "pending")
            cancelled = adaptive_runner.cancel_task(task["task_id"])
            self.assertEqual(cancelled["status"], "cancelled")
            # 书级暂停/恢复/停止
            t2 = adaptive_runner.create_task(1, "PLOT_SKIM", payload={})
            t3 = adaptive_runner.create_task(1, "STYLE_SAMPLE", payload={})
            res = adaptive_runner.pause_book(1)
            self.assertIn(t2["task_id"], res["paused_tasks"])
            self.assertIn(t3["task_id"], res["paused_tasks"])
            res2 = adaptive_runner.resume_book(1)
            self.assertIn(t2["task_id"], res2["resumed_tasks"])
            res3 = adaptive_runner.stop_book(1)
            self.assertIn(t2["task_id"], res3["cancelled_tasks"])
            self.assertIn(t3["task_id"], res3["cancelled_tasks"])
            self.assertEqual(store.get_task(t2["task_id"])["status"], "cancelled")
            # 未知任务类型
            with self.assertRaises(ValueError):
                adaptive_runner.create_task(1, "NOT_A_TASK", payload={})
            # 恢复运行中任务
            store.create_task(book_id=1, snapshot_id=None, task_type="PLOT_SKIM",
                              reading_mode="adaptive_fast", status="running")
            self.assertEqual(store.recover_running_tasks(), 1)


if __name__ == "__main__":
    unittest.main()
