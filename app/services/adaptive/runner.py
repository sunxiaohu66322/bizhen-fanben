"""自适应拆书编排：任务 DAG + 单书串行队列 + 暂停/恢复/停止 + 进度语义汇总。

- 每个分析步骤是独立任务（ar_tasks），可单独运行、暂停、续跑；
- 同一本书同一时间只有一个串行 worker（单书互斥），不同书互不影响；
- 暂停/恢复/取消同时支持内存控制与数据库状态（CLI 在另一进程也能暂停/恢复）；
- 进度语义分开统计（原文扫描 / 剧情略读 / 实际精读比例 / 文风样本数 / 待校对等）。
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import text

from app.services.adaptive import (
    age_anchor_stage as age_anchor_stage_mod,
    adult_scene as adult_scene_mod,
    craft_scene as craft_scene_mod,
    characters as characters_mod,
    content_index as content_index_mod,
    export_pkg,
    foreshadow as foreshadow_mod,
    modes,
    outline_range as outline_range_mod,
    plot as plot_mod,
    pre_clean as pre_clean_mod,
    preprocess as preprocess_mod,
    repair as repair_mod,
    source_clean as source_clean_mod,
    style as style_mod,
    tags as tags_mod,
)
from app.services import run_log
from app.services.adaptive.llm import AdaptiveLLM
from app.services.adaptive.store import AdaptiveStore

TASK_TYPES = (
    "PREPROCESS", "AGE_ANCHOR", "PRE_CLEAN", "STYLE_SAMPLE", "PLOT_SKIM", "STAGE_SUMMARY", "GLOBAL_OUTLINE",
    "CHARACTER_UPDATE", "OUTLINE_RANGE", "CONTENT_INDEX", "ADULT_SCENE",
    "ADULT_SCENE_PREFETCH", "PLOT_PREFETCH", "CRAFT_SCENE", "TARGETED_REVIEW", "PIPELINE",
    "FORESHADOW_TRACK",
)
STEP_ALIASES = {
    "preprocess": "PREPROCESS", "pre_clean": "PRE_CLEAN", "preclean": "PRE_CLEAN",
    "pre-clean": "PRE_CLEAN", "预处理": "PRE_CLEAN",
    "age_anchor": "AGE_ANCHOR", "age-anchor": "AGE_ANCHOR", "age_anchor_stage": "AGE_ANCHOR",
    "年龄锚定器": "AGE_ANCHOR", "年龄锚定": "AGE_ANCHOR",
    "style": "STYLE_SAMPLE", "style_sample": "STYLE_SAMPLE",
    "plot": "PLOT_SKIM", "plot_skim": "PLOT_SKIM", "stage_summary": "STAGE_SUMMARY",
    "global_outline": "GLOBAL_OUTLINE", "characters": "CHARACTER_UPDATE",
    "character_update": "CHARACTER_UPDATE", "outline_range": "OUTLINE_RANGE",
    "outline": "OUTLINE_RANGE", "content_index": "CONTENT_INDEX",
    "adult_scene": "ADULT_SCENE", "adult_scenes": "ADULT_SCENE", "adult": "ADULT_SCENE",
    "adult-scene": "ADULT_SCENE",
    "adult_scene_prefetch": "ADULT_SCENE_PREFETCH",
    "plot_prefetch": "PLOT_PREFETCH",
    "craft_scene": "CRAFT_SCENE", "craft": "CRAFT_SCENE", "wenxi": "CRAFT_SCENE",
    "xingxi": "CRAFT_SCENE",
    "review": "TARGETED_REVIEW",
}
DEFAULT_FAST_STEPS = (
    "PREPROCESS", "AGE_ANCHOR", "PRE_CLEAN", "STYLE_SAMPLE", "PLOT_SKIM", "STAGE_SUMMARY", "GLOBAL_OUTLINE",
    "CHARACTER_UPDATE", "OUTLINE_RANGE", "ADULT_SCENE", "CRAFT_SCENE",
)
_ACTIVE_STATUSES = ("pending", "running", "paused")

# —— 看门狗自愈（2026-12-18）——
# 以前：任务抛错一次就 status=failed，worker 把它当已终结丢掉，整条 PIPELINE 跟着判夁停住。
# 现在：可重试错误按退避自动回到 pending；连续 MAX_TASK_RETRIES 次仍失败才保持 failed。
MAX_TASK_RETRIES = 3
RETRY_BACKOFF_SECONDS = (60, 300, 900)
STALL_SECONDS = {"api": 2100, "small": 900}
RETRYABLE_HINTS = (
    "truncated at max_tokens", "finish_reason=length",
    "LLM task", "LLM API request failed", "LLM request failed",
    "LLM response parsing failed", "LLM response validation failed",
    "LLM response does not contain a valid JSON object",
    "LLM returned a non-text response", "LLM returned an empty",
    "StorageError", "ServerError", "Timeout", "timeout", "timed out",
    "ConnectError", "ConnectTimeout", "RemoteProtocolError",
    "Connection", "connection", "ReadTimeout", "WriteError",
    "overloaded", "rate limit", "429", "502", "503", "504",
    "Ollama", "Qdrant", "watchdog", "worker",
)


def is_retryable_error(error: str | None) -> bool:
    """这条错误值不值得自动重试（超时 / 断连 / 5xx / 模型输出截断 / worker 异常）。"""

    value = str(error or "")
    if not value.strip():
        return False
    return any(hint in value for hint in RETRYABLE_HINTS)

# —— 双模型任务分派（本地优先，2026-12-31 调整）——
# 规则：需要 LLM 的步骤一律先进本地小模型车道（Gemma4-26B，128K），由本地先挑；
# 本地正在跑别的任务 / 本地车道不在线时，API 车道（DeepSeek 4.1 Flash）才自动补位接管；
# 切到纯 API 单线（双线关闭）时全部走 API 主模型。
# 每个提示词是否走本地见 llm.py 的 DEFAULT_SMALL_TASK_ROUTES（须与这里的任务类型配套）。
SMALL_LANE_STEPS = frozenset({
    "AGE_ANCHOR", "PRE_CLEAN", "STYLE_SAMPLE", "PLOT_SKIM", "STAGE_SUMMARY", "GLOBAL_OUTLINE",
    "CHARACTER_UPDATE", "OUTLINE_RANGE", "ADULT_SCENE_PREFETCH", "PLOT_PREFETCH",
    "CONTENT_INDEX", "ADULT_SCENE", "CRAFT_SCENE", "FORESHADOW_TRACK", "TARGETED_REVIEW",
})

# 数值越大越优先（两条车道一致）。年龄锚定 / 预处理是前置，必须最先；
# 之后整体文风排在最前（用户指定 Gemma4 优先），再排依赖它的分析链。
TASK_PRIORITY: dict[str, int] = {
    "PREPROCESS": 200,          # 前置：必须先切章
    "AGE_ANCHOR": 195,           # 年龄锚定器：切章之后、预处理之前（全文段落级 + 本地 Gemma4）
    "PRE_CLEAN": 190,           # 预处理：本地 Gemma4 扫描广告 + 自动切章
    "TARGETED_REVIEW": 185,      # 用户手动触发的复核：最优先
    "STYLE_SAMPLE": 180,         # 整体文风：Gemma4 优先，排在所有分析步前面
    "PLOT_SKIM": 170,            # 剧情事件：分章略读，后续大纲/人物/阶段汇总都依赖它
    "STAGE_SUMMARY": 160,
    "GLOBAL_OUTLINE": 150,
    "OUTLINE_RANGE": 140,
    "CHARACTER_UPDATE": 130,
    "ADULT_SCENE": 120,
    "CRAFT_SCENE": 110,
    "CONTENT_INDEX": 100,
    "FORESHADOW_TRACK": 90,
    "PLOT_PREFETCH": 80,
    "ADULT_SCENE_PREFETCH": 70,
}

TASK_LABELS: dict[str, str] = {
    "PREPROCESS": "原文切章",
    "AGE_ANCHOR": "年龄锚定器",
    "PRE_CLEAN": "预处理",
    "STYLE_SAMPLE": "整体文风",
    "PLOT_SKIM": "剧情事件",
    "STAGE_SUMMARY": "阶段汇总",
    "GLOBAL_OUTLINE": "全书粗纲",
    "CHARACTER_UPDATE": "人物资料",
    "OUTLINE_RANGE": "分章细纲",
    "ADULT_SCENE": "性爱戏场景",
    "ADULT_SCENE_PREFETCH": "成人场景识别预扫（本地）",
    "PLOT_PREFETCH": "剧情事件预判（本地）",
    "CRAFT_SCENE": "文戏/性爱戏写法",
    "CONTENT_INDEX": "内容索引",
    "TARGETED_REVIEW": "定向复核",
    "FORESHADOW_TRACK": "伏笔账本",
}

# 可跟随上游「部分产出」开始的步骤：不等上游整步终结，只要它已完成至少一批。
PARTIAL_DEPENDS: dict[str, tuple[str, ...]] = {
    "CHARACTER_UPDATE": ("PLOT_SKIM",),
}


def partial_dep_ready(task: dict[str, Any]) -> bool:
    """上游仍在跑但已有可用产出（例如 PLOT_SKIM 已完成至少一批事件卡）。"""

    progress = task.get("progress") or {}
    if isinstance(progress, str):
        try:
            progress = json.loads(progress)
        except Exception:  # noqa: BLE001
            progress = {}
    if not isinstance(progress, dict):
        return False
    try:
        return int(progress.get("batches_done") or 0) >= 1
    except (TypeError, ValueError):
        return False


# 同一流水线子任务的前置依赖（按类型）：依赖未终结前不派发。
# 如流水线里没有该依赖任务（智能补齐只补缺的步骤），则直接放行。
STEP_DEPENDS: dict[str, tuple[str, ...]] = {
    "AGE_ANCHOR": ("PREPROCESS",),
    "PRE_CLEAN": ("PREPROCESS", "AGE_ANCHOR"),
    # AGE_ANCHOR / PRE_CLEAN 会新建快照；同一条流水线里若包含它们，所有下游步骤都必须等它们跑完，
    # 否则会拿旧快照出成果（导出只认最新快照 → 包内大面积为空）。
    "STYLE_SAMPLE": ("PREPROCESS", "AGE_ANCHOR", "PRE_CLEAN"),
    "PLOT_SKIM": ("PREPROCESS", "AGE_ANCHOR", "PRE_CLEAN"),
    "STAGE_SUMMARY": ("PREPROCESS", "AGE_ANCHOR", "PRE_CLEAN", "PLOT_SKIM"),
    "GLOBAL_OUTLINE": ("PREPROCESS", "AGE_ANCHOR", "PRE_CLEAN", "STAGE_SUMMARY"),
    "CHARACTER_UPDATE": ("PREPROCESS", "AGE_ANCHOR", "PRE_CLEAN", "PLOT_SKIM"),
    "OUTLINE_RANGE": ("PREPROCESS", "AGE_ANCHOR", "PRE_CLEAN", "PLOT_SKIM"),
    "ADULT_SCENE": ("PREPROCESS", "AGE_ANCHOR", "PRE_CLEAN"),
    "ADULT_SCENE_PREFETCH": ("PREPROCESS", "AGE_ANCHOR", "PRE_CLEAN"),
    "PLOT_PREFETCH": ("PREPROCESS", "AGE_ANCHOR", "PRE_CLEAN"),
    "CRAFT_SCENE": ("PREPROCESS", "AGE_ANCHOR", "PRE_CLEAN"),
    "CONTENT_INDEX": ("PREPROCESS", "AGE_ANCHOR", "PRE_CLEAN"),
    "FORESHADOW_TRACK": ("PREPROCESS", "AGE_ANCHOR", "PRE_CLEAN", "OUTLINE_RANGE"),
}


def task_lane(task_type: str) -> str:
    """步骤级车道：small = 本地小模型可独立完成，api = 主模型。"""
    return "small" if str(task_type) in SMALL_LANE_STEPS else "api"


def task_priority(task_type: str) -> int:
    return int(TASK_PRIORITY.get(str(task_type), 50))


def task_label(task_type: str) -> str:
    return str(TASK_LABELS.get(str(task_type), task_type))


# ------------------------------------------------------------------ helpers
def book_row(store: AdaptiveStore, book_id: int) -> dict[str, Any]:
    with store.engine.connect() as connection:
        row = connection.execute(
            text("select * from books where id = :b"), {"b": book_id}
        ).mappings().first()
    if row is None:
        raise ValueError(f"book not found: {book_id}")
    return dict(row)


def resolve_source_path(book: dict[str, Any], override: str | None = None) -> Path:
    candidates: list[str] = []
    for value in (override, book.get("converted_path"), book.get("source_path")):
        if value and str(value) not in candidates:
            candidates.append(str(value))
    for candidate in candidates:
        path = Path(candidate)
        if path.is_file():
            return path
    raise FileNotFoundError(
        "source text file not found; tried: " + ", ".join(candidates or ["(none)"])
    )


def preprocess_book(store: AdaptiveStore, book_id: int, *, source_path: str | None = None,
                    force: bool = False) -> dict[str, Any]:
    """确定性源文预处理：切章 + 段落索引 + 行号/偏移 + source_hash + 重复章节候选。"""

    book = book_row(store, book_id)
    path = resolve_source_path(book, source_path)
    # 原文切章只做确定性索引：年龄锚定器已拆成独立阶段 AGE_ANCHOR
    # （顺序：PREPROCESS 原文切章 → AGE_ANCHOR 年龄锚定器 → PRE_CLEAN 预处理）
    raw_text = preprocess_mod.read_source_text(path)
    cleaning = {"enabled": False, "status": "deferred_to_AGE_ANCHOR"}
    records = preprocess_mod.build_from_text(raw_text)
    source_hash = str(records["source_hash"])
    existing = store.snapshot_by_hash(book_id, source_hash)
    snapshot = store.get_or_create_snapshot(
        book_id=book_id, source_hash=source_hash, source_path=str(path),
        total_chapters=int(records["total_chapters"]),
        total_chars=int(records["total_chars"]),
        total_lines=int(records["total_lines"]),
        publication_status="unknown",
        meta={
            "book_title": str(book.get("title") or ""),
            "duplicate_candidates": records.get("duplicate_candidates") or [],
            "cleaning": cleaning,
            "preprocessed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        },
    )
    snapshot_id = int(snapshot["id"])
    current_count = len(store.list_chapters(snapshot_id))
    replaced = 0
    if force or existing is None or current_count != int(records["total_chapters"]):
        replaced = store.replace_chapters(snapshot_id, book_id, records["chapters"])
    scanned = store.mark_all_scanned(snapshot_id, book_id)
    return {
        "snapshot_id": snapshot_id,
        "source_hash": source_hash,
        "source_path": str(path),
        "total_chapters": int(records["total_chapters"]),
        "total_chars": int(records["total_chars"]),
        "total_lines": int(records["total_lines"]),
        "duplicate_candidates": records.get("duplicate_candidates") or [],
        "chapters_replaced": replaced,
        "scanned_marked": scanned,
        "reused_existing_snapshot": existing is not None and not force,
        "line_base": 1,
        "cleaning": cleaning,
        "note": "原文已完成确定性索引（切章/段落/行号/偏移）；年龄锚定与广告清理由 AGE_ANCHOR / PRE_CLEAN 阶段执行。",
    }


def ensure_snapshot(store: AdaptiveStore, book_id: int, *, source_path: str | None = None,
                    force: bool = False) -> dict[str, Any]:
    snapshot = store.latest_snapshot(book_id)
    if snapshot is not None and not force and int(snapshot.get("total_chapters") or 0) > 0:
        return snapshot
    preprocess_book(store, book_id, source_path=source_path, force=force)
    snapshot = store.latest_snapshot(book_id)
    if snapshot is None:
        raise RuntimeError("preprocess did not produce a snapshot")
    return snapshot


def task_payload(task: dict[str, Any]) -> dict[str, Any]:
    meta = task.get("meta")
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except Exception:  # noqa: BLE001
            meta = {}
    if not isinstance(meta, dict):
        meta = {}
    payload = meta.get("payload")
    return payload if isinstance(payload, dict) else {}


def task_meta(task: dict[str, Any]) -> dict[str, Any]:
    meta = task.get("meta")
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except Exception:  # noqa: BLE001
            meta = {}
    return meta if isinstance(meta, dict) else {}


# ------------------------------------------------------------------ execute
def execute_task(
    store: AdaptiveStore, settings: Any, task_id: str, *,
    payload: dict[str, Any] | None = None,
    should_continue: Callable[[], bool] | None = None,
    llm_client: Any = None, model_id: str = "",
    runner: Any = None, lane: str = "",
) -> dict[str, Any]:
    """同步执行一个任务（API worker / CLI 共用）；失败不抛出，返回结构化状态。"""

    task = store.get_task(task_id)
    if task is None:
        return {"status": "failed", "task_id": task_id, "error": "task not found"}
    if task.get("status") in ("cancelled", "completed"):
        return {"status": str(task.get("status")), "task_id": task_id,
                "result": task.get("result") or {}}
    payload = payload if payload is not None else task_payload(task)
    book_id = int(task["book_id"])
    task_type = str(task["task_type"])
    store.update_task(task_id, status="running", error="")
    task = store.get_task(task_id) or task

    _started = time.monotonic()

    def _progress(message: str, **detail: Any) -> None:
        try:
            run_log.progress(
                "adaptive", message, book_id=book_id, task_id=task_id,
                task_type=task_type, **detail,
            )
        except Exception:  # noqa: BLE001 - 日志失败不影响主流程
            pass

    _progress(f"[{task_type}] 任务开始", phase="start")

    def paused() -> bool:
        return should_continue is not None and not should_continue()

    try:
        if task_type == "PREPROCESS":
            result = preprocess_book(store, book_id, source_path=payload.get("source_path"),
                                     force=bool(payload.get("force")))
            store.update_task(task_id, snapshot_id=result["snapshot_id"], status="completed",
                              result=result, finished=True)
            _progress(f"[{task_type}] 任务完成", phase="completed",
                      chapters_total=result.get("total_chapters"),
                      elapsed_seconds=round(time.monotonic() - _started, 2))
            return {"status": "completed", "task_id": task_id, "result": result}

        if task_type == "AGE_ANCHOR":
            book = book_row(store, book_id)
            path = resolve_source_path(book, payload.get("source_path"))
            result = age_anchor_stage_mod.run_age_anchor_stage(
                store=store, settings=settings, book_id=book_id, source_path=path,
                task_id=task_id, should_continue=should_continue,
            )
            if isinstance(result, dict) and result.get("paused"):
                store.update_task(task_id, status="paused", result=result)
                return {"status": "paused", "task_id": task_id, "result": result}
            store.update_task(task_id, snapshot_id=result.get("snapshot_id"), status="completed",
                              result=result, finished=True)
            if str((result or {}).get("status") or "") == "done":
                try:
                    tags_mod.mark_tag(store, book_id, tags_mod.AGE_ANCHOR_DONE,
                                      source="age_anchor_stage")
                except Exception:  # noqa: BLE001 - 打标签失败不影响锚定结果
                    pass
            _progress(f"[{task_type}] 任务完成", phase="completed",
                      changes=result.get("changes"),
                      total_chapters=result.get("total_chapters"),
                      elapsed_seconds=round(time.monotonic() - _started, 2))
            return {"status": "completed", "task_id": task_id, "result": result}

        if task_type == "PRE_CLEAN":
            book = book_row(store, book_id)
            path = resolve_source_path(book, payload.get("source_path"))
            result = pre_clean_mod.run_pre_clean(
                store=store, settings=settings, book_id=book_id, source_path=path,
                task_id=task_id, should_continue=should_continue,
            )
            if isinstance(result, dict) and result.get("paused"):
                store.update_task(task_id, status="paused", result=result)
                return {"status": "paused", "task_id": task_id, "result": result}
            store.update_task(task_id, snapshot_id=result.get("snapshot_id"), status="completed",
                              result=result, finished=True)
            _progress(f"[{task_type}] 任务完成", phase="completed",
                      ad_lines_removed=result.get("ad_lines_removed"),
                      total_chapters=result.get("total_chapters"),
                      elapsed_seconds=round(time.monotonic() - _started, 2))
            return {"status": "completed", "task_id": task_id, "result": result}

        config = store.resolve_config(book_id, payload.get("config"))
        snapshot = ensure_snapshot(store, book_id, source_path=payload.get("source_path"))
        snapshot_id = int(snapshot["id"])
        source_hash = str(snapshot.get("source_hash") or "")
        if task.get("snapshot_id") != snapshot_id:
            store.update_task(task_id, snapshot_id=snapshot_id)
        llm = AdaptiveLLM(
            store=store, settings=settings, client=llm_client, book_id=book_id,
            task_id=task_id, task_type=task_type, config=config,
            source_hash=source_hash, model_id=model_id,
            runner=runner, lane=lane,
        )
        try:
            if task_type == "STYLE_SAMPLE":
                result = style_mod.run_style_sample(
                    store=store, llm=llm, book_id=book_id, snapshot_id=snapshot_id,
                    task=task, config=config, should_continue=should_continue)
            elif task_type == "PLOT_SKIM":
                result = plot_mod.run_plot_skim(
                    store=store, llm=llm, book_id=book_id, snapshot_id=snapshot_id,
                    task=task, config=config, should_continue=should_continue)
            elif task_type == "STAGE_SUMMARY":
                stages = plot_mod.run_stage_summaries(
                    store=store, llm=llm, book_id=book_id, snapshot_id=snapshot_id,
                    task=task, config=config, should_continue=should_continue)
                result = {"stages": len(stages),
                          "assets": [s.get("asset_id") for s in stages if isinstance(s, dict)]}
                if not paused():
                    store.update_task(task_id, status="completed", result=result, finished=True)
                else:
                    store.update_task(task_id, status="paused", result=result)
                    return {"status": "paused", "task_id": task_id, "result": result}
            elif task_type == "GLOBAL_OUTLINE":
                book = book_row(store, book_id)
                result = plot_mod.run_global_outline(
                    store=store, llm=llm, book_id=book_id, snapshot_id=snapshot_id,
                    task=task, config=config, book_title=str(book.get("title") or ""),
                    should_continue=should_continue)
            elif task_type == "CHARACTER_UPDATE":
                result = characters_mod.run_character_update(
                    store=store, llm=llm, book_id=book_id, snapshot_id=snapshot_id,
                    task=task, config=config,
                    chapter_start=payload.get("chapter_start"), chapter_end=payload.get("chapter_end"),
                    names=payload.get("names"), should_continue=should_continue,
                    follow_plot=bool(getattr(settings, "adaptive_dual_lane_enabled", False)))
            elif task_type == "OUTLINE_RANGE":
                default_range = (config.get("outline") or {}).get("default_range") or [1, 50]
                start = payload.get("chapter_start", default_range[0])
                end = payload.get("chapter_end", default_range[1])
                result = outline_range_mod.run_outline_range(
                    store=store, llm=llm, book_id=book_id, snapshot_id=snapshot_id,
                    task=task, config=config, chapter_start=int(start), chapter_end=int(end),
                    chapter_numbers=payload.get("chapter_numbers"),
                    chapter_ids=payload.get("chapter_ids"),
                    should_continue=should_continue)
            elif task_type == "CONTENT_INDEX":
                result = content_index_mod.run_content_index(
                    store=store, llm=llm, book_id=book_id, snapshot_id=snapshot_id,
                    task=task, config=config,
                    chapter_start=payload.get("chapter_start"), chapter_end=payload.get("chapter_end"),
                    should_continue=should_continue)
            elif task_type == "ADULT_SCENE":
                result = adult_scene_mod.run_adult_scene_analysis(
                    store=store, llm=llm, book_id=book_id, snapshot_id=snapshot_id,
                    task=task, config=config,
                    chapter_start=payload.get("chapter_start"), chapter_end=payload.get("chapter_end"),
                    chapter_numbers=payload.get("chapter_numbers"),
                    chapter_ids=payload.get("chapter_ids"),
                    should_continue=should_continue)
            elif task_type == "ADULT_SCENE_PREFETCH":
                result = adult_scene_mod.run_adult_scene_detect_prefetch(
                    store=store, llm=llm, book_id=book_id, snapshot_id=snapshot_id,
                    task=task, config=config,
                    chapter_start=payload.get("chapter_start"), chapter_end=payload.get("chapter_end"),
                    should_continue=should_continue)
            elif task_type == "PLOT_PREFETCH":
                result = plot_mod.run_plot_prefetch(
                    store=store, llm=llm, book_id=book_id, snapshot_id=snapshot_id,
                    task=task, config=config,
                    chapter_start=payload.get("chapter_start"), chapter_end=payload.get("chapter_end"),
                    should_continue=should_continue)
            elif task_type == "FORESHADOW_TRACK":
                result = foreshadow_mod.run_foreshadow_track(
                    store=store, llm=llm, book_id=book_id, snapshot_id=snapshot_id,
                    task=task, config=config,
                    chapter_start=payload.get("chapter_start"), chapter_end=payload.get("chapter_end"),
                    should_continue=should_continue)
            elif task_type == "CRAFT_SCENE":
                result = craft_scene_mod.run_craft_scene_analysis(
                    store=store, llm=llm, book_id=book_id, snapshot_id=snapshot_id,
                    task=task, config=config,
                    chapter_start=payload.get("chapter_start"), chapter_end=payload.get("chapter_end"),
                    chapter_numbers=payload.get("chapter_numbers"),
                    chapter_ids=payload.get("chapter_ids"),
                    should_continue=should_continue)
            elif task_type == "TARGETED_REVIEW":
                review_payload = dict(payload)
                review_id = review_payload.pop("review_id", None)
                instruction = str(review_payload.pop("instruction", "") or "")
                if not review_id and not instruction:
                    raise ValueError("TARGETED_REVIEW requires instruction or review_id")
                outcome = repair_mod.run_review(
                    store=store, llm=llm, book_id=book_id, snapshot_id=snapshot_id,
                    config=config, instruction=instruction,
                    locator=review_payload.get("locator"),
                    target_assets=review_payload.get("target_assets"),
                    user_claim=str(review_payload.get("user_claim") or ""),
                    feedback_type=str(review_payload.get("feedback_type") or ""),
                    review_scope=review_payload.get("review_scope"),
                    auto_expand=review_payload.get("auto_expand"),
                    propagate_changes=review_payload.get("propagate_changes"),
                    apply_mode=review_payload.get("apply_mode"),
                    priority=str(review_payload.get("priority") or "normal"),
                    review_id=review_id, should_continue=should_continue,
                )
                if outcome.get("status") == "paused":
                    store.update_task(task_id, status="paused", result=outcome)
                    return {"status": "paused", "task_id": task_id, "result": outcome}
                store.update_task(task_id, status="completed", result=outcome, finished=True)
                return {"status": "completed", "task_id": task_id, "result": outcome}
            else:
                raise ValueError(f"unknown adaptive task type: {task_type}")
        finally:
            llm.close()

        if isinstance(result, dict) and result.get("paused"):
            store.update_task(task_id, status="paused", result=result)
            return {"status": "paused", "task_id": task_id, "result": result}
        if isinstance(result, dict) and result.get("requeue"):
            # 跟着上游走的小模型任务：本轮处理完但上游还在跑 → 回到 pending 等下一批
            store.update_task(task_id, status="pending", result=result, finished=False)
            _progress(f"[{task_type}] 交回队列等下一批", phase="requeue",
                      detail=str(result.get("reason") or ""))
            return {"status": "pending", "task_id": task_id, "result": result, "requeue": True}
        if paused():
            store.update_task(task_id, status="paused", result=result)
            return {"status": "paused", "task_id": task_id, "result": result}
        current = store.get_task(task_id) or {}
        if current.get("status") == "running":
            store.update_task(task_id, status="completed", result=result, finished=True)
        _progress(f"[{task_type}] 任务完成", phase="completed",
                  elapsed_seconds=round(time.monotonic() - _started, 2),
                  chapters_done=(current.get("progress") or {}).get("chapters_done")
                  if isinstance(current.get("progress"), dict) else None,
                  chapters_total=(current.get("progress") or {}).get("chapters_total")
                  if isinstance(current.get("progress"), dict) else None)
        return {"status": "completed", "task_id": task_id, "result": result}
    except Exception as exc:  # noqa: BLE001
        store.update_task(task_id, status="failed", error=str(exc)[:500], finished=True)
        _progress(f"[{task_type}] 任务失败：{str(exc)[:120]}", phase="failed",
                  elapsed_seconds=round(time.monotonic() - _started, 2),
                  error_type=type(exc).__name__, error=str(exc)[:300])
        return {"status": "failed", "task_id": task_id, "error": str(exc)[:500]}


# ------------------------------------------------------------------ runner
class AdaptiveRunner:
    """单进程内任务队列：每本书一个串行 worker；支持暂停/恢复/取消与流水线父任务。"""

    def __init__(self, store: AdaptiveStore, settings: Any) -> None:
        self.store = store
        self.settings = settings
        self._lock = threading.RLock()
        self._queues: dict[int, list[dict[str, Any]]] = {}
        self._workers: dict[int, threading.Thread] = {}
        self._lane_workers: dict[tuple[int, str], threading.Thread] = {}
        self._dual_enabled = bool(getattr(settings, "adaptive_dual_lane_enabled", False))
        self._paused: set[str] = set()
        self._cancelled: set[str] = set()
        self._client_factory: Callable[[], Any] | None = None
        # 自动接管用：正在本地小模型上跑的 8010 任务数 + 本进程内的本地调用实例
        self._small_active = 0
        self._active_small_llms: set[Any] = set()
        self._small_busy_probe_at = 0.0
        self._small_busy_probe_value = False

    def apply_settings(self, settings: Any) -> bool:
        """运行中切换 provider / 双线模式：保留队列，只切换 worker 形态与后续任务配置。"""
        preempt = False
        with self._lock:
            self.settings = settings
            desired = bool(getattr(settings, "adaptive_dual_lane_enabled", False))
            changed = desired != self._dual_enabled
            self._dual_enabled = desired
            if changed:
                books = (
                    set(self._queues.keys())
                    | set(self._workers.keys())
                    | {book_id for book_id, _lane in self._lane_workers.keys()}
                )
                for book_id in books:
                    if desired:
                        self._ensure_worker(book_id)
                    else:
                        lane_alive = any(
                            thread.is_alive()
                            for (bid, _lane), thread in self._lane_workers.items()
                            if bid == book_id
                        )
                        if not lane_alive:
                            self._ensure_worker(book_id)
                if not desired:
                    preempt = True
        if preempt:
            # 切到纯 API / 本地主模型：立刻停止本地小模型上的在途任务，后续调用由主模型接管
            self._preempt_small_llms()
        return changed

    def register_small_llm(self, llm: Any) -> None:
        with self._lock:
            self._active_small_llms.add(llm)

    def unregister_small_llm(self, llm: Any) -> None:
        with self._lock:
            self._active_small_llms.discard(llm)

    def _preempt_small_llms(self) -> None:
        with self._lock:
            llms = list(self._active_small_llms)
        for llm in llms:
            try:
                llm.preempt_local()
            except Exception:  # noqa: BLE001
                pass

    def _small_backend_busy(self) -> bool:
        """本地小模型是否正在处理别的请求（含 8010 之外的任务）；短缓存，失败按忙处理。"""
        now = time.time()
        if now - self._small_busy_probe_at < 1.5:
            return self._small_busy_probe_value
        busy = False
        try:
            import httpx

            base = str(getattr(self.settings, "llm_small_base_url", "") or "").rstrip("/")
            root = base[:-3] if base.endswith("/v1") else base
            if root:
                resp = httpx.get(f"{root}/v1/status", timeout=0.6)
                if resp.status_code < 400:
                    data = resp.json() if resp.content else {}
                    activity = data.get("activity") or {}
                    if int(activity.get("in_flight") or 0) > 0 or int(activity.get("queued_requests") or 0) > 0:
                        busy = True
                    for slot in data.get("slots") or []:
                        if not isinstance(slot, dict):
                            continue
                        if slot.get("is_processing") or int(slot.get("queued_requests") or 0) > 0:
                            busy = True
                            break
                elif resp.status_code == 404:
                    busy = False   # 非 PolyStrata（例如 Ollama）没有 /v1/status：不误判为忙
                else:
                    busy = True
        except Exception:  # noqa: BLE001
            busy = True
        self._small_busy_probe_at = time.time()
        self._small_busy_probe_value = busy
        return busy

    # ---------------------------------------------------------- task mgmt
    def create_task(self, book_id: int, task_type: str, *, payload: dict[str, Any] | None = None,
                    snapshot_id: int | None = None, target_range: dict[str, Any] | None = None,
                    priority: int = 0, meta_extra: dict[str, Any] | None = None) -> dict[str, Any]:
        task_type = STEP_ALIASES.get(task_type.lower(), task_type.upper())
        if task_type not in TASK_TYPES:
            raise ValueError(f"unknown task type: {task_type}")
        config = self.store.resolve_config(book_id, (payload or {}).get("config"))
        meta = {"payload": payload or {}}
        meta.update(meta_extra or {})
        return self.store.create_task(
            book_id=book_id, snapshot_id=snapshot_id, task_type=task_type,
            reading_mode=str(config.get("reading_mode") or "adaptive_fast"),
            target_range=target_range or {},
            priority=int(priority or task_priority(task_type)), meta=meta,
        )

    def submit_task(self, book_id: int, task_type: str, *, payload: dict[str, Any] | None = None,
                    snapshot_id: int | None = None, target_range: dict[str, Any] | None = None,
                    priority: int = 0) -> dict[str, Any]:
        task = self.create_task(book_id, task_type, payload=payload, snapshot_id=snapshot_id,
                                target_range=target_range, priority=priority)
        self._enqueue(book_id, {"task_id": task["task_id"], "task_type": task["task_type"],
                                "pipeline_task_id": None, "payload": payload or {}})
        return task

    def _enqueue(self, book_id: int, item: dict[str, Any]) -> None:
        with self._lock:
            self._queues.setdefault(book_id, []).append(item)
            self._ensure_worker(book_id)

    def enqueue_task_record(self, book_id: int, task_id: str, task_type: str,
                            payload: dict[str, Any] | None = None) -> None:
        task = self.store.get_task(task_id) or {}
        meta = task_meta(task)
        parent = str(meta.get("pipeline_task_id") or "") or None
        self._enqueue(book_id, {"task_id": task_id, "task_type": task_type,
                                "pipeline_task_id": parent, "payload": payload or {}})

    def enqueue_pipeline(self, book_id: int, *, steps: list[str] | None = None,
                         config: dict[str, Any] | None = None,
                         ranges: list[list[int]] | None = None,
                         include_content_index: bool = False,
                         include_adult_scene: bool = False,
                         include_craft_scene: bool = False) -> dict[str, Any]:
        """快速拆书流水线：拆成独立子任务串行执行，父任务记录整体进度。

        成人场景 / 文戏与性爱戏作为独立子任务加入；显式传入 steps 时尊重调用方列表，
        仅当 include_* 为真且缺少时追加；默认步骤集合在 include_* 为假时移除对应步骤。
        """

        default_steps = steps is None
        resolved_steps = [STEP_ALIASES.get(s.lower(), s.upper())
                          for s in (steps or DEFAULT_FAST_STEPS)]
        if include_adult_scene and "ADULT_SCENE" not in resolved_steps:
            resolved_steps.append("ADULT_SCENE")
        if not include_adult_scene and default_steps and "ADULT_SCENE" in resolved_steps:
            resolved_steps = [s for s in resolved_steps if s != "ADULT_SCENE"]
        if include_craft_scene and "CRAFT_SCENE" not in resolved_steps:
            resolved_steps.append("CRAFT_SCENE")
        if not include_craft_scene and default_steps and "CRAFT_SCENE" in resolved_steps:
            resolved_steps = [s for s in resolved_steps if s != "CRAFT_SCENE"]
        if include_content_index and "CONTENT_INDEX" not in resolved_steps:
            resolved_steps.append("CONTENT_INDEX")
        if "OUTLINE_RANGE" in resolved_steps and not ranges:
            cfg = self.store.resolve_config(book_id, config)
            default_range = (cfg.get("outline") or {}).get("default_range") or [1, 50]
            ranges = [default_range]
        parent = self.store.create_task(
            book_id=book_id, snapshot_id=None, task_type="PIPELINE",
            reading_mode=str((config or {}).get("reading_mode") or "adaptive_fast"),
            target_range={"ranges": ranges or []}, priority=0,
            meta={"payload": {"config": config or {}, "ranges": ranges or [], "steps": resolved_steps},
                  "steps": resolved_steps, "children": []},
        )
        parent_id = str(parent["task_id"])
        children: list[str] = []
        queue_items: list[dict[str, Any]] = []
        for step in resolved_steps:
            payload: dict[str, Any] = {"config": config or {}}
            if step == "OUTLINE_RANGE":
                for rng in (ranges or [[1, 50]]):
                    child_payload = dict(payload)
                    child_payload["chapter_start"] = int(rng[0])
                    child_payload["chapter_end"] = int(rng[1])
                    child = self.create_task(
                        book_id, step, payload=child_payload,
                        target_range={"chapters": [int(rng[0]), int(rng[1])]},
                        meta_extra={"pipeline_task_id": parent_id},
                    )
                    children.append(str(child["task_id"]))
                    queue_items.append({"task_id": str(child["task_id"]), "task_type": step,
                                        "pipeline_task_id": parent_id, "payload": child_payload})
                continue
            child = self.create_task(book_id, step, payload=payload,
                                     meta_extra={"pipeline_task_id": parent_id})
            children.append(str(child["task_id"]))
            queue_items.append({"task_id": str(child["task_id"]), "task_type": step,
                                "pipeline_task_id": parent_id, "payload": payload})
        parent_meta = task_meta(parent)
        parent_meta["children"] = children
        self.store.update_task(parent_id, meta=parent_meta, status="pending",
                               progress={"done": 0, "total": len(children), "steps": resolved_steps})
        with self._lock:
            self._queues.setdefault(book_id, []).extend(queue_items)
            self._ensure_worker(book_id)
        if self._dual_enabled and include_adult_scene:
            try:
                existing = self.store.list_tasks(book_id, task_type="ADULT_SCENE_PREFETCH", limit=30)
                active = [t for t in existing if str(t.get("status") or "") in ("pending", "running")]
                if not active:
                    self.submit_task(book_id, "ADULT_SCENE_PREFETCH", payload={"config": config or {}})
            except Exception:  # noqa: BLE001
                pass
        if self._dual_enabled and "PLOT_SKIM" in resolved_steps:
            try:
                existing = self.store.list_tasks(book_id, task_type="PLOT_PREFETCH", limit=30)
                active = [t for t in existing if str(t.get("status") or "") in ("pending", "running")]
                if not active:
                    self.submit_task(book_id, "PLOT_PREFETCH", payload={"config": config or {}})
            except Exception:  # noqa: BLE001
                pass
        return {"pipeline_task_id": parent_id, "child_task_ids": children,
                "steps": resolved_steps, "ranges": ranges or [],
                "status": "queued"}

    # ----------------------------------------------------------- controls
    def pause_task(self, task_id: str) -> dict[str, Any] | None:
        task = self.store.get_task(task_id)
        if task is None:
            return None
        if task.get("status") in ("pending", "running"):
            self._paused.add(task_id)
            self.store.update_task(task_id, status="paused")
        return self.store.get_task(task_id)

    def resume_task(self, task_id: str) -> dict[str, Any] | None:
        task = self.store.get_task(task_id)
        if task is None:
            return None
        self._paused.discard(task_id)
        self._cancelled.discard(task_id)
        if task.get("status") == "paused":
            self.store.update_task(task_id, status="pending")
            # 进程重启后内存队列是空的：只改 pending 没人跑 → 放回队列
            self._enqueue_pending(book_id=int(task["book_id"]), task=task)
        return self.store.get_task(task_id)

    def cancel_task(self, task_id: str) -> dict[str, Any] | None:
        task = self.store.get_task(task_id)
        if task is None:
            return None
        self._cancelled.add(task_id)
        self._paused.discard(task_id)
        if task.get("status") in _ACTIVE_STATUSES:
            self.store.update_task(task_id, status="cancelled", finished=True)
        return self.store.get_task(task_id)

    def pause_book(self, book_id: int) -> dict[str, Any]:
        paused: list[str] = []
        for status in ("pending", "running"):
            for task in self.store.list_tasks(book_id, status=status, limit=200):
                self._paused.add(str(task["task_id"]))
                self.store.update_task(str(task["task_id"]), status="paused")
                paused.append(str(task["task_id"]))
        return {"book_id": book_id, "paused_tasks": paused}

    def _enqueue_pending(self, book_id: int, *, task: dict[str, Any]) -> None:
        """把还没在内存队列里的任务放回队列（重启之后 resume 用：只改 DB 状态不会有人跑）。"""

        tid = str(task.get("task_id") or "")
        ttype = str(task.get("task_type") or "")
        if not tid or not ttype or ttype == "PIPELINE":
            return
        with self._lock:
            for queue in self._queues.values():
                if any(str(item.get("task_id") or "") == tid for item in queue):
                    return
        meta = task_meta(task)
        payload = meta.get("payload") if isinstance(meta, dict) else {}
        if not isinstance(payload, dict):
            payload = {}
        self.enqueue_task_record(book_id, tid, ttype, payload)

    def resume_book(self, book_id: int) -> dict[str, Any]:
        resumed: list[str] = []
        for task in self.store.list_tasks(book_id, status="paused", limit=200):
            tid = str(task["task_id"])
            self._paused.discard(tid)
            self._cancelled.discard(tid)
            self.store.update_task(tid, status="pending")
            resumed.append(tid)
            self._enqueue_pending(book_id=book_id, task=task)
        if resumed:
            self._ensure_worker(book_id)
        return {"book_id": book_id, "resumed_tasks": resumed}

    def stop_book(self, book_id: int) -> dict[str, Any]:
        cancelled: list[str] = []
        for status in _ACTIVE_STATUSES:
            for task in self.store.list_tasks(book_id, status=status, limit=200):
                tid = str(task["task_id"])
                self._cancelled.add(tid)
                self._paused.discard(tid)
                self.store.update_task(tid, status="cancelled", finished=True)
                cancelled.append(tid)
        return {"book_id": book_id, "cancelled_tasks": cancelled}

    # ------------------------------------------------------------- worker
    def _ensure_worker(self, book_id: int) -> None:
        with self._lock:
            if self._dual_enabled:
                for lane in ("api", "small"):
                    key = (book_id, lane)
                    worker = self._lane_workers.get(key)
                    if worker is not None and worker.is_alive():
                        continue
                    worker = threading.Thread(
                        target=self._lane_worker, args=(book_id, lane), daemon=True,
                        name=f"adaptive-worker-book-{book_id}-{lane}",
                    )
                    self._lane_workers[key] = worker
                    worker.start()
                return
            worker = self._workers.get(book_id)
            if worker is not None and worker.is_alive():
                return
            worker = threading.Thread(
                target=self._worker, args=(book_id,), daemon=True,
                name=f"adaptive-worker-book-{book_id}",
            )
            self._workers[book_id] = worker
            worker.start()

    def _should_continue(self, task_id: str) -> bool:
        """任务是否应继续执行：只被暂停/取消/失败阻断；已完成状态不应再触发暂停。"""

        if task_id in self._cancelled or task_id in self._paused:
            return False
        task = self.store.get_task(task_id)
        if task is None:
            return False
        return str(task.get("status") or "") not in ("paused", "cancelled", "failed")

    def _worker(self, book_id: int) -> None:
        """单本书的串行 worker：整段包 try/except —— store/updater 抛异常不许让线程静默死亡。"""

        while True:
            try:
                with self._lock:
                    if self._dual_enabled:
                        self._workers.pop(book_id, None)
                        return
                    queue = self._queues.get(book_id) or []
                    job = None
                    for item in list(queue):
                        task = self.store.get_task(item["task_id"])
                        if task is None or task.get("status") in ("cancelled", "completed", "failed"):
                            queue.remove(item)
                            continue
                        if task.get("status") == "paused":
                            continue
                        job = item
                        break
                    if job is None:
                        if not queue:
                            self._queues.pop(book_id, None)
                            self._workers.pop(book_id, None)
                            return
                        time.sleep(0.4)
                        continue
                    queue.remove(job)
                status = self._run_job(book_id, job, lane="api")
                if status == "requeued":
                    with self._lock:
                        job = dict(job)
                        job["not_before"] = time.time() + self._requeue_delay(job)
                        self._queues.setdefault(book_id, []).append(job)
                    time.sleep(0.05)
                    continue
                with self._lock:
                    if status == "paused":
                        self._queues.setdefault(book_id, []).insert(0, job)
                    else:
                        try:
                            self._update_parent(book_id, job)
                        except Exception as exc:  # noqa: BLE001 - 父任务更新失败不许杀 worker
                            self._log_worker_error(book_id, job, "update_parent", exc)
            except Exception as exc:  # noqa: BLE001 - worker 不许静默死亡
                try:
                    self._log_worker_error(book_id, None, "worker", exc)
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(1.0)

    # ---------------------------------------------------- dual-lane worker
    @staticmethod
    def _task_lane(task_type: str) -> str:
        return task_lane(task_type)

    def _task_parent_id(self, job: dict[str, Any]) -> str:
        pid = str(job.get("pipeline_task_id") or "")
        if pid:
            return pid
        task = self.store.get_task(str(job.get("task_id") or "")) or {}
        return str(task_meta(task).get("pipeline_task_id") or "")

    def _pipeline_deps_ready(self, book_id: int, job: dict[str, Any]) -> bool:
        """流水线内按类型的前置依赖是否已终结；无依赖子任务（补缺场景）直接放行。"""
        ttype = str(job.get("task_type") or "")
        parent_id = self._task_parent_id(job)
        if not parent_id:
            return True
        parent = self.store.get_task(parent_id)
        if not parent:
            return True
        meta = task_meta(parent)
        children = [str(c) for c in (meta.get("children") or [])]
        siblings: list[dict[str, Any]] = []
        for cid in children:
            if cid == str(job.get("task_id") or ""):
                continue
            child = self.store.get_task(cid)
            if child:
                siblings.append(child)
        partial = PARTIAL_DEPENDS.get(ttype, ())
        for dep in STEP_DEPENDS.get(ttype, ()):
            dep_tasks = [c for c in siblings if str(c.get("task_type") or "") == dep]
            if not dep_tasks:
                continue
            if all(str(c.get("status") or "") in ("completed", "failed", "cancelled")
                   for c in dep_tasks):
                continue
            # 部分依赖：上游还没跑完，但只要已有可用产出（如 PLOT_SKIM 第一批事件卡）就放行
            if dep in partial and any(partial_dep_ready(c) for c in dep_tasks):
                continue
            return False
        return True

    def _lane_worker(self, book_id: int, lane: str) -> None:
        """双模型 worker：优先本车道任务；本地模型忙/不在时 API 自动接管小模型任务。"""
        while True:
            try:
                job: dict[str, Any] | None = None
                with self._lock:
                    if not self._dual_enabled:
                        self._lane_workers.pop((book_id, lane), None)
                        other_alive = any(
                            t.is_alive()
                            for (bid, _other_lane), t in self._lane_workers.items()
                            if bid == book_id
                        )
                        if not other_alive:
                            self._ensure_worker(book_id)
                        return
                    queue = self._queues.get(book_id) or []
                    for item in list(queue):
                        t = self.store.get_task(item["task_id"])
                        if t is None or t.get("status") in ("cancelled", "completed", "failed"):
                            try:
                                queue.remove(item)
                            except ValueError:
                                pass
                    if not queue:
                        self._queues.pop(book_id, None)
                        self._lane_workers.pop((book_id, lane), None)
                        return
                    candidates: list[tuple[tuple[int, int], dict[str, Any]]] = []
                    steal_candidates: list[tuple[tuple[int, int], dict[str, Any]]] = []
                    lane_pending = False
                    now_mono = time.time()
                    for idx, item in enumerate(queue):
                        task = self.store.get_task(item["task_id"]) or {}
                        st = str(task.get("status") or "")
                        preferred = self._task_lane(item["task_type"])
                        if st == "paused":
                            if lane == "api" or preferred == "small":
                                lane_pending = True
                            continue
                        if float(item.get("not_before") or 0) > now_mono:
                            # 回队列等下一批的任务：到点之前让别的任务先跑
                            if lane == "api" or preferred == "small":
                                lane_pending = True
                            continue
                        if not self._pipeline_deps_ready(book_id, item):
                            if lane == "api" or preferred == "small":
                                lane_pending = True
                            continue
                        pr = task_priority(item["task_type"])
                        if preferred == lane:
                            lane_pending = True
                            key = (-pr, idx)
                            candidates.append((key, item))
                        elif lane == "api" and preferred == "small":
                            lane_pending = True
                            steal_candidates.append(((-pr, idx), item))
                    if candidates:
                        candidates.sort(key=lambda pair: pair[0])
                        job = candidates[0][1]
                        queue.remove(job)
                    elif lane == "api" and steal_candidates:
                        small_worker = self._lane_workers.get((book_id, "small"))
                        small_worker_alive = bool(small_worker is not None and small_worker.is_alive())
                        local_busy = self._small_active > 0 or self._small_backend_busy()
                        # 本地优先：只有本地正在忙（或本地车道不在线）时 API 才接手；
                        # 本地空闲时把任务留给 Gemma4，不提前抢走。
                        if local_busy or not small_worker_alive:
                            steal_candidates.sort(key=lambda pair: pair[0])
                            job = dict(steal_candidates[0][1])
                            queue.remove(steal_candidates[0][1])
                            job["auto_steal"] = True
                    if job is None and not lane_pending:
                        self._lane_workers.pop((book_id, lane), None)
                        return
                if job is None:
                    time.sleep(0.4)
                    continue
                if lane == "small":
                    with self._lock:
                        self._small_active += 1
                try:
                    status = self._run_job(book_id, job, lane=lane)
                finally:
                    if lane == "small":
                        with self._lock:
                            self._small_active = max(0, self._small_active - 1)
                if status == "requeued":
                    # 回队列的小模型任务：记 not_before，到点之前把车道让给别的任务
                    with self._lock:
                        job = dict(job)
                        job["not_before"] = time.time() + self._requeue_delay(job)
                        self._queues.setdefault(book_id, []).append(job)
                        try:
                            self._update_parent(book_id, job)
                        except Exception as exc:  # noqa: BLE001
                            self._log_worker_error(book_id, job, "update_parent", exc)
                    time.sleep(0.05)
                    continue
                with self._lock:
                    if status == "paused":
                        self._queues.setdefault(book_id, []).insert(0, job)
                    else:
                        try:
                            self._update_parent(book_id, job)
                        except Exception as exc:  # noqa: BLE001
                            self._log_worker_error(book_id, job, "update_parent", exc)
                time.sleep(0.05)
            except Exception as exc:  # noqa: BLE001
                try:
                    self._log_worker_error(book_id, None, f"worker-{lane}", exc)
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(1.0)

    def _log_worker_error(self, book_id: int, job: dict[str, Any] | None,
                          stage: str, exc: BaseException) -> None:
        """worker 异常落进 run_logs（stage='adaptive'），并让任务不挂死在 running。"""

        import traceback
        task_id = str((job or {}).get("task_id") or "")
        message = f"[worker] {stage} 异常：{type(exc).__name__}: {str(exc)[:200]}"
        try:
            from app.services import run_log
            run_log.progress(
                "adaptive", message, book_id=book_id, task_id=task_id,
                phase=stage, error_type=type(exc).__name__,
                error=str(exc)[:300], traceback=traceback.format_exc()[-800:],
            )
        except Exception:  # noqa: BLE001
            pass
        # 任务卡在 running 且线程已死 → 标成 failed，让下次能重试
        if task_id:
            try:
                task = self.store.get_task(task_id)
                if task and str(task.get("status") or "") == "running":
                    self.store.update_task(task_id, status="failed",
                                           error=f"worker 异常：{str(exc)[:300]}", finished=True)
            except Exception:  # noqa: BLE001
                pass

    # -------------------------------------------------- watchdog 自愈
    def _retry_state(self, task: dict[str, Any]) -> dict[str, Any]:
        state = task_meta(task).get("retry")
        return state if isinstance(state, dict) else {}

    def _retry_count(self, task: dict[str, Any]) -> int:
        try:
            return int(self._retry_state(task).get("count") or 0)
        except (TypeError, ValueError):
            return 0

    def _retry_pending(self, task: dict[str, Any]) -> bool:
        """失败但还有重试预算（等退避或马上重排）的叶子任务。"""

        if str(task.get("status") or "") != "failed":
            return False
        if str(task.get("task_type") or "") == "PIPELINE":
            return False
        if not is_retryable_error(task.get("error")):
            return False
        return self._retry_count(task) < MAX_TASK_RETRIES

    def _reset_parent(self, task: dict[str, Any]) -> None:
        """子任务要重试 → 把之前判死 finished 的 PIPELINE 父任务翻回 running。"""

        parent_id = str(task_meta(task).get("pipeline_task_id") or "")
        if not parent_id:
            return
        parent = self.store.get_task(parent_id)
        if parent is None or str(parent.get("status") or "") != "failed":
            return
        self.store.update_task(parent_id, status="running", finished=False, error="")

    def retry_failed_tasks(self, *, force: bool = False,
                           lanes: set[str] | None = None) -> dict[str, Any]:
        """看门狗：failed 且可重试的叶子任务按退避重排回 pending（force=True 立即重排）。"""

        requeued: list[str] = []
        waiting = 0
        exhausted = 0
        skipped = 0
        try:
            with self.store.engine.connect() as connection:
                rows = connection.execute(
                    text("select task_id, book_id, task_type, error, meta, finished_at "
                         "from ar_tasks where status = 'failed' and task_type <> 'PIPELINE' "
                         "and finished_at is not null "
                         "and finished_at > now() - interval '3 days' "
                         "order by finished_at")
                ).mappings().all()
            now = time.time()
            for row in rows:
                task = dict(row)
                tid = str(task.get("task_id") or "")
                book_id = int(task.get("book_id") or 0)
                if not tid or not book_id:
                    continue
                ttype = str(task.get("task_type") or "")
                if lanes and task_lane(ttype) not in lanes:
                    continue
                meta = task_meta(task)
                state = meta.get("retry") if isinstance(meta.get("retry"), dict) else {}
                count = self._retry_count(task)
                error = str(task.get("error") or "")
                if not is_retryable_error(error):
                    if not state.get("permanent"):
                        meta["retry"] = {**state, "permanent": True, "reason": error[:200]}
                        try:
                            self.store.update_task(tid, meta=meta)
                        except Exception:  # noqa: BLE001
                            pass
                    skipped += 1
                    continue
                if count >= MAX_TASK_RETRIES:
                    if not state.get("exhausted"):
                        meta["retry"] = {**state, "exhausted": True, "reason": error[:200]}
                        try:
                            self.store.update_task(tid, meta=meta)
                        except Exception:  # noqa: BLE001
                            pass
                        try:
                            run_log.progress(
                                "adaptive",
                                f"[watchdog] 重试 {MAX_TASK_RETRIES} 次仍失败，停止重试：{error[:120]}",
                                book_id=book_id, task_id=tid, task_type=ttype,
                                phase="watchdog_exhausted", error=error[:300],
                            )
                        except Exception:  # noqa: BLE001
                            pass
                    exhausted += 1
                    continue
                delay = RETRY_BACKOFF_SECONDS[min(count, len(RETRY_BACKOFF_SECONDS) - 1)]
                age = 0.0
                try:
                    failed_at = task.get("finished_at")
                    if failed_at is not None:
                        age = now - float(failed_at.timestamp())
                except Exception:  # noqa: BLE001
                    age = 0.0
                if not force and age < delay:
                    waiting += 1
                    continue
                meta["retry"] = {**state, "count": count + 1, "delay": delay,
                                 "last_error": error[:200], "requeued_at": int(now)}
                self.store.update_task(tid, status="pending", error="", meta=meta, finished=False)
                self._reset_parent(task)
                try:
                    self.enqueue_task_record(book_id, tid, ttype, meta.get("payload") or {})
                except Exception:  # noqa: BLE001
                    pass
                requeued.append(tid)
                try:
                    run_log.progress(
                        "adaptive",
                        f"[watchdog] 失败自动重试 {count + 1}/{MAX_TASK_RETRIES}：{error[:100]}",
                        book_id=book_id, task_id=tid, task_type=ttype,
                        phase="watchdog_retry", retry_count=count + 1, error=error[:300],
                    )
                except Exception:  # noqa: BLE001
                    pass
        except Exception as exc:  # noqa: BLE001
            try:
                run_log.progress(
                    "adaptive",
                    f"[watchdog] 重试巡检异常：{type(exc).__name__}: {str(exc)[:200]}",
                    phase="watchdog",
                )
            except Exception:  # noqa: BLE001
                pass
        if requeued or exhausted or waiting:
            try:
                run_log.progress(
                    "adaptive",
                    f"[watchdog] 重试巡检：重排 {len(requeued)} · 退避中 {waiting} · 用尽 {exhausted} · 不重试 {skipped}",
                    phase="watchdog_summary",
                )
            except Exception:  # noqa: BLE001
                pass
        return {"requeued": requeued, "waiting": waiting, "exhausted": exhausted,
                "skipped": skipped}

    def recover_stalled_tasks(self) -> dict[str, Any]:
        """看门狗：running 但进度日志长时间不动的任务 → 判卡死（failed），随后走重试。"""

        from datetime import datetime, timezone

        stalled: list[str] = []
        try:
            with self.store.engine.connect() as connection:
                rows = connection.execute(
                    text("select t.task_id, t.book_id, t.task_type, t.meta, t.updated_at, "
                         "  (select max(l.created_at) from run_logs l where l.stage = 'adaptive' "
                         "   and l.detail ->> 'task_id' = t.task_id) as last_log "
                         "from ar_tasks t where t.status = 'running'")
                ).mappings().all()
            now = datetime.now(timezone.utc)
            for row in rows:
                tid = str(row.get("task_id") or "")
                ttype = str(row.get("task_type") or "")
                if ttype == "PIPELINE":
                    # 父任务自己不写进度日志（日志挂在干活的子任务上）→ 不参与卡死判定，
                    # 否则会把正在正常跑长批次的流水线连坐判死（2026-12-19 实测 book 14 被误判）
                    continue
                row_meta = task_meta(dict(row))
                lane = str(row_meta.get("executed_by") or task_lane(ttype))
                limit = int(STALL_SECONDS.get(lane, 2100))
                marks = [m for m in (row.get("last_log"), row.get("updated_at")) if m is not None]
                if not marks:
                    continue
                try:
                    age = (now - max(marks)).total_seconds()
                except Exception:  # noqa: BLE001
                    continue
                if age < limit:
                    continue
                task = dict(row)
                meta = task_meta(task)
                state = meta.get("retry") if isinstance(meta.get("retry"), dict) else {}
                meta["retry"] = {**state, "stalled": True}
                error = (f"watchdog: 进度日志 {int(age // 60)} 分钟未更新"
                         f"（>{int(limit // 60)} 分钟），判定卡死")
                self.store.update_task(tid, status="failed", error=error[:500],
                                       meta=meta, finished=True)
                stalled.append(tid)
                try:
                    run_log.progress(
                        "adaptive", f"[watchdog] {error[:120]}",
                        book_id=int(row.get("book_id") or 0), task_id=tid, task_type=ttype,
                        phase="watchdog_stall", age_seconds=int(age),
                    )
                except Exception:  # noqa: BLE001
                    pass
        except Exception as exc:  # noqa: BLE001
            try:
                run_log.progress(
                    "adaptive",
                    f"[watchdog] 卡死巡检异常：{type(exc).__name__}: {str(exc)[:200]}",
                    phase="watchdog",
                )
            except Exception:  # noqa: BLE001
                pass
        return {"stalled": stalled}

    def recover_idle_workers(self) -> dict[str, Any]:
        """巡检：任务表里有 pending/running 但该书的 worker 线程已死 → 重启 worker（保活）。"""

        recovered_books: list[int] = []
        try:
            with self._lock:
                if self._dual_enabled:
                    watched = sorted(set(self._queues.keys()) |
                                     {b for b, _ in self._lane_workers.keys()})
                else:
                    watched = sorted(self._queues.keys() | self._workers.keys())
            for book_id in watched:
                if self._dual_enabled:
                    with self._lock:
                        missing_lanes = [
                            lane for lane in ("api", "small")
                            if not ((self._lane_workers.get((book_id, lane)) or None)
                                    is not None
                                    and self._lane_workers[(book_id, lane)].is_alive())
                        ]
                    if not missing_lanes:
                        continue
                    # 只有该车道队列里确有未终结任务时才重起，避免空车道线程空转
                    queue = self._queues.get(book_id) or []
                    need_restart = any(
                        missing == "api" or task_lane(item["task_type"]) == "small"
                        for missing in missing_lanes for item in queue
                    )
                    if not need_restart:
                        continue
                    has_queued = True
                else:
                    worker = self._workers.get(book_id)
                    if worker is not None and worker.is_alive():
                        continue
                    has_queued = bool(self._queues.get(book_id))
                tasks = self.store.list_tasks(book_id, status="pending", limit=1) + \
                    self.store.list_tasks(book_id, status="running", limit=1)
                if has_queued or tasks:
                    self._ensure_worker(book_id)
                    recovered_books.append(book_id)
        except Exception as exc:  # noqa: BLE001
            try:
                from app.services import run_log
                run_log.progress("adaptive", f"[worker] 巡检异常：{type(exc).__name__}: {str(exc)[:200]}", phase="recover")
            except Exception:  # noqa: BLE001
                pass
        return {"recovered_books": recovered_books}

    def wake_small_lane(self) -> dict[str, Any]:
        """把数据库里 pending 的本地小模型任务补贴回内存队列，并确保小车道 worker 在跑。

        用于「启动/预热本地小模型」按钮：预热不应只占显存，还要把可派发的小车道任务接起来。
        2026-12-18：failed 的小车道任务也在这里捞回来重试（否则点了预热什么也不动）。
        """
        retried: dict[str, Any] = {}
        try:
            retried = self.retry_failed_tasks(force=True, lanes={"small"})
        except Exception:  # noqa: BLE001
            retried = {}
        rows = []
        try:
            with self.store.engine.connect() as connection:
                rows = connection.execute(
                    text("select task_id, book_id, task_type, meta from ar_tasks "
                         "where status = 'pending' order by created_at")
                ).mappings().all()
        except Exception:  # noqa: BLE001
            rows = []
        with self._lock:
            queued = set()
            for queue in self._queues.values():
                for item in queue:
                    queued.add(str(item.get("task_id") or ""))
        added: list[str] = []
        small_books: set[int] = set()
        pending_small = 0
        for row in rows:
            ttype = str(row.get("task_type") or "")
            if ttype == "PIPELINE" or task_lane(ttype) != "small":
                continue
            pending_small += 1
            tid = str(row.get("task_id") or "")
            bid = int(row.get("book_id") or 0)
            if not tid or not bid:
                continue
            small_books.add(bid)
            if tid in queued:
                continue
            meta = row.get("meta")
            if isinstance(meta, str):
                try:
                    meta = json.loads(meta or "{}")
                except Exception:  # noqa: BLE001
                    meta = {}
            self.enqueue_task_record(bid, tid, ttype, (meta or {}).get("payload") or {})
            queued.add(tid)
            added.append(tid)
        with self._lock:
            books = set(self._queues.keys()) | small_books
            for bid in books:
                self._ensure_worker(bid)
        return {"added": len(added), "pending_small": pending_small,
                "books": sorted(small_books), "retried": retried}

    def start_watchdog(self) -> None:
        """每 30 秒跑一次 recover_idle_workers()，防止 worker 线程静默死亡后「看起来在跑、其实啥也不动」。"""

        import threading as _threading
        if getattr(self, "_watchdog", None) is not None and self._watchdog.is_alive():
            return
        def _loop() -> None:
            while True:
                # 顺序：卡死判定 → 失败重试 → 线程死了重启（任何一步不许把巡检循环打死）
                try:
                    self.recover_stalled_tasks()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    self.retry_failed_tasks()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    self.recover_idle_workers()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    threading.Event().wait(30.0)
                except Exception:  # noqa: BLE001
                    pass
        wd = _threading.Thread(target=_loop, daemon=True, name="adaptive-watchdog")
        self._watchdog = wd
        wd.start()

    def _requeue_delay(self, job: dict[str, Any]) -> float:
        """回队列的任务多久以后再看：让同一车道别的小模型任务先跑一轮。"""

        task = self.store.get_task(str(job.get("task_id") or "")) or {}
        result = task.get("result") or {}
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except Exception:  # noqa: BLE001
                result = {}
        reason = str((result or {}).get("reason") or "")
        if reason == "yield":
            return 2.0          # 预判让路：很快回来接着往后预判
        return 6.0               # 等上游下一批（人物更新 / 等在跑的任务）

    def _run_job(self, book_id: int, job: dict[str, Any], lane: str = "") -> str:
        task_id = str(job["task_id"])
        task = self.store.get_task(task_id)
        if task is None:
            return "done"
        if task.get("status") == "cancelled":
            return "done"
        payload = job.get("payload") or task_payload(task)
        task_type = str(task.get("task_type") or "")
        preferred = task_lane(task_type)
        in_dual = bool(self._dual_enabled)
        if in_dual:
            run_lane = str(lane or "api")
            executed_by = run_lane
            llm_lane = run_lane
        else:
            # 单线模式一律主模型；显示仍按原步骤车道，避免面板出现未知车道
            run_lane = "api"
            executed_by = preferred
            llm_lane = "api"
        try:
            meta = task_meta(task)
            meta["executed_by"] = executed_by
            meta["preferred_lane"] = preferred
            if bool(job.get("auto_steal")) and in_dual:
                meta["auto_steal"] = True
            else:
                meta.pop("auto_steal", None)
            self.store.update_task(task_id, meta=meta)
        except Exception:  # noqa: BLE001
            pass
        client = self._client_factory() if self._client_factory is not None else None
        result = execute_task(
            self.store, self.settings, task_id, payload=payload,
            should_continue=lambda: self._should_continue(task_id),
            llm_client=client, runner=self, lane=llm_lane,
        )
        # 取消与暂停共用 should_continue()=False：任务函数收尾时会把状态写成 paused，
        # 这里按 _cancelled 再纠正一次，避免「停止」后任务又变回 paused（看起来停不下来）。
        if task_id in self._cancelled:
            self.store.update_task(task_id, status="cancelled", finished=True)
            return "done"
        if isinstance(result, dict) and result.get("requeue"):
            return "requeued"
        return str(result.get("status") or "done")

    def _update_parent(self, book_id: int, job: dict[str, Any]) -> None:
        parent_id = job.get("pipeline_task_id")
        if not parent_id:
            return
        parent = self.store.get_task(str(parent_id))
        if parent is None:
            return
        meta = task_meta(parent)
        children = [str(c) for c in (meta.get("children") or [])]
        statuses = []
        retry_pending = 0
        for cid in children:
            child = self.store.get_task(cid) or {}
            statuses.append(str(child.get("status") or "unknown"))
            if self._retry_pending(child):
                retry_pending += 1
        done = sum(1 for s in statuses if s in ("completed", "failed", "cancelled"))
        failed = sum(1 for s in statuses if s == "failed")
        cancelled = sum(1 for s in statuses if s == "cancelled")
        paused = sum(1 for s in statuses if s == "paused")
        steps = meta.get("steps") or []
        current_index = min(done, len(children) - 1) if children else 0
        progress = {
            "done": done, "total": len(children), "failed": failed, "cancelled": cancelled,
            "paused": paused, "steps": steps,
            "current_step": steps[current_index] if steps and current_index < len(steps) else "",
            "child_statuses": statuses,
        }
        try:
            run_log.progress(
                "adaptive", f"[PIPELINE] 流水线进度 {done}/{len(children)} · 当前 {steps[current_index] if steps and current_index < len(steps) else '-'}",
                book_id=int(book_id), task_id=str(parent_id),
                task_type="PIPELINE", phase="pipeline",
                done=done, total=len(children), failed=failed, cancelled=cancelled,
                paused=paused, current_step=progress.get("current_step"),
                child_statuses=statuses,
            )
        except Exception:  # noqa: BLE001
            pass
        current_parent = self.store.get_task(str(parent_id)) or {}
        current_parent_status = str(current_parent.get("status") or "")
        if current_parent_status in ("cancelled", "paused"):
            # 父任务已取消/已暂停：只更新进度，绝不把状态回写成 running/completed。
            self.store.update_task(str(parent_id), progress=progress)
            return
        if done >= len(children):
            if cancelled == len(children):
                final = "cancelled"
            elif failed > 0 and retry_pending > 0:
                final = "running"   # 还有子任务等退避重试，父任务不许判死
            elif failed > 0:
                final = "failed"
            elif cancelled > 0 and done == cancelled:
                final = "cancelled"
            else:
                final = "completed"
            if final == "running":
                self.store.update_task(str(parent_id), status="running", progress=progress)
            else:
                self.store.update_task(str(parent_id), status=final, progress=progress, finished=True)
                if final == "completed":
                    try:
                        tags_mod.mark_tag(self.store, int(book_id),
                                          tags_mod.ANALYZE_ALL_DONE, source="pipeline")
                    except Exception:  # noqa: BLE001 - 打标签失败不影响流水线结算
                        pass
        elif paused and done + paused >= len(children):
            self.store.update_task(str(parent_id), status="paused", progress=progress)
        else:
            self.store.update_task(str(parent_id), status="running", progress=progress)


# ------------------------------------------------------------------ status
def status_snapshot(store: AdaptiveStore, book_id: int, settings: Any = None) -> dict[str, Any]:
    """书籍自适应状态：进度语义 + 任务 + 复核 + 导出 + 配置。"""

    snapshot = store.latest_snapshot(book_id)
    coverage = export_pkg.coverage_snapshot(store, book_id, int(snapshot["id"]) if snapshot else None)
    config = store.resolve_config(book_id)
    tasks = store.list_tasks(book_id, limit=30)
    for task in tasks:
        if isinstance(task.get("result"), str):
            try:
                task["result"] = json.loads(task["result"])
            except Exception:  # noqa: BLE001
                pass
    reviews = store.list_reviews(book_id, limit=20)
    for review in reviews:
        if isinstance(review.get("result"), str):
            try:
                review["result"] = json.loads(review["result"])
            except Exception:  # noqa: BLE001
                pass
    latest_exports = {}
    for mode in ("initial", "incremental", "correction"):
        item = store.latest_export(book_id, mode)
        if item:
            latest_exports[mode] = {
                "export_id": item["export_id"], "path": item["path"],
                "created_at": str(item["created_at"]), "manifest": item.get("manifest") or {},
            }
    assets = store.list_assets(book_id, include_inactive=True, limit=5000)
    by_type: dict[str, int] = {}
    by_status: dict[str, int] = {}
    for asset in assets:
        by_type[str(asset.get("asset_type"))] = by_type.get(str(asset.get("asset_type")), 0) + 1
        by_status[str(asset.get("status"))] = by_status.get(str(asset.get("status")), 0) + 1
    consistency_asset = next((a for a in assets if a.get("asset_type") == "consistency_report"), None)
    consistency = (consistency_asset or {}).get("content") or {}
    if isinstance(consistency, str):
        try:
            consistency = json.loads(consistency)
        except Exception:  # noqa: BLE001
            consistency = {}
    return {
        "book_id": book_id,
        "snapshot": {
            "id": snapshot["id"], "source_hash": snapshot["source_hash"],
            "source_path": snapshot["source_path"],
            "total_chapters": snapshot["total_chapters"], "total_chars": snapshot["total_chars"],
            "total_lines": snapshot["total_lines"],
            "imported_at": str(snapshot.get("imported_at") or ""),
        } if snapshot else None,
        "reading_mode": config.get("reading_mode"),
        "mode_spec": modes.mode_spec(str(config.get("reading_mode") or "adaptive_fast")),
        "config": config,
        "progress": coverage,
        "tasks": tasks,
        "reviews": reviews,
        "assets": {"by_type": by_type, "by_status": by_status, "total": len(assets)},
        "outline_ranges": outline_range_mod.outline_ranges(store, book_id),
        "content_index": content_index_mod.content_index_status(store, book_id),
        "adult_scene": adult_scene_mod.adult_scene_status(store, book_id),
        "craft_scene": craft_scene_mod.craft_scene_status(store, book_id),
        "consistency": {
            "findings": len(consistency.get("findings") or []),
            "severity_counts": consistency.get("severity_counts") or {},
            "summary": consistency.get("summary") or "",
            "checked_at": str((consistency_asset or {}).get("updated_at") or ""),
        },
        "exports": latest_exports,
        "legacy_exports": export_pkg.legacy_exports(store, settings, book_id) if settings is not None else [],
    }
