"""旧 longform 成果复用单测：校验、导入、幂等、去重、导出联动与真实旧 run 文件解析。"""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
import uuid
import zipfile
from pathlib import Path
from types import SimpleNamespace

from tests.adaptive_test_support import (
    CHAPTER_SENTENCES,
    FakeLLM,
    SAMPLE_TEXT,
    create_task,
    resolve_cfg,
    seed_book,
)
from tests.fake_adaptive_store import FakeStore

from app.prompts.longform import current as lf_prompts
from app.services.adaptive import export_pkg, legacy_reuse, preprocess, style

REPO_ROOT = Path(__file__).resolve().parents[1]
REAL_RUN36 = REPO_ROOT / "data" / "converted" / "longform" / "run-36"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_legacy_run(root: Path, *, run_id: int = 36, book_id: int = 1,
                      corrupt_manifest: bool = False, drop_evidence: bool = False,
                      wrong_location: bool = False, incomplete_progress: bool = False,
                      outline_missing: bool = False, scope_kind: str = "full-book") -> Path:
    """构造一个合成旧 longform run 目录（普通文学文本，无露骨内容）。"""

    run_dir = root / "longform" / f"run-{run_id}"
    (run_dir / "cards").mkdir(parents=True, exist_ok=True)
    analysis_id = str(uuid.uuid4())
    evidence_excerpts = [CHAPTER_SENTENCES[1], CHAPTER_SENTENCES[2], CHAPTER_SENTENCES[3], CHAPTER_SENTENCES[4]]
    if drop_evidence:
        evidence_excerpts = evidence_excerpts[:1]
    evidence = []
    for idx, excerpt in enumerate(evidence_excerpts):
        chapter = idx + 1
        location = f"第{chapter}章，第2行"
        if wrong_location and idx == 0:
            location = "第4章，第9行"
        evidence.append({
            "feature": "文风", "excerpt": excerpt, "location": location,
            "confidence": "high", "why": "旧版分析证据",
        })
    # 一条不存在的证据：应被回查丢弃并计入 invalid_or_unusable_results
    evidence.append({
        "feature": "文风", "excerpt": "这句话并不存在于测试书稿原文中", "location": "第1章，第1行",
        "confidence": "low", "why": "伪造证据",
    })
    features = {
        "overall": "平实自然，注重细节，节奏舒缓。",
        "sentence": "句式平实，多用短句，细节描写细腻。",
        "paragraph": "段落短小，以动作和对话推进，留白多。",
        "dialogue": "对话简短自然，不拖沓。",
        "psychology": "心理描写通过动作与细节自然流露。",
        "environment": "环境描写服务于人物心境。",
        "narration": "第三人称限知，聚焦主角感知。",
        "rhythm": "舒缓，不急于推进情节。",
        "perspective": "第三人称限知。",
        "preference": "以物引情，前后呼应。",
        "forbidden": ["避免直接说教"],
    }
    style_analysis = {
        "schemaVersion": 1,
        "analysisId": analysis_id,
        "status": "raw",
        "createdAt": "2026-12-15T17:19:12Z",
        "source": {
            "title": "测试仙途", "author": "测试作者", "origin": "文本文件",
            "fileHash": "legacy-hash", "notes": "旧版全书分析",
        },
        "scope": {"wordCount": 220, "sampleCount": 7, "note": "覆盖率 100.0%（7/7 章）", "kind": scope_kind},
        "channel": {"type": "local-api", "model": "qwen3.6-35b-a3b", "provider": "local",
                    "calledAt": "2026-12-15T17:19:12Z"},
        "samples": [
            {"sampleId": str(uuid.uuid4()), "excerpt": ev["excerpt"], "location": ev["location"],
             "note": "旧版样本"}
            for ev in evidence[:3]
        ],
        "features": features,
        "conclusions": ["整体语感平实自然。", "短句为主，节奏舒缓。"],
        "evidence": evidence,
        "reportFile": "style-analysis.md",
    }
    style_assets = [{
        "name": "仙侠日常·平实自然叙事",
        "category": "仙侠日常",
        "analysisId": analysis_id,
        "features": {"overall": features["overall"]},
        "prompt": "采用第三人称限知；句式平实，多用短句；整体语感平实自然。避免照搬原句。",
        "forbidden": ["避免直接说教"],
        "note": "只迁移语感与结构规则，不复用原文情节、人名与专有设定。",
    }]
    method_assets = []
    for dimension in lf_prompts.METHOD_DIMENSIONS:
        method_assets.append({
            "schemaVersion": 1,
            "assetId": str(uuid.uuid4()),
            "analysisId": analysis_id,
            "dimension": dimension,
            "title": f"{dimension}：旧版方法",
            "observation": f"{dimension}的原文观察（旧版）",
            "mechanism": "旧版机制说明",
            "transferable": "旧版可迁移写法",
            "applicability": "旧版适用条件",
            "limitations": "旧版使用限制",
            "evidence": [{"excerpt": CHAPTER_SENTENCES[1], "location": "第1章，第2行"}],
            "guidance": "旧版操作步骤",
            "version": "V1.0",
        })
    # 一条非法维度：应被跳过并计入 invalid_or_unusable_results
    method_assets.append({
        "schemaVersion": 1, "assetId": str(uuid.uuid4()), "analysisId": analysis_id,
        "dimension": "不存在的维度", "title": "x", "observation": "x", "transferable": "x",
    })
    outline = {
        "schemaVersion": 1, "bookTitle": "测试仙途", "runId": run_id,
        "sourceHash": "legacy-hash", "model": "qwen3.6-35b-a3b", "promptVersion": "longform-v3",
        "coverage": (
            {"totalChapters": 7, "chaptersWithProfile": 5, "missingChapters": [6, 7]}
            if outline_missing
            else {"totalChapters": 7, "chaptersWithProfile": 7, "missingChapters": []}
        ),
        "outline": {
            "logline": "杂役弟子林舟凭借残破手札踏上修行路。",
            "premise": "山门内外等级森严。",
            "mainPlot": "林舟入宗、得手札、引气入体。",
            "parts": [
                {"part": 1, "name": "初入山门", "chapterRange": [1, 3],
                 "summary": "林舟入宗为杂役并夜闻钟声。", "keyEvents": ["入门", "夜半钟声"]},
                {"part": 2, "name": "引气入体", "chapterRange": [4, 7],
                 "summary": "林舟得手札并引气入体。", "keyEvents": ["发现手札", "引气入体"]},
            ],
            "cast": [
                {"name": "林舟", "role": "主角", "identity": "外门杂役", "arc": "从凡人到修士"},
                {"name": "守门老者", "role": "配角", "identity": "山门守卫"},
            ],
            "worldRules": ["灵气体系", "宗门等级森严"],
            "conflicts": ["宗门资源分配"],
            "unresolved": ["手札的来历"],
        },
    }
    cards = {
        "schemaVersion": 1, "runId": run_id, "bookTitle": "测试仙途",
        "cards": [
            {"name": "林舟", "role": "主角", "identity": "外门杂役",
             "md": "# 林舟\n\n## 基础\n- 身份：外门杂役\n[创作建议] 可补充童年经历"},
            {"name": "守门老者", "role": "配角", "identity": "山门守卫",
             "md": "# 守门老者\n\n- 身份：山门守卫"},
        ],
    }
    beats = {
        "schemaVersion": 1, "bookTitle": "测试仙途", "runId": run_id,
        "chapterCount": 2,
        "chapters": [
            {"chapter": 1, "title": "初入山门", "chapterGoal": "林舟来到山门并入门",
             "conflict": "", "pov": "第三人称限知", "time": "清晨", "place": "山门",
             "persons": ["林舟", "守门老者"],
             "beats": [{"seq": 1, "goal": "入山门", "action": ["拱手道谢"]}]},
            {"chapter": 2, "title": "外门杂役", "chapterGoal": "林舟做杂役并省下馒头",
             "conflict": "", "pov": "第三人称限知", "time": "清晨", "place": "外门",
             "persons": ["林舟", "管事"],
             "beats": [{"seq": 1, "goal": "挑水", "action": ["去后山挑水"]}]},
        ],
    }
    progress = {
        "runId": run_id, "bookId": book_id,
        "status": "running" if incomplete_progress else "completed",
        "stage": "running" if incomplete_progress else "done",
        "model": "qwen3.6-35b-a3b",
        "totalBatches": 4, "completedBatches": 2 if incomplete_progress else 4,
        "failedBatches": 1 if incomplete_progress else 0,
        "coverage": 0.5 if incomplete_progress else 1.0,
    }
    payloads = {
        "style-analysis.json": style_analysis,
        "style-assets.json": style_assets,
        "method-assets.json": method_assets,
        "outline.json": outline,
        "beats.json": beats,
        "cards/cards.json": cards,
        "progress.json": progress,
    }
    files_manifest = []
    for name, data in payloads.items():
        path = run_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        digest = _sha256(path)
        if corrupt_manifest and name == "style-analysis.json":
            digest = "0" * 64
        files_manifest.append({"name": name, "bytes": path.stat().st_size, "sha256": digest})
    manifest = {"schemaVersion": 1, "generatedAt": "2026-12-15T17:20:18Z", "files": files_manifest}
    (run_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return run_dir


def _prepare() -> tuple[FakeStore, SimpleNamespace, str]:
    store = FakeStore()
    seed_book(store, book_id=1, title="测试仙途")
    tmp = tempfile.mkdtemp(prefix="legacy-reuse-")
    settings = SimpleNamespace(data_converted_dir=tmp)
    return store, settings, tmp


class LegacyReuseTests(unittest.TestCase):
    def test_dry_run_metrics_and_no_writes(self) -> None:
        store, settings, tmp = _prepare()
        _write_legacy_run(Path(tmp))
        report = legacy_reuse.import_legacy_analysis(store, settings, 1, dry_run=True)
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["run_id"], 36)
        self.assertTrue(report["manifest"]["verified"])
        metrics = report["metrics"]
        self.assertEqual(metrics["old_analysis_batches"], 4)
        self.assertEqual(metrics["reusable_batches"], 4)
        self.assertEqual(metrics["reused_evidence"], 4)
        self.assertEqual(metrics["unverified_evidence"], 1)
        self.assertEqual(metrics["invalid_or_unusable_results"], 2)  # 1 条伪造证据 + 1 条非法方法维度
        self.assertEqual(metrics["imported_assets"], 19)  # 1+1+12+1+2+2
        # 导入本身不调用模型：实测跳过调用为 0，推算值单列不冒充实测
        self.assertEqual(metrics["skipped_model_calls"], 0)
        self.assertFalse(metrics["estimated_model_calls_avoided_measured"])
        self.assertEqual(metrics["estimated_model_calls_avoided"], 12)
        self.assertEqual(metrics["estimated_model_calls_avoided_detail"], {
            "style_sampling_batches": 4, "style_feature_merge": 1, "method_assets": 3,
            "global_outline": 1, "character_update": 1, "chapter_outlines": 2,
        })
        self.assertFalse(report["persisted"])
        self.assertEqual(store.assets, [])
        self.assertEqual(store.legacy_imports, [])
        self.assertEqual(store.list_history(1), [])

    def test_import_assets_metrics_and_idempotent_reimport(self) -> None:
        store, settings, tmp = _prepare()
        _write_legacy_run(Path(tmp))
        report = legacy_reuse.import_legacy_analysis(store, settings, 1)
        self.assertTrue(report["persisted"])
        metrics = report["metrics"]
        self.assertEqual(metrics["imported_assets"], 19)
        self.assertEqual(metrics["updated_assets"], 0)
        self.assertEqual(metrics["reused_evidence"], 4)
        self.assertEqual(metrics["skipped_model_calls"], 0)
        self.assertEqual(metrics["estimated_model_calls_avoided"], 12)
        assets = store.list_assets(1, limit=5000)
        by_type: dict[str, list[dict]] = {}
        for asset in assets:
            by_type.setdefault(asset["asset_type"], []).append(asset)
        self.assertEqual(len(by_type["style_profile"]), 1)
        profile = by_type["style_profile"][0]
        self.assertEqual(profile["asset_key"], "style_profile")
        self.assertEqual(profile["status"], "source_verified")
        self.assertEqual(profile["content"]["source"], "legacy_longform")
        self.assertEqual(profile["content"]["legacy_scope_kind"], "full-book")
        self.assertEqual(profile["content"]["legacy_effective_scope_kind"], "full-book")
        self.assertTrue(profile["content"]["legacy_full_read_verified"])
        self.assertTrue(profile["content"]["legacy_full_read"]["verified"])
        self.assertEqual(profile["scope"]["kind"], "legacy_full_book")
        self.assertEqual(len(profile["content"]["features"]), 10)
        self.assertEqual(len(profile["evidence_refs"]), 4)
        self.assertTrue(all(ref["verified"] for ref in profile["evidence_refs"]))
        # 证据位置由程序按当前源快照重新计算
        self.assertEqual(profile["evidence_refs"][0]["chapter_number"], 1)
        self.assertEqual(len(by_type["style_asset"]), 1)
        self.assertEqual(len(by_type["method_asset"]), 12)
        self.assertEqual(len(by_type["global_outline"]), 1)
        outline = by_type["global_outline"][0]
        self.assertEqual(outline["asset_key"], "global_outline")
        self.assertEqual(outline["content"]["mainline"], "杂役弟子林舟凭借残破手札踏上修行路。")
        self.assertEqual(len(outline["content"]["stages"]), 2)
        self.assertEqual(len(by_type["character_profile"]), 2)
        names = {a["content"]["name"] for a in by_type["character_profile"]}
        self.assertEqual(names, {"林舟", "守门老者"})
        lin = next(a for a in by_type["character_profile"] if a["content"]["name"] == "林舟")
        self.assertTrue(lin["content"]["contains_creative_suggestions"])
        self.assertEqual({a["content"]["chapter_number"] for a in by_type["chapter_outline"]}, {1, 2})
        # 历史与报告持久化
        history = store.list_history(1)
        self.assertTrue(any(h["action"] == "legacy_import" for h in history))
        self.assertEqual(len(store.list_legacy_imports(1)), 1)

        # 重复导入：全部去重，不产生新版本
        again = legacy_reuse.import_legacy_analysis(store, settings, 1)
        self.assertEqual(again["metrics"]["imported_assets"], 0)
        self.assertEqual(again["metrics"]["updated_assets"], 0)
        self.assertEqual(again["metrics"]["deduplicated_assets"], 19)
        self.assertEqual(len(store.list_assets(1, limit=5000)), 19)
        for asset in store.list_assets(1, limit=5000):
            self.assertEqual(int(asset["revision"]), 1)
        self.assertEqual(len(store.list_legacy_imports(1)), 2)

        status = legacy_reuse.legacy_import_status(store, settings, 1)
        self.assertEqual(status["latest"]["run_id"], 36)
        self.assertEqual(len(status["history"]), 2)
        self.assertTrue(any(r["run_id"] == 36 for r in status["available_legacy_runs"]))

    def test_import_does_not_overwrite_adaptive_assets(self) -> None:
        store, settings, tmp = _prepare()
        snapshot = store.latest_snapshot(1)
        source_hash = str(snapshot["source_hash"])
        store.upsert_asset(
            book_id=1, snapshot_id=int(snapshot["id"]), asset_type="style_profile",
            key="style_profile", title="文风画像",
            content={"source": "adaptive", "features": [], "sample_chapters": [1]},
            scope={"kind": "sampled", "chapters": [1]}, status="supported",
            source_hash=source_hash,
        )
        store.upsert_asset(
            book_id=1, snapshot_id=int(snapshot["id"]), asset_type="character_profile",
            key="林舟", title="人物 林舟",
            content={"name": "林舟", "source": "adaptive", "identity": "自适应人物"},
            scope={"kind": "adaptive"}, status="supported", source_hash=source_hash,
        )
        _write_legacy_run(Path(tmp))
        report = legacy_reuse.import_legacy_analysis(store, settings, 1)
        self.assertEqual(report["status"], "completed")
        profiles = store.list_assets(1, asset_type="style_profile", limit=100)
        self.assertEqual(len(profiles), 2)
        adaptive = next(a for a in profiles if a["content"].get("source") == "adaptive")
        legacy = next(a for a in profiles if a["content"].get("source") == "legacy_longform")
        self.assertEqual(adaptive["asset_key"], "style_profile")
        self.assertEqual(legacy["asset_key"], "legacy_style_profile:run36")
        self.assertEqual(adaptive["content"]["source"], "adaptive")
        chars = store.list_assets(1, asset_type="character_profile", limit=100)
        lin_keys = sorted(a["asset_key"] for a in chars if a["content"].get("name") == "林舟")
        self.assertEqual(lin_keys, ["legacy_character:林舟:run36", "林舟"])

    def test_export_uses_legacy_scope_and_method_assets(self) -> None:
        store, settings, tmp = _prepare()
        _write_legacy_run(Path(tmp))
        legacy_reuse.import_legacy_analysis(store, settings, 1)
        res = export_pkg.export_initial(store, book_id=1, settings=settings)
        validation = export_pkg.validate_package(res["zip"])
        self.assertTrue(validation["passed"], validation["errors"])
        with zipfile.ZipFile(res["zip"]) as archive:
            names = set(archive.namelist())
            self.assertIn("style-analysis.json", names)
            self.assertIn("method-assets.json", names)
            analysis = json.loads(archive.read("style-analysis.json").decode("utf-8"))
            methods = json.loads(archive.read("method-assets.json").decode("utf-8"))
        self.assertEqual(analysis["scope"]["kind"], "full-book")
        self.assertEqual(analysis["adaptiveMeta"]["scopeKind"], "legacy-imported")
        self.assertTrue(analysis["adaptiveMeta"]["legacyVerified"])
        self.assertTrue(analysis["adaptiveMeta"]["legacyFullReadVerified"])
        self.assertEqual(analysis["adaptiveMeta"]["legacyRunId"], 36)
        self.assertEqual(analysis["source"]["fileHash"], store.latest_snapshot(1)["source_hash"])
        self.assertIn("旧版 longform run-36", analysis["source"]["notes"])
        self.assertEqual(len(methods), 12)
        legacy_method_assets = store.list_assets(1, asset_type="method_asset", limit=100)
        expected_ids = {a["content"]["assetId"] for a in legacy_method_assets}
        self.assertEqual({m["assetId"] for m in methods}, expected_ids)

    def test_corrupt_manifest_wrong_location_and_invalid_json(self) -> None:
        store, settings, tmp = _prepare()
        _write_legacy_run(Path(tmp), corrupt_manifest=True, wrong_location=True)
        report = legacy_reuse.import_legacy_analysis(store, settings, 1)
        self.assertEqual(report["status"], "completed")
        self.assertFalse(report["manifest"]["verified"])
        self.assertIn("style-analysis.json", report["manifest"]["mismatches"])
        self.assertEqual(report["metrics"]["location_mismatches"], 1)
        self.assertEqual(report["metrics"]["unverified_evidence"], 1)
        profile = store.list_assets(1, asset_type="style_profile", limit=10)[0]
        # manifest 校验失败时降级为 provisional，但仍保留已验证证据
        self.assertEqual(profile["status"], "provisional")
        self.assertEqual(profile["evidence_refs"][0]["chapter_number"], 1)  # 按程序回查，不采信错误的第4章

        # 非法 JSON：该产物记为无效且不导入
        store2, settings2, tmp2 = _prepare()
        run_dir = _write_legacy_run(Path(tmp2), run_id=40)
        (run_dir / "style-analysis.json").write_text("{bad json", encoding="utf-8")
        report2 = legacy_reuse.import_legacy_analysis(store2, settings2, 1)
        self.assertEqual(report2["status"], "completed")
        self.assertFalse(report2["artifacts"]["style_analysis"]["valid"])
        self.assertEqual(store2.list_assets(1, asset_type="style_profile", limit=10), [])
        self.assertGreaterEqual(report2["metrics"]["invalid_or_unusable_results"], 2)

    def test_missing_run_or_no_legacy(self) -> None:
        store, settings, tmp = _prepare()
        report = legacy_reuse.import_legacy_analysis(store, settings, 1, dry_run=True)
        self.assertEqual(report["status"], "no_legacy_run")
        with self.assertRaises(ValueError):
            legacy_reuse.import_legacy_analysis(store, settings, 1, run_id=999, dry_run=True)
        # 未预处理的书：明确报错
        store.add_book(2, title="未预处理")
        with self.assertRaises(ValueError):
            legacy_reuse.import_legacy_analysis(store, settings, 2, dry_run=True)

    def test_full_book_requires_real_full_read_record(self) -> None:
        # 1) progress 未完成：即使 manifest 通过、证据可回查，也不能标 full-book
        store, settings, tmp = _prepare()
        _write_legacy_run(Path(tmp), incomplete_progress=True)
        report = legacy_reuse.import_legacy_analysis(store, settings, 1)
        full_read = report["legacy_full_read"]
        self.assertFalse(full_read["verified"])
        self.assertIn("progressStatusCompleted", full_read["failedChecks"])
        self.assertIn("allBatchesCompleted", full_read["failedChecks"])
        self.assertIn("noFailedBatches", full_read["failedChecks"])
        self.assertIn("coverageFull", full_read["failedChecks"])
        self.assertTrue(any("缺少真实全文覆盖记录" in w for w in report["warnings"]))
        profile = store.list_assets(1, asset_type="style_profile", limit=10)[0]
        self.assertEqual(profile["status"], "provisional")
        self.assertEqual(profile["content"]["legacy_effective_scope_kind"], "chapters")
        self.assertFalse(profile["content"]["legacy_full_read_verified"])
        res = export_pkg.export_initial(store, book_id=1, settings=settings)
        with zipfile.ZipFile(res["zip"]) as archive:
            analysis = json.loads(archive.read("style-analysis.json").decode("utf-8"))
        self.assertEqual(analysis["scope"]["kind"], "chapters")
        self.assertTrue(analysis["adaptiveMeta"]["legacyVerified"])
        self.assertFalse(analysis["adaptiveMeta"]["legacyFullReadVerified"])
        self.assertEqual(analysis["adaptiveMeta"]["legacyScopeKind"], "full-book")
        self.assertTrue(export_pkg.validate_package(res["zip"])["passed"])

        # 2) outline coverage 有缺失章节：同样降级
        store2, settings2, tmp2 = _prepare()
        _write_legacy_run(Path(tmp2), outline_missing=True)
        report2 = legacy_reuse.import_legacy_analysis(store2, settings2, 1)
        self.assertFalse(report2["legacy_full_read"]["verified"])
        self.assertIn("outlineNoMissingChapters", report2["legacy_full_read"]["failedChecks"])
        self.assertIn("outlineCoverageComplete", report2["legacy_full_read"]["failedChecks"])
        profile2 = store2.list_assets(1, asset_type="style_profile", limit=10)[0]
        self.assertNotEqual(profile2["content"]["legacy_effective_scope_kind"], "full-book")

        # 3) 预检：legacy full-book 但 legacyFullReadVerified=false 必须拒绝
        store3, settings3, tmp3 = _prepare()
        _write_legacy_run(Path(tmp3))
        legacy_reuse.import_legacy_analysis(store3, settings3, 1)
        res3 = export_pkg.export_initial(store3, book_id=1, settings=settings3)
        tampered = Path(tmp3) / "tampered-full-book"
        tampered.mkdir()
        with zipfile.ZipFile(res3["zip"]) as archive:
            for name in archive.namelist():
                if name == "yxh-pack.zip":
                    continue
                target = tampered / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(archive.read(name))
        analysis3 = json.loads((tampered / "style-analysis.json").read_text(encoding="utf-8"))
        self.assertEqual(analysis3["scope"]["kind"], "full-book")
        analysis3["adaptiveMeta"]["legacyFullReadVerified"] = False
        (tampered / "style-analysis.json").write_text(
            json.dumps(analysis3, ensure_ascii=False), encoding="utf-8")
        validation = export_pkg.validate_package(tampered)
        self.assertFalse(validation["passed"])
        self.assertTrue(any("full-read coverage record" in e for e in validation["errors"]))

    def test_conflicting_adaptive_and_legacy_assets_export_effective_only(self) -> None:
        store, settings, tmp = _prepare()
        snapshot = store.latest_snapshot(1)
        sid = int(snapshot["id"])
        source_hash = str(snapshot["source_hash"])
        # 已存在的自适应有效资产（与 legacy 专用键同名冲突）
        store.upsert_asset(
            book_id=1, snapshot_id=sid, asset_type="style_profile", key="style_profile",
            title="文风画像",
            content={
                "source": "adaptive",
                "features": [{
                    "dimension": "sentence_structure", "finding": "自适应文风结论",
                    "scope": "stable_general", "evidence": [],
                }],
                "sample_chapters": [1], "convergence": {"converged": True},
                "program_stats": {}, "conflicts": [], "uncertainties": [],
            },
            scope={"kind": "sampled", "chapters": [1]}, status="supported",
            evidence_refs=[{
                "chapter_id": "ch_0001", "chapter_number": 1, "start_line": 2,
                "end_line": 2, "excerpt": CHAPTER_SENTENCES[1], "verified": True,
            }],
            source_hash=source_hash,
        )
        store.upsert_asset(
            book_id=1, snapshot_id=sid, asset_type="character_profile", key="林舟",
            title="人物 林舟",
            content={"name": "林舟", "source": "adaptive", "identity": "自适应人物身份"},
            scope={"kind": "adaptive"}, status="supported", source_hash=source_hash,
        )
        store.upsert_asset(
            book_id=1, snapshot_id=sid, asset_type="chapter_outline", key="ch_0001",
            title="第1章 简明细纲",
            content={"chapter_number": 1, "title": "自适应标题", "summary": "自适应摘要",
                     "evidence_refs": []},
            scope={"kind": "range", "chapters": [1]}, status="supported",
            source_hash=source_hash,
        )
        store.upsert_asset(
            book_id=1, snapshot_id=sid, asset_type="global_outline", key="global_outline",
            title="全书粗纲",
            content={"source": "adaptive", "mainline": "自适应主线", "stages": [],
                     "main_characters": []},
            scope={"kind": "adaptive"}, status="supported", source_hash=source_hash,
        )
        adaptive_method_ids = set()
        for dimension in lf_prompts.METHOD_DIMENSIONS:
            method_asset_id = str(uuid.uuid4())
            adaptive_method_ids.add(method_asset_id)
            store.upsert_asset(
                book_id=1, snapshot_id=sid, asset_type="method_asset",
                key=f"adaptive_method:{dimension}", title=f"方法资产：{dimension}",
                content={
                    "schemaVersion": 1, "assetId": method_asset_id, "analysisId": "",
                    "dimension": dimension, "title": f"{dimension}：自适应方法",
                    "observation": "自适应观察", "mechanism": "自适应机制",
                    "transferable": "自适应迁移", "applicability": "自适应适用",
                    "limitations": "自适应限制", "evidence": [], "guidance": "自适应步骤",
                    "version": "V1.0", "source": "adaptive",
                },
                scope={"kind": "adaptive_method"}, status="supported", source_hash=source_hash,
            )
        _write_legacy_run(Path(tmp))
        report = legacy_reuse.import_legacy_analysis(store, settings, 1)
        self.assertEqual(report["status"], "completed")
        legacy_keys = {(a["asset_type"], a["asset_key"]) for a in store.list_assets(1, limit=5000)
                       if a["content"].get("source") == "legacy_longform"
                       and a["asset_type"] in {"style_profile", "character_profile",
                                               "chapter_outline", "global_outline"}}
        self.assertIn(("style_profile", "legacy_style_profile:run36"), legacy_keys)
        self.assertIn(("character_profile", "legacy_character:林舟:run36"), legacy_keys)
        self.assertIn(("chapter_outline", "legacy_ch_0001:run36"), legacy_keys)
        self.assertIn(("global_outline", "legacy_global_outline:run36"), legacy_keys)

        res = export_pkg.export_initial(store, book_id=1, settings=settings)
        validation = export_pkg.validate_package(res["zip"])
        self.assertTrue(validation["passed"], validation["errors"])
        with zipfile.ZipFile(res["zip"]) as archive:
            analysis = json.loads(archive.read("style-analysis.json").decode("utf-8"))
            methods = json.loads(archive.read("method-assets.json").decode("utf-8"))
            characters = json.loads(archive.read("adaptive/characters.json").decode("utf-8"))
            outlines = json.loads(archive.read("adaptive/chapter-outlines.json").decode("utf-8"))
            global_outline = json.loads(archive.read("adaptive/global-outline.json").decode("utf-8"))
            characters_md = archive.read("设定/人物卡-拆书版.md").decode("utf-8")
            chapter1_md = archive.read("大纲/细纲_第001章.md").decode("utf-8")
        # 文风画像取自适应有效资产，不被 legacy 专用键抢占
        self.assertEqual(analysis["adaptiveMeta"]["scopeKind"], "sampled")
        self.assertNotEqual(analysis["scope"]["kind"], "full-book")
        self.assertIn("自适应文风结论", analysis["features"]["sentence"])
        self.assertNotIn("旧版 longform", analysis["source"]["notes"])
        # 人物同名只导出一次，且取自适应版本；legacy 独有人物保留
        names = [c["content"]["name"] for c in characters]
        self.assertEqual(set(names), {"林舟", "守门老者"})
        self.assertEqual(len(names), 2)
        lin = next(c for c in characters if c["content"]["name"] == "林舟")
        self.assertEqual(lin["content"]["identity"], "自适应人物身份")
        self.assertEqual(characters_md.count("## 林舟"), 1)
        # 同章细纲只导出一次，取自适应版本；legacy 独有的第2章保留
        self.assertEqual([o["content"]["chapter_number"] for o in outlines], [1, 2])
        ch1 = next(o for o in outlines if o["content"]["chapter_number"] == 1)
        self.assertEqual(ch1["content"]["summary"], "自适应摘要")
        self.assertEqual(chapter1_md.count("# 第1章"), 1)
        self.assertIn("自适应摘要", chapter1_md)
        # 粗纲取自适应版本
        self.assertEqual(global_outline["content"]["source"], "adaptive")
        self.assertEqual(global_outline["content"]["mainline"], "自适应主线")
        # 方法资产优先完整自适应 12 维，不被 legacy 无条件覆盖
        self.assertEqual({m["assetId"] for m in methods}, adaptive_method_ids)
        self.assertEqual(len(methods), 12)

    def test_superseded_legacy_profile_not_effective(self) -> None:
        store, settings, tmp = _prepare()
        _write_legacy_run(Path(tmp))
        legacy_reuse.import_legacy_analysis(store, settings, 1)
        profile = store.list_assets(1, asset_type="style_profile", limit=10)[0]
        store.set_asset_status(profile["asset_id"], "superseded", reason="被新结论替代")
        res = export_pkg.export_initial(store, book_id=1, settings=settings)
        with zipfile.ZipFile(res["zip"]) as archive:
            analysis = json.loads(archive.read("style-analysis.json").decode("utf-8"))
        self.assertNotEqual(analysis["adaptiveMeta"]["scopeKind"], "legacy-imported")
        self.assertNotEqual(analysis["scope"]["kind"], "full-book")
        self.assertTrue(export_pkg.validate_package(res["zip"])["passed"])

    def test_snapshot_change_relocates_evidence_and_invalidates_old_snapshot_assets(self) -> None:
        store, settings, tmp = _prepare()
        _write_legacy_run(Path(tmp))
        first = legacy_reuse.import_legacy_analysis(store, settings, 1)
        self.assertEqual(first["metrics"]["imported_assets"], 19)
        old_profile = store.list_assets(1, asset_type="style_profile", limit=10)[0]
        old_asset_ids = {a["asset_id"] for a in store.list_assets(1, limit=5000)}
        old_evidence_line = int(old_profile["evidence_refs"][0]["start_line"])
        old_snapshot = store.latest_snapshot(1)
        old_sid = int(old_snapshot["id"])

        # 原文版本变化：第1章前插入一行，行号整体后移
        modified_text = SAMPLE_TEXT.replace(
            "第1章 初入山门\n", "第1章 初入山门\n山雨欲来的清晨，山门格外安静。\n", 1
        )
        records = preprocess.build_chapter_records(modified_text)
        self.assertNotEqual(records["source_hash"], old_snapshot["source_hash"])
        new_snapshot = store.get_or_create_snapshot(
            book_id=1, source_hash=records["source_hash"], source_path="memory-v2",
            total_chapters=records["total_chapters"], total_chars=records["total_chars"],
            total_lines=records["total_lines"],
        )
        new_sid = int(new_snapshot["id"])
        store.replace_chapters(new_sid, 1, records["chapters"])
        store.mark_all_scanned(new_sid, 1)

        second = legacy_reuse.import_legacy_analysis(store, settings, 1)
        self.assertEqual(second["snapshot_id"], new_sid)
        self.assertEqual(second["metrics"]["imported_assets"], 19)
        self.assertEqual(second["metrics"]["deduplicated_assets"], 0)
        new_profile = next(
            a for a in store.list_assets(1, asset_type="style_profile", limit=20)
            if a["asset_key"] == "style_profile" and a["asset_id"] != old_profile["asset_id"]
        )
        self.assertNotEqual(new_profile["asset_id"], old_profile["asset_id"])
        self.assertEqual(new_profile["evidence_refs"][0]["chapter_number"], 1)
        self.assertEqual(int(new_profile["evidence_refs"][0]["start_line"]), old_evidence_line + 1)
        # 旧快照资产仍保留在库中，但不会被新快照复用/导出
        self.assertEqual(len(store.list_assets(1, limit=5000)), 38)
        self.assertEqual(int(store.get_asset(old_profile["asset_id"])["snapshot_id"]), old_sid)

        res = export_pkg.export_initial(store, book_id=1, settings=settings)
        self.assertTrue(export_pkg.validate_package(res["zip"])["passed"])
        with zipfile.ZipFile(res["zip"]) as archive:
            analysis = json.loads(archive.read("style-analysis.json").decode("utf-8"))
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
            characters = json.loads(archive.read("adaptive/characters.json").decode("utf-8"))
        self.assertEqual(analysis["source"]["fileHash"], records["source_hash"])
        self.assertEqual(analysis["scope"]["kind"], "full-book")
        locs = [ev["location"] for ev in analysis["evidence"]]
        self.assertIn(f"第1章，第{old_evidence_line + 1}行", locs)
        self.assertNotIn(old_profile["asset_id"], manifest["stableAssetIds"].get("style_profile", []))
        self.assertIn(new_profile["asset_id"], manifest["stableAssetIds"]["style_profile"])
        self.assertTrue(all(c["assetId"] not in old_asset_ids for c in characters))

        # 同一新快照重复导入：全部去重
        third = legacy_reuse.import_legacy_analysis(store, settings, 1)
        self.assertEqual(third["metrics"]["imported_assets"], 0)
        self.assertEqual(third["metrics"]["deduplicated_assets"], 19)

    def test_style_task_reuses_legacy_profile_without_model_calls(self) -> None:
        store, settings, tmp = _prepare()
        _write_legacy_run(Path(tmp))
        legacy_reuse.import_legacy_analysis(store, settings, 1)
        snapshot = store.latest_snapshot(1)
        sid = int(snapshot["id"])
        cfg = resolve_cfg(store, 1)
        task = create_task(store, 1, sid, "STYLE_SAMPLE")
        llm = FakeLLM()
        result = style.run_style_sample(
            store=store, llm=llm, book_id=1, snapshot_id=sid, task=task, config=cfg,
        )
        # 真正复用 legacy 资产：没有任何模型调用，并如实记录跳过调用数
        self.assertEqual(llm.calls, [])
        self.assertTrue(result["reused"])
        self.assertEqual(result["modelCalls"], 0)
        self.assertEqual(result["actualSkippedModelCalls"], result["skippedModelCalls"])
        self.assertGreater(result["actualSkippedModelCalls"], 0)
        self.assertEqual(
            result["actualSkippedModelCalls"],
            result["skippedModelCallsDetail"]["style_sampling_batches"]
            + result["skippedModelCallsDetail"]["style_feature_merge"],
        )
        saved_task = store.get_task(task["task_id"])
        self.assertEqual(saved_task["status"], "completed")
        self.assertEqual(saved_task["result"]["reused"], True)
        # 不产生新版本，仍只有 legacy 一份有效画像
        profiles = store.list_assets(1, asset_type="style_profile", limit=10)
        self.assertEqual(len(profiles), 1)
        self.assertEqual(int(profiles[0]["revision"]), 1)
        self.assertEqual(profiles[0]["content"]["source"], "legacy_longform")
        states = store.read_states(sid)
        for number in (1, 2, 3, 4):
            chapter_id = store.get_chapter(sid, chapter_number=number)["chapter_id"]
            self.assertTrue(states[chapter_id]["sampled"])
        history = store.list_history(1)
        self.assertTrue(any(h["action"] == "legacy_style_reuse" for h in history))

        # 显式关闭复用后恢复真实模型抽样
        cfg_off = resolve_cfg(store, 1, {"style_sampling": {"reuse_legacy_if_verified": False}})
        task2 = create_task(store, 1, sid, "STYLE_SAMPLE")
        llm2 = FakeLLM()
        result2 = style.run_style_sample(
            store=store, llm=llm2, book_id=1, snapshot_id=sid, task=task2, config=cfg_off,
        )
        self.assertGreater(len(llm2.calls), 0)
        self.assertFalse(result2.get("reused", False))

    def test_real_legacy_run36_artifacts_are_valid(self) -> None:
        """只读校验仓库内真实旧 run-36 产物（普通文学短篇，不含露骨内容）。"""

        if not (REAL_RUN36 / "style-analysis.json").is_file():
            self.skipTest("data/converted/longform/run-36 not present")
        manifest = json.loads((REAL_RUN36 / "manifest.json").read_text(encoding="utf-8"))
        info = legacy_reuse._verify_manifest(REAL_RUN36, manifest)
        self.assertTrue(info["present"])
        self.assertTrue(info["verified"], info)
        style = json.loads((REAL_RUN36 / "style-analysis.json").read_text(encoding="utf-8"))
        self.assertEqual(style["schemaVersion"], 1)
        self.assertIn(style["scope"]["kind"], legacy_reuse.VALID_SCOPE_KINDS)
        methods = legacy_reuse._validate_method_assets(
            json.loads((REAL_RUN36 / "method-assets.json").read_text(encoding="utf-8"))
        )
        self.assertEqual(len(methods["valid_items"]), len(legacy_reuse.METHOD_DIMENSIONS))
        self.assertEqual(methods["invalid_count"], 0)
        outline = legacy_reuse._build_outline_content(
            json.loads((REAL_RUN36 / "outline.json").read_text(encoding="utf-8")), 36
        )
        self.assertIsNotNone(outline)
        self.assertTrue(outline["mainline"])
        cards = legacy_reuse._build_character_contents(
            json.loads((REAL_RUN36 / "cards" / "cards.json").read_text(encoding="utf-8")), 36
        )
        self.assertGreaterEqual(len(cards), 2)
        chapters = legacy_reuse._build_chapter_outlines(
            json.loads((REAL_RUN36 / "beats.json").read_text(encoding="utf-8")), 36
        )
        self.assertEqual(len(chapters), 2)
        progress = json.loads((REAL_RUN36 / "progress.json").read_text(encoding="utf-8"))
        self.assertEqual(int(progress.get("totalBatches") or 0), 1)


if __name__ == "__main__":
    unittest.main()
