"""总控页：一次跑完整条链（索引 → 分析 → 大纲 → 细纲 → 人物卡），也可单独重跑某一步。

页面 /chain，接口 /api/v1/longform/chain、/api/v1/books/{id}/chain。
"""

import os
from pathlib import Path

from fastapi.responses import FileResponse

from app.api.dependencies import get_app_settings, get_repository
from app.db.longform_repo import LongformRepo
from app.db.postgres import PostgresRepository
from app.services import run_log
from app.services.longform_chain import ChainService
from app.services.longform import pipeline as lf_pipeline
from app.api.routes.longform import build_longform_client
from fastapi import APIRouter, Depends, HTTPException

from app.config import Settings

router = APIRouter(tags=["chain-page"])

# 容器内 app 恒监听 8000（宿主映射成 8010），旧栈卸载后这个基址依然有效；
# 需要换时用 INTERNAL_API_BASE 覆盖，不再写死在四处调用里。
INTERNAL_API_BASE = os.environ.get("INTERNAL_API_BASE", "http://127.0.0.1:8000").rstrip("/")


@router.get("/chain", include_in_schema=False)
def chain_page() -> FileResponse:
    # main.py 用的是 parents[1]/dashboard；路由文件多一层 api/routes，同样要用 parents[3]
    return FileResponse(
        Path(__file__).resolve().parents[3] / "dashboard" / "chain.html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@router.post("/api/v1/books/{book_id}/chain/step/{step}")
@router.post("/books/{book_id}/chain/step/{step}")
def rerun_step(
    book_id: int,
    step: str,
    repository: PostgresRepository = Depends(get_repository),
    settings: Settings = Depends(get_app_settings),
) -> dict:
    """单独重跑某一步：analysis / outline / beats / cards。"""

    latest = ChainService(repository=repository, settings=settings).latest(book_id)
    if latest is None or not latest.get("run_id"):
        raise HTTPException(409, "这条书还没有跑过一键流程，没有可重跑的 run")
    run_id = int(latest["run_id"])
    if step == "analysis":
        repo = LongformRepo(repository.engine)
        client = build_longform_client(settings)
        try:
            pipeline = lf_pipeline.LongformPipeline(
                engine=repository.engine, settings=settings, llm_client=client, repo=repo)
            from app.api.routes.longform import _start_thread
            
            repo.set_status(run_id, "running", stage="map")
            _start_thread(run_id, repository.engine, settings)
            return {"run_id": run_id, "step": step, "status": "running"}
        finally:
            client.close()
    if step == "cards":
        import httpx

        resp = httpx.post(f"{INTERNAL_API_BASE}/api/v1/longform/runs/{run_id}/cards?limit=8", timeout=30)
        return {"run_id": run_id, "step": step, "status": resp.status_code}
    if step in {"outline", "beats"}:
        import httpx

        resp = httpx.post(f"{INTERNAL_API_BASE}/api/v1/longform/runs/{run_id}/{step}", timeout=30)
        return {"run_id": run_id, "step": step, "status": resp.status_code}
    if step == "pack":
        import httpx

        resp = httpx.post(f"{INTERNAL_API_BASE}/api/v1/longform/runs/{run_id}/rewrite-pack", timeout=900)
        return {"run_id": run_id, "step": step, "status": resp.status_code}
    if step == "export":
        import httpx

        resp = httpx.post(f"{INTERNAL_API_BASE}/api/v1/longform/runs/{run_id}/export", timeout=60)
        return {"run_id": run_id, "step": step, "status": resp.status_code}
    raise HTTPException(422, f"未知步骤：{step}")


@router.get("/books/{book_id}/overview")
def book_overview(
    book_id: int,
    repository: PostgresRepository = Depends(get_repository),
    settings: Settings = Depends(get_app_settings),
) -> dict:
    """一本书的完整阶段时间线：索引 8 段 + 长篇分析 3 段，前端直接渲染进度条。"""

    from sqlalchemy import text as _text

    from app.services.longform_chain import ChainService

    book = repository.get_book(book_id)
    if book is None:
        raise HTTPException(404, "book not found")

    with repository.engine.connect() as connection:
        jobs = connection.execute(
            _text(
                "select id, stage, status, done_items, total_items, started_at, finished_at, "
                "error_message from index_jobs where book_id = :b order by id"
            ),
            {"b": book_id},
        ).mappings().all()
    chain = ChainService(repository=repository, settings=settings).latest(book_id) or {}
    steps = chain.get("steps") or {}
    if isinstance(steps, str):
        try:
            steps = json.loads(steps)
        except json.JSONDecodeError:
            steps = {}

    def elapsed(job) -> int:
        if not job or not job.get("started_at"):
            return 0
        start = job["started_at"]
        end = job.get("finished_at")
        if end is None:
            end = None
        try:
            from datetime import datetime, timezone

            start_dt = start if hasattr(start, "timestamp") else datetime.fromisoformat(str(start))
            end_dt = (end if hasattr(end, "timestamp") else datetime.fromisoformat(str(end))) if end else datetime.now(timezone.utc)
            return max(0, int((end_dt - start_dt).total_seconds() * 1000))
        except Exception:  # noqa: BLE001
            return 0

    latest_job = {}
    for job in jobs:
        latest_job[job["stage"]] = dict(job)

    stage_map = [
        ("prepare", ["prepare_text", "convert"], "准备文件"),
        ("split", ["split"], "切分场景"),
        ("screen", ["screen"], "质量全筛"),
        ("evaluate", ["evaluate"], "参考价值评估"),
        ("annotate", ["annotate"], "深度标注"),
        ("embed", ["embed"], "向量化"),
        ("store", ["store"], "写入索引"),
        ("sync", ["sync"], "激活版本"),
    ]
    timeline = []
    for key, stages, label in stage_map:
        job = next((latest_job[s] for s in stages if latest_job.get(s)), None)
        timeline.append({
            "key": key,
            "label": label,
            "status": (job or {}).get("status") or "pending",
            "elapsedMs": elapsed(job),
            "done": (job or {}).get("done_items"),
            "total": (job or {}).get("total_items"),
            "error": (job or {}).get("error_message") or "",
        })
    for key, label in (("analysis", "长篇分析"), ("outline", "大纲"), ("beats", "细纲"), ("cards", "人物卡")):
        value = steps.get(key) or "pending"
        timeline.append({
            "key": key, "label": label, "status": value,
            "elapsedMs": 0, "done": None, "total": None, "error": "",
        })

    return {
        "book": {"id": book["id"], "title": book["title"], "status": book["status"],
                 "current_version": book["current_version"]},
        "chain": {"id": chain.get("id"), "status": chain.get("status"),
                  "stage": chain.get("stage"), "run_id": chain.get("run_id")},
        "timeline": timeline,
    }


@router.get("/api/v1/longform/chain/{pipeline_id}/log")
@router.get("/longform/chain/{pipeline_id}/log")
def chain_log(
    pipeline_id: int,
    limit: int = 120,
    repository: PostgresRepository = Depends(get_repository),
) -> dict:
    """一键流程的运行日志：流程状态 + 当前 run 批进度 + 运行日志行。"""

    import json as _json

    from sqlalchemy import text as _text

    limit = max(10, min(int(limit or 120), 500))
    with repository.engine.connect() as connection:
        row = connection.execute(
            _text("select * from longform_pipelines where id = :id"), {"id": pipeline_id},
        ).mappings().first()
        if row is None:
            raise HTTPException(404, "pipeline not found")
        pipeline = dict(row)
        steps = pipeline.get("steps") or {}
        if isinstance(steps, str):
            try:
                steps = _json.loads(steps)
            except ValueError:
                steps = {}
        book = connection.execute(
            _text("select id, title from books where id = :id"),
            {"id": pipeline["book_id"]},
        ).mappings().first() or {}
        run = None
        if pipeline.get("run_id"):
            run_row = connection.execute(
                _text(
                    "select id, status, stage, completed_batches, total_batches, failed_batches, "
                    "coverage, error, created_at, updated_at from longform_runs where id = :id"
                ),
                {"id": pipeline["run_id"]},
            ).mappings().first()
            if run_row:
                run = dict(run_row)
        logs = []
        since = pipeline.get("created_at")
        if since is not None:
            rows = connection.execute(
                _text(
                    "select id, created_at, level, stage, message, elapsed_ms, detail "
                    "from run_logs where created_at >= :since "
                    "and (book_id = :b or (book_id is null and (detail->>'book_id') = :btext)) "
                    "order by id desc limit :limit"
                ),
                {"since": since, "b": pipeline["book_id"], "btext": str(pipeline["book_id"]),
                 "limit": limit},
            ).mappings().all()
            logs = [dict(r) for r in rows]
    return {
        "pipeline": {
            "id": pipeline["id"], "book_id": pipeline["book_id"],
            "status": pipeline["status"], "stage": pipeline["stage"],
            "run_id": pipeline.get("run_id"), "steps": steps,
            "error": pipeline.get("error") or "",
            "created_at": pipeline.get("created_at"),
            "updated_at": pipeline.get("updated_at"),
            "finished_at": pipeline.get("finished_at"),
        },
        "book": {"id": book.get("id"), "title": book.get("title") or ""},
        "run": run,
        "logs": logs,
    }

