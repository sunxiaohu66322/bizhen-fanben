"""范围式简明细纲：独立任务，按 [start, end] 范围分批生成，可暂停续跑，复用已有事件卡。"""

from __future__ import annotations

import json
import uuid
from typing import Any, Callable

from app.services import run_log
from app.services.adaptive import sampling
from app.services.adaptive.store import AdaptiveStore, normalize_ws
from app.services.adaptive.style import format_numbered_text

_NS = uuid.UUID("6f1d2c1e-9a54-5b0e-8a51-2f6f2f6e0a11")
_MATERIAL_PER_CHAPTER = 900
_TAIL_CHARS = 160


def normalize_range(value: Any, total_chapters: int) -> tuple[int, int]:
    """把用户/预设范围规整为合法闭区间 [start, end]；非法时抛 ValueError。"""

    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError("chapter range must be [start, end]")
    try:
        start, end = int(value[0]), int(value[1])
    except (TypeError, ValueError) as exc:
        raise ValueError("chapter range bounds must be integers") from exc
    if start < 1 or end < start:
        raise ValueError(f"invalid chapter range: [{start}, {end}]")
    total = max(1, int(total_chapters))
    if start > total:
        raise ValueError(f"chapter range starts beyond total chapters ({total})")
    end = min(end, total)
    return start, end


def _chapter_material(chapter: dict[str, Any], *, head_chars: int = _MATERIAL_PER_CHAPTER,
                      tail_chars: int = _TAIL_CHARS) -> str:
    text_value = str(chapter.get("text") or "")
    start_line = int(chapter.get("start_line") or 1)
    numbered = format_numbered_text(text_value, start_line)
    if len(numbered) <= head_chars + tail_chars:
        return numbered
    head = numbered[:head_chars]
    tail = numbered[-tail_chars:]
    return f"{head}\n...（中间省略）...\n{tail}"


def _events_text(events: list[dict[str, Any]]) -> str:
    compact = [{
        "chapter_number": e.get("chapter_number"),
        "summary": e.get("summary"),
        "characters": e.get("characters") or [],
        "cause": e.get("cause") or "",
        "result": e.get("result") or "",
    } for e in events]
    return json.dumps(compact, ensure_ascii=False)[:3600] if compact else "[]"


def _outline_asset_key(chapter_number: int) -> str:
    return f"ch_{int(chapter_number):04d}"


def _normalize_outline_entry(raw: dict[str, Any], *, chapter: dict[str, Any],
                             store: AdaptiveStore, snapshot_id: int) -> dict[str, Any]:
    evidence_refs: list[dict[str, Any]] = []
    for excerpt in (raw.get("evidence") or [])[:3]:
        if not isinstance(excerpt, str) or not excerpt.strip():
            continue
        match = store.verify_excerpt(snapshot_id, excerpt, chapter_id=str(chapter["chapter_id"]))
        if match:
            evidence_refs.append(match)
    confidence = str(raw.get("confidence") or "medium").lower()
    if confidence not in {"high", "medium", "low"}:
        confidence = "medium"
    if not evidence_refs and confidence == "high":
        confidence = "medium"
    key_events = [str(x).strip() for x in (raw.get("key_events") or []) if str(x).strip()][:3]
    char_changes = [str(x).strip() for x in (raw.get("character_changes") or []) if str(x).strip()][:3]
    setups = [str(x).strip() for x in (raw.get("important_setup") or []) if str(x).strip()][:3]
    summary = str(raw.get("summary") or "").strip()
    if len(summary) > 260:
        summary = summary[:260]
    return {
        "chapter_id": str(chapter["chapter_id"]),
        "chapter_number": int(chapter["chapter_number"]),
        "chapter_title": str(chapter.get("chapter_title") or ""),
        "summary": summary,
        "key_events": key_events,
        "character_changes": char_changes,
        "important_setup": setups,
        "next_chapter_hook": str(raw.get("next_chapter_hook") or "").strip()[:120],
        "evidence_refs": evidence_refs,
        "confidence": confidence,
    }


def run_outline_range(
    *, store: AdaptiveStore, llm: Any, book_id: int, snapshot_id: int,
    task: dict[str, Any], config: dict[str, Any], chapter_start: int, chapter_end: int,
    chapter_numbers: list[int] | None = None,
    chapter_ids: list[str] | None = None,
    should_continue: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """生成 [chapter_start, chapter_end] 的逐章简明细纲（每章一个稳定资产 + 一个范围汇总资产）。"""

    outline_cfg = config.get("outline") or {}
    snapshot = store.get_snapshot(snapshot_id) or {}
    source_hash = str(snapshot.get("source_hash") or "")
    all_chapters = store.list_chapters(snapshot_id)
    total = len(all_chapters)
    if chapter_ids:
        # 按 chapter_id 补齐：同一章号可能对应多章（合集/重复章号），必须逐章精确定位
        wanted_ids = {str(x) for x in chapter_ids}
        selected = [c for c in all_chapters if str(c["chapter_id"]) in wanted_ids]
        try:
            done_before = {
                str((a.get("content") or {}).get("chapter_id") or "")
                for a in store.list_assets(book_id, asset_type="chapter_outline")
                if a.get("snapshot_id") in (None, snapshot_id)
            }
        except Exception:  # noqa: BLE001
            done_before = set()
        selected = [c for c in selected if str(c["chapter_id"]) not in done_before]
        if not selected:
            summary = {"chapter_start": 0, "chapter_end": 0, "chaptersTotal": 0,
                       "chaptersOutlined": 0, "reusedEvents": 0, "failedBatches": [],
                       "batches": 0, "autoContinue": False, "rangeAssetId": "",
                       "chaptersRemaining": 0, "note": "指定章节已有细纲，无需补做"}
            store.update_task(task["task_id"], status="completed", result=summary, finished=True)
            return summary
        start, end = int(selected[0]["chapter_number"]), int(selected[-1]["chapter_number"])
    elif chapter_numbers:
        # 补充模式：只跑指定章节号，已有细纲的章节跳过（不重做已做过的）
        wanted = {int(x) for x in chapter_numbers}
        selected = [c for c in all_chapters if int(c["chapter_number"]) in wanted]
        try:
            done_before = {
                int((a.get("content") or {}).get("chapter_number") or 0)
                for a in store.list_assets(book_id, asset_type="chapter_outline")
                if a.get("snapshot_id") in (None, snapshot_id)
            }
        except Exception:  # noqa: BLE001
            done_before = set()
        selected = [c for c in selected if int(c["chapter_number"]) not in done_before]
        if not selected:
            summary = {"chapter_start": 0, "chapter_end": 0, "chaptersTotal": 0,
                       "chaptersOutlined": 0, "reusedEvents": 0, "failedBatches": [],
                       "batches": 0, "autoContinue": False, "rangeAssetId": "",
                       "chaptersRemaining": 0, "note": "指定章节已有细纲，无需补做"}
            store.update_task(task["task_id"], status="completed", result=summary, finished=True)
            return summary
        start, end = int(selected[0]["chapter_number"]), int(selected[-1]["chapter_number"])
    else:
        start, end = normalize_range([chapter_start, chapter_end], total)
        selected = [c for c in all_chapters if start <= int(c["chapter_number"]) <= end]
        if not selected:
            raise ValueError(f"no chapters in range [{start}, {end}]")
    batch_size = max(1, int(outline_cfg.get("batch_chapters", 6) or 6))
    material_head = int(outline_cfg.get("chapter_head_chars", _MATERIAL_PER_CHAPTER) or _MATERIAL_PER_CHAPTER)
    material_tail = int(outline_cfg.get("chapter_tail_chars", _TAIL_CHARS) or _TAIL_CHARS)
    batches = sampling.chunk(selected, batch_size) if hasattr(sampling, "chunk") else [
        selected[i:i + batch_size] for i in range(0, len(selected), batch_size)
    ]

    existing_events = store.list_events(book_id, chapter_start=start, chapter_end=end, limit=5000)
    events_by_chapter: dict[int, list[dict[str, Any]]] = {}
    events_by_chapter_id: dict[str, list[dict[str, Any]]] = {}
    for event in existing_events:
        events_by_chapter.setdefault(int(event.get("chapter_number") or 0), []).append(event)
        events_by_chapter_id.setdefault(str(event.get("chapter_id") or ""), []).append(event)

    cursor = dict(task.get("resume_cursor") or {})
    batch_index = int(cursor.get("batch_index") or 0)
    done_chapters: set[int] = {int(x) for x in (cursor.get("done_chapters") or [])}
    outlined: list[dict[str, Any]] = list(cursor.get("outlined") or [])
    reused_events = int(cursor.get("reused_events") or 0)
    failed_batches: list[dict[str, Any]] = list(cursor.get("failed_batches") or [])

    def save_cursor() -> None:
        store.update_task(
            task["task_id"],
            resume_cursor={
                "batch_index": batch_index, "done_chapters": sorted(done_chapters),
                "outlined": outlined, "reused_events": reused_events,
                "failed_batches": failed_batches, "chapter_start": start,
                "chapter_end": end,
            },
            progress={
                "phase": "outline_range", "range": [start, end],
                "batches_done": batch_index, "batches_total": len(batches),
                "chapters_done": len(done_chapters), "chapters_total": len(selected),
            },
        )
        try:
            run_log.progress(
                "adaptive",
                f"[OUTLINE_RANGE] 细纲进度 第 {batch_index}/{len(batches)} 批 · 章节 {len(done_chapters)}/{len(selected)}",
                book_id=book_id, task_id=str(task["task_id"]),
                task_type="OUTLINE_RANGE", phase="outline_range",
                range_start=start, range_end=end, batches_done=batch_index,
                batches_total=len(batches), chapters_done=len(done_chapters),
                chapters_total=len(selected), failures=len(failed_batches),
            )
        except Exception:  # noqa: BLE001
            pass

    while batch_index < len(batches):
        if should_continue is not None and not should_continue():
            break
        batch = batches[batch_index]
        b_start = int(batch[0]["chapter_number"])
        b_end = int(batch[-1]["chapter_number"])
        materials_parts: list[str] = []
        batch_events: list[dict[str, Any]] = []
        for chapter in batch:
            number = int(chapter["chapter_number"])
            chapter_events = (events_by_chapter_id.get(str(chapter["chapter_id"]))
                              if chapter_ids else events_by_chapter.get(number)) or []
            batch_events.extend(chapter_events)
            materials_parts.append(
                f"### {chapter['chapter_id']} 第{number}章《{chapter.get('chapter_title') or ''}》"
                f"（行 {chapter['start_line']}-{chapter['end_line']}，约 {chapter.get('char_count') or 0} 字）\n"
                f"{_chapter_material(chapter, head_chars=material_head, tail_chars=material_tail)}"
            )
        try:
            raw = llm.ask_json(
                "CHAPTER_OUTLINE_BRIEF",
                variables={
                    "chapter_start": b_start, "chapter_end": b_end,
                    "existing_events": _events_text(batch_events),
                    "materials": "\n\n".join(materials_parts)[: int(outline_cfg.get("max_material_chars", 5600) or 5600)],
                },
                input_range=f"outline_{b_start:04d}-{b_end:04d}",
            )
        except Exception as exc:  # noqa: BLE001 - 单批失败不拖垮整体
            failed_batches.append({"range": [b_start, b_end], "error": str(exc)[:160]})
            batch_index += 1
            save_cursor()
            continue

        by_id = {str(c["chapter_id"]): c for c in batch}
        by_number = {int(c["chapter_number"]): c for c in batch}
        items = raw.get("chapters") if isinstance(raw.get("chapters"), list) else []
        batch_done: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            chapter = by_id.get(str(item.get("chapter_id") or "")) or by_number.get(
                int(item.get("chapter_number") or 0)
            )
            if chapter is None:
                continue
            number = int(chapter["chapter_number"])
            entry = _normalize_outline_entry(item, chapter=chapter, store=store, snapshot_id=snapshot_id)
            if not entry["summary"]:
                continue
            status = "supported" if entry["evidence_refs"] else "provisional"
            res = store.upsert_asset(
                book_id=book_id, snapshot_id=snapshot_id, asset_type="chapter_outline",
                key=("chapter:" + str(chapter["chapter_id"])) if chapter_ids else _outline_asset_key(number),
                title=f"第{number}章 简明细纲",
                content=entry,
                scope={"kind": "range", "chapters": [start, end]},
                confidence=entry["confidence"], status=status,
                evidence_refs=entry["evidence_refs"], revision_reason=f"范围细纲 {start}-{end}",
                source_hash=source_hash,
            )
            store.mark_read_state(snapshot_id, book_id, str(chapter["chapter_id"]),
                                  outline_generated=True)
            batch_done.add(str(chapter["chapter_id"]))
            outlined = [x for x in outlined if str(x.get("chapter_id") or "") != str(chapter["chapter_id"])]
            outlined.append({
                "chapter_id": str(chapter["chapter_id"]), "chapter_number": number, "asset_id": res["asset_id"],
                "revision": res["revision"], "status": status,
            })
        done_chapters.update(batch_done)
        reused_events += len(batch_events)
        batch_index += 1
        save_cursor()

    if should_continue is not None and not should_continue():
        store.update_task(task["task_id"], status="paused")
        return {"paused": True, "batch_index": batch_index, "batches": len(batches),
                "chapters_outlined": len(outlined)}

    outlined_sorted = sorted(outlined, key=lambda x: (int(x.get("chapter_number") or 0),
                                                      str(x.get("chapter_id") or "")))
    range_content = {
        "chapter_start": start, "chapter_end": end,
        "chapters_total": len(selected),
        "chapters_outlined": len(outlined_sorted),
        "chapters": [{
            "chapter_number": x["chapter_number"], "asset_id": x.get("asset_id"),
            "revision": x.get("revision"),
        } for x in outlined_sorted],
        "reused_events": reused_events,
        "failed_batches": failed_batches,
        "auto_continue": bool(outline_cfg.get("auto_continue", False)),
        "note": "仅覆盖指定范围，不代表全书细纲",
    }
    range_res = store.upsert_asset(
        book_id=book_id, snapshot_id=snapshot_id, asset_type="chapter_outline_range",
        key=f"range_{start:04d}_{end:04d}",
        title=f"范围细纲 第{start}—{end}章",
        content=range_content,
        scope={"kind": "range", "chapters": [start, end]},
        confidence="medium",
        status="supported" if len(outlined_sorted) >= max(1, len(selected) // 2) else "provisional",
        evidence_refs=[], revision_reason=f"范围细纲汇总 {start}-{end}",
        source_hash=source_hash,
    )
    for item in outlined_sorted:
        if item.get("asset_id"):
            store.add_dependency(
                book_id=book_id, source_asset_id=item["asset_id"],
                target_asset_id=range_res["asset_id"], dependency_type="summarized_by",
                source_revision=int(item.get("revision") or 0),
                target_revision=int(range_res["revision"]),
            )

    summary = {
        "chapter_start": start, "chapter_end": end,
        "chaptersTotal": len(selected), "chaptersOutlined": len(outlined_sorted),
        "reusedEvents": reused_events, "failedBatches": failed_batches,
        "batches": len(batches), "autoContinue": False,
        "rangeAssetId": range_res["asset_id"],
        "chaptersRemaining": len(selected) - len(done_chapters),
    }
    store.update_task(
        task["task_id"], status="completed", result=summary, finished=True,
        resume_cursor={"batch_index": batch_index, "done_chapters": sorted(done_chapters),
                       "outlined": outlined, "reused_events": reused_events,
                       "failed_batches": failed_batches, "chapter_start": start,
                       "chapter_end": end},
    )
    return summary


def outline_ranges(store: AdaptiveStore, book_id: int,
                   snapshot_id: int | None = None) -> list[dict[str, Any]]:
    """已生成的细纲范围汇总（供 UI/CLI 展示）；给定 snapshot_id 时只返回该快照的。"""

    out: list[dict[str, Any]] = []
    for asset in store.list_assets(book_id, asset_type="chapter_outline_range"):
        if snapshot_id is not None and asset.get("snapshot_id") not in (None, snapshot_id):
            continue
        content = asset.get("content") or {}
        out.append({
            "asset_id": asset["asset_id"], "revision": asset["revision"],
            "chapter_start": content.get("chapter_start"), "chapter_end": content.get("chapter_end"),
            "chapters_outlined": content.get("chapters_outlined"),
            "chapters_total": content.get("chapters_total"),
            "status": asset.get("status"), "updated_at": str(asset.get("updated_at") or ""),
        })
    out.sort(key=lambda x: (int(x.get("chapter_start") or 0), int(x.get("chapter_end") or 0)))
    return out


def completed_outline_chapters(store: AdaptiveStore, book_id: int) -> set[int]:
    numbers: set[int] = set()
    for asset in store.list_assets(book_id, asset_type="chapter_outline"):
        content = asset.get("content") or {}
        if content.get("chapter_number"):
            numbers.add(int(content["chapter_number"]))
    return numbers


def existing_events_payload(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{
        "chapter_number": e.get("chapter_number"),
        "summary": normalize_ws(str(e.get("summary") or ""))[:160],
        "characters": e.get("characters") or [],
    } for e in events]
