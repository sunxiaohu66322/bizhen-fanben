"""定向复核与局部修正引擎（TARGETED_REVIEW_AND_REPAIR）。

流程：USER_FEEDBACK_INTERPRETATION → 目标定位 → 局部原文读取 → 已有结论加载 →
TARGETED_SOURCE_REVIEW（证据不足时在预算内自适应回读）→ CONCLUSION_CORRECTION 生成最小补丁 →
DEPENDENCY_IMPACT_ANALYSIS → INCREMENTAL_ASSET_REPAIR 传播 → 预览/应用 → 版本提交 →
依赖更新 → 修正历史 → 可选增量导出。

原则：原文事实 > 模型旧推断 > 用户线索；不默认全书重读；修正只改受影响字段；
乐观锁 + 版本保留 + 可回滚；用户原创设定偏好不修改原著事实资产。
"""

from __future__ import annotations

import difflib
import json
import uuid
from typing import Any, Callable

from app.services.adaptive import locator as locator_mod
from app.services.adaptive.store import AdaptiveStore, normalize_ws

_FEEDBACK_TYPES = {
    "factual_error", "missing_information", "incorrect_inference", "incorrect_location",
    "character_identity_error", "relationship_error", "chronology_error", "style_error",
    "outline_error", "logical_conflict", "user_preference", "unknown",
}
_APPLY_MODES = {"preview", "auto_apply"}
_VERDICT_TO_STATUS = {
    "confirmed": "supported",
    "partially_correct": "corrected",
    "incorrect": "corrected",
    "insufficient_evidence": "needs_review",
    "unknown": "provisional",
}


# ------------------------------------------------------------------ diff
def diff_fields(before: Any, after: Any, prefix: str = "") -> list[dict[str, Any]]:
    """递归列出字段级差异（只记录变更路径）。"""

    changes: list[dict[str, Any]] = []
    if isinstance(before, dict) and isinstance(after, dict):
        keys = list(dict.fromkeys([*before.keys(), *after.keys()]))
        for key in keys:
            path = f"{prefix}.{key}" if prefix else str(key)
            if key not in before:
                changes.append({"field": path, "before": None, "after": after[key], "op": "add"})
            elif key not in after:
                changes.append({"field": path, "before": before[key], "after": None, "op": "remove"})
            else:
                changes.extend(diff_fields(before[key], after[key], path))
    elif isinstance(before, list) and isinstance(after, list):
        if before != after:
            changes.append({"field": prefix or "(list)", "before": before, "after": after, "op": "replace"})
    elif before != after:
        changes.append({"field": prefix or "(value)", "before": before, "after": after, "op": "replace"})
    return changes


def unified_diff(before: Any, after: Any, label: str = "asset") -> str:
    before_lines = json.dumps(before, ensure_ascii=False, indent=2, sort_keys=True).splitlines()
    after_lines = json.dumps(after, ensure_ascii=False, indent=2, sort_keys=True).splitlines()
    diff = difflib.unified_diff(before_lines, after_lines, fromfile=f"{label}:before",
                                tofile=f"{label}:after", lineterm="", n=2)
    text_value = "\n".join(diff)
    return text_value[:20000]


# ------------------------------------------------------------------ helpers
def _parse_json_field(value: Any, default: Any) -> Any:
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


def _compact_asset(asset: dict[str, Any], content_chars: int = 2200) -> dict[str, Any]:
    return {
        "asset_id": asset.get("asset_id"),
        "revision": asset.get("revision"),
        "asset_type": asset.get("asset_type"),
        "asset_key": asset.get("asset_key"),
        "title": asset.get("title"),
        "status": asset.get("status"),
        "content": json.dumps(asset.get("content") or {}, ensure_ascii=False)[:content_chars],
    }


def _compact_assets_for_review(assets: list[dict[str, Any]]) -> str:
    out = []
    for asset in assets:
        content = asset.get("content") or {}
        out.append({
            "asset_id": asset.get("asset_id"), "revision": asset.get("revision"),
            "asset_type": asset.get("asset_type"), "asset_key": asset.get("asset_key"),
            "title": asset.get("title"), "status": asset.get("status"),
            "content": content,
        })
    return json.dumps(out, ensure_ascii=False)[:9000]


def _verify_evidence_list(store: AdaptiveStore, snapshot_id: int, evidence: list[Any],
                          chapter_ids: list[str]) -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []
    for excerpt in evidence[:6]:
        if not isinstance(excerpt, str) or not excerpt.strip():
            continue
        match = None
        for cid in chapter_ids[:10]:
            match = store.verify_excerpt(snapshot_id, excerpt, chapter_id=cid)
            if match:
                break
        if match is None:
            match = store.verify_excerpt(snapshot_id, excerpt)
        if match:
            refs.append(match)
        else:
            refs.append({
                "verified": False, "excerpt": excerpt[:200], "chapter_id": "",
                "start_line": 0, "end_line": 0, "start_offset": 0, "end_offset": 0,
            })
    return refs


def _set_dependency_status(store: AdaptiveStore, dependency_id: str, status: str) -> None:
    if hasattr(store, "set_dependency_status"):
        store.set_dependency_status(dependency_id, status)
        return
    from sqlalchemy import text

    with store.engine.begin() as connection:
        connection.execute(
            text("update ar_asset_dependencies set status = :st, updated_at = now() "
                 "where dependency_id = :d"),
            {"st": status, "d": dependency_id},
        )


def _find_asset(store: AdaptiveStore, book_id: int, asset_id: str) -> dict[str, Any] | None:
    asset = store.get_asset(asset_id)
    if asset is not None and int(asset.get("book_id") or 0) == int(book_id):
        return asset
    if not asset_id:
        return None
    for candidate in store.list_assets(book_id, include_inactive=True, limit=3000):
        if str(candidate.get("asset_id") or "").startswith(asset_id):
            return candidate
    return None


def _select_related_assets(store: AdaptiveStore, book_id: int, targets: list[dict[str, Any]],
                           *, target_assets: list[str], instruction: str, keywords: list[str],
                           characters: list[str], limit: int = 8) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(asset: dict[str, Any] | None) -> None:
        if asset is None or len(selected) >= limit:
            return
        aid = str(asset.get("asset_id") or "")
        if not aid or aid in seen:
            return
        seen.add(aid)
        selected.append(asset)

    for aid in target_assets:
        add(_find_asset(store, book_id, str(aid)))
    chapter_numbers = sorted({int(t["chapter_number"]) for t in targets})
    chapter_set = set(chapter_numbers)
    for asset in store.list_assets(book_id, asset_type="chapter_outline"):
        content = asset.get("content") or {}
        if int(content.get("chapter_number") or 0) in chapter_set:
            add(asset)
    for asset in store.list_assets(book_id, asset_type="event_card"):
        content = asset.get("content") or {}
        rng = content.get("chapter_range") or []
        if isinstance(rng, list) and len(rng) == 2 and rng[0]:
            if any(int(rng[0]) <= n <= int(rng[1]) for n in chapter_numbers):
                add(asset)
    names = [c for c in characters if c]
    for asset in store.list_assets(book_id, asset_type="character_profile"):
        content = asset.get("content") or {}
        name = str(content.get("name") or "")
        aliases = [str(a) for a in (content.get("aliases") or [])]
        if any(n and (n == name or n in aliases) for n in names) or (
            name and any(k in name or name in k for k in keywords)
        ):
            add(asset)
    if any(k in instruction for k in ("大纲", "主线", "粗纲", "阶段", "题材")):
        for asset in store.list_assets(book_id, asset_type="global_outline"):
            add(asset)
    if any(k in instruction for k in ("文风", "风格", "文笔", "句式", "叙述")):
        for asset in store.list_assets(book_id, asset_type="style_profile"):
            add(asset)
    return selected


def _chapter_ids_of(targets: list[dict[str, Any]]) -> list[str]:
    return list(dict.fromkeys(str(t["chapter_id"]) for t in targets if t.get("chapter_id")))


# ------------------------------------------------------------------ main run
def run_review(
    *, store: AdaptiveStore, llm: Any, book_id: int, snapshot_id: int, config: dict[str, Any],
    instruction: str, locator: dict[str, Any] | None = None,
    target_assets: list[str] | None = None, user_claim: str = "",
    feedback_type: str = "", review_scope: str | None = None,
    auto_expand: bool | None = None, propagate_changes: bool | None = None,
    apply_mode: str | None = None, priority: str = "normal",
    review_id: str | None = None, should_continue: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """创建并执行一次定向复核；返回复核结果（含补丁列表与状态）。"""

    repair_cfg = config.get("repair") or {}
    snapshot = store.get_snapshot(snapshot_id) or {}
    source_hash = str(snapshot.get("source_hash") or "")
    review_scope = str(review_scope or repair_cfg.get("review_scope") or "local")
    auto_expand = bool(repair_cfg.get("auto_expand", True) if auto_expand is None else auto_expand)
    propagate_changes = bool(
        repair_cfg.get("propagate_changes", True) if propagate_changes is None else propagate_changes
    )
    apply_mode = str(apply_mode or repair_cfg.get("apply_mode") or "preview")
    if apply_mode not in _APPLY_MODES:
        apply_mode = "preview"

    if review_id:
        review = store.get_review(review_id)
        if review is None:
            raise ValueError(f"review not found: {review_id}")
    else:
        review = store.create_review(
            book_id=book_id, snapshot_id=snapshot_id, instruction=instruction,
            locator=locator or {}, target_assets=target_assets or [], user_claim=user_claim,
            feedback_type=feedback_type, review_scope=review_scope,
            auto_expand=auto_expand, propagate_changes=propagate_changes,
            apply_mode=apply_mode, priority=priority, status="pending",
        )
        store.add_history(book_id=book_id, review_id=review["review_id"], action="review_created",
                          detail={"instruction": instruction[:200], "apply_mode": apply_mode})
    rid = str(review["review_id"])

    def finish(status: str, result: dict[str, Any], *, error: str = "") -> dict[str, Any]:
        store.update_review(rid, status=status, result=result, error=error, finished=True)
        return {"review_id": rid, "status": status, "result": result, "error": error,
                "patches": store.list_patches(rid)}

    store.update_review(rid, status="running")

    # 1) 意图解析（区分事实纠错与原创设定偏好）
    parsed: dict[str, Any] = {
        "feedback_type": feedback_type, "summary": "", "user_claim": user_claim,
        "characters": [], "keywords": [], "chapter_hints": [], "suggested_locator": {},
    }
    interpretation_note = ""
    if llm is not None and (instruction or locator):
        try:
            raw = llm.ask_json(
                "USER_FEEDBACK_INTERPRETATION",
                variables={
                    "instruction": instruction[:1200],
                    "locator": json.dumps(locator or {}, ensure_ascii=False)[:1200],
                },
                input_range=f"feedback:{rid[:8]}",
                cacheable=False,
            )
            for key in parsed:
                if key in raw and raw[key] not in (None, "", []):
                    parsed[key] = raw[key]
        except Exception as exc:  # noqa: BLE001 - 模型失败时用确定性线索继续
            interpretation_note = f"意图解析模型失败：{str(exc)[:100]}"
    ftype = str(parsed.get("feedback_type") or feedback_type or "unknown").lower()
    if ftype not in _FEEDBACK_TYPES:
        ftype = "unknown"
    if feedback_type and feedback_type in _FEEDBACK_TYPES:
        ftype = feedback_type
    parsed["feedback_type"] = ftype
    if not parsed.get("user_claim") and user_claim:
        parsed["user_claim"] = user_claim
    keywords = [str(k) for k in (parsed.get("keywords") or []) if str(k).strip()]
    if not keywords:
        keywords = locator_mod.extract_keywords(instruction)
    characters = [str(c) for c in (parsed.get("characters") or []) if str(c).strip()]
    store.update_review(rid, feedback_type=ftype, user_claim=str(parsed.get("user_claim") or "")[:1000])
    store.add_history(book_id=book_id, review_id=rid, action="feedback_interpreted",
                      detail={"feedback_type": ftype, "summary": str(parsed.get("summary") or "")[:160],
                              "keywords": keywords[:8], "note": interpretation_note})

    # 用户原创设定偏好：不修改原著事实资产
    if ftype == "user_preference":
        pref_asset = store.upsert_asset(
            book_id=book_id, snapshot_id=snapshot_id, asset_type="user_preference",
            key=f"pref_{rid[:8]}", title="用户原创设定偏好",
            content={"instruction": instruction, "summary": parsed.get("summary") or "",
                     "user_claim": parsed.get("user_claim") or "", "review_id": rid},
            scope={"kind": "user_preference", "chapters": []},
            confidence="high", status="supported", evidence_refs=[],
            revision_reason="用户设定偏好", actor="user", source_hash=source_hash,
        )
        store.add_history(book_id=book_id, review_id=rid, action="user_preference_recorded",
                          detail={"asset_id": pref_asset["asset_id"]})
        result = {
            "feedback": parsed, "handled_as": "user_preference",
            "note": "用户原创设定偏好，不作为原著事实纠错，不修改原著事实资产。",
            "preference_asset_id": pref_asset["asset_id"],
            "patches": [], "summary": "已记录为原创设定偏好",
        }
        return finish("completed", result)

    # 2) 目标定位（多类型 + 模糊定位）
    merged_locator = dict(locator or {})
    suggested = parsed.get("suggested_locator") or {}
    if not merged_locator and isinstance(suggested, dict) and suggested.get("type") not in (None, "", "none"):
        merged_locator = {k: v for k, v in suggested.items() if k != "type"} | {"type": suggested["type"]}
    hints = [int(h) for h in (parsed.get("chapter_hints") or []) if str(h).isdigit() and int(h) > 0]
    if not merged_locator and hints:
        merged_locator = {"type": "chapter_range", "start_chapter": min(hints), "end_chapter": max(hints)}
    if not merged_locator and characters:
        merged_locator = {"type": "character_name", "name": characters[0]}
    if not merged_locator and instruction:
        merged_locator = {"type": "natural_language", "query": instruction}

    location = locator_mod.resolve_locator(
        store=store, book_id=book_id, snapshot_id=snapshot_id, locator=merged_locator,
        instruction=instruction, keywords=keywords, llm=llm,
    )
    store.update_review(rid, locator={**merged_locator, "resolved": {
        "status": location["status"], "targets": location.get("targets") or [],
        "keywords": location.get("keywords") or [], "used": location.get("used") or [],
    }})
    store.add_history(book_id=book_id, review_id=rid, action="target_located", detail={
        "status": location["status"], "targets": len(location.get("targets") or []),
        "used": location.get("used") or [], "reason": location.get("reason") or "",
    })
    if location["status"] == "target_unresolved":
        result = {
            "feedback": parsed, "location": location, "patches": [],
            "summary": "未能可靠定位目标；未回读全书，请补充章节/行号/文本锚点",
        }
        return finish("target_unresolved", result)
    targets = location["targets"]
    if should_continue is not None and not should_continue():
        result = {"feedback": parsed, "location": location, "patches": [], "summary": "已暂停"}
        return finish("paused", result)

    # 3) 局部原文读取（自适应扩展预算）
    context = locator_mod.build_context(
        store=store, snapshot_id=snapshot_id, targets=targets, config=config,
        expand=auto_expand,
    )
    store.add_history(book_id=book_id, review_id=rid, action="source_context_loaded", detail={
        "lines_used": context["lines_used"], "truncated": context["truncated"],
        "chapters_touched": context["chapters_touched"], "expanded": context["expanded"],
    })

    # 4) 已有结论加载
    related = _select_related_assets(
        store, book_id, targets, target_assets=list(target_assets or []),
        instruction=instruction, keywords=keywords, characters=characters,
    )
    if not related:
        # 没有任何可核对/可修正的已有结论时，仍记录复核结论，供后续资产生成参考
        pass

    # 5) 定向复核（证据不足时在预算内回读，最多 2 轮）
    review_result: dict[str, Any] = {}
    expansion_rounds = 0
    extra_chapters: list[str] = []
    max_expanded = int(repair_cfg.get("max_expanded_chapters", 20) or 20)
    chapter_ids = _chapter_ids_of(targets)
    budget_note = ""
    for round_index in range(3):
        try:
            review_result = llm.ask_json(
                "TARGETED_SOURCE_REVIEW",
                variables={
                    "instruction": instruction[:800],
                    "user_claim": str(parsed.get("user_claim") or user_claim or "")[:400],
                    "source_context": context["context_text"][:9000],
                    "existing_conclusions": _compact_assets_for_review(related),
                },
                input_range=f"review:{rid[:8]}:r{round_index}",
                cacheable=False,
            )
        except Exception as exc:  # noqa: BLE001
            result = {"feedback": parsed, "location": location, "context": {
                "lines_used": context["lines_used"], "truncated": context["truncated"]},
                "patches": [], "summary": f"定向复核模型失败：{str(exc)[:140]}"}
            store.add_history(book_id=book_id, review_id=rid, action="review_failed",
                              detail={"error": str(exc)[:160]})
            return finish("failed", result, error=str(exc)[:300])
        needs_more = bool(review_result.get("needs_more_evidence"))
        required = review_result.get("required_evidence") or []
        if not needs_more or not auto_expand or round_index >= 1:
            break
        if not isinstance(required, list) or not required:
            break
        req_targets: list[dict[str, Any]] = []
        chapters_all = store.list_chapters(snapshot_id)
        by_id = {str(c["chapter_id"]): c for c in chapters_all}
        for req in required[:6]:
            if not isinstance(req, dict):
                continue
            chapter = by_id.get(str(req.get("chapter_id") or ""))
            if chapter is None:
                continue
            sl = int(req.get("start_line") or chapter["start_line"])
            el = int(req.get("end_line") or sl)
            if sl <= 0:
                sl, el = int(chapter["start_line"]), int(chapter["end_line"])
            req_targets.append({
                "chapter_id": str(chapter["chapter_id"]),
                "chapter_number": int(chapter["chapter_number"]),
                "start_line": sl, "end_line": el,
            })
        if not req_targets:
            break
        req_chapters = {t["chapter_id"] for t in req_targets}
        if len(set(extra_chapters) | req_chapters) > max_expanded:
            budget_note = f"所需回读章节超过扩展上限 {max_expanded}，已停止扩展（不默认全书重读）"
            break
        extra_chapters.extend(sorted(req_chapters - set(extra_chapters)))
        extra_context = locator_mod.build_context(
            store=store, snapshot_id=snapshot_id, targets=req_targets, config=config,
            expand=False, max_total_lines=int(repair_cfg.get("max_context_lines", 1000) or 1000),
        )
        if not extra_context["context_text"]:
            break
        context["context_text"] = (
            context["context_text"] + "\n\n" + extra_context["context_text"]
        )[:16000]
        context["lines_used"] = int(context["lines_used"]) + int(extra_context["lines_used"])
        expansion_rounds += 1
        store.add_history(book_id=book_id, review_id=rid, action="adaptive_context_expanded", detail={
            "round": expansion_rounds, "chapters": sorted(req_chapters),
            "lines_added": extra_context["lines_used"], "budget_note": budget_note,
        })

    verdicts = [v for v in (review_result.get("verdicts") or []) if isinstance(v, dict)]
    revised_claims = [c for c in (review_result.get("revised_claims") or []) if isinstance(c, dict)]
    store.add_history(book_id=book_id, review_id=rid, action="source_reviewed", detail={
        "verdicts": len(verdicts), "revised_claims": len(revised_claims),
        "user_claim_supported": bool(review_result.get("user_claim_supported")),
        "needs_more_evidence": bool(review_result.get("needs_more_evidence")),
        "expansion_rounds": expansion_rounds, "budget_note": budget_note,
        "summary": str(review_result.get("summary") or "")[:160],
    })

    # 6) 生成最小修正补丁（每资产一个）
    related_by_id = {str(a["asset_id"]): a for a in related}
    patch_ids: list[str] = []
    skipped: list[dict[str, Any]] = []
    claims_by_asset: dict[str, list[dict[str, Any]]] = {}
    for claim in revised_claims:
        aid = str(claim.get("asset_id") or "")
        claims_by_asset.setdefault(aid, []).append(claim)
    verdict_by_asset: dict[str, list[dict[str, Any]]] = {}
    for verdict in verdicts:
        verdict_by_asset.setdefault(str(verdict.get("asset_id") or ""), []).append(verdict)
    candidate_assets = list(dict.fromkeys([*claims_by_asset.keys(), *verdict_by_asset.keys()]))
    for aid in candidate_assets:
        if not aid:
            continue
        asset = related_by_id.get(aid) or _find_asset(store, book_id, aid)
        if asset is None:
            skipped.append({"asset_id": aid, "reason": "asset_not_found"})
            continue
        if str(asset.get("asset_id")) not in related_by_id:
            related_by_id[str(asset["asset_id"])] = asset
            related.append(asset)
        asset_verdicts = verdict_by_asset.get(aid) or []
        asset_claims = claims_by_asset.get(aid) or []
        if not asset_claims and not any(
            str(v.get("verdict")) in {"incorrect", "partially_correct"} for v in asset_verdicts
        ):
            continue
        sub_review = {
            "verdicts": asset_verdicts,
            "revised_claims": asset_claims,
            "user_claim_supported": bool(review_result.get("user_claim_supported")),
            "summary": str(review_result.get("summary") or "")[:200],
        }
        try:
            raw = llm.ask_json(
                "CONCLUSION_CORRECTION",
                variables={
                    "review_result": json.dumps(sub_review, ensure_ascii=False)[:4200],
                    "existing_asset": json.dumps({
                        "asset_id": asset["asset_id"], "asset_type": asset.get("asset_type"),
                        "title": asset.get("title"), "content": asset.get("content") or {},
                    }, ensure_ascii=False)[:5200],
                },
                input_range=f"patch:{aid[:8]}:{rid[:8]}",
                cacheable=False,
            )
        except Exception as exc:  # noqa: BLE001
            skipped.append({"asset_id": aid, "reason": f"correction_failed: {str(exc)[:80]}"})
            continue
        revised_content = raw.get("revised_content")
        if not isinstance(revised_content, dict):
            skipped.append({"asset_id": aid, "reason": "revised_content_not_object"})
            continue
        before = asset.get("content") or {}
        changes = diff_fields(before, revised_content)
        if not changes:
            skipped.append({"asset_id": aid, "reason": "no_content_change"})
            continue
        after_status = str(raw.get("status") or "corrected").lower()
        if after_status not in {"corrected", "source_verified", "disputed", "needs_review"}:
            after_status = "corrected"
        evidence_refs = _verify_evidence_list(
            store, snapshot_id, raw.get("evidence") or [], chapter_ids + extra_chapters)
        if not any(r.get("verified") for r in evidence_refs):
            # 没有可回查证据时不自动升级为 source_verified
            if after_status == "source_verified":
                after_status = "corrected"
        diff = {
            "fields": changes,
            "unified": unified_diff(before, revised_content, label=str(asset.get("asset_key") or aid[:8])),
            "changed_fields": [str(x) for x in (raw.get("changed_fields") or [])][:20],
            "after_status": after_status,
            "before_status": asset.get("status") or "provisional",
            "before_confidence": asset.get("confidence") or "medium",
            "before_evidence_refs": asset.get("evidence_refs") or [],
        }
        reason = str(raw.get("revision_reason") or "定向修正")[:200]
        patch = store.create_patch(
            review_id=rid, book_id=book_id, snapshot_id=snapshot_id,
            asset_id=str(asset["asset_id"]), asset_type=str(asset.get("asset_type") or ""),
            revision_from=int(asset.get("revision") or 1), before=before, after=revised_content,
            diff=diff, reason=reason, evidence_refs=evidence_refs, status="preview",
        )
        patch_ids.append(str(patch["patch_id"]))
        store.add_history(book_id=book_id, review_id=rid, action="patch_proposed", detail={
            "patch_id": patch["patch_id"], "asset_id": asset["asset_id"],
            "asset_type": asset.get("asset_type"), "changed_fields": diff["changed_fields"],
            "fields": [c["field"] for c in changes][:12], "after_status": after_status,
        })

    # 7) 依赖影响分析与关联资产传播
    dependent_patch_ids: list[str] = []
    impact_report: list[dict[str, Any]] = []
    if propagate_changes and patch_ids:
        for pid in patch_ids:
            patch = store.get_patch(pid) or {}
            deps = store.dependents_of(book_id, str(patch.get("asset_id") or ""))
            if not deps:
                continue
            candidates: list[dict[str, Any]] = []
            for dep in deps:
                target_asset = store.get_asset(str(dep.get("target_asset_id") or ""))
                if target_asset is None:
                    continue
                candidates.append({
                    "asset_id": target_asset["asset_id"],
                    "asset_type": target_asset.get("asset_type"),
                    "title": target_asset.get("title"),
                    "dependency_type": dep.get("dependency_type"),
                    "dependency_status": dep.get("status"),
                    "summary": json.dumps(target_asset.get("content") or {}, ensure_ascii=False)[:360],
                })
            if not candidates:
                continue
            try:
                raw_impact = llm.ask_json(
                    "DEPENDENCY_IMPACT_ANALYSIS",
                    variables={
                        "patch_summary": json.dumps({
                            "asset_id": patch.get("asset_id"), "asset_type": patch.get("asset_type"),
                            "reason": patch.get("reason"),
                            "changed_fields": (patch.get("diff") or {}).get("changed_fields") or [],
                            "before": patch.get("before"), "after": patch.get("after"),
                        }, ensure_ascii=False)[:3600],
                        "candidate_dependents": json.dumps(candidates, ensure_ascii=False)[:3600],
                    },
                    input_range=f"impact:{pid[:8]}",
                    cacheable=False,
                )
            except Exception as exc:  # noqa: BLE001
                impact_report.append({"patch_id": pid, "error": str(exc)[:100]})
                continue
            impacted = [i for i in (raw_impact.get("impacted") or []) if isinstance(i, dict)]
            impact_report.append({"patch_id": pid, "impacted": impacted,
                                  "not_impacted": raw_impact.get("not_impacted") or []})
            store.add_history(book_id=book_id, review_id=rid, action="dependency_analyzed", detail={
                "patch_id": pid, "candidates": len(candidates),
                "impacted": [str(i.get("asset_id")) for i in impacted],
            })
            for item in impacted:
                dep_asset = _find_asset(store, book_id, str(item.get("asset_id") or ""))
                if dep_asset is None or not item.get("need_repair", True):
                    continue
                try:
                    raw_repair = llm.ask_json(
                        "INCREMENTAL_ASSET_REPAIR",
                        variables={
                            "correction": json.dumps({
                                "source_asset_id": patch.get("asset_id"),
                                "reason": patch.get("reason"),
                                "changed_fields": (patch.get("diff") or {}).get("changed_fields") or [],
                                "impact_reason": item.get("reason"),
                                "repair_hint": item.get("repair_hint"),
                                "summary": str(review_result.get("summary") or "")[:200],
                            }, ensure_ascii=False)[:2000],
                            "asset": json.dumps({
                                "asset_id": dep_asset["asset_id"],
                                "asset_type": dep_asset.get("asset_type"),
                                "title": dep_asset.get("title"),
                                "content": dep_asset.get("content") or {},
                            }, ensure_ascii=False)[:4200],
                            "source_context": context["context_text"][:3600],
                        },
                        input_range=f"repair:{dep_asset['asset_id'][:8]}:{rid[:8]}",
                        cacheable=False,
                    )
                except Exception as exc:  # noqa: BLE001
                    skipped.append({"asset_id": dep_asset["asset_id"],
                                    "reason": f"dependent_repair_failed: {str(exc)[:80]}"})
                    continue
                revised_dep = raw_repair.get("revised_content")
                if not isinstance(revised_dep, dict):
                    continue
                before_dep = dep_asset.get("content") or {}
                dep_changes = diff_fields(before_dep, revised_dep)
                if not dep_changes:
                    continue
                dep_evidence = _verify_evidence_list(
                    store, snapshot_id, raw_repair.get("evidence") or [], chapter_ids + extra_chapters)
                dep_patch = store.create_patch(
                    review_id=rid, book_id=book_id, snapshot_id=snapshot_id,
                    asset_id=str(dep_asset["asset_id"]), asset_type=str(dep_asset.get("asset_type") or ""),
                    revision_from=int(dep_asset.get("revision") or 1), before=before_dep,
                    after=revised_dep,
                    diff={
                        "fields": dep_changes,
                        "unified": unified_diff(before_dep, revised_dep,
                                                label=str(dep_asset.get("asset_key") or dep_asset["asset_id"][:8])),
                        "changed_fields": [str(x) for x in (raw_repair.get("changed_fields") or [])][:20],
                        "after_status": "corrected",
                        "before_status": dep_asset.get("status") or "provisional",
                        "before_confidence": dep_asset.get("confidence") or "medium",
                        "before_evidence_refs": dep_asset.get("evidence_refs") or [],
                        "propagated_from": patch.get("asset_id"),
                        "propagated_from_patch": pid,
                    },
                    reason=str(raw_repair.get("revision_reason") or "同步修正")[:200],
                    evidence_refs=dep_evidence, status="preview",
                )
                dependent_patch_ids.append(str(dep_patch["patch_id"]))
                store.add_history(book_id=book_id, review_id=rid, action="dependent_patch_proposed",
                                  detail={"patch_id": dep_patch["patch_id"],
                                          "asset_id": dep_asset["asset_id"],
                                          "from_asset": patch.get("asset_id")})

    all_patch_ids = patch_ids + dependent_patch_ids
    summary = str(review_result.get("summary") or "").strip()
    result: dict[str, Any] = {
        "feedback": parsed,
        "location": {
            "status": location["status"], "locator_type": location.get("locator_type"),
            "keywords": location.get("keywords") or [], "used": location.get("used") or [],
            "targets": targets[:12], "candidate_count": location.get("candidate_count"),
        },
        "context": {
            "lines_used": context["lines_used"], "max_lines": context["max_lines"],
            "truncated": context["truncated"], "expanded": context["expanded"],
            "chapters_touched": context["chapters_touched"],
            "expansion_rounds": expansion_rounds, "extra_chapters": extra_chapters,
            "budget_note": budget_note,
        },
        "verdicts": verdicts,
        "user_claim_supported": bool(review_result.get("user_claim_supported")),
        "needs_more_evidence": bool(review_result.get("needs_more_evidence")),
        "related_assets": [str(a["asset_id"]) for a in related],
        "patch_ids": patch_ids,
        "dependent_patch_ids": dependent_patch_ids,
        "impact": impact_report,
        "skipped": skipped,
        "summary": summary or ("复核完成" if all_patch_ids else "原文支持现有结论，无需修正"),
        "apply_mode": apply_mode,
    }

    if not all_patch_ids:
        status = "no_change_needed" if not review_result.get("needs_more_evidence") else "needs_review"
        return finish(status, result)

    if apply_mode == "auto_apply":
        applied = apply_review(store=store, review_id=rid, actor="auto_apply",
                               patch_ids=all_patch_ids)
        result["apply"] = applied
        review_now = store.get_review(rid) or {}
        status = "applied" if not applied.get("errors") else (
            "partially_applied" if applied.get("applied") else "apply_failed")
        if not applied.get("applied"):
            status = "needs_review"
        store.update_review(rid, status=status, result=result, finished=True)
        return {"review_id": rid, "status": status, "result": result,
                "patches": store.list_patches(rid)}
    # 预览模式：等待用户确认后 apply
    return finish("pending_approval", result)


# ------------------------------------------------------------------ apply
def apply_review(*, store: AdaptiveStore, review_id: str, actor: str = "user",
                 patch_ids: list[str] | None = None) -> dict[str, Any]:
    """应用预览补丁（乐观锁；冲突则拒绝该补丁并记录历史）。"""

    review = store.get_review(review_id)
    if review is None:
        raise ValueError(f"review not found: {review_id}")
    book_id = int(review["book_id"])
    snapshot_id = int(review.get("snapshot_id") or 0) or None
    patches = store.list_patches(review_id)
    if patch_ids:
        wanted = set(patch_ids)
        patches = [p for p in patches if str(p["patch_id"]) in wanted]
    # 主补丁先于传播补丁
    patches.sort(key=lambda p: 1 if _parse_json_field(p.get("diff"), {}).get("propagated_from") else 0)
    applied: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    applied_assets: set[str] = set()
    for patch in patches:
        if patch.get("status") != "preview":
            continue
        pid = str(patch["patch_id"])
        asset = store.get_asset(str(patch["asset_id"]))
        if asset is None:
            store.update_patch(pid, status="rejected")
            errors.append({"patch_id": pid, "error": "asset_not_found"})
            store.add_history(book_id=book_id, review_id=review_id, action="patch_rejected",
                              detail={"patch_id": pid, "reason": "asset_not_found"})
            continue
        current_rev = int(asset.get("revision") or 0)
        expected = int(patch.get("revision_from") or 0)
        if current_rev != expected:
            store.update_patch(pid, status="rejected")
            errors.append({"patch_id": pid, "error": f"revision_conflict: expected r{expected}, current r{current_rev}"})
            store.add_history(book_id=book_id, review_id=review_id, action="patch_rejected", detail={
                "patch_id": pid, "asset_id": patch["asset_id"],
                "reason": "revision_conflict", "expected_revision": expected, "current_revision": current_rev,
            })
            continue
        diff = _parse_json_field(patch.get("diff"), {})
        evidence_refs = _parse_json_field(patch.get("evidence_refs"), [])
        try:
            new_asset = store.append_asset_revision(
                asset_id=str(asset["asset_id"]), book_id=book_id, snapshot_id=snapshot_id,
                asset_type=str(asset.get("asset_type") or ""), asset_key=str(asset.get("asset_key") or ""),
                title=str(asset.get("title") or ""), content=_parse_json_field(patch.get("after"), {}),
                scope=asset.get("scope") or {}, confidence=str(asset.get("confidence") or "medium"),
                status=str(diff.get("after_status") or "corrected"), evidence_refs=evidence_refs,
                revision_reason=str(patch.get("reason") or "定向修正"), actor=actor,
                review_status="reviewed", expected_revision=expected,
            )
        except Exception as exc:  # noqa: BLE001 - 乐观锁冲突等
            store.update_patch(pid, status="rejected")
            errors.append({"patch_id": pid, "error": str(exc)[:160]})
            store.add_history(book_id=book_id, review_id=review_id, action="patch_rejected",
                              detail={"patch_id": pid, "reason": str(exc)[:160]})
            continue
        new_rev = int(new_asset.get("revision") or 0)
        store.update_patch(pid, status="applied", applied=True, revision_to=new_rev)
        applied_assets.add(str(asset["asset_id"]))
        applied.append({
            "patch_id": pid, "asset_id": str(asset["asset_id"]), "asset_type": asset.get("asset_type"),
            "revision_from": expected, "revision_to": new_rev,
            "status": str(diff.get("after_status") or "corrected"),
            "propagated_from": diff.get("propagated_from") or "",
        })
        store.add_history(book_id=book_id, review_id=review_id, action="patch_applied", detail={
            "patch_id": pid, "asset_id": asset["asset_id"], "revision_from": expected,
            "revision_to": new_rev, "changed_fields": diff.get("changed_fields") or [],
            "actor": actor,
        })
    # 依赖边状态：已同步修正的标记 repaired；未同步的标记 stale
    repaired_pairs = {
        (str(p.get("asset_id")), str(_parse_json_field(p.get("diff"), {}).get("propagated_from") or ""))
        for p in store.list_patches(review_id, status="applied")
        if _parse_json_field(p.get("diff"), {}).get("propagated_from")
    }
    for dep in store.list_dependencies(book_id):
        src, tgt = str(dep.get("source_asset_id")), str(dep.get("target_asset_id"))
        if src not in applied_assets:
            continue
        if (tgt, src) in repaired_pairs:
            # 关联资产已随本次修正同步更新 → 依赖边标记 repaired
            _set_dependency_status(store, str(dep["dependency_id"]), "repaired")
        elif tgt not in applied_assets and dep.get("status") == "fresh":
            store.mark_dependency_stale(str(dep["dependency_id"]))
    result = _parse_json_field(review.get("result"), {})
    result["apply"] = {"applied": applied, "errors": errors, "actor": actor}
    applied_now = [p for p in store.list_patches(review_id) if p.get("status") == "applied"]
    preview_left = [p for p in store.list_patches(review_id) if p.get("status") == "preview"]
    if applied_now and not preview_left:
        status = "applied"
    elif applied_now:
        status = "partially_applied"
    else:
        status = "apply_failed" if errors else str(review.get("status") or "pending_approval")
    store.update_review(review_id, status=status, result=result)
    store.add_history(book_id=book_id, review_id=review_id, action="review_apply_finished", detail={
        "status": status, "applied": len(applied), "errors": len(errors), "actor": actor,
    })
    return {"review_id": review_id, "status": status, "applied": applied, "errors": errors,
            "patches": store.list_patches(review_id)}


# ------------------------------------------------------------------ rollback
def rollback_review(*, store: AdaptiveStore, review_id: str, actor: str = "user",
                    patch_ids: list[str] | None = None) -> dict[str, Any]:
    """回滚已应用的修正：保留版本历史，以新版本恢复修改前内容；存在更新版本时拒绝。"""

    review = store.get_review(review_id)
    if review is None:
        raise ValueError(f"review not found: {review_id}")
    book_id = int(review["book_id"])
    snapshot_id = int(review.get("snapshot_id") or 0) or None
    patches = [p for p in store.list_patches(review_id) if p.get("status") == "applied"]
    if patch_ids:
        wanted = set(patch_ids)
        patches = [p for p in patches if str(p["patch_id"]) in wanted]
    # 先回滚传播补丁，再回滚主补丁
    patches.sort(key=lambda p: 0 if _parse_json_field(p.get("diff"), {}).get("propagated_from") else 1)
    rolled: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    rolled_assets: set[str] = set()
    for patch in patches:
        pid = str(patch["patch_id"])
        asset_id = str(patch["asset_id"])
        asset = store.get_asset(asset_id)
        if asset is None:
            errors.append({"patch_id": pid, "error": "asset_not_found"})
            continue
        latest_rev = int(asset.get("revision") or 0)
        applied_rev = int(patch.get("revision_to") or 0)
        if applied_rev and latest_rev != applied_rev:
            errors.append({"patch_id": pid, "error": f"rollback_conflict: latest r{latest_rev} != applied r{applied_rev}"})
            store.add_history(book_id=book_id, review_id=review_id, action="rollback_conflict", detail={
                "patch_id": pid, "asset_id": asset_id, "latest_revision": latest_rev,
                "applied_revision": applied_rev,
            })
            continue
        diff = _parse_json_field(patch.get("diff"), {})
        before_evidence = _parse_json_field(diff.get("before_evidence_refs"), [])
        try:
            restored = store.append_asset_revision(
                asset_id=asset_id, book_id=book_id, snapshot_id=snapshot_id,
                asset_type=str(asset.get("asset_type") or ""), asset_key=str(asset.get("asset_key") or ""),
                title=str(asset.get("title") or ""), content=_parse_json_field(patch.get("before"), {}),
                scope=asset.get("scope") or {},
                confidence=str(diff.get("before_confidence") or asset.get("confidence") or "medium"),
                status=str(diff.get("before_status") or "provisional"),
                evidence_refs=before_evidence, revision_reason=f"回滚修正：{patch.get('reason') or ''}",
                actor=actor, review_status="unverified", expected_revision=latest_rev,
            )
        except Exception as exc:  # noqa: BLE001
            errors.append({"patch_id": pid, "error": str(exc)[:160]})
            store.add_history(book_id=book_id, review_id=review_id, action="rollback_conflict",
                              detail={"patch_id": pid, "reason": str(exc)[:160]})
            continue
        new_rev = int(restored.get("revision") or 0)
        store.update_patch(pid, status="rolled_back", rolled_back=True, revision_to=new_rev)
        rolled_assets.add(asset_id)
        rolled.append({"patch_id": pid, "asset_id": asset_id, "revision_from": latest_rev,
                       "revision_to": new_rev})
        store.add_history(book_id=book_id, review_id=review_id, action="patch_rolled_back", detail={
            "patch_id": pid, "asset_id": asset_id, "from_revision": latest_rev,
            "to_revision": new_rev, "actor": actor,
        })
    # 依赖边恢复 fresh
    for dep in store.list_dependencies(book_id):
        if str(dep.get("source_asset_id")) in rolled_assets or str(dep.get("target_asset_id")) in rolled_assets:
            if dep.get("status") in {"stale", "repaired"}:
                _set_dependency_status(store, str(dep["dependency_id"]), "fresh")
    result = _parse_json_field(review.get("result"), {})
    result["rollback"] = {"rolled_back": rolled, "errors": errors, "actor": actor}
    remaining_applied = [p for p in store.list_patches(review_id) if p.get("status") == "applied"]
    if rolled and not remaining_applied:
        status = "rolled_back"
    elif rolled:
        status = "partially_rolled_back"
    else:
        status = str(review.get("status") or "applied")
    store.update_review(review_id, status=status, result=result)
    store.add_history(book_id=book_id, review_id=review_id, action="review_rollback_finished", detail={
        "status": status, "rolled_back": len(rolled), "errors": len(errors), "actor": actor,
    })
    return {"review_id": review_id, "status": status, "rolled_back": rolled, "errors": errors,
            "patches": store.list_patches(review_id)}


# ------------------------------------------------------------------ views
def review_diff(store: AdaptiveStore, review_id: str) -> dict[str, Any]:
    review = store.get_review(review_id)
    if review is None:
        raise ValueError(f"review not found: {review_id}")
    patches = store.list_patches(review_id)
    out_patches = []
    for patch in patches:
        diff = _parse_json_field(patch.get("diff"), {})
        out_patches.append({
            "patch_id": patch["patch_id"], "asset_id": patch["asset_id"],
            "asset_type": patch.get("asset_type"), "status": patch.get("status"),
            "revision_from": patch.get("revision_from"), "revision_to": patch.get("revision_to"),
            "reason": patch.get("reason"),
            "changed_fields": diff.get("changed_fields") or [],
            "fields": diff.get("fields") or [],
            "unified": diff.get("unified") or "",
            "after_status": diff.get("after_status"),
            "before_status": diff.get("before_status"),
            "propagated_from": diff.get("propagated_from") or "",
            "evidence_refs": _parse_json_field(patch.get("evidence_refs"), []),
            "applied_at": str(patch.get("applied_at") or ""),
            "rolled_back_at": str(patch.get("rolled_back_at") or ""),
        })
    return {
        "review_id": review_id, "book_id": review["book_id"],
        "status": review.get("status"), "instruction": review.get("instruction"),
        "feedback_type": review.get("feedback_type"), "apply_mode": review.get("apply_mode"),
        "result": _parse_json_field(review.get("result"), {}),
        "patches": out_patches,
    }


def repair_history(store: AdaptiveStore, book_id: int, *, review_id: str | None = None,
                   limit: int = 200) -> list[dict[str, Any]]:
    return store.list_history(book_id, review_id=review_id, limit=limit)


def review_detail(store: AdaptiveStore, review_id: str) -> dict[str, Any] | None:
    review = store.get_review(review_id)
    if review is None:
        return None
    out = dict(review)
    out["result"] = _parse_json_field(review.get("result"), {})
    out["locator"] = _parse_json_field(review.get("locator"), {})
    out["target_assets"] = _parse_json_field(review.get("target_assets"), [])
    out["patches"] = store.list_patches(review_id)
    out["history"] = store.list_history(int(review["book_id"]), review_id=review_id, limit=100)
    return out
