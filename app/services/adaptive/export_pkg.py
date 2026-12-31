"""自适应拆书导出包：initial / incremental / correction，复用 YTX/YXH 真实导入契约。

契约要点（与旧版 longform/export.py 一致）：
- schemaVersion=1；analysisId / assetId / sampleId 均为 UUID v4 格式（这里由稳定种子确定生成，
  同一资产跨多次导出保持不变）；
- scope.kind ∈ full-book | chapters | excerpt | single-chapter，抽样分析绝不伪造 full-book；
- channel.type=local-api；时间 ISO 8601；证据 ≤200 字且带位置（第X章，第N行，源文件物理行）。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.prompts.longform import current as lf_prompts
from app.services.adaptive import content_index as content_index_mod
from app.services.adaptive import outline_range as outline_range_mod
from app.services.adaptive import source_clean
from app.services.adaptive.store import AdaptiveStore, normalize_ws

STYLE_FILE = "style-analysis.json"
STYLE_MD = "style-analysis.md"
STYLE_ASSETS = "style-assets.json"
METHOD_ASSETS = "method-assets.json"
METHOD_REPORT = "method-report.md"
README = "拆书说明.txt"
PROGRESS = "progress.json"
MANIFEST = "manifest.json"
_SCHEMA_VERSION = 1
_METHOD_VERSION = "V1.0"
_WS_RE = re.compile(r"\s+")


# ------------------------------------------------------------------ helpers
def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def stable_uuid4(seed: str) -> str:
    """确定性 UUID（格式为 v4，同一 seed 永远得到同一 ID）。"""

    digest = hashlib.sha256(str(seed).encode("utf-8")).digest()[:16]
    raw = bytearray(digest)
    raw[6] = (raw[6] & 0x0F) | 0x40  # version 4
    raw[8] = (raw[8] & 0x3F) | 0x80  # RFC 4122 variant
    return str(uuid.UUID(bytes=bytes(raw)))


def _json(value: Any) -> str:
    # PostgreSQL 返回的资产/事件 dict 里含 datetime；导出 JSON 时必须可序列化
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


def _book_info(store: AdaptiveStore, book_id: int) -> dict[str, Any]:
    try:
        from sqlalchemy import text

        with store.engine.connect() as connection:
            row = connection.execute(
                text("select id, title, author from books where id = :b"), {"b": book_id}
            ).mappings().first()
        if row:
            return {"id": int(row["id"]), "title": str(row.get("title") or f"book-{book_id}"),
                    "author": str(row.get("author") or "")}
    except Exception:  # noqa: BLE001
        pass
    return {"id": book_id, "title": f"book-{book_id}", "author": ""}


def _safe_name(value: str, fallback: str = "book") -> str:
    safe = "".join(ch for ch in str(value or "") if ch not in '\\\\/:*?"<>|').strip()[:40]
    return safe or fallback


_INACTIVE_STATUSES = {"invalidated", "superseded"}


def _is_legacy_asset(asset: dict[str, Any]) -> bool:
    content = asset.get("content")
    if isinstance(content, dict) and str(content.get("source") or "") == "legacy_longform":
        return True
    return str(asset.get("asset_key") or "").startswith("legacy_")


def _asset_rank(asset: dict[str, Any]) -> tuple[Any, ...]:
    """有效资产选择顺序：非 legacy 优先 → legacy 新 run 优先 → revision 高优先 → updated_at 新优先。"""

    content = asset.get("content") if isinstance(asset.get("content"), dict) else {}
    legacy_run = int(content.get("legacy_run_id") or 0)
    return (
        1 if _is_legacy_asset(asset) else 0,
        -legacy_run,
        -int(asset.get("revision") or 0),
        -_ts(asset.get("updated_at")),
        str(asset.get("asset_key") or ""),
    )


def _matches_snapshot(asset: dict[str, Any], snapshot_id: int | None) -> bool:
    if snapshot_id is None:
        return True
    value = asset.get("snapshot_id")
    return value is None or int(value) == int(snapshot_id)


def _effective_assets(assets: list[dict[str, Any]], asset_type: str,
                      snapshot_id: int | None = None) -> list[dict[str, Any]]:
    return [
        asset for asset in assets
        if asset.get("asset_type") == asset_type
        and str(asset.get("status") or "") not in _INACTIVE_STATUSES
        and _matches_snapshot(asset, snapshot_id)
    ]


def _latest_asset(assets: list[dict[str, Any]], asset_type: str,
                  snapshot_id: int | None = None) -> dict[str, Any] | None:
    candidates = _effective_assets(assets, asset_type, snapshot_id)
    if not candidates:
        return None
    return min(candidates, key=_asset_rank)


def _assets_of(assets: list[dict[str, Any]], asset_type: str,
               snapshot_id: int | None = None) -> list[dict[str, Any]]:
    candidates = _effective_assets(assets, asset_type, snapshot_id)
    return sorted(candidates, key=_asset_rank)


def _dedupe_by(assets: list[dict[str, Any]], key_fn: Any) -> list[dict[str, Any]]:
    """按业务键去重（同名人物 / 同章号细纲）：新旧冲突资产只保留一个有效版本。"""

    best: dict[Any, dict[str, Any]] = {}
    for asset in assets:
        key = key_fn(asset)
        if key is None:
            continue
        current = best.get(key)
        if current is None or _asset_rank(asset) < _asset_rank(current):
            best[key] = asset
    return sorted(best.values(), key=lambda a: str(key_fn(a)))


def _parse(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except Exception:  # noqa: BLE001
            return default
    return default


def _style_trust(*, total_chapters: int, deep_chapters: int, actual_read_ratio: float,
                 sample_count: int, sample_target: int, sample_chapters: list[int],
                 dropped_observations: int = 0) -> dict[str, Any]:
    """文风抽样可信度：低可信只做参考，不能自动进入正式文风提示词。"""

    reasons: list[str] = []
    if total_chapters <= 0:
        reasons.append("没有章节")
    if actual_read_ratio < 0.25:
        reasons.append(f"实际精读比例不足（{actual_read_ratio:.2%} < 25%）")
    if deep_chapters <= 0:
        reasons.append("没有精读章节")
    if sample_target > 0 and sample_count < sample_target:
        reasons.append(f"文风样本不足（{sample_count}/{sample_target}）")
    if sample_chapters and max(sample_chapters) <= 1 and total_chapters > 3:
        reasons.append("只抽了开篇样本")
    if dropped_observations > 0:
        reasons.append(f"有 {dropped_observations} 条观察未通过原文回查")
    return {
        "confidence": "low" if reasons else "high",
        "promptUsage": "reference_only" if reasons else "formal",
        "reasons": reasons,
    }


def coverage_snapshot(store: AdaptiveStore, book_id: int, snapshot_id: int | None = None) -> dict[str, Any]:
    """进度语义分开统计：原文扫描 / 剧情略读 / 实际精读比例 / 文风样本 / 待校对等。"""

    snapshot = store.get_snapshot(snapshot_id) if snapshot_id else store.latest_snapshot(book_id)
    if snapshot is None:
        return {
            "source_scan_coverage": 0.0, "plot_skim_coverage": 0.0,
            "actual_text_read_ratio": 0.0, "style_sample_count": 0,
            "profile_status": "missing", "global_outline_status": "missing",
            "outline_ranges_completed": [], "content_index_coverage": 0.0,
            "pending_review_count": 0, "corrected_asset_count": 0,
            "stale_asset_count": 0, "unresolved_conflict_count": 0,
        }
    sid = int(snapshot["id"])
    chapters = store.list_chapters(sid)
    total = max(1, len(chapters))
    states = store.read_states(sid)
    sampled = sum(1 for s in states.values() if s.get("sampled"))
    skimmed = sum(1 for s in states.values() if s.get("skimmed"))
    deep = sum(1 for s in states.values() if s.get("deep_read"))
    outline_gen = sum(1 for s in states.values() if s.get("outline_generated"))
    skim_chars = sum(int(s.get("skim_chars") or 0) for s in states.values())
    total_chars = max(1, int(snapshot.get("total_chars") or 0))
    assets = store.list_assets(book_id, include_inactive=True, limit=5000)
    active = [
        a for a in assets
        if a.get("status") not in _INACTIVE_STATUSES and _matches_snapshot(a, sid)
    ]
    style_profile = _latest_asset(active, "style_profile", sid)
    global_outline = _latest_asset(active, "global_outline", sid)
    ranges = outline_range_mod.outline_ranges(store, book_id, snapshot_id=sid)
    reviews_pending = len(store.list_reviews(book_id, status="pending_approval", limit=500))
    reviews_pending += len(store.list_reviews(book_id, status="needs_review", limit=500))
    consistency = _latest_asset(active, "consistency_report", sid)
    conflicts = len((consistency or {}).get("content", {}).get("findings") or []) if consistency else 0
    cidx = content_index_mod.content_index_status(store, book_id)
    return {
        "source_scan_coverage": 1.0 if chapters else 0.0,
        "source_scan_note": "原文已确定性索引（章节/段落/行号），不等于已阅读",
        "plot_skim_coverage": round(skimmed / total, 4),
        "plot_skim_chars": skim_chars,
        "actual_text_read_ratio": round(min(1.0, (deep + skim_chars / max(1, total_chars) * total) / total), 4),
        "actual_deep_read_chapters": deep,
        "style_sample_count": sampled,
        "style_sample_target": int((((style_profile or {}).get("content") or {}).get("target_samples") or 0)),
        "style_sample_chapters": sorted(int(x) for x in (((style_profile or {}).get("content") or {}).get("sample_chapters") or [])),
        "profile_status": str((style_profile or {}).get("status") or "missing"),
        "global_outline_status": str((global_outline or {}).get("status") or "missing"),
        "outline_ranges_completed": [[r["chapter_start"], r["chapter_end"]] for r in ranges],
        "outline_chapters_generated": outline_gen,
        "content_index_coverage": cidx.get("coverage", 0.0),
        "content_index_scanned": cidx.get("chapters_indexed", 0),
        "pending_review_count": reviews_pending,
        "corrected_asset_count": sum(1 for a in active if a.get("status") == "corrected"),
        "stale_asset_count": sum(1 for a in active if a.get("status") in {"stale", "needs_review", "disputed"}),
        "unresolved_conflict_count": conflicts,
        "chapters_total": len(chapters),
        "total_chars": int(snapshot.get("total_chars") or 0),
        "total_lines": int(snapshot.get("total_lines") or 0),
        "total_assets": len(active),
        "style_trust": _style_trust(
            total_chapters=len(chapters), deep_chapters=deep,
            actual_read_ratio=round(min(1.0, (deep + skim_chars / max(1, total_chars) * total) / total), 4),
            sample_count=sampled,
            sample_target=int((((style_profile or {}).get("content") or {}).get("target_samples") or 0)),
            sample_chapters=sorted(int(x) for x in (((style_profile or {}).get("content") or {}).get("sample_chapters") or [])),
            dropped_observations=int(((style_profile or {}).get("content") or {}).get("dropped_unverified_observations") or 0),
        ),
    }


# ------------------------------------------------------------------ YTX mapping
def _chapter_number_map(store: AdaptiveStore, snapshot_id: int) -> dict[str, int]:
    return {str(c["chapter_id"]): int(c["chapter_number"]) for c in store.list_chapters(snapshot_id)}


def _evidence_location(ref: dict[str, Any], chapter_map: dict[str, int]) -> str:
    chapter_id = str(ref.get("chapter_id") or "")
    start_line = int(ref.get("start_line") or 0)
    number = chapter_map.get(chapter_id)
    if number and start_line:
        return f"第{number}章，第{start_line}行"
    return ""


def _collect_evidence(style_profile: dict[str, Any] | None, features: list[dict[str, Any]],
                      chapter_map: dict[str, int]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    evidence: list[dict[str, Any]] = []
    samples: list[dict[str, Any]] = []
    seen: set[str] = set()

    def accept(excerpt: str, location: str, *, feature: str = "文风", confidence: str = "medium",
               why: str = "") -> None:
        excerpt = str(excerpt or "").strip()[:200]
        key = _WS_RE.sub("", excerpt)
        if not key or key in seen:
            return
        if source_clean.is_ad_line(excerpt):
            return
        seen.add(key)
        loc = location or "原文（位置未标注）"
        evidence.append({
            "feature": feature or "文风", "excerpt": excerpt, "location": loc,
            "confidence": confidence if confidence in {"high", "medium", "low"} else "medium",
            "why": (why or "抽样章内已核对原文证据")[:200],
        })
        if len(samples) < 8:
            samples.append({"excerpt": excerpt, "location": loc, "note": (why or "抽样章内已核对原文证据")[:120]})

    for ref in ((style_profile or {}).get("evidence_refs") or []):
        if not isinstance(ref, dict):
            continue
        accept(str(ref.get("excerpt") or ""), _evidence_location(ref, chapter_map),
               confidence="high" if ref.get("verified") else "medium",
               why="抽样章内已核对原文证据")
    for feature in features:
        for ev in (feature.get("evidence") or [])[:2]:
            if not isinstance(ev, dict):
                continue
            chapter_id = str(ev.get("chapter_id") or "")
            ref = {"chapter_id": chapter_id, "start_line": 0}
            # 特征证据只有 chapter_id，无行号时标注到章
            loc = f"第{chapter_map[chapter_id]}章" if chapter_id in chapter_map else ""
            accept(str(ev.get("excerpt") or ""), loc, feature=str(feature.get("dimension") or "文风"),
                   confidence=str(feature.get("confidence") or "medium"),
                   why=str(feature.get("finding") or "")[:120])
    return evidence[:16], samples[:8]


def _features_block(features: list[dict[str, Any]]) -> dict[str, Any]:
    buckets: dict[str, list[str]] = {}

    def pick(*dimensions: str) -> str:
        parts: list[str] = []
        for dimension in dimensions:
            for feature in features:
                if feature.get("dimension") == dimension and feature.get("finding"):
                    text_value = str(feature["finding"])
                    if feature.get("scope") not in ("stable_general", "early_stage", "opening_specific"):
                        text_value = f"{text_value}（适用条件：{feature.get('scope')}）"
                    parts.append(text_value)
        return "；".join(parts[:4])[:600]

    overall_parts = [
        str(f.get("finding")) for f in features
        if f.get("scope") == "stable_general" and f.get("finding")
    ][:3]
    return {
        "overall": "；".join(overall_parts)[:400] or (pick("sentence_structure", "narration") or "抽样材料有限"),
        "sentence": pick("sentence_structure", "sentence_length"),
        "paragraph": pick("paragraph_structure"),
        "dialogue": pick("dialogue"),
        "psychology": pick("psychology"),
        "environment": pick("environment"),
        "narration": pick("narration", "information_release"),
        "rhythm": pick("rhythm"),
        "perspective": pick("perspective"),
        "preference": pick("vocabulary_preference", "chapter_transition"),
        "forbidden": [],
    }


def build_ytx_style(store: AdaptiveStore, *, book_id: int, snapshot: dict[str, Any], coverage: dict[str, Any] | None = None,
                    style_profile: dict[str, Any] | None, book: dict[str, Any],
                    model_id: str = "") -> tuple[dict[str, Any], str, list[dict[str, Any]]]:
    """从自适应文风画像生成 YTX 契约的 style-analysis.json / .md / style-assets.json。"""

    snapshot_id = int(snapshot["id"])
    source_hash = str(snapshot.get("source_hash") or "")
    total_chapters = int(snapshot.get("total_chapters") or 0)
    chapter_map = _chapter_number_map(store, snapshot_id)
    content = (style_profile or {}).get("content") or {}
    features_list = [f for f in (content.get("features") or []) if isinstance(f, dict)]
    sample_chapters = sorted(int(x) for x in (content.get("sample_chapters") or []) if str(x).isdigit())
    features = _features_block(features_list)
    evidence, samples = _collect_evidence(style_profile, features_list, chapter_map)
    analysis_id = stable_uuid4(f"analysis:{book_id}:{source_hash}:style")
    legacy_scope = content.get("legacy_scope") if isinstance(content.get("legacy_scope"), dict) else {}
    is_legacy = str(content.get("source") or "") == "legacy_longform"
    legacy_scope_kind = str(content.get("legacy_scope_kind") or legacy_scope.get("kind") or "")
    legacy_full_read = content.get("legacy_full_read") if isinstance(content.get("legacy_full_read"), dict) else {}
    full_read_verified = bool(legacy_full_read.get("verified"))
    effective_legacy_scope = str(content.get("legacy_effective_scope_kind") or "")
    if is_legacy and effective_legacy_scope in {"full-book", "chapters", "excerpt", "single-chapter"}:
        scope_kind = effective_legacy_scope
    elif is_legacy and legacy_scope_kind in {"full-book", "chapters", "excerpt", "single-chapter"}:
        # 兼容旧导入资产：没有 effective 字段时，full-book 必须由真实全文覆盖记录支撑
        if legacy_scope_kind == "full-book":
            scope_kind = "full-book" if full_read_verified else (
                "chapters" if sample_chapters else "excerpt"
            )
        else:
            scope_kind = legacy_scope_kind
    else:
        scope_kind = "chapters" if sample_chapters else "excerpt"
    evidence_verified = any(
        isinstance(ref, dict) and ref.get("verified")
        for ref in ((style_profile or {}).get("evidence_refs") or [])
    )
    legacy_verified = bool(
        is_legacy and content.get("legacy_manifest_verified") and evidence_verified
        and (scope_kind != "full-book" or full_read_verified)
    )
    legacy_run_id = int(content.get("legacy_run_id") or 0)
    if is_legacy:
        source_notes = (
            f"复用旧版 longform run-{legacy_run_id} 的分析成果（原范围 {legacy_scope_kind or '未知'}，"
            f"实际范围 {scope_kind}）；证据已按当前源快照重新回查（{len(evidence)} 条通过）。"
            + ("全书范围已核对 progress/outline 真实覆盖记录。" if scope_kind == "full-book"
               else "未通过全书覆盖校验的范围不标注 full-book。")
        )
        scope_note = (
            f"旧版 longform run-{legacy_run_id} 成果复用（原范围 {legacy_scope_kind or '未知'}，"
            f"实际范围 {scope_kind}）"
        )
    else:
        source_notes = (
            f"自适应文风抽样生成：抽样 {len(sample_chapters)}/{total_chapters} 章（前密后疏，"
            f"收敛判定为工程启发式）；非全文精读，未抽样章节不代表不存在该特征。"
            f"证据位置按原文核对（第X章，第N行，行号为源文件物理行）。"
        )
        scope_note = f"抽样 {len(sample_chapters)}/{total_chapters} 章（前密后疏），非全文精读"
    adaptive_meta: dict[str, Any] = (
        {
            "scopeKind": "legacy-imported",
            "legacyVerified": legacy_verified,
            "legacyFullReadVerified": full_read_verified,
            "legacyFullRead": {
                "verified": full_read_verified,
                "scopeKind": legacy_scope_kind,
                "effectiveScopeKind": scope_kind,
                "progress": legacy_full_read.get("progress") or {},
                "outlineCoverage": legacy_full_read.get("outlineCoverage") or {},
                "failedChecks": legacy_full_read.get("failedChecks") or [],
            },
            "legacyRunId": legacy_run_id,
            "legacyScopeKind": legacy_scope_kind,
            "legacyEffectiveScopeKind": scope_kind,
            "sampleChapters": sample_chapters,
            "convergence": content.get("convergence") or {},
            "programStats": content.get("program_stats") or {},
            "droppedUnverifiedObservations": content.get("dropped_unverified_observations", 0),
        }
        if is_legacy
        else {
            "scopeKind": "sampled",
            "sampleChapters": sample_chapters,
            "convergence": content.get("convergence") or {},
            "programStats": content.get("program_stats") or {},
            "droppedUnverifiedObservations": content.get("dropped_unverified_observations", 0),
        }
    )
    trust = dict((coverage or {}).get("style_trust") or {})
    if not trust:
        trust = {"confidence": "low", "promptUsage": "reference_only",
                 "reasons": ["缺少覆盖率元数据，按低可信处理"]}
    adaptive_meta["confidence"] = trust.get("confidence")
    adaptive_meta["promptUsage"] = trust.get("promptUsage")
    adaptive_meta["trustReasons"] = trust.get("reasons") or []
    analysis = {
        "schemaVersion": _SCHEMA_VERSION,
        "analysisId": analysis_id,
        "status": "raw",
        "trust": trust,
        "createdAt": _now_iso(),
        "source": {
            "title": book.get("title") or "",
            "author": book.get("author") or "",
            "origin": "文本文件",
            "fileHash": source_hash,
            "notes": source_notes,
        },
        "scope": {
            "kind": scope_kind,
            "chapters": sample_chapters,
            "wordCount": int(snapshot.get("total_chars") or 0),
            "sampleCount": len(sample_chapters),
            "note": scope_note,
        },
        "channel": {
            "type": "local-api", "model": model_id or "adaptive-llm", "provider": "local",
            "calledAt": _now_iso(),
        },
        "samples": [
            {"sampleId": stable_uuid4(f"sample:{book_id}:{source_hash}:{normalize_ws(s['excerpt'])[:60]}"),
             "excerpt": s["excerpt"], "location": s["location"], "note": s.get("note", "")}
            for s in samples
        ],
        "features": features,
        "conclusions": [f"{f.get('dimension')}：{f.get('finding')}"[:200] for f in features_list[:12]],
        "evidence": evidence,
        "reportFile": STYLE_MD,
        "adaptiveMeta": adaptive_meta,
    }
    md = _render_style_md(analysis, content)
    style_assets = _build_style_assets(analysis, content)
    return analysis, md, style_assets


def _render_style_md(analysis: dict[str, Any], content: dict[str, Any]) -> str:
    features = analysis.get("features") or {}
    lines = [f"# 《{analysis['source']['title']}》文风与叙事拆解报告（自适应抽样）\n"]
    lines.append("## 一、来源与范围\n")
    lines.append(f"- **书名**：{analysis['source']['title']}")
    lines.append(f"- **作者**：{analysis['source']['author'] or '未注明'}")
    lines.append(f"- **源文件 SHA-256**：`{analysis['source']['fileHash']}`")
    lines.append(f"- **分析范围**：{analysis['scope']['note']}（scope.kind = `{analysis['scope']['kind']}`）")
    lines.append(f"- **抽样章节**：{', '.join(str(x) for x in analysis['scope'].get('chapters') or []) or '无'}")
    lines.append(f"- **模型**：{analysis['channel']['model']}（local-api）")
    stats = content.get("program_stats") or {}
    if stats:
        lines.append("\n## 二、程序统计（确定性计算）\n")
        for key, label in (
            ("char_count", "抽样总字数"), ("avg_sentence_len", "平均句长"),
            ("short_sentence_ratio", "短句比例"), ("long_sentence_ratio", "长句比例"),
            ("avg_paragraph_len", "平均段长"), ("dialogue_ratio", "对白占比"),
            ("narration_ratio", "叙述占比"),
        ):
            if key in stats:
                lines.append(f"- **{label}**：{stats[key]}")
    lines.append("\n## 三、维度拆解\n")
    labels = {
        "overall": "整体语感", "sentence": "句法", "paragraph": "段落", "dialogue": "对白",
        "psychology": "心理描写", "environment": "环境", "narration": "叙述与信息释放",
        "rhythm": "节奏", "perspective": "视角", "preference": "语言偏好与章节衔接",
    }
    for key, label in labels.items():
        lines.append(f"- **{label}**：{features.get(key) or '抽样材料不足'}")
    lines.append("\n## 四、特征条目（含适用范围与证据）\n")
    for feature in content.get("features") or []:
        if not isinstance(feature, dict):
            continue
        lines.append(
            f"- `{feature.get('dimension')}`（{feature.get('scope')}，{feature.get('confidence')}）："
            f"{feature.get('finding')}"
        )
        for ev in (feature.get("evidence") or [])[:1]:
            if isinstance(ev, dict) and ev.get("excerpt"):
                lines.append(f"  - 证据：{str(ev['excerpt'])[:80]}…")
    if content.get("conflicts") or content.get("uncertainties"):
        lines.append("\n## 五、冲突与不确定项\n")
        for item in (content.get("conflicts") or [])[:8]:
            lines.append(f"- 冲突：{item}")
        for item in (content.get("uncertainties") or [])[:8]:
            lines.append(f"- 不确定：{item}")
    lines.append("\n## 六、可信度与限制\n")
    lines.append("- 文风结论来自前密后疏抽样与启发式收敛判定，不代表逐章全文统计；")
    lines.append("- 每条特征标注适用范围（stable_general / early_stage / opening_specific 等），迁移时请按范围使用；")
    lines.append("- 未通过原文回查的观察已丢弃，丢弃数："
                 f"{content.get('dropped_unverified_observations', 0)}。")
    return "\n".join(lines) + "\n"


def _build_style_assets(analysis: dict[str, Any], content: dict[str, Any]) -> list[dict[str, Any]]:
    features = analysis.get("features") or {}
    stats = content.get("program_stats") or {}
    analysis_id = analysis["analysisId"]
    concrete: list[str] = []
    if stats:
        concrete.append(
            f"句长均值约 {stats.get('avg_sentence_len', '—')} 字，短句（≤12字）占 "
            f"{round(float(stats.get('short_sentence_ratio') or 0) * 100)}%，长句（≥30字）占 "
            f"{round(float(stats.get('long_sentence_ratio') or 0) * 100)}%"
        )
        concrete.append(
            f"段长均值约 {stats.get('avg_paragraph_len', '—')} 字，对白字符占比约 "
            f"{round(float(stats.get('dialogue_ratio') or 0) * 100)}%"
        )
    prompt_text = "；".join(concrete)
    if features.get("sentence"):
        prompt_text += f"；句式：{features['sentence']}"
    if features.get("rhythm"):
        prompt_text += f"；节奏：{features['rhythm']}"
    if features.get("overall"):
        prompt_text += f"；整体语感：{features['overall']}"
    prompt_text = (prompt_text or "按抽样文风特征迁移段落节奏与信息组织方式。")
    prompt_text += " 避免照搬原句，只迁移语感与结构规则。"
    trust = analysis.get("trust") or {}
    usage = str(trust.get("promptUsage") or "reference_only")
    confidence = str(trust.get("confidence") or "low")
    if usage != "formal":
        prompt_text = "【仅参考·低可信抽样文风：不得作为正式文风提示词】" + prompt_text
    scope = analysis.get("scope") or {}
    return [{
        "name": f"{analysis['source']['title'] or '本书'}·抽样文风规则",
        "category": "抽样文风",
        "analysisId": analysis_id,
        "features": {"overall": features.get("overall", "")},
        "prompt": prompt_text[:1200],
        "forbidden": list(features.get("forbidden") or []),
        "confidence": confidence,
        "usage": usage,
        "sourceScope": {
            "kind": scope.get("kind"), "chapters": list(scope.get("chapters") or []),
            "wordCount": scope.get("wordCount"), "sampleCount": scope.get("sampleCount"),
        },
        "evidenceTrace": [
            {"excerpt": e.get("excerpt"), "location": e.get("location"), "confidence": e.get("confidence")}
            for e in (analysis.get("evidence") or [])[:6]
        ],
        "note": (
            f"适用范围：{analysis['scope']['note']}；仅迁移语言规则，不复用原文情节、人名与专有设定。"
            + ("；" + "；".join(trust.get("reasons") or []) if trust.get("reasons") else "")
        ),
    }]


def build_ytx_methods(store: AdaptiveStore, *, book_id: int, snapshot: dict[str, Any],
                      analysis: dict[str, Any], global_outline: dict[str, Any] | None,
                      chapter_outlines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """生成 12 维 method-assets.json（基于当前已发布快照的粗纲、细纲与文风抽样归纳）。"""

    source_hash = str(snapshot.get("source_hash") or "")
    analysis_id = analysis["analysisId"]
    outline_content = (global_outline or {}).get("content") or {}
    stages = outline_content.get("stages") or []
    mainline = str(outline_content.get("mainline") or outline_content.get("main_plot") or "")
    premise = str(outline_content.get("premise") or "")
    main_chars = outline_content.get("main_characters") or []
    world_rules = outline_content.get("world_rules") or []
    stage_text = "；".join(
        f"{s.get('name', '')}（第{s.get('chapter_range', ['?', '?'])[0]}—{s.get('chapter_range', ['?', '?'])[-1]}章）："
        f"{str(s.get('summary') or '')[:60]}"
        for s in stages[:4] if isinstance(s, dict)
    )
    char_text = "；".join(
        f"{c.get('name', '')}（{c.get('role', '')}）：{str(c.get('identity') or c.get('arc') or '')[:50]}"
        for c in main_chars[:5] if isinstance(c, dict)
    )
    rule_text = "；".join(str(r.get("rule") or "")[:50] for r in world_rules[:4] if isinstance(r, dict))
    style_evidence = (analysis.get("evidence") or [])[:2]
    outline_range_text = "、".join(
        f"第{o.get('chapter_number')}章" for o in chapter_outlines[:6] if isinstance(o, dict)
    ) or "尚无逐章细纲"

    topic_text = {
        "故事结构": mainline or premise or "当前已发布内容的宏观主线尚待粗纲生成",
        "开篇钩子": f"开篇与早期阶段线索：{stage_text[:120]}" if stage_text else "尚无阶段汇总",
        "人物动机": char_text or "主要人物资料待生成",
        "人物成长弧线": "；".join(
            f"{c.get('name', '')}：{str(c.get('arc') or '')[:50]}"
            for c in main_chars[:4] if isinstance(c, dict) and c.get("arc")
        ) or "人物状态变化需结合细纲观察",
        "人物关系": char_text or "人物关系资料待生成",
        "冲突递进": f"长期冲突：{'；'.join(str(x)[:40] for x in (outline_content.get('long_term_conflicts') or [])[:4])}"
        if outline_content.get("long_term_conflicts") else "长期冲突待粗纲归纳",
        "爽点设计": f"阶段回报观察：{stage_text[:120]}" if stage_text else "需更多略读材料",
        "情绪循环": f"阶段末状态：{stages[-1].get('state_change', '')[:80]}" if stages and isinstance(stages[-1], dict) else "需更多略读材料",
        "悬念与伏笔": f"未解决项：{'；'.join(str(x)[:40] for x in (outline_content.get('unresolved') or [])[:4])}"
        if outline_content.get("unresolved") else "未解决项待粗纲归纳",
        "场景推进": f"已有逐章细纲：{outline_range_text}",
        "章节留存": f"章末钩子观察需逐章细纲支持（当前：{outline_range_text}）",
        "世界观构建": rule_text or "已确认世界规则待粗纲归纳",
    }
    assets: list[dict[str, Any]] = []
    for dimension in lf_prompts.METHOD_DIMENSIONS:
        observation = topic_text.get(dimension) or "当前材料不足"
        assets.append({
            "schemaVersion": _SCHEMA_VERSION,
            "assetId": stable_uuid4(f"method:{book_id}:{source_hash}:{dimension}"),
            "analysisId": analysis_id,
            "dimension": dimension,
            "title": f"{dimension}：基于当前已发布快照的抽样归纳",
            "observation": observation[:400],
            "mechanism": "由粗纲阶段汇总、人物资料与文风抽样特征归纳；未做全书逐章精读。",
            "transferable": "换书时先核对阶段划分与人物功能，再迁移结构节奏；不要照搬具体情节。",
            "applicability": "当前已发布快照范围内可见的结构特征；未发布/未略读部分不适用。",
            "limitations": "基于自适应抽样与略读材料，不代表全书逐章统计；未确认内容需回查原文。",
            "evidence": [
                {"excerpt": str(e.get("excerpt") or "")[:200], "location": str(e.get("location") or ""),
                 "why": str(e.get("why") or "抽样章内证据")}
                for e in style_evidence if e.get("excerpt")
            ],
            "guidance": "先按范围标注使用（已略读/已细纲章节），跨范围使用前先补读对应章节原文。",
            "version": _METHOD_VERSION,
        })
    return assets


def render_method_md(assets: list[dict[str, Any]], title: str) -> str:
    lines = [f"# 《{title}》创作方法拆解报告（自适应抽样）\n"]
    lines.append("> 说明：以下 12 维方法基于当前已发布快照的粗纲、细纲与文风抽样归纳，非全书逐章精读。\n")
    for asset in assets:
        lines.append(f"## {asset['dimension']}\n")
        lines.append(f"- **方法**：{asset['title']}")
        lines.append(f"- **原文观察**：{asset['observation']}")
        lines.append(f"- **运作机制**：{asset['mechanism']}")
        lines.append(f"- **可迁移写法**：{asset['transferable']}")
        lines.append(f"- **适用条件**：{asset['applicability']}")
        lines.append(f"- **使用限制**：{asset['limitations']}")
        if asset.get("evidence"):
            for ev in asset["evidence"]:
                lines.append(f"- **证据**：{ev.get('excerpt', '')}（{ev.get('location', '')}）")
        lines.append(f"- **操作步骤**：{asset['guidance']}\n")
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------ docs (YXH)
def _global_outline_md(outline: dict[str, Any] | None, title: str, snapshot: dict[str, Any]) -> str:
    if not outline:
        return f"# 《{title}》全书粗纲\n\n当前尚未生成粗纲。请先执行剧情略读并生成全书粗纲。\n"
    c = outline.get("content") or {}
    lines = [f"# 《{title}》全书粗纲（当前已发布快照）\n"]
    lines.append(f"- **范围**：当前已发布 {snapshot.get('total_chapters') or 0} 章（快照 hash `{str(snapshot.get('source_hash') or '')[:16]}`）")
    lines.append(f"- **题材**：{c.get('genre') or '未标注'}")
    lines.append(f"- **主线**：{c.get('mainline') or ''}")
    lines.append(f"- **前提**：{c.get('premise') or ''}")
    lines.append(f"- **主线脉络**：{c.get('main_plot') or ''}")
    total_chapters = snapshot.get("total_chapters") or 0
    serialization = c.get("serialization_status") or f"当前已发布 {total_chapters} 章"
    lines.append(f"- **连载状态**：{serialization}")
    lines.append(f"- **覆盖说明**：{c.get('coverage_note') or '基于略读材料，非全文精读'}\n")
    if c.get("stages"):
        lines.append("## 阶段划分\n")
        for stage in c["stages"]:
            rng = stage.get("chapter_range") or ["?", "?"]
            lines.append(f"### {stage.get('name', '阶段')}（第{rng[0]}—{rng[-1]}章）\n")
            lines.append(str(stage.get("summary") or ""))
            if stage.get("key_events"):
                lines.append("- 关键事件：" + "；".join(str(x) for x in stage["key_events"][:5]))
            if stage.get("state_change"):
                lines.append(f"- 阶段末状态：{stage['state_change']}")
            lines.append("")
    if c.get("main_characters"):
        lines.append("## 主要人物\n")
        for ch in c["main_characters"]:
            lines.append(f"- **{ch.get('name', '')}**（{ch.get('role', '')}）：{ch.get('identity', '')}；关系：{ch.get('relationship', '')}；变化：{ch.get('arc', '')}")
        lines.append("")
    if c.get("world_rules"):
        lines.append("## 世界规则\n")
        for rule in c["world_rules"]:
            lines.append(f"- {rule.get('rule', '')}（限制/代价：{rule.get('limit', '')}；已确认：{'是' if rule.get('confirmed') else '否'}）")
        lines.append("")
    if c.get("long_term_conflicts"):
        lines.append("## 长期冲突\n")
        lines.extend(f"- {x}" for x in c["long_term_conflicts"][:8])
        lines.append("")
    if c.get("unresolved"):
        lines.append("## 尚未解决\n")
        lines.extend(f"- {x}" for x in c["unresolved"][:8])
        lines.append("")
    if c.get("confirmed_facts") or c.get("unconfirmed"):
        lines.append("## 确认与未确认\n")
        for x in c.get("confirmed_facts") or []:
            lines.append(f"- ✅ {x}")
        for x in c.get("unconfirmed") or []:
            lines.append(f"- ❓ {x}")
    return "\n".join(lines) + "\n"


def _characters_md(characters: list[dict[str, Any]], title: str) -> str:
    lines = [f"# 《{title}》人物卡（拆书版 · 主要人物）\n"]
    lines.append("> 基于事件卡增量更新，未覆盖章节的人物信息可能不完整。\n")
    if not characters:
        lines.append("（尚未生成人物资料）\n")
        return "\n".join(lines)
    for asset in characters:
        c = asset.get("content") or {}
        lines.append(f"## {c.get('name') or asset.get('asset_key')}\n")
        if c.get("aliases"):
            lines.append(f"- **别名**：{'、'.join(str(a) for a in c['aliases'])}")
        lines.append(f"- **身份**：{c.get('identity') or '未确认'}")
        lines.append(f"- **性格**：{c.get('personality') or '未确认'}")
        lines.append(f"- **动机**：{c.get('motivation') or '未确认'}")
        lines.append(f"- **叙事功能**：{c.get('narrative_function') or '未确认'}")
        lines.append(f"- **当前状态**：{c.get('confirmed_state') or '未确认'}")
        if c.get("relationship_graph"):
            lines.append("- **关系**：")
            for rel in c["relationship_graph"][:8]:
                lines.append(f"  - {rel.get('target', '')}：{rel.get('relation', '')}（{rel.get('evidence', '')}）")
        if c.get("state_history"):
            lines.append("- **状态变化**：")
            for h in c["state_history"][:8]:
                lines.append(f"  - {h.get('chapter_range', '')}：{h.get('change', '')}")
        if c.get("uncertainty"):
            lines.append(f"- **不确定**：{'；'.join(str(x) for x in c['uncertainty'][:4])}")
        lines.append(f"- **状态/置信**：{asset.get('status')} / {asset.get('confidence')}")
        lines.append("")
    return "\n".join(lines) + "\n"


def _chapter_outline_md(entry: dict[str, Any], title: str) -> str:
    number = int(entry.get("chapter_number") or 0)
    lines = [f"# 第{number}章 简明细纲《{entry.get('chapter_title') or ''}》\n"]
    lines.append(f"- **章节**：第{number}章（{entry.get('chapter_id')}）")
    lines.append(f"- **摘要**：{entry.get('summary') or ''}")
    if entry.get("key_events"):
        lines.append("- **关键事件**：")
        lines.extend(f"  - {x}" for x in entry["key_events"])
    if entry.get("character_changes"):
        lines.append("- **人物变化**：")
        lines.extend(f"  - {x}" for x in entry["character_changes"])
    if entry.get("important_setup"):
        lines.append("- **伏笔/设定**：")
        lines.extend(f"  - {x}" for x in entry["important_setup"])
    if entry.get("next_chapter_hook"):
        lines.append(f"- **章末钩子**：{entry['next_chapter_hook']}")
    lines.append(f"- **置信度**：{entry.get('confidence') or 'medium'}")
    refs = entry.get("evidence_refs") or []
    if refs:
        lines.append("- **证据位置**：")
        for ref in refs[:3]:
            if isinstance(ref, dict):
                lines.append(f"  - 第{entry.get('chapter_number')}章 第{ref.get('start_line')}行：{str(ref.get('excerpt') or '')[:60]}")
    lines.append("\n> 本细纲为原著剧情记录（范围式简明版），非逐场景拆解。")
    return "\n".join(lines) + "\n"


def _readme_text(book: dict[str, Any], snapshot: dict[str, Any], analysis: dict[str, Any],
                 coverage: dict[str, Any], ranges: list[dict[str, Any]]) -> str:
    range_labels = [f"第{r.get('chapter_start')}—{r.get('chapter_end')}章" for r in ranges]
    ranges_text = "、".join(range_labels) or "无"
    return (
        f"《{book.get('title') or ''}》自适应拆书包说明\n"
        "========================================\n\n"
        f"源文件 SHA-256：{snapshot.get('source_hash')}\n"
        f"当前已发布快照：{snapshot.get('total_chapters')} 章 / {snapshot.get('total_chars')} 字 / "
        f"{snapshot.get('total_lines')} 行（行号为源文件物理行，基准 1）\n"
        f"阅读模式：{analysis.get('adaptiveMeta', {}).get('scopeKind', 'sampled')} 抽样拆书（默认快速抽样，不要求全书精读）\n"
        f"文风抽样：{coverage.get('style_sample_count', 0)} 章（scope.kind = {analysis['scope']['kind']}）\n"
        f"剧情略读覆盖：{round(float(coverage.get('plot_skim_coverage') or 0) * 100, 1)}%\n"
        f"已生成细纲范围：{ranges_text}\n\n"
        "文件清单（YTX 契约）：\n"
        f"1. {STYLE_FILE} —— 结构化文风分析（schemaVersion=1，UUID v4，scope 如实标注抽样章节）\n"
        f"2. {STYLE_MD} —— 中文文风分析报告\n"
        f"3. {STYLE_ASSETS} —— 可供写作模型调用的文风资产\n"
        f"4. {METHOD_ASSETS} —— 12 个创作方法维度，每维度 1 条（基于当前快照粗纲/细纲/抽样归纳）\n"
        f"5. {METHOD_REPORT} —— 方法拆解报告\n"
        f"6. {PROGRESS} / {MANIFEST} —— 进度与清单（附属文件）\n\n"
        "本包附加内容：\n"
        "- adaptive/ —— 粗纲、人物资料、范围细纲、事件卡、覆盖度元数据（机器可读，带稳定 asset_id 与 revision）\n"
        "- yxh-pack.zip —— 接书包（设定/文风.md、设定/人物卡-拆书版.md、大纲/大纲.md、大纲/细纲_第NNN章.md 等）\n"
        "- 拆书资料/ —— 与 yxh-pack 同源的资料副本\n\n"
        "重要说明：\n"
        "- 抽样文风结论不代表逐章全文统计；scope.kind 未写 full-book 表示并非全书精读；\n"
        "- 粗纲仅基于当前已发布快照，不猜测未发布剧情、不要求结局；\n"
        "- 未扫描章节不会被标记为“不存在/无内容”；\n"
        "- 所有资产 ID 稳定（同一源文件与资产类型/键跨导出保持不变），修正通过版本追加，不覆盖历史。\n"
    )


# ------------------------------------------------------------------ collect + write
def _select_legacy_method_assets(assets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """若已从旧 longform 复用完整的 12 维方法资产，则导出直接沿用（稳定 assetId）。"""

    groups: dict[int, dict[str, dict[str, Any]]] = {}
    for asset in assets:
        if asset.get("asset_type") != "method_asset":
            continue
        if str(asset.get("status") or "") in _INACTIVE_STATUSES:
            continue
        content = asset.get("content") or {}
        if not isinstance(content, dict) or content.get("source") != "legacy_longform":
            continue
        dimension = str(content.get("dimension") or "")
        if dimension not in lf_prompts.METHOD_DIMENSIONS:
            continue
        run_id = int(content.get("legacy_run_id") or 0)
        groups.setdefault(run_id, {})[dimension] = {
            "schemaVersion": 1,
            "assetId": str(content.get("assetId") or ""),
            "analysisId": str(content.get("analysisId") or ""),
            "dimension": dimension,
            "title": str(content.get("title") or ""),
            "observation": str(content.get("observation") or ""),
            "mechanism": str(content.get("mechanism") or ""),
            "transferable": str(content.get("transferable") or ""),
            "applicability": str(content.get("applicability") or ""),
            "limitations": str(content.get("limitations") or ""),
            "evidence": content.get("evidence") or [],
            "guidance": str(content.get("guidance") or ""),
            "version": str(content.get("version") or _METHOD_VERSION),
        }
    for run_id in sorted(groups, reverse=True):
        group = groups[run_id]
        if all(dimension in group for dimension in lf_prompts.METHOD_DIMENSIONS):
            return [group[dimension] for dimension in lf_prompts.METHOD_DIMENSIONS]
    return []


def _select_stored_method_assets(assets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """优先使用非 legacy 的完整 12 维方法资产；否则沿用完整 legacy 12 维；否则返回空由调用方现算。

    避免 legacy 专用键把新的自适应方法资产排除在有效结论之外。
    """

    non_legacy: dict[str, dict[str, Any]] = {}
    for asset in assets:
        if asset.get("asset_type") != "method_asset":
            continue
        if str(asset.get("status") or "") in _INACTIVE_STATUSES:
            continue
        content = asset.get("content") or {}
        if not isinstance(content, dict) or content.get("source") == "legacy_longform":
            continue
        dimension = str(content.get("dimension") or "")
        if dimension not in lf_prompts.METHOD_DIMENSIONS:
            continue
        non_legacy[dimension] = {
            "schemaVersion": 1,
            "assetId": str(content.get("assetId") or stable_uuid4(f"method:{asset.get('asset_id')}")),
            "analysisId": str(content.get("analysisId") or ""),
            "dimension": dimension,
            "title": str(content.get("title") or ""),
            "observation": str(content.get("observation") or ""),
            "mechanism": str(content.get("mechanism") or ""),
            "transferable": str(content.get("transferable") or ""),
            "applicability": str(content.get("applicability") or ""),
            "limitations": str(content.get("limitations") or ""),
            "evidence": content.get("evidence") or [],
            "guidance": str(content.get("guidance") or ""),
            "version": str(content.get("version") or _METHOD_VERSION),
        }
    if all(dimension in non_legacy for dimension in lf_prompts.METHOD_DIMENSIONS):
        return [non_legacy[dimension] for dimension in lf_prompts.METHOD_DIMENSIONS]
    return _select_legacy_method_assets(assets)


def _collect_bundle(store: AdaptiveStore, *, book_id: int, snapshot_id: int | None = None) -> dict[str, Any]:
    snapshot = store.get_snapshot(snapshot_id) if snapshot_id else store.latest_snapshot(book_id)
    if snapshot is None:
        raise ValueError("source snapshot not found; run preprocessing first")
    sid = int(snapshot["id"])
    book = _book_info(store, book_id)
    all_assets = store.list_assets(book_id, limit=5000)
    # 只取当前源快照的有效资产：原文版本变化后旧快照资产不参与导出
    assets = [
        a for a in all_assets
        if str(a.get("status") or "") not in _INACTIVE_STATUSES and _matches_snapshot(a, sid)
    ]
    style_profile = _latest_asset(assets, "style_profile", sid)
    global_outline = _latest_asset(assets, "global_outline", sid)
    characters = _dedupe_by(
        _effective_assets(assets, "character_profile", sid),
        lambda a: str((a.get("content") or {}).get("name") or a.get("asset_key") or "") or None,
    )
    def _outline_key(asset: dict[str, Any]) -> Any:
        c = asset.get("content") or {}
        cid = str(c.get("chapter_id") or "").strip()
        if cid:
            return cid
        num = int(c.get("chapter_number") or 0)
        return num or None

    chapter_outlines = _dedupe_by(
        _effective_assets(assets, "chapter_outline", sid),
        _outline_key,
    )
    chapter_outlines = sorted(
        chapter_outlines,
        key=lambda a: (int(((a.get("content") or {}).get("chapter_number") or 0)),
                       str(((a.get("content") or {}).get("chapter_id") or ""))),
    )
    # 成人场景专项资产（独立资产体系，随普通文学资产一起导出；没有则不生成空文件）
    adult_scenes = sorted(
        _effective_assets(assets, "adult_scene_index", sid),
        key=lambda a: (int(((a.get("content") or {}).get("chapter_number") or 0)),
                       int((((a.get("content") or {}).get("source_location") or {}).get("start_line") or 0))),
    )
    adult_categories = _dedupe_by(
        _effective_assets(assets, "adult_scene_category", sid),
        lambda a: str((a.get("content") or {}).get("category") or a.get("asset_key") or "") or None,
    )
    adult_patterns = _dedupe_by(
        _effective_assets(assets, "adult_scene_pattern", sid),
        lambda a: str((a.get("content") or {}).get("pattern_id") or a.get("asset_key") or "") or None,
    )
    adult_style = _latest_asset(assets, "adult_scene_style_profile", sid)
    adult_distribution = _latest_asset(assets, "adult_scene_distribution", sid)
    adult_scene = {
        "enabled": True,
        "scenes": adult_scenes,
        "categories": adult_categories,
        "patterns": adult_patterns,
        "style_profile": adult_style,
        "distribution": adult_distribution,
    }
    # 文戏 / 性爱戏细读资产
    def _chapter_sorted(asset_type: str) -> list[dict[str, Any]]:
        return sorted(
            _effective_assets(assets, asset_type, sid),
            key=lambda a: int(((a.get("content") or {}).get("chapter_number") or 0)),
        )
    craft_scene = {
        "enabled": True,
        "wenxi": {
            "profile": _latest_asset(assets, "wenxi_profile", sid),
            "chapters": _chapter_sorted("wenxi_chapter"),
        },
        "xingxi": {
            "profile": _latest_asset(assets, "xingxi_profile", sid),
            "chapters": _chapter_sorted("xingxi_chapter"),
        },
    }
    # 事件只取当前快照：旧快照的事件卡混进来会出现「68 张卡却对不上本快照章节」
    events = [
        e for e in store.list_events(book_id, limit=5000)
        if e.get("snapshot_id") is None or int(e.get("snapshot_id")) == int(sid)
    ]
    consistency = _latest_asset(assets, "consistency_report", sid)
    coverage = coverage_snapshot(store, book_id, sid)
    ranges = outline_range_mod.outline_ranges(store, book_id, snapshot_id=sid)
    analysis, style_md, style_assets = build_ytx_style(
        store, book_id=book_id, snapshot=snapshot, style_profile=style_profile, book=book,
        model_id=str(store.get_config_value("global", "model_id") or "") or "adaptive-llm",
        coverage=coverage,
    )
    stored_methods = _select_stored_method_assets(assets)
    if stored_methods:
        method_assets = stored_methods
    else:
        method_assets = build_ytx_methods(
            store, book_id=book_id, snapshot=snapshot, analysis=analysis,
            global_outline=global_outline, chapter_outlines=[a.get("content") or {} for a in chapter_outlines],
        )
    method_md = render_method_md(method_assets, str(book.get("title") or ""))
    progress = {
        "schemaVersion": _SCHEMA_VERSION,
        "bookId": book_id,
        "snapshotId": sid,
        "sourceHash": snapshot.get("source_hash"),
        "generatedAt": _now_iso(),
        "mode": "adaptive",
        "coverage": coverage,
        "stableAssetIds": {
            "styleProfile": (style_profile or {}).get("asset_id"),
            "globalOutline": (global_outline or {}).get("asset_id"),
            "characters": {str((a.get("content") or {}).get("name") or a.get("asset_key")): a["asset_id"]
                           for a in characters},
            "chapterOutlines": {str((a.get("content") or {}).get("chapter_number")): a["asset_id"]
                                for a in chapter_outlines},
        },
    }
    return {
        "snapshot": snapshot, "book": book, "assets": assets, "style_profile": style_profile,
        "global_outline": global_outline, "characters": characters,
        "chapter_outlines": chapter_outlines, "events": events, "consistency": consistency,
        "coverage": coverage, "ranges": ranges, "analysis": analysis, "style_md": style_md,
        "style_assets": style_assets, "method_assets": method_assets, "method_md": method_md,
        "progress": progress, "adult_scene": adult_scene, "craft_scene": craft_scene,
    }


def _adult_json(asset: dict[str, Any] | None) -> dict[str, Any]:
    if not asset:
        return {}
    return {"assetId": asset.get("asset_id"), "revision": asset.get("revision"),
            "status": asset.get("status"), "confidence": asset.get("confidence"),
            "scope": _parse(asset.get("scope"), {}),
            "evidenceRefs": _parse(asset.get("evidence_refs"), []),
            "content": _parse(asset.get("content"), {})}


def _adult_md(adult: dict[str, Any]) -> str:
    scenes = [_adult_json(a)["content"] for a in (adult.get("scenes") or [])] if adult else []
    if not scenes and not adult.get("style_profile"):
        return ""
    lines = ["# 成人场景专项写作资料（拆书版）", ""]
    style = _adult_json(adult.get("style_profile")).get("content") or {}
    if style:
        lines += ["## 写作特征档案", "", str(style.get("overview") or ""), ""]
        for dim in style.get("dimensions") or []:
            if isinstance(dim, dict) and dim.get("finding"):
                lines.append(f"- **{dim.get('dimension')}**：{dim.get('finding')}")
        if style.get("reusable_techniques"):
            lines += ["", "### 可复用荤戏写作技巧", ""] + [f"- {x}" for x in style["reusable_techniques"]]
        lines.append("")
    cats = adult.get("categories") or []
    if cats:
        lines += ["## 场景分类", ""]
        for a in cats:
            c = _parse(a.get("content"), {})
            lines.append(f"- **{c.get('category')}**（{c.get('scene_count', 0)} 个场景）：{c.get('description', '')}")
        lines.append("")
    pats = adult.get("patterns") or []
    if pats:
        lines += ["## 重复模式 / 套路", ""]
        for a in pats:
            c = _parse(a.get("content"), {})
            beats = " → ".join(str(x) for x in (c.get("beat_structure") or [])[:8])
            lines.append(f"- **{c.get('name')}**：{c.get('description', '')} {('（节拍：' + beats + '）') if beats else ''}")
        lines.append("")
    lines += ["## 场景索引", "", "| 章节 | 场景 | 分类 | 露骨等级 | 叙事功能 | 证据 |", "| --- | --- | --- | --- | --- | --- |"]
    for s in scenes:
        loc = s.get("source_location") or {}
        func = str(s.get("narrative_function") or "").replace("|", "/")[:60]
        lines.append(f"| {s.get('chapter_number')} | {str(s.get('title') or '').replace('|', '/')} | "
                     f"{s.get('scene_category')} | {s.get('classification')} | {func} | 行 {loc.get('start_line')}-{loc.get('end_line')} |")
    return "\n".join(lines) + "\n"


def _adult_files(bundle: dict[str, Any]) -> dict[str, str]:
    adult = bundle.get("adult_scene") or {}
    if not adult or not (adult.get("scenes") or adult.get("style_profile")):
        return {}
    scenes = [_adult_json(a) for a in adult.get("scenes") or []]
    files = {
        "成人场景/场景索引.json": _json(scenes),
        "成人场景/分类汇总.json": _json([_adult_json(a) for a in adult.get("categories") or []]),
        "成人场景/模式库.json": _json([_adult_json(a) for a in adult.get("patterns") or []]),
        "成人场景/写作特征档案.json": _json(_adult_json(adult.get("style_profile"))),
        "成人场景/分布统计.json": _json(_adult_json(adult.get("distribution"))),
        "拆书资料/性爱戏场景写作指南.md": _adult_md(adult),
    }
    return files


def _craft_md(craft: dict[str, Any]) -> str:
    lines = ["# 文戏 / 性爱戏细读（拆书版）", ""]
    for kind, label in (("wenxi", "文戏"), ("xingxi", "性爱戏")):
        part = craft.get(kind) or {}
        profile = _adult_json(part.get("profile")).get("content") or {}
        chapters = [_adult_json(a) for a in part.get("chapters") or []]
        if not profile and not chapters:
            continue
        lines += [f"## {label}", "", str(profile.get("overview") or "尚未生成")[:600], ""]
        dims = profile.get("dimensions") or []
        if dims:
            lines += [f"### {label}维度", ""]
            for d in dims:
                if not isinstance(d, dict):
                    continue
                examples = "；".join(str(x) for x in (d.get("examples") or [])[:2])
                lines.append(f"- **{d.get('dimension')}**：{d.get('finding', '')}"
                             + (f"（例：{examples}）" if examples else ""))
            lines.append("")
        techs = profile.get("reusable_techniques") or []
        if techs:
            lines += [f"### {label}可复用技巧", ""] + [f"- {t}" for t in techs[:12]] + [""]
        if chapters:
            lines += [f"### {label}逐章细读", ""]
            for c in chapters:
                content = c.get("content") or {}
                lines.append(f"#### 第{content.get('chapter_number')}章 {content.get('chapter_title') or ''}")
                lines.append(str(content.get("summary") or ""))
                for obs in (content.get("observations") or [])[:8]:
                    ex = str(obs.get("example") or "")
                    lines.append(f"- [{obs.get('dimension')}] {obs.get('finding')}"
                                 + (f" —— 例：{ex}" if ex else ""))
                lines.append("")
    return "\n".join(lines).strip() + "\n" if len(lines) > 2 else ""


def _craft_files(bundle: dict[str, Any]) -> dict[str, str]:
    craft = bundle.get("craft_scene") or {}
    wenxi = craft.get("wenxi") or {}
    xingxi = craft.get("xingxi") or {}
    if not (wenxi.get("profile") or wenxi.get("chapters") or xingxi.get("profile") or xingxi.get("chapters")):
        return {}
    payload = {
        "wenxi": {
            "profile": _adult_json(wenxi.get("profile")),
            "chapters": [_adult_json(a) for a in wenxi.get("chapters") or []],
        },
        "xingxi": {
            "profile": _adult_json(xingxi.get("profile")),
            "chapters": [_adult_json(a) for a in xingxi.get("chapters") or []],
        },
    }
    return {
        "拆书资料/文戏与性爱戏写法分析.json": _json(payload),
        "拆书资料/文戏与性爱戏写法分析.md": _craft_md(craft),
    }


def _build_yxh_zip(bundle: dict[str, Any]) -> bytes:
    import io

    book = bundle["book"]
    safe = _safe_name(str(book.get("title") or ""), f"book-{book['id']}")
    snapshot = bundle["snapshot"]
    analysis = bundle["analysis"]
    coverage = bundle["coverage"]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        def put(arc: str, text_value: str) -> None:
            archive.writestr(f"{safe}/{arc}", text_value.encode("utf-8"))

        put("README-接书说明.md", _readme_text(book, snapshot, analysis, coverage, bundle["ranges"]))
        put("设定/文风.md", bundle["style_md"])
        put("设定/人物卡-拆书版.md", _characters_md(bundle["characters"], str(book.get("title") or "")))
        put("大纲/大纲.md", _global_outline_md(bundle["global_outline"], str(book.get("title") or ""), snapshot))
        _num_counts_y: dict[int, int] = {}
        for _a in bundle["chapter_outlines"]:
            _n = int((_a.get("content") or {}).get("chapter_number") or 0)
            if _n:
                _num_counts_y[_n] = _num_counts_y.get(_n, 0) + 1
        for asset in bundle["chapter_outlines"]:
            content = asset.get("content") or {}
            number = int(content.get("chapter_number") or 0)
            if number:
                cid = str(content.get("chapter_id") or "")
                suffix = ("_" + cid) if (_num_counts_y.get(number, 0) > 1 and cid) else ""
                put(f"大纲/细纲_第{number:03d}章{suffix}.md", _chapter_outline_md(content, str(book.get("title") or "")))
        put("拆书资料/文风分析报告.md", bundle["style_md"])
        put("拆书资料/文风分析.json", _json(analysis))
        put("拆书资料/文风资产.json", _json(bundle["style_assets"]))
        put("拆书资料/方法资产.json", _json(bundle["method_assets"]))
        put("拆书资料/方法报告.md", bundle["method_md"])
        put("拆书资料/人物资料.json", _json([{"assetId": a["asset_id"], "revision": a["revision"],
                                              "status": a["status"], "content": a.get("content") or {}}
                                             for a in bundle["characters"]]))
        put("拆书资料/事件卡.json", _json(bundle["events"]))
        adult = bundle.get("adult_scene") or {}
        if adult and (adult.get("scenes") or adult.get("style_profile")):
            put("拆书资料/性爱戏场景写作指南.md", _adult_md(adult))
            put("拆书资料/成人场景资产.json", _json({
                "scenes": [_adult_json(a) for a in adult.get("scenes") or []],
                "categories": [_adult_json(a) for a in adult.get("categories") or []],
                "patterns": [_adult_json(a) for a in adult.get("patterns") or []],
                "styleProfile": _adult_json(adult.get("style_profile")),
                "distribution": _adult_json(adult.get("distribution")),
            }))
        craft = bundle.get("craft_scene") or {}
        craft_files = _craft_files(bundle)
        if craft_files:
            put("拆书资料/文戏与性爱戏写法分析.md", craft_files["拆书资料/文戏与性爱戏写法分析.md"])
            put("拆书资料/文戏与性爱戏写法分析.json",
                craft_files["拆书资料/文戏与性爱戏写法分析.json"])
        put("复写包/复写包.md", _global_outline_md(bundle["global_outline"], str(book.get("title") or ""), snapshot))
        put("复写包/复写包.json", _json({
            "schemaVersion": _SCHEMA_VERSION, "analysisId": analysis["analysisId"],
            "scope": analysis["scope"], "style": analysis["features"],
            "outline": (bundle["global_outline"] or {}).get("content") or {},
            "characters": [a.get("content") or {} for a in bundle["characters"]],
            "chapterOutlines": [a.get("content") or {} for a in bundle["chapter_outlines"]],
        }))
    return buf.getvalue()


def _write_package(out_dir: Path, files: dict[str, str | bytes], manifest_extra: dict[str, Any]) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    entries: list[dict[str, Any]] = []
    for name, content in files.items():
        target = out_dir / name
        target.parent.mkdir(parents=True, exist_ok=True)
        data = content.encode("utf-8") if isinstance(content, str) else content
        target.write_bytes(data)
        entries.append({"path": name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})
    manifest = {
        "schemaVersion": _SCHEMA_VERSION,
        "generatedAt": _now_iso(),
        "files": entries,
        **manifest_extra,
    }
    manifest_bytes = _json(manifest).encode("utf-8")
    (out_dir / MANIFEST).write_bytes(manifest_bytes)
    entries.append({"path": MANIFEST, "bytes": len(manifest_bytes),
                    "sha256": hashlib.sha256(manifest_bytes).hexdigest()})
    zip_path = out_dir.parent / f"{out_dir.name}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for entry in entries:
            archive.write(out_dir / entry["path"], arcname=entry["path"])
    return {
        "dir": str(out_dir), "zip": str(zip_path), "files": entries,
        "zipBytes": zip_path.stat().st_size, "manifest": manifest,
    }


def _export_dir(settings: Any, book_id: int, mode: str, export_id: str) -> Path:
    base = Path(getattr(settings, "data_converted_dir", "data/converted")) / "adaptive" / f"book-{book_id}"
    return base / f"{mode}-{export_id[:8]}"


def _stable_id_map(assets: list[dict[str, Any]]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for asset in assets:
        out.setdefault(str(asset.get("asset_type") or "unknown"), []).append(str(asset["asset_id"]))
    return out


def _base_files(bundle: dict[str, Any]) -> dict[str, str | bytes]:
    book = bundle["book"]
    snapshot = bundle["snapshot"]
    analysis = bundle["analysis"]
    files: dict[str, str | bytes] = {
        STYLE_FILE: _json(analysis),
        STYLE_MD: bundle["style_md"],
        STYLE_ASSETS: _json(bundle["style_assets"]),
        METHOD_ASSETS: _json(bundle["method_assets"]),
        METHOD_REPORT: bundle["method_md"],
        README: _readme_text(book, snapshot, analysis, bundle["coverage"], bundle["ranges"]),
        PROGRESS: _json(bundle["progress"]),
        "coverage_metadata.json": _json(bundle["coverage"]),
        "adaptive/global-outline.json": _json(bundle["global_outline"] or {}),
        "adaptive/global-outline.md": _global_outline_md(
            bundle["global_outline"], str(book.get("title") or ""), snapshot),
        "adaptive/characters.json": _json([{
            "assetId": a["asset_id"], "revision": a["revision"], "status": a["status"],
            "confidence": a["confidence"], "scope": a.get("scope") or {},
            "evidenceRefs": a.get("evidence_refs") or [], "content": a.get("content") or {},
        } for a in bundle["characters"]]),
        "adaptive/characters.md": _characters_md(bundle["characters"], str(book.get("title") or "")),
        "adaptive/chapter-outlines.json": _json([{
            "assetId": a["asset_id"], "revision": a["revision"], "status": a["status"],
            "scope": a.get("scope") or {}, "content": a.get("content") or {},
        } for a in bundle["chapter_outlines"]]),
        "adaptive/events.json": _json(bundle["events"]),
        "adaptive/asset-index.json": _json([{
            "assetId": a["asset_id"], "revision": a["revision"], "assetType": a.get("asset_type"),
            "assetKey": a.get("asset_key"), "title": a.get("title"), "status": a.get("status"),
            "confidence": a.get("confidence"), "scope": a.get("scope") or {},
            "updatedAt": str(a.get("updated_at") or ""),
        } for a in bundle["assets"]]),
        "拆书资料/文风分析报告.md": bundle["style_md"],
        "拆书资料/文风分析.json": _json(analysis),
        "拆书资料/文风资产.json": _json(bundle["style_assets"]),
        "拆书资料/方法资产.json": _json(bundle["method_assets"]),
        "拆书资料/方法报告.md": bundle["method_md"],
        "设定/文风.md": bundle["style_md"],
        "设定/人物卡-拆书版.md": _characters_md(bundle["characters"], str(book.get("title") or "")),
        "大纲/大纲.md": _global_outline_md(bundle["global_outline"], str(book.get("title") or ""), snapshot),
        "yxh-pack.zip": _build_yxh_zip(bundle),
    }
    _num_counts: dict[int, int] = {}
    for asset in bundle["chapter_outlines"]:
        _n = int((asset.get("content") or {}).get("chapter_number") or 0)
        if _n:
            _num_counts[_n] = _num_counts.get(_n, 0) + 1
    for asset in bundle["chapter_outlines"]:
        content = asset.get("content") or {}
        number = int(content.get("chapter_number") or 0)
        if number:
            cid = str(content.get("chapter_id") or "")
            suffix = ("_" + cid) if (_num_counts.get(number, 0) > 1 and cid) else ""
            files[f"大纲/细纲_第{number:03d}章{suffix}.md"] = _chapter_outline_md(content, str(book.get("title") or ""))
    adult_files = _adult_files(bundle)
    if adult_files:
        adult = bundle.get("adult_scene") or {}
        files.update(adult_files)
        files["拆书资料/性爱戏场景写作指南.md"] = adult_files["拆书资料/性爱戏场景写作指南.md"]
        files["拆书资料/成人场景资产.json"] = _json({
            "scenes": [_adult_json(a) for a in adult.get("scenes") or []],
            "categories": [_adult_json(a) for a in adult.get("categories") or []],
            "patterns": [_adult_json(a) for a in adult.get("patterns") or []],
            "styleProfile": _adult_json(adult.get("style_profile")),
            "distribution": _adult_json(adult.get("distribution")),
        })
    craft_files = _craft_files(bundle)
    if craft_files:
        files.update(craft_files)
    if bundle.get("consistency"):
        files["adaptive/consistency-report.json"] = _json(bundle["consistency"].get("content") or {})
    cidx = content_index_mod.content_index_status(store=bundle["store"], book_id=book["id"]) if bundle.get("store") else None
    if cidx and cidx.get("rows"):
        files["adaptive/content-index-status.json"] = _json(cidx)
    return files


def export_initial(store: AdaptiveStore, *, book_id: int, settings: Any,
                   snapshot_id: int | None = None) -> dict[str, Any]:
    bundle = _collect_bundle(store, book_id=book_id, snapshot_id=snapshot_id)
    bundle["store"] = store
    export_id = str(uuid.uuid4())
    out_dir = _export_dir(settings, book_id, "initial", export_id)
    files = _base_files(bundle)
    analysis = bundle["analysis"]
    manifest_extra = {
        "exportId": export_id, "mode": "initial", "bookId": book_id,
        "bookTitle": bundle["book"].get("title") or "",
        "snapshotId": int(bundle["snapshot"]["id"]),
        "sourceHash": bundle["snapshot"].get("source_hash"),
        "analysisId": analysis["analysisId"],
        "scope": analysis["scope"],
        "coverage": bundle["coverage"],
        "stableAssetIds": _stable_id_map(bundle["assets"]),
        "assetRevisions": {str(a["asset_id"]): int(a["revision"]) for a in bundle["assets"]},
        "adultScene": {
            "enabled": True,
            "sceneCount": len((bundle.get("adult_scene") or {}).get("scenes") or []),
            "categoryCount": len((bundle.get("adult_scene") or {}).get("categories") or []),
            "patternCount": len((bundle.get("adult_scene") or {}).get("patterns") or []),
            "hasStyleProfile": bool((bundle.get("adult_scene") or {}).get("style_profile")),
            "hasDistribution": bool((bundle.get("adult_scene") or {}).get("distribution")),
            "assetIds": [str(a.get("asset_id")) for a in (bundle.get("adult_scene") or {}).get("scenes") or []],
        },
        "craftScene": {
            "enabled": True,
            "wenxi": {
                "hasProfile": bool(((bundle.get("craft_scene") or {}).get("wenxi") or {}).get("profile")),
                "chapters": len(((bundle.get("craft_scene") or {}).get("wenxi") or {}).get("chapters") or []),
            },
            "xingxi": {
                "hasProfile": bool(((bundle.get("craft_scene") or {}).get("xingxi") or {}).get("profile")),
                "chapters": len(((bundle.get("craft_scene") or {}).get("xingxi") or {}).get("chapters") or []),
            },
        },
        "notes": [
            "自适应抽样拆书：文风分析 scope.kind 如实标注为抽样章节，不伪造 full-book。",
            "YTX 契约文件与 YXH 接书包结构沿用现有导入格式；assetId/sampleId 由稳定种子生成（UUID v4 格式）。",
        ],
    }
    written = _write_package(out_dir, files, manifest_extra)
    store.save_export(export_id=export_id, book_id=book_id, mode="initial",
                      path=written["zip"], manifest=written["manifest"])
    return {"export_id": export_id, "mode": "initial", **written}


def _ts(value: Any) -> float:
    """把数据库时间/ISO 字符串统一成 epoch 秒，便于跨类型比较。"""

    if value is None or value == "":
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        dt = value
    else:
        text_value = str(value).strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(text_value)
        except ValueError:
            return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def export_incremental(store: AdaptiveStore, *, book_id: int, settings: Any,
                       since: str | None = None, snapshot_id: int | None = None) -> dict[str, Any]:
    """增量包：只包含上次导出后新增/修订的资产、已应用的修正与更新后的文档。"""

    snapshot = store.get_snapshot(snapshot_id) if snapshot_id else store.latest_snapshot(book_id)
    if snapshot is None:
        raise ValueError("source snapshot not found; run preprocessing first")
    previous = store.list_exports(book_id, limit=1)
    if since is None:
        since = str(previous[0]["created_at"]) if previous else ""
    since_ts = _ts(since)
    all_latest = store.list_assets(book_id, include_inactive=True, limit=5000)
    changed_assets = [
        a for a in all_latest
        if since_ts <= 0 or _ts(a.get("updated_at")) > since_ts
    ]
    changed_assets.sort(key=lambda r: (str(r.get("asset_type")), str(r.get("asset_key"))))
    patch_rows = [
        p for p in store.list_patches(book_id=book_id)
        if p.get("applied_at") and (since_ts <= 0 or _ts(p.get("applied_at")) > since_ts)
    ]
    changes = []
    for asset in changed_assets:
        changes.append({
            "assetId": asset["asset_id"], "revision": asset["revision"],
            "assetType": asset.get("asset_type"), "assetKey": asset.get("asset_key"),
            "changeType": "new" if int(asset.get("revision") or 1) == 1 else "updated",
            "status": asset.get("status"), "title": asset.get("title"),
        })
    bundle = _collect_bundle(store, book_id=book_id, snapshot_id=int(snapshot["id"]))
    bundle["store"] = store
    export_id = str(uuid.uuid4())
    out_dir = _export_dir(settings, book_id, "incremental", export_id)
    changed_types = {str(a.get("asset_type")) for a in changed_assets}
    changed_ids = {str(a["asset_id"]) for a in changed_assets}
    analysis = bundle["analysis"]
    files: dict[str, str | bytes] = {
        "changed-assets.json": _json([{
            "assetId": a["asset_id"], "revision": a["revision"], "assetType": a.get("asset_type"),
            "assetKey": a.get("asset_key"), "title": a.get("title"), "status": a.get("status"),
            "confidence": a.get("confidence"), "scope": a.get("scope") or {},
            "evidenceRefs": _parse(a.get("evidence_refs"), []),
            "content": _parse(a.get("content"), {}), "updatedAt": str(a.get("updated_at") or ""),
        } for a in changed_assets]),
        "changed-summary.json": _json({
            "schemaVersion": _SCHEMA_VERSION, "since": since or "beginning",
            "changes": changes, "patchCount": len(patch_rows),
            "changedTypes": sorted(changed_types),
        }),
        "patches.json": _json([{
            "patchId": p["patch_id"], "reviewId": p["review_id"], "assetId": p["asset_id"],
            "assetType": p.get("asset_type"), "status": p.get("status"),
            "reason": p.get("reason"), "revisionFrom": p.get("revision_from"),
            "revisionTo": p.get("revision_to"),
            "before": _parse(p.get("before"), {}), "after": _parse(p.get("after"), {}),
            "diff": _parse(p.get("diff"), {}), "evidenceRefs": _parse(p.get("evidence_refs"), []),
            "appliedAt": str(p.get("applied_at") or ""),
        } for p in patch_rows]),
        "coverage_metadata.json": _json(bundle["coverage"]),
    }
    # 只输出发生变化资产对应的文档（保持 YTX/YXH 结构可直接覆盖导入）
    if changed_types & {"style_profile", "style_feature"}:
        files.update({
            STYLE_FILE: _json(analysis), STYLE_MD: bundle["style_md"],
            STYLE_ASSETS: _json(bundle["style_assets"]), METHOD_ASSETS: _json(bundle["method_assets"]),
            METHOD_REPORT: bundle["method_md"], "设定/文风.md": bundle["style_md"],
            "拆书资料/文风分析.json": _json(analysis), "拆书资料/文风分析报告.md": bundle["style_md"],
        })
    if "global_outline" in changed_types or "stage_summary" in changed_types:
        md = _global_outline_md(bundle["global_outline"], str(bundle["book"].get("title") or ""), snapshot)
        files["大纲/大纲.md"] = md
        files["adaptive/global-outline.json"] = _json(bundle["global_outline"] or {})
        files["拆书资料/复写包.md"] = md
    if "character_profile" in changed_types:
        md = _characters_md(bundle["characters"], str(bundle["book"].get("title") or ""))
        files["设定/人物卡-拆书版.md"] = md
        files["adaptive/characters.md"] = md
        files["adaptive/characters.json"] = _json([{
            "assetId": a["asset_id"], "revision": a["revision"], "content": a.get("content") or {},
        } for a in bundle["characters"]])
    if "chapter_outline" in changed_types or "chapter_outline_range" in changed_types:
        for asset in bundle["chapter_outlines"]:
            content = asset.get("content") or {}
            number = int(content.get("chapter_number") or 0)
            if number and str(asset["asset_id"]) in changed_ids:
                files[f"大纲/细纲_第{number:03d}章.md"] = _chapter_outline_md(
                    content, str(bundle["book"].get("title") or ""))
        files["adaptive/chapter-outlines.json"] = _json([{
            "assetId": a["asset_id"], "revision": a["revision"], "content": a.get("content") or {},
        } for a in bundle["chapter_outlines"]])
    if "event_card" in changed_types or "event" in changed_types:
        files["adaptive/events.json"] = _json(bundle["events"])
    if changed_types & {"adult_scene_index", "adult_scene_category", "adult_scene_pattern",
                        "adult_scene_style_profile", "adult_scene_distribution"}:
        adult_files = _adult_files(bundle)
        files.update(adult_files)
        if adult_files:
            files["拆书资料/性爱戏场景写作指南.md"] = adult_files["拆书资料/性爱戏场景写作指南.md"]
    if changed_types & {"wenxi_profile", "xingxi_profile", "wenxi_chapter", "xingxi_chapter"}:
        files.update(_craft_files(bundle))
    if changed_types:
        files["yxh-incremental.zip"] = _build_incremental_yxh(files, bundle["book"])
    manifest_extra = {
        "exportId": export_id, "mode": "incremental", "bookId": book_id,
        "bookTitle": bundle["book"].get("title") or "",
        "snapshotId": int(snapshot["id"]), "sourceHash": snapshot.get("source_hash"),
        "since": since or "beginning", "analysisId": analysis["analysisId"],
        "scope": analysis["scope"], "coverage": bundle["coverage"],
        "changes": changes, "changedTypes": sorted(changed_types),
        "assetRevisions": {str(a["asset_id"]): int(a["revision"]) for a in bundle["assets"]},
        "stableAssetIds": _stable_id_map(bundle["assets"]),
        "notes": ["增量导出：仅包含上次导出之后新增/修订的资产与已应用修正；未变化内容不重复导出。"],
    }
    written = _write_package(out_dir, files, manifest_extra)
    store.save_export(export_id=export_id, book_id=book_id, mode="incremental",
                      path=written["zip"], manifest=written["manifest"])
    return {"export_id": export_id, "mode": "incremental", "since": since or "beginning",
            "changed": len(changes), **written}


def _build_incremental_yxh(files: dict[str, str | bytes], book: dict[str, Any]) -> bytes:
    import io

    safe = _safe_name(str(book.get("title") or ""), f"book-{book.get('id', '')}")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            if name in {"yxh-incremental.zip"}:
                continue
            if name.startswith(("设定/", "大纲/", "拆书资料/", "成人场景/")) or name in {STYLE_FILE, STYLE_MD, STYLE_ASSETS, METHOD_ASSETS, METHOD_REPORT}:
                data = content.encode("utf-8") if isinstance(content, str) else content
                archive.writestr(f"{safe}/{name}", data)
    return buf.getvalue()


def export_corrections(store: AdaptiveStore, *, book_id: int, settings: Any,
                       snapshot_id: int | None = None) -> dict[str, Any]:
    """修正包：已应用/已回滚补丁、受影响资产版本链、失效/过期引用、修正历史与更新后的 YTX/YXH 文档。"""

    snapshot = store.get_snapshot(snapshot_id) if snapshot_id else store.latest_snapshot(book_id)
    if snapshot is None:
        raise ValueError("source snapshot not found; run preprocessing first")
    bundle = _collect_bundle(store, book_id=book_id, snapshot_id=int(snapshot["id"]))
    bundle["store"] = store
    export_id = str(uuid.uuid4())
    out_dir = _export_dir(settings, book_id, "correction", export_id)
    all_patches = store.list_patches(book_id=book_id)
    affected_assets: set[str] = set()
    patch_payload = []
    for patch in all_patches:
        diff = _parse(patch.get("diff"), {})
        affected_assets.add(str(patch["asset_id"]))
        patch_payload.append({
            "patchId": patch["patch_id"], "reviewId": patch["review_id"],
            "assetId": patch["asset_id"], "assetType": patch.get("asset_type"),
            "status": patch.get("status"), "reason": patch.get("reason"),
            "revisionFrom": patch.get("revision_from"), "revisionTo": patch.get("revision_to"),
            "before": _parse(patch.get("before"), {}), "after": _parse(patch.get("after"), {}),
            "changedFields": diff.get("changed_fields") or [],
            "fieldDiffs": diff.get("fields") or [],
            "unifiedDiff": diff.get("unified") or "",
            "afterStatus": diff.get("after_status"), "beforeStatus": diff.get("before_status"),
            "propagatedFrom": diff.get("propagated_from") or "",
            "evidenceRefs": _parse(patch.get("evidence_refs"), []),
            "createdAt": str(patch.get("created_at") or ""),
            "appliedAt": str(patch.get("applied_at") or ""),
            "rolledBackAt": str(patch.get("rolled_back_at") or ""),
        })
    revisions: dict[str, list[dict[str, Any]]] = {}
    for asset_id in sorted(affected_assets):
        revisions[asset_id] = [{
            "revision": r["revision"], "status": r.get("status"), "title": r.get("title"),
            "content": _parse(r.get("content"), {}), "supersedes": r.get("supersedes"),
            "revisionReason": r.get("revision_reason"), "reviewStatus": r.get("review_status"),
            "actor": r.get("actor"), "createdAt": str(r.get("created_at") or ""),
        } for r in store.list_asset_revisions(asset_id)]
    superseded_refs = [{
        "assetId": a["asset_id"], "assetType": a.get("asset_type"), "assetKey": a.get("asset_key"),
        "status": a.get("status"), "revision": a.get("revision"),
    } for a in store.list_assets(book_id, include_inactive=True, limit=5000)
        if a.get("status") in {"superseded", "invalidated", "stale", "disputed", "needs_review"}]
    reviews = [{
        "reviewId": r["review_id"], "status": r.get("status"), "instruction": r.get("instruction"),
        "feedbackType": r.get("feedback_type"), "applyMode": r.get("apply_mode"),
        "createdAt": str(r.get("created_at") or ""), "finishedAt": str(r.get("finished_at") or ""),
        "result": _parse(r.get("result"), {}),
    } for r in store.list_reviews(book_id, limit=500)]
    history = store.list_history(book_id, limit=500)
    correction_manifest = {
        "schemaVersion": _SCHEMA_VERSION, "generatedAt": _now_iso(),
        "bookId": book_id, "snapshotId": int(snapshot["id"]),
        "sourceHash": snapshot.get("source_hash"),
        "patchCount": len(patch_payload),
        "appliedCount": sum(1 for p in patch_payload if p["status"] == "applied"),
        "rolledBackCount": sum(1 for p in patch_payload if p["status"] == "rolled_back"),
        "affectedAssetIds": sorted(affected_assets),
        "supersededRefs": superseded_refs,
        "reviewCount": len(reviews),
        "historyCount": len(history),
    }
    files: dict[str, str | bytes] = {
        "correction-manifest.json": _json(correction_manifest),
        "corrections/patches.json": _json(patch_payload),
        "corrections/reviews.json": _json(reviews),
        "corrections/repair-history.json": _json(history),
        "corrections/revisions.json": _json(revisions),
        "corrections/superseded.json": _json(superseded_refs),
        "corrections/affected-assets.json": _json([{
            "assetId": a["asset_id"], "revision": a["revision"], "assetType": a.get("asset_type"),
            "assetKey": a.get("asset_key"), "status": a.get("status"),
            "content": _parse(a.get("content"), {}),
        } for a in store.list_assets(book_id, include_inactive=True, limit=5000)
            if str(a["asset_id"]) in affected_assets]),
        STYLE_FILE: _json(bundle["analysis"]),
        STYLE_MD: bundle["style_md"],
        STYLE_ASSETS: _json(bundle["style_assets"]),
        METHOD_ASSETS: _json(bundle["method_assets"]),
        METHOD_REPORT: bundle["method_md"],
        "coverage_metadata.json": _json(bundle["coverage"]),
        "设定/文风.md": bundle["style_md"],
        "设定/人物卡-拆书版.md": _characters_md(bundle["characters"], str(bundle["book"].get("title") or "")),
        "大纲/大纲.md": _global_outline_md(bundle["global_outline"], str(bundle["book"].get("title") or ""), snapshot),
        "拆书资料/文风分析.json": _json(bundle["analysis"]),
        "拆书资料/文风分析报告.md": bundle["style_md"],
        "拆书资料/方法资产.json": _json(bundle["method_assets"]),
        "拆书资料/方法报告.md": bundle["method_md"],
        "yxh-pack.zip": _build_yxh_zip(bundle),
    }
    for asset in bundle["chapter_outlines"]:
        content = asset.get("content") or {}
        number = int(content.get("chapter_number") or 0)
        if number:
            files[f"大纲/细纲_第{number:03d}章.md"] = _chapter_outline_md(
                content, str(bundle["book"].get("title") or ""))
    manifest_extra = {
        "exportId": export_id, "mode": "correction", "bookId": book_id,
        "bookTitle": bundle["book"].get("title") or "",
        "snapshotId": int(snapshot["id"]), "sourceHash": snapshot.get("source_hash"),
        "analysisId": bundle["analysis"]["analysisId"],
        "scope": bundle["analysis"]["scope"], "coverage": bundle["coverage"],
        "correction": correction_manifest,
        "assetRevisions": {str(a["asset_id"]): int(a["revision"]) for a in bundle["assets"]},
        "stableAssetIds": _stable_id_map(bundle["assets"]),
        "notes": [
            "修正导出：包含补丁前后内容、版本链、失效/过期引用与修正历史；未修改字段保持原样。",
            "YTX/YXH 文档为当前最新版本，可直接覆盖导入。",
        ],
    }
    written = _write_package(out_dir, files, manifest_extra)
    store.save_export(export_id=export_id, book_id=book_id, mode="correction",
                      path=written["zip"], manifest=written["manifest"])
    return {"export_id": export_id, "mode": "correction",
            "patch_count": len(patch_payload), **written}


# ------------------------------------------------------------------ validation
_UUID_V4_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")


def validate_package(path: str | Path) -> dict[str, Any]:
    """导出包预检：JSON 可解析、YTX 必需字段、UUID 格式、scope 不伪造 full-book、证据带位置。"""

    target = Path(path)
    errors: list[str] = []
    warnings: list[str] = []
    checked: list[str] = []
    blobs: dict[str, bytes] = {}
    if target.is_file() and target.suffix == ".zip":
        with zipfile.ZipFile(target) as archive:
            for name in archive.namelist():
                blobs[name] = archive.read(name)
    elif target.is_dir():
        for file_path in target.rglob("*"):
            if file_path.is_file():
                blobs[str(file_path.relative_to(target)).replace("\\", "/")] = file_path.read_bytes()
    else:
        return {"passed": False, "errors": [f"package not found: {target}"], "warnings": [], "checked": []}

    def load_json(name: str) -> Any:
        if name not in blobs:
            errors.append(f"missing file: {name}")
            return None
        checked.append(name)
        try:
            return json.loads(blobs[name].decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"invalid json: {name}: {str(exc)[:80]}")
            return None

    manifest = load_json(MANIFEST)
    if isinstance(manifest, dict):
        mode = manifest.get("mode")
        if mode not in {"initial", "incremental", "correction"}:
            warnings.append(f"unexpected manifest mode: {mode}")
        if not manifest.get("exportId"):
            errors.append("manifest missing exportId")
        if not manifest.get("stableAssetIds"):
            warnings.append("manifest missing stableAssetIds")
    if isinstance(manifest, dict) and manifest.get("mode") == "initial":
        # 核心模块完整性：空壳包不能报「校验通过」（2026-12-25）
        def _adaptive_payload(name: str) -> Any:
            raw = blobs.get(name)
            if raw is None:
                errors.append(f"incomplete package: missing {name}")
                return None
            try:
                return json.loads(raw.decode("utf-8"))
            except Exception as exc:  # noqa: BLE001
                errors.append(f"invalid json: {name}: {str(exc)[:80]}")
                return None

        _go = _adaptive_payload("adaptive/global-outline.json")
        if _go is not None and (not isinstance(_go, dict) or not _go):
            errors.append("incomplete package: 全书粗纲为空（当前快照未生成 GLOBAL_OUTLINE）")
        _chars = _adaptive_payload("adaptive/characters.json")
        if _chars is not None and (not isinstance(_chars, list) or not _chars):
            errors.append("incomplete package: 人物档案为空（当前快照未生成 CHARACTER_UPDATE）")
        _outs = _adaptive_payload("adaptive/chapter-outlines.json")
        if _outs is not None and (not isinstance(_outs, list) or not _outs):
            errors.append("incomplete package: 逐章细纲为空（当前快照未生成 OUTLINE_RANGE）")
        _evs = _adaptive_payload("adaptive/events.json")
        if _evs is not None and (not isinstance(_evs, list) or not _evs):
            errors.append("incomplete package: 事件卡为空（当前快照未生成 PLOT_SKIM）")
    if STYLE_FILE in blobs or (isinstance(manifest, dict) and manifest.get("mode") == "initial"):
        analysis = load_json(STYLE_FILE)
        if isinstance(analysis, dict):
            _am = analysis.get("adaptiveMeta") or {}
            if (str(_am.get("scopeKind") or "") == "sampled"
                    and not (_am.get("sampleChapters") or [])
                    and not (analysis.get("samples") or [])):
                errors.append("incomplete package: 文风分析抽样 0 章（当前快照未生成 STYLE_SAMPLE）")
            for key in ("schemaVersion", "analysisId", "source", "scope", "channel", "features", "evidence"):
                if key not in analysis:
                    errors.append(f"style-analysis.json missing {key}")
            if analysis.get("schemaVersion") != 1:
                errors.append("style-analysis.json schemaVersion must be 1")
            for key in ("analysisId",):
                if not _UUID_V4_RE.match(str(analysis.get(key) or "")):
                    errors.append(f"style-analysis.json {key} is not UUID v4 format")
            for sample in analysis.get("samples") or []:
                if not _UUID_V4_RE.match(str(sample.get("sampleId") or "")):
                    errors.append("style-analysis.json sampleId is not UUID v4 format")
                if not str(sample.get("excerpt") or "").strip():
                    errors.append("style-analysis.json sample has empty excerpt")
                if not str(sample.get("location") or "").strip():
                    errors.append("style-analysis.json sample missing location")
            scope = analysis.get("scope") or {}
            if scope.get("kind") not in {"full-book", "chapters", "excerpt", "single-chapter"}:
                errors.append(f"invalid scope.kind: {scope.get('kind')}")
            if scope.get("kind") == "full-book":
                # 仅当确实覆盖全书且非抽样时才允许
                meta = analysis.get("adaptiveMeta") or {}
                if meta.get("scopeKind") == "legacy-imported":
                    if not meta.get("legacyVerified"):
                        errors.append("legacy-imported full-book requires legacyVerified=true")
                    if not meta.get("legacyFullReadVerified"):
                        errors.append(
                            "legacy-imported full-book requires real full-read coverage record "
                            "(legacyFullReadVerified=true)"
                        )
                    if meta.get("legacyScopeKind") not in (None, "full-book"):
                        errors.append("legacy-imported full-book scope mismatch with legacyScopeKind")
                elif meta.get("scopeKind") == "sampled" or (
                    scope.get("sampleCount") and int(scope.get("sampleCount") or 0) < int(
                        (analysis.get("source") or {}).get("totalChapters") or 10 ** 9)
                    and meta.get("scopeKind") != "full-read"
                ):
                    errors.append("forged scope.kind=full-book on sampled analysis")
            if scope.get("kind") == "chapters" and not isinstance(scope.get("chapters"), list):
                errors.append("scope.chapters must be an array")
            if str((analysis.get("channel") or {}).get("type")) not in {"external-chatgpt", "local-api"}:
                errors.append("invalid channel.type")
            for ev in analysis.get("evidence") or []:
                if len(str(ev.get("excerpt") or "")) > 200:
                    errors.append("evidence excerpt exceeds 200 chars")
                if not str(ev.get("location") or "").strip():
                    errors.append("evidence missing location")
    if METHOD_ASSETS in blobs:
        methods = load_json(METHOD_ASSETS)
        if isinstance(methods, list):
            dimensions = {str(m.get("dimension")) for m in methods if isinstance(m, dict)}
            missing = [d for d in lf_prompts.METHOD_DIMENSIONS if d not in dimensions]
            if missing:
                warnings.append(f"method-assets missing dimensions: {missing}")
            for method in methods:
                if not isinstance(method, dict):
                    continue
                if not _UUID_V4_RE.match(str(method.get("assetId") or "")):
                    errors.append("method-assets assetId is not UUID v4 format")
                if method.get("schemaVersion") != 1:
                    errors.append("method-assets schemaVersion must be 1")
        else:
            errors.append("method-assets.json must be an array")
    if STYLE_ASSETS in blobs:
        styles = load_json(STYLE_ASSETS)
        if not isinstance(styles, list) or not styles:
            errors.append("style-assets.json must be a non-empty array")
    if MANIFEST in blobs and "manifest.json" not in checked:
        load_json(MANIFEST)
    return {
        "passed": not errors, "errors": errors, "warnings": warnings,
        "checked": sorted(set(checked)), "files": sorted(blobs.keys())[:200],
    }


def legacy_exports(store: AdaptiveStore, settings: Any, book_id: int, limit: int = 5) -> list[dict[str, Any]]:
    """列出旧流水线（longform）已存在的导出包路径，供“旧版完整精读”对照/兼容使用。"""

    base = Path(getattr(settings, "data_converted_dir", "data/converted")) / "longform"
    out: list[dict[str, Any]] = []
    run_ids: list[int] = []
    try:
        from sqlalchemy import text

        with store.engine.connect() as connection:
            rows = connection.execute(
                text("select id from longform_runs where book_id = :b order by id desc limit :l"),
                {"b": book_id, "l": int(limit)},
            ).scalars().all()
        run_ids = [int(x) for x in rows]
    except Exception:  # noqa: BLE001
        run_ids = []
    if not run_ids and base.is_dir():
        for child in sorted(base.glob("run-*"), reverse=True)[: int(limit)]:
            suffix = child.name.split("-")[-1]
            if suffix.isdigit():
                run_ids.append(int(suffix))
    for run_id in run_ids:
        run_dir = base / f"run-{run_id}"
        if not run_dir.is_dir():
            continue
        out.append({
            "run_id": run_id, "dir": str(run_dir),
            "export_all_zip": str(run_dir / "export-all.zip") if (run_dir / "export-all.zip").is_file() else "",
            "yxh_pack_zip": str(run_dir / "yxh-pack.zip") if (run_dir / "yxh-pack.zip").is_file() else "",
            "ytx_zip": str(run_dir / "ytx-decompose.zip") if (run_dir / "ytx-decompose.zip").is_file() else "",
        })
    return out
