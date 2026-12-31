from __future__ import annotations

import json
import os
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

# ── 本机模型管理台（9100）与推理底座（8080）──────────────────────────────
# 容器里访问 Windows 侧服务走 host.docker.internal（compose 已把它钉到 WSL 网关）。
# 以前这里写死 7990 控制台；那台机器一停，「底座控制」整片状态和按钮就全是错的。
LOCAL_CONSOLE = os.environ.get("LOCAL_CONSOLE_BASE", "http://host.docker.internal:9100").rstrip("/")
STRATA_ROOT = os.environ.get("STRATA_ROOT", "http://host.docker.internal:8080").rstrip("/")
OLLAMA_ROOT = os.environ.get("OLLAMA_ROOT", "http://host.docker.internal:11434").rstrip("/")

#: 9100 后端名 → 页面显示名 + 角色
BASE_META: dict[str, dict[str, str]] = {
    "strata": {"label": "Strata 底座（主模型）", "role": "chat"},
    "magnitude": {"label": "Magnitude 底座", "role": "chat"},
    "llamacpp": {"label": "llama.cpp 底座", "role": "chat"},
    "comfyui": {"label": "ComfyUI（画图/换脸）", "role": "image"},
    "huanlian": {"label": "换脸台", "role": "image"},
    "stt": {"label": "STT 转写", "role": "asr"},
    "freevideo": {"label": "FreeVideo", "role": "video"},
}

#: 模型 id → 人看得懂的名字（页头显示用）
MODEL_LABELS: dict[str, str] = {
    "qwen3.6-35b-a3b-custom-joyfox-qwen3-6-35b-a3b-rp-aggressive": "JoyFox Qwen3.6-35B-A3B（RP）",
}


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


def _console_get(path: str, timeout: float = 30.0) -> Any:
    with httpx.Client(timeout=timeout) as client:
        response = client.get(f"{LOCAL_CONSOLE}{path}")
        response.raise_for_status()
        return response.json()


def _probe_health(root: str, api_key: str = "") -> dict[str, Any]:
    """问推理底座自己的 /health。

    Strata 回 {"status":"ok","max_context":131072,"model":...,"service":"strata"}；
    Magnitude 回 {"service":"magnitude-acn","state":{"_tag":"Ready"}}。
    两种都认，别再按某一种的字段名去判死另一种。
    """

    out: dict[str, Any] = {"root": root, "reachable": False}
    if not root:
        out["error"] = "LLM_BASE_URL 未配置或格式不对"
        return out
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        with httpx.Client(timeout=10.0, headers=headers) as client:
            health = client.get(f"{root}/health")
            health.raise_for_status()
            body = health.json() or {}
    except Exception as exc:  # noqa: BLE001 - 状态查询永远不许抛
        out["error"] = f"{type(exc).__name__}: {exc}"[:240]
        return out

    if str(body.get("status") or "").lower() == "ok":
        models: list[str] = []
        try:
            with httpx.Client(timeout=8.0, headers=headers) as client:
                resp = client.get(f"{root}/v1/models")
                if resp.status_code == 200:
                    models = [item.get("id") for item in (resp.json().get("data") or [])]
        except Exception:  # noqa: BLE001
            pass
        out.update({
            "reachable": True,
            "service": body.get("service") or "strata",
            "state": "Ready" if body.get("loaded", True) else "Loading",
            "max_context": body.get("max_context"),
            "model": body.get("model"),
            "available_models": models,
        })
        return out

    state = body.get("state") or {}
    hardware = state.get("hardware") if isinstance(state, dict) else {}
    out.update({
        "reachable": True,
        "service": body.get("service"),
        "version": body.get("version"),
        "pid": body.get("pid"),
        "state": state.get("_tag") if isinstance(state, dict) else str(state),
        "gpu": (hardware or {}).get("gpuName"),
        "max_context": body.get("max_context"),
    })
    try:
        with httpx.Client(timeout=8.0, headers=headers) as client:
            models_resp = client.get(f"{root}/inference/v1/models")
            if models_resp.status_code == 200:
                data = models_resp.json().get("data") or []
                out["available_models"] = [item.get("id") for item in data[:8]]
    except Exception:  # noqa: BLE001
        pass
    return out


def _ollama_status() -> dict[str, Any]:
    try:
        with httpx.Client(timeout=6.0) as client:
            tags = client.get(f"{OLLAMA_ROOT}/api/tags")
            tags.raise_for_status()
            models = [m.get("name") for m in (tags.json().get("models") or [])]
        return {"reachable": True, "root": OLLAMA_ROOT, "models": models}
    except Exception as exc:  # noqa: BLE001
        return {
            "reachable": False,
            "root": OLLAMA_ROOT,
            "error": f"{type(exc).__name__}: {exc}"[:200],
        }


def _model_label(model: str | None, ctx: int | None) -> str:
    name = MODEL_LABELS.get(str(model or ""), str(model or "未配置"))
    if isinstance(ctx, int) and ctx > 0:
        return f"{name} · {ctx // 1024}K"
    return name


@router.get("/system/backend/status")
def backend_status(settings: Settings = Depends(get_app_settings)) -> dict[str, Any]:
    """底座总览：模型管理台（9100）里的每一行 + Ollama 嵌入服务。

    页面顶部「底座控制」只认这一个接口 —— 不再直连 7990 控制台。
    """

    bases: list[dict[str, Any]] = []
    console_error: str | None = None
    try:
        rows = (_console_get("/api/models/all?remote=0") or {}).get("rows") or []
        for row in rows:
            backend = str(row.get("backend") or "").lower()
            if not backend:
                continue
            meta = BASE_META.get(backend, {"label": str(row.get("name") or backend), "role": "other"})
            # 2026-12-06 主人要求：本页只列「书籍流水线真正会用到」的底座。
            # STT / ComfyUI / 换脸台 / FreeVideo 与拆书无关，不进这张表。
            # 8010 只保留聊天主模型（Strata / Magnitude）；Ollama 嵌入不再需要
            if meta["role"] != "chat":
                continue
            running = str(row.get("status") or "") == "running"
            bases.append({
                "key": backend,
                "label": meta["label"],
                "name": row.get("name") or backend,
                "role": meta["role"],
                "running": running,
                "status": row.get("status"),
                "port": row.get("port"),
                "ctx": row.get("ctx"),
                "note": row.get("note") or "",
                "actions": list(row.get("actions") or []),
                "source": "console",
            })
    except Exception as exc:  # noqa: BLE001
        console_error = f"模型管理台（{LOCAL_CONSOLE}）不可用：{exc}"[:240]

    main_probe = _probe_health(_magnitude_root(settings.llm_base_url) or STRATA_ROOT)
    return {
        "ok": console_error is None and bool(bases),
        "console": LOCAL_CONSOLE,
        "error": console_error,
        "bases": bases,
        "main_model": {
            "reachable": main_probe.get("reachable"),
            "service": main_probe.get("service"),
            "state": main_probe.get("state"),
            "model": main_probe.get("model"),
            "max_context": main_probe.get("max_context"),
            "label": _model_label(main_probe.get("model"), main_probe.get("max_context")),
            "error": main_probe.get("error"),
        },
    }


@router.post("/system/backend/{name}/{action}")
def backend_control(name: str, action: str) -> dict[str, Any]:
    """手动启动/停止底座。name 用 9100 的后端名（strata|magnitude|comfyui|...）。"""

    target = str(name or "").lower()
    act = str(action or "").lower()
    if act not in {"start", "stop", "restart"}:
        return {"ok": False, "error": "只支持 start|stop|restart"}
    if target == "ollama":
        return {
            "ok": False,
            "error": "Ollama 由 Windows 侧常驻进程管理：请在宿主机执行 ollama serve（本页面只读它的状态）",
        }
    try:
        with httpx.Client(timeout=900.0) as client:
            payload: dict[str, Any] = {"backend": target, "key": target, "action": act}
            if act in {"stop", "release", "task_stop"}:
                # 9100 控制台要求停用动作带一次性点击令牌（页面手动点「停止」也走同一条链路）
                tok_resp = client.get(f"{LOCAL_CONSOLE}/api/models/stop_token")
                tok_resp.raise_for_status()
                token = str((tok_resp.json() or {}).get("token") or "")
                payload["confirm_user_stop"] = True
                payload["stop_token"] = token
            response = client.post(
                f"{LOCAL_CONSOLE}/api/models/act",
                json=payload,
            )
            response.raise_for_status()
            data = response.json() or {}
        return {
            "ok": bool(data.get("ok")),
            "backend": target,
            "action": act,
            "message": data.get("说明") or data.get("error") or "",
            "detail": data,
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"模型管理台不可用：{exc}"[:240]}


@router.get("/logs/recent")
def recent_logs(
    limit: int = 120,
    level: str | None = None,
    book_id: int | None = None,
    stage: str | None = None,
    contains: str | None = None,
    repository: PostgresRepository = Depends(get_repository),
) -> dict[str, Any]:
    """全局最近日志：不选书也能看到整条流水线在干什么。"""

    from app.services import run_log

    limit = max(1, min(int(limit or 120), 1000))
    rows = run_log.list_logs(repository.engine, level=level, limit=limit,
                             book_id=book_id, stage=stage, contains=contains)
    return {"count": len(rows), "logs": rows}


@router.get("/pipeline/active")
def active_pipeline(
    repository: PostgresRepository = Depends(get_repository),
) -> dict[str, Any]:
    """精简版进度源：每本书的基础状态 + 当前在跑的一键流程 / 长篇分析。"""

    with repository.engine.connect() as connection:
        book_rows = connection.execute(
            text(
                "select id, title, status, current_version, total_chapters, updated_at "
                "from books order by id"
            )
        ).mappings().all()
        run = connection.execute(
            text(
                "select lr.id as run_id, lr.book_id, b.title, lr.status, lr.stage, "
                "lr.total_batches, lr.completed_batches, lr.failed_batches, lr.coverage, "
                "round(extract(epoch from (now() - lr.created_at))::numeric, 0) as elapsed_seconds, "
                "round(extract(epoch from (now() - lr.updated_at))::numeric, 0) as idle_seconds "
                "from longform_runs lr join books b on b.id = lr.book_id "
                "where lr.status = 'running' "
                "order by lr.id desc limit 1"
            )
        ).mappings().first()
        pipe = None
        if run is None:
            pipe = connection.execute(
                text(
                    "select p.id, p.book_id, b.title, p.status, p.stage, p.run_id, p.steps "
                    "from longform_pipelines p join books b on b.id = p.book_id "
                    "where p.status = 'running' order by p.id desc limit 1"
                )
            ).mappings().first()

    books: list[dict[str, Any]] = []
    for row in book_rows:
        item = dict(row)
        if item.get("updated_at") is not None:
            item["updated_at"] = str(item["updated_at"])
        books.append(item)

    current = None
    if run is not None:
        r = dict(run)
        total = int(r.get("total_batches") or 0)
        done = int(r.get("completed_batches") or 0)
        current = {
            "kind": "longform",
            "book_id": r["book_id"], "title": r["title"],
            "run_id": r["run_id"], "stage": f"longform:{r['stage']}",
            "status": r["status"], "done": done, "total": total,
            "failed": int(r.get("failed_batches") or 0),
            "percent": round(min(100.0, done * 100.0 / total), 1) if total else None,
            "elapsed_seconds": r.get("elapsed_seconds"),
            "heartbeat_ago": r.get("idle_seconds"),
            "note": f"长篇分析 run #{r['run_id']} · {r['stage']} · 覆盖 {round(float(r.get('coverage') or 0) * 100, 1)}%",
        }
    elif pipe is not None:
        info = dict(pipe)
        steps = info.get("steps") or {}
        if isinstance(steps, str):
            import json as _json
            try:
                steps = _json.loads(steps)
            except ValueError:
                steps = {}
        done = sum(1 for v in steps.values() if v == "done")
        total = max(7, len(steps))
        current = {
            "kind": "chain",
            "book_id": info["book_id"], "title": info["title"],
            "run_id": info.get("run_id"), "stage": info["stage"],
            "status": "running", "done": done, "total": total,
            "percent": round(done * 100.0 / total, 1),
            "elapsed_seconds": None, "heartbeat_ago": None,
            "note": f"一键整条链 #{info['id']} · 阶段 {info['stage']}",
        }
    return {"books": books, "current": current, "server_time": time.time()}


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

    # 8010 不使用 Qdrant / 向量检索，不再探测

    probe = _probe_health(
        _magnitude_root(settings.llm_base_url) or settings.llm_base_url,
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
    if probe.get("available_models"):
        model_matches = settings.llm_model in probe["available_models"]

    ctx = probe.get("max_context")
    llm = {
        "adapter": settings.llm_adapter,
        "base_url": settings.llm_base_url,
        "model": settings.llm_model,
        "model_label": _model_label(probe.get("model") or settings.llm_model, ctx),
        "disable_thinking": bool(getattr(settings, "llm_disable_thinking", False)),
        "model_in_catalog": model_matches,
        "distill_base_url": settings.distill_llm_base_url or settings.llm_base_url,
        "distill_model": settings.distill_llm_model or settings.llm_model,
    }

    ready = bool(probe.get("reachable"))
    available = ready or bool(fallback.get("reachable"))
    return {
        "ok": available and model_matches is not False,
        "llm": llm,
        "base": {
            "reachable": probe.get("reachable"),
            "service": probe.get("service"),
            "state": probe.get("state"),
            "model": probe.get("model"),
            "max_context": ctx,
            "label": _model_label(probe.get("model") or settings.llm_model, ctx),
            "error": probe.get("error"),
        },
        # 兼容老字段名（前端老代码还在读 magnitude.*）
        "magnitude": probe,
        "fallback": fallback,
        "queue": _lock_state(),
        "dependencies": dependencies,
    }
