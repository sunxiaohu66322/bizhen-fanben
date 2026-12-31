"""小模型/大模型切换（8GB 显存只能装一个）：

- 前段（L1 逐批分析、L2 阶段汇总）：停掉大模型（Strata，:8080）→ Ollama 小模型（:11434，Qwen3-8B abliterated）
- 后段（L3、大纲、细纲、人物卡、拆书资产）：卸载小模型 → 9100 控制台拉起大模型 → 等 :8080 /health 200

任何一步失败都抛异常，由 pipeline 决定是否回退。
"""

from __future__ import annotations

import json
import time
from typing import Any
from urllib.parse import urlparse

import httpx


def _root(url: str) -> str:
    parsed = urlparse(url or "")
    return f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else ""


def _big_root(settings: Any) -> str:
    return _root(str(getattr(settings, "llm_base_url", "") or ""))


def _small_root(settings: Any) -> str:
    return _root(str(getattr(settings, "llm_small_base_url", "") or ""))


def _console(settings: Any) -> str:
    return str(getattr(settings, "llm_big_console_url", "") or "http://host.docker.internal:9100").rstrip("/")


def big_healthy(settings: Any, timeout: float = 4.0) -> bool:
    root = _big_root(settings)
    if not root:
        return False
    try:
        with httpx.Client(timeout=timeout) as client:
            return client.get(f"{root}/health").status_code == 200
    except Exception:  # noqa: BLE001
        return False


def _act(settings: Any, action: str) -> dict[str, Any]:
    backend = str(getattr(settings, "llm_big_backend", "strata") or "strata")
    with httpx.Client(timeout=60.0) as client:
        resp = client.post(f"{_console(settings)}/api/models/act",
                           json={"backend": backend, "key": backend, "action": action})
        resp.raise_for_status()
        return resp.json() or {}


def _stop_big_confirmed(settings: Any) -> None:
    """按 9100 控制台的停用规则走：先领一次性 stop_token，再带确认字段提交 stop。"""

    backend = str(getattr(settings, "llm_big_backend", "strata") or "strata")
    with httpx.Client(timeout=60.0) as client:
        token_resp = client.get(f"{_console(settings)}/api/models/stop_token")
        token_resp.raise_for_status()
        token = str((token_resp.json() or {}).get("token") or "")
        if not token:
            raise RuntimeError("控制台没有返回 stop_token")
        resp = client.post(
            f"{_console(settings)}/api/models/act",
            json={"backend": backend, "key": backend, "action": "stop",
                  "confirm_user_stop": True, "stop_token": token},
        )
        resp.raise_for_status()
        data = resp.json() or {}
        if not data.get("ok"):
            raise RuntimeError(str(data.get("error") or "控制台拒绝停止大模型"))


def stop_big(settings: Any, timeout: float = 90.0) -> None:
    """停掉大模型并等它释放显存（最多 timeout 秒）。"""

    if not big_healthy(settings, timeout=2.0):
        return
    try:
        _stop_big_confirmed(settings)
    except Exception:
        pass
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not big_healthy(settings, timeout=2.0):
            time.sleep(2.0)
            return
        time.sleep(2.0)
    raise RuntimeError("大模型（Strata）停止超时：:8080 仍在响应")


def ensure_big_ready(settings: Any) -> None:
    """确保大模型就绪：已就绪直接返回；否则通过 9100 控制台启动并等 /health 200。"""

    if big_healthy(settings):
        return
    timeout = float(getattr(settings, "llm_big_start_timeout_seconds", 600) or 600)
    backend = str(getattr(settings, "llm_big_backend", "strata") or "strata")
    if backend != "moex":
        try:
            _act(settings, "start")
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"大模型启动请求失败：{exc}") from exc
    # moex 由 Windows 侧守护进程（moex_watchdog.py）负责拉起，这里只等健康
    deadline = time.time() + timeout
    while time.time() < deadline:
        if big_healthy(settings, timeout=3.0):
            return
        time.sleep(3.0)
    raise RuntimeError(f"大模型启动超时（{int(timeout)}s）：:8080 未就绪")


def probe_small(settings: Any, timeout: float = 3.0) -> dict[str, Any]:
    """探测本地小模型后端，兼容 Ollama 与 OpenAI 兼容服务（PolyStrata / llama-server）。

    Ollama 走 /api/tags + /api/ps；PolyStrata 走 /v1/models + /health（+ /v1/status 取显存）。
    """

    root = _small_root(settings)
    model = str(getattr(settings, "llm_small_model", "") or "")
    out: dict[str, Any] = {
        "reachable": False, "installed": False, "loaded": False,
        "size_vram": 0, "expires_at": "", "loaded_models": [],
        "backend": "", "error": "",
    }
    if not root or not model:
        out["error"] = "LLM_SMALL_BASE_URL / LLM_SMALL_MODEL 为空"
        return out
    try:
        with httpx.Client(timeout=timeout) as client:
            tags_r = client.get(f"{root}/api/tags")
            tags_r.raise_for_status()
            tags = tags_r.json() if tags_r.content else {}
            ps_r = client.get(f"{root}/api/ps")
            ps_r.raise_for_status()
            ps = ps_r.json() if ps_r.content else {}
        names_ok = (model, f"{model}:latest")
        installed = any(
            str(x.get("name") or x.get("model") or "") in names_ok
            for x in (tags.get("models") or []) if isinstance(x, dict)
        )
        loaded_models = ps.get("models") or []
        loaded = next(
            (x for x in loaded_models
             if isinstance(x, dict) and str(x.get("name") or x.get("model") or "") in names_ok),
            None,
        )
        out.update({
            "reachable": True, "installed": bool(installed), "loaded": loaded is not None,
            "size_vram": int((loaded or {}).get("size_vram") or 0),
            "expires_at": str((loaded or {}).get("expires_at") or ""),
            "loaded_models": [str(x.get("name") or x.get("model") or "") for x in loaded_models if isinstance(x, dict)],
            "backend": "ollama",
        })
        return out
    except Exception:  # noqa: BLE001
        pass
    try:
        with httpx.Client(timeout=timeout) as client:
            m_r = client.get(f"{root}/v1/models")
            m_r.raise_for_status()
            data = (m_r.json() or {}).get("data") or []
            ids = [str(x.get("id") or "") for x in data if isinstance(x, dict)]
            installed = model in ids
            loaded = False
            size_vram = 0
            try:
                h = client.get(f"{root}/health")
                if h.status_code == 200:
                    hj = h.json() or {}
                    loaded = bool(hj.get("loaded")) and (str(hj.get("model") or "") == model or installed)
            except Exception:  # noqa: BLE001
                pass
            if loaded:
                try:
                    st = client.get(f"{root}/v1/status").json() or {}
                    gpu = ((st.get("machine") or {}).get("gpu") or {})
                    size_vram = int(float(gpu.get("used_mib") or 0) * 1024 * 1024)
                except Exception:  # noqa: BLE001
                    pass
            out.update({
                "reachable": True, "installed": bool(installed or loaded), "loaded": bool(loaded),
                "size_vram": size_vram, "loaded_models": ids if loaded else [],
                "backend": "openai",
            })
            return out
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
    return out


def small_model_present(settings: Any) -> bool:
    probe = probe_small(settings, timeout=8.0)
    return bool(probe.get("installed") or probe.get("loaded"))


def unload_small(settings: Any) -> None:
    model = str(getattr(settings, "llm_small_model", "") or "")
    if not model:
        return
    root = _small_root(settings)
    try:
        with httpx.Client(timeout=30.0) as client:
            r = client.post(f"{root}/api/generate",
                            json={"model": model, "prompt": "", "stream": False, "keep_alive": 0})
            if r.status_code < 400:
                return
    except Exception:  # noqa: BLE001
        pass
    try:
        with httpx.Client(timeout=30.0) as client:
            client.post(f"{root}/v1/unload", json={})
    except Exception:  # noqa: BLE001
        pass


def ensure_small_ready(settings: Any) -> None:
    """切到小模型：确认模型在 Ollama 里；停掉大模型释放显存。"""

    if not small_model_present(settings):
        raise RuntimeError(
            f"本地小模型不存在：{getattr(settings, 'llm_small_model', '')}（检查 LLM_SMALL_BASE_URL / LLM_SMALL_MODEL）"
        )
    if bool(getattr(settings, "llm_swap_enabled", True)):
        stop_big(settings)
