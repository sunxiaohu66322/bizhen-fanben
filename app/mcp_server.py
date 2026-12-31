"""stdio MCP server for Novel-RAG.

The MCP surface hides retrieval-query construction from the consuming agent.
An agent only states the scene it wants to write; the server plans the query,
searches the book set and returns an assembled prompt or structured fragments.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from anyio import to_thread
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from app.clients.llm_client import build_llm_client
from app.clients.ollama_client import OllamaClient
from app.clients.rerank_client import RerankClient
from app.config import Settings, get_settings, read_rerank_enabled
from app.db.postgres import PostgresDatabase, PostgresRepository
from app.db.qdrant import QdrantAdapter
from app.mcp_guide import INSTRUCTIONS, USAGE_GUIDE
from app.services import request_planner
from app.services.multi_search import MultiBookSearcher
from app.services.query_parser import QueryParser
from app.services.retriever import Retriever
from app.services.writing_reference import WritingReferenceService

mcp = MCPServer(
    name=get_settings().mcp_server_name,
    instructions=INSTRUCTIONS,
    version=get_settings().app_version,
)


def _tool_error(exc: Exception) -> ToolError:
    """Expose anticipated failures to the client model instead of a crash."""

    return ToolError(f"{type(exc).__name__}: {exc}")


async def _guarded(call: Callable[[], Any]) -> Any:
    try:
        return await to_thread.run_sync(call)
    except ToolError:
        raise
    except Exception as exc:  # noqa: BLE001 - convert into an MCP tool error
        raise _tool_error(exc) from exc


def _guarded_sync(call: Callable[[], Any]) -> Any:
    try:
        return call()
    except ToolError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _tool_error(exc) from exc


def _effective_settings(use_rerank: bool) -> Settings:
    base = get_settings()
    if not use_rerank:
        return base.model_copy(update={"rerank_enabled": False})
    try:
        enabled = read_rerank_enabled()
    except ValueError:
        enabled = bool(base.rerank_enabled)
    return base.model_copy(update={"rerank_enabled": enabled})


@contextmanager
def _repository() -> Iterator[PostgresRepository]:
    """Database-only context for read tools; no LLM or Ollama required."""

    settings = get_settings()
    database = PostgresDatabase.from_settings(settings)
    try:
        yield PostgresRepository(database)
    finally:
        database.dispose()


@contextmanager
def _search_services(use_rerank: bool) -> Iterator[
    tuple[PostgresRepository, WritingReferenceService, Settings]
]:
    settings = _effective_settings(use_rerank)
    database = PostgresDatabase.from_settings(settings)
    repository = PostgresRepository(database)
    qdrant = QdrantAdapter(settings=settings)
    ollama = OllamaClient(settings=settings)
    llm = None
    reranker = None
    try:
        llm = build_llm_client(settings)
        if settings.rerank_enabled:
            reranker = RerankClient(
                base_url=settings.ollama_url,
                model=settings.ollama_rerank_model,
                timeout_seconds=settings.rerank_timeout_seconds,
                concurrency=settings.rerank_concurrency,
            )
        parser = QueryParser(repository, llm, settings)
        retriever = Retriever(repository, qdrant, ollama, parser, settings)
        searcher = MultiBookSearcher(repository, retriever, settings, reranker)
        yield repository, WritingReferenceService(repository, searcher, settings), settings
    finally:
        if reranker is not None:
            reranker.close()
        if llm is not None:
            llm.close()
        ollama.close()
        qdrant.close()
        database.dispose()


def _search_sync(
    *,
    writing_goal: str,
    outline_context: str,
    constraints: dict[str, Any] | None,
    book_ids: list[int] | None,
    output: str,
    budget_chars: int | None,
    max_scenes: int | None,
    book_quota: int | None,
    use_rerank: bool,
    query: str | None = None,
) -> dict[str, Any]:
    with _search_services(use_rerank) as (repository, service, _settings):
        return service.search(
            writing_goal=writing_goal,
            outline_context=outline_context,
            constraints=constraints,
            book_ids=book_ids,
            output=output,
            budget_chars=budget_chars,
            max_scenes=max_scenes,
            book_quota=book_quota,
            query=query,
        )


def _scene_sync(book_id: int, version: int, scene_id: int) -> dict[str, Any]:
    with _repository() as repository:
        scene = repository.get_scene(scene_id)
        if (scene is None or int(scene["book_id"]) != book_id
                or int(scene["version"]) != version):
            raise ValueError("scene not found in requested book/version")
        return {
            "book_id": book_id,
            "version": version,
            "scene_id": int(scene["id"]),
            "scene_index_in_book": int(scene["scene_index_in_book"]),
            "chapter_start_index": int(scene["chapter_start_index"]),
            "chapter_end_index": int(scene["chapter_end_index"]),
            "char_count": int(scene["char_count"]),
            "reference_status": scene["reference_status"],
            "reference_score": scene.get("reference_score"),
            "summary": scene.get("summary"),
            "style_summary": scene.get("style_summary"),
            "usage_hint": scene.get("usage_hint"),
            "scene_type": scene.get("scene_type"),
            "technique": scene.get("technique"),
            "style_tags": scene.get("style_tags"),
            "emotion_tags": scene.get("emotion_tags"),
            "key_images": scene.get("key_images"),
            "narrative_func": scene.get("narrative_func"),
            "text": scene.get("text"),
        }


def _books_sync() -> list[dict[str, Any]]:
    with _repository() as repository:
        return [
            {
                "book_id": int(book["id"]),
                "title": book["title"],
                "author": book["author"],
                "status": book["status"],
                "current_version": int(book["current_version"] or 0),
                "total_scenes": int(book["total_scenes"] or 0),
                "selected_scenes": int(book["selected_scenes"] or 0),
            }
            for book in repository.list_books()
        ]


def _status_sync() -> dict[str, Any]:
    settings = get_settings()
    status: dict[str, Any] = {
        "postgres": "unknown",
        "qdrant": "unknown",
        "ollama": "unknown",
        "llm": "configured" if (
            settings.llm_base_url and settings.llm_model
        ) else "missing configuration",
        "index_worker_enabled": settings.index_worker_enabled,
        "ready_books": 0,
        "books": [],
    }
    # V4.1: 「configured」只说明填了地址；再实探一次本地 LLM 端点，避免端点已死却报正常。
    status["llm_provider"] = str(getattr(settings, "llm_provider", "local") or "local")
    status["llm_endpoint"] = {"url": str(settings.llm_base_url or ""), "reachable": None, "error": ""}
    if settings.llm_base_url:
        import urllib.error
        import urllib.request

        probe_url = str(settings.llm_base_url).rstrip("/") + "/models"
        try:
            request = urllib.request.Request(probe_url, method="GET")
            with urllib.request.urlopen(request, timeout=4) as response:
                status["llm_endpoint"]["reachable"] = 200 <= response.status < 300
        except Exception as exc:  # noqa: BLE001
            status["llm_endpoint"]["reachable"] = False
            status["llm_endpoint"]["error"] = str(exc)[:160]
    if status["llm_provider"] == "api" or status["llm_endpoint"]["reachable"] is False:
        status["llm_effective"] = (
            f"api:{getattr(settings, 'llm_anthropic_model', '')}"
            if status["llm_provider"] == "api"
            else f"fallback:{getattr(settings, 'llm_fallback_model', '') or 'none'}"
        )
    else:
        status["llm_effective"] = str(settings.llm_model or "")
    try:
        database = PostgresDatabase.from_settings(settings)
        try:
            database.ping()
            repository = PostgresRepository(database)
            books = repository.list_books()
            status["postgres"] = "ok"
            status["ready_books"] = sum(
                1 for book in books
                if str(book["status"]) == "ready"
                and int(book["current_version"] or 0) > 0
            )
            status["books"] = [
                {"book_id": int(book["id"]), "title": book["title"],
                 "status": book["status"],
                 "current_version": int(book["current_version"] or 0)}
                for book in books
            ]
        finally:
            database.dispose()
    except Exception as exc:  # noqa: BLE001
        status["postgres"] = f"error: {exc}"
    try:
        qdrant = QdrantAdapter(settings=settings)
        try:
            qdrant.ping()
            status["qdrant"] = "ok"
        finally:
            qdrant.close()
    except Exception as exc:  # noqa: BLE001
        status["qdrant"] = f"error: {exc}"
    try:
        ollama = OllamaClient(settings=settings)
        try:
            ollama.ping()
            status["ollama"] = "ok"
        finally:
            ollama.close()
    except Exception as exc:  # noqa: BLE001
        status["ollama"] = f"error: {exc}"
    return status


@mcp.tool()
async def search_writing_references(
    writing_goal: str,
    outline_context: str = "",
    constraints: dict[str, Any] | None = None,
    book_ids: list[int] | None = None,
    output: str = "prompt",
    budget_chars: int | None = None,
    max_scenes: int | None = None,
    book_quota: int | None = None,
    use_rerank: bool = False,
) -> dict[str, Any]:
    """Find writing references for a scene you want to write.

    Provide the writing goal and optional outline/constraints; the server builds
    the retrieval query, searches the selected books and returns an assembled
    prompt (default) and/or structured fragments. It never generates prose.
    """

    return await _guarded(lambda: _search_sync(
        writing_goal=writing_goal,
        outline_context=outline_context,
        constraints=constraints,
        book_ids=book_ids,
        output=output,
        budget_chars=budget_chars,
        max_scenes=max_scenes,
        book_quota=book_quota,
        use_rerank=use_rerank,
    ))


@mcp.tool()
def plan_writing_query(
    writing_goal: str,
    outline_context: str = "",
    constraints: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Preview the retrieval query built from a writing brief without searching."""

    return _guarded_sync(lambda: request_planner.plan_writing_query(
        writing_goal=writing_goal,
        outline_context=outline_context,
        constraints=constraints,
        max_chars=get_settings().query_max_chars,
    ))


@mcp.tool()
async def build_reference_prompt(
    query: str,
    task: str = "",
    book_ids: list[int] | None = None,
    output: str = "prompt",
    budget_chars: int | None = None,
    max_scenes: int | None = None,
    book_quota: int | None = None,
    use_rerank: bool = False,
) -> dict[str, Any]:
    """Advanced: use a ready-made retrieval query and return assembled output."""

    return await _guarded(lambda: _search_sync(
        writing_goal=task or query,
        outline_context="",
        constraints=None,
        book_ids=book_ids,
        output=output,
        budget_chars=budget_chars,
        max_scenes=max_scenes,
        book_quota=book_quota,
        use_rerank=use_rerank,
        query=query,
    ))


@mcp.tool()
async def get_scene(book_id: int, version: int, scene_id: int) -> dict[str, Any]:
    """Read one scene with its annotation from the archive layer."""

    return await _guarded(lambda: _scene_sync(book_id, version, scene_id))


@mcp.tool()
async def list_books() -> dict[str, Any]:
    """List indexed books and their current versions."""

    books = await _guarded(_books_sync)
    return {"count": len(books), "books": books}


@mcp.tool()
async def get_service_status() -> dict[str, Any]:
    """Check database, Qdrant, Ollama and LLM configuration before searching."""

    return await _guarded(_status_sync)


@mcp.tool()
def get_usage_guide() -> str:
    """Return the guide that explains how to phrase requests to this server."""

    return USAGE_GUIDE


@mcp.resource("novel-rag://usage-guide", mime_type="text/markdown")
def usage_guide_resource() -> str:
    """How to call Novel-RAG and use the returned prompt or fragments."""

    return USAGE_GUIDE


@mcp.prompt()
def writing_reference_brief(writing_goal: str) -> str:
    """Guidance for an agent preparing a Novel-RAG request."""

    return (
        "调用 Novel-RAG 的 `search_writing_references`，只提交你想写的内容，"
        "不要自己拼检索标签。\n\n"
        f"写作目标：{writing_goal}\n\n"
        "建议参数：writing_goal（上述目标）、outline_context（该场景在细纲中的上下文）、"
        "constraints（情绪/句式/视角/避免项）。默认 output=prompt，"
        "拿到 prompt.text 后直接交给写作模型；服务状态可用 get_service_status 检查。\n\n"
        f"完整说明：\n{USAGE_GUIDE}"
    )



# ---------------------------------------------------------------------------
# Adaptive analysis control + data retrieval (HTTP API bridge, /api/v1)
# ---------------------------------------------------------------------------
def _analysis_api_url(path: str) -> str:
    import os

    base = (os.environ.get("NOVELRAG_API_BASE") or "http://127.0.0.1:8000/api/v1").rstrip("/")
    if path.startswith("http://") or path.startswith("https://"):
        return path
    if not path.startswith("/"):
        path = "/" + path
    return base + path


def _analysis_api(method: str, path: str, payload: dict[str, Any] | None = None,
                  timeout: float = 120.0) -> Any:
    import json
    import urllib.error
    import urllib.request

    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        _analysis_api_url(path), data=data, method=method.upper(), headers=headers,
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            return json.loads(raw.decode("utf-8")) if raw else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(body)
            detail = parsed.get("detail", body) if isinstance(parsed, dict) else parsed
        except Exception:  # noqa: BLE001
            detail = body
        raise ValueError(f"Novel-RAG API HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise ValueError(f"Novel-RAG API 连接失败（{_analysis_api_url(path)}）：{exc}") from exc


def _normalize_ranges(ranges: list[Any] | None) -> list[list[int]] | None:
    if not ranges:
        return None
    out: list[list[int]] = []
    for item in ranges:
        if isinstance(item, str) and "-" in item:
            left, right = item.split("-", 1)
            out.append([int(left), int(right)])
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            out.append([int(item[0]), int(item[1])])
        else:
            raise ValueError(f"无法解析章节范围：{item!r}（用 [start, end] 或 'start-end'）")
    return out


@mcp.tool()
def get_analysis_status(book_id: int) -> dict[str, Any]:
    """查看一本书的自适应拆书状态：步骤、缺失步骤、是否有任务在跑、各资产计数。

    返回精简状态（不含大段分析成果）；要成果正文请调用 get_analysis_results。
    """

    data = _guarded_sync(lambda: _analysis_api("GET", f"/books/{book_id}/analyze-all/status"))
    keys = ("book", "snapshot", "steps", "missing_steps", "active",
            "pipeline", "running_tasks", "counts")
    return {key: data.get(key) for key in keys if key in data}


@mcp.tool()
def get_analysis_results(book_id: int, section: str = "all") -> dict[str, Any]:
    """获取拆书产出的聚合结果。

    section=all（全部）/ overall_style（文风）/ wenxi（文戏）/
    xingxi（性爱戏）/ adaptive（粗纲、人物、细纲、事件卡等）/ exports（导出记录）。
    """

    data = _guarded_sync(lambda: _analysis_api("GET", f"/books/{book_id}/analyze-all/status"))
    results = data.get("results") or {}
    if section and section != "all":
        if section not in results:
            raise ValueError(f"未知 section={section!r}；可用：all, {', '.join(results.keys())}")
        return {section: results[section]}
    return results


@mcp.tool()
def get_analysis_assets(
    book_id: int,
    asset_type: str | None = None,
    status: str | None = None,
    include_content: bool = False,
    limit: int = 200,
) -> dict[str, Any]:
    """列出拆书资产（style_profile / chapter_outline / character_profile 等）。

    include_content=False 只返回元数据；=True 时带出每条资产的 content 正文。
    """

    from urllib.parse import urlencode

    query: dict[str, Any] = {"limit": max(1, min(int(limit), 2000))}
    if asset_type:
        query["asset_type"] = asset_type
    if status:
        query["status"] = status
    suffix = "?" + urlencode(query)
    data = _guarded_sync(lambda: _analysis_api("GET", f"/books/{book_id}/adaptive/assets{suffix}"))
    assets = data.get("assets") or []
    if not include_content:
        assets = [{k: v for k, v in item.items() if k not in ("content",)} for item in assets]
    return {"count": data.get("count", len(assets)), "assets": assets}


@mcp.tool()
def get_analysis_asset(book_id: int, asset_id: str) -> dict[str, Any]:
    """读取单个拆书资产的完整内容、历史修订与依赖关系。"""

    return _guarded_sync(lambda: _analysis_api(
        "GET", f"/books/{book_id}/adaptive/assets/{asset_id}",
    ))


@mcp.tool()
def start_analysis(
    book_id: int,
    mode: str = "full",
    steps: list[str] | None = None,
    ranges: list[Any] | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """启动拆书任务。

    mode=full：一键全分析（默认全链）；mode=fill：只补缺失/失败步骤；
    mode=pipeline：按 steps 指定的子集启动（steps 如 ["STYLE_SAMPLE","PLOT_SKIM"]，
    ranges 如 [[1,50]] 或 ["1-50"]）。
    """

    mode_norm = (mode or "full").strip().lower()
    config = config or {}
    parsed_ranges = _normalize_ranges(ranges)
    if mode_norm in ("full", "analyze", "analyze-all", "analyze_all"):
        payload: dict[str, Any] = {"config": config}
        if parsed_ranges:
            payload["ranges"] = parsed_ranges
        return _guarded_sync(lambda: _analysis_api(
            "POST", f"/books/{book_id}/analyze-all", payload,
        ))
    if mode_norm == "fill":
        payload = {"config": config}
        if parsed_ranges:
            payload["ranges"] = parsed_ranges
        return _guarded_sync(lambda: _analysis_api(
            "POST", f"/books/{book_id}/analyze-all/fill", payload,
        ))
    if mode_norm == "pipeline":
        payload = {"config": config}
        if steps:
            payload["steps"] = [str(step).strip().upper() for step in steps if str(step).strip()]
        if parsed_ranges:
            payload["ranges"] = parsed_ranges
        return _guarded_sync(lambda: _analysis_api(
            "POST", f"/books/{book_id}/adaptive/pipeline", payload,
        ))
    raise ValueError("mode 只能是 full / fill / pipeline")


@mcp.tool()
def control_analysis(book_id: int, action: str) -> dict[str, Any]:
    """暂停 / 恢复 / 停止一本书的全部自适应任务。action=pause|resume|stop。"""

    action_norm = (action or "").strip().lower()
    if action_norm not in {"pause", "resume", "stop"}:
        raise ValueError("action 只能是 pause / resume / stop")
    return _guarded_sync(lambda: _analysis_api(
        "POST", f"/books/{book_id}/adaptive/{action_norm}", {},
    ))


@mcp.tool()
def get_analysis_tasks(
    book_id: int,
    status: str | None = None,
    task_type: str | None = None,
    include_result: bool = False,
    limit: int = 50,
) -> dict[str, Any]:
    """列出某本书的分析任务（可按 status / task_type 过滤）。"""

    from urllib.parse import urlencode

    query: dict[str, Any] = {"limit": max(1, min(int(limit), 500))}
    if status:
        query["status"] = status
    if task_type:
        query["task_type"] = task_type
    data = _guarded_sync(lambda: _analysis_api(
        "GET", f"/books/{book_id}/adaptive/tasks?{urlencode(query)}",
    ))
    tasks = data.get("tasks") or []
    if not include_result:
        tasks = [{k: v for k, v in task.items() if k != "result"} for task in tasks]
    return {"tasks": tasks}


@mcp.tool()
def get_analysis_task(book_id: int, task_id: str) -> dict[str, Any]:
    """读取单个分析任务详情（进度、结果、错误）。"""

    return _guarded_sync(lambda: _analysis_api(
        "GET", f"/books/{book_id}/adaptive/tasks/{task_id}",
    ))


@mcp.tool()
def control_task(book_id: int, task_id: str, action: str) -> dict[str, Any]:
    """控制单个任务：action=pause|resume|cancel。"""

    action_norm = (action or "").strip().lower()
    if action_norm not in {"pause", "resume", "cancel"}:
        raise ValueError("action 只能是 pause / resume / cancel")
    return _guarded_sync(lambda: _analysis_api(
        "POST", f"/books/{book_id}/adaptive/tasks/{task_id}/{action_norm}", {},
    ))


@mcp.tool()
def start_outline(book_id: int, chapter_start: int, chapter_end: int,
                  config: dict[str, Any] | None = None) -> dict[str, Any]:
    """为指定章节范围生成/补充分章细纲（OUTLINE_RANGE 独立任务）。"""

    payload = {"chapter_start": int(chapter_start), "chapter_end": int(chapter_end),
               "config": config or {}}
    return _guarded_sync(lambda: _analysis_api(
        "POST", f"/books/{book_id}/adaptive/outline", payload,
    ))


@mcp.tool()
def get_outline_ranges(book_id: int) -> dict[str, Any]:
    """查看已生成的细纲章节范围和默认范围。"""

    return _guarded_sync(lambda: _analysis_api(
        "GET", f"/books/{book_id}/adaptive/outline-ranges",
    ))


@mcp.tool()
def export_analysis(book_id: int, mode: str = "initial", validate: bool = True) -> dict[str, Any]:
    """导出拆书包（zip）：mode=initial|incremental|correction。返回 zip 路径和下载 URL。"""

    mode_norm = (mode or "initial").strip().lower()
    if mode_norm not in {"initial", "incremental", "correction"}:
        raise ValueError("mode 只能是 initial / incremental / correction")
    return _guarded_sync(lambda: _analysis_api(
        "POST", f"/books/{book_id}/adaptive/export/{mode_norm}", {"validate": bool(validate)},
    ))


@mcp.tool()
def list_analysis_exports(book_id: int) -> dict[str, Any]:
    """列出某本书已生成的全部导出包。"""

    return _guarded_sync(lambda: _analysis_api(
        "GET", f"/books/{book_id}/adaptive/exports",
    ))


@mcp.tool()
def get_llm_usage(
    book_id: int | None = None,
    task_type: str | None = None,
    since_hours: float | None = None,
    group_by: str = "task_type",
) -> dict[str, Any]:
    """模型用量统计：按任务类型 / 模型 / 天 / 书汇总 token、耗时、缓存命中与失败数。"""

    from urllib.parse import urlencode

    query: dict[str, Any] = {"group_by": group_by}
    if book_id is not None:
        query["book_id"] = int(book_id)
    if task_type:
        query["task_type"] = task_type
    if since_hours is not None:
        query["since_hours"] = float(since_hours)
    return _guarded_sync(lambda: _analysis_api(
        "GET", f"/adaptive/usage?{urlencode(query)}",
    ))


@mcp.tool()
def get_progress_logs(
    book_id: int | None = None,
    task_id: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """自适应拆书的进度日志（拆到第几章 / 第几批 / 每次模型调用与耗时）。"""

    from urllib.parse import urlencode

    query: dict[str, Any] = {"limit": max(1, min(int(limit), 1000))}
    if book_id is not None:
        query["book_id"] = int(book_id)
    if task_id:
        query["task_id"] = task_id
    return _guarded_sync(lambda: _analysis_api(
        "GET", f"/adaptive/progress-logs?{urlencode(query)}",
    ))


@mcp.tool()
def get_recent_logs(
    limit: int = 100,
    level: str | None = None,
    book_id: int | None = None,
    stage: str | None = None,
    contains: str | None = None,
) -> dict[str, Any]:
    """全局最近日志（可按 level / book_id / stage / 关键字过滤）。"""

    from urllib.parse import urlencode

    query: dict[str, Any] = {"limit": max(1, min(int(limit), 1000))}
    if level:
        query["level"] = level
    if book_id is not None:
        query["book_id"] = int(book_id)
    if stage:
        query["stage"] = stage
    if contains:
        query["contains"] = contains
    return _guarded_sync(lambda: _analysis_api(
        "GET", f"/logs/recent?{urlencode(query)}",
    ))



@mcp.tool()
def get_active_tasks(logs: int = 5) -> dict[str, Any]:
    """所有书当前正在跑的自适应任务（running / pending / paused）与进度，附带最近进度日志。"""

    from urllib.parse import urlencode

    return _guarded_sync(lambda: _analysis_api(
        "GET", f"/activities?{urlencode({'logs': int(logs)})}",
    ))


@mcp.tool()
def get_book_activity(book_id: int, logs: int = 50) -> dict[str, Any]:
    """单本书当前在跑的任务、该任务的进度日志与最近已完成任务。"""

    from urllib.parse import urlencode

    return _guarded_sync(lambda: _analysis_api(
        "GET", f"/activities/books/{int(book_id)}?{urlencode({'logs': int(logs)})}",
    ))


@mcp.tool()
def stop_activity_task(book_id: int, task_id: str) -> dict[str, Any]:
    """停止一本书正在运行的自适应任务（按 task_id）。"""

    return _guarded_sync(lambda: _analysis_api(
        "POST", f"/activities/books/{int(book_id)}/tasks/{task_id}/stop", {},
    ))


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
