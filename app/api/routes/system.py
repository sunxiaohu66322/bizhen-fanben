from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Depends
from sqlalchemy import text

from app.api.dependencies import get_app_settings, get_repository
from app.config import Settings
from app.db.postgres import PostgresRepository

router = APIRouter(tags=["system"])

LOCK_FILE = Path("F:/Users/Administrator/.magnitude/llm.lock.json")


def _magnitude_root(base_url: str) -> str:
    """`http://host:10100/inference/v1` -> `http://host:10100`."""

    parsed = urlparse(base_url)
    if not parsed.scheme or not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}"


def _lock_state() -> dict[str, Any]:
    try:
        raw = LOCK_FILE.read_text(encoding="utf-8")
        data = json.loads(raw)
    except FileNotFoundError:
        return {"locked": False, "owner": None}
    except (OSError, ValueError):
        return {"locked": True, "owner": "unreadable", "raw": True}

    since = data.get("since")
    age = None
    if isinstance(since, (int, float)):
        age = round(time.time() - since, 1)
    return {
        "locked": True,
        "owner": data.get("owner"),
        "pid": data.get("pid"),
        "note": data.get("note"),
        "age_seconds": age,
    }


def _probe_magnitude(base_url: str, api_key: str = "") -> dict[str, Any]:
    root = _magnitude_root(base_url)
    out: dict[str, Any] = {"root": root, "reachable": False}
    if not root:
        out["error"] = "LLM_BASE_URL 未配置或格式不对"
        return out
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        with httpx.Client(timeout=6.0, headers=headers) as client:
            health = client.get(f"{root}/health")
            health.raise_for_status()
            body = health.json()
            state = body.get("state") or {}
            hardware = state.get("hardware") if isinstance(state, dict) else {}
            out.update({
                "reachable": True,
                "service": body.get("service"),
                "version": body.get("version"),
                "pid": body.get("pid"),
                "state": state.get("_tag") if isinstance(state, dict) else str(state),
                "gpu": (hardware or {}).get("gpuName"),
            })
            models = client.get(f"{root}/inference/v1/models")
            if models.status_code == 200:
                data = models.json().get("data") or []
                out["available_models"] = [
                    {"id": item.get("id"), "name": item.get("name")} for item in data[:8]
                ]
            else:
                out["models_status"] = models.status_code
    except Exception as exc:  # noqa: BLE001 - status must never raise
        out["error"] = f"{type(exc).__name__}: {exc}"[:240]
    return out


AGENT_ROOT = "http://host.docker.internal:7990"


@router.get("/system/backend/status")
def backend_status() -> dict[str, Any]:
    """两个底座的真实状态（由 Windows 侧模型控制台提供）。"""

    try:
        with httpx.Client(timeout=5.0) as client:
            response = client.get(f"{AGENT_ROOT}/status")
            response.raise_for_status()
            return {"ok": True, **(response.json() or {})}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"控制台不可用：{exc}"[:200]}


@router.post("/system/backend/{name}/{action}")
def backend_control(name: str, action: str) -> dict[str, Any]:
    """手动启动/停止底座。name=ollama|magnitude，action=start|stop。"""

    if name not in {"ollama", "magnitude"} or action not in {"start", "stop"}:
        return {"ok": False, "error": "只支持 ollama|magnitude 的 start|stop"}
    try:
        with httpx.Client(timeout=20.0) as client:
            response = client.post(f"{AGENT_ROOT}/{name}/{action}")
            response.raise_for_status()
            return response.json()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"控制台不可用：{exc}"[:200]}


@router.get("/logs/recent")
def recent_logs(
    limit: int = 120,
    level: str | None = None,
    repository: PostgresRepository = Depends(get_repository),
) -> dict[str, Any]:
    """全局最近日志：不选书也能看到整条流水线在干什么。"""

    from app.services import run_log

    rows = run_log.list_logs(repository.engine, level=level, limit=limit)
    return {"count": len(rows), "logs": rows}


@router.get("/pipeline/active")
def active_pipeline(
    repository: PostgresRepository = Depends(get_repository),
) -> dict[str, Any]:
    """每本书现在走到哪一步、卡在哪。页面顶部用这个显示"正在干嘛"。"""

    with repository.engine.connect() as connection:
        books = connection.execute(
            text(
                "select b.id, b.title, b.status, b.pipeline_note, "
                "b.current_version, b.total_chapters, b.total_scenes, "
                "(select j.stage from index_jobs j where j.book_id = b.id "
                " and j.status in ('running','leased','queued','retrying') "
                " order by j.id desc limit 1) as job_stage, "
                "(select j.status from index_jobs j where j.book_id = b.id "
                " and j.status in ('running','leased','queued','retrying') "
                " order by j.id desc limit 1) as job_status, "
                "(select j.done_items from index_jobs j where j.book_id = b.id "
                " and j.status in ('running','leased','queued','retrying') "
                " order by j.id desc limit 1) as job_done, "
                "(select j.total_items from index_jobs j where j.book_id = b.id "
                " and j.status in ('running','leased','queued','retrying') "
                " order by j.id desc limit 1) as job_total "
                "from books b order by b.id"
            )
        ).all()
    return {"books": [dict(row._mapping) for row in books]}


@router.get("/system/status")
def system_status(
    settings: Settings = Depends(get_app_settings),
    repository: PostgresRepository = Depends(get_repository),
) -> dict[str, Any]:
    """一处看全：模型底座、队列锁、数据库、向量库。页面顶部状态条用这个。"""

    dependencies: dict[str, Any] = {}
    try:
        with repository.engine.connect() as connection:
            connection.exec_driver_sql("select 1")
        dependencies["postgres"] = {"status": "ok"}
    except Exception as exc:  # noqa: BLE001
        dependencies["postgres"] = {"status": "error", "error": str(exc)[:160]}

    try:
        import httpx as _httpx

        with _httpx.Client(timeout=4.0) as client:
            client.get(f"{settings.qdrant_url}/collections").raise_for_status()
        dependencies["qdrant"] = {"status": "ok"}
    except Exception as exc:  # noqa: BLE001
        dependencies["qdrant"] = {"status": "error", "error": str(exc)[:160]}

    magnitude = _probe_magnitude(
        settings.llm_base_url,
        settings.llm_api_key.get_secret_value() if settings.llm_api_key else "",
    )
    fallback_url = (getattr(settings, "llm_fallback_base_url", "") or "").strip()
    fallback: dict[str, Any] = {"configured": bool(fallback_url), "root": fallback_url}
    if fallback_url:
        root = fallback_url.split("/v1")[0].rstrip("/")
        try:
            with httpx.Client(timeout=4.0) as client:
                fallback["reachable"] = (
                    client.get(f"{root}/v1/models").status_code == 200
                )
        except Exception:  # noqa: BLE001
            fallback["reachable"] = False
    model_matches = None
    if magnitude.get("available_models"):
        ids = [item.get("id") for item in magnitude["available_models"]]
        model_matches = settings.llm_model in ids

    llm = {
        "adapter": settings.llm_adapter,
        "base_url": settings.llm_base_url,
        "model": settings.llm_model,
        "disable_thinking": bool(getattr(settings, "llm_disable_thinking", False)),
        "model_in_catalog": model_matches,
        "distill_base_url": settings.distill_llm_base_url or settings.llm_base_url,
        "distill_model": settings.distill_llm_model or settings.llm_model,
    }

    ready = bool(magnitude.get("reachable")) and magnitude.get("state") in {"Ready", "ready", None}
    available = ready or bool(fallback.get("reachable"))
    return {
        "ok": available and model_matches is not False,
        "llm": llm,
        "magnitude": magnitude,
        "fallback": fallback,
        "queue": _lock_state(),
        "dependencies": dependencies,
    }
