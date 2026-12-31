"""旧 longform 拆书成果复用（只读旧 run 目录 → 写入 ar_assets，不调用模型）。

设计原则：
- 只读 `data/converted/longform/run-*` 旧导出目录，不修改旧文件/旧表/旧导出；
- 先校验再导入：manifest sha256、JSON 结构、必要字段、证据逐条回查当前源快照；
- 复用稳定 asset_id + 幂等 upsert：重复导入不产生新版本，计 deduplicated；
- 不把旧结果当"只读浏览"：导入后的 style_profile / method_asset / global_outline /
  character_profile / chapter_outline 会真实进入自适应资产库、导出包与复核流程；
- 指标（old_analysis_batches / reusable_batches / imported_assets / reused_evidence /
  estimated_model_calls_avoided / invalid_or_unusable_results）写入 ar_legacy_imports 与修正历史；
  导入过程本身不调用模型，因此 skipped_model_calls 实测值恒为 0，避免用推算冒充实测；
- full-book 范围必须同时具备真实全文覆盖记录（progress 完成全部批次且无失败批次、coverage=1.0、
  outline coverage 无缺失章节且覆盖当前快照章节数），否则降级为 chapters/excerpt 且不标记 legacyVerified。
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from pathlib import Path
from typing import Any, Callable

from app.services.adaptive.store import AdaptiveStore, normalize_ws

try:  # 纯 Python 常量模块，无外部依赖
    from app.prompts.longform import v3 as lf_prompts

    METHOD_DIMENSIONS = tuple(lf_prompts.METHOD_DIMENSIONS)
except Exception:  # noqa: BLE001 - 极端情况下兜底，保证 12 维校验可用
    METHOD_DIMENSIONS = (
        "故事结构", "开篇钩子", "人物动机", "人物成长弧线", "人物关系", "冲突递进",
        "爽点设计", "情绪循环", "悬念与伏笔", "场景推进", "章节留存", "世界观构建",
    )

LOCATION_RE = re.compile(r"第\s*(\d+)\s*章(?:[，,、\s]*第\s*(\d+)\s*行)?")
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
VALID_SCOPE_KINDS = ("full-book", "chapters", "excerpt", "single-chapter")
# 旧版 11 块 features 字段 → 自适应文风维度
STYLE_FIELD_MAP = (
    ("overall", "overall"),
    ("sentence", "sentence_structure"),
    ("paragraph", "paragraph_structure"),
    ("dialogue", "dialogue"),
    ("psychology", "psychology"),
    ("environment", "environment"),
    ("narration", "narration"),
    ("rhythm", "rhythm"),
    ("perspective", "perspective"),
    ("preference", "vocabulary_preference"),
)
ARTIFACT_FILES = {
    "style_analysis": "style-analysis.json",
    "style_assets": "style-assets.json",
    "method_assets": "method-assets.json",
    "outline": "outline.json",
    "beats": "beats.json",
    "cards": "cards/cards.json",
    "progress": "progress.json",
    "manifest": "manifest.json",
}


# ------------------------------------------------------------------ helpers
def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def _parse_location(value: Any) -> tuple[int | None, int | None]:
    match = LOCATION_RE.search(str(value or ""))
    if not match:
        return None, None
    chapter = int(match.group(1)) if match.group(1) else None
    line = int(match.group(2)) if match.group(2) else None
    return chapter, line


def legacy_root(settings: Any) -> Path:
    base = Path(getattr(settings, "data_converted_dir", "data/converted"))
    return base / "longform"


def _iter_run_dirs(root: Path, limit: int = 50) -> list[tuple[int, Path]]:
    if not root.is_dir():
        return []
    found: list[tuple[int, Path]] = []
    for child in root.glob("run-*"):
        if not child.is_dir():
            continue
        suffix = child.name.split("-")[-1]
        if suffix.isdigit():
            found.append((int(suffix), child))
    found.sort(key=lambda item: item[0], reverse=True)
    return found[: int(limit)]


def discover_legacy_runs(store: AdaptiveStore, settings: Any, book_id: int,
                         limit: int = 20) -> list[dict[str, Any]]:
    """发现属于指定书籍的旧 longform run（DB 优先，文件系统兜底）。"""

    root = legacy_root(settings)
    run_dirs = dict(_iter_run_dirs(root, limit=max(limit, 20)))
    db_run_ids: list[int] = []
    try:
        from sqlalchemy import text

        with store.engine.connect() as connection:
            rows = connection.execute(
                text("select id from longform_runs where book_id = :b order by id desc limit :l"),
                {"b": int(book_id), "l": int(limit)},
            ).scalars().all()
        db_run_ids = [int(x) for x in rows]
    except Exception:  # noqa: BLE001
        db_run_ids = []
    candidate_ids: list[int] = list(dict.fromkeys([*db_run_ids, *sorted(run_dirs, reverse=True)]))
    out: list[dict[str, Any]] = []
    for run_id in candidate_ids:
        run_dir = run_dirs.get(run_id)
        if run_dir is None:
            continue
        progress = _load_json(run_dir / "progress.json")
        progress_book = None
        if isinstance(progress, dict) and progress.get("bookId") is not None:
            try:
                progress_book = int(progress["bookId"])
            except (TypeError, ValueError):
                progress_book = None
        belongs = progress_book == int(book_id) or run_id in db_run_ids
        if not belongs:
            continue
        out.append({
            "run_id": run_id,
            "dir": str(run_dir),
            "book_id": int(book_id),
            "status": str((progress or {}).get("status") or "unknown") if isinstance(progress, dict) else "unknown",
            "total_batches": int((progress or {}).get("totalBatches") or 0) if isinstance(progress, dict) else 0,
            "completed_batches": int((progress or {}).get("completedBatches") or 0) if isinstance(progress, dict) else 0,
            "has_style_analysis": (run_dir / "style-analysis.json").is_file(),
            "has_method_assets": (run_dir / "method-assets.json").is_file(),
            "has_outline": (run_dir / "outline.json").is_file(),
            "has_cards": (run_dir / "cards" / "cards.json").is_file(),
            "has_beats": (run_dir / "beats.json").is_file(),
        })
        if len(out) >= int(limit):
            break
    return out


# ------------------------------------------------------------------ validators
def _verify_manifest(run_dir: Path, manifest: Any) -> dict[str, Any]:
    """返回 {present, verified, files_ok: {name: bool}, mismatches: [...], missing: [...]}。"""

    result: dict[str, Any] = {
        "present": isinstance(manifest, dict) and isinstance(manifest.get("files"), list),
        "verified": False, "files_ok": {}, "mismatches": [], "missing": [],
    }
    if not result["present"]:
        return result
    all_ok = True
    for entry in manifest.get("files") or []:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "")
        if not name:
            continue
        target = run_dir / name
        if not target.is_file():
            result["files_ok"][name] = False
            result["missing"].append(name)
            all_ok = False
            continue
        expected = str(entry.get("sha256") or "")
        actual = _sha256_file(target)
        ok = (not expected) or actual == expected
        result["files_ok"][name] = ok
        if not ok:
            result["mismatches"].append(name)
            all_ok = False
    result["verified"] = all_ok and bool(result["files_ok"])
    return result


def _verify_full_read(*, progress: Any, outline_data: Any, snapshot_total_chapters: int,
                      scope_kind: str) -> dict[str, Any]:
    """校验旧 run 是否具备真实全文覆盖记录（用于决定能否标注 full-book）。

    manifest sha256 只证明文件完整性；证据位置存在只证明引用可回查；
    两者都不能单独证明"全书已被读完"。因此 full-book 还需要 progress/outline 的覆盖记录。
    """

    progress = progress if isinstance(progress, dict) else {}
    outline_data = outline_data if isinstance(outline_data, dict) else {}
    coverage_block = outline_data.get("coverage") if isinstance(outline_data.get("coverage"), dict) else {}
    status = str(progress.get("status") or "").lower()
    try:
        total_batches = int(progress.get("totalBatches") or 0)
        completed_batches = int(progress.get("completedBatches") or 0)
        failed_batches = int(progress.get("failedBatches") or 0)
    except (TypeError, ValueError):
        total_batches, completed_batches, failed_batches = 0, 0, 0
    coverage_value = progress.get("coverage")
    try:
        coverage = float(coverage_value) if coverage_value is not None else None
    except (TypeError, ValueError):
        coverage = None
    try:
        outline_total = int(coverage_block.get("totalChapters") or 0)
        outline_profiled = int(coverage_block.get("chaptersWithProfile") or 0)
    except (TypeError, ValueError):
        outline_total, outline_profiled = 0, 0
    missing_chapters = coverage_block.get("missingChapters")
    missing_list = missing_chapters if isinstance(missing_chapters, list) else []
    checks = {
        "scopeKindIsFullBook": scope_kind == "full-book",
        "progressStatusCompleted": status in {"completed", "done", "finished"},
        "allBatchesCompleted": total_batches > 0 and completed_batches >= total_batches,
        "noFailedBatches": failed_batches == 0,
        "coverageFull": (coverage is None) or coverage >= 0.999,
        "outlineNoMissingChapters": not missing_list if coverage_block else True,
        "outlineCoverageComplete": (
            outline_total > 0 and outline_profiled >= outline_total if coverage_block else True
        ),
        "snapshotChaptersCovered": (
            snapshot_total_chapters <= 0 or outline_total <= 0
            or outline_total >= snapshot_total_chapters
        ),
    }
    basis = [name for name, ok in checks.items() if ok]
    failed = [name for name, ok in checks.items() if not ok]
    verified = scope_kind == "full-book" and not failed
    return {
        "requiredForScopeKind": "full-book",
        "scopeKind": scope_kind,
        "verified": bool(verified),
        "basis": basis,
        "failedChecks": failed,
        "reason": "" if verified else (
            "非 full-book 范围，无需全文覆盖记录" if scope_kind != "full-book"
            else "缺少真实全文覆盖记录：" + ", ".join(failed)
        ),
        "progress": {
            "status": status, "totalBatches": total_batches,
            "completedBatches": completed_batches, "failedBatches": failed_batches,
            "coverage": coverage,
        },
        "outlineCoverage": {
            "totalChapters": outline_total, "chaptersWithProfile": outline_profiled,
            "missingChapters": len(missing_list),
        },
        "snapshotTotalChapters": int(snapshot_total_chapters),
    }


def _validate_style_analysis(store: AdaptiveStore, snapshot_id: int, data: Any,
                             manifest_files_ok: dict[str, bool]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "valid": False, "errors": [], "analysis_id": "", "scope": {}, "channel": {},
        "source": {}, "features": {}, "conclusions": [], "verified_evidence": [],
        "unverified_evidence": 0, "location_mismatches": 0,
        "manifest_ok": bool(manifest_files_ok.get(ARTIFACT_FILES["style_analysis"], False)),
    }
    if not isinstance(data, dict):
        out["errors"].append("style-analysis.json 不是合法 JSON 对象")
        return out
    if int(data.get("schemaVersion") or 0) != 1:
        out["errors"].append("schemaVersion 必须为 1")
    analysis_id = str(data.get("analysisId") or "")
    if not UUID_RE.match(analysis_id):
        out["errors"].append("analysisId 不是合法 UUID")
    scope = data.get("scope") if isinstance(data.get("scope"), dict) else {}
    scope_kind = str(scope.get("kind") or "")
    if scope_kind not in VALID_SCOPE_KINDS:
        out["errors"].append(f"scope.kind 非法：{scope_kind}")
    features = data.get("features") if isinstance(data.get("features"), dict) else {}
    non_empty = [
        key for key, _ in STYLE_FIELD_MAP if str(features.get(key) or "").strip()
    ]
    if not non_empty:
        out["errors"].append("features 为空，无法作为文风资料复用")
    channel = data.get("channel") if isinstance(data.get("channel"), dict) else {}
    if str(channel.get("type") or "") not in {"external-chatgpt", "local-api"}:
        out["errors"].append("channel.type 非法")
    out.update({
        "analysis_id": analysis_id, "scope": scope, "channel": channel,
        "source": data.get("source") if isinstance(data.get("source"), dict) else {},
        "features": features,
        "conclusions": [str(x) for x in (data.get("conclusions") or []) if str(x).strip()][:24],
    })
    # 证据逐条程序回查当前源快照（不采信旧文件里声明的行号）
    verified: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in data.get("evidence") or []:
        if not isinstance(item, dict):
            continue
        excerpt = str(item.get("excerpt") or "").strip()
        if not excerpt:
            out["unverified_evidence"] += 1
            continue
        match = store.verify_excerpt(snapshot_id, excerpt)
        if not match:
            out["unverified_evidence"] += 1
            continue
        declared_chapter, _declared_line = _parse_location(item.get("location"))
        if declared_chapter is not None and int(declared_chapter) != int(match["chapter_number"]):
            out["location_mismatches"] += 1
        key = str(match.get("evidence_hash") or normalize_ws(excerpt))
        if key in seen:
            continue
        seen.add(key)
        verified.append({
            "chapter_id": match["chapter_id"],
            "chapter_number": int(match["chapter_number"]),
            "start_line": int(match["start_line"]),
            "end_line": int(match["end_line"]),
            "start_offset": int(match["start_offset"]),
            "end_offset": int(match["end_offset"]),
            "excerpt": str(match["excerpt"])[:200],
            "verified": True,
            "evidence_hash": key,
            "declared_location": str(item.get("location") or ""),
            "confidence": str(item.get("confidence") or "medium"),
            "why": str(item.get("why") or "")[:120],
        })
    out["verified_evidence"] = verified
    out["valid"] = not out["errors"]
    return out


def _validate_method_assets(data: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"valid_items": [], "invalid_count": 0, "errors": []}
    if not isinstance(data, list):
        out["invalid_count"] = 1
        out["errors"].append("method-assets.json 不是数组")
        return out
    seen_dims: set[str] = set()
    for item in data:
        if not isinstance(item, dict):
            out["invalid_count"] += 1
            continue
        dimension = str(item.get("dimension") or "")
        asset_id = str(item.get("assetId") or "")
        title = str(item.get("title") or "").strip()
        observation = str(item.get("observation") or "").strip()
        transferable = str(item.get("transferable") or "").strip()
        if (dimension not in METHOD_DIMENSIONS or not UUID_RE.match(asset_id)
                or not title or not observation or not transferable):
            out["invalid_count"] += 1
            continue
        if dimension in seen_dims:
            out["invalid_count"] += 1
            continue
        seen_dims.add(dimension)
        out["valid_items"].append({
            "schemaVersion": 1,
            "assetId": asset_id,
            "analysisId": str(item.get("analysisId") or ""),
            "dimension": dimension,
            "title": title[:120],
            "observation": observation[:400],
            "mechanism": str(item.get("mechanism") or "")[:400],
            "transferable": transferable[:400],
            "applicability": str(item.get("applicability") or "")[:300],
            "limitations": str(item.get("limitations") or "")[:300],
            "evidence": [e for e in (item.get("evidence") or []) if isinstance(e, dict)][:8],
            "guidance": str(item.get("guidance") or "")[:400],
            "version": str(item.get("version") or "V1.0"),
        })
    return out


def _validate_style_assets(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, list):
        return []
    out = []
    for item in data:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        prompt = str(item.get("prompt") or "").strip()
        if not name or not prompt:
            continue
        out.append({
            "name": name[:120],
            "category": str(item.get("category") or "")[:80],
            "analysisId": str(item.get("analysisId") or ""),
            "features": item.get("features") if isinstance(item.get("features"), dict) else {},
            "prompt": prompt[:1200],
            "forbidden": [str(x) for x in (item.get("forbidden") or [])][:12],
            "note": str(item.get("note") or "")[:300],
        })
    return out


def _map_style_content(*, style: dict[str, Any], analysis_id: str, run_id: int,
                       verified_evidence: list[dict[str, Any]], manifest_ok: bool,
                       unverified_evidence: int, full_read: dict[str, Any] | None = None) -> dict[str, Any]:
    scope = style.get("scope") or {}
    scope_kind = str(scope.get("kind") or "excerpt")
    features_raw = style.get("features") or {}
    chapters_from_scope: list[int] = []
    for value in (scope.get("chapters") or []):
        if str(value).isdigit():
            chapters_from_scope.append(int(value))
    chapters = sorted({int(e["chapter_number"]) for e in verified_evidence} | set(chapters_from_scope))
    if scope_kind == "full-book" and not chapters:
        # 全书范围但没有证据章节号时，至少用已验证证据的章节
        chapters = sorted({int(e["chapter_number"]) for e in verified_evidence})
    full_read = full_read or {}
    full_read_verified = bool(full_read.get("verified"))
    if scope_kind == "full-book":
        # legacyVerified 不得单独作为 full-book 依据：缺真实全文覆盖记录时降级范围
        effective_scope_kind = "full-book" if full_read_verified else (
            "chapters" if chapters else "excerpt"
        )
    elif scope_kind in VALID_SCOPE_KINDS:
        effective_scope_kind = scope_kind
    else:
        effective_scope_kind = "chapters" if chapters else "excerpt"
    feature_scope = "stable_general" if effective_scope_kind == "full-book" else (
        "early_stage" if len(chapters) < 10 else "stable_general"
    )
    features: list[dict[str, Any]] = []
    for field_name, dimension in STYLE_FIELD_MAP:
        finding = str(features_raw.get(field_name) or "").strip()
        if not finding:
            continue
        evidence_refs = [
            {"chapter_id": ev["chapter_id"], "excerpt": ev["excerpt"][:120], "verified": True}
            for ev in verified_evidence[:2]
        ]
        features.append({
            "dimension": dimension,
            "finding": finding[:400],
            "scope": feature_scope,
            "applicable_when": f"旧版 longform 分析范围：{scope_kind}（run-{run_id}）",
            "evidence": evidence_refs,
            "confidence": "medium",
            "status": "stable",
            "source": "legacy_longform",
        })
    return {
        "source": "legacy_longform",
        "legacy_run_id": int(run_id),
        "legacy_analysis_id": analysis_id,
        "legacy_scope": scope,
        "legacy_scope_kind": scope_kind,
        "legacy_effective_scope_kind": effective_scope_kind,
        "legacy_full_read": full_read,
        "legacy_full_read_verified": full_read_verified,
        "legacy_manifest_verified": bool(manifest_ok),
        "legacy_model": str((style.get("channel") or {}).get("model") or ""),
        "legacy_features_raw": features_raw,
        "legacy_conclusions": style.get("conclusions") or [],
        "features": features,
        "sample_chapters": chapters,
        "convergence": {"converged": True, "method": "legacy_reuse", "reused": True,
                        "note": f"直接复用旧版 longform run-{run_id} 的已验证分析成果，未重新调用模型"},
        "program_stats": {},
        "conflicts": [],
        "uncertainties": [
            f"旧版分析范围：{scope_kind}（实际导出范围：{effective_scope_kind}）；"
            f"证据已按当前源快照重新回查（丢弃未验证 {unverified_evidence} 条）"
            + ("" if full_read_verified or scope_kind != "full-book"
               else "；缺少真实全文覆盖记录，已降级范围，不标记 legacyVerified"),
            "程序回查仅验证证据片段在原文中的存在性与位置，不构成对其语义支持结论的证明；"
            "manifest sha256 仅证明文件完整性，均需复核确认。",
        ],
        "dropped_unverified_observations": int(unverified_evidence),
    }


def _build_outline_content(outline_data: Any, run_id: int) -> dict[str, Any] | None:
    if not isinstance(outline_data, dict):
        return None
    outline = outline_data.get("outline") if isinstance(outline_data.get("outline"), dict) else outline_data
    if not isinstance(outline, dict):
        return None
    logline = str(outline.get("logline") or "").strip()
    parts = outline.get("parts") if isinstance(outline.get("parts"), list) else []
    if not logline and not parts:
        return None
    stages = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        rng = part.get("chapterRange") if isinstance(part.get("chapterRange"), list) else [0, 0]
        try:
            chapter_range = [int(rng[0]), int(rng[-1])]
        except (TypeError, ValueError, IndexError):
            chapter_range = [0, 0]
        stages.append({
            "name": str(part.get("name") or part.get("part") or "阶段")[:80],
            "chapter_range": chapter_range,
            "summary": str(part.get("summary") or "")[:400],
            "key_events": [str(x)[:80] for x in (part.get("keyEvents") or part.get("key_events") or [])][:8],
            "state_change": str(part.get("stateChange") or part.get("state_change") or "")[:200],
        })
    cast = outline.get("cast") if isinstance(outline.get("cast"), list) else []
    return {
        "source": "legacy_longform",
        "legacy_run_id": int(run_id),
        "genre": str(outline.get("genre") or ""),
        "mainline": logline[:400],
        "premise": str(outline.get("premise") or outline.get("setting") or "")[:400],
        "main_plot": str(outline.get("mainPlot") or outline.get("main_plot") or logline)[:800],
        "stages": stages,
        "main_characters": [
            {
                "name": str(c.get("name") or "")[:40],
                "role": str(c.get("role") or "")[:40],
                "identity": str(c.get("identity") or "")[:120],
                "relationship": str(c.get("relationship") or "")[:160],
                "arc": str(c.get("arc") or "")[:200],
            }
            for c in cast[:12] if isinstance(c, dict) and str(c.get("name") or "").strip()
        ],
        "world_rules": [
            {"rule": str(r)[:160], "limit": "", "confirmed": False}
            for r in (outline.get("worldRules") or outline.get("world_rules") or [])[:8]
        ],
        "long_term_conflicts": [str(x)[:120] for x in (outline.get("conflicts") or [])[:8]],
        "unresolved": [str(x)[:120] for x in (outline.get("unresolved") or [])[:8]],
        "serialization_status": f"旧版 longform run-{run_id} 全书大纲复用",
        "coverage_note": "来自旧版全书/分章精读产出，经结构与证据校验后复用；未重新调用模型。",
        "legacy_outline_raw": outline,
    }


def _build_character_contents(cards_data: Any, run_id: int) -> list[dict[str, Any]]:
    if not isinstance(cards_data, dict):
        return []
    cards = cards_data.get("cards") if isinstance(cards_data.get("cards"), list) else []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for card in cards:
        if not isinstance(card, dict):
            continue
        name = str(card.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        md = str(card.get("md") or "")
        out.append({
            "name": name[:40],
            "role": str(card.get("role") or "")[:40],
            "identity": str(card.get("identity") or "")[:120],
            "aliases": [],
            "state_history": [],
            "relationships": [],
            "source": "legacy_longform",
            "legacy_run_id": int(run_id),
            "legacy_card_md": md[:6000],
            "contains_creative_suggestions": "[创作建议]" in md,
        })
    return out


def _build_chapter_outlines(beats_data: Any, run_id: int) -> list[dict[str, Any]]:
    if not isinstance(beats_data, dict):
        return []
    chapters = beats_data.get("chapters") if isinstance(beats_data.get("chapters"), list) else []
    out: list[dict[str, Any]] = []
    seen: set[int] = set()
    for item in chapters:
        if not isinstance(item, dict):
            continue
        try:
            number = int(item.get("chapter") or 0)
        except (TypeError, ValueError):
            number = 0
        if number <= 0 or number in seen:
            continue
        seen.add(number)
        out.append({
            "chapter_number": number,
            "title": str(item.get("title") or "")[:120],
            "summary": str(item.get("chapterGoal") or item.get("chapter_goal") or "")[:400],
            "conflict": str(item.get("conflict") or "")[:200],
            "pov": str(item.get("pov") or "")[:40],
            "time": str(item.get("time") or "")[:60],
            "place": str(item.get("place") or "")[:60],
            "characters": [str(x)[:40] for x in (item.get("persons") or [])][:12],
            "beats": [b for b in (item.get("beats") or []) if isinstance(b, dict)][:20],
            "source": "legacy_longform",
            "legacy_run_id": int(run_id),
            "confidence": "medium",
        })
    return out


# ------------------------------------------------------------------ import
def _resolve_key(store: AdaptiveStore, book_id: int, snapshot_id: int, asset_type: str,
                 preferred_key: str, legacy_key: str,
                 matches: Callable[[dict[str, Any]], bool]) -> tuple[str, bool]:
    """避免覆盖自适应资产：若同键已被自适应资产占用，改用 legacy 专用键。

    只匹配当前源快照的资产：原文版本变化后重新导入会生成新稳定 ID 并重定位证据，
    不会被旧快照上的导入记录误判为已导入。
    返回 (key, already_imported)。
    """

    existing = [
        asset for asset in store.list_assets(
            book_id, asset_type=asset_type, include_inactive=True, limit=5000)
        if asset.get("snapshot_id") in (None, snapshot_id)
    ]
    for asset in existing:
        content = asset.get("content")
        if isinstance(content, dict) and matches(content):
            return str(asset.get("asset_key") or preferred_key), True
    for asset in existing:
        if str(asset.get("asset_key") or "") == preferred_key:
            return legacy_key, False
    return preferred_key, False


def _empty_metrics() -> dict[str, Any]:
    return {
        "old_analysis_batches": 0,
        "reusable_batches": 0,
        "imported_assets": 0,
        "updated_assets": 0,
        "unchanged_assets": 0,
        "deduplicated_assets": 0,
        "reused_evidence": 0,
        "skipped_model_calls": 0,
        "skipped_model_calls_note": (
            "导入过程本身不调用模型，实测跳过调用数为 0；"
            "任务执行阶段实际跳过调用记录在 ar_tasks.result.actualSkippedModelCalls"
        ),
        "estimated_model_calls_avoided": 0,
        "estimated_model_calls_avoided_detail": {},
        "estimated_model_calls_avoided_measured": False,
        "invalid_or_unusable_results": 0,
        "unverified_evidence": 0,
        "location_mismatches": 0,
    }


def import_legacy_analysis(store: AdaptiveStore, settings: Any, book_id: int, *,
                           run_id: int | None = None, dry_run: bool = False,
                           asset_types: list[str] | None = None,
                           actor: str = "legacy-import") -> dict[str, Any]:
    """把旧 longform run 的通用资产导入自适应资产库（默认导入最新有效 run）。"""

    snapshot = store.latest_snapshot(book_id)
    if snapshot is None:
        raise ValueError("尚未完成原文预处理（source snapshot 不存在），请先运行 preprocess")
    snapshot_id = int(snapshot["id"])
    source_hash = str(snapshot.get("source_hash") or "")
    import_id = str(uuid.uuid4())
    metrics = _empty_metrics()
    report: dict[str, Any] = {
        "import_id": import_id, "book_id": int(book_id), "snapshot_id": snapshot_id,
        "run_id": 0, "dry_run": bool(dry_run), "status": "completed",
        "legacy_run_dir": "", "candidate_runs": [], "artifacts": {},
        "legacy_full_read": None,
        "metrics": metrics, "imported": [], "errors": [], "warnings": [],
        "persisted": False,
    }
    candidates = discover_legacy_runs(store, settings, book_id, limit=20)
    report["candidate_runs"] = [
        {"run_id": c["run_id"], "status": c["status"],
         "has_style_analysis": c["has_style_analysis"], "has_method_assets": c["has_method_assets"]}
        for c in candidates
    ]
    if run_id is not None:
        selected = next((c for c in candidates if int(c["run_id"]) == int(run_id)), None)
        if selected is None:
            raise ValueError(f"legacy run not found for book {book_id}: run-{run_id}")
    else:
        selected = next(
            (c for c in candidates if c["has_style_analysis"] or c["has_method_assets"]
             or c["has_outline"]),
            None,
        )
    if selected is None:
        report["status"] = "no_legacy_run"
        report["warnings"].append("未发现属于该书的旧 longform 导出目录（data/converted/longform/run-*）")
        if not dry_run:
            store.save_legacy_import(import_id=import_id, book_id=book_id, snapshot_id=snapshot_id,
                                     run_id=0, status="no_legacy_run", dry_run=False,
                                     metrics=metrics, report=report)
            report["persisted"] = True
        return report

    run_id_value = int(selected["run_id"])
    run_dir = Path(selected["dir"])
    report["run_id"] = run_id_value
    report["legacy_run_dir"] = str(run_dir)
    metrics["old_analysis_batches"] = int(selected.get("total_batches") or 0)

    manifest = _load_json(run_dir / ARTIFACT_FILES["manifest"])
    manifest_info = _verify_manifest(run_dir, manifest)
    manifest_files_ok: dict[str, bool] = dict(manifest_info.get("files_ok") or {})
    report["manifest"] = {
        "present": manifest_info["present"], "verified": manifest_info["verified"],
        "mismatches": manifest_info["mismatches"], "missing": manifest_info["missing"],
    }
    if manifest_info["mismatches"]:
        metrics["invalid_or_unusable_results"] += len(manifest_info["mismatches"])
        report["warnings"].append(f"manifest 校验失败文件：{manifest_info['mismatches']}")
    if manifest_info["missing"]:
        metrics["invalid_or_unusable_results"] += len(manifest_info["missing"])
        report["warnings"].append(f"manifest 列出的文件缺失：{manifest_info['missing']}")

    wanted = set(asset_types) if asset_types else {
        "style_analysis", "style_assets", "method_assets", "outline", "characters", "chapter_outlines",
    }
    skipped_model_detail: dict[str, int] = {}
    imported: list[dict[str, Any]] = report["imported"]

    def _record_artifact(name: str, present: bool, valid: bool, errors: list[str] | None = None) -> None:
        report["artifacts"][name] = {
            "present": bool(present), "valid": bool(valid),
            "manifestVerified": bool(manifest_files_ok.get(ARTIFACT_FILES.get(name, ""), False)),
            "errors": list(errors or []),
        }

    def _upsert(*, asset_type: str, key: str, title: str, content: Any, scope: dict[str, Any],
                confidence: str, status: str, evidence_refs: list[Any], reason: str) -> None:
        if dry_run:
            imported.append({"asset_id": store.stable_asset_id(book_id, source_hash, asset_type, key),
                             "asset_type": asset_type, "asset_key": key, "action": "would_import"})
            metrics["imported_assets"] += 1
            return
        result = store.upsert_asset(
            book_id=book_id, snapshot_id=snapshot_id, asset_type=asset_type, key=key,
            title=title, content=content, scope=scope, confidence=confidence, status=status,
            evidence_refs=evidence_refs, revision_reason=reason, actor=actor,
            source_hash=source_hash,
        )
        if result.get("created"):
            action = "created"
            metrics["imported_assets"] += 1
        elif result.get("changed"):
            action = "updated"
            metrics["updated_assets"] += 1
        else:
            action = "unchanged"
            metrics["unchanged_assets"] += 1
        imported.append({"asset_id": result["asset_id"], "asset_type": asset_type,
                         "asset_key": key, "action": action,
                         "revision": result.get("revision")})

    # ---------------- style-analysis.json
    style_path = run_dir / ARTIFACT_FILES["style_analysis"]
    style_ok = False
    verified_evidence: list[dict[str, Any]] = []
    if "style_analysis" in wanted and style_path.is_file():
        raw_style = _load_json(style_path)
        style = _validate_style_analysis(store, snapshot_id, raw_style, manifest_files_ok)
        _record_artifact("style_analysis", True, style["valid"], style["errors"])
        if not style["valid"]:
            metrics["invalid_or_unusable_results"] += 1
            report["errors"].append({"artifact": "style-analysis.json", "errors": style["errors"]})
        else:
            style_ok = True
            verified_evidence = style["verified_evidence"]
            metrics["reused_evidence"] += len(verified_evidence)
            metrics["unverified_evidence"] += style["unverified_evidence"]
            metrics["location_mismatches"] += style["location_mismatches"]
            if style["unverified_evidence"]:
                metrics["invalid_or_unusable_results"] += style["unverified_evidence"]
            if style["location_mismatches"]:
                report["warnings"].append(
                    f"{style['location_mismatches']} 条证据声明的章节位置与程序回查不一致，已按程序回查位置记录"
                )
            analysis_id = style["analysis_id"]
            legacy_scope_kind = str((style["scope"] or {}).get("kind") or "excerpt")
            progress_data = _load_json(run_dir / ARTIFACT_FILES["progress"])
            outline_cov_data = _load_json(run_dir / ARTIFACT_FILES["outline"])
            full_read = _verify_full_read(
                progress=progress_data, outline_data=outline_cov_data,
                snapshot_total_chapters=len(store.list_chapters(snapshot_id)),
                scope_kind=legacy_scope_kind,
            )
            report["legacy_full_read"] = full_read
            if legacy_scope_kind == "full-book" and not full_read["verified"]:
                report["warnings"].append(
                    "旧版分析声明 full-book，但缺少真实全文覆盖记录（"
                    + ", ".join(full_read.get("failedChecks") or [])
                    + "）；已降级范围且不标记 legacyVerified"
                )
            content = _map_style_content(
                style=style, analysis_id=analysis_id, run_id=run_id_value,
                verified_evidence=verified_evidence,
                manifest_ok=style["manifest_ok"], unverified_evidence=style["unverified_evidence"],
                full_read=full_read,
            )
            effective_scope_kind = str(content.get("legacy_effective_scope_kind") or "excerpt")
            scope = {
                "kind": ("legacy_full_book" if effective_scope_kind == "full-book"
                         else f"legacy_{effective_scope_kind}"),
                "legacyScopeKind": legacy_scope_kind,
                "legacyEffectiveScopeKind": effective_scope_kind,
                "chapters": content["sample_chapters"],
                "run_id": run_id_value,
                "note": (f"旧版 longform run-{run_id_value} 复用（原范围 {legacy_scope_kind}，"
                         f"实际范围 {effective_scope_kind}）"),
            }
            key, already = _resolve_key(
                store, book_id, snapshot_id, "style_profile", "style_profile",
                f"legacy_style_profile:run{run_id_value}",
                lambda c: c.get("legacy_analysis_id") == analysis_id,
            )
            full_book_ok = legacy_scope_kind != "full-book" or bool(full_read["verified"])
            status = "source_verified" if (
                style["manifest_ok"] and verified_evidence and full_book_ok
            ) else "provisional"
            if already:
                metrics["deduplicated_assets"] += 1
                imported.append({"asset_id": store.stable_asset_id(book_id, source_hash, "style_profile", key),
                                 "asset_type": "style_profile", "asset_key": key,
                                 "action": "deduplicated"})
            else:
                _upsert(
                    asset_type="style_profile", key=key, title="文风画像",
                    content=content, scope=scope, confidence="medium", status=status,
                    evidence_refs=verified_evidence[:16],
                    reason=f"旧版 longform run-{run_id_value} 成果复用（{legacy_scope_kind}）",
                )
            if effective_scope_kind == "full-book" and selected.get("completed_batches"):
                skipped_model_detail["style_sampling_batches"] = int(selected["completed_batches"])
            if verified_evidence:
                skipped_model_detail["style_feature_merge"] = 1
    elif "style_analysis" in wanted:
        _record_artifact("style_analysis", False, False, ["文件不存在"])

    # ---------------- style-assets.json
    style_assets_path = run_dir / ARTIFACT_FILES["style_assets"]
    if "style_assets" in wanted and style_assets_path.is_file():
        items = _validate_style_assets(_load_json(style_assets_path))
        _record_artifact("style_assets", True, bool(items),
                         [] if items else ["无可用文风规则资产"])
        if not items:
            metrics["invalid_or_unusable_results"] += 1
        for index, item in enumerate(items):
            digest = hashlib.sha1(
                f"{item['name']}|{item['analysisId']}".encode("utf-8")
            ).hexdigest()[:10]
            key, already = _resolve_key(
                store, book_id, snapshot_id, "style_asset", f"legacy_style_asset:{digest}",
                f"legacy_style_asset:run{run_id_value}:{digest}",
                lambda c, i=item: c.get("name") == i["name"] and c.get("source") == "legacy_longform",
            )
            content = {**item, "source": "legacy_longform", "legacy_run_id": run_id_value}
            if already:
                metrics["deduplicated_assets"] += 1
                imported.append({"asset_id": store.stable_asset_id(book_id, source_hash, "style_asset", key),
                                 "asset_type": "style_asset", "asset_key": key, "action": "deduplicated"})
                continue
            _upsert(asset_type="style_asset", key=key, title=f"文风规则：{item['name']}",
                    content=content, scope={"kind": "legacy_style_rule", "run_id": run_id_value},
                    confidence="medium", status="provisional", evidence_refs=[],
                    reason=f"旧版文风规则资产复用 run-{run_id_value}")
    elif "style_assets" in wanted:
        _record_artifact("style_assets", False, False, ["文件不存在"])

    # ---------------- method-assets.json
    method_path = run_dir / ARTIFACT_FILES["method_assets"]
    method_imported = 0
    if "method_assets" in wanted and method_path.is_file():
        checked = _validate_method_assets(_load_json(method_path))
        valid_items = checked["valid_items"]
        _record_artifact("method_assets", True, bool(valid_items),
                         checked["errors"] + ([] if valid_items else ["无可用方法资产"]))
        metrics["invalid_or_unusable_results"] += int(checked["invalid_count"])
        if checked["invalid_count"]:
            report["warnings"].append(f"method-assets 有 {checked['invalid_count']} 条无效/重复维度被跳过")
        for item in valid_items:
            dimension = item["dimension"]
            key, already = _resolve_key(
                store, book_id, snapshot_id, "method_asset", f"legacy_method:run{run_id_value}:{dimension}",
                f"legacy_method:run{run_id_value}:{dimension}",
                lambda c, i=item: c.get("assetId") == i["assetId"] and c.get("source") == "legacy_longform",
            )
            content = {**item, "source": "legacy_longform", "legacy_run_id": run_id_value}
            if already:
                metrics["deduplicated_assets"] += 1
                imported.append({"asset_id": store.stable_asset_id(book_id, source_hash, "method_asset", key),
                                 "asset_type": "method_asset", "asset_key": key, "action": "deduplicated"})
                continue
            _upsert(asset_type="method_asset", key=key, title=f"方法资产：{dimension}",
                    content=content,
                    scope={"kind": "legacy_method", "run_id": run_id_value, "dimension": dimension},
                    confidence="medium", status="provisional", evidence_refs=[],
                    reason=f"旧版 12 维方法资产复用 run-{run_id_value}")
            method_imported += 1
        if valid_items:
            # 旧版每 4 个维度一次模型调用，12 维 = 3 次
            skipped_model_detail["method_assets"] = (len(METHOD_DIMENSIONS) + 3) // 4
    elif "method_assets" in wanted:
        _record_artifact("method_assets", False, False, ["文件不存在"])

    # ---------------- outline.json
    outline_path = run_dir / ARTIFACT_FILES["outline"]
    if "outline" in wanted and outline_path.is_file():
        outline_content = _build_outline_content(_load_json(outline_path), run_id_value)
        _record_artifact("outline", True, outline_content is not None,
                         [] if outline_content else ["outline.json 缺少 logline/parts"])
        if outline_content is None:
            metrics["invalid_or_unusable_results"] += 1
        else:
            key, already = _resolve_key(
                store, book_id, snapshot_id, "global_outline", "global_outline",
                f"legacy_global_outline:run{run_id_value}",
                lambda c: c.get("source") == "legacy_longform" and int(c.get("legacy_run_id") or 0) == run_id_value,
            )
            if already:
                metrics["deduplicated_assets"] += 1
                imported.append({"asset_id": store.stable_asset_id(book_id, source_hash, "global_outline", key),
                                 "asset_type": "global_outline", "asset_key": key, "action": "deduplicated"})
            else:
                _upsert(asset_type="global_outline", key=key, title="全书粗纲",
                        content=outline_content,
                        scope={"kind": "legacy_outline", "run_id": run_id_value,
                               "source_kind": "legacy_longform"},
                        confidence="medium", status="provisional", evidence_refs=[],
                        reason=f"旧版全书大纲复用 run-{run_id_value}")
                skipped_model_detail["global_outline"] = 1
    elif "outline" in wanted:
        _record_artifact("outline", False, False, ["文件不存在"])

    # ---------------- cards/cards.json
    cards_path = run_dir / ARTIFACT_FILES["cards"]
    if "characters" in wanted and cards_path.is_file():
        characters = _build_character_contents(_load_json(cards_path), run_id_value)
        _record_artifact("characters", True, bool(characters),
                         [] if characters else ["cards.json 无有效人物"])
        if not characters:
            metrics["invalid_or_unusable_results"] += 1
        for content in characters:
            name = content["name"]
            key, already = _resolve_key(
                store, book_id, snapshot_id, "character_profile", name, f"legacy_character:{name}:run{run_id_value}",
                lambda c, n=name: (c.get("source") == "legacy_longform"
                                   and int(c.get("legacy_run_id") or 0) == run_id_value
                                   and c.get("name") == n),
            )
            if already:
                metrics["deduplicated_assets"] += 1
                imported.append({"asset_id": store.stable_asset_id(book_id, source_hash, "character_profile", key),
                                 "asset_type": "character_profile", "asset_key": key,
                                 "action": "deduplicated"})
                continue
            _upsert(asset_type="character_profile", key=key, title=f"人物 {name}",
                    content=content,
                    scope={"kind": "legacy_character", "run_id": run_id_value},
                    confidence="medium", status="provisional", evidence_refs=[],
                    reason=f"旧版人物卡复用 run-{run_id_value}")
        if characters:
            skipped_model_detail["character_update"] = 1
    elif "characters" in wanted:
        _record_artifact("characters", False, False, ["文件不存在"])

    # ---------------- beats.json
    beats_path = run_dir / ARTIFACT_FILES["beats"]
    if "chapter_outlines" in wanted and beats_path.is_file():
        outlines = _build_chapter_outlines(_load_json(beats_path), run_id_value)
        _record_artifact("chapter_outlines", True, bool(outlines),
                         [] if outlines else ["beats.json 无有效章节"])
        if not outlines:
            metrics["invalid_or_unusable_results"] += 1
        for content in outlines:
            number = int(content["chapter_number"])
            key, already = _resolve_key(
                store, book_id, snapshot_id, "chapter_outline", f"ch_{number:04d}",
                f"legacy_ch_{number:04d}:run{run_id_value}",
                lambda c, n=number: (c.get("source") == "legacy_longform"
                                     and int(c.get("legacy_run_id") or 0) == run_id_value
                                     and int(c.get("chapter_number") or 0) == n),
            )
            if already:
                metrics["deduplicated_assets"] += 1
                imported.append({"asset_id": store.stable_asset_id(book_id, source_hash, "chapter_outline", key),
                                 "asset_type": "chapter_outline", "asset_key": key,
                                 "action": "deduplicated"})
                continue
            _upsert(asset_type="chapter_outline", key=key,
                    title=f"第{number}章 简明细纲（旧版复用）", content=content,
                    scope={"kind": "legacy_range", "chapters": [number], "run_id": run_id_value},
                    confidence="medium", status="provisional", evidence_refs=[],
                    reason=f"旧版逐章细纲复用 run-{run_id_value}")
        if outlines:
            skipped_model_detail["chapter_outlines"] = len(outlines)
    elif "chapter_outlines" in wanted:
        _record_artifact("chapter_outlines", False, False, ["文件不存在"])

    # ---------------- metrics & persistence
    reusable = 0
    if style_ok:
        reusable += int(selected.get("completed_batches") or 0) or 1
    elif method_imported:
        reusable += 1
    metrics["reusable_batches"] = reusable
    # 实测跳过调用：导入本身不调用模型，故为 0；推算值单列，不冒充实测
    metrics["skipped_model_calls"] = 0
    metrics["estimated_model_calls_avoided"] = int(sum(skipped_model_detail.values()))
    metrics["estimated_model_calls_avoided_detail"] = skipped_model_detail
    metrics["estimated_model_calls_avoided_measured"] = False
    if not dry_run:
        store.add_history(
            book_id=book_id, action="legacy_import",
            detail={"import_id": import_id, "run_id": run_id_value, "dry_run": False,
                    "metrics": metrics, "imported_assets": len(imported)},
        )
        store.save_legacy_import(import_id=import_id, book_id=book_id, snapshot_id=snapshot_id,
                                 run_id=run_id_value, status="completed", dry_run=False,
                                 metrics=metrics, report=report)
        report["persisted"] = True
    return report


def legacy_import_status(store: AdaptiveStore, settings: Any, book_id: int,
                         limit: int = 10) -> dict[str, Any]:
    """返回该书最近一次旧成果复用报告 + 历史记录 + 可发现的旧 run 列表。"""

    records = store.list_legacy_imports(book_id, limit=limit)
    candidates = discover_legacy_runs(store, settings, book_id, limit=20)
    latest = records[0] if records else None
    return {
        "book_id": int(book_id),
        "latest": latest,
        "history": [
            {"import_id": r.get("import_id"), "run_id": r.get("run_id"),
             "status": r.get("status"), "dry_run": r.get("dry_run"),
             "metrics": r.get("metrics") or {}, "created_at": str(r.get("created_at") or "")}
            for r in records
        ],
        "available_legacy_runs": candidates,
    }
