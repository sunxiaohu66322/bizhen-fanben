"""活跃任务总览：一眼看清所有书「现在在跑什么」。

补上「进度运行日志只显示模型加载、看不到拆到哪」的缺口：
- GET /activities            所有书正在进行（pending / running / paused）的自适应任务 + 最近模型调用
- GET /activities/books/{id}   单本书的活跃任务 + 该任务进度日志 + 模型用量
- POST /activities/books/{id}/tasks/{task_id}/stop   停止单任务（走 runner.cancel_task）
- GET /activities/usage       全局最近 24 小时模型用量（按天/任务类型/模型汇总）
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

from app.api.dependencies import get_app_settings, get_repository
from app.config import Settings
from app.db.postgres import PostgresRepository

router = APIRouter(tags=["activities"])

_ACTIVE = ("pending", "running", "paused")


def _parse(row: dict[str, Any]) -> dict[str, Any]:
    for key in ("progress", "result", "meta", "resume_cursor"):
        value = row.get(key)
        if isinstance(value, str):
            try:
                import json

                row[key] = json.loads(value)
            except Exception:  # noqa: BLE001
                pass
    return row


def _task_view(row: dict[str, Any]) -> dict[str, Any]:
    row = _parse(dict(row))
    progress = row.get("progress") if isinstance(row.get("progress"), dict) else {}
    return {
        "task_id": row.get("task_id"),
        "book_id": row.get("book_id"),
        "task_type": row.get("task_type"),
        "status": row.get("status"),
        "progress": progress,
        "error": row.get("error") or "",
        "created_at": str(row.get("created_at") or ""),
        "updated_at": str(row.get("updated_at") or ""),
        "elapsed_ms": row.get("elapsed_ms") or 0,
    }


def _recent_logs(engine: Any, limit: int = 20) -> list[dict[str, Any]]:
    from app.services import run_log

    rows = run_log.list_logs(engine, stage="adaptive", limit=limit)
    return [
        {
            "created_at": str(r.get("created_at") or ""),
            "book_id": r.get("book_id"),
            "message": r.get("message"),
            "detail": r.get("detail") if isinstance(r.get("detail"), dict) else {},
        }
        for r in rows
    ]


@router.get("/activities")
def activities(
    repository: PostgresRepository = Depends(get_repository),
    logs: int = Query(5, ge=0, le=50),
) -> dict[str, Any]:
    """所有书当前正在进行的自适应任务：状态、任务类型、进度、最近进度日志。"""

    from sqlalchemy import text

    with repository.engine.connect() as connection:
        rows = connection.execute(
            text(
                "select t.task_id, t.book_id, b.title, t.task_type, t.status, "
                "t.progress, t.error, t.created_at, t.updated_at, t.elapsed_ms "
                "from ar_tasks t join books b on b.id = t.book_id "
                "where t.status in ('pending','running','paused') "
                "order by t.updated_at desc limit 200"
            )
        ).mappings().all()
        log_rows = _recent_logs(repository.engine, limit=int(logs))
    tasks = [_task_view(dict(r)) for r in rows]
    return {
        "active_count": sum(1 for t in tasks if t.get("status") in ("running",)),
        "pending_count": sum(1 for t in tasks if t.get("status") == "pending"),
        "paused_count": sum(1 for t in tasks if t.get("status") == "paused"),
        "tasks": tasks,
        "recent_logs": log_rows,
    }


@router.get("/activities/books/{book_id}")
def activities_book(
    book_id: int,
    repository: PostgresRepository = Depends(get_repository),
    logs: int = Query(50, ge=0, le=500),
) -> dict[str, Any]:
    """单本书当前在跑的任务：活跃任务 + 该任务最近进度日志 + 已完成任务历史。"""

    from sqlalchemy import text

    with repository.engine.connect() as connection:
        book = connection.execute(
            text("select id, title, status from books where id = :b"), {"b": book_id}
        ).mappings().first()
        if book is None:
            raise HTTPException(404, "book not found")
        rows = connection.execute(
            text(
                "select task_id, book_id, task_type, status, progress, error, "
                "created_at, updated_at, elapsed_ms from ar_tasks "
                "where book_id = :b and status in ('pending','running','paused') "
                "order by updated_at desc"
            ),
            {"b": book_id},
        ).mappings().all()
        done_rows = connection.execute(
            text(
                "select task_id, task_type, status, created_at, updated_at, elapsed_ms "
                "from ar_tasks where book_id = :b and status in ('completed','failed','cancelled') "
                "order by updated_at desc limit 20"
            ),
            {"b": book_id},
        ).mappings().all()
        log_rows = _recent_logs(repository.engine, limit=int(logs)) if logs else []
    items = [_task_view(dict(r)) for r in rows]
    for row in items:
        if row["status"] == "running":
            row["progress_logs"] = [
                l for l in log_rows
                if (l.get("detail") or {}).get("task_id") == row["task_id"]
            ][:20]
    return {
        "book": dict(book),
        "active_count": len(items),
        "tasks": items,
        "finished_recent": [_task_view(dict(r)) for r in done_rows],
        "recent_logs": log_rows,
    }


@router.post("/activities/books/{book_id}/tasks/{task_id}/stop")
def stop_activity_task(
    book_id: int,
    task_id: str,
    settings: Settings = Depends(get_app_settings),
    repository: PostgresRepository = Depends(get_repository),
) -> dict[str, Any]:
    """停止一个正在运行的自适应任务（runner.cancel_task）。"""

    from sqlalchemy import text

    with repository.engine.connect() as connection:
        row = connection.execute(
            text("select task_id, book_id, task_type, status from ar_tasks where task_id = :t"),
            {"t": task_id},
        ).mappings().first()
    if row is None or int(row.get("book_id") or 0) != book_id:
        raise HTTPException(404, "task not found")
    from app.api.routes.adaptive import get_runner

    runner = get_runner(settings)
    outcome = runner.cancel_task(task_id)
    return {"ok": True, "task_id": task_id, "status": "cancelled", "outcome": outcome}


@router.get("/activities/usage")
def activities_usage(
    group_by: str = Query("day", pattern="^(day|task_type|model|book)$"),
    since_hours: float | None = Query(24, ge=0),
    repository: PostgresRepository = Depends(get_repository),
) -> dict[str, Any]:
    """全局最近 24 小时模型用量（token / 耗时 / 缓存 / 失败）。"""

    from app.services.adaptive.store import AdaptiveStore

    store = AdaptiveStore(repository.engine)
    data = store.llm_usage_summary(group_by=group_by, since_hours=since_hours)
    return {**data, "since_hours": since_hours}
