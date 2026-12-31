"""创作种子质量验收（V4.1）。

五层口径，互不替代：
    已索引   chapters 表里该书的章节（带正文）
    已阅读   被 completed 批次实际覆盖的章节（按批次章节区间取并集）
    已分析   l3 全书汇总承认覆盖的章节数（report.coveredChapters）且有报告正文
    已生成资产  文风 / 人物 / 大纲 / 细纲 / 方法 / 世界观 / 因果 是否真的存在且非空
    已验证资产  每条资产是否带证据 / 机制 / 适用条件（否则 provisional），缺的标 unavailable

判定：FAILED / PARTIAL / COMPLETE —— 不允许拿批次数、索引量、文件数冒充分析质量。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

COMPLETE = "COMPLETE"
PARTIAL = "PARTIAL"
FAILED = "FAILED"

_METHOD_DIMENSIONS_EXPECTED = 12


def _load(path: Path) -> Any:
    try:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return None


def _nonempty(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, dict)):
        return bool(value)
    return True


def _read_coverage_chapters(batches: list[dict[str, Any]] | None) -> set[int]:
    covered: set[int] = set()
    for batch in batches or []:
        if str(batch.get("status") or "") != "completed":
            continue
        start = int(batch.get("chapter_start") or 0)
        end = int(batch.get("chapter_end") or 0)
        if start > 0 and end >= start:
            covered.update(range(start, end + 1))
    return covered


def assess_method_asset(asset: dict[str, Any]) -> str:
    """verified / provisional / unavailable —— 未复核或缺证据&机制&适用条件的一律降级。"""

    if str(asset.get("status") or "") in ("provisional", "unavailable"):
        return str(asset["status"])
    has_core = _nonempty(asset.get("observation")) or _nonempty(asset.get("transferable"))
    if not has_core:
        return "unavailable"
    evidence = asset.get("evidence") or []
    if _nonempty(asset.get("mechanism")) and _nonempty(asset.get("applicability")) and evidence:
        return "verified"
    return "provisional"


def evaluate(
    *,
    run: dict[str, Any],
    report: dict[str, Any] | None,
    base: Path,
    indexed_chapters: int | None = None,
    batches: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    report = report or {}
    beats = _load(base / "beats.json") or {}
    chapters_json = _load(base / "chapters.json") or {}
    outline = _load(base / "outline.json") or {}
    style = _load(base / "style-analysis.json") or {}
    cards_raw = _load(base / "cards.json") or _load(base / "cards" / "cards.json") or {}
    methods = _load(base / "method-assets.json") or []
    cards = cards_raw.get("cards") if isinstance(cards_raw, dict) else cards_raw
    cards = cards or []
    chapter_rows = beats.get("chapters") or []

    total_chapters = int(report.get("totalChapters") or beats.get("chapterCount")
                         or chapters_json.get("chapterCount") or len(chapter_rows) or 0)
    covered_reported = report.get("coveredChapters")
    analyzed_chapters = int(covered_reported) if covered_reported is not None else 0
    coverage_percent = report.get("coveragePercent")
    if coverage_percent is None:
        coverage_percent = (analyzed_chapters / total_chapters * 100.0) if total_chapters else 0.0

    read_set = _read_coverage_chapters(batches)
    read_chapters = len(read_set) if batches is not None else None

    def ratio(numerator: int | None, denominator: int) -> dict[str, Any]:
        if numerator is None or not denominator:
            return {"done": numerator, "total": denominator or None, "ratio": None}
        return {"done": min(numerator, denominator) if denominator else numerator,
                "total": denominator, "ratio": round(numerator / denominator, 4)}

    # --- 已生成资产 ---
    chapters_with_beats = [c for c in chapter_rows if (c.get("beats") or [])]
    degraded_chapters = [int(c.get("chapter") or 0) for c in chapter_rows if c.get("degraded")]
    out_present = _nonempty(outline.get("outline"))
    method_status = [assess_method_asset(m) for m in methods if isinstance(m, dict)]
    method_verified = sum(1 for s in method_status if s == "verified")
    method_provisional = sum(1 for s in method_status if s == "provisional")
    method_unavailable = sum(1 for s in method_status if s == "unavailable")
    style_features = (style.get("features") or {})
    style_core = {k: _nonempty(v) for k, v in style_features.items() if k != "forbidden"}
    style_ok = bool(style_core) and _nonempty(style_features.get("overall"))
    style_evidence = style.get("evidence") or []
    cards_ok = [c for c in cards if _nonempty(c.get("name")) and not c.get("degraded")]
    world_rules = report.get("worldRules") or []
    causality = report.get("causality") or []

    generated = {
        "bookAnalysis": {"ok": _nonempty(report.get("mainNarrative")) or _nonempty(report.get("premise")),
                         "source": "longform_runs.stats.l3"},
        "style": {"ok": style_ok, "source": "style-analysis.json",
                  "features": style_core},
        "styleAssets": {"ok": _nonempty(_load(base / "style-assets.json")), "source": "style-assets.json"},
        "cards": {"ok": len(cards_ok) > 0, "count": len(cards_ok), "degraded": len(cards) - len(cards_ok)},
        "outline": {"ok": out_present, "source": "outline.json"},
        "beats": {"ok": len(chapters_with_beats) > 0, "chapters": len(chapters_with_beats),
                  "degradedChapters": degraded_chapters},
        "methods": {"ok": len(methods) > 0, "count": len(methods),
                    "verified": method_verified, "provisional": method_provisional,
                    "unavailable": method_unavailable,
                    "missingDimensions": max(0, _METHOD_DIMENSIONS_EXPECTED - len(methods))},
        "worldRules": {"ok": _nonempty(world_rules), "count": len(world_rules)},
        "causality": {"ok": _nonempty(causality), "count": len(causality)},
    }

    # --- 已验证资产 ---
    verified = {
        "style": {"ok": style_ok and bool(style_evidence), "evidenceRows": len(style_evidence)},
        "methods": {"verified": method_verified, "provisional": method_provisional,
                    "unavailable": method_unavailable, "total": len(methods)},
        "cards": {"clean": len(cards_ok), "total": len(cards)},
        "beats": {"validChapters": len(chapters_with_beats) - len(degraded_chapters),
                  "degradedChapters": degraded_chapters, "total": len(chapter_rows)},
    }

    # --- 质量门 ---
    core_missing = []
    if not out_present:
        core_missing.append("outline")
    if not chapters_with_beats:
        core_missing.append("beats")
    if not style_ok:
        core_missing.append("style")
    if not cards_ok:
        core_missing.append("cards")
    if not report:
        core_missing.append("bookAnalysis")

    failed_batches = int(run.get("failed_batches") or 0)
    full_coverage = bool(total_chapters) and analyzed_chapters >= total_chapters
    methods_ok = (len(methods) >= _METHOD_DIMENSIONS_EXPECTED
                  and method_provisional == 0 and method_unavailable == 0)
    beats_ok = bool(chapters_with_beats) and not degraded_chapters

    if report and out_present and chapters_with_beats and full_coverage:
        if methods_ok and beats_ok and failed_batches == 0 and read_chapters in (None, total_chapters):
            status = COMPLETE
            reasons: list[str] = []
        else:
            status = PARTIAL
            reasons = []
            if failed_batches:
                reasons.append(f"有 {failed_batches} 个失败批次")
            if not methods_ok:
                reasons.append(f"方法资产未全部验证（verified={method_verified}, provisional={method_provisional}, unavailable={method_unavailable}）")
            if degraded_chapters:
                reasons.append(f"第 {degraded_chapters} 章细纲为兜底/降级版本")
            if read_chapters is not None and total_chapters and read_chapters < total_chapters:
                reasons.append(f"已阅读章节 {read_chapters}/{total_chapters}")
    elif report and (out_present or chapters_with_beats or analyzed_chapters > 0):
        status = PARTIAL
        reasons = [f"核心资产缺失：{', '.join(core_missing)}" if core_missing else "覆盖未达全书"]
        if total_chapters and not full_coverage:
            reasons.append(f"已分析章节 {analyzed_chapters}/{total_chapters}")
    else:
        status = FAILED
        reasons = ["没有可用的全书分析结果或核心资产"]

    allowed: dict[str, Any]
    if status == COMPLETE:
        allowed = {"all": True, "excludeStatuses": []}
    elif status == PARTIAL:
        allowed = {"all": False,
                   "include": ["verified", "provisional"],
                   "excludeStatuses": ["unavailable"],
                   "degradedChapters": degraded_chapters,
                   "note": "只允许使用已验证资产与明确标注 provisional 的资产；degraded 章节细纲按 provisional 使用，写前须复核；unavailable 不使用"}
    else:
        allowed = {"all": False, "include": ["bookAnalysis"], "excludeStatuses": ["unavailable"],
                   "note": "仅可参考全书分析，其余资产未通过验收"}

    return {
        "schemaVersion": 1,
        "engine": "bizhen-seed-quality-v1",
        "evaluatedAt": _now(),
        "runId": run.get("id"),
        "bookId": run.get("book_id"),
        "status": status,
        "reasons": reasons,
        "coverage": {
            "totalChapters": total_chapters,
            "indexed": ratio(indexed_chapters, total_chapters),
            "read": ratio(read_chapters, total_chapters),
            "analyzed": ratio(analyzed_chapters, total_chapters),
            "analyzedPercent": coverage_percent,
            "note": "已阅读按 completed 批次章节区间并集；已分析取 l3.coveredChapters；均不以批次数或文件数替代",
        },
        "generated": generated,
        "verified": verified,
        "allowedAssets": allowed,
        "batches": {"total": run.get("total_batches"), "completed": run.get("completed_batches"),
                    "failed": failed_batches},
    }


def _now() -> str:
    import time

    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
