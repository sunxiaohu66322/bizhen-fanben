"""V4.1 创作种子质量与导出修复的回归测试（纯本地，不联网、不调模型）。"""

from __future__ import annotations

import hashlib
import json

from pathlib import Path

from app.services.longform import pipeline_spec, quality, seed


def _beats_file(tmp_path: Path, *, degraded=False, budget=0, line_budget=0):
    base = tmp_path
    chapter = {
        "chapter": 1, "title": "开端", "chapterGoal": "目标", "conflict": "冲突",
        "hook": "钩子", "pov": "主角", "persons": ["甲", "乙"],
        "wordBudget": budget, "degraded": degraded, "error": "outline_brief" if degraded else "",
        "beats": [{"seq": 1, "goal": "推进", "action": "做了一件事", "lineBudget": line_budget}],
    }
    (base / "beats.json").write_text(json.dumps({"chapterCount": 1, "chapters": [chapter]}, ensure_ascii=False), "utf-8")
    (base / "outline.json").write_text(json.dumps({"outline": {"logline": "一句话", "parts": []}}, ensure_ascii=False), "utf-8")
    (base / "cards.json").write_text(json.dumps({"cards": [{"name": "甲", "role": "主角", "identity": "学生"}]}, ensure_ascii=False), "utf-8")
    (base / "style-analysis.json").write_text(json.dumps({
        "features": {"overall": "冷峻", "sentence": "短句"},
        "evidence": [{"excerpt": "原文一句", "location": "第1章，第1行"}],
    }, ensure_ascii=False), "utf-8")
    (base / "chapters.json").write_text(json.dumps({"chapterCount": 1, "chapters": []}, ensure_ascii=False), "utf-8")
    return base


def test_pipeline_spec_list_beats_and_word_target_correct():
    payload = pipeline_spec.assemble(
        book={"title": "书"}, run={"id": 1, "model": "m"},
        report={}, style={"features": {"overall": "冷峻"}},
        outline={"logline": "x"},
        beats=[{"chapter": 1, "title": "一", "beats": [{"seq": 1, "lineBudget": 300}], "wordBudget": 2400}],
        cards=[],
    )
    assert payload["contract"]["wordTarget"] == 2400
    assert payload["contract"]["wordTargetStatus"] == "complete"
    assert len(payload["chapters"]) == 1 and len(payload["chapters"][0]["beats"]) == 1
    assert "字数目标 2400" in pipeline_spec.render_md(payload)


def test_pipeline_spec_missing_budget_is_not_fabricated():
    payload = pipeline_spec.assemble(
        book={"title": "书"}, run={"id": 1, "model": "m"},
        report={}, style={}, outline={},
        beats=[{"chapter": 1, "beats": [{"seq": 1}], "wordBudget": 0}],
        cards=[],
    )
    assert payload["contract"]["wordTarget"] == 0
    assert payload["contract"]["wordTargetStatus"] == "unavailable"
    assert payload["contract"]["chaptersMissingBudget"] == [1]
    assert "未提供" in pipeline_spec.render_md(payload)


def test_quality_partial_when_beats_degraded(tmp_path: Path):
    base = _beats_file(tmp_path, degraded=True, budget=0)
    run = {"id": 1, "book_id": 1, "status": "completed", "total_batches": 1,
           "completed_batches": 1, "failed_batches": 0}
    report = {"totalChapters": 1, "coveredChapters": 1, "coveragePercent": 100.0,
              "mainNarrative": "主线", "worldRules": ["规则"], "causality": ["因→果"]}
    batches = [{"status": "completed", "chapter_start": 1, "chapter_end": 1}]
    result = quality.evaluate(run=run, report=report, base=base, indexed_chapters=1, batches=batches)
    assert result["status"] == "PARTIAL"
    assert any("降级" in r for r in result["reasons"])
    assert result["coverage"]["read"]["ratio"] == 1.0
    assert result["coverage"]["analyzed"]["ratio"] == 1.0


def test_quality_failed_without_report(tmp_path: Path):
    base = _beats_file(tmp_path)
    result = quality.evaluate(run={"id": 1, "book_id": 1}, report={}, base=base, indexed_chapters=0, batches=[])
    assert result["status"] == "FAILED"


def test_method_asset_status_and_unique_fallback():
    from app.services.longform import export as lf_export

    captured = {}

    class FakeLLM:
        def request_json_with_options(self, *, system_prompt, user_prompt, options):  # noqa: ARG002
            return captured["raw"]

    report = {
        "methods": [
            {"name": "法一", "how": "做法一", "transfer": "迁移一"},
            {"name": "法二", "how": "做法二", "transfer": "迁移二"},
        ]
    }
    # 只返回一个维度：其余 11 个走兜底
    captured["raw"] = {"methods": [{
        "dimension": "故事结构", "title": "结构法", "observation": "原文表现",
        "mechanism": "机制", "transferable": "步骤", "applicability": "条件",
        "limitations": "", "evidence": [{"location": "第1章，第1行"}], "guidance": "建议",
    }]}
    raw = {"methods": [{
        "dimension": "故事结构", "title": "结构法", "observation": "原文表现",
        "mechanism": "机制", "transferable": "步骤", "applicability": "条件",
        "limitations": "", "evidence": [{"location": "第1章，第1行"}], "guidance": "建议",
    }]}
    from app.services.longform import schema as lf_schema
    orig = lf_schema.normalize_methods
    lf_schema.normalize_methods = lambda raw, allowed=None: [{
        "dimension": "故事结构", "title": "结构法", "observation": "原文表现",
        "mechanism": "机制", "transferable": "步骤", "applicability": "条件",
        "limitations": "", "evidence": [{"location": "第1章，第1行"}], "guidance": "建议",
    }]
    try:
        assets = lf_export.build_method_assets(
            llm=FakeLLM(), report=report, analysis_id="a", run={"ctx_size": 16384}, per_call=20)
    finally:
        lf_schema.normalize_methods = orig
    dims = [a["dimension"] for a in assets]
    assert len(dims) == len(set(dims)) == 12
    by_dim = {a["dimension"]: a for a in assets}
    assert by_dim["故事结构"]["status"] == "verified"
    provisional = [a for a in assets if a["status"] == "provisional"]
    assert len(provisional) == 2  # 只有两个报告方法条目可用，剩下 9 个标 unavailable
    assert sum(1 for a in assets if a["status"] == "unavailable") == 9


def test_seed_manifest_hashes(tmp_path: Path):
    base = _beats_file(tmp_path, degraded=False, budget=1200, line_budget=200)
    run = {"id": 1, "book_id": 1, "status": "completed", "model": "m", "prompt_version": "p",
           "source_hash": "abc", "total_batches": 1, "completed_batches": 1, "failed_batches": 0,
           "stats": {}}
    book = {"title": "书", "author": "作者"}
    report = {"totalChapters": 1, "coveredChapters": 1, "coveragePercent": 100.0,
              "mainNarrative": "主线", "worldRules": ["规则"], "causality": ["因→果"]}
    batches = [{"status": "completed", "chapter_start": 1, "chapter_end": 1}]
    q = quality.evaluate(run=run, report=report, base=base, indexed_chapters=1, batches=batches)
    files, seed_desc = seed.build_seed_files(run=run, book=book, base=base, report=report, quality=q)
    manifest = json.loads(files["manifest.json"])
    for entry in manifest["files"]:
        data = files[entry["path"]].encode("utf-8")
        assert hashlib.sha256(data).hexdigest() == entry["sha256"]
        assert len(data) == entry["bytes"]
    assert files["seed.json"] == json.dumps(seed_desc, ensure_ascii=False, indent=2)
    pipeline = json.loads(files["pipeline/pipeline.json"])
    assert pipeline["contract"]["wordTarget"] == 1200
    tasks = json.loads(files["tasks/chapter-tasks.json"])
    assert tasks["tasks"][0]["taskId"] == "chapter-001"
