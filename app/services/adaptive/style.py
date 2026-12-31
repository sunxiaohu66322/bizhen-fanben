"""文风抽样任务（STYLE_SAMPLE / STYLE_FEATURE_MERGE / STYLE_CONVERGENCE_CHECK）。

- 程序统计优先：句长、段长、标点分布、对白比例等确定性计算，不靠模型估；
- LLM 只解释语言机制及其适用条件，并区分 feature scope；
- 前密后疏抽样 + 自适应扩展 + 收敛检测（启发式，不宣称准确率）；
- 抽样结论 scope.kind 永远不写成 full-book。
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Callable

from app.services.adaptive import sampling
from app.services import run_log
from app.services.adaptive.store import AdaptiveStore, normalize_ws

SENTENCE_SPLIT_RE = re.compile(r"[。！？!?…]+")
DIALOGUE_RE = re.compile(r"[「『“\"][^」』”\"]{1,400}[」』”\"]")
PUNCTUATION = "，。！？、；：“”‘’「」『』（）—…"

DIMENSIONS = (
    "sentence_structure", "sentence_length", "paragraph_structure", "dialogue",
    "narration", "psychology", "environment", "perspective", "information_release",
    "rhythm", "vocabulary_preference", "chapter_transition",
)
FEATURE_SCOPES = (
    "opening_specific", "early_stage", "stable_general", "stage_specific",
    "scene_specific", "uncertain",
)


def _mask_noise(text: str) -> str:
    """广告行置空（行数不变）：统计与抽样都不把站点水印算进正文。"""
    from app.services.adaptive import source_clean
    lines = (text or "").split("\n")
    return "\n".join("" if source_clean.is_ad_line(line) else line for line in lines)


def _strip_title(text: str) -> str:
    lines = (text or "").split("\n")
    if lines and len(lines[0]) <= 80 and ("章" in lines[0] or lines[0].strip().startswith("#")):
        return "\n".join(lines[1:]).strip()
    return (text or "").strip()


def chapter_style_stats(text: str) -> dict[str, Any]:
    """确定性程序统计（不调用模型、可复现）。"""

    body = _strip_title(_mask_noise(text))
    chars = [c for c in body if not c.isspace()]
    total_chars = max(1, len(chars))
    sentences = [s.strip() for s in SENTENCE_SPLIT_RE.split(body) if s.strip()]
    sent_lengths = [len([c for c in s if not c.isspace()]) for s in sentences]
    paragraphs = [p.strip() for p in re.split(r"\n+", body) if p.strip()]
    para_lengths = [len([c for c in p if not c.isspace()]) for p in paragraphs]
    dialogue_chars = sum(len(m.group(0)) for m in DIALOGUE_RE.finditer(body))
    dialogue_ratio = round(min(1.0, dialogue_chars / total_chars), 4)
    punctuation_counts = {p: body.count(p) for p in PUNCTUATION}
    punctuation_per_1000 = {
        p: round(count * 1000 / total_chars, 2) for p, count in punctuation_counts.items() if count
    }
    avg_sent = round(sum(sent_lengths) / len(sent_lengths), 2) if sent_lengths else 0.0
    avg_para = round(sum(para_lengths) / len(para_lengths), 2) if para_lengths else 0.0
    short_ratio = round(sum(1 for n in sent_lengths if n <= 12) / len(sent_lengths), 4) if sent_lengths else 0.0
    long_ratio = round(sum(1 for n in sent_lengths if n >= 30) / len(sent_lengths), 4) if sent_lengths else 0.0
    return {
        "char_count": total_chars,
        "sentence_count": len(sentences),
        "avg_sentence_len": avg_sent,
        "short_sentence_ratio": short_ratio,
        "long_sentence_ratio": long_ratio,
        "paragraph_count": len(paragraphs),
        "avg_paragraph_len": avg_para,
        "dialogue_ratio": dialogue_ratio,
        "narration_ratio": round(1 - dialogue_ratio, 4),
        "punctuation_per_1000": punctuation_per_1000,
    }


def aggregate_program_stats(stats_list: list[dict[str, Any]]) -> dict[str, Any]:
    if not stats_list:
        return {}
    keys = ("avg_sentence_len", "short_sentence_ratio", "long_sentence_ratio",
            "avg_paragraph_len", "dialogue_ratio", "narration_ratio")
    out: dict[str, Any] = {"chapters": len(stats_list)}
    for key in keys:
        values = [float(s.get(key) or 0) for s in stats_list]
        out[key] = round(sum(values) / len(values), 3) if values else 0.0
    out["punctuation_per_1000"] = {}
    for p in PUNCTUATION:
        vals = [float((s.get("punctuation_per_1000") or {}).get(p) or 0) for s in stats_list]
        if any(vals):
            out["punctuation_per_1000"][p] = round(sum(vals) / len(vals), 2)
    return out


def format_numbered_text(text: str, start_line: int, *, max_chars: int | None = None,
                         head_chars: int = 2600, tail_chars: int = 1400) -> str:
    """带源文件物理行号的正文摘录（行号由程序拼接，供证据核对）。"""

    lines = (text or "").split("\n")
    numbered = [f"{start_line + idx}: {line}" for idx, line in enumerate(lines)]
    joined = "\n".join(numbered)
    if max_chars and len(joined) > max_chars:
        joined = joined[:max_chars]
    elif not max_chars and len(joined) > head_chars + tail_chars:
        joined = joined[:head_chars] + "\n……（中间略）……\n" + joined[-tail_chars:]
    return joined


def _feature_key(dimension: str, finding: str) -> str:
    norm = re.sub(r"[\s，。；、：:,.!?！？]", "", finding or "")
    return f"{dimension}:{hashlib.sha1(norm.encode('utf-8')).hexdigest()[:10]}"


def _normalize_observations(raw: dict[str, Any], *, chapter: dict[str, Any], phase: str,
                            store: AdaptiveStore, snapshot_id: int) -> tuple[list[dict[str, Any]], int]:
    out: list[dict[str, Any]] = []
    dropped = 0
    for item in (raw.get("observations") or [])[:10]:
        if not isinstance(item, dict):
            continue
        dimension = str(item.get("dimension") or "").strip()
        finding = str(item.get("finding") or "").strip()[:200]
        evidence = str(item.get("evidence") or "").strip()[:120]
        if dimension not in DIMENSIONS or not finding:
            continue
        match = store.verify_excerpt(snapshot_id, evidence, chapter_id=chapter["chapter_id"]) if evidence else None
        if not match:
            dropped += 1
            continue
        from app.services.adaptive import source_clean
        if source_clean.is_ad_line(evidence):
            dropped += 1
            continue
        scope = str(item.get("scope") or "uncertain")
        if scope not in FEATURE_SCOPES:
            scope = "uncertain"
        confidence = str(item.get("confidence") or "medium")
        if confidence not in {"high", "medium", "low"}:
            confidence = "medium"
        out.append({
            "chapter_id": chapter["chapter_id"],
            "chapter_number": int(chapter["chapter_number"]),
            "phase": phase,
            "dimension": dimension,
            "finding": finding,
            "scope": scope,
            "applicable_when": str(item.get("applicable_when") or "")[:120],
            "evidence": evidence,
            "evidence_ref": match,
            "confidence": confidence,
            "feature_key": _feature_key(dimension, finding),
        })
    return out, dropped


def _fallback_merge(observations: list[dict[str, Any]], program_stats: dict[str, Any]) -> dict[str, Any]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for obs in observations:
        grouped.setdefault(obs["dimension"], []).append(obs)
    features = []
    for dimension, items in grouped.items():
        # 取出现次数最多的一条作为代表
        counts: dict[str, int] = {}
        for item in items:
            counts[item["feature_key"]] = counts.get(item["feature_key"], 0) + 1
        best_key = max(counts, key=counts.get)
        reps = [i for i in items if i["feature_key"] == best_key]
        scopes = [r["scope"] for r in reps]
        scope = "stable_general" if len(reps) >= 2 and all(s in ("stable_general", "early_stage") for s in scopes) else (
            "opening_specific" if all(s == "opening_specific" for s in scopes) else scopes[0])
        features.append({
            "dimension": dimension,
            "finding": reps[0]["finding"],
            "scope": scope,
            "applicable_when": reps[0].get("applicable_when") or "",
            "evidence": [{"excerpt": r["evidence"], "chapter_id": r["chapter_id"]} for r in reps[:2]],
            "confidence": "medium",
            "status": "stable" if len(reps) >= 2 else "new",
        })
    return {"features": features, "merged_keys": [f["dimension"] for f in features],
            "new_feature_keys": [], "conflicts": [], "uncertainties": ["合并模型不可用，由程序按频次归并"]}


def _find_verified_legacy_style_profile(store: AdaptiveStore, book_id: int,
                                        snapshot_id: int) -> dict[str, Any] | None:
    """查找当前快照上已校验的旧 longform 文风画像；存在非 legacy 画像时不自动复用。"""

    assets = store.list_assets(book_id, asset_type="style_profile", include_inactive=True, limit=500)
    current: list[dict[str, Any]] = []
    for asset in assets:
        if asset.get("snapshot_id") not in (None, int(snapshot_id)):
            continue
        if str(asset.get("status") or "") in {"invalidated", "superseded", "stale", "disputed"}:
            continue
        current.append(asset)
    for asset in current:
        content = asset.get("content")
        if isinstance(content, dict) and content.get("source") != "legacy_longform":
            return None
    for asset in current:
        content = asset.get("content")
        if not isinstance(content, dict) or content.get("source") != "legacy_longform":
            continue
        if str(asset.get("status") or "") not in {"source_verified", "supported"}:
            continue
        if not content.get("legacy_manifest_verified"):
            continue
        refs = asset.get("evidence_refs") or []
        if not any(isinstance(ref, dict) and ref.get("verified") for ref in refs):
            continue
        effective = str(content.get("legacy_effective_scope_kind") or "")
        legacy_kind = str(content.get("legacy_scope_kind") or "")
        if not effective:
            if legacy_kind == "full-book":
                effective = "full-book" if content.get("legacy_full_read_verified") else (
                    "chapters" if content.get("sample_chapters") else "excerpt"
                )
            else:
                effective = legacy_kind or "excerpt"
        full_read_ok = bool(
            content.get("legacy_full_read_verified")
            or (isinstance(content.get("legacy_full_read"), dict)
                and content["legacy_full_read"].get("verified"))
        )
        if effective == "full-book" and not full_read_ok:
            continue
        return asset
    return None


def _complete_style_with_legacy(*, store: AdaptiveStore, book_id: int, snapshot_id: int,
                                task: dict[str, Any], config: dict[str, Any],
                                legacy_asset: dict[str, Any]) -> dict[str, Any]:
    """复用已校验 legacy 文风画像：不调用模型，记录实际跳过的调用数。"""

    chapters = store.list_chapters(snapshot_id)
    ordered = sorted(chapters, key=lambda c: (int(c.get("start_line") or 0), str(c.get("chapter_id"))))
    by_position = {idx: c for idx, c in enumerate(ordered, start=1)}
    total = len(chapters)
    plan = sampling.sample_plan(total, config)
    seen_chapters: set[str] = set()
    would_call = 0
    for batch in plan["batches"]:
        for number in batch:
            chapter = by_position.get(int(number))
            if chapter is None or chapter.get("duplicate_candidate"):
                continue
            if chapter["chapter_id"] in seen_chapters:
                continue
            seen_chapters.add(chapter["chapter_id"])
            would_call += 1
    content = legacy_asset.get("content") if isinstance(legacy_asset.get("content"), dict) else {}
    legacy_chapters = sorted(
        int(x) for x in (content.get("sample_chapters") or []) if str(x).isdigit()
    )
    marked = 0
    for chapter in ordered:
        if int(chapter.get("chapter_number") or 0) in legacy_chapters:
            store.mark_read_state(snapshot_id, book_id, chapter["chapter_id"], sampled=True)
            marked += 1
    skipped_calls = would_call + 1  # 抽样批次调用 + STYLE_FEATURE_MERGE
    detail = {"style_sampling_batches": would_call, "style_feature_merge": 1}
    summary = {
        "reused": True,
        "reusedLegacyAssetId": legacy_asset["asset_id"],
        "reusedLegacyRunId": int(content.get("legacy_run_id") or 0),
        "reusedLegacyScopeKind": str(
            content.get("legacy_effective_scope_kind") or content.get("legacy_scope_kind") or ""
        ),
        "styleProfileAssetId": legacy_asset["asset_id"],
        "samples": len(legacy_chapters),
        "target": len(plan["chapters"]),
        "features": len(content.get("features") or []),
        "status": str(legacy_asset.get("status") or ""),
        "skippedModelCalls": skipped_calls,
        "actualSkippedModelCalls": skipped_calls,
        "skippedModelCallsDetail": detail,
        "modelCalls": 0,
        "markedSampledChapters": marked,
    }
    store.add_history(
        book_id=book_id, action="legacy_style_reuse",
        detail={
            "task_id": task.get("task_id"), "legacy_asset_id": legacy_asset["asset_id"],
            "legacy_run_id": summary["reusedLegacyRunId"],
            "actual_skipped_model_calls": skipped_calls,
            "skipped_model_calls_detail": detail, "model_calls": 0,
        },
    )
    store.update_task(
        task["task_id"], status="completed", result=summary, finished=True,
        resume_cursor={"reused_legacy_asset_id": legacy_asset["asset_id"],
                       "actual_skipped_model_calls": skipped_calls},
    )
    return summary


def run_style_sample(
    *, store: AdaptiveStore, llm: Any, book_id: int, snapshot_id: int, task: dict[str, Any],
    config: dict[str, Any], should_continue: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """执行文风抽样（可断点续跑；游标存在 ar_tasks.resume_cursor）。"""

    style_cfg = config.get("style_sampling") or {}
    meta_raw = task.get("meta")
    if isinstance(meta_raw, str):
        try:
            meta_raw = json.loads(meta_raw)
        except Exception:  # noqa: BLE001
            meta_raw = {}
    payload = (meta_raw or {}).get("payload") if isinstance(meta_raw, dict) else {}
    # 用户点「重做」时传 force_full：不承继上一轮游标、不跳过已 sampled 的章节，
    # 整步按当前计划重新抽一遍。
    force_full = bool(payload.get("force_full")) if isinstance(payload, dict) else False
    chapter_filter: list[int] | None = None
    if isinstance(payload, dict) and isinstance(payload.get("chapter_numbers"), (list, tuple)):
        try:
            chapter_filter = sorted({int(x) for x in payload["chapter_numbers"] if int(x) > 0})
        except (TypeError, ValueError):
            chapter_filter = None
        if not chapter_filter:
            chapter_filter = None
    chapter_id_filter: list[str] | None = None
    if isinstance(payload, dict) and isinstance(payload.get("chapter_ids"), (list, tuple)):
        chapter_id_filter = [str(x) for x in payload["chapter_ids"] if str(x)]
        if not chapter_id_filter:
            chapter_id_filter = None
    cursor = dict(task.get("resume_cursor") or {})
    fill_mode = False
    if chapter_filter is not None or chapter_id_filter is not None:
        # 补充模式：只对指定章节号抽样，不承继上一轮计划（但会承继已有画像的特征）
        fill_mode = True
    if not cursor and not force_full and chapter_filter is None and chapter_id_filter is None:
        # 只补未分析：同快照上一次文风抽样任务已有游标时，承继其观测与特征键；
        # 本次只对上一轮没成功（未标 sampled）的章节补跑，不重新抽全量。
        try:
            for prev in store.list_tasks(book_id, task_type="STYLE_SAMPLE", limit=10):
                if str(prev.get("task_id") or "") == str(task.get("task_id") or ""):
                    continue
                if prev.get("snapshot_id") not in (None, snapshot_id):
                    continue
                prev_cursor = prev.get("resume_cursor") or {}
                if isinstance(prev_cursor, str):
                    prev_cursor = json.loads(prev_cursor)
                if isinstance(prev_cursor, dict) and prev_cursor.get("plan") and prev_cursor.get("observations"):
                    cursor = dict(prev_cursor)
                    cursor["batch_index"] = 0
                    fill_mode = True
                    break
        except Exception:  # noqa: BLE001
            fill_mode = False
    if (not cursor and not force_full and chapter_filter is None and chapter_id_filter is None
            and style_cfg.get("reuse_legacy_if_verified", True)):
        legacy_asset = _find_verified_legacy_style_profile(store, book_id, snapshot_id)
        if legacy_asset is not None:
            return _complete_style_with_legacy(
                store=store, book_id=book_id, snapshot_id=snapshot_id,
                task=task, config=config, legacy_asset=legacy_asset,
            )
    chapters = store.list_chapters(snapshot_id)
    ordered = sorted(chapters, key=lambda c: (int(c.get("start_line") or 0), str(c.get("chapter_id"))))
    by_position = {idx: c for idx, c in enumerate(ordered, start=1)}
    by_number: dict[int, dict[str, Any]] = {}
    for _c in ordered:
        by_number.setdefault(int(_c["chapter_number"]), _c)
    by_id = {str(_c["chapter_id"]): _c for _c in ordered}
    total = len(chapters)
    if chapter_id_filter is not None:
        selected = [by_id[i] for i in chapter_id_filter if i in by_id]
        selected.sort(key=lambda c: (int(c.get("start_line") or 0), str(c.get("chapter_id"))))
        if not selected:
            summary = {"styleProfileAssetId": "", "samples": 0, "target": 0, "converged": False,
                       "features": 0, "droppedUnverified": 0, "status": "provisional",
                       "failedChapters": 0, "failed_chapters": [], "note": "没有需要补充的章节"}
            store.update_task(task["task_id"], status="completed", result=summary, finished=True)
            return summary
        batch_size = max(1, int(style_cfg.get("batch_size", 5) or 5))
        entries = [{"chapter_id": str(c["chapter_id"]), "chapter_number": int(c["chapter_number"]),
                    "phase": sampling.phase_of(int(c["chapter_number"]), total),
                    "batch": i // batch_size, "reason": "supplement"}
                   for i, c in enumerate(selected)]
        batches = [[str(c["chapter_id"]) for c in selected[i:i + batch_size]]
                   for i in range(0, len(selected), batch_size)]
        plan = {"chapters": entries, "batches": batches, "budget": len(selected),
                "initial": len(selected), "effective_budget": len(selected),
                "short_book": False, "supplement": True}
    elif chapter_filter is not None:
        by_num = {int(c["chapter_number"]): c for c in chapters}
        nums = [n for n in chapter_filter if n in by_num]
        if not nums:
            summary = {"styleProfileAssetId": "", "samples": 0, "target": 0, "converged": False,
                       "features": 0, "droppedUnverified": 0, "status": "provisional",
                       "failedChapters": 0, "failed_chapters": [], "note": "没有需要补充的章节"}
            store.update_task(task["task_id"], status="completed", result=summary, finished=True)
            return summary
        batch_size = max(1, int(style_cfg.get("batch_size", 5) or 5))
        entries = [{"chapter_number": n, "phase": sampling.phase_of(n, total),
                    "batch": i // batch_size, "reason": "supplement"}
                   for i, n in enumerate(nums)]
        batches = [nums[i:i + batch_size] for i in range(0, len(nums), batch_size)]
        plan = {"chapters": entries, "batches": batches, "budget": len(nums),
                "initial": len(nums), "effective_budget": len(nums),
                "short_book": False, "supplement": True}
    else:
        plan = cursor.get("plan") or sampling.sample_plan(total, config)
    observations: list[dict[str, Any]] = list(cursor.get("observations") or [])
    batch_index = int(cursor.get("batch_index") or 0)
    stable_rounds = int(cursor.get("stable_rounds") or 0)
    known_keys: set[str] = set(cursor.get("known_keys") or [])
    converged = bool(cursor.get("converged") or False)
    dropped_total = int(cursor.get("dropped_total") or 0)
    program_stats_by_chapter: dict[str, dict[str, Any]] = dict(cursor.get("program_stats") or {})
    seen_features: set[str] = set()
    states = store.read_states(snapshot_id)
    sampled_ids = {cid for cid, st in states.items() if st.get("sampled")}
    failed_chapters: list[dict[str, Any]] = list(cursor.get("failed_chapters") or [])

    def save_cursor(**extra: Any) -> None:
        data = {
            "plan": plan, "observations": observations, "batch_index": batch_index,
            "stable_rounds": stable_rounds, "known_keys": sorted(known_keys),
            "converged": converged, "dropped_total": dropped_total,
            "program_stats": program_stats_by_chapter,
            "failed_chapters": failed_chapters,
        }
        data.update(extra)
        store.update_task(task["task_id"], resume_cursor=data, progress={
            "phase": "sample", "samples_done": len({o["chapter_id"] for o in observations}),
            "target": len(plan["chapters"]), "batches_total": len(plan["batches"]),
            "batch_index": batch_index, "converged": converged,
            "new_feature_ratio": extra.get("new_feature_ratio"),
        })
        try:
            run_log.progress(
                "adaptive",
                f"[STYLE_SAMPLE] 抽样进度 已读 {len({o['chapter_id'] for o in observations})}/{len(plan['chapters'])} 章 · 批 {batch_index}/{len(plan['batches'])}",
                book_id=book_id, task_id=str(task["task_id"]),
                task_type="STYLE_SAMPLE", phase="sample",
                samples_done=len({o["chapter_id"] for o in observations}),
                target=len(plan["chapters"]), batch_index=batch_index,
                batches_total=len(plan["batches"]), converged=converged,
                new_feature_ratio=extra.get("new_feature_ratio"),
            )
        except Exception:  # noqa: BLE001
            pass

    batches = plan["batches"]
    while batch_index < len(batches):
        if should_continue is not None and not should_continue():
            break
        if converged and not fill_mode:
            break
        batch_numbers = batches[batch_index]
        for number in batch_numbers:
            if chapter_id_filter is not None:
                chapter = by_id.get(str(number))
            elif chapter_filter is not None:
                chapter = by_number.get(int(number))
            else:
                chapter = by_position.get(int(number))
            if chapter is None or chapter.get("duplicate_candidate"):
                continue
            if (str(chapter["chapter_id"]) in sampled_ids and not force_full
                    and chapter_filter is None and chapter_id_filter is None):
                # 普通/续跑模式跳过已抽样章节；补充模式只针对「覆盖率判定为未覆盖」的章节，
                # 即便之前标过 sampled（例如上次没有产出通过原文校验的观察）也要重做这几章
                continue
            if should_continue is not None and not should_continue():
                break
            body = _mask_noise(str(chapter["text"]))
            stats = chapter_style_stats(body)
            program_stats_by_chapter[chapter["chapter_id"]] = stats
            try:
                raw = llm.ask_json(
                    "STYLE_SAMPLE_ANALYSIS",
                    variables={
                        "chapter_id": chapter["chapter_id"],
                        "chapter_number": chapter["chapter_number"],
                        "chapter_title": chapter["chapter_title"],
                        "line_start": chapter["start_line"], "line_end": chapter["end_line"],
                        "stats": _stats_text(stats),
                        "body": format_numbered_text(body, int(chapter["start_line"])),
                    },
                    input_range=f"{chapter['chapter_id']}:{chapter['start_line']}-{chapter['end_line']}",
                )
                new_obs, dropped = _normalize_observations(
                    raw, chapter=chapter, phase=sampling.phase_of(int(chapter["chapter_number"]), total),
                    store=store, snapshot_id=snapshot_id,
                )
                dropped_total += dropped
                observations.extend(new_obs)
            except Exception as exc:  # noqa: BLE001 - 单章失败不拖垮整体
                logger_msg = f"style sample failed {chapter['chapter_id']}: {str(exc)[:160]}"
                observations.append({
                    "chapter_id": chapter["chapter_id"], "chapter_number": int(chapter["chapter_number"]),
                    "phase": sampling.phase_of(int(chapter["chapter_number"]), total),
                    "dimension": "uncertain", "finding": "", "scope": "uncertain",
                    "evidence": "", "evidence_ref": None, "confidence": "low",
                    "feature_key": "error:" + hashlib.sha1(logger_msg.encode()).hexdigest()[:8],
                    "error": logger_msg,
                })
                # 失败章不标 sampled：重跑时只补这一章
                chap_id = str(chapter["chapter_id"])
                failed_chapters[:] = [x for x in failed_chapters if str(x.get("chapter_id")) != chap_id]
                failed_chapters.append({
                    "chapter_id": chap_id, "chapter_number": int(chapter["chapter_number"]),
                    "error": str(exc)[:300],
                })
                continue
            chap_id = str(chapter["chapter_id"])
            store.mark_read_state(snapshot_id, book_id, chap_id, sampled=True)
            sampled_ids.add(chap_id)
            failed_chapters[:] = [x for x in failed_chapters if str(x.get("chapter_id")) != chap_id]
        batch_index += 1
        if fill_mode:
            save_cursor()
            continue
        valid_obs = [o for o in observations if o.get("finding")]
        conv = sampling.convergence_check(
            samples_done=len({o["chapter_id"] for o in valid_obs}),
            observations=valid_obs, previous_feature_keys=known_keys,
            stable_rounds=stable_rounds, config=config,
        )
        stable_rounds = int(conv["stable_rounds"])
        converged = bool(conv["converged"])
        round_keys = {o["feature_key"] for o in valid_obs}
        round_new = round_keys - known_keys
        ratio = (len(round_new) / len(round_keys)) if round_keys else 0.0
        known_keys |= round_keys
        ext = style_cfg.get("adaptive_extension") or {}
        if (not converged and ext.get("enabled", True) and batch_index >= len(batches)
                and len(plan["chapters"]) < min(total, int(style_cfg.get("max_sample_budget", 80) or 80))):
            if (ext.get("extend_on_new_features", True) and ratio >= float(
                    (style_cfg.get("convergence") or {}).get("new_feature_ratio_threshold", 0.05) or 0.05)) or \
                    ext.get("extend_on_style_shift", True):
                added = sampling.extend_plan(plan, total, config, reason="adaptive_extension")
                if added:
                    batches = plan["batches"]
        save_cursor(new_feature_ratio=round(ratio, 4))

    if should_continue is not None and not should_continue():
        # 暂停/停止：保留游标，不合并半成品画像
        store.update_task(task["task_id"], status="paused")
        return {"paused": True, "samples": len({o["chapter_id"] for o in observations}),
                "batch_index": batch_index, "batches": len(batches)}

    # ---------------- 合并
    valid_obs = [o for o in observations if o.get("finding")]
    program_stats = aggregate_program_stats(list(program_stats_by_chapter.values()))
    samples_done = sorted({int(o["chapter_number"]) for o in valid_obs})
    existing_profile: dict[str, Any] = {}
    existing_scope_chapters: list[int] = []
    supplement_mode = chapter_filter is not None or chapter_id_filter is not None
    if supplement_mode:
        try:
            prev_profiles = store.list_assets(book_id, asset_type="style_profile")
            if prev_profiles:
                prev_profiles = sorted(
                    prev_profiles,
                    key=lambda a: (str(a.get("updated_at") or ""), int(a.get("revision") or 0)),
                    reverse=True,
                )
                pc = prev_profiles[0].get("content") or {}
                if isinstance(pc, str):
                    pc = json.loads(pc)
                existing_profile = {"features": pc.get("features") or [],
                                    "sample_chapters": pc.get("sample_chapters") or []}
                existing_scope_chapters = [int(x) for x in (pc.get("sample_chapters") or [])
                                           if str(x).isdigit()]
        except Exception:  # noqa: BLE001
            existing_profile = {}
            existing_scope_chapters = []
    if supplement_mode and not valid_obs:
        # 补充没有产生通过原文校验的新观察：保留原画像，不拿空结果覆盖它
        summary = {"styleProfileAssetId": "", "samples": len(existing_scope_chapters),
                   "target": total, "converged": False, "features": 0, "droppedUnverified": dropped_total,
                   "status": "unchanged", "failedChapters": len(failed_chapters),
                   "failed_chapters": failed_chapters,
                   "note": "本次补充没有产生通过原文校验的新观察，原文风画像保持不变"}
        store.update_task(task["task_id"], status="completed", result=summary, finished=True,
                          resume_cursor={"plan": plan, "observations": observations,
                                         "batch_index": batch_index,
                                         "dropped_total": dropped_total,
                                         "program_stats": program_stats_by_chapter,
                                         "failed_chapters": failed_chapters})
        return summary
    try:
        merge_raw = llm.ask_json(
            "STYLE_FEATURE_MERGE",
            variables={
                "existing_profile": json.dumps(existing_profile, ensure_ascii=False)[:6000]
                if existing_profile else "{}",
                "observations": _compact_observations(valid_obs),
                "stats_summary": _stats_text(program_stats),
                "chapter_range": f"第{min(samples_done)}—{max(samples_done)}章" if samples_done else "无",
            },
            input_range="merge",
        )
        features = _normalize_merged_features(merge_raw, valid_obs)
        conflicts = merge_raw.get("conflicts") or []
        uncertainties = merge_raw.get("uncertainties") or []
        merge_source = "llm"
    except Exception as exc:  # noqa: BLE001
        merged = _fallback_merge(valid_obs, program_stats)
        features = _normalize_merged_features(merged, valid_obs)
        conflicts = []
        uncertainties = [f"合并模型不可用：{str(exc)[:120]}"]
        merge_source = "fallback"

    scope_chapters = (sorted(set(samples_done) | set(existing_scope_chapters))
                      if supplement_mode else samples_done)
    profile_content = {
        "dimensions": {dim: [f for f in features if f["dimension"] == dim] for dim in DIMENSIONS},
        "features": features,
        "program_stats": program_stats,
        "sample_chapters": scope_chapters,
        "sample_count": len(scope_chapters),
        "target_samples": total if supplement_mode else len(plan["chapters"]),
        "convergence": {
            "converged": converged, "stable_rounds": stable_rounds,
            "note": "收敛判定为工程启发式规则，不代表客观准确率",
        },
        "dropped_unverified_observations": dropped_total,
        "merge_source": merge_source,
        "conflicts": conflicts,
        "uncertainties": uncertainties,
    }
    profile_status = "supported" if (converged or len(scope_chapters) >= 10) else "provisional"
    scope = {
        "kind": "sampled", "chapters": scope_chapters,
        "note": f"抽样 {len(scope_chapters)}/{total} 章（前密后疏），非全文精读",
    }
    profile_result = store.upsert_asset(
        book_id=book_id, snapshot_id=snapshot_id, asset_type="style_profile", key="style_profile",
        title="文风画像", content=profile_content, scope=scope, confidence="medium",
        status=profile_status, evidence_refs=[o["evidence_ref"] for o in valid_obs[:12] if o.get("evidence_ref")],
        revision_reason="文风抽样合并", source_hash=str((store.get_snapshot(snapshot_id) or {}).get("source_hash") or ""),
    )
    profile_asset_id = profile_result["asset_id"]
    # 单条特征资产（便于校对/增量导出/依赖传播）
    feature_ids = []
    for feature in features:
        key = _feature_key(feature["dimension"], feature["finding"])
        res = store.upsert_asset(
            book_id=book_id, snapshot_id=snapshot_id, asset_type="style_feature", key=key,
            title=f"{feature['dimension']}：{feature['finding'][:24]}",
            content=feature, scope={"kind": "sampled", "chapters": scope_chapters,
                                    "feature_scope": feature.get("scope")},
            confidence=feature.get("confidence") or "medium",
            status="supported" if feature.get("scope") == "stable_general" else "provisional",
            evidence_refs=[], revision_reason="文风特征合并",
            source_hash=str((store.get_snapshot(snapshot_id) or {}).get("source_hash") or ""),
        )
        feature_ids.append(res["asset_id"])
        store.add_dependency(book_id=book_id, source_asset_id=res["asset_id"],
                             target_asset_id=profile_asset_id, dependency_type="part_of")
    summary = {
        "styleProfileAssetId": profile_asset_id,
        "samples": len(scope_chapters),
        "target": len(plan["chapters"]),
        "converged": converged,
        "features": len(features),
        "droppedUnverified": dropped_total,
        "status": profile_status,
        "failedChapters": len(failed_chapters),
        "failed_chapters": failed_chapters,
    }
    store.update_task(task["task_id"], status="completed", result=summary, finished=True,
                      resume_cursor={"plan": plan, "observations": observations,
                                     "batch_index": batch_index, "stable_rounds": stable_rounds,
                                     "known_keys": sorted(known_keys), "converged": converged,
                                     "dropped_total": dropped_total,
                                     "program_stats": program_stats_by_chapter,
                                     "failed_chapters": failed_chapters})
    return summary


def _stats_text(stats: dict[str, Any]) -> str:
    if not stats:
        return "（无）"
    keys = ("char_count", "avg_sentence_len", "short_sentence_ratio", "long_sentence_ratio",
            "avg_paragraph_len", "dialogue_ratio", "narration_ratio")
    parts = [f"{k}={stats[k]}" for k in keys if k in stats]
    if stats.get("punctuation_per_1000"):
        parts.append("标点/千字=" + ", ".join(f"{k}{v}" for k, v in stats["punctuation_per_1000"].items()))
    return "；".join(parts)


def _compact_observations(observations: list[dict[str, Any]], limit: int = 80) -> str:
    import json

    items = [{
        "chapter_id": o["chapter_id"], "chapter_number": o["chapter_number"],
        "phase": o.get("phase"), "dimension": o["dimension"], "finding": o["finding"],
        "scope": o.get("scope"), "applicable_when": o.get("applicable_when"),
        "evidence": o.get("evidence"), "confidence": o.get("confidence"),
    } for o in observations[:limit]]
    return json.dumps(items, ensure_ascii=False)


def _normalize_merged_features(raw: dict[str, Any], observations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    evidence_pool = {normalize_ws(o.get("evidence") or ""): o for o in observations if o.get("evidence")}
    features: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in (raw.get("features") or [])[:30]:
        if not isinstance(item, dict):
            continue
        dimension = str(item.get("dimension") or "").strip()
        finding = str(item.get("finding") or "").strip()[:200]
        if dimension not in DIMENSIONS or not finding:
            continue
        key = _feature_key(dimension, finding)
        if key in seen:
            continue
        seen.add(key)
        scope = str(item.get("scope") or "uncertain")
        if scope not in FEATURE_SCOPES:
            scope = "uncertain"
        evidence_out = []
        for ev in (item.get("evidence") or [])[:3]:
            if isinstance(ev, dict):
                excerpt = str(ev.get("excerpt") or "")
                chapter_id = str(ev.get("chapter_id") or "")
            else:
                excerpt, chapter_id = str(ev), ""
            matched = evidence_pool.get(normalize_ws(excerpt))
            if matched:
                evidence_out.append({"excerpt": matched["evidence"], "chapter_id": matched["chapter_id"]})
        features.append({
            "dimension": dimension,
            "finding": finding,
            "scope": scope,
            "applicable_when": str(item.get("applicable_when") or "")[:120],
            "evidence": evidence_out,
            "confidence": str(item.get("confidence") or "medium"),
            "status": str(item.get("status") or "new"),
            "feature_key": key,
        })
    return features
