"""年龄锚定器（独立阶段）—— 原文切章 → 年龄锚定器 → 预处理。

位置：在「原文切章」(PREPROCESS) 之后、「预处理」(PRE_CLEAN) 之前，任务类型 AGE_ANCHOR。
处理范围：全文，处理单元 = 段落（按物理行分批，每批 250 行；每行 = 段落/句子载体）。

做的事：
  1. 读入当前文本：最新快照 meta.age_anchor / meta.cleaning 的已清洗稿，否则读原文；
  2. 逐批调用本机「年龄锚定器」（app/services/adaptive/age_anchor.py）：
     先跑确定性岁数/词表规则，只把命中 STRONG 年龄信号的句子交给本地模型；
     没命中的句子不进请求体（脚本内部保证，发送清单落盘）；
  3. 结果行数保持不变，另存 cleaned/age_anchor/anchored_<hash>.txt（原文文件只读，绝不回写）；
  4. 用锚定稿重新确定性切章并建快照，meta.age_anchor 写入统计（改动数 / 模型 / 段落进度 / 耗时）；
  5. 逐批写进度日志：batches_done / batches_total / paragraphs_processed / total_paragraphs；
  6. 模型不可用或锚定失败时照原文建快照并写 status=failed，不阻塞拆书。

模型（实测，2026-12-22）：
  · 本地小模型已统一用 PolyStrata(8082) 的 gemma4-26b-uncensored（128K）：
    .env 的 NOVEL_AGE_ANCHOR_MODEL 与 LLM_SMALL_MODEL 均指向它；
  · 本阶段默认接 settings.llm_small_*（本地小模型车道），
    NOVEL_AGE_ANCHOR_BASE / NOVEL_AGE_ANCHOR_MODEL / NOVEL_AGE_ANCHOR_KEY / NOVEL_AGE_ANCHOR_LLM 可覆盖。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import text

from app.services import run_log
from app.services.adaptive import preprocess as preprocess_mod
from app.services.adaptive import source_clean as source_clean_mod

VERSION = "1.0.0"

_BATCH_LINES = 250          # 每批物理行数（进度按段落实时回报）
_DEFAULT_ADULT_AGE = "22"
_DEFAULT_FLOOR = 18


def _parse_json(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            data = json.loads(value)
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            return {}
    return {}


def _book_title(store: Any, book_id: int) -> str:
    try:
        with store.engine.connect() as connection:
            row = connection.execute(
                text("select title from books where id = :b"), {"b": book_id}
            ).mappings().first()
        return str((dict(row) if row else {}).get("title") or "")
    except Exception:  # noqa: BLE001
        return ""


def _llm_settings(settings: Any) -> dict[str, Any]:
    """本地小模型车道（settings.llm_small_*）+ NOVEL_AGE_ANCHOR_* 覆盖。"""

    base = (os.environ.get("NOVEL_AGE_ANCHOR_BASE")
            or str(getattr(settings, "llm_small_base_url", "") or "")
            or "http://host.docker.internal:8082/v1").strip()
    model = (os.environ.get("NOVEL_AGE_ANCHOR_MODEL")
             or str(getattr(settings, "llm_small_model", "") or "")).strip()
    raw_key = os.environ.get("NOVEL_AGE_ANCHOR_KEY") or (getattr(settings, "llm_small_api_key", "") or "")
    key = raw_key.get_secret_value() if hasattr(raw_key, "get_secret_value") else str(raw_key)
    use_llm = str(os.environ.get("NOVEL_AGE_ANCHOR_LLM", "1") or "1").strip() != "0"
    timeout = float(getattr(settings, "llm_small_timeout_seconds", 600.0) or 600.0)
    return {
        "base": base.rstrip("/"), "model": model, "key": (key or "ollama"),
        "use_llm": use_llm, "timeout": max(30, int(timeout)),
    }


def _resolve_input(store: Any, book_id: int, source_path: Path) -> tuple[str, str]:
    """取最新一份已清洗稿作输入：age_anchor / pre_clean / cleaning 里时间最新的那份，否则读原文。"""

    try:
        snapshot = store.latest_snapshot(book_id) or {}
    except Exception:  # noqa: BLE001
        snapshot = {}
    meta = snapshot.get("meta") if isinstance(snapshot, dict) else None
    if isinstance(meta, str):
        meta = _parse_json(meta) or {}
    if isinstance(meta, dict):
        candidates: list[tuple[str, str]] = []
        for key, at_key in (("age_anchor", "anchored_at"), ("pre_clean", "cleaned_at"),
                            ("cleaning", "cleaned_at")):
            block = meta.get(key)
            if not isinstance(block, dict):
                continue
            cleaned_path = str(block.get("cleaned_text_path") or "")
            if cleaned_path and Path(cleaned_path).is_file():
                candidates.append((str(block.get(at_key) or ""), cleaned_path))
        if candidates:
            cleaned_path = sorted(candidates)[-1][1]
            return Path(cleaned_path).read_text(encoding="utf-8", errors="replace"), cleaned_path
    return preprocess_mod.read_source_text(source_path), str(source_path)


def _latest_pre_clean_meta(store: Any, book_id: int) -> dict[str, Any]:
    """把上一步「预处理」的 meta 带到新快照：年龄锚定器跑完不能把预处理判成未做（新快照换 source_hash）。"""

    try:
        snapshot = store.latest_snapshot(book_id) or {}
    except Exception:  # noqa: BLE001
        return {}
    meta = snapshot.get("meta") if isinstance(snapshot, dict) else None
    if isinstance(meta, str):
        meta = _parse_json(meta) or {}
    if isinstance(meta, dict) and isinstance(meta.get("pre_clean"), dict):
        return dict(meta["pre_clean"])
    return {}


def run_age_anchor_stage(
    *, store: Any, settings: Any, book_id: int, source_path: str | Path,
    task_id: str = "", should_continue: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """独立阶段：全文逐段落年龄锚定（规则 + 本地模型），行数不变，另存清洗稿并建快照。"""

    started = time.monotonic()
    path = Path(source_path)
    text_in, input_from = _resolve_input(store, book_id, path)
    lines = text_in.split("\n")
    total_paragraphs = sum(1 for line in lines if line.strip())
    llm = _llm_settings(settings)

    work = path.parent / "cleaned" / "age_anchor"
    work.mkdir(parents=True, exist_ok=True)
    batches = [lines[i:i + _BATCH_LINES] for i in range(0, len(lines), _BATCH_LINES)] or [[""]]

    out_parts: list[str] = []
    statuses: list[str] = []
    changes = 0
    model_used = ""
    processed_paragraphs = 0

    for index, chunk_lines in enumerate(batches, start=1):
        if should_continue is not None and not should_continue():
            elapsed = round(time.monotonic() - started, 2)
            return {
                "paused": True, "task_id": task_id, "batches_done": len(out_parts),
                "batches_total": len(batches), "changes": changes,
                "processed_paragraphs": processed_paragraphs, "total_paragraphs": total_paragraphs,
                "model": model_used, "use_llm": bool(llm["use_llm"]),
                "elapsed_seconds": elapsed,
            }
        chunk = "\n".join(chunk_lines)
        anchored, info = source_clean_mod.run_age_anchor(
            chunk, work, use_llm=bool(llm["use_llm"]),
            adult_age=_DEFAULT_ADULT_AGE, floor=_DEFAULT_FLOOR,
            timeout=int(llm["timeout"]), llm_base=llm["base"],
            llm_model=llm["model"], llm_key=llm["key"],
        )
        out_parts.append(anchored)
        info = info if isinstance(info, dict) else {}
        statuses.append(str(info.get("status") or ""))
        try:
            changes += int(info.get("changes") or 0)
        except (TypeError, ValueError):
            pass
        model_used = str(info.get("llm_model") or "") or model_used
        processed_paragraphs += sum(1 for line in chunk_lines if line.strip())
        try:
            run_log.progress(
                "adaptive",
                f"[AGE_ANCHOR] 年龄锚定 {index}/{len(batches)} · 改动 {changes} 处"
                f" · 段落 {processed_paragraphs}/{total_paragraphs}",
                book_id=book_id, task_id=task_id, task_type="AGE_ANCHOR",
                phase="anchor", batches_done=index, batches_total=len(batches),
                paragraphs_processed=processed_paragraphs, total_paragraphs=total_paragraphs,
                changes=changes, model=model_used,
            )
        except Exception:  # noqa: BLE001 - 日志失败不影响主流程
            pass

    anchored_text = "\n".join(out_parts)
    if statuses and all(s == "done" for s in statuses):
        status = "done"
    elif "failed" in statuses:
        status = "failed"
    elif "missing" in statuses:
        status = "missing"
    else:
        status = "failed"
    line_count_preserved = anchored_text.count("\n") == text_in.count("\n")

    records = preprocess_mod.build_from_text(anchored_text)
    source_hash = str(records["source_hash"])
    existing = store.snapshot_by_hash(book_id, source_hash)
    out_path = work / f"anchored_{source_hash[:16]}.txt"
    out_path.write_text(anchored_text, encoding="utf-8")

    info: dict[str, Any] = {
        "version": VERSION, "done": status == "done", "status": status,
        "model": model_used or (llm["model"] if llm["use_llm"] else ""),
        "use_llm": bool(llm["use_llm"]),
        "changes": changes, "batches": len(batches), "batches_done": len(batches),
        "total_paragraphs": total_paragraphs, "processed_paragraphs": processed_paragraphs,
        "line_count_preserved": line_count_preserved,
        "input_from": input_from,
        "cleaned_text_path": str(out_path),
        "total_chapters": int(records["total_chapters"]),
        "total_chars": int(records["total_chars"]),
        "total_lines": int(records["total_lines"]),
        "elapsed_seconds": round(time.monotonic() - started, 2),
        "anchored_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    snapshot = store.get_or_create_snapshot(
        book_id=book_id, source_hash=source_hash, source_path=str(path),
        total_chapters=int(records["total_chapters"]),
        total_chars=int(records["total_chars"]),
        total_lines=int(records["total_lines"]),
        publication_status="unknown",
        meta={
            "book_title": _book_title(store, book_id),
            "duplicate_candidates": records.get("duplicate_candidates") or [],
            "age_anchor": info,
            "pre_clean": _latest_pre_clean_meta(store, book_id),
            "preprocessed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        },
    )
    snapshot_id = int(snapshot["id"])
    current_count = len(store.list_chapters(snapshot_id))
    replaced = 0
    if existing is None or current_count != int(records["total_chapters"]):
        replaced = store.replace_chapters(snapshot_id, book_id, records["chapters"])
    scanned = store.mark_all_scanned(snapshot_id, book_id)

    return {
        "snapshot_id": snapshot_id, "source_hash": source_hash, "source_path": str(path),
        "total_chapters": int(records["total_chapters"]),
        "total_chars": int(records["total_chars"]),
        "total_lines": int(records["total_lines"]),
        "chapters_replaced": replaced, "scanned_marked": scanned,
        "reused_existing_snapshot": existing is not None,
        "changes": changes, "batches": len(batches),
        "total_paragraphs": total_paragraphs, "processed_paragraphs": processed_paragraphs,
        "model": model_used or (llm["model"] if llm["use_llm"] else ""),
        "use_llm": bool(llm["use_llm"]), "status": status,
        "line_count_preserved": line_count_preserved,
        "cleaned_text_path": str(out_path), "input_from": input_from,
        "elapsed_seconds": round(time.monotonic() - started, 2),
        "note": "年龄锚定器（独立阶段）：全文段落级，行数不变，原文只读；"
                "结果另存 cleaned/age_anchor/，旧快照保留。",
    }
