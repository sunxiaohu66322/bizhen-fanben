"""自适应抽样拆书 + 定向复核修正 API（/api/v1/...）与页面（/adaptive）。"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from fastapi.responses import FileResponse

from app.api.dependencies import get_app_settings, get_repository
from app.config import Settings
from app.prompts.adaptive import library as prompt_library
from app.services.adaptive import (
    adult_scene as adult_scene_mod,
    consistency as consistency_mod,
    content_index as content_index_mod,
    export_pkg,
    legacy_reuse as legacy_reuse_mod,
    locator as locator_mod,
    modes,
    outline_range as outline_range_mod,
    repair as repair_mod,
    runner as runner_mod,
)
from app.services.adaptive.store import AdaptiveStore

router = APIRouter(tags=["adaptive"])
page_router = APIRouter(tags=["adaptive-page"])

_STORE: AdaptiveStore | None = None
_RUNNER: runner_mod.AdaptiveRunner | None = None


def get_store() -> AdaptiveStore:
    global _STORE
    if _STORE is None:
        _STORE = AdaptiveStore(get_repository().engine)
    return _STORE


def sync_runner_settings(settings: Settings) -> None:
    """配置切换后把新 provider / 双线开关就地应用到现有 runner，保留内存队列。"""
    global _RUNNER
    if _RUNNER is not None:
        _RUNNER.apply_settings(settings)


def get_runner(settings: Settings = Depends(get_app_settings)) -> runner_mod.AdaptiveRunner:
    global _RUNNER
    store = get_store()
    if _RUNNER is None:
        _RUNNER = runner_mod.AdaptiveRunner(store, settings)
    elif _RUNNER.settings is not settings:
        sync_runner_settings(settings)
    return _RUNNER


def _json_field(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except Exception:  # noqa: BLE001
        return default


def _require_book(store: AdaptiveStore, book_id: int) -> dict[str, Any]:
    try:
        return runner_mod.book_row(store, book_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


def _snapshot_or_404(store: AdaptiveStore, book_id: int, snapshot_id: int | None = None) -> dict[str, Any]:
    snapshot = store.get_snapshot(snapshot_id) if snapshot_id else store.latest_snapshot(book_id)
    if snapshot is None:
        raise HTTPException(409, "尚未完成原文预处理（source snapshot 不存在），请先调用 /adaptive/preprocess")
    return snapshot


# ------------------------------------------------------------------ page
@page_router.get("/adaptive", include_in_schema=False)
def adaptive_page() -> FileResponse:
    from pathlib import Path

    return FileResponse(
        Path(__file__).resolve().parents[3] / "dashboard" / "adaptive.html",
        media_type="text/html; charset=utf-8",
    )


# ------------------------------------------------------------------ meta
@router.get("/adaptive/modes")
def list_modes() -> dict[str, Any]:
    return {"modes": list(modes.READING_MODES.values()), "default_config": modes.DEFAULT_CONFIG}


@router.get("/adaptive/config")
def global_config(store: AdaptiveStore = Depends(get_store)) -> dict[str, Any]:
    return {"config": store.resolve_config(None)}


@router.put("/adaptive/config")
def update_global_config(
    body: dict[str, Any] = Body(...), store: AdaptiveStore = Depends(get_store),
) -> dict[str, Any]:
    patch = body.get("config") if isinstance(body.get("config"), dict) else body
    return {"config": store.save_config(None, patch, global_scope=True)}


@router.get("/adaptive/prompts")
def list_prompts(store: AdaptiveStore = Depends(get_store)) -> dict[str, Any]:
    items = prompt_library.list_prompts(store)
    return {"prompts": items, "libraryVersion": prompt_library.v1.PROMPT_VERSION, "count": len(items)}


@router.get("/adaptive/prompts/{task_id}")
def get_prompt(task_id: str, store: AdaptiveStore = Depends(get_store)) -> dict[str, Any]:
    try:
        return prompt_library.get_prompt_detail(store, task_id)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.put("/adaptive/prompts/{task_id}")
def update_prompt(
    task_id: str, body: dict[str, Any] = Body(...), store: AdaptiveStore = Depends(get_store),
) -> dict[str, Any]:
    try:
        return prompt_library.update_prompt(
            store, task_id,
            system=body.get("system"), user_template=body.get("user_template"),
            max_output_tokens=body.get("max_output_tokens"), note=str(body.get("note") or ""),
        )
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/adaptive/prompts/{task_id}/reset")
def reset_prompt(task_id: str, store: AdaptiveStore = Depends(get_store)) -> dict[str, Any]:
    try:
        return prompt_library.reset_prompt(store, task_id)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("/adaptive/prompts/{task_id}/logs")
def prompt_logs(
    task_id: str, limit: int = Query(50, ge=1, le=500),
    store: AdaptiveStore = Depends(get_store),
) -> dict[str, Any]:
    return {"logs": prompt_library.prompt_logs(store, task_id, limit=limit)}


@router.get("/adaptive/llm-calls")
def llm_calls(
    task_type: str | None = None, task_id: str | None = None, book_id: int | None = None,
    limit: int = Query(50, ge=1, le=500), store: AdaptiveStore = Depends(get_store),
) -> dict[str, Any]:
    return {"calls": store.list_llm_calls(task_type=task_type, task_id=task_id,
                                          book_id=book_id, limit=limit)}


@router.get("/adaptive/usage")
def llm_usage(
    book_id: int | None = None, task_type: str | None = None,
    since_hours: float | None = Query(None, ge=0),
    group_by: str = Query("task_type", pattern="^(task_type|model|day|book)$"),
    store: AdaptiveStore = Depends(get_store),
) -> dict[str, Any]:
    """模型用量统计：按任务类型 / 模型 / 天 / 书汇总 token、耗时、缓存命中与失败数。"""

    return store.llm_usage_summary(
        book_id=book_id, task_type=task_type, since_hours=since_hours, group_by=group_by,
    )


@router.get("/adaptive/progress-logs")
def progress_logs(
    book_id: int | None = None, task_id: str | None = None,
    limit: int = Query(100, ge=1, le=1000),
    store: AdaptiveStore = Depends(get_store),
) -> dict[str, Any]:
    """自适应拆书进度日志（run_logs.stage=adaptive）：拆到第几章、第几批、哪次模型调用。"""

    from app.services import run_log

    rows = run_log.list_logs(
        store.engine, book_id=book_id, stage="adaptive", limit=limit,
    )
    if task_id:
        rows = [r for r in rows
                if isinstance(r.get("detail"), dict) and r["detail"].get("task_id") == task_id]
    return {"count": len(rows), "logs": rows}


def _pending_block_reason(store: AdaptiveStore, task: dict[str, Any]) -> str:
    """pending 子任务为什么还没派发：它依赖的兄弟步骤还没到终态。"""

    ttype = str(task.get("task_type") or "")
    deps = runner_mod.STEP_DEPENDS.get(ttype, ())
    meta = runner_mod.task_meta(task)
    parent_id = str(meta.get("pipeline_task_id") or "")
    if not parent_id or not deps:
        return ""
    parent = store.get_task(parent_id) or {}
    children = [str(c) for c in (runner_mod.task_meta(parent).get("children") or [])]
    partial = runner_mod.PARTIAL_DEPENDS.get(ttype, ())
    waiting: list[str] = []
    for cid in children:
        if cid == str(task.get("task_id") or ""):
            continue
        child = store.get_task(cid) or {}
        if str(child.get("task_type") or "") not in deps:
            continue
        status = str(child.get("status") or "")
        if status in ("completed", "failed", "cancelled"):
            continue
        # 部分依赖：上游还在跑但已有可用产出 → 不再算被挡住
        if str(child.get("task_type") or "") in partial and runner_mod.partial_dep_ready(child):
            continue
        waiting.append(f"{child.get('task_type')}({status})")
    return ",".join(waiting)


@router.get("/adaptive/lanes")
def lane_health(
    store: AdaptiveStore = Depends(get_store),
    runner: runner_mod.AdaptiveRunner = Depends(get_runner),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    """双线体检：api / small 两条车道各自在跑什么、在等什么、有没有卡死、失败有没有在重试。"""

    from datetime import datetime, timezone

    from sqlalchemy import text as _text

    now = datetime.now(timezone.utc)

    def _age(ts: Any) -> float | None:
        if ts is None:
            return None
        try:
            return round((now - ts).total_seconds(), 1)
        except Exception:  # noqa: BLE001
            return None

    lanes: dict[str, dict[str, Any]] = {}
    for lane in ("api", "small"):
        lanes[lane] = {
            "lane": lane, "label": "网络 API 车道" if lane == "api" else "本地小模型车道",
            "running": [], "pending": 0, "pending_by_type": {},
            "pending_blocked": [], "pending_blocked_count": 0,
            "failed_retry_waiting": [], "failed_exhausted": [], "failed_permanent": [],
            "last_ok_at": None, "last_error_at": None, "seconds_since_ok": None,
            "stalled": False, "verdict": "", "verdict_cn": "",
        }

    with store.engine.connect() as connection:
        running_rows = connection.execute(_text(
            "select task_id, book_id, task_type, meta, updated_at from ar_tasks "
            "where status = 'running' order by created_at")).mappings().all()
        last_log_rows = connection.execute(_text(
            "select distinct on (l.detail ->> 'task_id') l.detail ->> 'task_id' as tid, l.created_at "
            "from run_logs l where l.stage = 'adaptive' and l.detail ? 'task_id' "
            "order by l.detail ->> 'task_id', l.id desc")).mappings().all()
        pending_rows = connection.execute(_text(
            "select task_id, book_id, task_type, meta from ar_tasks "
            "where status = 'pending' order by created_at")).mappings().all()
        failed_rows = connection.execute(_text(
            "select task_id, book_id, task_type, error, meta, finished_at from ar_tasks "
            "where status = 'failed' and task_type <> 'PIPELINE' "
            "and finished_at > now() - interval '3 days'")).mappings().all()
        ok_rows = connection.execute(_text(
            "select detail->>'model_id' as model_id, max(created_at) as at from run_logs "
            "where stage = 'adaptive' and created_at > now() - interval '24 hours' "
            "and (message like '%模型调用 ok%' or message like '%模型调用 cache_hit%') group by 1"
        )).mappings().all()
        err_rows = connection.execute(_text(
            "select detail->>'model_id' as model_id, max(created_at) as at from run_logs "
            "where stage = 'adaptive' and created_at > now() - interval '24 hours' "
            "and message like '%模型调用 error%' group by 1")).mappings().all()

    last_log_map = {str(r["tid"]): r["created_at"] for r in last_log_rows}

    def lane_of_model(model_id: Any) -> str:
        # 网络 API 的 model_id 带供应商前缀（deepseek/...）；本地小模型不带斜杠（qwen3-4b-abl:latest）
        return "api" if "/" in str(model_id or "") else "small"

    for r in ok_rows:
        data = lanes.get(lane_of_model(r["model_id"]))
        if data is not None and (data["last_ok_at"] is None or r["at"] > data["last_ok_at"]):
            data["last_ok_at"] = r["at"]
    for r in err_rows:
        data = lanes.get(lane_of_model(r["model_id"]))
        if data is not None and (data["last_error_at"] is None or r["at"] > data["last_error_at"]):
            data["last_error_at"] = r["at"]

    workers = getattr(runner, "_lane_workers", {}) or {}
    for (book_id, lane), thread in list(workers.items()):
        data = lanes.get(str(lane))
        if data is None:
            continue
        data.setdefault("workers", []).append({
            "book_id": book_id,
            "alive": bool(getattr(thread, "is_alive", lambda: False)()),
        })

    for row in running_rows:
        task = dict(row)
        ttype = str(task.get("task_type") or "")
        row_meta = _json_field(task.get("meta"), {})
        preferred = runner_mod.task_lane(ttype)
        executed = str((row_meta or {}).get("executed_by") or "") if isinstance(row_meta, dict) else ""
        actual = executed if executed in ("api", "small") else preferred
        data = lanes.get(actual)
        if data is None:
            continue
        last_at = last_log_map.get(str(task.get("task_id"))) or task.get("updated_at")
        age = _age(last_at)
        limit = int(runner_mod.STALL_SECONDS.get(data["lane"], 2100))
        if ttype == "PIPELINE":
            # 父任务自己不写进度日志（日志挂在干活的子任务上）→ 不拿它判卡死
            stalled = False
        else:
            stalled = bool(age is not None and age > limit)
        data["stalled"] = data["stalled"] or stalled
        data["running"].append({
            "task_id": str(task.get("task_id")), "book_id": int(task.get("book_id") or 0),
            "task_type": ttype, "label": runner_mod.task_label(ttype),
            "lane": actual, "preferred_lane": preferred,
            "auto_steal": bool(actual != preferred),
            "last_log_at": last_at.isoformat() if last_at else None,
            "seconds_since_log": age, "stalled": stalled,
        })

    for row in pending_rows:
        task = dict(row)
        ttype = str(task.get("task_type") or "")
        if ttype == "PIPELINE":
            continue
        data = lanes.get(runner_mod.task_lane(ttype))
        if data is None:
            continue
        data["pending"] += 1
        data["pending_by_type"][ttype] = data["pending_by_type"].get(ttype, 0) + 1
        reason = _pending_block_reason(store, task)
        if reason:
            data["pending_blocked_count"] += 1
            if len(data["pending_blocked"]) < 20:
                data["pending_blocked"].append({
                    "task_id": str(task.get("task_id")), "book_id": int(task.get("book_id") or 0),
                    "task_type": ttype, "label": runner_mod.task_label(ttype),
                    "waiting_for": reason,
                })

    for row in failed_rows:
        task = dict(row)
        ttype = str(task.get("task_type") or "")
        data = lanes.get(runner_mod.task_lane(ttype))
        if data is None:
            continue
        error = str(task.get("error") or "")
        if runner._retry_pending(task):
            retried = runner._retry_count(task)
            delay = runner_mod.RETRY_BACKOFF_SECONDS[
                min(retried, len(runner_mod.RETRY_BACKOFF_SECONDS) - 1)]
            age = _age(task.get("finished_at")) or 0.0
            data["failed_retry_waiting"].append({
                "task_id": str(task.get("task_id")), "book_id": int(task.get("book_id") or 0),
                "task_type": ttype, "label": runner_mod.task_label(ttype),
                "retry_count": retried, "wait_seconds": max(0, int(delay - age)),
                "error": error[:160],
            })
        elif runner_mod.is_retryable_error(error):
            data["failed_exhausted"].append({
                "task_id": str(task.get("task_id")), "task_type": ttype,
                "retry_count": runner._retry_count(task), "error": error[:160],
            })
        else:
            data["failed_permanent"].append({
                "task_id": str(task.get("task_id")), "task_type": ttype, "error": error[:160],
            })

    verdict_cn = {
        "running": "在跑",
        "waiting_dep": "在等上游依赖",
        "pending_worker": "排队中（worker 在）",
        "pending_no_worker": "有 pending 但没有 worker",
        "waiting_retry": "失败等待重试",
        "stalled": "卡死（看门狗会判死重试）",
        "idle": "空闲",
    }
    advice: list[str] = []
    out_lanes: dict[str, Any] = {}
    for lane, data in lanes.items():
        workers_list = data.pop("workers", [])
        alive_workers = [w for w in workers_list if w["alive"]]
        data["workers_alive"] = len(alive_workers)
        data["worker_books"] = sorted({w["book_id"] for w in alive_workers})
        data["seconds_since_ok"] = _age(data["last_ok_at"])
        if data["stalled"]:
            verdict = "stalled"
        elif data["running"]:
            verdict = "running"
        elif data["pending"] and data["pending_blocked_count"] >= data["pending"]:
            verdict = "waiting_dep"
        elif data["pending"] and data["workers_alive"]:
            verdict = "pending_worker"
        elif data["pending"]:
            verdict = "pending_no_worker"
        elif data["failed_retry_waiting"]:
            verdict = "waiting_retry"
        else:
            verdict = "idle"
        data["verdict"] = verdict
        data["verdict_cn"] = verdict_cn.get(verdict, verdict)
        if lane == "small" and data["pending_blocked"]:
            deps = sorted({w["waiting_for"] for w in data["pending_blocked"]})
            data["pending_blocked_why"] = (
                "本地小模型任务在等上游步骤（" + ", ".join(deps[:5]) +
                "）→ 点预热不会让它们动，要等网络 API 车道先完成")
        if data["failed_retry_waiting"]:
            advice.append(
                f"{data['label']}：{len(data['failed_retry_waiting'])} 个失败任务在退避重试"
                f"（看门狗每 30 秒检查一次，到点自动重排）。")
        if data["failed_exhausted"]:
            advice.append(
                f"{data['label']}：{len(data['failed_exhausted'])} 个任务已重试 {runner_mod.MAX_TASK_RETRIES} 次仍失败，"
                "需要看错误（不再自动重试）。")
        if verdict == "pending_no_worker":
            advice.append(f"{data['label']}：有 pending 任务但没看到 worker 线程，看门狗会拉起或点一次预热。")
        out_lanes[lane] = data

    watchdog = getattr(runner, "_watchdog", None)
    return {
        "server_time": now.isoformat(),
        "dual_lane": bool(getattr(runner, "_dual_enabled", False)),
        "auto_steal": bool(getattr(runner, "_dual_enabled", False)),
        "small_active": int(getattr(runner, "_small_active", 0) or 0),
        "watchdog_alive": bool(watchdog is not None and getattr(watchdog, "is_alive", lambda: False)()),
        "lanes": out_lanes,
        "advice": advice,
    }


# ------------------------------------------------------------------ book status/config
@router.get("/books/{book_id}/adaptive/status")
def book_status(
    book_id: int, store: AdaptiveStore = Depends(get_store),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    _require_book(store, book_id)
    data = runner_mod.status_snapshot(store, book_id, settings=settings)
    data["modes"] = list(modes.READING_MODES.values())
    data["prompt_version"] = prompt_library.v1.PROMPT_VERSION
    return data


@router.get("/books/{book_id}/adaptive/config")
def book_config(book_id: int, store: AdaptiveStore = Depends(get_store)) -> dict[str, Any]:
    _require_book(store, book_id)
    return {"config": store.resolve_config(book_id), "modes": list(modes.READING_MODES.values())}


@router.put("/books/{book_id}/adaptive/config")
def update_book_config(
    book_id: int, body: dict[str, Any] = Body(...), store: AdaptiveStore = Depends(get_store),
) -> dict[str, Any]:
    _require_book(store, book_id)
    patch = body.get("config") if isinstance(body.get("config"), dict) else body
    global_scope = bool(body.get("global_scope", False))
    config = store.save_config(book_id, patch, global_scope=global_scope)
    return {"config": config, "reading_mode": config.get("reading_mode")}


# ------------------------------------------------------------------ task endpoints
@router.post("/books/{book_id}/adaptive/preprocess")
def start_preprocess(
    book_id: int, body: dict[str, Any] = Body(default={}),
    store: AdaptiveStore = Depends(get_store), runner: runner_mod.AdaptiveRunner = Depends(get_runner),
) -> dict[str, Any]:
    _require_book(store, book_id)
    task = runner.submit_task(book_id, "PREPROCESS",
                              payload={"source_path": body.get("source_path"), "force": bool(body.get("force"))})
    return {"task_id": task["task_id"], "task_type": task["task_type"], "status": task["status"]}


@router.post("/books/{book_id}/adaptive/age-anchor")
def start_age_anchor(
    book_id: int, body: dict[str, Any] = Body(default={}),
    store: AdaptiveStore = Depends(get_store), runner: runner_mod.AdaptiveRunner = Depends(get_runner),
) -> dict[str, Any]:
    """年龄锚定器（独立阶段）：全文段落级，在「原文切章」之后、「预处理」之前。"""
    _require_book(store, book_id)
    task = runner.submit_task(book_id, "AGE_ANCHOR",
                              payload={"source_path": body.get("source_path")})
    return {"task_id": task["task_id"], "task_type": task["task_type"], "status": task["status"]}


@router.post("/books/{book_id}/adaptive/pre-clean")
def start_pre_clean(
    book_id: int, body: dict[str, Any] = Body(default={}),
    store: AdaptiveStore = Depends(get_store), runner: runner_mod.AdaptiveRunner = Depends(get_runner),
) -> dict[str, Any]:
    """预处理（本地千问）：扫描广告行 + 自动切章。"""
    _require_book(store, book_id)
    task = runner.submit_task(book_id, "PRE_CLEAN",
                              payload={"source_path": body.get("source_path")})
    return {"task_id": task["task_id"], "task_type": task["task_type"], "status": task["status"]}


def _submit(book_id: int, task_type: str, payload: dict[str, Any] | None = None,
            target_range: dict[str, Any] | None = None, *,
            store: AdaptiveStore, runner: runner_mod.AdaptiveRunner) -> dict[str, Any]:
    _require_book(store, book_id)
    task = runner.submit_task(book_id, task_type, payload=payload or {}, target_range=target_range)
    return {"task_id": task["task_id"], "task_type": task["task_type"], "status": task["status"]}


@router.post("/books/{book_id}/adaptive/style")
def start_style(book_id: int, body: dict[str, Any] = Body(default={}),
                store: AdaptiveStore = Depends(get_store),
                runner: runner_mod.AdaptiveRunner = Depends(get_runner)) -> dict[str, Any]:
    return _submit(book_id, "STYLE_SAMPLE", {"config": body.get("config") or {}}, store=store, runner=runner)


@router.post("/books/{book_id}/adaptive/plot")
def start_plot(book_id: int, body: dict[str, Any] = Body(default={}),
               store: AdaptiveStore = Depends(get_store),
               runner: runner_mod.AdaptiveRunner = Depends(get_runner)) -> dict[str, Any]:
    return _submit(book_id, "PLOT_SKIM", {"config": body.get("config") or {}}, store=store, runner=runner)


@router.post("/books/{book_id}/adaptive/plot-prefetch")
def start_plot_prefetch(book_id: int, body: dict[str, Any] = Body(default={}),
                        store: AdaptiveStore = Depends(get_store),
                        runner: runner_mod.AdaptiveRunner = Depends(get_runner)) -> dict[str, Any]:
    """本地小模型剧情预判（打前站）：判断每章有没有值得抽取的剧情事件，供 PLOT_SKIM 跳过无事件章节。"""

    body = body or {}
    payload = {"config": body.get("config") or {},
               "chapter_start": body.get("chapter_start"), "chapter_end": body.get("chapter_end")}
    return _submit(book_id, "PLOT_PREFETCH", payload, store=store, runner=runner)


@router.post("/books/{book_id}/adaptive/stage-summary")
def start_stage_summary(book_id: int, body: dict[str, Any] = Body(default={}),
                        store: AdaptiveStore = Depends(get_store),
                        runner: runner_mod.AdaptiveRunner = Depends(get_runner)) -> dict[str, Any]:
    return _submit(book_id, "STAGE_SUMMARY", {"config": body.get("config") or {}}, store=store, runner=runner)


@router.post("/books/{book_id}/adaptive/foreshadow")
def start_foreshadow_track(book_id: int, body: dict[str, Any] = Body(default={}),
                           store: AdaptiveStore = Depends(get_store),
                           runner: runner_mod.AdaptiveRunner = Depends(get_runner)) -> dict[str, Any]:
    """伏笔账本：把 chapter_outline 的 important_setup 汇总成可查的伏笔 / 回收账本。"""

    body = body or {}
    payload = {"config": body.get("config") or {},
               "chapter_start": body.get("chapter_start"), "chapter_end": body.get("chapter_end")}
    return _submit(book_id, "FORESHADOW_TRACK", payload, store=store, runner=runner)


@router.post("/books/{book_id}/adaptive/global-outline")
def start_global_outline(book_id: int, body: dict[str, Any] = Body(default={}),
                         store: AdaptiveStore = Depends(get_store),
                         runner: runner_mod.AdaptiveRunner = Depends(get_runner)) -> dict[str, Any]:
    return _submit(book_id, "GLOBAL_OUTLINE", {"config": body.get("config") or {}}, store=store, runner=runner)


@router.post("/books/{book_id}/adaptive/outline")
def start_outline_range(book_id: int, body: dict[str, Any] = Body(...),
                        store: AdaptiveStore = Depends(get_store),
                        runner: runner_mod.AdaptiveRunner = Depends(get_runner)) -> dict[str, Any]:
    _require_book(store, book_id)
    raw_range = body.get("range")
    start = body.get("chapter_start", raw_range[0] if isinstance(raw_range, list) and raw_range else None)
    end = body.get("chapter_end", raw_range[1] if isinstance(raw_range, list) and len(raw_range or []) > 1 else None)
    if start is None or end is None:
        snapshot = store.latest_snapshot(book_id)
        default_range = (store.resolve_config(book_id).get("outline") or {}).get("default_range") or [1, 50]
        start = default_range[0] if start is None else start
        end = default_range[1] if end is None else end
        if snapshot is None:
            raise HTTPException(409, "尚未完成原文预处理，无法确定章节总数")
    snapshot = store.latest_snapshot(book_id)
    total = int(snapshot.get("total_chapters") or 0) if snapshot else 0
    if total:
        try:
            start, end = outline_range_mod.normalize_range([start, end], total)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    elif int(start) < 1 or int(end) < int(start):
        raise HTTPException(422, f"invalid chapter range: [{start}, {end}]")
    payload = {"config": body.get("config") or {}, "chapter_start": int(start), "chapter_end": int(end)}
    return _submit(book_id, "OUTLINE_RANGE", payload,
                   target_range={"chapters": [int(start), int(end)]}, store=store, runner=runner)


@router.post("/books/{book_id}/adaptive/characters")
def start_characters(book_id: int, body: dict[str, Any] = Body(default={}),
                     store: AdaptiveStore = Depends(get_store),
                     runner: runner_mod.AdaptiveRunner = Depends(get_runner)) -> dict[str, Any]:
    payload = {"config": body.get("config") or {}, "chapter_start": body.get("chapter_start"),
               "chapter_end": body.get("chapter_end"), "names": body.get("names")}
    return _submit(book_id, "CHARACTER_UPDATE", payload, store=store, runner=runner)


@router.post("/books/{book_id}/adaptive/content-index")
def start_content_index(book_id: int, body: dict[str, Any] = Body(default={}),
                        store: AdaptiveStore = Depends(get_store),
                        runner: runner_mod.AdaptiveRunner = Depends(get_runner)) -> dict[str, Any]:
    payload = {"config": body.get("config") or {}, "chapter_start": body.get("chapter_start"),
               "chapter_end": body.get("chapter_end")}
    return _submit(book_id, "CONTENT_INDEX", payload, store=store, runner=runner)


# ------------------------------------------------------------------ adult scene (专项)
@router.post("/books/{book_id}/adaptive/adult-scenes")
def start_adult_scenes(book_id: int, body: dict[str, Any] = Body(default={}),
                       store: AdaptiveStore = Depends(get_store),
                       runner: runner_mod.AdaptiveRunner = Depends(get_runner)) -> dict[str, Any]:
    """成人场景专项分析（独立任务）：默认前密后疏抽样，可传 chapter_start/chapter_end 只跑指定范围。"""

    _require_book(store, book_id)
    body = body or {}
    payload = {"config": body.get("config") or {},
               "chapter_start": body.get("chapter_start"), "chapter_end": body.get("chapter_end")}
    target_range = None
    if body.get("chapter_start") is not None and body.get("chapter_end") is not None:
        target_range = {"chapters": [int(body["chapter_start"]), int(body["chapter_end"])]}
    return _submit(book_id, "ADULT_SCENE", payload, target_range, store=store, runner=runner)


@router.post("/books/{book_id}/adaptive/adult-scene-prefetch")
def start_adult_scene_prefetch(book_id: int, body: dict[str, Any] = Body(default={}),
                               store: AdaptiveStore = Depends(get_store),
                               runner: runner_mod.AdaptiveRunner = Depends(get_runner)) -> dict[str, Any]:
    """本地小模型预扫成人场景识别（写缓存，供后续 ADULT_SCENE 复用）。"""
    body = body or {}
    payload = {"config": body.get("config") or {},
               "chapter_start": body.get("chapter_start"), "chapter_end": body.get("chapter_end")}
    return _submit(book_id, "ADULT_SCENE_PREFETCH", payload, store=store, runner=runner)


@router.get("/books/{book_id}/adaptive/adult-scenes")
def list_adult_scenes(book_id: int, chapter_number: int | None = None,
                      scene_category: str | None = None, classification: str | None = None,
                      limit: int = Query(300, ge=1, le=2000),
                      store: AdaptiveStore = Depends(get_store)) -> dict[str, Any]:
    _require_book(store, book_id)
    scenes = adult_scene_mod.adult_scene_list(
        store, book_id, chapter_number=chapter_number, scene_category=scene_category,
        classification=classification, limit=limit,
    )
    return {"scenes": scenes, "count": len(scenes),
            "status": adult_scene_mod.adult_scene_status(store, book_id)}


@router.get("/books/{book_id}/adaptive/adult-scenes/status")
def adult_scenes_status(book_id: int, store: AdaptiveStore = Depends(get_store)) -> dict[str, Any]:
    _require_book(store, book_id)
    return adult_scene_mod.adult_scene_status(store, book_id)


@router.get("/books/{book_id}/adaptive/adult-scenes/progress")
def adult_scenes_progress(book_id: int, store: AdaptiveStore = Depends(get_store)) -> dict[str, Any]:
    """成人场景章节覆盖：已扫描 / 失败 / 从未扫描 + 待补章节号（补漏用）。"""

    _require_book(store, book_id)
    return adult_scene_mod.adult_scene_coverage(store, book_id)


@router.post("/books/{book_id}/adaptive/adult-scenes/retry-missing")
def retry_missing_adult_scenes(book_id: int, body: dict[str, Any] = Body(default={}),
                               store: AdaptiveStore = Depends(get_store),
                               runner: runner_mod.AdaptiveRunner = Depends(get_runner)) -> dict[str, Any]:
    """只补未分析的章节：不重跑已扫描章节、不整本重跑模型。"""

    _require_book(store, book_id)
    body = body or {}
    cov = adult_scene_mod.adult_scene_coverage(store, book_id)
    if body.get("only_failed"):
        numbers = [int(x["chapter_number"]) for x in (cov.get("failed_chapters") or [])]
    else:
        numbers = [int(x) for x in (cov.get("missing_chapters") or [])]
    if not numbers:
        return {"started": False, "task_id": None, "chapters": 0, "missing_chapters": [],
                "message": "没有需要补分析的章节。"}
    active = cov.get("active_task") or {}
    if str(active.get("status") or "") in ("pending", "running", "paused"):
        return {"started": False, "task_id": active.get("task_id"), "chapters": len(numbers),
                "missing_chapters": numbers,
                "message": f"已有性爱戏任务在跑（{active.get('status')}），等它跑完再补漏。"}
    payload = {"config": body.get("config") or {}, "chapter_numbers": numbers}
    task = runner.submit_task(book_id, "ADULT_SCENE", payload=payload,
                              target_range={"chapters": [numbers[0], numbers[-1]]})
    return {"started": True, "task_id": task["task_id"], "task_type": task["task_type"],
            "status": task["status"], "chapters": len(numbers), "missing_chapters": numbers,
            "message": f"已排队补漏：只补 {len(numbers)} 章，已扫描章节不动。"}


@router.post("/books/{book_id}/adaptive/pipeline")
def start_pipeline(book_id: int, body: dict[str, Any] = Body(default={}),
                   store: AdaptiveStore = Depends(get_store),
                   runner: runner_mod.AdaptiveRunner = Depends(get_runner)) -> dict[str, Any]:
    _require_book(store, book_id)
    steps = body.get("steps")
    ranges = body.get("ranges")
    if ranges:
        snapshot = store.latest_snapshot(book_id)
        total = int(snapshot.get("total_chapters") or 0) if snapshot else 0
        if total:
            normalized = []
            for rng in ranges:
                try:
                    normalized.append(list(outline_range_mod.normalize_range(rng, total)))
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from exc
            ranges = normalized
    return runner.enqueue_pipeline(
        book_id, steps=steps, config=body.get("config") or {}, ranges=ranges,
        include_content_index=bool(body.get("include_content_index", False)),
        include_adult_scene=bool(body.get("include_adult_scene", True)),
        include_craft_scene=bool(body.get("include_craft_scene", True)),
    )


@router.post("/books/{book_id}/adaptive/pause")
def pause_book(book_id: int, store: AdaptiveStore = Depends(get_store),
               runner: runner_mod.AdaptiveRunner = Depends(get_runner)) -> dict[str, Any]:
    _require_book(store, book_id)
    return runner.pause_book(book_id)


@router.post("/books/{book_id}/adaptive/resume")
def resume_book(book_id: int, store: AdaptiveStore = Depends(get_store),
                runner: runner_mod.AdaptiveRunner = Depends(get_runner)) -> dict[str, Any]:
    _require_book(store, book_id)
    return runner.resume_book(book_id)


@router.post("/books/{book_id}/adaptive/stop")
def stop_book(book_id: int, store: AdaptiveStore = Depends(get_store),
              runner: runner_mod.AdaptiveRunner = Depends(get_runner)) -> dict[str, Any]:
    _require_book(store, book_id)
    return runner.stop_book(book_id)


def _lane_model_label(settings: Settings, lane: str) -> str:
    if lane == "small":
        return str(getattr(settings, "llm_small_model", "") or "gemma4-26b-uncensored")
    provider = str(getattr(settings, "llm_provider", "local") or "local").strip().lower()
    if provider == "api":
        return str(getattr(settings, "llm_anthropic_model", "") or getattr(settings, "llm_model", "") or "api")
    return str(getattr(settings, "llm_model", "") or "local")


@router.get("/books/{book_id}/adaptive/task-list")
def task_list(book_id: int, limit: int = Query(100, ge=1, le=500),
              store: AdaptiveStore = Depends(get_store),
              settings: Settings = Depends(get_app_settings)) -> dict[str, Any]:
    """任务列表：按双模型分派顺序（优先级从高到低）返回任务与所在车道。

    - catalog: 任务类型目录（从上到下 = API 难题；从下往上 = 小模型轻题）
    - tasks: 当前书的真实任务（按活跃优先、优先级/时间排序），带车道与实际模型名
    """

    _require_book(store, book_id)
    dual = bool(getattr(settings, "adaptive_dual_lane_enabled", False))
    lanes = ("api", "small")
    catalog = []
    for ttype in sorted(
        [t for t in runner_mod.TASK_TYPES if t not in ("PIPELINE",)],
        key=lambda x: (-runner_mod.task_priority(x), x),
    ):
        lane = runner_mod.task_lane(ttype)
        catalog.append({
            "task_type": ttype,
            "label": runner_mod.task_label(ttype),
            "priority": runner_mod.task_priority(ttype),
            "lane": lane,
            "model": _lane_model_label(settings, lane),
            "depends_on": list(runner_mod.STEP_DEPENDS.get(ttype, ())),
        })
    all_tasks = store.list_tasks(book_id, limit=max(int(limit), 500))
    tasks = all_tasks[: int(limit)]
    by_pipeline: dict[str, list[dict[str, Any]]] = {}
    for row in all_tasks:
        row_meta = _json_field(row.get("meta"), {})
        row_pid = row_meta.get("pipeline_task_id") if isinstance(row_meta, dict) else None
        if row_pid:
            by_pipeline.setdefault(str(row_pid), []).append(row)
    out: list[dict[str, Any]] = []
    for task in tasks:
        ttype = str(task.get("task_type") or "")
        status = str(task.get("status") or "")
        if ttype == "PIPELINE":
            continue
        lane = runner_mod.task_lane(ttype)
        meta = _json_field(task.get("meta"), {})
        meta = meta if isinstance(meta, dict) else {}
        actual = str(meta.get("executed_by") or "") if status in ("running", "completed", "failed") else ""
        executed_lane = actual if actual in ("api", "small") else lane
        pipeline_task_id = meta.get("pipeline_task_id")
        blocked_by: list[str] = []
        if status == "pending" and pipeline_task_id:
            siblings = by_pipeline.get(str(pipeline_task_id), [])
            for dep in runner_mod.STEP_DEPENDS.get(ttype, ()):
                dep_tasks = [s for s in siblings if str(s.get("task_type") or "") == dep]
                if not dep_tasks:
                    continue
                dep_statuses = [str(s.get("status") or "") for s in dep_tasks]
                if not all(st in ("completed", "failed", "cancelled") for st in dep_statuses):
                    blocked_by.append(f"{dep}({'/'.join(sorted(set(dep_statuses)))})")
        out.append({
            "task_id": str(task.get("task_id") or ""),
            "book_id": int(task.get("book_id") or book_id),
            "task_type": ttype,
            "label": runner_mod.task_label(ttype),
            "status": status,
            "priority": runner_mod.task_priority(ttype),
            "lane": lane,
            "executed_lane": executed_lane,
            "auto_steal": bool(executed_lane != lane),
            "model": _lane_model_label(settings, executed_lane),
            "depends_on": list(runner_mod.STEP_DEPENDS.get(ttype, ())),
            "pipeline_task_id": pipeline_task_id,
            "blocked_by": blocked_by,
            "ready": (status != "pending") or (not blocked_by),
            "progress": _json_field(task.get("progress"), None),
            "error": str(task.get("error") or ""),
            "created_at": str(task.get("created_at") or ""),
            "updated_at": str(task.get("updated_at") or ""),
            "finished_at": str(task.get("finished_at") or ""),
        })
    out.sort(key=lambda t: (
        0 if t["status"] in ("pending", "running", "paused") else 1,
        -int(t["priority"]),
        t["created_at"],
    ))
    return {
        "book_id": book_id, "dual_lane_enabled": dual,
        "auto_steal": dual,
        "api_model": _lane_model_label(settings, "api"),
        "small_model": _lane_model_label(settings, "small"),
        "lanes": list(lanes),
        "catalog": catalog,
        "tasks": out,
        "count": len(out),
        "pending": sum(1 for t in out if t["status"] == "pending"),
        "running": sum(1 for t in out if t["status"] == "running"),
        "paused": sum(1 for t in out if t["status"] == "paused"),
    }


@router.get("/books/{book_id}/adaptive/tasks")
def list_tasks(book_id: int, task_type: str | None = None, status: str | None = None,
               limit: int = Query(50, ge=1, le=500),
               store: AdaptiveStore = Depends(get_store)) -> dict[str, Any]:
    _require_book(store, book_id)
    tasks = store.list_tasks(book_id, task_type=task_type, status=status, limit=limit)
    for task in tasks:
        ttype = str(task.get("task_type") or "")
        task["result"] = _json_field(task.get("result"), None)
        task["meta"] = _json_field(task.get("meta"), {})
        if ttype and ttype != "PIPELINE":
            task["lane"] = runner_mod.task_lane(ttype)
            task["priority"] = runner_mod.task_priority(ttype)
            task["label"] = runner_mod.task_label(ttype)
    return {"tasks": tasks}


@router.get("/books/{book_id}/adaptive/tasks/{task_id}")
def get_task(book_id: int, task_id: str, store: AdaptiveStore = Depends(get_store)) -> dict[str, Any]:
    task = store.get_task(task_id)
    if task is None or int(task.get("book_id") or 0) != book_id:
        raise HTTPException(404, "task not found")
    task["result"] = _json_field(task.get("result"), None)
    task["progress"] = _json_field(task.get("progress"), {})
    task["resume_cursor"] = _json_field(task.get("resume_cursor"), {})
    task["meta"] = _json_field(task.get("meta"), {})
    return task


@router.post("/books/{book_id}/adaptive/tasks/{task_id}/pause")
def pause_task(book_id: int, task_id: str, store: AdaptiveStore = Depends(get_store),
               runner: runner_mod.AdaptiveRunner = Depends(get_runner)) -> dict[str, Any]:
    task = store.get_task(task_id)
    if task is None or int(task.get("book_id") or 0) != book_id:
        raise HTTPException(404, "task not found")
    return {"task": runner.pause_task(task_id)}


@router.post("/books/{book_id}/adaptive/tasks/{task_id}/resume")
def resume_task(book_id: int, task_id: str, store: AdaptiveStore = Depends(get_store),
                runner: runner_mod.AdaptiveRunner = Depends(get_runner)) -> dict[str, Any]:
    task = store.get_task(task_id)
    if task is None or int(task.get("book_id") or 0) != book_id:
        raise HTTPException(404, "task not found")
    return {"task": runner.resume_task(task_id)}


@router.post("/books/{book_id}/adaptive/tasks/{task_id}/cancel")
def cancel_task(book_id: int, task_id: str, store: AdaptiveStore = Depends(get_store),
                runner: runner_mod.AdaptiveRunner = Depends(get_runner)) -> dict[str, Any]:
    task = store.get_task(task_id)
    if task is None or int(task.get("book_id") or 0) != book_id:
        raise HTTPException(404, "task not found")
    return {"task": runner.cancel_task(task_id)}


# ------------------------------------------------------------------ assets/events
@router.get("/books/{book_id}/adaptive/assets")
def list_assets(book_id: int, asset_type: str | None = None, status: str | None = None,
                include_inactive: bool = False, limit: int = Query(500, ge=1, le=5000),
                store: AdaptiveStore = Depends(get_store)) -> dict[str, Any]:
    _require_book(store, book_id)
    assets = store.list_assets(book_id, asset_type=asset_type, status=status,
                               include_inactive=include_inactive, limit=limit)
    for asset in assets:
        asset["content"] = _json_field(asset.get("content"), {})
        asset["scope"] = _json_field(asset.get("scope"), {})
        asset["evidence_refs"] = _json_field(asset.get("evidence_refs"), [])
    return {"assets": assets, "count": len(assets)}


@router.get("/books/{book_id}/adaptive/assets/{asset_id}")
def get_asset(book_id: int, asset_id: str, store: AdaptiveStore = Depends(get_store)) -> dict[str, Any]:
    asset = store.get_asset(asset_id)
    if asset is None:
        matches = [a for a in store.list_assets(book_id, include_inactive=True, limit=3000)
                   if str(a["asset_id"]).startswith(asset_id)]
        asset = matches[0] if matches else None
    if asset is None or int(asset.get("book_id") or 0) != book_id:
        raise HTTPException(404, "asset not found")
    revisions = store.list_asset_revisions(str(asset["asset_id"]))
    for item in [asset, *revisions]:
        item["content"] = _json_field(item.get("content"), {})
        item["scope"] = _json_field(item.get("scope"), {})
        item["evidence_refs"] = _json_field(item.get("evidence_refs"), [])
    deps = [d for d in store.list_dependencies(book_id)
            if d.get("source_asset_id") == asset["asset_id"] or d.get("target_asset_id") == asset["asset_id"]]
    return {"asset": asset, "revisions": revisions, "dependencies": deps}


@router.get("/books/{book_id}/adaptive/events")
def list_events(book_id: int, chapter_start: int | None = None, chapter_end: int | None = None,
                limit: int = Query(500, ge=1, le=5000),
                store: AdaptiveStore = Depends(get_store)) -> dict[str, Any]:
    _require_book(store, book_id)
    events = store.list_events(book_id, chapter_start=chapter_start, chapter_end=chapter_end, limit=limit)
    for event in events:
        for key in ("characters", "state_changes", "unresolved", "evidence_refs"):
            event[key] = _json_field(event.get(key), [])
    return {"events": events, "count": len(events)}


@router.get("/books/{book_id}/adaptive/chapter-progress")
def chapter_progress(book_id: int, store: AdaptiveStore = Depends(get_store)) -> dict[str, Any]:
    """章节级分析进度：区分每步已分析 / 未分析章节，并带出最近一次任务的失败章节。

    重跑时只补未分析 / 失败的章节；已分析章节不重复调用模型。
    """

    _require_book(store, book_id)
    snapshot = store.latest_snapshot(book_id)
    if snapshot is None:
        return {"book_id": book_id, "snapshot_id": None, "total_chapters": 0,
                "steps": {}, "failed_chapters": []}
    snapshot_id = int(snapshot["id"])
    chapters = store.list_chapters(snapshot_id)
    states = store.read_states(snapshot_id)
    step_flags = {
        "STYLE_SAMPLE": ("sampled", "整体文风",
                         "抽样任务：pending 含抽样设计下未抽到的章节，不等于失败；真正待补跑看 failed_chapters"),
        "PLOT_SKIM": ("skimmed", "剧情事件", "pending = 尚未略读（含上次失败）的章节"),
        "OUTLINE_RANGE": ("outline_generated", "分章细纲", "pending = 尚未生成细纲的章节"),
        "CONTENT_INDEX": ("metadata_indexed", "内容索引", "pending = 尚未建内容索引的章节"),
    }
    steps: dict[str, Any] = {}
    for step, (flag, label, note) in step_flags.items():
        pending: list[int] = []
        done = 0
        for chapter in chapters:
            state = states.get(str(chapter["chapter_id"])) or {}
            if state.get(flag):
                done += 1
            else:
                pending.append(int(chapter["chapter_number"]))
        steps[step] = {"label": label, "flag": flag, "note": note, "done": done,
                       "pending": len(pending), "pending_chapters": pending,
                       "total": len(chapters)}
    try:
        cov = adult_scene_mod.adult_scene_coverage(store, book_id)
        steps["ADULT_SCENE"] = {
            "label": "性爱戏场景", "flag": "adult_scanned",
            "note": "只补未扫描 / 失败的章节（补漏），已扫描章节不重跑",
            "done": int(cov.get("covered") or 0),
            "pending": len(cov.get("missing_chapters") or []),
            "pending_chapters": list(cov.get("missing_chapters") or []),
            "failed": len(cov.get("failed_chapters") or []),
            "total": int(cov.get("total_chapters") or 0),
        }
    except Exception:  # noqa: BLE001
        pass
    failed: list[dict[str, Any]] = []
    for step in ("STYLE_SAMPLE", "PLOT_SKIM"):
        tasks = store.list_tasks(book_id, task_type=step, limit=1)
        if not tasks:
            continue
        result = tasks[0].get("result")
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except Exception:  # noqa: BLE001
                result = {}
        for item in (result or {}).get("failed_chapters") or []:
            if isinstance(item, dict):
                failed.append({**item, "step": step})
    return {"book_id": book_id, "snapshot_id": snapshot_id,
            "total_chapters": len(chapters), "steps": steps,
            "failed_chapters": failed}


@router.get("/books/{book_id}/adaptive/coverage")
def coverage(book_id: int, store: AdaptiveStore = Depends(get_store)) -> dict[str, Any]:
    _require_book(store, book_id)
    return export_pkg.coverage_snapshot(store, book_id)


@router.get("/books/{book_id}/adaptive/outline-ranges")
def outline_ranges(book_id: int, store: AdaptiveStore = Depends(get_store)) -> dict[str, Any]:
    _require_book(store, book_id)
    return {
        "ranges": outline_range_mod.outline_ranges(store, book_id),
        "completed_chapters": sorted(outline_range_mod.completed_outline_chapters(store, book_id)),
        "default_range": (store.resolve_config(book_id).get("outline") or {}).get("default_range"),
        "presets": (store.resolve_config(book_id).get("outline") or {}).get("presets"),
    }


@router.get("/books/{book_id}/adaptive/content-index")
def content_index(book_id: int, chapter_number: int | None = None, content_label: str | None = None,
                  limit: int = Query(200, ge=1, le=2000),
                  store: AdaptiveStore = Depends(get_store)) -> dict[str, Any]:
    _require_book(store, book_id)
    rows = store.list_content_index(book_id, chapter_number=chapter_number,
                                    content_label=content_label, limit=limit)
    for row in rows:
        row["narrative_context"] = _json_field(row.get("narrative_context"), {})
    return {"items": rows, "status": content_index_mod.content_index_status(store, book_id)}


# ------------------------------------------------------------------ exports
def _download_url(book_id: int, export_id: str) -> str:
    return f"/api/v1/books/{book_id}/adaptive/exports/{export_id}/download"


def _run_export(mode: str, book_id: int, store: AdaptiveStore, settings: Settings,
                body: dict[str, Any]) -> dict[str, Any]:
    _require_book(store, book_id)
    try:
        if mode == "initial":
            res = export_pkg.export_initial(store, book_id=book_id, settings=settings,
                                            snapshot_id=body.get("snapshot_id"))
        elif mode == "incremental":
            res = export_pkg.export_incremental(store, book_id=book_id, settings=settings,
                                                since=body.get("since"), snapshot_id=body.get("snapshot_id"))
        elif mode == "correction":
            res = export_pkg.export_corrections(store, book_id=book_id, settings=settings,
                                                snapshot_id=body.get("snapshot_id"))
        else:
            raise HTTPException(422, f"unknown export mode: {mode}")
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    validation = export_pkg.validate_package(res["zip"]) if body.get("validate", True) else None
    manifest = {k: v for k, v in res.items() if k not in {"manifest"}}
    manifest["validation"] = validation
    return {
        "export_id": res["export_id"], "mode": res["mode"],
        "zip": res["zip"], "dir": res["dir"],
        "download_url": _download_url(book_id, res["export_id"]),
        "files": res["files"], "zip_bytes": res["zipBytes"],
        "validation": validation,
        "manifest_summary": {
            "scope": res["manifest"].get("scope"),
            "coverage": res["manifest"].get("coverage"),
            "changes": res["manifest"].get("changes"),
            "notes": res["manifest"].get("notes"),
        },
    }


@router.post("/books/{book_id}/adaptive/export/{mode}")
def export_package(mode: str, book_id: int, body: dict[str, Any] = Body(default={}),
                   store: AdaptiveStore = Depends(get_store),
                   settings: Settings = Depends(get_app_settings)) -> dict[str, Any]:
    return _run_export(mode, book_id, store, settings, body or {})


@router.post("/books/{book_id}/export/corrections")
def export_corrections(book_id: int, body: dict[str, Any] = Body(default={}),
                       store: AdaptiveStore = Depends(get_store),
                       settings: Settings = Depends(get_app_settings)) -> dict[str, Any]:
    return _run_export("correction", book_id, store, settings, body or {})


@router.get("/books/{book_id}/adaptive/exports")
def list_exports(book_id: int, store: AdaptiveStore = Depends(get_store)) -> dict[str, Any]:
    _require_book(store, book_id)
    rows = store.list_exports(book_id, limit=50)
    for row in rows:
        row["manifest"] = _json_field(row.get("manifest"), {})
        row["download_url"] = _download_url(book_id, str(row["export_id"]))
    return {"exports": rows}


@router.get("/books/{book_id}/adaptive/exports/{export_id}/download")
def download_export(book_id: int, export_id: str, store: AdaptiveStore = Depends(get_store)) -> FileResponse:
    row = next((r for r in store.list_exports(book_id, limit=200) if str(r["export_id"]) == export_id), None)
    if row is None:
        raise HTTPException(404, "export not found")
    from pathlib import Path

    path = Path(str(row["path"]))
    if not path.is_file():
        raise HTTPException(404, "export file missing on disk")
    return FileResponse(path, media_type="application/zip", filename=path.name)


@router.get("/books/{book_id}/adaptive/legacy-exports")
def legacy_exports(book_id: int, store: AdaptiveStore = Depends(get_store),
                   settings: Settings = Depends(get_app_settings)) -> dict[str, Any]:
    _require_book(store, book_id)
    return {"legacy": export_pkg.legacy_exports(store, settings, book_id)}


@router.post("/books/{book_id}/adaptive/legacy-import")
def legacy_import(book_id: int, body: dict[str, Any] = Body(default={}),
                  store: AdaptiveStore = Depends(get_store),
                  settings: Settings = Depends(get_app_settings)) -> dict[str, Any]:
    """把旧 longform 已验证的通用资产导入自适应资产库（不调用模型、不改旧文件）。"""

    _require_book(store, book_id)
    body = body or {}
    run_id = body.get("run_id")
    try:
        run_id = int(run_id) if run_id is not None else None
    except (TypeError, ValueError) as exc:
        raise HTTPException(422, "run_id must be an integer") from exc
    asset_types = body.get("asset_types")
    if asset_types is not None and not isinstance(asset_types, list):
        raise HTTPException(422, "asset_types must be an array")
    try:
        report = legacy_reuse_mod.import_legacy_analysis(
            store, settings, book_id, run_id=run_id,
            dry_run=bool(body.get("dry_run", False)),
            asset_types=[str(x) for x in asset_types] if asset_types else None,
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return report


@router.get("/books/{book_id}/adaptive/legacy-import")
def legacy_import_status(book_id: int, limit: int = Query(10, ge=1, le=100),
                         store: AdaptiveStore = Depends(get_store),
                         settings: Settings = Depends(get_app_settings)) -> dict[str, Any]:
    _require_book(store, book_id)
    return legacy_reuse_mod.legacy_import_status(store, settings, book_id, limit=limit)


# ------------------------------------------------------------------ source locate / lines
@router.post("/books/{book_id}/source/locate")
def source_locate(book_id: int, body: dict[str, Any] = Body(...),
                  store: AdaptiveStore = Depends(get_store)) -> dict[str, Any]:
    _require_book(store, book_id)
    snapshot = _snapshot_or_404(store, book_id, body.get("snapshot_id"))
    locator = body.get("locator")
    if isinstance(locator, str):
        locator = _json_field(locator, {})
    instruction = str(body.get("instruction") or "")
    if not locator and not instruction:
        raise HTTPException(422, "locator or instruction is required")
    if not locator and instruction:
        locator = {"type": "natural_language", "query": instruction}
    result = locator_mod.resolve_locator(
        store=store, book_id=book_id, snapshot_id=int(snapshot["id"]), locator=locator,
        instruction=instruction, keywords=body.get("keywords"), llm=None,
    )
    return result


@router.get("/books/{book_id}/source/lines")
def source_lines(book_id: int, start_line: int = Query(..., ge=1),
                 end_line: int | None = Query(None, ge=1), max_lines: int = Query(500, ge=1, le=2000),
                 store: AdaptiveStore = Depends(get_store)) -> dict[str, Any]:
    _require_book(store, book_id)
    snapshot = _snapshot_or_404(store, book_id)
    el = int(end_line) if end_line else int(start_line)
    return locator_mod.source_lines(store, int(snapshot["id"]), start_line=int(start_line),
                                    end_line=el, max_lines=max_lines)


# ------------------------------------------------------------------ reviews
@router.post("/books/{book_id}/reviews")
def create_review(book_id: int, body: dict[str, Any] = Body(...),
                  store: AdaptiveStore = Depends(get_store),
                  runner: runner_mod.AdaptiveRunner = Depends(get_runner)) -> dict[str, Any]:
    _require_book(store, book_id)
    instruction = str(body.get("instruction") or "").strip()
    if not instruction:
        raise HTTPException(422, "instruction is required")
    locator = body.get("locator")
    if isinstance(locator, str):
        locator = _json_field(locator, {})
    snapshot = store.latest_snapshot(book_id)
    if snapshot is None:
        raise HTTPException(409, "尚未完成原文预处理，请先调用 /adaptive/preprocess")
    config = store.resolve_config(book_id, body.get("config"))
    repair_cfg = config.get("repair") or {}
    apply_mode = str(body.get("apply_mode") or repair_cfg.get("apply_mode") or "preview")
    auto_expand = body.get("auto_expand")
    auto_expand = bool(repair_cfg.get("auto_expand", True) if auto_expand is None else auto_expand)
    propagate = body.get("propagate_changes")
    propagate = bool(repair_cfg.get("propagate_changes", True) if propagate is None else propagate)
    if body.get("dry_run"):
        # 干跑：只做确定性定位，不创建复核、不调用模型
        result = locator_mod.resolve_locator(
            store=store, book_id=book_id, snapshot_id=int(snapshot["id"]),
            locator=locator or {"type": "natural_language", "query": instruction},
            instruction=instruction, keywords=body.get("keywords"), llm=None,
        )
        return {"dry_run": True, "location": result}
    review = store.create_review(
        book_id=book_id, snapshot_id=int(snapshot["id"]), instruction=instruction,
        locator=locator or {}, target_assets=[str(a) for a in (body.get("target_assets") or [])],
        user_claim=str(body.get("user_claim") or ""),
        feedback_type=str(body.get("feedback_type") or ""),
        review_scope=str(body.get("review_scope") or repair_cfg.get("review_scope") or "local"),
        auto_expand=auto_expand, propagate_changes=propagate, apply_mode=apply_mode,
        priority=str(body.get("priority") or "normal"), status="pending",
    )
    payload = {
        "review_id": review["review_id"], "instruction": instruction, "locator": locator or {},
        "target_assets": body.get("target_assets") or [], "user_claim": str(body.get("user_claim") or ""),
        "feedback_type": str(body.get("feedback_type") or ""), "review_scope": body.get("review_scope"),
        "auto_expand": auto_expand, "propagate_changes": propagate, "apply_mode": apply_mode,
        "priority": str(body.get("priority") or "normal"), "config": body.get("config") or {},
    }
    task = runner.create_task(book_id, "TARGETED_REVIEW", payload=payload,
                              snapshot_id=int(snapshot["id"]))
    if body.get("sync"):
        outcome = runner_mod.execute_task(
            store, runner.settings, task["task_id"], payload=payload,
            should_continue=lambda: True,
        )
        return {"review_id": review["review_id"], "task_id": task["task_id"],
                "task_status": outcome.get("status"), "review": repair_mod.review_detail(store, review["review_id"])}
    # 异步：入队执行
    runner.enqueue_task_record(book_id, str(task["task_id"]), "TARGETED_REVIEW", payload)
    return {"review_id": review["review_id"], "task_id": task["task_id"], "status": "queued"}


@router.get("/books/{book_id}/reviews")
def list_reviews(book_id: int, status: str | None = None, limit: int = Query(50, ge=1, le=200),
                 store: AdaptiveStore = Depends(get_store)) -> dict[str, Any]:
    _require_book(store, book_id)
    reviews = store.list_reviews(book_id, status=status, limit=limit)
    for review in reviews:
        review["result"] = _json_field(review.get("result"), {})
        review["locator"] = _json_field(review.get("locator"), {})
    return {"reviews": reviews, "count": len(reviews)}


@router.get("/reviews/{review_id}")
def get_review(review_id: str, store: AdaptiveStore = Depends(get_store)) -> dict[str, Any]:
    detail = repair_mod.review_detail(store, review_id)
    if detail is None:
        raise HTTPException(404, "review not found")
    for patch in detail.get("patches") or []:
        for key in ("before", "after", "diff", "evidence_refs"):
            patch[key] = _json_field(patch.get(key), {} if key in ("before", "after", "diff") else [])
    for item in detail.get("history") or []:
        item["detail"] = _json_field(item.get("detail"), {})
    return detail


@router.get("/reviews/{review_id}/diff")
def get_review_diff(review_id: str, store: AdaptiveStore = Depends(get_store)) -> dict[str, Any]:
    try:
        return repair_mod.review_diff(store, review_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/reviews/{review_id}/apply")
def apply_review(review_id: str, body: dict[str, Any] = Body(default={}),
                 store: AdaptiveStore = Depends(get_store)) -> dict[str, Any]:
    try:
        res = repair_mod.apply_review(store=store, review_id=review_id,
                                      actor=str(body.get("actor") or "user"),
                                      patch_ids=body.get("patch_ids"))
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    for patch in res.get("patches") or []:
        for key in ("before", "after", "diff", "evidence_refs"):
            patch[key] = _json_field(patch.get(key), {} if key in ("before", "after", "diff") else [])
    return res


@router.post("/reviews/{review_id}/rollback")
def rollback_review(review_id: str, body: dict[str, Any] = Body(default={}),
                    store: AdaptiveStore = Depends(get_store)) -> dict[str, Any]:
    try:
        res = repair_mod.rollback_review(store=store, review_id=review_id,
                                         actor=str(body.get("actor") or "user"),
                                         patch_ids=body.get("patch_ids"))
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    for patch in res.get("patches") or []:
        for key in ("before", "after", "diff", "evidence_refs"):
            patch[key] = _json_field(patch.get(key), {} if key in ("before", "after", "diff") else [])
    return res


@router.post("/books/{book_id}/consistency/check")
def consistency_check(book_id: int, body: dict[str, Any] = Body(default={}),
                      store: AdaptiveStore = Depends(get_store),
                      settings: Settings = Depends(get_app_settings)) -> dict[str, Any]:
    _require_book(store, book_id)
    snapshot = _snapshot_or_404(store, book_id)
    config = store.resolve_config(book_id, body.get("config"))
    use_llm = bool(body.get("use_llm", True))
    apply_actions = bool(body.get("apply_actions", False))
    llm = None
    if use_llm:
        from app.services.adaptive.llm import AdaptiveLLM

        llm = AdaptiveLLM(store=store, settings=settings, book_id=book_id, task_id="",
                          task_type="CONSISTENCY_CHECK", config=config,
                          source_hash=str(snapshot.get("source_hash") or ""))
    try:
        result = consistency_mod.run_consistency_check(
            store=store, book_id=book_id, snapshot_id=int(snapshot["id"]), llm=llm,
            config=config, use_llm=use_llm, apply_actions=apply_actions,
        )
    finally:
        if llm is not None:
            llm.close()
    return result


@router.get("/books/{book_id}/repair-history")
def repair_history(book_id: int, review_id: str | None = None, limit: int = Query(100, ge=1, le=500),
                   store: AdaptiveStore = Depends(get_store)) -> dict[str, Any]:
    _require_book(store, book_id)
    rows = repair_mod.repair_history(store, book_id, review_id=review_id, limit=limit)
    for row in rows:
        row["detail"] = _json_field(row.get("detail"), {})
    return {"history": rows, "count": len(rows)}
