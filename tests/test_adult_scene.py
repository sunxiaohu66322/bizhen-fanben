"""成人场景专项分析（ADULT_SCENE）测试：识别→细读→汇总资产、证据回查、幂等与状态。"""

from __future__ import annotations

import json
import unittest

from app.services.adaptive import adult_scene
from tests.adaptive_test_support import (
    SAMPLE_TEXT,
    FakeLLM,
    create_task,
    resolve_cfg,
    seed_book,
)
from tests.fake_adaptive_store import FakeStore


SENTENCE = "清晨的山雾还未散去，林舟背着旧布包站在青石阶前。"


def _detect_handler(variables, _llm):
    number = int(variables.get("chapter_number") or 0)
    if number != 1:
        return {"chapter_number": number, "scenes": [], "chapter_has_adult_scene": False, "notes": []}
    items = json.loads(variables.get("excerpts") or "[]")
    if not items:
        return {"scenes": []}
    first = items[0]
    last = items[1] if len(items) > 1 else items[0]
    return {
        "chapter_number": 1,
        "scenes": [{
            "local_id": "s1", "title": "入门试炼",
            "paragraph_ids": [first["paragraph_id"], last["paragraph_id"]],
            "start_line": first["start_line"], "end_line": last["end_line"],
            "scene_category": "暧昧挑逗", "classification": "explicit",
            "participants": ["林舟"], "narrative_function": "测试场景功能",
            "summary": "测试场景", "confidence": "high",
        }],
        "chapter_has_adult_scene": True, "notes": [],
    }


def _analyze_handler(variables, _llm):
    return {
        "scene_title": "入门试炼", "scene_category": "暧昧挑逗", "classification": "explicit",
        "participants": [{"name": "林舟", "role": "主动方", "agency": "主动", "state": "紧张"}],
        "relationship_context": "守门人与新人", "narrative_function": "测试功能", "plot_role": "人物塑造",
        "location_and_atmosphere": "山门清晨", "pov_and_narration": "第三人称",
        "pacing": {"scene_chars": 100, "paragraph_count": 2, "rhythm": "渐进", "notes": "铺垫"},
        "emotional_arc": "紧张到期待", "scene_beats": [
            {"beat": "试探", "description": "描写动作", "evidence": SENTENCE},
        ],
        "sensory_channels": ["视觉", "触觉"],
        "explicit_style": {"directness": "混合", "vocabulary": ["呼吸", "触碰"],
                            "anaphora_or_rhythm": "短句", "dirty_talk": ""},
        "language_features": ["短句推进"], "reusable_techniques": ["动作带情绪"],
        "patterns": ["渐进试探"], "lead_in": "以环境切入", "exit_and_afterglow": "以对白收束",
        "evidence": [SENTENCE, "不存在的伪造证据句子"],
        "uncertainties": [], "confidence": "high",
    }


def _merge_handler(variables, _llm):
    return {
        "categories": [{"category": "暧昧挑逗", "description": "描述", "narrative_functions": ["测试"],
                        "common_features": ["短句"], "scene_ids": [], "chapter_range": [1, 1],
                        "confidence": "medium"}],
        "patterns": [{"pattern_id": "p_001", "name": "渐进试探", "description": "描述",
                      "trigger_conditions": "关系初起", "beat_structure": ["试探", "推进"],
                      "language_features": ["短句"], "scene_ids": [], "confidence": "medium"}],
        "style_profile": {"overview": "概览", "dimensions": [
            {"dimension": "节奏与篇幅", "finding": "短促", "examples": ["短句"],
             "chapter_numbers": [1], "confidence": "medium"}],
            "diction": "日常词", "sentence_rhythm": "短句", "sensory_focus": ["视觉"],
            "explicit_style": "混合", "reusable_techniques": ["动作带情绪"], "uncertainties": []},
        "distribution": {"scene_count": 1}, "evidence_scene_ids": [], "summary": "测试",
    }


class AdultSceneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = FakeStore()
        self.snapshot, _ = seed_book(self.store)
        self.sid = int(self.snapshot["id"])
        self.cfg = resolve_cfg(self.store, 1)
        self.llm = FakeLLM({
            "ADULT_SCENE_DETECT": _detect_handler,
            "ADULT_SCENE_ANALYZE": _analyze_handler,
            "ADULT_SCENE_PATTERN_MERGE": _merge_handler,
        })

    def _run(self, **kwargs):
        task = create_task(self.store, 1, self.sid, "ADULT_SCENE")
        return adult_scene.run_adult_scene_analysis(
            store=self.store, llm=self.llm, book_id=1, snapshot_id=self.sid,
            task=task, config=self.cfg, **kwargs)

    def test_adult_scene_produces_all_asset_types_and_verifies_evidence(self) -> None:
        result = self._run(chapter_start=1, chapter_end=1)
        self.assertEqual(result["sampling_status"], "requested_range")
        self.assertGreaterEqual(result["scenes_total"], 1)
        assets = self.store.list_assets(1, limit=300)
        by_type: dict[str, list] = {}
        for asset in assets:
            by_type.setdefault(asset["asset_type"], []).append(asset)
        for required in ("adult_scene_index", "adult_scene_category", "adult_scene_pattern",
                         "adult_scene_style_profile", "adult_scene_distribution"):
            self.assertIn(required, by_type, required)
        scene = by_type["adult_scene_index"][0]
        content = scene["content"]
        self.assertEqual(content["chapter_number"], 1)
        self.assertIn("source_location", content)
        self.assertTrue(content["source_location"]["paragraph_ids"])
        self.assertEqual(content["evidence_status"], "verified")
        self.assertEqual(content["analysis_revision"], "adult-v2")
        # 伪造的第二条证据被丢弃，只保留真实回查的那一条
        self.assertTrue(scene["evidence_refs"])
        self.assertTrue(all("start_line" in ref for ref in scene["evidence_refs"]))
        self.assertEqual(content["dropped_evidence"], 1)

    def test_sampled_run_records_sampling_status_and_status_endpoint(self) -> None:
        result = self._run()
        self.assertEqual(result["sampling_status"], "sampled")
        self.assertGreaterEqual(result["chapters_requested"], 1)
        status = adult_scene.adult_scene_status(self.store, 1)
        self.assertGreaterEqual(status["scenes"], 1)
        self.assertIn("暧昧挑逗", status["by_category"])
        self.assertTrue(status["style_profile"])
        self.assertIn("coverage_note", status)
        listed = adult_scene.adult_scene_list(self.store, 1)
        self.assertEqual(len(listed), status["scenes"])
        self.assertEqual(adult_scene.adult_scene_list(self.store, 1, scene_category="不存在"), [])

    def test_idempotent_rerun_does_not_duplicate_assets(self) -> None:
        self._run(chapter_start=1, chapter_end=1)
        first_count = len(self.store.list_assets(1, limit=500))
        first_assets = self.store.list_assets(1, limit=500)
        self._run(chapter_start=1, chapter_end=1)
        second_assets = self.store.list_assets(1, limit=500)
        self.assertEqual(len(second_assets), first_count)
        # 相同内容重跑不应新增 revision
        self.assertEqual(
            {a["asset_id"]: a["revision"] for a in first_assets},
            {a["asset_id"]: a["revision"] for a in second_assets},
        )

    def test_no_adult_scene_chapter_completes_without_failure(self) -> None:
        result = self._run(chapter_start=2, chapter_end=2)
        self.assertEqual(result["scenes_this_run"], 0)
        self.assertEqual(result["failures"], [])

    def test_unverified_evidence_marks_needs_review(self) -> None:
        self.llm.handlers["ADULT_SCENE_ANALYZE"] = lambda variables, _llm: {
            "scene_title": "伪造证据场景", "scene_category": "其他", "classification": "explicit",
            "scene_beats": [{"beat": "试探", "description": "无", "evidence": "完全编造的原文短句"}],
            "evidence": ["完全编造的原文短句"], "confidence": "high",
        }
        self._run(chapter_start=1, chapter_end=1)
        scenes = self.store.list_assets(1, asset_type="adult_scene_index")
        self.assertTrue(scenes)
        content = scenes[0]["content"]
        self.assertEqual(content["evidence_status"], "unverified")
        self.assertEqual(scenes[0]["status"], "needs_review")
        self.assertEqual(content["confidence"], "low")

    def test_plot_skim_keeps_explicit_paragraphs_by_default(self) -> None:
        from app.services.adaptive import plot as plot_mod

        para = {"start_line": 10, "text": "他伸手解开她的衣扣，低声喘息，指尖滑过赤裸的肌肤。"}
        material, _chars, stats = plot_mod.select_skim_material(
            {"text": "第1章 测试\n正文", "start_line": 1}, density="high",
            config=self.cfg, paragraphs=[para])
        self.assertEqual(stats["explicit_skipped"], 1)
        self.assertIn("解开她的衣扣", material)

    def test_ambiguous_ordinary_scene_is_filtered_without_cues(self) -> None:
        candidates = [{"paragraph_id": "p_001", "start_line": 1, "end_line": 1,
                       "paragraph_index": 1, "text": "清晨的药铺里晒着黄芪，陈默认真地记着药方。"}]
        scenes = adult_scene._normalise_detection({
            "scenes": [{"paragraph_ids": ["p_001"], "start_line": 1, "end_line": 1,
                        "scene_category": "其他", "classification": "ambiguous",
                        "confidence": "low"}]
        }, candidates)
        self.assertEqual(scenes, [])

    def test_fallback_merge_produces_patterns_and_style_profile(self) -> None:
        scenes = [{
            "scene_id": "s1", "scene_category": "前戏调情", "chapter_number": 1,
            "patterns": ["渐进试探"], "language_features": ["短句推进"],
            "reusable_techniques": ["动作带情绪"], "scene_beats": [{"beat": "试探"}],
            "explicit_style": {"directness": "混合", "vocabulary": ["呼吸", "触碰"]},
            "pacing": {"rhythm": "渐进", "notes": "先试探后推进"},
            "sensory_channels": ["触觉", "视觉"],
        }]
        merged = adult_scene._fallback_merge(scenes)
        self.assertEqual(merged["patterns"][0]["name"], "渐进试探")
        self.assertEqual(merged["categories"][0]["scene_count"] if "scene_count" in merged["categories"][0]
                         else len(merged["categories"][0]["scene_ids"]), 1)
        self.assertTrue(merged["style_profile"]["dimensions"])
        self.assertIn("呼吸", merged["style_profile"]["diction"])


if __name__ == "__main__":
    unittest.main()
