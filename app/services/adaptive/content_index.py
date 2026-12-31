"""内容元数据索引：独立任务，只记录分类标签 + 位置 + 非露骨上下文。

约束：
- 不把任何未扫描章节记为“不存在/无相关内容”；
- 未调用模型分类的段落不写入索引（只记录已分类片段），章节级完成度单独记录；
- 输出仅包含标签与位置，禁止复述露骨内容。
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Callable

from app.services.adaptive.plot import is_explicit_paragraph
from app.services import run_log
from app.services.adaptive.store import AdaptiveStore

_NS = uuid.UUID("6f1d2c1e-9a54-5b0e-8a51-2f6f2f6e0a11")
_LABELS = {"neutral", "mild_suggestive", "adult_content", "unknown"}
_MAX_CANDIDATES_PER_CHAPTER = 28
_EXCERPTS_PER_CALL = 10


def _scene_id(book_id: int, snapshot_id: int, chapter_id: str, paragraph_id: str) -> str:
    raw = f"scene:{book_id}:{snapshot_id}:{chapter_id}:{paragraph_id}"
    return str(uuid.uuid5(_NS, raw))


def select_candidates(paragraphs: list[dict[str, Any]],
                      limit: int = _MAX_CANDIDATES_PER_CHAPTER) -> list[dict[str, Any]]:
    """确定性挑选候选段落：可疑段落优先，其余等距抽样（不改变原文位置）。"""

    if len(paragraphs) <= limit:
        return list(paragraphs)
    flagged = [p for p in paragraphs if is_explicit_paragraph(str(p.get("text") or ""))]
    chosen: dict[str, dict[str, Any]] = {str(p["paragraph_id"]): p for p in flagged[: limit // 2]}
    remaining = limit - len(chosen)
    if remaining > 0:
        step = max(1, len(paragraphs) // remaining)
        for idx in range(0, len(paragraphs), step):
            paragraph = paragraphs[idx]
            pid = str(paragraph["paragraph_id"])
            if pid not in chosen:
                chosen[pid] = paragraph
            if len(chosen) >= limit:
                break
    return sorted(chosen.values(), key=lambda p: int(p.get("paragraph_index") or 0))


def _excerpts_payload(candidates: list[dict[str, Any]]) -> str:
    items = [{
        "paragraph_id": p["paragraph_id"],
        "start_line": p.get("start_line"),
        "end_line": p.get("end_line"),
        "text": str(p.get("text") or "")[:260],
    } for p in candidates]
    return json.dumps(items, ensure_ascii=False)[:4200]


def _normalize_items(raw: dict[str, Any], candidates: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    by_id = {str(c["paragraph_id"]): c for c in candidates}
    out: dict[str, dict[str, Any]] = {}
    items = raw.get("items") if isinstance(raw.get("items"), list) else []
    for item in items:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("paragraph_id") or "")
        if pid not in by_id:
            continue
        label = str(item.get("content_label") or "unknown").lower()
        if label not in _LABELS:
            label = "unknown"
        relevance = str(item.get("plot_relevance") or "unknown").lower()
        if relevance not in {"core", "supporting", "filler", "unknown"}:
            relevance = "unknown"
        participants = [str(x).strip()[:40] for x in (item.get("participants") or []) if str(x).strip()][:6]
        out[pid] = {
            "content_label": label,
            "plot_relevance": relevance,
            "participants": participants,
            "non_explicit_state_change": str(item.get("non_explicit_state_change") or "")[:120]
            if label == "adult_content" else "",
            "confidence": str(item.get("confidence") or "medium").lower()
            if str(item.get("confidence") or "").lower() in {"high", "medium", "low"} else "medium",
        }
    return out


def run_content_index(
    *, store: AdaptiveStore, llm: Any, book_id: int, snapshot_id: int,
    task: dict[str, Any], config: dict[str, Any],
    chapter_start: int | None = None, chapter_end: int | None = None,
    should_continue: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """逐章建立内容元数据索引（独立任务，可指定范围、可暂停续跑）。"""

    snapshot = store.get_snapshot(snapshot_id) or {}
    source_hash = str(snapshot.get("source_hash") or "")
    chapters = store.list_chapters(snapshot_id)
    selected = [
        c for c in chapters
        if (chapter_start is None or int(c["chapter_number"]) >= int(chapter_start))
        and (chapter_end is None or int(c["chapter_number"]) <= int(chapter_end))
    ]
    cursor = dict(task.get("resume_cursor") or {})
    done: set[str] = {str(x) for x in (cursor.get("done_chapters") or [])}
    rows_total = int(cursor.get("rows_total") or 0)
    label_counts: dict[str, int] = dict(cursor.get("label_counts") or {})
    failures: list[dict[str, Any]] = list(cursor.get("failures") or [])
    skipped_empty = int(cursor.get("skipped_empty") or 0)

    def save_cursor() -> None:
        store.update_task(
            task["task_id"],
            resume_cursor={
                "done_chapters": sorted(done), "rows_total": rows_total,
                "label_counts": label_counts, "failures": failures,
                "skipped_empty": skipped_empty,
            },
            progress={
                "phase": "content_index", "chapters_done": len(done),
                "chapters_total": len(selected), "rows": rows_total,
                "label_counts": label_counts,
            },
        )
        try:
            run_log.progress(
                "adaptive",
                f"[CONTENT_INDEX] 内容索引进度 {len(done)}/{len(selected)} 章",
                book_id=book_id, task_id=str(task["task_id"]),
                task_type="CONTENT_INDEX", phase="content_index",
                chapters_done=len(done), chapters_total=len(selected),
                rows=rows_total, failures=len(failures),
            )
        except Exception:  # noqa: BLE001
            pass

    for chapter in selected:
        if should_continue is not None and not should_continue():
            break
        number = int(chapter["chapter_number"])
        chapter_id = str(chapter["chapter_id"])
        if chapter_id in done:
            continue
        paragraphs = store.list_paragraphs(snapshot_id, chapter_id)
        candidates = select_candidates(paragraphs)
        if not candidates:
            done.add(chapter_id)
            skipped_empty += 1
            store.mark_read_state(snapshot_id, book_id, chapter_id, metadata_indexed=True)
            save_cursor()
            continue
        results: dict[str, dict[str, Any]] = {}
        failed = False
        for offset in range(0, len(candidates), _EXCERPTS_PER_CALL):
            chunk = candidates[offset:offset + _EXCERPTS_PER_CALL]
            try:
                raw = llm.ask_json(
                    "CONTENT_METADATA_CLASSIFICATION",
                    variables={
                        "chapter_number": number,
                        "excerpts": _excerpts_payload(chunk),
                    },
                    input_range=f"content_index:{chapter_id}:{chunk[0]['paragraph_id']}-{chunk[-1]['paragraph_id']}",
                )
            except Exception as exc:  # noqa: BLE001
                failures.append({"chapter_number": number, "error": str(exc)[:140]})
                failed = True
                break
            results.update(_normalize_items(raw, chunk))
        if failed:
            # 未完整扫描的章节不标记完成、不写入半成品
            continue
        rows: list[dict[str, Any]] = []
        for paragraph in candidates:
            pid = str(paragraph["paragraph_id"])
            item = results.get(pid) or {
                "content_label": "unknown", "plot_relevance": "unknown",
                "participants": [], "non_explicit_state_change": "", "confidence": "low",
            }
            rows.append({
                "scene_id": _scene_id(book_id, snapshot_id, chapter_id, pid),
                "start_offset": int(paragraph.get("start_offset") or 0),
                "end_offset": int(paragraph.get("end_offset") or 0),
                "start_line": int(paragraph.get("start_line") or 0),
                "end_line": int(paragraph.get("end_line") or 0),
                "content_label": item["content_label"],
                "narrative_context": {
                    "chapter_number": number,
                    "paragraph_id": pid,
                    "plot_relevance": item["plot_relevance"],
                    "participants": item["participants"],
                    "non_explicit_state_change": item["non_explicit_state_change"],
                    "classified_paragraphs": len(candidates),
                    "total_paragraphs": len(paragraphs),
                },
                "confidence": item["confidence"],
                "review_status": "unverified",
            })
            label_counts[item["content_label"]] = label_counts.get(item["content_label"], 0) + 1
        store.replace_content_index_chapter(
            book_id=book_id, snapshot_id=snapshot_id, chapter_id=chapter_id,
            chapter_number=number, source_hash=source_hash, rows=rows,
        )
        rows_total += len(rows)
        done.add(chapter_id)
        store.mark_read_state(snapshot_id, book_id, chapter_id, metadata_indexed=True)
        save_cursor()

    if should_continue is not None and not should_continue():
        store.update_task(task["task_id"], status="paused")
        return {"paused": True, "chapters_done": len(done), "chapters_total": len(selected)}

    indexed_ids = (store.content_index_chapter_ids(book_id)
                   if hasattr(store, "content_index_chapter_ids")
                   else {str(c["chapter_id"]) for c in chapters
                         if int(c["chapter_number"]) in store.content_index_chapters(book_id)})
    indexed = indexed_ids
    summary = {
        "chaptersTotal": len(chapters),
        "chaptersRequested": len(selected),
        "chaptersIndexed": len(indexed),
        "chaptersIndexedThisRun": len(done),
        "rows": rows_total,
        "labelCounts": label_counts,
        "skippedEmptyChapters": skipped_empty,
        "failures": failures,
        "coverageNote": (
            f"已索引 {len(indexed)}/{len(chapters)} 章；未索引章节表示尚未扫描，不代表不含相关内容。"
        ),
    }
    store.update_task(
        task["task_id"], status="completed", result=summary, finished=True,
        resume_cursor={"done_chapters": sorted(done), "rows_total": rows_total,
                       "label_counts": label_counts, "failures": failures,
                       "skipped_empty": skipped_empty},
    )
    return summary


def content_index_status(store: AdaptiveStore, book_id: int) -> dict[str, Any]:
    """内容索引覆盖状态（区分已扫描/未扫描，绝不把未扫描记为无内容）。"""

    snapshot = store.latest_snapshot(book_id)
    chapters = store.list_chapters(snapshot["id"]) if snapshot else []
    total = len(chapters)
    if hasattr(store, "content_index_chapter_ids"):
        indexed = store.content_index_chapter_ids(book_id)
    else:
        numbers = store.content_index_chapters(book_id)
        indexed = {str(c["chapter_id"]) for c in chapters if int(c["chapter_number"]) in numbers}
    rows = store.list_content_index(book_id, limit=5000)
    label_counts: dict[str, int] = {}
    for row in rows:
        label = str(row.get("content_label") or "unknown")
        label_counts[label] = label_counts.get(label, 0) + 1
    unscanned = [str(c["chapter_id"]) for c in chapters if str(c["chapter_id"]) not in indexed]
    return {
        "chapters_total": total,
        "chapters_indexed": len(indexed),
        "chapters_unscanned": len(unscanned),
        "coverage": round(len(indexed) / total, 4) if total else 0.0,
        "rows": len(rows),
        "label_counts": label_counts,
        "unscanned_note": "未扫描章节尚未建立索引，不代表其中不含任何内容。",
    }
