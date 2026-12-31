"""全局剧情略读（PLOT_SKIM / PLOT_GAP_REVIEW / STAGE_SUMMARY）。

目标：对当前已发布内容生成宏观粗纲所需的剧情事件卡；
不要求逐章细节、不要求结局、不猜测未发布剧情、不做全文精读。
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from typing import Any, Callable

from app.services.adaptive import sampling
from app.services import run_log
from app.services.adaptive.store import AdaptiveStore

# 露骨内容粗筛：默认不再跳过（成人向小说里荤戏常推进关系/剧情），
# 仅在 plot_skimming.skip_explicit_passages=true 时替换为跳过标记。
_EXPLICIT_RE = re.compile(
    r"阴茎|阴道|龟头|乳头|阴道口|精液|淫水|抽插|插进|射精|高潮|呻吟|肉棒|小穴|骚穴|"
    r"阴唇|阴蒂|乳房|做爱|性交|口交|肛交|裸体|赤裸|脱光|上床|床戏|爱液|淫荡|浪叫"
)
_EVENT_CUE_RE = re.compile(
    r"死|杀|离开|决定|发现|原来|竟|身份|背叛|表白|结婚|离婚|加入|被抓|失踪|突破|晋级|"
    r"输|赢|打|救|逃|追|拒绝|答应|秘密|真相|出现|回来|失踪|昏迷|醒|死讯|继承|报仇|复仇|"
    r"告发|揭穿|承认|宣布|拒绝|答应|交易|威胁|保护|牺牲|离别|重逢"
)
_CHANGE_CUE_RE = re.compile(r"变成|成为|其实是|原来是|竟然|居然|身份|改名|失忆|黑化|觉醒|晋升|被废|继承|掌权|失去")
_TIME_CUE_RE = re.compile(r"次日|第二天|三天后|数日后|几个月后|半年后|一年后|多年后|来到|回到|抵达|离开|前往|清晨|傍晚|深夜")

_MAX_MATERIAL_CHARS = 3600


def is_explicit_paragraph(text: str) -> bool:
    return bool(_EXPLICIT_RE.search(text or ""))


def select_skim_material(chapter: dict[str, Any], *, density: str, config: dict[str, Any],
                         paragraphs: list[dict[str, Any]] | None = None) -> tuple[str, int, dict[str, Any]]:
    """按读取密度从单章选取略读材料。

    返回 (带行号的材料文本, 实际读取字符数, 统计信息)。
    默认保留成人/亲密段落作为重点候选（计入 explicit_skipped 统计）；
    仅当配置 skip_explicit_passages=true 时替换为跳过标记。
    """

    plot_cfg = config.get("plot_skimming") or {}
    head_chars = int(plot_cfg.get("chapter_head_chars", 200) or 200)
    tail_chars = int(plot_cfg.get("chapter_tail_chars", 200) or 200)
    density_caps = plot_cfg.get("density_caps") or {}
    dflt_caps = {"high": 1400, "medium": 800, "low": 420}
    cap = int(density_caps.get(density, dflt_caps.get(density, 800)) or 800)
    explicit_chars = int(plot_cfg.get("explicit_paragraph_chars", 260) or 260)
    event_chars = int(plot_cfg.get("event_paragraph_chars", 220) or 220)
    normal_chars = int(plot_cfg.get("normal_paragraph_chars", 160) or 160)
    max_material_chars = int(plot_cfg.get("max_material_chars", _MAX_MATERIAL_CHARS) or _MAX_MATERIAL_CHARS)
    text = str(chapter.get("text") or "")
    start_line = int(chapter.get("start_line") or 1)
    lines = text.split("\n")
    title_line = lines[0] if lines else ""
    body_lines = lines[1:] if len(lines) > 1 else lines
    body_text = "\n".join(body_lines)
    body_offset_line = start_line + (1 if len(lines) > 1 else 0)

    stats = {"explicit_skipped": 0, "paragraphs_used": 0, "skim_chars": 0}
    pieces: list[tuple[int, str]] = []
    if title_line.strip():
        pieces.append((start_line, title_line.strip()))

    # 头尾摘要（按字符）
    head = body_text[:head_chars].strip()
    tail = body_text[-tail_chars:].strip() if len(body_text) > head_chars else ""
    if head:
        pieces.append((body_offset_line, head))
    if tail and tail != head:
        tail_start_line = body_offset_line + body_text[: len(body_text) - tail_chars].count("\n")
        pieces.append((tail_start_line, "…" + tail))

    # 段落级候选（事件/变化/时间地点线索优先，其次按密度配额取普通叙述段）
    para_list = paragraphs or []
    used_hashes: set[str] = set()
    candidate_lines: list[tuple[int, str]] = []
    normal_pool: list[tuple[int, str]] = []
    for para in para_list:
        para_text = str(para.get("text") or "")
        if len(para_text) < 8:
            continue
        text_hash = str(para.get("text_hash") or hashlib.sha1(para_text.encode("utf-8")).hexdigest())
        if text_hash in used_hashes:
            continue
        used_hashes.add(text_hash)
        line_no = int(para.get("start_line") or body_offset_line)
        if is_explicit_paragraph(para_text):
            stats["explicit_skipped"] += 1
            if bool(plot_cfg.get("skip_explicit_passages", False)):
                candidate_lines.append((line_no, "[此处含成人内容描写，已跳过]"))
                continue
            # 不跳过：露骨/亲密段落作为重点候选保留，供略读判断其剧情与关系作用
            candidate_lines.append((line_no, para_text[:explicit_chars]))
            continue
        if (_EVENT_CUE_RE.search(para_text) or _CHANGE_CUE_RE.search(para_text)
                or _TIME_CUE_RE.search(para_text)):
            candidate_lines.append((line_no, para_text[:event_chars]))
        else:
            normal_pool.append((line_no, para_text[:normal_chars]))

    budget = cap
    chosen: list[tuple[int, str]] = []
    used = len(head) + len(tail) + len(title_line)
    for line_no, para_text in candidate_lines:
        cost = len(para_text)
        if used + cost > budget and chosen:
            break
        chosen.append((line_no, para_text))
        used += cost
    for line_no, para_text in normal_pool:
        if used >= budget:
            break
        cost = len(para_text)
        if used + cost > budget:
            continue
        chosen.append((line_no, para_text))
        used += cost
    chosen.sort(key=lambda item: item[0])
    pieces.extend(chosen)
    stats["paragraphs_used"] = len(chosen)
    stats["skim_chars"] = sum(len(p) for _, p in chosen) + len(head) + len(tail)
    material = "\n".join(f"{line_no}: {value}" for line_no, value in pieces)
    if len(material) > max_material_chars:
        material = material[:max_material_chars] + "\n……（已截断）"
    return material, min(len(material), max_material_chars), stats


def batch_chapters(chapters: list[dict[str, Any]], size: int) -> list[list[dict[str, Any]]]:
    size = max(1, int(size or 8))
    return [chapters[i:i + size] for i in range(0, len(chapters), size)]


def _normalize_events(raw: dict[str, Any], *, batch: list[dict[str, Any]], snapshot_id: int,
                      book_id: int, source_hash: str, store: AdaptiveStore) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    by_number = {int(c["chapter_number"]): c for c in batch}
    by_id = {str(c["chapter_id"]): c for c in batch}
    events: list[dict[str, Any]] = []
    dropped_evidence = 0
    for index, item in enumerate((raw.get("events") or [])[:14]):
        if not isinstance(item, dict):
            continue
        summary = str(item.get("summary") or "").strip()[:240]
        if not summary:
            continue
        chapter_number = int(item.get("chapter_number") or 0)
        chapter = by_id.get(str(item.get("chapter_id") or "")) or by_number.get(chapter_number)
        if chapter is None:
            continue
        refs = []
        for excerpt in (item.get("evidence") or [])[:3]:
            excerpt = str(excerpt or "").strip()
            if not excerpt:
                continue
            match = store.verify_excerpt(snapshot_id, excerpt, chapter_id=str(chapter["chapter_id"]))
            if not match:
                dropped_evidence += 1
                continue
            refs.append(match)
        confidence = str(item.get("confidence") or "medium")
        needs_review = bool(item.get("needs_review"))
        if not refs:
            confidence = "low"
            needs_review = True
        event_id = str(uuid.uuid5(
            uuid.UUID("6f1d2c1e-9a54-5b0e-8a51-2f6f2f6e0a11"),
            f"evt:{book_id}:{source_hash}:{chapter['chapter_id']}:{index}:{hashlib.sha1(summary.encode()).hexdigest()[:8]}",
        ))
        events.append({
            "event_id": event_id,
            "chapter_id": str(chapter["chapter_id"]),
            "chapter_number": int(chapter["chapter_number"]),
            "summary": summary,
            "characters": [str(x)[:20] for x in (item.get("characters") or [])[:8]],
            "cause": str(item.get("cause") or "")[:160],
            "result": str(item.get("result") or "")[:160],
            "state_changes": [str(x)[:120] for x in (item.get("state_changes") or [])[:6]],
            "unresolved": [str(x)[:120] for x in (item.get("unresolved") or [])[:6]],
            "evidence_refs": refs,
            "confidence": confidence,
            "needs_review": needs_review,
        })
    meta = {
        "missing_context": [str(x)[:160] for x in (raw.get("missing_context") or [])[:6]],
        "needs_review": bool(raw.get("needs_review")),
        "dropped_evidence": dropped_evidence,
    }
    return events, meta


def prefetch_judgments(store: AdaptiveStore, book_id: int,
                       snapshot_id: int | None = None) -> dict[int, dict[str, Any]]:
    """读本地剧情预判（最新 PLOT_PREFETCH 任务）：{章节号: {"has_event": bool, ...}}。"""

    try:
        tasks = store.list_tasks(book_id, task_type="PLOT_PREFETCH", limit=10)
    except Exception:  # noqa: BLE001
        return {}
    for task in tasks:
        if snapshot_id is not None and task.get("snapshot_id") not in (None, snapshot_id):
            continue
        cursor = task.get("resume_cursor") or {}
        if isinstance(cursor, str):
            try:
                cursor = json.loads(cursor)
            except Exception:  # noqa: BLE001
                cursor = {}
        judged = cursor.get("judged") if isinstance(cursor, dict) else None
        if not isinstance(judged, dict) or not judged:
            continue
        out: dict[int, dict[str, Any]] = {}
        for key, value in judged.items():
            try:
                out[int(key)] = value if isinstance(value, dict) else {"has_event": True}
            except (TypeError, ValueError):
                continue
        return out
    return {}


def run_plot_skim(
    *, store: AdaptiveStore, llm: Any, book_id: int, snapshot_id: int, task: dict[str, Any],
    config: dict[str, Any], should_continue: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    plot_cfg = config.get("plot_skimming") or {}
    meta_raw = task.get("meta")
    if isinstance(meta_raw, str):
        try:
            meta_raw = json.loads(meta_raw)
        except Exception:  # noqa: BLE001
            meta_raw = {}
    payload = (meta_raw or {}).get("payload") if isinstance(meta_raw, dict) else {}
    chapter_filter: set[int] | None = None
    if isinstance(payload, dict) and isinstance(payload.get("chapter_numbers"), (list, tuple)):
        try:
            chapter_filter = {int(x) for x in payload["chapter_numbers"]}
        except (TypeError, ValueError):
            chapter_filter = None
    chapter_id_filter: set[str] | None = None
    if isinstance(payload, dict) and isinstance(payload.get("chapter_ids"), (list, tuple)):
        chapter_id_filter = {str(x) for x in payload["chapter_ids"] if str(x)} or None
    chapters = store.list_chapters(snapshot_id)
    if chapter_id_filter is not None:
        chapters = [c for c in chapters if str(c["chapter_id"]) in chapter_id_filter]
        if not chapters:
            summary = {"chaptersTotal": 0, "chaptersSkimmed": 0, "batches": 0, "events": 0,
                       "note": "没有需要补充的章节"}
            store.update_task(task["task_id"], status="completed", result=summary, finished=True)
            return summary
    elif chapter_filter is not None:
        chapters = [c for c in chapters if int(c["chapter_number"]) in chapter_filter]
        if not chapters:
            summary = {"chaptersTotal": 0, "chaptersSkimmed": 0, "batches": 0, "events": 0,
                       "note": "没有需要补充的章节"}
            store.update_task(task["task_id"], status="completed", result=summary, finished=True)
            return summary
    total = len(chapters)
    density_cfg = plot_cfg.get("phase_reading_density") or {"first_third": "high", "second_third": "medium", "final_third": "low"}
    batch_size = int(plot_cfg.get("batch_chapters", 8) or 8)
    batches = batch_chapters(chapters, batch_size)
    cursor = dict(task.get("resume_cursor") or {})
    batch_index = int(cursor.get("batch_index") or 0)
    events_total = int(cursor.get("events_total") or 0)
    skim_chars_total = int(cursor.get("skim_chars_total") or 0)
    gap_notes: list[dict[str, Any]] = list(cursor.get("gap_notes") or [])
    prefetch = prefetch_judgments(store, book_id, snapshot_id) if bool(plot_cfg.get("use_prefetch_skip", True)) else {}
    prefetch_skipped = 0
    prefetch_skipped_batches = 0
    snapshot = store.get_snapshot(snapshot_id) or {}
    source_hash = str(snapshot.get("source_hash") or "")
    states = store.read_states(snapshot_id)
    skimmed_ids = {cid for cid, st in states.items() if st.get("skimmed")}
    failed_chapters: list[dict[str, Any]] = list(cursor.get("failed_chapters") or [])

    def save_cursor() -> None:
        store.update_task(task["task_id"], resume_cursor={
            "batch_index": batch_index, "events_total": events_total,
            "skim_chars_total": skim_chars_total, "gap_notes": gap_notes,
            "failed_chapters": failed_chapters,
        }, progress={
            "phase": "skim", "batches_done": batch_index, "batches_total": len(batches),
            "chapters_skimmed": min(total, batch_index * batch_size),
            "chapters_total": total, "events": events_total,
        })
        try:
            run_log.progress(
                "adaptive",
                f"[PLOT_SKIM] 略读进度 {min(total, batch_index * batch_size)}/{total} 章 · 批 {batch_index}/{len(batches)}",
                book_id=book_id, task_id=str(task["task_id"]),
                task_type="PLOT_SKIM", phase="skim",
                batches_done=batch_index, batches_total=len(batches),
                chapters_skimmed=min(total, batch_index * batch_size),
                chapters_total=total, events=events_total,
            )
        except Exception:  # noqa: BLE001
            pass

    while batch_index < len(batches):
        if should_continue is not None and not should_continue():
            break
        batch = batches[batch_index]
        if batch and all(str(ch["chapter_id"]) in skimmed_ids for ch in batch):
            # 已略读的批次不再重做：重跑只补未分析 / 上次失败的批次
            batch_index += 1
            save_cursor()
            continue
        if chapter_filter is not None or chapter_id_filter is not None:
            # 补充模式：同批里已略读的章节跳过，只处理没做过的
            batch = [ch for ch in batch if str(ch["chapter_id"]) not in skimmed_ids]
            if not batch:
                batch_index += 1
                save_cursor()
                continue
        send_batch = batch
        if prefetch:
            send_batch = [
                ch for ch in batch
                if (prefetch.get(int(ch["chapter_number"])) or {}).get("has_event") is not False
            ]
            if len(send_batch) < len(batch):
                prefetch_skipped += len(batch) - len(send_batch)
            if not send_batch:
                prefetch_skipped_batches += 1
        materials = []
        batch_chars = 0
        for chapter in send_batch:
            phase = sampling.phase_of(int(chapter["chapter_number"]), total)
            density = str(density_cfg.get(phase, "medium"))
            paragraphs = store.list_paragraphs(snapshot_id, str(chapter["chapter_id"]))
            material, chars, _stats = select_skim_material(
                chapter, density=density, config=config, paragraphs=paragraphs)
            batch_chars += chars
            materials.append(
                f"### {chapter['chapter_id']} 第{chapter['chapter_number']}章《{chapter['chapter_title']}》"
                f"（行 {chapter['start_line']}-{chapter['end_line']}，密度 {density}）\n{material}"
            )
        range_start = int(batch[0]["chapter_number"])
        range_end = int(batch[-1]["chapter_number"])
        events: list[dict[str, Any]] = []
        meta = {"missing_context": [], "needs_review": False, "dropped_evidence": 0}
        try:
            if not send_batch:
                # 本地小模型预判整批都没有值得抽取的剧情事件：跳过这一次 API 调用
                meta["missing_context"] = [
                    f"批次 {range_start}-{range_end} 由本地剧情预判跳过（预判无事件）"]
            else:
                raw = llm.ask_json(
                    "PLOT_SKIM_EXTRACTION",
                    variables={
                        "chapter_range": f"第{range_start}—{range_end}章",
                        "range_start": range_start, "range_end": range_end,
                        "density": "mixed",
                        "material": "\n\n".join(materials)[: int(plot_cfg.get("max_material_chars", 4200) or 4200)],
                    },
                    input_range=f"ch_{range_start:04d}-{range_end:04d}",
                )
                events, meta = _normalize_events(
                    raw, batch=send_batch, snapshot_id=snapshot_id, book_id=book_id,
                    source_hash=source_hash, store=store,
                )
        except Exception as exc:  # noqa: BLE001
            meta["missing_context"] = [f"批次 {range_start}-{range_end} 模型失败：{str(exc)[:120]}"]
            meta["needs_review"] = True
            # 失败批次不写空事件、不标已略读：保留旧事件，下次重跑只补这一批
            batch_ids = {str(ch["chapter_id"]) for ch in batch}
            failed_chapters[:] = [x for x in failed_chapters
                                  if str(x.get("chapter_id")) not in batch_ids]
            for ch in batch:
                failed_chapters.append({
                    "chapter_id": str(ch["chapter_id"]),
                    "chapter_number": int(ch["chapter_number"]),
                    "task_id": str(task["task_id"]),
                    "error": str(exc)[:300],
                })
            batch_index += 1
            save_cursor()
            continue
        # 写事件库（按范围替换，幂等）；补充模式只替换本批选中的章节，不碰其它章节
        if chapter_id_filter is not None:
            store.replace_events_for_chapter_ids(
                book_id=book_id, snapshot_id=snapshot_id,
                chapter_ids=[str(ch["chapter_id"]) for ch in batch], events=events,
            )
        elif chapter_filter is not None:
            store.replace_events_for_chapters(
                book_id=book_id, snapshot_id=snapshot_id,
                chapter_numbers=[int(ch["chapter_number"]) for ch in batch], events=events,
            )
        else:
            store.replace_events_range(
                book_id=book_id, snapshot_id=snapshot_id, chapter_start=range_start,
                chapter_end=range_end, events=events,
            )
        card_events = events
        if chapter_filter is not None or chapter_id_filter is not None:
            try:
                merged = store.list_events(book_id, chapter_start=range_start,
                                           chapter_end=range_end, limit=2000)
                card_events = [{
                    "event_id": e.get("event_id"), "chapter_id": e.get("chapter_id"),
                    "chapter_number": e.get("chapter_number"), "summary": e.get("summary"),
                    "characters": e.get("characters") or [], "cause": e.get("cause") or "",
                    "result": e.get("result") or "",
                    "state_changes": e.get("state_changes") or [],
                    "unresolved": e.get("unresolved") or [],
                    "evidence_refs": e.get("evidence_refs") or [],
                    "confidence": e.get("confidence") or "medium",
                    "needs_review": bool(e.get("needs_review")),
                } for e in merged]
            except Exception:  # noqa: BLE001
                card_events = events
        card_content = {
            "chapter_range": [range_start, range_end],
            "events": [{
                "event_id": e["event_id"], "chapter_id": e["chapter_id"],
                "chapter_number": e["chapter_number"], "summary": e["summary"],
                "characters": e["characters"], "cause": e["cause"], "result": e["result"],
                "state_changes": e["state_changes"], "unresolved": e["unresolved"],
                "evidence_refs": e["evidence_refs"], "confidence": e["confidence"],
                "needs_review": e["needs_review"],
            } for e in card_events],
            "missing_context": meta["missing_context"],
            "needs_review": meta["needs_review"] or bool(events and any(e["needs_review"] for e in events)),
        }
        store.upsert_asset(
            book_id=book_id, snapshot_id=snapshot_id, asset_type="event_card",
            key=f"range_{range_start:04d}_{range_end:04d}",
            title=f"事件卡 第{range_start}—{range_end}章", content=card_content,
            scope={"kind": "range", "chapters": [range_start, range_end]},
            confidence="medium", status="provisional" if card_content["needs_review"] else "supported",
            evidence_refs=[ref for e in events for ref in e["evidence_refs"]][:12],
            revision_reason="剧情略读", source_hash=source_hash,
        )
        for chapter in batch:
            chapter_chars = sum(len(str(x)) for x in materials) // max(1, len(batch))
            store.mark_read_state(
                snapshot_id, book_id, str(chapter["chapter_id"]), skimmed=True,
                skim_chars=min(int(chapter["char_count"]), chapter_chars),
            )
            skimmed_ids.add(str(chapter["chapter_id"]))
        done_ids = {str(ch["chapter_id"]) for ch in batch}
        failed_chapters[:] = [x for x in failed_chapters
                              if str(x.get("chapter_id")) not in done_ids]
        events_total += len(events)
        skim_chars_total += batch_chars
        batch_index += 1
        save_cursor()

    if should_continue is not None and not should_continue():
        store.update_task(task["task_id"], status="paused")
        return {"paused": True, "batch_index": batch_index, "batches": len(batches),
                "events": events_total}

    # 缺口复核（可选、尽力而为）
    gaps: list[dict[str, Any]] = []
    if gap_notes or True:
        try:
            events_all = store.list_events(book_id, limit=80)
            if events_all:
                compact = [{
                    "chapter_number": e["chapter_number"], "summary": e["summary"],
                    "cause": e["cause"], "result": e["result"], "unresolved": e["unresolved"],
                } for e in events_all[:60]]
                review = llm.ask_json(
                    "PLOT_GAP_REVIEW",
                    variables={
                        "events": json.dumps(compact, ensure_ascii=False),
                        "missing_context": json.dumps(cursor.get("gap_notes") or [], ensure_ascii=False),
                        "chapter_range": f"第1—{total}章",
                    },
                    input_range="gap_review",
                )
                gaps = [g for g in (review.get("gaps") or [])[:8] if isinstance(g, dict)]
        except Exception:  # noqa: BLE001
            gaps = []

    summary = {
        "chaptersTotal": total,
        "chaptersSkimmed": min(total, batch_index * batch_size),
        "batches": len(batches),
        "events": events_total,
        "skimChars": skim_chars_total,
        "gaps": gaps,
        "prefetch": {"used": bool(prefetch), "skippedChapters": prefetch_skipped,
                     "skippedBatches": prefetch_skipped_batches},
        "target": "available_source_snapshot",
        "failedChapters": len(failed_chapters),
        "failed_chapters": failed_chapters,
    }
    store.update_task(task["task_id"], status="completed", result=summary, finished=True,
                      resume_cursor={"batch_index": batch_index, "events_total": events_total,
                                     "skim_chars_total": skim_chars_total, "gap_notes": gap_notes,
                                     "failed_chapters": failed_chapters})
    return summary


def run_plot_prefetch(
    *, store: AdaptiveStore, llm: Any, book_id: int, snapshot_id: int, task: dict[str, Any],
    config: dict[str, Any], chapter_start: int | None = None, chapter_end: int | None = None,
    should_continue: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """本地小模型剧情预判（打前站）：按批判断每章「有没有值得抽取的剧情事件」。

    只把判断写进 task.resume_cursor.judged，不写任何事件卡 / 事件库；
    后面的 PLOT_SKIM 读这份判断，跳过预判为无事件的章节，省掉 API 时间。
    """

    plot_cfg = config.get("plot_skimming") or {}
    chapters = store.list_chapters(snapshot_id)
    total = len(chapters)
    if chapter_start is not None or chapter_end is not None:
        lo = int(chapter_start or 1)
        hi = int(chapter_end or total)
        chapters = [c for c in chapters if lo <= int(c["chapter_number"]) <= hi]
    density_cfg = plot_cfg.get("phase_reading_density") or {
        "first_third": "high", "second_third": "medium", "final_third": "low"}
    batch_size = int(plot_cfg.get("batch_chapters", 8) or 8)
    batches = batch_chapters(chapters, batch_size)
    # 预判只往前看：跳过 PLOT_SKIM 已经略读过的章节（不让小模型追在 API 后面空跑）
    already_skimmed = 0
    try:
        for plot_task in store.list_tasks(book_id, task_type="PLOT_SKIM", limit=5):
            if plot_task.get("snapshot_id") not in (None, snapshot_id):
                continue
            if str(plot_task.get("status") or "") in ("pending", "running", "paused"):
                prog = plot_task.get("progress") or {}
                if isinstance(prog, str):
                    try:
                        prog = json.loads(prog)
                    except Exception:  # noqa: BLE001
                        prog = {}
                already_skimmed = int((prog or {}).get("chapters_skimmed") or 0)
                break
    except Exception:  # noqa: BLE001
        already_skimmed = 0
    if already_skimmed > 0:
        batches = [b for b in batches if int(b[-1]["chapter_number"]) > already_skimmed]
    cursor = dict(task.get("resume_cursor") or {})
    batch_index = int(cursor.get("batch_index") or 0)
    judged: dict[str, Any] = dict(cursor.get("judged") or {})
    max_material_chars = int(plot_cfg.get("max_material_chars", 4200) or 4200)
    # 预判是本地小模型读的：材料长度按它的 ctx 封顶（书里 max_material_chars 是给云端 API 的 60000）
    try:
        small_ctx = int(llm._context_for_route("small"))
    except Exception:  # noqa: BLE001
        small_ctx = 0
    if small_ctx > 0:
        max_material_chars = min(max_material_chars, max(600, small_ctx))
    # 每轮只跑几批就交回队列（让同一车道的人物更新 / 文风抽样也能轮到）
    batches_per_turn = int(plot_cfg.get("prefetch_batches_per_turn", 4) or 4)
    done_this_turn = 0

    def save_cursor() -> None:
        store.update_task(task["task_id"], resume_cursor={
            "batch_index": batch_index, "judged": judged,
        }, progress={
            "phase": "plot_prefetch", "batches_done": batch_index,
            "batches_total": len(batches), "chapters_done": len(judged),
            "chapters_total": total,
        })
        try:
            run_log.progress(
                "adaptive",
                f"[PLOT_PREFETCH] 剧情预判 {len(judged)}/{total} 章 · 批 {batch_index}/{len(batches)}",
                book_id=book_id, task_id=str(task["task_id"]),
                task_type="PLOT_PREFETCH", phase="plot_prefetch",
                batches_done=batch_index, batches_total=len(batches),
                chapters_done=len(judged), chapters_total=total,
            )
        except Exception:  # noqa: BLE001
            pass

    while batch_index < len(batches):
        if should_continue is not None and not should_continue():
            break
        batch = batches[batch_index]
        materials: list[str] = []
        for chapter in batch:
            phase = sampling.phase_of(int(chapter["chapter_number"]), total)
            density = str(density_cfg.get(phase, "medium"))
            paragraphs = store.list_paragraphs(snapshot_id, str(chapter["chapter_id"]))
            material, _chars, _stats = select_skim_material(
                chapter, density=density, config=config, paragraphs=paragraphs)
            materials.append(
                f"### {chapter['chapter_id']} 第{chapter['chapter_number']}章《{chapter['chapter_title']}》"
                f"（行 {chapter['start_line']}-{chapter['end_line']}，密度 {density}）\n{material}"
            )
        first_no = int(batch[0]["chapter_number"])
        last_no = int(batch[-1]["chapter_number"])
        raw: dict[str, Any] = {}
        try:
            raw = llm.ask_json(
                "PLOT_PREFETCH_JUDGE",
                variables={"materials": "\n\n".join(materials)[:max_material_chars]},
                input_range=f"plot_prefetch:{first_no:04d}-{last_no:04d}",
            )
        except Exception as exc:  # noqa: BLE001
            # 预判失败不当成「无事件」：这一批不留判断，后续略读照常调用 API
            try:
                run_log.progress(
                    "adaptive",
                    f"[PLOT_PREFETCH] 预判失败 第{first_no}—{last_no}章：{str(exc)[:120]}",
                    book_id=book_id, task_id=str(task["task_id"]),
                    task_type="PLOT_PREFETCH", phase="plot_prefetch",
                    batches_done=batch_index, batches_total=len(batches),
                )
            except Exception:  # noqa: BLE001
                pass
            raw = {}
        by_no: dict[int, dict[str, Any]] = {}
        for item in (raw.get("chapters") or []) if isinstance(raw, dict) else []:
            if not isinstance(item, dict):
                continue
            try:
                num = int(item.get("chapter_number") or 0)
            except (TypeError, ValueError):
                continue
            if num <= 0:
                continue
            has_event = item.get("has_event")
            if not isinstance(has_event, bool):
                has_event = str(has_event).strip().lower() not in ("false", "0", "no", "否", "无")
            by_no[num] = {
                "has_event": bool(has_event),
                "characters": [str(x)[:20] for x in (item.get("characters") or [])[:6]],
                "reason": str(item.get("reason") or "")[:80],
            }
        for chapter in batch:
            num = int(chapter["chapter_number"])
            entry = by_no.get(num)
            if entry is None:
                entry = {"has_event": True, "characters": [], "reason": "未判到，按可能有事件处理"}
            judged[str(num)] = entry
        batch_index += 1
        done_this_turn += 1
        save_cursor()
        if (batch_index < len(batches) and batches_per_turn > 0
                and done_this_turn >= batches_per_turn):
            # 交回队列，让同车道别的小模型任务先跑；下一轮接着往后预判
            store.update_task(task["task_id"], status="pending",
                              progress={"phase": "plot_prefetch", "batches_done": batch_index,
                                        "batches_total": len(batches),
                                        "chapters_done": len(judged), "chapters_total": total})
            return {"requeue": True, "reason": "yield", "batches_done": batch_index,
                    "batches_total": len(batches), "chapters_judged": len(judged)}

    if should_continue is not None and not should_continue():
        store.update_task(task["task_id"], status="paused")
        return {"paused": True, "chapters_done": len(judged), "chapters_total": total}

    no_event = [n for n, v in judged.items() if v.get("has_event") is False]
    summary = {
        "chapters_total": total, "chapters_judged": len(judged),
        "no_event_chapters": len(no_event), "batches": len(batches),
        "note": "本地剧情预判只写 task.resume_cursor.judged，不写事件卡；PLOT_SKIM 略读时跳过预判无事件的章节。",
    }
    store.update_task(task["task_id"], status="completed", result=summary, finished=True)
    return summary


def build_stage_ranges(events: list[dict[str, Any]], total_chapters: int,
                       config: dict[str, Any]) -> list[tuple[int, int]]:
    """按剧情事件分布自适应划分阶段（初始 50-100 章，不机械等分）。"""

    cfg = (config.get("plot_skimming") or {}).get("stage_initial_range") or [50, 100]
    lo, hi = int(cfg[0]), int(cfg[1])
    target = int((lo + hi) / 2)
    total = max(1, int(total_chapters))
    if total <= hi:
        return [(1, total)]
    numbers = sorted({int(e.get("chapter_number") or 0) for e in events if int(e.get("chapter_number") or 0) > 0})
    ranges: list[tuple[int, int]] = []
    start = 1
    while start <= total:
        ideal = start + target - 1
        if ideal >= total - 20:
            ranges.append((start, total))
            break
        # 在 [start+lo-1, start+hi-1] 内找最靠近 ideal 的事件间隙
        lower = start + lo - 1
        upper = min(total, start + hi - 1)
        boundary = min(max(ideal, lower), upper)
        gaps = []
        for a, b in zip(numbers, numbers[1:]):
            if lower <= a < upper and b - a > 1:
                gaps.append((abs(a - ideal), a))
        if gaps:
            boundary = min(gaps)[1]
        ranges.append((start, boundary))
        start = boundary + 1
    return ranges


def run_stage_summaries(
    *, store: AdaptiveStore, llm: Any, book_id: int, snapshot_id: int, task: dict[str, Any],
    config: dict[str, Any], should_continue: Callable[[], bool] | None = None,
) -> list[dict[str, Any]]:
    """把事件按阶段汇总（STAGE_SUMMARY），返回阶段资产列表。"""

    snapshot = store.get_snapshot(snapshot_id) or {}
    source_hash = str(snapshot.get("source_hash") or "")
    total = int(snapshot.get("total_chapters") or 0)
    events = store.list_events(book_id, limit=5000)
    ranges = build_stage_ranges(events, total, config)
    stages: list[dict[str, Any]] = []
    for start, end in ranges:
        if should_continue is not None and not should_continue():
            break
        stage_events = [e for e in events if start <= int(e["chapter_number"]) <= end]
        if not stage_events:
            continue
        compact = [{
            "chapter_number": e["chapter_number"], "chapter_id": e["chapter_id"],
            "summary": e["summary"], "characters": e["characters"], "cause": e["cause"],
            "result": e["result"], "state_changes": e["state_changes"], "unresolved": e["unresolved"],
        } for e in stage_events[:60]]
        try:
            raw = llm.ask_json(
                "STAGE_SUMMARY",
                variables={"chapter_start": start, "chapter_end": end,
                           "events": json.dumps(compact, ensure_ascii=False)},
                input_range=f"stage_{start:04d}_{end:04d}",
            )
            content = {
                "stage_name": str(raw.get("stage_name") or f"第{start}—{end}章")[:30],
                "chapter_range": [start, end],
                "stage_goal": str(raw.get("stage_goal") or "")[:160],
                "summary": str(raw.get("summary") or "")[:300],
                "key_events": [str(x)[:100] for x in (raw.get("key_events") or [])[:6]],
                "character_changes": [str(x)[:100] for x in (raw.get("character_changes") or [])[:6]],
                "unresolved": [str(x)[:100] for x in (raw.get("unresolved") or [])[:6]],
                "hook_to_next": str(raw.get("hook_to_next") or "")[:120],
                "confidence": str(raw.get("confidence") or "medium"),
            }
        except Exception as exc:  # noqa: BLE001
            content = {
                "stage_name": f"第{start}—{end}章", "chapter_range": [start, end],
                "stage_goal": "", "summary": "；".join(e["summary"] for e in stage_events[:4])[:300],
                "key_events": [e["summary"][:80] for e in stage_events[:5]],
                "character_changes": [], "unresolved": [], "hook_to_next": "",
                "confidence": "low", "degraded": True, "error": str(exc)[:160],
            }
        res = store.upsert_asset(
            book_id=book_id, snapshot_id=snapshot_id, asset_type="stage_summary",
            key=f"stage_{start:04d}_{end:04d}", title=f"阶段 {content['stage_name']}",
            content=content, scope={"kind": "range", "chapters": [start, end]},
            confidence=content.get("confidence") or "medium",
            status="provisional" if content.get("degraded") else "supported",
            revision_reason="阶段汇总", source_hash=source_hash,
        )
        stages.append({"asset_id": res["asset_id"], **content})
        # 事件卡 → 阶段汇总 依赖
        for card in store.list_assets(book_id, asset_type="event_card"):
            rng = (card.get("scope") or {}).get("chapters") or [0, 0]
            if len(rng) == 2 and rng[0] >= start and rng[1] <= end:
                store.add_dependency(book_id=book_id, source_asset_id=card["asset_id"],
                                     target_asset_id=res["asset_id"], dependency_type="summarized_by")
    return stages


def run_global_outline(
    *, store: AdaptiveStore, llm: Any, book_id: int, snapshot_id: int, task: dict[str, Any],
    config: dict[str, Any], book_title: str = "", should_continue: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """全书粗纲（当前已发布范围；不要求结局）。"""

    snapshot = store.get_snapshot(snapshot_id) or {}
    source_hash = str(snapshot.get("source_hash") or "")
    total = int(snapshot.get("total_chapters") or 0)
    stages = run_stage_summaries(store=store, llm=llm, book_id=book_id, snapshot_id=snapshot_id,
                                 task=task, config=config, should_continue=should_continue)
    characters = [{
        "name": c.get("asset_key") or c.get("title"), "content": c.get("content"),
    } for c in store.list_assets(book_id, asset_type="character_profile")][:12]
    events = store.list_events(book_id, limit=200)
    world_rules = [{"rule": r, "limit": "", "confirmed": True} for r in _collect_world_rules(events)]
    stage_payload = [{
        "name": s.get("stage_name"), "chapter_range": s.get("chapter_range"),
        "stage_goal": s.get("stage_goal"), "summary": s.get("summary"),
        "key_events": s.get("key_events"), "character_changes": s.get("character_changes"),
        "unresolved": s.get("unresolved"), "hook_to_next": s.get("hook_to_next"),
    } for s in stages][:12]
    try:
        raw = llm.ask_json(
            "GLOBAL_OUTLINE",
            variables={
                "total_chapters": total,
                "stages": json.dumps(stage_payload, ensure_ascii=False)[:7000],
                "characters": json.dumps(characters, ensure_ascii=False)[:2500],
                "world_rules": json.dumps(world_rules, ensure_ascii=False)[:1500],
                "genre_hint": book_title or "（未知）",
            },
            input_range="global_outline",
        )
        content = _normalize_global_outline(raw, total)
        status = "supported" if content.get("stages") else "provisional"
    except Exception as exc:  # noqa: BLE001
        content = _fallback_global_outline(stages, total, error=str(exc)[:200])
        status = "needs_review"
    content["coverage"] = {
        "total_chapters": total,
        "skimmed_chapters": int((task.get("progress") or {}).get("chapters_skimmed") or total),
        "note": "基于当前已发布内容的略读材料，非全文精读；未阅读部分不做推测",
    }
    res = store.upsert_asset(
        book_id=book_id, snapshot_id=snapshot_id, asset_type="global_outline",
        key="global_outline", title="全书粗纲", content=content,
        scope={"kind": "available_snapshot", "chapters": [1, total]},
        confidence="medium", status=status, revision_reason="全书粗纲生成", source_hash=source_hash,
    )
    outline_asset_id = res["asset_id"]
    for stage in stages:
        store.add_dependency(book_id=book_id, source_asset_id=stage["asset_id"],
                             target_asset_id=outline_asset_id, dependency_type="summarized_by")
    summary = {"globalOutlineAssetId": outline_asset_id, "stages": len(stages), "status": status}
    store.update_task(task["task_id"], status="completed", result=summary, finished=True)
    return summary


def _collect_world_rules(events: list[dict[str, Any]]) -> list[str]:
    rules: list[str] = []
    for ev in events:
        for change in (ev.get("state_changes") or []):
            text_value = str(change)
            if any(k in text_value for k in ("规则", "不能", "必须", "限制", "体系", "等级", "能力")):
                if text_value not in rules:
                    rules.append(text_value[:80])
    return rules[:8]


def _normalize_global_outline(raw: dict[str, Any], total: int) -> dict[str, Any]:
    def as_str(v: Any, limit: int) -> str:
        if isinstance(v, (list, tuple)):
            v = "；".join(str(x) for x in v if x)
        return str(v or "").strip()[:limit]

    def as_list(v: Any, limit: int, item_limit: int = 120) -> list[str]:
        if isinstance(v, str):
            v = [v]
        if not isinstance(v, list):
            return []
        return [str(x)[:item_limit] for x in v if x][:limit]

    stages = []
    for item in (raw.get("stages") or [])[:12]:
        if not isinstance(item, dict):
            continue
        rng = item.get("chapter_range") or [0, 0]
        try:
            lo, hi = int(rng[0]), int(rng[1])
        except (TypeError, ValueError, IndexError):
            lo, hi = 0, 0
        stages.append({
            "name": as_str(item.get("name"), 40),
            "chapter_range": [max(1, lo), min(total or hi, hi)] if hi else [0, 0],
            "summary": as_str(item.get("summary"), 300),
            "key_events": as_list(item.get("key_events"), 6),
            "state_change": as_str(item.get("state_change"), 160),
        })
    characters = []
    for item in (raw.get("main_characters") or [])[:12]:
        if isinstance(item, dict):
            characters.append({
                "name": as_str(item.get("name"), 30), "role": as_str(item.get("role"), 20),
                "identity": as_str(item.get("identity"), 120),
                "relationship": as_str(item.get("relationship"), 120),
                "arc": as_str(item.get("arc"), 120),
            })
    rules = []
    for item in (raw.get("world_rules") or [])[:10]:
        if isinstance(item, dict):
            rules.append({"rule": as_str(item.get("rule"), 140), "limit": as_str(item.get("limit"), 120),
                          "confirmed": bool(item.get("confirmed", True))})
    return {
        "genre": as_str(raw.get("genre"), 60),
        "mainline": as_str(raw.get("mainline") or raw.get("logline"), 120),
        "premise": as_str(raw.get("premise"), 200),
        "main_plot": as_str(raw.get("main_plot"), 500),
        "stages": stages,
        "main_characters": characters,
        "world_rules": rules,
        "long_term_conflicts": as_list(raw.get("long_term_conflicts"), 8),
        "unresolved": as_list(raw.get("unresolved"), 8),
        "serialization_status": as_str(raw.get("serialization_status"), 120) or f"已发布 {total} 章",
        "confirmed_facts": as_list(raw.get("confirmed_facts"), 8),
        "unconfirmed": as_list(raw.get("unconfirmed"), 6),
        "coverage_note": as_str(raw.get("coverage_note"), 160) or "基于略读材料，非全文精读",
        "degraded": False,
    }


def _fallback_global_outline(stages: list[dict[str, Any]], total: int, *, error: str = "") -> dict[str, Any]:
    return {
        "genre": "", "mainline": "", "premise": "",
        "main_plot": "；".join(s.get("summary") or "" for s in stages[:5])[:500],
        "stages": [{"name": s.get("stage_name"), "chapter_range": s.get("chapter_range"),
                    "summary": s.get("summary"), "key_events": s.get("key_events") or [],
                    "state_change": s.get("hook_to_next") or ""} for s in stages],
        "main_characters": [], "world_rules": [], "long_term_conflicts": [],
        "unresolved": [x for s in stages for x in (s.get("unresolved") or [])][:8],
        "serialization_status": f"已发布 {total} 章", "confirmed_facts": [], "unconfirmed": [],
        "coverage_note": "粗纲模型不可用，由阶段汇总直接拼装",
        "degraded": True, "error": error,
    }
