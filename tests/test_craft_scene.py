"""文戏 / 性爱戏细读（CRAFT_SCENE）测试：逐章观察、证据回查、档案聚合与幂等。"""

from __future__ import annotations

import unittest

from app.services.adaptive import craft_scene
from tests.adaptive_test_support import FakeLLM, create_task, resolve_cfg, seed_book
from tests.fake_adaptive_store import FakeStore

WENXI_EXCERPT = "守门的老者打量了他一番，淡淡说道：“根骨尚可，进去吧。”"
XINGXI_EXCERPT = "林舟在竹影下练剑，一招一式都很认真。"


def _wenxi_handler(variables, _llm):
    return {
        "chapter_number": variables.get("chapter_number"),
        "summary": "以对话交代入门资格",
        "scene_count": 1,
        "observations": [
            {"dimension": "对话功能", "finding": "用一句简短许可完成入门筛选",
             "example": WENXI_EXCERPT, "effect": "建立等级差与冷面善意的基调",
             "reusable_technique": "用考官一句短评替代大段筛选过程", "confidence": "high"},
            {"dimension": "伪造维度", "finding": "这条证据不存在应被标为未验证",
             "example": "原文里根本没有这句话", "confidence": "low"},
        ],
        "strongest_excerpt": WENXI_EXCERPT,
        "uncertainties": [],
    }


def _xingxi_handler(variables, _llm):
    return {
        "chapter_number": variables.get("chapter_number"),
        "summary": "性爱戏点缀镜头写法",
        "scene_count": 1,
        "observations": [
            {"dimension": "点缀式色情镜头", "finding": "用一句点到为止的镜头提升氛围",
             "example": XINGXI_EXCERPT, "effect": "让读者感受到色情氛围",
             "reusable_technique": "一句色情点缀镜头即可提升场景氛围", "confidence": "high"}
        ],
        "strongest_excerpt": XINGXI_EXCERPT,
        "uncertainties": [],
    }


class CraftSceneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = FakeStore()
        self.snapshot, _ = seed_book(self.store)
        self.sid = int(self.snapshot["id"])
        self.cfg = resolve_cfg(self.store, 1)
        self.llm = FakeLLM({"WENXI_ANALYSIS": _wenxi_handler, "XINGXI_ANALYSIS": _xingxi_handler})

    def _run(self, **kwargs):
        task = create_task(self.store, 1, self.sid, "CRAFT_SCENE")
        return craft_scene.run_craft_scene_analysis(
            store=self.store, llm=self.llm, book_id=1, snapshot_id=self.sid,
            task=task, config=self.cfg, **kwargs)

    def test_craft_scene_builds_chapter_assets_and_profiles(self) -> None:
        result = self._run(chapter_start=1, chapter_end=1)
        self.assertEqual(result["sampling_status"], "requested_range")
        self.assertEqual(result["failures"], [])
        self.assertTrue(result["profiles"]["wenxi"]["asset_id"])
        self.assertTrue(result["profiles"]["xingxi"]["asset_id"])
        assets = self.store.list_assets(1, limit=300)
        types = {a["asset_type"] for a in assets}
        for required in ("wenxi_chapter", "xingxi_chapter", "wenxi_profile", "xingxi_profile"):
            self.assertIn(required, types, required)
        wenxi = next(a for a in assets if a["asset_type"] == "wenxi_profile")
        content = wenxi["content"]
        self.assertEqual(content["kind"], "wenxi")
        self.assertTrue(content["dimensions"])
        self.assertTrue(content["reusable_techniques"])
        self.assertEqual(content["chapters_analyzed"], 1)
        self.assertGreaterEqual(content["verified_observation_count"], 1)
        # 伪造证据不进入 evidence_refs
        self.assertFalse(any("根本没有" in str(ref) for ref in wenxi["evidence_refs"]))
        self.assertTrue(any("根骨尚可" in str(ref.get("excerpt")) for ref in wenxi["evidence_refs"]))
        self.assertIn("coverage_note", content)

    def test_sampled_run_and_idempotent_rerun(self) -> None:
        result = self._run()
        self.assertEqual(result["sampling_status"], "sampled")
        self.assertGreaterEqual(result["chapters_processed"], 1)
        first = {a["asset_id"]: a["revision"] for a in self.store.list_assets(1, limit=500)}
        self._run()
        second = {a["asset_id"]: a["revision"] for a in self.store.list_assets(1, limit=500)}
        self.assertEqual(first, second)

    def test_status_reports_both_profiles(self) -> None:
        self._run(chapter_start=1, chapter_end=1)
        status = craft_scene.craft_scene_status(self.store, 1)
        self.assertTrue(status["wenxi"]["profile_ready"])
        self.assertTrue(status["xingxi"]["profile_ready"])
        self.assertGreaterEqual(status["wenxi"]["verified_observation_count"], 1)


if __name__ == "__main__":
    unittest.main()
