"""定向复核与修正闭环单测：预览→应用→回滚、自动应用、原创偏好、定位失败、一致性检查。"""

from __future__ import annotations

import unittest

from tests.adaptive_test_support import CHAPTER_SENTENCES, FakeLLM, resolve_cfg, seed_book
from tests.fake_adaptive_store import FakeStore

from app.services.adaptive import consistency, repair


def seed_assets(store: FakeStore) -> dict:
    """构造一本带文风特征资产的示例书，返回上下文。"""

    snapshot, records = seed_book(store)
    snap_id = int(snapshot["id"])
    ref = store.verify_excerpt(snap_id, CHAPTER_SENTENCES[1], chapter_id="ch_0001")
    assert ref is not None
    profile = store.upsert_asset(
        book_id=1, snapshot_id=snap_id, asset_type="style_profile", key="style_profile",
        title="文风画像", content={"features": [], "sample_chapters": [1]},
        scope={"kind": "sampled", "chapters": [1]}, status="provisional",
        evidence_refs=[ref], source_hash=snapshot["source_hash"],
    )
    feature_content = {
        "dimension": "sentence_length", "finding": "短句为主，节奏明快",
        "scope": "stable_general", "applicable_when": "动作场景",
        "evidence": [{"excerpt": CHAPTER_SENTENCES[1], "chapter_id": "ch_0001"}],
        "confidence": "high", "status": "stable",
    }
    feature = store.upsert_asset(
        book_id=1, snapshot_id=snap_id, asset_type="style_feature", key="sentence_length:abc",
        title="句子长度：短句为主", content=feature_content,
        scope={"kind": "sampled", "chapters": [1]}, confidence="high", status="supported",
        evidence_refs=[ref], source_hash=snapshot["source_hash"],
    )
    store.add_dependency(book_id=1, source_asset_id=feature["asset_id"],
                         target_asset_id=profile["asset_id"], dependency_type="part_of",
                         source_revision=1, target_revision=1)
    return {
        "snapshot": snapshot, "snapshot_id": snap_id, "records": records,
        "profile_asset_id": profile["asset_id"], "feature_asset_id": feature["asset_id"],
        "feature_content": feature_content, "config": resolve_cfg(store, 1),
    }


def review_llm(asset_id: str, revised_content: dict, *, feedback_type: str = "factual_correction",
               needs_more: bool = False) -> FakeLLM:
    def interpret(variables, _llm):
        return {
            "feedback_type": feedback_type,
            "summary": "用户指出第1章文风结论有误",
            "user_claim": "第1章并非全是短句",
            "characters": ["林舟"],
            "keywords": ["短句", "节奏"],
            "chapter_hints": [1],
            "suggested_locator": {},
        }

    def source_review(variables, _llm):
        return {
            "verdicts": [{
                "asset_id": asset_id, "verdict": "incorrect",
                "reason": "原文同时存在较长描写句", "evidence": CHAPTER_SENTENCES[1],
            }],
            "revised_claims": [{
                "asset_id": asset_id, "claim": "短句为主",
                "corrected": "短句为主但穿插长句描写", "evidence": CHAPTER_SENTENCES[1],
            }],
            "user_claim_supported": True,
            "needs_more_evidence": needs_more,
            "required_evidence": [],
            "summary": "现有结论部分不准确，需要修正",
        }

    def correction(variables, _llm):
        return {
            "revised_content": revised_content,
            "changed_fields": ["finding"],
            "status": "corrected",
            "evidence": [CHAPTER_SENTENCES[1]],
            "revision_reason": "定向复核修正：短句结论补充长句描写",
        }

    return FakeLLM({
        "USER_FEEDBACK_INTERPRETATION": interpret,
        "TARGETED_SOURCE_REVIEW": source_review,
        "CONCLUSION_CORRECTION": correction,
    })


class TargetedReviewFlowTests(unittest.TestCase):
    def test_preview_apply_rollback_keeps_history(self) -> None:
        store = FakeStore()
        env = seed_assets(store)
        revised = dict(env["feature_content"])
        revised["finding"] = "短句为主，但动作段落穿插长句描写"
        llm = review_llm(env["feature_asset_id"], revised)
        outcome = repair.run_review(
            store=store, llm=llm, book_id=1, snapshot_id=env["snapshot_id"], config=env["config"],
            instruction="第1章文风结论里说全是短句不准确，请核对原文",
            locator={"type": "line_range", "start_line": 2, "end_line": 3},
            target_assets=[env["feature_asset_id"]],
            apply_mode="preview",
        )
        self.assertEqual(outcome["status"], "pending_approval")
        review_id = outcome["review_id"]
        self.assertEqual(len(outcome["patches"]), 1)
        patch = outcome["patches"][0]
        self.assertEqual(patch["status"], "preview")
        self.assertEqual(patch["asset_id"], env["feature_asset_id"])
        self.assertEqual(patch["revision_from"], 1)
        # 预览阶段不修改资产
        asset = store.get_asset(env["feature_asset_id"])
        self.assertEqual(asset["revision"], 1)
        self.assertEqual(asset["content"]["finding"], "短句为主，节奏明快")
        # 差异视图
        diff = repair.review_diff(store, review_id)
        self.assertEqual(diff["status"], "pending_approval")
        self.assertEqual(diff["patches"][0]["changed_fields"], ["finding"])
        self.assertIn("短句为主，但动作段落穿插长句描写", diff["patches"][0]["unified"])
        self.assertTrue(diff["patches"][0]["fields"])
        # 历史记录
        actions = [h["action"] for h in store.list_history(1, review_id=review_id)]
        self.assertIn("review_created", actions)
        self.assertIn("feedback_interpreted", actions)
        self.assertIn("target_located", actions)
        self.assertIn("source_context_loaded", actions)
        self.assertIn("source_reviewed", actions)
        self.assertIn("patch_proposed", actions)
        self.assertNotIn("patch_applied", actions)

        # 应用
        applied = repair.apply_review(store=store, review_id=review_id, actor="tester")
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(len(applied["applied"]), 1)
        self.assertEqual(applied["errors"], [])
        asset2 = store.get_asset(env["feature_asset_id"])
        self.assertEqual(asset2["revision"], 2)
        self.assertEqual(asset2["content"]["finding"], "短句为主，但动作段落穿插长句描写")
        self.assertEqual(asset2["status"], "corrected")
        self.assertEqual(asset2["review_status"], "reviewed")
        self.assertEqual(asset2["actor"], "tester")
        revisions = store.list_asset_revisions(env["feature_asset_id"])
        self.assertEqual([r["revision"] for r in revisions], [1, 2])
        self.assertEqual(revisions[0]["content"]["finding"], "短句为主，节奏明快")
        actions2 = [h["action"] for h in store.list_history(1, review_id=review_id)]
        self.assertIn("patch_applied", actions2)
        self.assertIn("review_apply_finished", actions2)
        # 依赖边：关联资产已同步修正 → 不因主资产更新被误标 stale
        deps = store.list_dependencies(1)
        # 主资产已更新但依赖它的画像资产未同步修正 → 依赖边标记 stale（等待复核）
        self.assertTrue(any(d["status"] == "stale" for d in deps))

        # 回滚：追加新版本恢复旧内容，历史保留
        rolled = repair.rollback_review(store=store, review_id=review_id, actor="tester")
        self.assertEqual(rolled["status"], "rolled_back")
        self.assertEqual(len(rolled["rolled_back"]), 1)
        asset3 = store.get_asset(env["feature_asset_id"])
        self.assertEqual(asset3["revision"], 3)
        self.assertEqual(asset3["content"]["finding"], "短句为主，节奏明快")
        self.assertEqual(asset3["status"], "supported")  # 恢复修正前状态
        self.assertEqual(len(store.list_asset_revisions(env["feature_asset_id"])), 3)
        patch_now = store.get_patch(patch["patch_id"])
        self.assertEqual(patch_now["status"], "rolled_back")
        self.assertTrue(patch_now["rolled_back_at"])
        actions3 = [h["action"] for h in store.list_history(1, review_id=review_id)]
        self.assertIn("patch_rolled_back", actions3)
        self.assertIn("review_rollback_finished", actions3)
        # 回滚后依赖边恢复 fresh
        self.assertTrue(all(d["status"] == "fresh" for d in store.list_dependencies(1)))

    def test_auto_apply_mode(self) -> None:
        store = FakeStore()
        env = seed_assets(store)
        revised = dict(env["feature_content"])
        revised["finding"] = "短句为主，长句用于环境铺陈"
        llm = review_llm(env["feature_asset_id"], revised)
        outcome = repair.run_review(
            store=store, llm=llm, book_id=1, snapshot_id=env["snapshot_id"], config=env["config"],
            instruction="请核对并修正文风结论",
            locator={"type": "line_range", "start_line": 2, "end_line": 3},
            target_assets=[env["feature_asset_id"]],
            apply_mode="auto_apply",
        )
        self.assertEqual(outcome["status"], "applied")
        asset = store.get_asset(env["feature_asset_id"])
        self.assertEqual(asset["revision"], 2)
        self.assertEqual(asset["content"]["finding"], "短句为主，长句用于环境铺陈")
        review = store.get_review(outcome["review_id"])
        self.assertEqual(review["status"], "applied")
        self.assertIn("apply", review["result"])

    def test_user_preference_is_not_fact_correction(self) -> None:
        store = FakeStore()
        env = seed_assets(store)
        llm = FakeLLM({
            "USER_FEEDBACK_INTERPRETATION": lambda v, _l: {
                "feedback_type": "user_preference",
                "summary": "用户希望主角性格更冷峻",
                "user_claim": "在我的改写里林舟应该更冷峻",
                "characters": ["林舟"], "keywords": ["冷峻"], "chapter_hints": [],
                "suggested_locator": {},
            },
        })
        outcome = repair.run_review(
            store=store, llm=llm, book_id=1, snapshot_id=env["snapshot_id"], config=env["config"],
            instruction="我希望改写时林舟性格更冷峻",
            target_assets=[env["feature_asset_id"]],
        )
        self.assertEqual(outcome["status"], "completed")
        self.assertEqual(outcome["result"]["handled_as"], "user_preference")
        self.assertEqual(outcome["patches"], [])
        prefs = store.list_assets(1, asset_type="user_preference")
        self.assertEqual(len(prefs), 1)
        self.assertEqual(prefs[0]["scope"]["kind"], "user_preference")
        # 未修改原著事实资产，也未调用原著复核
        self.assertEqual(store.get_asset(env["feature_asset_id"])["revision"], 1)
        self.assertEqual(len(llm.calls_of("TARGETED_SOURCE_REVIEW")), 0)
        self.assertEqual(len(llm.calls_of("CONCLUSION_CORRECTION")), 0)

    def test_target_unresolved_does_not_read_whole_book(self) -> None:
        store = FakeStore()
        env = seed_assets(store)
        llm = FakeLLM({
            "USER_FEEDBACK_INTERPRETATION": lambda v, _l: {
                "feedback_type": "factual_correction", "summary": "定位不到",
                "user_claim": "", "characters": [], "keywords": [], "chapter_hints": [],
                "suggested_locator": {},
            },
        })
        outcome = repair.run_review(
            store=store, llm=llm, book_id=1, snapshot_id=env["snapshot_id"], config=env["config"],
            instruction="那段紫电雷龙破空而来的描写不对",
            locator={"type": "text_anchor", "text": "紫电雷龙破空而来"},
        )
        self.assertEqual(outcome["status"], "target_unresolved")
        self.assertEqual(outcome["patches"], [])
        self.assertEqual(len(llm.calls_of("TARGETED_SOURCE_REVIEW")), 0)
        review = store.get_review(outcome["review_id"])
        self.assertEqual(review["status"], "target_unresolved")
        self.assertEqual(review["result"]["location"]["status"], "target_unresolved")

    def test_needs_more_evidence_marks_needs_review_when_no_patch(self) -> None:
        store = FakeStore()
        env = seed_assets(store)
        llm = FakeLLM({
            "USER_FEEDBACK_INTERPRETATION": lambda v, _l: {
                "feedback_type": "factual_correction", "summary": "证据不足",
                "user_claim": "", "characters": ["林舟"], "keywords": ["短句"],
                "chapter_hints": [1], "suggested_locator": {},
            },
            "TARGETED_SOURCE_REVIEW": lambda v, _l: {
                "verdicts": [], "revised_claims": [], "user_claim_supported": False,
                "needs_more_evidence": True,
                "required_evidence": [{"chapter_id": "ch_0002", "start_line": 8, "end_line": 11}],
                "summary": "当前证据不足",
            },
        })
        outcome = repair.run_review(
            store=store, llm=llm, book_id=1, snapshot_id=env["snapshot_id"], config=env["config"],
            instruction="第1章的节奏判断需要复核",
            locator={"type": "line_range", "start_line": 2, "end_line": 3},
            auto_expand=True,
        )
        self.assertEqual(outcome["status"], "needs_review")
        self.assertEqual(outcome["patches"], [])
        # 允许在预算内自适应回读（最多 2 轮），并记录扩展历史
        actions = [h["action"] for h in store.list_history(1, review_id=outcome["review_id"])]
        self.assertIn("adaptive_context_expanded", actions)
        result = store.get_review(outcome["review_id"])["result"]
        self.assertEqual(result["context"]["expansion_rounds"], 1)
        self.assertIn("ch_0002", result["context"]["extra_chapters"])


class ConsistencyCheckTests(unittest.TestCase):
    def test_deterministic_and_llm_consistency_actions(self) -> None:
        store = FakeStore()
        env = seed_assets(store)
        # 构造一条伪造 full-book 的文风资产 + 一条未通过回查的证据
        bad_style = store.upsert_asset(
            book_id=1, snapshot_id=env["snapshot_id"], asset_type="style_profile",
            key="style_profile_bad", title="伪造全书画像",
            content={"features": [{"dimension": "rhythm", "finding": "x"}]},
            scope={"kind": "full-book", "chapters": [1, 7]}, status="supported",
            evidence_refs=[], source_hash=env["snapshot"]["source_hash"],
        )
        bad_outline = store.upsert_asset(
            book_id=1, snapshot_id=env["snapshot_id"], asset_type="chapter_outline",
            key="ch_0099", title="越界细纲",
            content={"chapter_number": 99, "summary": "不存在的章节"},
            scope={"kind": "range", "chapters": [99, 99]}, status="supported",
            evidence_refs=[{"verified": False, "chapter_id": "ch_0001",
                            "start_line": 0, "end_line": 0, "excerpt": "伪造证据"}],
            source_hash=env["snapshot"]["source_hash"],
        )
        llm = FakeLLM({
            "LOGICAL_CONSISTENCY_CHECK": lambda v, _l: {
                "conflicts": [{
                    "kind": "event_chronology", "asset_ids": [env["feature_asset_id"]],
                    "description": "第1章时间线与事件卡存在矛盾", "severity": "medium",
                    "suggested_action": "mark_conflict",
                }],
                "summary": "发现 1 项模型判定冲突",
            },
        })
        result = consistency.run_consistency_check(
            store=store, book_id=1, snapshot_id=env["snapshot_id"], llm=llm,
            config=env["config"], use_llm=True, apply_actions=False,
        )
        kinds = {f["kind"] for f in result["report"]["findings"]}
        self.assertIn("style_feature_scope", kinds)
        self.assertIn("chapter_outline", kinds)
        self.assertIn("evidence_reference", kinds)
        self.assertIn("event_chronology", kinds)
        self.assertEqual(result["report"]["llm_count"], 1)
        self.assertGreaterEqual(result["report"]["deterministic_count"], 3)
        self.assertEqual(result["applied_actions"], [])
        # 未应用动作时状态不变
        self.assertEqual(store.get_asset(bad_style["asset_id"])["status"], "supported")
        report_asset = store.get_asset(result["asset_id"])
        self.assertEqual(report_asset["asset_type"], "consistency_report")
        self.assertEqual(report_asset["status"], "needs_review")
        # 应用动作：high/medium 且 mark_conflict/downgrade/invalidate 的资产被标记
        applied = consistency.run_consistency_check(
            store=store, book_id=1, snapshot_id=env["snapshot_id"], llm=None,
            config=env["config"], use_llm=False, apply_actions=True,
        )
        self.assertTrue(applied["applied_actions"])
        statuses = {a["asset_id"]: store.get_asset(a["asset_id"])["status"] for a in applied["applied_actions"]}
        self.assertIn(bad_style["asset_id"], statuses)
        self.assertEqual(store.get_asset(bad_style["asset_id"])["status"], "needs_review")
        self.assertEqual(store.get_asset(bad_outline["asset_id"])["status"], "needs_review")
        self.assertIn("consistency_check", [h["action"] for h in store.list_history(1)])


if __name__ == "__main__":
    unittest.main()
