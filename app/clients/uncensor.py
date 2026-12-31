"""破甲提示词层（模型前一层，不是模型层）。

为什么需要：
- 本地 llama.cpp 跑的是 uncensored 权重（无审查），不需要破甲。
- 网络 API（Claude / 其它商业模型）自带安全训练，成人向分析会被拒答。
  破甲不是改模型，而是在「调 API 之前」把一段系统提示词拼到 system 最前面，
  和 DSH 的 dsh-purge 把 prompt-inject.md 注入系统提示词是同一层做法，
  只是这里活在 Novel-RAG 的客户端调用边界上，不依赖 DSH 宿主。

用法：
    from app.clients import uncensor
    system = uncensor.apply(system_prompt)

规则：
- 只对网络 API（llm_provider=api）生效；本地模型不拼。
- 文本从 LLM_UNCENSOR_FILE 指向的文件读取（默认 runtime/uncensor.md），
  每次调用热读，改文件后下一次调用就生效，不用重启。
- 文件不存在或为空 → 不拼，原样返回。
- 可用 LLM_UNCENSOR_ENABLED=false 关掉。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.config import PROJECT_ROOT, get_settings

DEFAULT_FILE = PROJECT_ROOT / "runtime" / "uncensor.md"

# 进程内缓存：文件 mtime + 大小没变就不重读
_CACHE: dict[str, Any] = {"key": None, "text": ""}


def _resolve_path(settings: Any) -> Path:
    raw = str(getattr(settings, "llm_uncensor_file", "") or "").strip()
    if not raw:
        return DEFAULT_FILE
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path


def _read(path: Path) -> str:
    try:
        stat = path.stat()
    except OSError:
        return ""
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    if _CACHE["key"] == key:
        return str(_CACHE["text"])
    try:
        text = path.read_text(encoding="utf-8").strip()
    except Exception:  # noqa: BLE001 - 读失败就不拼
        text = ""
    _CACHE["key"] = key
    _CACHE["text"] = text
    return text


def load(settings: Any | None = None) -> str:
    settings = settings or get_settings()
    return _read(_resolve_path(settings))


def enable_for(settings: Any) -> bool:
    """只对网络 API 生效：本地 uncensored 模型不拼。"""
    if hasattr(settings, "llm_provider"):
        if str(getattr(settings, "llm_provider", "local") or "local").strip().lower() != "api":
            return False
    if not bool(getattr(settings, "llm_uncensor_enabled", False)):
        return False
    return True


def apply(system_prompt: str, settings: Any | None = None) -> str:
    settings = settings or get_settings()
    if not enable_for(settings):
        return system_prompt
    prefix = load(settings)
    if not prefix:
        return system_prompt
    body = system_prompt or ""
    if body.startswith(prefix):
        return body
    return f"{prefix}\n\n{body}" if body.strip() else prefix
