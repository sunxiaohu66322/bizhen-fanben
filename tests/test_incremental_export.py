"""导出包单测：初次包 YTX/YXH 契约、增量包、修正包与预检（不伪造 full-book）。"""

from __future__ import annotations

import io
import json
import re
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace

from tests.adaptive_test_support import CHAPTER_SENTENCES, FakeLLM, create_task, resolve_cfg, seed_book
from tests.fake_adaptive_store import FakeStore

from app.prompts.longform import current as lf_prompts
from app.services.adaptive import (
    characters,
    content_index,
    export_pkg,
    outline_range,
    plot,
    repair,
    style,
)

UUID_V4_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")


def build_full_book(store: FakeStore, settings: SimpleNamespace) -> dict:
    """运行完整自适应流水线（假模型），生成用于导出的资产集合。"""

    snapshot, records = seed_book(store, title="测试仙途")
    snap_id = int(snapshot["id"])
    cfg = resolve_cfg(store, 1)
    llm = FakeLLM()
    style.run_style_sample(store=store, llm=llm, book_id=1, snapshot_id=snap_id,
                           task=create_task(store, 1, snap_id, "STYLE_SAMPLE"), config=cfg)
    plot.run_plot_skim(store=store, llm=llm, book_id=1, snapshot_id=snap_id,
                       task=create_task(store, 1, snap_id, "PLOT_SKIM"), config=cfg)
    plot.run_global_outline(store=store, llm=llm, book_id=1, snapshot_id=snap_id,
                            task=create_task(store, 1, snap_id, "GLOBAL_OUTLINE"), config=cfg,
                            book_title="测试仙途")
    outline_range.run_outline_range(
        store=store, llm=llm, book_id=1, snapshot_id=snap_id,
        task=create_task(store, 1, snap_id, "OUTLINE_RANGE"), config=cfg,
        chapter_start=1, chapter_end=3,
    )
    characters.run_character_update(
        store=store, llm=llm, book_id=1, snapshot_id=snap_id,
        task=create_task(store, 1, snap_id, "CHARACTER_UPDATE"), config=cfg,
    )
    content_index.run_content_index(
        store=store, llm=llm, book_id=1, snapshot_id=snap_id,
        task=create_task(store, 1, snap_id, "CONTENT_INDEX"), config=cfg,
    )
    return {"snapshot": snapshot, "snapshot_id": snap_id, "config": cfg}


def read_zip(path: str) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


class ExportPackageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = SimpleNamespace(data_converted_dir=self.tmp.name)
        self.store = FakeStore()
        self.env = build_full_book(self.store, self.settings)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_initial_export_contract_and_validation(self) -> None:
        res = export_pkg.export_initial(self.store, book_id=1, settings=self.settings)
        self.assertTrue(Path(res["zip"]).is_file())
        self.assertTrue(Path(res["dir"]).is_dir())
        blobs = read_zip(res["zip"])
        expected = {
            "style-analysis.json", "style-analysis.md", "style-assets.json",
            "method-assets.json", "method-report.md", "拆书说明.txt", "progress.json",
            "manifest.json", "coverage_metadata.json", "yxh-pack.zip",
            "设定/文风.md", "设定/人物卡-拆书版.md", "大纲/大纲.md",
            "大纲/细纲_第001章.md", "大纲/细纲_第002章.md", "大纲/细纲_第003章.md",
            "拆书资料/文风分析.json", "拆书资料/文风分析报告.md",
            "adaptive/asset-index.json", "adaptive/events.json",
            "adaptive/global-outline.json", "adaptive/characters.json",
        }
        self.assertTrue(expected <= set(blobs), sorted(expected - set(blobs)))
        self.assertNotIn("大纲/细纲_第004章.md", blobs)  # 只导出已生成细纲的章节

        analysis = json.loads(blobs["style-analysis.json"])
        self.assertEqual(analysis["schemaVersion"], 1)
        self.assertRegex(analysis["analysisId"], UUID_V4_RE)
        self.assertIn(analysis["scope"]["kind"], {"chapters", "excerpt"})
        self.assertNotEqual(analysis["scope"]["kind"], "full-book")
        self.assertEqual(analysis["scope"]["kind"], "chapters")
        self.assertEqual(analysis["adaptiveMeta"]["scopeKind"], "sampled")
        self.assertLessEqual(analysis["scope"]["sampleCount"], 6)
        self.assertEqual(analysis["channel"]["type"], "local-api")
        self.assertEqual(analysis["reportFile"], "style-analysis.md")
        for sample in analysis["samples"]:
            self.assertRegex(sample["sampleId"], UUID_V4_RE)
            self.assertTrue(sample["location"].strip())
        for feature_name in ("overall", "sentence", "paragraph", "dialogue", "psychology",
                             "environment", "narration", "rhythm", "perspective", "preference",
                             "forbidden"):
            self.assertIn(feature_name, analysis["features"])
        self.assertTrue(analysis["evidence"])
        for ev in analysis["evidence"]:
            self.assertLessEqual(len(ev["excerpt"]), 200)
            self.assertRegex(ev["location"], r"第\d+章，第\d+行")
            self.assertIn("feature", ev)
            self.assertIn("why", ev)
        # 证据内容确实来自原文
        self.assertIn(CHAPTER_SENTENCES[1], "".join(ev["excerpt"] for ev in analysis["evidence"]))

        style_assets = json.loads(blobs["style-assets.json"])
        self.assertTrue(style_assets)
        methods = json.loads(blobs["method-assets.json"])
        self.assertEqual(len(methods), 12)
        self.assertEqual({m["dimension"] for m in methods}, set(lf_prompts.METHOD_DIMENSIONS))
        for method in methods:
            self.assertEqual(method["schemaVersion"], 1)
            self.assertRegex(method["assetId"], UUID_V4_RE)

        manifest = json.loads(blobs["manifest.json"])
        self.assertEqual(manifest["mode"], "initial")
        self.assertEqual(manifest["scope"]["kind"], "chapters")
        self.assertEqual(manifest["bookTitle"], "测试仙途")
        self.assertTrue(manifest["stableAssetIds"])
        self.assertTrue(manifest["assetRevisions"])

        # YXH 接书包结构
        yxh = read_zip(Path(res["dir"]) / "yxh-pack.zip")
        self.assertIn("测试仙途/设定/文风.md", yxh)
        self.assertIn("测试仙途/设定/人物卡-拆书版.md", yxh)
        self.assertIn("测试仙途/大纲/大纲.md", yxh)
        self.assertIn("测试仙途/大纲/细纲_第001章.md", yxh)
        self.assertIn("测试仙途/拆书资料/文风分析.json", yxh)
        self.assertIn("测试仙途/README-接书说明.md", yxh)

        validation = export_pkg.validate_package(res["zip"])
        self.assertTrue(validation["passed"], validation["errors"])
        self.assertEqual(validation["errors"], [])
        self.assertIn("style-analysis.json", validation["checked"])
        self.assertIn("method-assets.json", validation["checked"])

        # 稳定 asset_id：同一书稿重复导出时 analysisId / method assetId 不变
        res2 = export_pkg.export_initial(self.store, book_id=1, settings=self.settings)
        blobs2 = read_zip(res2["zip"])
        analysis2 = json.loads(blobs2["style-analysis.json"])
        self.assertEqual(analysis2["analysisId"], analysis["analysisId"])
        methods2 = json.loads(blobs2["method-assets.json"])
        self.assertEqual([m["assetId"] for m in methods2], [m["assetId"] for m in methods])

    def test_incremental_export_only_changed_assets_and_patches(self) -> None:
        initial = export_pkg.export_initial(self.store, book_id=1, settings=self.settings)
        since = str(initial["manifest"].get("generatedAt") or "")
        self.assertTrue(since)
        feature = self.store.list_assets(1, asset_type="style_feature")[0]
        revised = dict(feature["content"])
        revised["finding"] = "短句为主，但动作段落穿插长句描写"

        llm = FakeLLM({
            "USER_FEEDBACK_INTERPRETATION": lambda v, _l: {
                "feedback_type": "factual_correction", "summary": "文风特征需修正",
                "user_claim": "", "characters": ["林舟"], "keywords": ["短句"],
                "chapter_hints": [1], "suggested_locator": {},
            },
            "TARGETED_SOURCE_REVIEW": lambda v, _l: {
                "verdicts": [{"asset_id": feature["asset_id"], "verdict": "incorrect",
                              "reason": "原文有长句"}],
                "revised_claims": [{"asset_id": feature["asset_id"], "claim": "短句为主",
                                    "corrected": "短句为主但穿插长句"}],
                "user_claim_supported": True, "needs_more_evidence": False,
                "summary": "需要修正文风特征",
            },
            "CONCLUSION_CORRECTION": lambda v, _l: {
                "revised_content": revised, "changed_fields": ["finding"],
                "status": "corrected", "evidence": [CHAPTER_SENTENCES[1]],
                "revision_reason": "定向复核修正",
            },
        })
        outcome = repair.run_review(
            store=self.store, llm=llm, book_id=1, snapshot_id=self.env["snapshot_id"],
            config=self.env["config"],
            instruction="第1章文风特征判断不准确，请核对原文",
            locator={"type": "line_range", "start_line": 2, "end_line": 3},
            target_assets=[feature["asset_id"]], apply_mode="auto_apply",
        )
        self.assertEqual(outcome["status"], "applied")

        inc = export_pkg.export_incremental(self.store, book_id=1, settings=self.settings, since=since)
        blobs = read_zip(inc["zip"])
        self.assertIn("changed-assets.json", blobs)
        self.assertIn("changed-summary.json", blobs)
        self.assertIn("patches.json", blobs)
        self.assertIn("coverage_metadata.json", blobs)
        self.assertIn("yxh-incremental.zip", blobs)
        changed = json.loads(blobs["changed-assets.json"])
        changed_ids = {item["assetId"] for item in changed}
        self.assertIn(feature["asset_id"], changed_ids)
        self.assertTrue(all(item["revision"] >= 1 for item in changed))
        summary = json.loads(blobs["changed-summary.json"])
        self.assertGreaterEqual(summary["patchCount"], 1)
        self.assertIn("style_feature", summary["changedTypes"])
        self.assertIn("style-analysis.json", blobs)
        self.assertIn("style-analysis.md", blobs)
        patches = json.loads(blobs["patches.json"])
        self.assertEqual(patches[0]["assetId"], feature["asset_id"])
        self.assertEqual(patches[0]["status"], "applied")
        self.assertTrue(patches[0]["diff"]["unified"])
        manifest = json.loads(blobs["manifest.json"])
        self.assertEqual(manifest["mode"], "incremental")
        self.assertEqual(manifest["since"], since)
        self.assertNotEqual(manifest["scope"]["kind"], "full-book")
        self.assertIn("changes", manifest)
        validation = export_pkg.validate_package(inc["zip"])
        self.assertTrue(validation["passed"], validation["errors"])

        # 增量 YXH 包只包含变化相关文档
        yxh_inc = read_zip(Path(inc["dir"]) / "yxh-incremental.zip")
        self.assertIn("测试仙途/设定/文风.md", yxh_inc)
        self.assertIn("测试仙途/拆书资料/文风分析.json", yxh_inc)

        # 指定未来时间：没有变化
        future = "2999-01-01T00:00:00+00:00"
        empty = export_pkg.export_incremental(self.store, book_id=1, settings=self.settings, since=future)
        empty_blobs = read_zip(empty["zip"])
        self.assertEqual(empty["changed"], 0)
        self.assertNotIn("yxh-incremental.zip", empty_blobs)
        self.assertEqual(json.loads(empty_blobs["changed-assets.json"]), [])
        self.assertEqual(json.loads(empty_blobs["patches.json"]), [])

    def test_correction_export_contains_patches_revisions_and_history(self) -> None:
        feature = self.store.list_assets(1, asset_type="style_feature")[0]
        revised = dict(feature["content"])
        revised["finding"] = "短句为主，长句用于环境铺陈"
        llm = FakeLLM({
            "USER_FEEDBACK_INTERPRETATION": lambda v, _l: {
                "feedback_type": "factual_correction", "summary": "修正",
                "user_claim": "", "characters": ["林舟"], "keywords": ["短句"],
                "chapter_hints": [1], "suggested_locator": {},
            },
            "TARGETED_SOURCE_REVIEW": lambda v, _l: {
                "verdicts": [{"asset_id": feature["asset_id"], "verdict": "incorrect",
                              "reason": "不准确"}],
                "revised_claims": [{"asset_id": feature["asset_id"], "claim": "短句为主",
                                    "corrected": "短句为主并穿插长句"}],
                "user_claim_supported": True, "needs_more_evidence": False,
                "summary": "需要修正",
            },
            "CONCLUSION_CORRECTION": lambda v, _l: {
                "revised_content": revised, "changed_fields": ["finding"],
                "status": "corrected", "evidence": [CHAPTER_SENTENCES[1]],
                "revision_reason": "定向复核修正",
            },
        })
        repair.run_review(
            store=self.store, llm=llm, book_id=1, snapshot_id=self.env["snapshot_id"],
            config=self.env["config"], instruction="第1章文风特征不准确",
            locator={"type": "line_range", "start_line": 2, "end_line": 3},
            target_assets=[feature["asset_id"]], apply_mode="auto_apply",
        )
        res = export_pkg.export_corrections(self.store, book_id=1, settings=self.settings)
        blobs = read_zip(res["zip"])
        for name in ("correction-manifest.json", "corrections/patches.json",
                     "corrections/reviews.json", "corrections/repair-history.json",
                     "corrections/revisions.json", "corrections/superseded.json",
                     "corrections/affected-assets.json", "style-analysis.json",
                     "yxh-pack.zip", "大纲/细纲_第001章.md"):
            self.assertIn(name, blobs)
        corr_manifest = json.loads(blobs["correction-manifest.json"])
        self.assertEqual(corr_manifest["patchCount"], 1)
        self.assertEqual(corr_manifest["appliedCount"], 1)
        self.assertEqual(corr_manifest["affectedAssetIds"], [feature["asset_id"]])
        patches = json.loads(blobs["corrections/patches.json"])
        self.assertEqual(patches[0]["status"], "applied")
        self.assertTrue(patches[0]["unifiedDiff"])
        revisions = json.loads(blobs["corrections/revisions.json"])
        self.assertEqual([r["revision"] for r in revisions[feature["asset_id"]]], [1, 2])
        affected = json.loads(blobs["corrections/affected-assets.json"])
        self.assertEqual(affected[0]["revision"], 2)
        history = json.loads(blobs["corrections/repair-history.json"])
        self.assertTrue(any(h["action"] == "patch_applied" for h in history))
        manifest = json.loads(blobs["manifest.json"])
        self.assertEqual(manifest["mode"], "correction")
        self.assertNotEqual(manifest["scope"]["kind"], "full-book")
        validation = export_pkg.validate_package(res["zip"])
        self.assertTrue(validation["passed"], validation["errors"])

    def test_validate_package_rejects_forged_full_book(self) -> None:
        res = export_pkg.export_initial(self.store, book_id=1, settings=self.settings)
        tampered_dir = Path(self.tmp.name) / "tampered"
        tampered_dir.mkdir()
        blobs = read_zip(res["zip"])
        for name, data in blobs.items():
            if name == "yxh-pack.zip":
                continue
            target = tampered_dir / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        analysis = json.loads(blobs["style-analysis.json"])
        analysis["scope"]["kind"] = "full-book"
        (tampered_dir / "style-analysis.json").write_text(
            json.dumps(analysis, ensure_ascii=False), encoding="utf-8")
        validation = export_pkg.validate_package(tampered_dir)
        self.assertFalse(validation["passed"])
        self.assertTrue(any("full-book" in e for e in validation["errors"]))

    def test_legacy_exports_entry_unchanged(self) -> None:
        # 旧流水线目录存在时可被列出，不修改旧数据
        legacy_dir = Path(self.tmp.name) / "longform" / "run-35"
        legacy_dir.mkdir(parents=True)
        (legacy_dir / "yxh-pack.zip").write_bytes(b"legacy")
        rows = export_pkg.legacy_exports(self.store, self.settings, 1)
        self.assertEqual(rows[0]["run_id"], 35)
        self.assertTrue(rows[0]["yxh_pack_zip"].endswith("yxh-pack.zip"))
        self.assertEqual(rows[0]["export_all_zip"], "")


if __name__ == "__main__":
    unittest.main()
