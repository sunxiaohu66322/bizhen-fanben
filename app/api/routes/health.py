from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from app.api.dependencies import get_app_settings, get_database
from app.config import Settings, uses_network_api
from app.db.postgres import PostgresDatabase

router = APIRouter()


def _check(callable_: Any) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        callable_()
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "error",
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "error": str(exc)[:500],
        }
    return {
        "status": "ok",
        "latency_ms": round((time.perf_counter() - started) * 1000, 2),
    }


@router.get("/health")
def health(
    settings: Settings = Depends(get_app_settings),
    database: PostgresDatabase = Depends(get_database),
) -> JSONResponse:
    """8010 精简版：只需要 Postgres 与聊天主模型，不再依赖 Qdrant / Ollama。"""

    dependencies: dict[str, Any] = {"postgres": _check(database.ping)}
    api_mode = uses_network_api(settings)
    if api_mode:
        llm_configured = bool(
            settings.llm_anthropic_base_url
            and settings.llm_anthropic_model
            and settings.llm_anthropic_api_key.get_secret_value()
        )
        adapter = "anthropic_messages"
    else:
        llm_configured = settings.llm_adapter == "codex_exec" or bool(
            settings.llm_base_url and settings.llm_model
        )
        adapter = settings.llm_adapter
    dependencies["llm"] = {
        "status": "configured" if llm_configured else "not_configured",
        "adapter": adapter,
    }

    if dependencies["postgres"]["status"] != "ok":
        status, http_status = "unhealthy", 503
    elif not llm_configured:
        status, http_status = "degraded", 200
    else:
        status, http_status = "ok", 200

    return JSONResponse(
        status_code=http_status,
        content={
            "status": status,
            "version": settings.app_version,
            "dependencies": dependencies,
        },
    )
