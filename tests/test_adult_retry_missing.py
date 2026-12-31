"""成人场景补漏：只补未扫描 / 失败章节；覆盖计算区分已扫描 / 失败 / 从未扫描。"""

from __future__ import annotations

import unittest

from app.services.adaptive import adult_scene
from tests.adaptive_test_support import FakeLLM, create_task, resolve_cfg, seed_book
from tests.fake_adaptive_store import FakeStore
from tests.test_adult_scene import _analyze_handler, _detect_handler, _merge_handler


def _handlers(detect=_detect_handler):
    return {
        "ADULT_SCENE_DETECT": detect,
        "ADULT_SCENE_ANALYZE": _analyze_handler,
        "ADULT_SCENE_PATTERN_MERGE": _merge_handler,
    }


class AdultRetryMissingTests(unittest.TestCase):
    def test_select_chapters_limits_to_given_numbers(self) -> None:
        store = FakeStore()
        snapshot, _ = seed_book(store)
        sid = int(snapshot["id"])
        cfg = resolve_cfg(store, 1)
        chapters, status = adult_scene.select_chapters(store, sid, cfg, chapter_numbers=[2, 4])
        self.assertEqual([int(c["chapter_number"]) for c in chapters], [2, 4])
        self.assertEqual(status, "requested_range")

    def test_coverage_counts_covered_and_missing(self) -> None:
        store = FakeStore()
        snapshot, records = seed_book(store)
        sid = int(snapshot["id"])
        total = int(records["total_chapters"])
        task = create_task(store, 1, sid, "ADULT_SCENE")
        adult_scene.run_adult_scene_analysis(
            store=store, llm=FakeLLM(_handlers()), book_id=1, snapshot_id=sid,
            task=task, config=resolve_cfg(store, 1), chapter_numbers=[1])
        cov = adult_scene.adult_scene_coverage(store, 1)
        self.assertEqual(cov["total_chapters"], total)
        self.assertEqual(cov["covered_chapters"], [1])
        numbers = {int(c["chapter_number"]) for c in store.list_chapters(sid)}
        self.assertEqual(len(cov["missing_chapters"]), len(numbers) - 1)
        self.assertNotIn(1, cov["missing_chapters"])
        self.assertEqual(cov["never_scanned_chapters"], cov["missing_chapters"])
        self.assertEqual(cov["failed_chapters"], [])
        self.assertEqual(cov["sampling_status"], "requested_range")

    def test_retry_missing_only_calls_missing_chapters(self) -> None:
        store = FakeStore()
        snapshot, _ = seed_book(store)
        sid = int(snapshot["id"])
        cfg = resolve_cfg(store, 1)
        task1 = create_task(store, 1, sid, "ADULT_SCENE")
        adult_scene.run_adult_scene_analysis(
            store=store, llm=FakeLLM(_handlers()), book_id=1, snapshot_id=sid,
            task=task1, config=cfg, chapter_numbers=[1])
        cov = adult_scene.adult_scene_coverage(store, 1)
        target = [cov["missing_chapters"][0]]
        llm2 = FakeLLM(_handlers())
        task2 = create_task(store, 1, sid, "ADULT_SCENE")
        adult_scene.run_adult_scene_analysis(
            store=store, llm=llm2, book_id=1, snapshot_id=sid,
            task=task2, config=cfg, chapter_numbers=target)
        seen = {int(c["variables"]["chapter_number"]) for c in llm2.calls_of("ADULT_SCENE_DETECT")}
        self.assertEqual(sorted(seen), target)
        cov2 = adult_scene.adult_scene_coverage(store, 1)
        self.assertIn(1, cov2["covered_chapters"])
        self.assertIn(target[0], cov2["covered_chapters"])
        self.assertNotIn(target[0], cov2["missing_chapters"])
        self.assertNotIn(1, cov2["missing_chapters"])

    def test_failed_chapter_not_marked_and_shows_in_coverage(self) -> None:
        store = FakeStore()
        snapshot, _ = seed_book(store)
        sid = int(snapshot["id"])
        cfg = resolve_cfg(store, 1)

        def blocked(variables, llm):
            if int(variables.get("chapter_number") or 0) == 2:
                raise RuntimeError("content policy blocked")
            return _detect_handler(variables, llm)

        task = create_task(store, 1, sid, "ADULT_SCENE")
        adult_scene.run_adult_scene_analysis(
            store=store, llm=FakeLLM(_handlers(blocked)), book_id=1, snapshot_id=sid,
            task=task, config=cfg, chapter_numbers=[1, 2])
        cov = adult_scene.adult_scene_coverage(store, 1)
        self.assertIn(1, cov["covered_chapters"])
        self.assertNotIn(2, cov["covered_chapters"])
        self.assertEqual([x["chapter_number"] for x in cov["failed_chapters"]], [2])
        self.assertNotIn(2, cov["never_scanned_chapters"])
        self.assertIn(2, cov["missing_chapters"])


if __name__ == "__main__":
    unittest.main()
