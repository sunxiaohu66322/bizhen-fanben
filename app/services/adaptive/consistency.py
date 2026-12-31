"""逻辑一致性检查：确定性检查（零模型成本）+ 可选模型复核（LOGICAL_CONSISTENCY_CHECK）。"""

from __future__ import annotations

import json
from typing import Any

from app.services.adaptive.store import AdaptiveStore

CONFLICT_KINDS = (
    "character_identity", "character_alias", "character_relationship", "character_state",
    "event_chronology", "event_causality", "location", "stage_outline", "chapter_outline",
    "global_outline", "evidence_reference", "style_feature_scope", "method_dependency",
)


def _finding(kind: str, asset_ids: list[str], description: str, *, severity: str = "low",
             suggested_action: str = "mark_conflict", source: str = "deterministic") -> dict[str, Any]:
    return {
        "kind": kind if kind in CONFLICT_KINDS else "evidence_reference",
        "asset_ids": [str(a) for a in asset_ids if a],
        "description": description[:160],
        "severity": severity if severity in {"low", "medium", "high"} else "low",
        "suggested_action": suggested_action if suggested_action in {
            "mark_conflict", "downgrade", "invalidate"} else "mark_conflict",
        "source": source,
    }


def deterministic_checks(store: AdaptiveStore, book_id: int, snapshot_id: int,
                         config: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """不调用模型的确定性一致性检查。"""

    findings: list[dict[str, Any]] = []
    snapshot = store.get_snapshot(snapshot_id) or {}
    chapters = store.list_chapters(snapshot_id)
    chapter_by_id = {str(c["chapter_id"]): c for c in chapters}
    total_chapters = len(chapters)
    total_lines = int(snapshot.get("total_lines") or 0)
    assets = store.list_assets(book_id, include_inactive=True, limit=3000)
    active = [a for a in assets if a.get("status") != "invalidated"]

    # 1) 证据可回查性：证据行号越界 / 章节不存在 / verified=false
    for asset in active:
        if asset.get("asset_type") in {"event_card", "chapter_outline_range"}:
            continue  # 事件卡证据在事件库单独检查
        for ref in (asset.get("evidence_refs") or []):
            if not isinstance(ref, dict):
                continue
            chapter = chapter_by_id.get(str(ref.get("chapter_id") or ""))
            if chapter is None:
                findings.append(_finding(
                    "evidence_reference", [asset["asset_id"]],
                    f"{asset.get('asset_type')} 引用了不存在的章节 {ref.get('chapter_id')}",
                    severity="medium", suggested_action="downgrade"))
                continue
            sl = int(ref.get("start_line") or 0)
            el = int(ref.get("end_line") or sl)
            if sl and (sl < int(chapter["start_line"]) or el > int(chapter["end_line"])):
                findings.append(_finding(
                    "evidence_reference", [asset["asset_id"]],
                    f"{asset.get('asset_type')} 证据行 {sl}-{el} 超出第{chapter['chapter_number']}章范围",
                    severity="medium", suggested_action="downgrade"))
            if ref.get("verified") is False:
                findings.append(_finding(
                    "evidence_reference", [asset["asset_id"]],
                    f"{asset.get('asset_type')} 存在未通过回查的证据",
                    severity="medium", suggested_action="mark_conflict"))
            if total_lines and el > total_lines:
                findings.append(_finding(
                    "evidence_reference", [asset["asset_id"]],
                    f"证据行号 {el} 超出源文件总行数 {total_lines}",
                    severity="medium", suggested_action="downgrade"))

    # 2) 事件库：章节越界 / 证据越界 / 重复事件
    events = store.list_events(book_id, limit=5000)
    seen_summary: dict[tuple[int, str], str] = {}
    for event in events:
        number = int(event.get("chapter_number") or 0)
        chapter = chapter_by_id.get(str(event.get("chapter_id") or ""))
        if chapter is None or number < 1 or (total_chapters and number > total_chapters):
            findings.append(_finding(
                "event_chronology", [str(event.get("asset_id") or event.get("event_id"))],
                f"事件章节号 {number} 越界或章节不存在", severity="medium",
                suggested_action="downgrade"))
            continue
        if number != int(chapter["chapter_number"]):
            findings.append(_finding(
                "event_chronology", [str(event.get("asset_id") or event.get("event_id"))],
                f"事件章节号 {number} 与章节记录 {chapter['chapter_number']} 不一致",
                severity="medium", suggested_action="downgrade"))
        for ref in (event.get("evidence_refs") or []):
            if not isinstance(ref, dict):
                continue
            ref_chapter = chapter_by_id.get(str(ref.get("chapter_id") or ""))
            if ref_chapter is None:
                continue
            sl = int(ref.get("start_line") or 0)
            el = int(ref.get("end_line") or sl)
            if sl and (sl < int(ref_chapter["start_line"]) or el > int(ref_chapter["end_line"])):
                findings.append(_finding(
                    "evidence_reference", [str(event.get("asset_id") or event.get("event_id"))],
                    f"事件证据行 {sl}-{el} 超出第{ref_chapter['chapter_number']}章范围",
                    severity="medium", suggested_action="downgrade"))
        summary_key = (number, str(event.get("summary") or "")[:60])
        if summary_key[1] and summary_key in seen_summary:
            findings.append(_finding(
                "event_causality", [seen_summary[summary_key], str(event.get("asset_id") or event.get("event_id"))],
                f"第{number}章存在重复事件记录", severity="low", suggested_action="mark_conflict"))
        else:
            seen_summary[summary_key] = str(event.get("asset_id") or event.get("event_id"))
        if not (event.get("evidence_refs") or []):
            findings.append(_finding(
                "evidence_reference", [str(event.get("asset_id") or event.get("event_id"))],
                f"第{number}章事件缺少原文证据（已降级为待复核）", severity="low",
                suggested_action="mark_conflict"))

    # 3) 人物：别名冲突 / 关系不对称 / 状态与证据
    profiles = [a for a in active if a.get("asset_type") == "character_profile"]
    alias_owner: dict[str, str] = {}
    for asset in profiles:
        content = asset.get("content") or {}
        name = str(content.get("name") or asset.get("asset_key") or "")
        for alias in [name, *(content.get("aliases") or [])]:
            alias = str(alias or "").strip()
            if not alias:
                continue
            owner = alias_owner.get(alias)
            if owner and owner != asset["asset_id"]:
                findings.append(_finding(
                    "character_alias", [owner, asset["asset_id"]],
                    f"别名「{alias}」同时属于两个人物资料", severity="medium",
                    suggested_action="mark_conflict"))
            else:
                alias_owner[alias] = asset["asset_id"]
        if content.get("confirmed_state") and not content.get("evidence_refs"):
            findings.append(_finding(
                "character_state", [asset["asset_id"]],
                f"人物「{name}」的当前状态缺少证据", severity="low",
                suggested_action="downgrade"))
    relations: dict[tuple[str, str], tuple[str, str]] = {}
    for asset in profiles:
        content = asset.get("content") or {}
        name = str(content.get("name") or "")
        for item in (content.get("relationship_graph") or []):
            target = str(item.get("target") or "")
            relation = str(item.get("relation") or "")
            if not name or not target:
                continue
            reverse = relations.get((target, name))
            if reverse and reverse[0] and relation and reverse[0] != relation and (
                "敌" in reverse[0] or "敌" in relation or "爱" in reverse[0] or "爱" in relation
            ):
                findings.append(_finding(
                    "character_relationship", [reverse[1], asset["asset_id"]],
                    f"{name}↔{target} 关系描述不对称：{relation} / {reverse[0]}",
                    severity="low", suggested_action="mark_conflict"))
            relations[(name, target)] = (relation, str(asset["asset_id"]))

    # 4) 大纲/细纲范围越界与空壳
    for asset in active:
        asset_type = asset.get("asset_type")
        content = asset.get("content") or {}
        scope = asset.get("scope") or {}
        scope_chapters = scope.get("chapters") if isinstance(scope, dict) else None
        if asset_type in {"chapter_outline", "chapter_outline_range", "global_outline"}:
            if total_chapters and scope_chapters and len(scope_chapters) == 2 and scope_chapters[1]:
                if int(scope_chapters[1]) > total_chapters:
                    findings.append(_finding(
                        "chapter_outline" if asset_type != "global_outline" else "global_outline",
                        [asset["asset_id"]],
                        f"范围上界 {scope_chapters[1]} 超出当前已发布总章数 {total_chapters}",
                        severity="medium", suggested_action="downgrade"))
        if asset_type == "chapter_outline":
            number = int(content.get("chapter_number") or 0)
            chapter = next((c for c in chapters if int(c["chapter_number"]) == number), None)
            if chapter is None:
                findings.append(_finding(
                    "chapter_outline", [asset["asset_id"]],
                    f"细纲章节号 {number} 不在当前快照中", severity="medium",
                    suggested_action="downgrade"))
            elif not str(content.get("summary") or "").strip():
                findings.append(_finding(
                    "chapter_outline", [asset["asset_id"]],
                    f"第{number}章细纲为空壳", severity="medium", suggested_action="invalidate"))
        if asset_type == "global_outline":
            for stage in (content.get("stages") or []):
                rng = stage.get("chapter_range") if isinstance(stage, dict) else None
                if isinstance(rng, list) and len(rng) == 2 and total_chapters:
                    if int(rng[0] or 0) < 1 or int(rng[1] or 0) > total_chapters:
                        findings.append(_finding(
                            "global_outline", [asset["asset_id"]],
                            f"粗纲阶段范围 {rng} 超出 1—{total_chapters}", severity="medium",
                            suggested_action="downgrade"))
                        break
            for item in (content.get("unconfirmed") or []):
                if not str(item).strip():
                    continue

    # 5) 文风资产：禁止伪造 full-book scope
    for asset in active:
        if asset.get("asset_type") not in {"style_profile", "style_feature"}:
            continue
        scope = asset.get("scope") or {}
        if str(scope.get("kind") or "") == "full-book":
            findings.append(_finding(
                "style_feature_scope", [asset["asset_id"]],
                "文风资产标注 full-book，但文风分析基于抽样而非全书精读",
                severity="high", suggested_action="mark_conflict"))
        if asset.get("asset_type") == "style_profile":
            features = (asset.get("content") or {}).get("features") or []
            if not features:
                findings.append(_finding(
                    "style_feature_scope", [asset["asset_id"]],
                    "文风卡没有任何特征条目（空壳）", severity="medium",
                    suggested_action="invalidate"))

    # 6) 依赖引用：指向不存在/失效资产
    asset_ids = {str(a["asset_id"]) for a in assets}
    latest_status = {str(a["asset_id"]): a.get("status") for a in active}
    for dep in store.list_dependencies(book_id):
        for side in ("source_asset_id", "target_asset_id"):
            aid = str(dep.get(side) or "")
            if aid and aid not in asset_ids:
                findings.append(_finding(
                    "method_dependency", [str(dep.get("source_asset_id")), str(dep.get("target_asset_id"))],
                    f"依赖边引用了不存在的资产 {aid[:8]}", severity="low",
                    suggested_action="mark_conflict"))
        target = str(dep.get("target_asset_id") or "")
        if target in latest_status and latest_status[target] in {"invalidated", "superseded"}:
            if dep.get("status") != "stale":
                findings.append(_finding(
                    "method_dependency", [str(dep.get("source_asset_id")), target],
                    "依赖目标已失效但依赖边未标记过期", severity="low",
                    suggested_action="downgrade"))

    return findings


def _compact_assets(assets: list[dict[str, Any]], limit: int = 40) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for asset in assets[:limit]:
        content = asset.get("content") or {}
        summary = content.get("summary") or content.get("mainline") or content.get("identity") or ""
        if not summary and isinstance(content.get("features"), list):
            summary = "；".join(str(f.get("feature") or "")[:20] for f in content["features"][:3] if isinstance(f, dict))
        out.append({
            "asset_id": asset["asset_id"], "asset_type": asset.get("asset_type"),
            "asset_key": asset.get("asset_key"), "status": asset.get("status"),
            "title": str(asset.get("title") or "")[:60],
            "summary": str(summary)[:140],
        })
    return out


def run_consistency_check(
    *, store: AdaptiveStore, book_id: int, snapshot_id: int, llm: Any = None,
    config: dict[str, Any] | None = None, use_llm: bool = True, apply_actions: bool = False,
) -> dict[str, Any]:
    """执行一致性检查并写入 consistency_report 资产（不自动改内容，只标记冲突）。"""

    config = config or {}
    deterministic = deterministic_checks(store, book_id, snapshot_id, config)
    llm_conflicts: list[dict[str, Any]] = []
    llm_summary = ""
    if use_llm and llm is not None:
        active = store.list_assets(book_id, limit=400)
        try:
            raw = llm.ask_json(
                "LOGICAL_CONSISTENCY_CHECK",
                variables={
                    "assets_summary": json.dumps(_compact_assets(active), ensure_ascii=False)[:5200],
                    "deterministic_findings": json.dumps(deterministic[:40], ensure_ascii=False)[:3200],
                },
                input_range="consistency",
                cacheable=False,
            )
            for item in (raw.get("conflicts") or [])[:30]:
                if not isinstance(item, dict):
                    continue
                llm_conflicts.append(_finding(
                    str(item.get("kind") or "evidence_reference"),
                    [str(x) for x in (item.get("asset_ids") or []) if str(x).strip()],
                    str(item.get("description") or ""),
                    severity=str(item.get("severity") or "low"),
                    suggested_action=str(item.get("suggested_action") or "mark_conflict"),
                    source="llm",
                ))
            llm_summary = str(raw.get("summary") or "")[:160]
        except Exception as exc:  # noqa: BLE001 - 模型复核失败不影响确定性结果
            llm_summary = f"模型复核未完成：{str(exc)[:100]}"

    # 去重（同 kind + 同资产集合 + 同描述）
    merged: list[dict[str, Any]] = []
    seen: set[tuple[str, tuple[str, ...], str]] = set()
    for item in deterministic + llm_conflicts:
        key = (item["kind"], tuple(sorted(item["asset_ids"])), item["description"][:60])
        if key in seen:
            continue
        seen.add(key)
        merged.append(item)

    counts: dict[str, int] = {}
    for item in merged:
        counts[item["severity"]] = counts.get(item["severity"], 0) + 1

    applied: list[dict[str, Any]] = []
    if apply_actions:
        for item in merged:
            if item["severity"] not in {"medium", "high"}:
                continue
            if item["suggested_action"] not in {"mark_conflict", "downgrade", "invalidate"}:
                continue
            for asset_id in item["asset_ids"]:
                asset = store.get_asset(asset_id)
                if asset is None or asset.get("status") in {"invalidated", "superseded"}:
                    continue
                target_status = "invalidated" if item["suggested_action"] == "invalidate" else "needs_review"
                if asset.get("status") == target_status:
                    continue
                store.set_asset_status(
                    asset_id, target_status,
                    reason=f"一致性检查：{item['description'][:80]}", actor="consistency_check",
                )
                applied.append({"asset_id": asset_id, "status": target_status, "kind": item["kind"]})

    report = {
        "book_id": book_id,
        "snapshot_id": snapshot_id,
        "findings": merged,
        "summary": llm_summary or (
            f"确定性检查发现 {len(deterministic)} 项，合并后共 {len(merged)} 项"
        ),
        "severity_counts": counts,
        "deterministic_count": len(deterministic),
        "llm_count": len(llm_conflicts),
        "applied_actions": applied,
        "checked_at": "",
    }
    snapshot = store.get_snapshot(snapshot_id) or {}
    res = store.upsert_asset(
        book_id=book_id, snapshot_id=snapshot_id, asset_type="consistency_report",
        key="latest", title="逻辑一致性检查报告", content=report,
        scope={"kind": "snapshot", "chapters": [1, int(snapshot.get("total_chapters") or 0)]},
        confidence="medium", status="supported" if not merged else "needs_review",
        evidence_refs=[], revision_reason="一致性检查", actor="consistency_check",
        source_hash=str(snapshot.get("source_hash") or ""),
    )
    store.add_history(book_id=book_id, action="consistency_check", detail={
        "report_asset_id": res["asset_id"], "revision": res["revision"],
        "findings": len(merged), "severity_counts": counts, "applied": len(applied),
    })
    return {"report": report, "asset_id": res["asset_id"], "revision": res["revision"],
            "applied_actions": applied}
