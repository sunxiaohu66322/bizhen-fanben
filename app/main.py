from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse
from sqlalchemy.exc import ProgrammingError

from app.api.dependencies import close_app_resources, get_repository
from app.api.routes import (
    activities,
    adaptive,
    assemble,
    books,
    chain_page,
    control,
    direct_query,
    health,
    library,
    live,
    longform,
    longform_cards,
    longform_chain,
    longform_export,
    longform_outline,
    longform_rewrite,
    longform_seed,
    multi_search,
    observe,
    oneclick,
    prompts,
    provider,
    search,
    system,
)
from app.config import get_settings
from app.logging_config import configure_logging
from app.services import run_log
from app.utils.errors import NovelRagError


@asynccontextmanager
async def lifespan(_: FastAPI):
    configure_logging()
    settings = get_settings()
    repository = get_repository()
    run_log.bind_engine(repository.engine)
    # 上次进程中断的长篇分析/一键流程：标成未完成，点「一键补齐」即可续跑
    try:
        from app.db.longform_repo import LongformRepo

        LongformRepo(repository.engine).recover_running()
    except Exception:  # noqa: BLE001 - 表还没迁移时不影响启动
        logging.getLogger(__name__).warning("longform_recover_skipped", exc_info=True)
    try:
        from app.services.longform_chain import ChainService

        ChainService(repository=repository, settings=settings).recover_interrupted()
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).warning("chain_recover_skipped", exc_info=True)
    # 自适应拆书：上次中断的 running 任务回退为 pending，并恢复流水线子任务队列
    try:
        import json as _json

        from sqlalchemy import text as _text

        from app.services.adaptive.store import AdaptiveStore
        from app.api.routes.adaptive import get_runner

        adaptive_store = AdaptiveStore(repository.engine)
        adaptive_store.recover_running_tasks()
        runner = get_runner(settings)
        runner.start_watchdog()
        with repository.engine.connect() as connection:
            pending_rows = connection.execute(
                _text("select task_id, book_id, task_type, meta from ar_tasks "
                      "where status = 'pending' order by created_at")
            ).mappings().all()
        for row in pending_rows:
            meta = row["meta"] if isinstance(row["meta"], dict) else _json.loads(row["meta"] or "{}")
            if str(row["task_type"]) == "PIPELINE":
                continue
            # 流水线子任务，以及进程重启前正在跑的独立任务（如单本 ADULT_SCENE），都重新入队续跑
            runner.enqueue_task_record(int(row["book_id"]), str(row["task_id"]),
                                       str(row["task_type"]), (meta or {}).get("payload") or {})
    except Exception:  # noqa: BLE001 - 迁移未执行时不影响启动
        logging.getLogger(__name__).warning("adaptive_recover_skipped", exc_info=True)
    # 旧索引 worker 默认停用：只跑一键整条链（规则切章→长篇分析→大纲→细纲→人物卡→复写包→拆书资产）
    worker = None
    try:
        yield
    finally:
        if worker is not None:
            worker.stop()
        close_app_resources()


settings = get_settings()
app = FastAPI(title="novel-rag", version=settings.app_version, lifespan=lifespan)
app.include_router(health.router)
app.include_router(books.router, prefix=settings.api_prefix)
app.include_router(prompts.router, prefix=settings.api_prefix)
app.include_router(longform.router, prefix=settings.api_prefix)
app.include_router(longform_outline.router, prefix=settings.api_prefix)
app.include_router(longform_cards.router, prefix=settings.api_prefix)
app.include_router(longform_chain.router, prefix=settings.api_prefix)
app.include_router(longform_export.router, prefix=settings.api_prefix)
app.include_router(longform_rewrite.router, prefix=settings.api_prefix)
app.include_router(longform_seed.router, prefix=settings.api_prefix)
app.include_router(chain_page.router)
app.include_router(system.router, prefix=settings.api_prefix)
app.include_router(control.router, prefix=settings.api_prefix)
# 本地模型 / 网络 API 切换开关
app.include_router(provider.router, prefix=settings.api_prefix)
app.include_router(library.router, prefix=settings.api_prefix)
# 上游检索/拼装/观察路由先保留，后续清理时再摘掉
app.include_router(direct_query.router, prefix=settings.api_prefix)
app.include_router(search.router, prefix=settings.api_prefix)
app.include_router(multi_search.router, prefix=settings.api_prefix)
app.include_router(assemble.router, prefix=settings.api_prefix)
app.include_router(observe.router, prefix=settings.api_prefix)
# 自适应抽样拆书 + 定向复核修正（新增命名空间，不动旧 longform 路由）
app.include_router(adaptive.router, prefix=settings.api_prefix)
app.include_router(adaptive.page_router)
# 一键全分析 / 智能补齐 / 成果聚合
app.include_router(oneclick.router, prefix=settings.api_prefix)
# 活跃任务总览（所有书正在跑什么 / 单书进度日志 / 用量）
app.include_router(activities.router, prefix=settings.api_prefix)
# /live 真实进度（旧栈 progress_service.py 的等价物，无前缀）
app.include_router(live.router)


DOORPLATE = """# novel-rag-v2

项目：拆书 / 长篇分析 RAG 服务（旧 8000 栈已于 2026-12-15 迁移并卸载，数据全量并入本实例）
端口：8010（容器内 app 监听 8000，宿主映射 127.0.0.1:8010）
栈：FastAPI + Postgres 17 + Qdrant v1.19.1（三个 compose service）

## 入口
- /dashboard        观察台首页
- /adaptive         自适应拆书（快速抽样 / 范围细纲 / 定向校对与修正）
- /library          书目库（7 本书已迁入）
- /longform         长篇分析进度页
- /chain            总控页（一键跑完整链）
- /prompts          提示词管理
- /live             真实进度 JSON（原旧栈 progress_service.py 的等价物）
- /health           健康检查
- /docs             OpenAPI

## 数据
- Postgres: novel-rag-v2-postgres-1 / db=novel_rag user=rag
- Qdrant:   novel-rag-v2-qdrant-1 / collection=scenes_book_{id}_v1
- 文件:     data/books, data/converted, reports  (相对项目根)

## 外部依赖
- LLM 底座 host.docker.internal:8080（llama.cpp OpenAI 兼容）
- 嵌入 Ollama host.docker.internal:11434 / nomic-embed-text（768 维）
"""


@app.get("/llms.txt", include_in_schema=False)
def llms_txt() -> PlainTextResponse:
    return PlainTextResponse(DOORPLATE, headers={"Cache-Control": "public, max-age=60"})


@app.get("/", include_in_schema=False)
def index() -> RedirectResponse:
    return RedirectResponse(url="/dashboard")


@app.get("/dashboard", include_in_schema=False)
def dashboard() -> FileResponse:
    return FileResponse(
        Path(__file__).resolve().parents[1] / "dashboard" / "index.html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.get("/longform", include_in_schema=False)
def longform_page() -> FileResponse:
    return FileResponse(
        Path(__file__).resolve().parents[1] / "dashboard" / "longform.html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.get("/prompts", include_in_schema=False)
def prompts_page() -> FileResponse:
    return FileResponse(
        Path(__file__).resolve().parents[1] / "dashboard" / "prompts.html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.get("/library", include_in_schema=False)
def library_page() -> FileResponse:
    return FileResponse(
        Path(__file__).resolve().parents[1] / "dashboard" / "library.html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.exception_handler(NovelRagError)
async def novel_rag_error_handler(_: Request, exc: NovelRagError) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={"detail": str(exc), "error_type": exc.__class__.__name__},
    )


@app.exception_handler(ProgrammingError)
async def database_schema_error_handler(_: Request, exc: ProgrammingError) -> JSONResponse:
    if getattr(exc.orig, "sqlstate", None) == "42P01":
        return JSONResponse(
            status_code=503,
            content={"detail": "数据库缺少项目表。请先运行 migrations 下的迁移脚本。"},
        )
    return JSONResponse(status_code=500, content={"detail": "PostgreSQL 查询失败"})
