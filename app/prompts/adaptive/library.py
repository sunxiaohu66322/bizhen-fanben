"""自适应提示词库的统一管理：默认值(v1) + 数据库覆盖版本 + 调用日志。"""

from __future__ import annotations

import copy
import time
from typing import Any

from app.prompts.adaptive import v1


def _store_ready(store: Any) -> bool:
    if store is None:
        return False
    try:
        store.ensure_schema()
        return True
    except Exception:  # noqa: BLE001
        return False


def get_prompt(store: Any, task_id: str) -> dict[str, Any]:
    """返回生效提示词（数据库覆盖优先）。"""

    entry = v1.default_entry(task_id)
    if _store_ready(store):
        try:
            override = store.get_prompt_override(task_id)
        except Exception:  # noqa: BLE001
            override = None
        if override and isinstance(override.get("body"), dict):
            body = override["body"]
            for key in ("system", "user_template"):
                if isinstance(body.get(key), str) and body[key].strip():
                    entry[key] = body[key]
            if isinstance(body.get("max_output_tokens"), list) and len(body["max_output_tokens"]) == 2:
                entry["max_output_tokens"] = [int(body["max_output_tokens"][0]), int(body["max_output_tokens"][1])]
            entry["overridden"] = True
            entry["version"] = f"{v1.PROMPT_VERSION}+db{override.get('version')}"
    return entry


def list_prompts(store: Any = None) -> list[dict[str, Any]]:
    """返回全部 21 个任务的提示词摘要列表（兼容旧 V6 统一库只读查看）。"""

    items = []
    for task_id in v1.task_ids():
        entry = get_prompt(store, task_id)
        items.append({
            "id": entry["id"], "task_id": entry.get("task_id", entry["id"]),
            "name": entry["name"], "version": entry["version"],
            "default_version": entry["default_version"],
            "defaultVersion": entry["default_version"],
            "overridden": entry["overridden"],
            "placeholders": list(entry.get("placeholders") or []),
            "max_output_tokens": entry["max_output_tokens"],
            "maxOutputTokens": entry["max_output_tokens"],
        })
    return items


def get_prompt_detail(store: Any, task_id: str) -> dict[str, Any]:
    return get_prompt(store, task_id)


def update_prompt(store: Any, task_id: str, *, system: str | None = None,
                  user_template: str | None = None,
                  max_output_tokens: list[int] | None = None,
                  note: str = "") -> dict[str, Any]:
    """保存一个覆盖版本（独立版本号递增；原版本保留）。"""

    if task_id not in v1.TASKS:
        raise KeyError(task_id)
    store.ensure_schema()
    current = get_prompt(store, task_id)
    body: dict[str, Any] = {
        "system": system if system is not None else current["system"],
        "user_template": user_template if user_template is not None else current["user_template"],
        "max_output_tokens": list(max_output_tokens or current["max_output_tokens"]),
        "note": note,
    }
    if len(body["max_output_tokens"]) != 2 or not all(isinstance(x, (int, float)) for x in body["max_output_tokens"]):
        raise ValueError("max_output_tokens 必须是 [min, max] 两个数字")
    lo, hi = int(body["max_output_tokens"][0]), int(body["max_output_tokens"][1])
    if lo <= 0 or hi < lo:
        raise ValueError("max_output_tokens 范围非法")
    body["max_output_tokens"] = [lo, hi]
    return store.save_prompt_override(task_id, body)


def reset_prompt(store: Any, task_id: str) -> dict[str, Any]:
    if task_id not in v1.TASKS:
        raise KeyError(task_id)
    store.ensure_schema()
    store.deactivate_prompt_overrides(task_id)
    return get_prompt(store, task_id)


def prompt_logs(store: Any, task_id: str, limit: int = 50) -> list[dict[str, Any]]:
    if not _store_ready(store):
        return []
    return store.list_llm_calls(task_type=task_id, limit=limit)


def render(task_id: str, store: Any, **variables: Any) -> dict[str, Any]:
    entry = get_prompt(store, task_id)
    user = entry["user_template"].format(**variables)
    return {"entry": entry, "system": entry["system"], "user": user}
