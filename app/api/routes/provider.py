"""本地模型 ↔ 网络 API 切换开关 + 当前状态。

- GET  /api/v1/provider/status  当前 provider、模型、上下文窗口、并发、是否单线程
- POST /api/v1/provider/switch  {"provider": "local" | "api"} 写 runtime/provider.json 并清配置缓存
- POST /api/v1/provider/test    用当前 provider 发一次最小 JSON 请求，验证链路

只影响「新起的任务」：正在跑的长篇分析持有切换前的 settings 快照，会按旧 provider 跑完。
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Body, HTTPException
from pydantic import BaseModel

from app.config import (
    RUNTIME_SWITCH_FILE,
    Settings,
    get_settings,
    read_runtime_dual_lane,
    read_runtime_provider,
    uses_network_api,
)

router = APIRouter(tags=["provider"])

_SWITCH_LOCK = threading.Lock()
VALID_PROVIDERS = ("local", "api")
VALID_MODES = ("local", "api", "dual")
_MODE_STATE = {
    "local": ("local", False),
    "api": ("api", False),
    "dual": ("api", True),
}


class SwitchRequest(BaseModel):
    provider: str | None = None
    mode: str | None = None


def _read_state() -> dict[str, Any]:
    try:
        data = json.loads(RUNTIME_SWITCH_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


def _write_state(provider: str, dual_enabled: bool) -> None:
    RUNTIME_SWITCH_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "mode": "local" if provider == "local" else ("dual" if dual_enabled else "api"),
        "llm_provider": provider,
        "adaptive_dual_lane_enabled": bool(dual_enabled),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "by": "dashboard",
    }
    tmp = RUNTIME_SWITCH_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(RUNTIME_SWITCH_FILE)


def _secret_ok(secret: Any) -> bool:
    try:
        value = secret.get_secret_value() if hasattr(secret, "get_secret_value") else str(secret or "")
    except Exception:  # noqa: BLE001
        value = ""
    return bool(str(value or "").strip())


def _local_block(settings: Settings) -> dict[str, Any]:
    return {
        "base_url": settings.llm_base_url,
        "model": settings.llm_model,
        "protocol": "OpenAI Chat Completions",
        "context_window": int(getattr(settings, "llm_big_ctx", 0) or 0),
        "concurrency": int(getattr(settings, "llm_concurrency", 1) or 1),
        "label": str(getattr(settings, "llm_big_label", "") or settings.llm_model),
    }


def _api_block(settings: Settings) -> dict[str, Any]:
    return {
        "base_url": settings.llm_anthropic_base_url,
        "model": settings.llm_anthropic_model,
        "protocol": "Anthropic Messages",
        "context_window": int(settings.llm_anthropic_context_window or 0),
        "max_tokens": int(settings.llm_anthropic_max_tokens or 0),
        "concurrency": int(settings.llm_anthropic_concurrency or 1),
        "key_configured": _secret_ok(settings.llm_anthropic_api_key),
        "label": settings.llm_anthropic_model,
    }


def _mode_of(settings: Settings) -> str:
    if not uses_network_api(settings):
        return "local"
    return "dual" if bool(getattr(settings, "adaptive_dual_lane_enabled", False)) else "api"


def _status_payload(settings: Settings) -> dict[str, Any]:
    mode = _mode_of(settings)
    api_mode = mode in ("api", "dual")
    active = _api_block(settings) if api_mode else _local_block(settings)
    labels = {"local": "本地模型", "api": "网络 API", "dual": "双线并行"}
    state = _read_state()
    return {
        "mode": mode,
        "mode_label": labels[mode],
        "provider": "api" if api_mode else "local",
        "label": labels[mode],
        "dual_lane_enabled": mode == "dual",
        "auto_steal": mode == "dual",
        "active": active,
        "local": _local_block(settings),
        "api": _api_block(settings),
        "small": {
            "base_url": str(getattr(settings, "llm_small_base_url", "") or ""),
            "model": str(getattr(settings, "llm_small_model", "") or ""),
            "ctx": int(getattr(settings, "llm_small_ctx", 0) or 0),
        },
        "single_thread": True,
        "env_provider": settings.llm_provider,
        "switch_file": str(RUNTIME_SWITCH_FILE),
        "switch_updated_at": state.get("updated_at"),
        "switch_by": state.get("by"),
        "switch_source": (
            "runtime"
            if (read_runtime_provider() is not None or read_runtime_dual_lane() is not None)
            else "env"
        ),
    }


def _reload_settings() -> Settings:
    """清掉 get_settings 与查询客户端缓存，让新请求按新 provider 构筑。"""
    try:
        from app.api import dependencies as deps

        if deps.get_query_llm_client.cache_info().currsize:
            try:
                deps.get_query_llm_client().close()
            except Exception:  # noqa: BLE001
                pass
            deps.get_query_llm_client.cache_clear()
    except Exception:  # noqa: BLE001
        pass
    get_settings.cache_clear()
    settings = get_settings()
    try:
        # 长篇分析页的端点探活缓存 300 秒，切换后作废
        from app.api.routes import longform as longform_routes

        longform_routes._RUNTIME_CACHE["value"] = None
        longform_routes._RUNTIME_CACHE["at"] = 0.0
    except Exception:  # noqa: BLE001
        pass
    return settings


@router.get("/provider/status")
def provider_status() -> dict[str, Any]:
    return _status_payload(get_settings())


@router.post("/provider/switch")
def provider_switch(request: SwitchRequest) -> dict[str, Any]:
    current_mode = _mode_of(get_settings())
    if request.mode:
        mode = (request.mode or "").strip().lower()
        if mode not in VALID_MODES:
            raise HTTPException(
                status_code=400,
                detail=f"mode 只能是 local / api / dual，收到：{request.mode!r}",
            )
    elif request.provider:
        provider = (request.provider or "").strip().lower()
        if provider not in VALID_PROVIDERS:
            raise HTTPException(
                status_code=400,
                detail=f"provider 只能是 local 或 api，收到：{request.provider!r}",
            )
        if provider == "local":
            mode = "local"
        else:
            # 旧接口只传 provider=api 时保留当前是否双线的语义
            mode = "dual" if current_mode == "dual" else "api"
    else:
        raise HTTPException(status_code=400, detail="需要 mode（local / api / dual）或 provider（local / api）")

    with _SWITCH_LOCK:
        before = _status_payload(get_settings())
        current = get_settings()
        if mode in ("api", "dual"):
            if not _secret_ok(current.llm_anthropic_api_key):
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "网络 API 密钥未配置：请在 .env 设置 "
                        "LLM_ANTHROPIC_API_KEY（Anthropic Messages 协议）。"
                    ),
                )
            if not (current.llm_anthropic_base_url or "").strip() or not (
                current.llm_anthropic_model or ""
            ).strip():
                raise HTTPException(
                    status_code=400,
                    detail="网络 API 地址或模型为空：检查 LLM_ANTHROPIC_BASE_URL / LLM_ANTHROPIC_MODEL。",
                )
        if mode == "dual":
            if not (getattr(current, "llm_small_base_url", "") or "").strip() or not (
                getattr(current, "llm_small_model", "") or ""
            ).strip():
                raise HTTPException(
                    status_code=400,
                    detail="本地小模型地址或模型为空：检查 LLM_SMALL_BASE_URL / LLM_SMALL_MODEL。",
                )
        provider, dual_enabled = _MODE_STATE[mode]
        _write_state(provider, dual_enabled)
        settings = _reload_settings()
        try:
            from app.api.routes.adaptive import sync_runner_settings

            sync_runner_settings(settings)
        except Exception:  # noqa: BLE001
            pass
        after = _status_payload(settings)
    if mode == "dual":
        model_text = f"API {after['api']['model']} + 本地小模型 {after['small']['model']}"
    else:
        model_text = str(after["active"].get("model") or "")
    changed = before["mode"] != after["mode"]
    note = ""
    if mode == "dual":
        note = "（自动接管已开启：本地模型忙时由 API 补位，两个模型一起推进）"
    elif mode == "api":
        note = "（本地小模型停止接单，正在跑的本地调用由 API 接管并释放模型）"
    else:
        note = "（本地小模型停止接单并释放）"
    return {
        "ok": True,
        "changed": changed,
        "before": before["mode"],
        "message": (
            f"已切换到「{after['mode_label']}」 · {model_text}"
            + (note if changed else "")
        ),
        **after,
    }


def _ollama_root(settings: Settings) -> str:
    base = str(getattr(settings, "llm_small_base_url", "") or "http://host.docker.internal:8082/v1").strip().rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    return base


def _same_ollama_model(a: Any, b: Any) -> bool:
    def norm(value: Any) -> str:
        raw = str(value or "").strip()
        if not raw:
            return ""
        return raw if ":" in raw else raw + ":latest"

    return norm(a) == norm(b)


def _small_status_payload(settings: Settings) -> dict[str, Any]:
    from app.services.model_swap import probe_small

    root = _ollama_root(settings)
    model = str(getattr(settings, "llm_small_model", "") or "")
    probe = probe_small(settings, timeout=3.0)
    return {
        "ok": bool(probe.get("reachable")),
        "reachable": bool(probe.get("reachable")),
        "base_url": root,
        "model": model,
        "installed": bool(probe.get("installed")),
        "loaded": bool(probe.get("loaded")),
        "size_vram": int(probe.get("size_vram") or 0),
        "expires_at": str(probe.get("expires_at") or ""),
        "loaded_models": list(probe.get("loaded_models") or []),
        "backend": str(probe.get("backend") or ""),
        "error": str(probe.get("error") or ""),
    }


@router.get("/provider/small/status")
def provider_small_status() -> dict[str, Any]:
    """本地小模型（Ollama）实时状态：是否可达 / 已安装 / 已加载显存。"""
    return _small_status_payload(get_settings())


@router.post("/provider/small/warm")
def provider_small_warm(payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
    """把本地小模型真正加载到显存并做一次最小生成；可带 keep_alive。"""
    import time

    settings = get_settings()
    root = _ollama_root(settings)
    model = str(getattr(settings, "llm_small_model", "") or "")
    if not model:
        raise HTTPException(status_code=400, detail="未配置本地小模型：LLM_SMALL_MODEL 为空")
    keep_alive = str((payload or {}).get("keep_alive") or "30m")
    body = {
        "model": model,
        "prompt": "只回复：已就绪",
        "stream": False,
        "keep_alive": keep_alive,
        "options": {"num_predict": 16, "temperature": 0},
    }
    started = time.monotonic()
    text = ""
    used = ""
    try:
        import httpx

        try:
            resp = httpx.post(f"{root}/api/generate", json=body, timeout=180.0)
            if resp.status_code < 400:
                data = resp.json() if resp.content else {}
                text = str(data.get("response") or "")
                used = "ollama"
        except Exception:  # noqa: BLE001
            pass
        if not used:
            # OpenAI 兼容后端（PolyStrata / llama-server）：发一次最小对话即加载模型
            chat = {
                "model": model,
                "messages": [{"role": "user", "content": "只回复：已就绪"}],
                "max_tokens": 16,
                "temperature": 0,
                "reasoning_effort": "none",
                "stream": False,
            }
            resp = httpx.post(f"{root}/v1/chat/completions", json=chat, timeout=180.0)
            resp.raise_for_status()
            data = resp.json() if resp.content else {}
            msg = ((data.get("choices") or [{}])[0].get("message") or {})
            text = str(msg.get("content") or "")
            used = "openai"
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "error": f"{type(exc).__name__}: {str(exc)[:400]}",
            **_small_status_payload(settings),
        }
    lane = {}
    try:
        from app.api.routes.adaptive import get_runner

        lane = get_runner(settings).wake_small_lane()
    except Exception as exc:  # noqa: BLE001
        lane = {"error": f"{type(exc).__name__}: {str(exc)[:200]}"}
    return {
        "ok": True,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
        "response": text[:120],
        "warmed_by": used,
        "small_lane": lane,
        **_small_status_payload(settings),
    }


@router.post("/provider/small/unload")
def provider_small_unload() -> dict[str, Any]:
    """释放本地小模型占用的显存（Ollama keep_alive=0 / PolyStrata POST /v1/unload）。"""
    settings = get_settings()
    root = _ollama_root(settings)
    model = str(getattr(settings, "llm_small_model", "") or "")
    if not model:
        raise HTTPException(status_code=400, detail="未配置本地小模型：LLM_SMALL_MODEL 为空")
    try:
        import httpx

        done = False
        try:
            resp = httpx.post(
                f"{root}/api/generate",
                json={"model": model, "keep_alive": 0, "stream": False},
                timeout=30.0,
            )
            if resp.status_code < 400:
                done = True
        except Exception:  # noqa: BLE001
            pass
        if not done:
            resp = httpx.post(f"{root}/v1/unload", json={}, timeout=30.0)
            resp.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "error": f"{type(exc).__name__}: {str(exc)[:400]}",
            **_small_status_payload(settings),
        }
    return {"ok": True, **_small_status_payload(settings)}


class _JsonProbe(BaseModel):
    ok: bool


@router.post("/provider/test")
def provider_test() -> dict[str, Any]:
    """用当前 provider 真调一次模型，返回耗时与原文（错误照实报）。"""
    import time

    from app.clients.llm_client import build_llm_client

    settings = get_settings()
    client = build_llm_client(settings)
    started = time.monotonic()
    try:
        result = client.request_json(
            system_prompt=(
                "你是 JSON 输出器。只回复一个 JSON 对象，不要任何解释、不要 Markdown。"
                '必须严格是：{"ok": true}'
            ),
            user_prompt="请按系统指定的 JSON 回复。",
        )
        return {
            "ok": True,
            "provider": "api" if uses_network_api(settings) else "local",
            "model": settings.llm_anthropic_model if uses_network_api(settings) else settings.llm_model,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
            "reply": result,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "provider": "api" if uses_network_api(settings) else "local",
            "model": settings.llm_anthropic_model if uses_network_api(settings) else settings.llm_model,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
            "error": str(exc)[:800],
        }
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass
