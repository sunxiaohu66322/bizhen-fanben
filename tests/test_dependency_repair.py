"""依赖传播、乐观锁冲突与回滚冲突单测。"""

from __future__ import annotations

import unittest

from tests.adaptive_test_support import CHAPTER_SENTENCES, FakeLLM, resolve_cfg, seed_book
from tests.fake_adaptive_store import FakeStore

from app.services.adaptive import repair


def seed_dependency_env(store: FakeStore) -> dict:
    snapshot, _records = seed_book(store)
    snap_id = int(snapshot["id"])
    ref = store.verify_excerpt(snap_id, CHAPTER_SENTENCES[1], chapter_id="ch_0001")
    assert ref is not None
    source = store.upsert_asset(
        book_id=1, snapshot_id=snap_id, asset_type="chapter_outline", key="ch_0001",
        title="第1章 简明细纲",
        content={
            "chapter_id": "ch_0001", "chapter_number": 1, "chapter_title": "初入山门",
            "summary": "林舟站在山门前，准备入宗。",
            "key_events": ["林舟抵达山门"], "character_changes": [], "important_setup": [],
            "next_chapter_hook": "", "evidence_refs": [ref], "confidence": "medium",
        },
        scope={"kind": "range", "chapters": [1, 1]}, confidence="medium", status="supported",
        evidence_refs=[ref], revision_reason="范围细纲", source_hash=snapshot["source_hash"],
    )
    dependent = store.upsert_asset(
        book_id=1, snapshot_id=snap_id, asset_type="chapter_outline_range",
        key="range_0001_0001", title="范围细纲 第1—1章",
        content={
            "chapter_start": 1, "chapter_end": 1, "chapters_total": 1, "chapters_outlined": 1,
            "chapters": [{"chapter_number": 1, "asset_id": source["asset_id"], "revision": 1}],
            "reused_events": 0, "failed_batches": [],
        },
        scope={"kind": "range", "chapters": [1, 1]}, confidence="medium", status="supported",
        evidence_refs=[], revision_reason="范围细纲汇总", source_hash=snapshot["source_hash"],
    )
    store.add_dependency(book_id=1, source_asset_id=source["asset_id"],
                         target_asset_id=dependent["asset_id"], dependency_type="summarized_by",
                         source_revision=1, target_revision=1)
    return {
        "snapshot": snapshot, "snapshot_id": snap_id,
        "source_id": source["asset_id"], "dependent_id": dependent["asset_id"],
        "source_content": source["asset"]["content"],
        "dependent_content": dependent["asset"]["content"],
        "config": resolve_cfg(store, 1),
    }


def propagation_llm(env: dict, *, propagate_need_repair: bool = True) -> FakeLLM:
    new_source = {
        "chapter_id": "ch_0001", "chapter_number": 1, "chapter_title": "初入山门",
        "summary": "林舟背着旧布包站在青石阶前，守门老者放他入宗。",
        "key_events": ["林舟抵达山门", "老者放行"], "character_changes": [],
        "important_setup": ["山门"], "next_chapter_hook": "外门杂役",
        "evidence_refs": [{"verified": True}], "confidence": "high",
    }
    new_dependent = {
        "chapter_start": 1, "chapter_end": 1, "chapters_total": 1, "chapters_outlined": 1,
        "chapters": [{"chapter_number": 1, "asset_id": env["source_id"], "revision": 2}],
        "reused_events": 0, "failed_batches": [],
        "note": "已同步修正",
    }
    return FakeLLM({
        "USER_FEEDBACK_INTERPRETATION": lambda v, _l: {
            "feedback_type": "factual_correction", "summary": "第1章细纲遗漏老者放行",
            "user_claim": "第1章不只是站在山门前", "characters": ["林舟"],
            "keywords": ["山门"], "chapter_hints": [1], "suggested_locator": {},
        },
        "TARGETED_SOURCE_REVIEW": lambda v, _l: {
            "verdicts": [{"asset_id": env["source_id"], "verdict": "partially_correct",
                          "reason": "遗漏守门老者放行的关键动作"}],
            "revised_claims": [{"asset_id": env["source_id"], "claim": "林舟站在山门前准备入宗",
                                "corrected": "守门老者已放林舟入宗"}],
            "user_claim_supported": True, "needs_more_evidence": False,
            "summary": "第1章细纲需要补充",
        },
        "CONCLUSION_CORRECTION": lambda v, _l: {
            "revised_content": new_source, "changed_fields": ["summary", "key_events"],
            "status": "corrected", "evidence": [CHAPTER_SENTENCES[1]],
            "revision_reason": "定向修正：补充守门老者放行",
        },
        "DEPENDENCY_IMPACT_ANALYSIS": lambda v, _l: {
            "impacted": [{
                "asset_id": env["dependent_id"], "need_repair": propagate_need_repair,
                "reason": "范围细纲引用了旧的章节摘要", "repair_hint": "同步更新章节摘要文字",
            }],
            "not_impacted": [],
        },
        "INCREMENTAL_ASSET_REPAIR": lambda v, _l: {
            "revised_content": new_dependent, "changed_fields": ["chapters", "note"],
            "evidence": [CHAPTER_SENTENCES[1]], "revision_reason": "同步修正范围细纲",
        },
    })


class DependencyPropagationTests(unittest.TestCase):
    def test_propagation_creates_dependent_patch_and_repaired_status(self) -> None:
        store = FakeStore()
        env = seed_dependency_env(store)
        llm = propagation_llm(env)
        outcome = repair.run_review(
            store=store, llm=llm, book_id=1, snapshot_id=env["snapshot_id"], config=env["config"],
            instruction="第1章细纲遗漏了守门老者放行的情节，请核对原文",
            locator={"type": "line_range", "start_line": 2, "end_line": 4},
            target_assets=[env["source_id"]], propagate_changes=True, apply_mode="preview",
        )
        self.assertEqual(outcome["status"], "pending_approval")
        patches = outcome["patches"]
        self.assertEqual(len(patches), 2)
        main_patch = next(p for p in patches if p["asset_id"] == env["source_id"])
        dep_patch = next(p for p in patches if p["asset_id"] == env["dependent_id"])
        self.assertEqual(main_patch["status"], "preview")
        self.assertEqual(dep_patch["status"], "preview")
        self.assertEqual(dep_patch["diff"]["propagated_from"], env["source_id"])
        self.assertEqual(dep_patch["diff"]["propagated_from_patch"], main_patch["patch_id"])
        self.assertIn("chapters", dep_patch["diff"]["changed_fields"])
        result = store.get_review(outcome["review_id"])["result"]
        self.assertEqual(result["patch_ids"], [main_patch["patch_id"]])
        self.assertEqual(result["dependent_patch_ids"], [dep_patch["patch_id"]])
        self.assertTrue(result["impact"])
        actions = [h["action"] for h in store.list_history(1, review_id=outcome["review_id"])]
        self.assertIn("dependency_analyzed", actions)
        self.assertIn("dependent_patch_proposed", actions)

        applied = repair.apply_review(store=store, review_id=outcome["review_id"], actor="tester")
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(len(applied["applied"]), 2)
        self.assertEqual(applied["errors"], [])
        # 主补丁先于传播补丁应用
        self.assertEqual(applied["applied"][0]["asset_id"], env["source_id"])
        self.assertEqual(applied["applied"][1]["asset_id"], env["dependent_id"])
        self.assertEqual(store.get_asset(env["source_id"])["revision"], 2)
        self.assertEqual(store.get_asset(env["dependent_id"])["revision"], 2)
        self.assertEqual(store.get_asset(env["source_id"])["content"]["summary"],
                         "林舟背着旧布包站在青石阶前，守门老者放他入宗。")
        self.assertEqual(store.get_asset(env["dependent_id"])["content"]["note"], "已同步修正")
        deps = store.list_dependencies(1)
        self.assertEqual(len(deps), 1)
        self.assertEqual(deps[0]["status"], "repaired")

        # 回滚：先回滚传播补丁，再回滚主补丁；版本继续追加
        rolled = repair.rollback_review(store=store, review_id=outcome["review_id"], actor="tester")
        self.assertEqual(rolled["status"], "rolled_back")
        self.assertEqual(len(rolled["rolled_back"]), 2)
        self.assertEqual(rolled["errors"], [])
        self.assertEqual(rolled["rolled_back"][0]["asset_id"], env["dependent_id"])
        self.assertEqual(store.get_asset(env["source_id"])["revision"], 3)
        self.assertEqual(store.get_asset(env["dependent_id"])["revision"], 3)
        self.assertEqual(store.get_asset(env["source_id"])["content"]["summary"],
                         "林舟站在山门前，准备入宗。")
        self.assertEqual(store.get_asset(env["dependent_id"])["content"]["chapters"][0]["revision"], 1)
        self.assertEqual(store.list_dependencies(1)[0]["status"], "fresh")

    def test_no_propagation_when_disabled_or_not_impacted(self) -> None:
        store = FakeStore()
        env = seed_dependency_env(store)
        llm = propagation_llm(env)
        outcome = repair.run_review(
            store=store, llm=llm, book_id=1, snapshot_id=env["snapshot_id"], config=env["config"],
            instruction="第1章细纲遗漏守门老者放行",
            locator={"type": "line_range", "start_line": 2, "end_line": 4},
            target_assets=[env["source_id"]], propagate_changes=False, apply_mode="preview",
        )
        self.assertEqual(len(outcome["patches"]), 1)
        self.assertEqual(len(llm.calls_of("DEPENDENCY_IMPACT_ANALYSIS")), 0)
        # 主资产应用后，未同步的依赖边应标记 stale
        repair.apply_review(store=store, review_id=outcome["review_id"], actor="tester")
        self.assertEqual(store.list_dependencies(1)[0]["status"], "stale")

        # 影响分析判定不需要修正时不生成传播补丁
        store2 = FakeStore()
        env2 = seed_dependency_env(store2)
        llm2 = propagation_llm(env2, propagate_need_repair=False)
        outcome2 = repair.run_review(
            store=store2, llm=llm2, book_id=1, snapshot_id=env2["snapshot_id"], config=env2["config"],
            instruction="第1章细纲遗漏守门老者放行",
            locator={"type": "line_range", "start_line": 2, "end_line": 4},
            target_assets=[env2["source_id"]], propagate_changes=True, apply_mode="preview",
        )
        self.assertEqual(len(outcome2["patches"]), 1)
        self.assertEqual(len(llm2.calls_of("INCREMENTAL_ASSET_REPAIR")), 0)


class OptimisticLockTests(unittest.TestCase):
    def _run_preview(self, store: FakeStore, env: dict) -> dict:
        llm = propagation_llm(env)
        return repair.run_review(
            store=store, llm=llm, book_id=1, snapshot_id=env["snapshot_id"], config=env["config"],
            instruction="第1章细纲遗漏守门老者放行",
            locator={"type": "line_range", "start_line": 2, "end_line": 4},
            target_assets=[env["source_id"]], propagate_changes=False, apply_mode="preview",
        )

    def test_apply_rejected_on_revision_conflict(self) -> None:
        store = FakeStore()
        env = seed_dependency_env(store)
        outcome = self._run_preview(store, env)
        patch_id = outcome["patches"][0]["patch_id"]
        # 模拟其他流程先更新了同一资产
        asset = store.get_asset(env["source_id"])
        store.append_asset_revision(
            asset_id=env["source_id"], book_id=1, snapshot_id=env["snapshot_id"],
            asset_type=asset["asset_type"], asset_key=asset["asset_key"], title=asset["title"],
            content={**asset["content"], "summary": "并发修改后的摘要"},
            scope=asset["scope"], confidence="high", status="corrected",
            evidence_refs=asset["evidence_refs"], revision_reason="并发修改", actor="other",
            expected_revision=1,
        )
        result = repair.apply_review(store=store, review_id=outcome["review_id"], actor="tester")
        self.assertEqual(result["applied"], [])
        self.assertEqual(len(result["errors"]), 1)
        self.assertIn("revision_conflict", result["errors"][0]["error"])
        self.assertEqual(result["status"], "apply_failed")
        patch = store.get_patch(patch_id)
        self.assertEqual(patch["status"], "rejected")
        self.assertEqual(store.get_asset(env["source_id"])["revision"], 2)
        self.assertEqual(store.get_asset(env["source_id"])["content"]["summary"], "并发修改后的摘要")
        actions = [h["action"] for h in store.list_history(1, review_id=outcome["review_id"])]
        self.assertIn("patch_rejected", actions)

    def test_rollback_rejected_when_newer_revision_exists(self) -> None:
        store = FakeStore()
        env = seed_dependency_env(store)
        llm = propagation_llm(env)
        outcome = repair.run_review(
            store=store, llm=llm, book_id=1, snapshot_id=env["snapshot_id"], config=env["config"],
            instruction="第1章细纲遗漏守门老者放行",
            locator={"type": "line_range", "start_line": 2, "end_line": 4},
            target_assets=[env["source_id"]], propagate_changes=False, apply_mode="auto_apply",
        )
        self.assertEqual(outcome["status"], "applied")
        asset = store.get_asset(env["source_id"])
        self.assertEqual(asset["revision"], 2)
        # 修正之后又产生了更新版本（例如另一次修正）
        store.append_asset_revision(
            asset_id=env["source_id"], book_id=1, snapshot_id=env["snapshot_id"],
            asset_type=asset["asset_type"], asset_key=asset["asset_key"], title=asset["title"],
            content={**asset["content"], "summary": "后续修订版本"},
            scope=asset["scope"], confidence="high", status="corrected",
            evidence_refs=asset["evidence_refs"], revision_reason="后续修订", actor="other",
            expected_revision=2,
        )
        rolled = repair.rollback_review(store=store, review_id=outcome["review_id"], actor="tester")
        self.assertEqual(rolled["rolled_back"], [])
        self.assertEqual(len(rolled["errors"]), 1)
        self.assertIn("rollback_conflict", rolled["errors"][0]["error"])
        self.assertEqual(rolled["status"], "applied")
        self.assertEqual(store.get_asset(env["source_id"])["revision"], 3)
        self.assertEqual(store.get_asset(env["source_id"])["content"]["summary"], "后续修订版本")
        patch = store.list_patches(outcome["review_id"])[0]
        self.assertEqual(patch["status"], "applied")
        actions = [h["action"] for h in store.list_history(1, review_id=outcome["review_id"])]
        self.assertIn("rollback_conflict", actions)


if __name__ == "__main__":
    unittest.main()
