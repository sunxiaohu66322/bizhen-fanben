"""预处理（本地模型）：广告行扫描 + 自动切章。

位置：在「原文切章」(PREPROCESS) 之后、「整体文风」(STYLE_SAMPLE) 之前。
做的事：
  1. 取当前文本（原文或已清洗稿，只读，不回写）；
  2. 明显的广告行先用确定性规则（source_clean.is_ad_line）直接标出；
  3. 其余非空行（≤300 字）分批交本地小模型（llm_small_base_url / llm_small_model），
     由模型判断哪些整行是广告（站点水印 / 网址 / 下载提示 / 扫码引流等）；
  4. 把确认的广告行置空（行数不变），重新切章，建立 / 更新快照并写 meta.pre_clean。

注意：本模块不做年龄替换，也不调用 source_clean.prepare_source。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import text

from app.services import run_log
from app.services.adaptive import preprocess as preprocess_mod
from app.services.adaptive import source_clean as source_clean_mod
from app.utils.text import is_chapter_title

VERSION = "1.0.0"

_BATCH_LINES = 80
_BATCH_CHARS = 4000
_MODEL_TIMEOUT = 180.0

_SYSTEM = (
    "你是小说文本的广告识别器。用户给出带编号的小说文本行。"
    "请判断哪些【整行】是广告：盗版站点水印、网址/域名、下载提示、"
    "「最新地址/备用地址」、扫码/QQ群/公众号引流等，不是小说正文。"
    "只输出 JSON：{\"ad_lines\": [行号, ...]}，没有则 {\"ad_lines\": []}。不要解释。"
)


def _llm_cfg(settings: Any) -> dict[str, Any]:
    base = str(getattr(settings, "llm_small_base_url", "") or "http://host.docker.internal:8082/v1").strip()
    model = str(getattr(settings, "llm_small_model", "") or "").strip()
    raw_key = getattr(settings, "llm_small_api_key", "") or ""
    key = raw_key.get_secret_value() if hasattr(raw_key, "get_secret_value") else str(raw_key)
    timeout = float(getattr(settings, "llm_small_timeout_seconds", 600.0) or 600.0)
    return {"base": base.rstrip("/"), "model": model, "key": key, "timeout": timeout}


def _parse_ids(content: str) -> set[int]:
    """从模型回复里取广告行号；解析不到就给空集（宁可不删，不误删正文）。"""

    s = (content or "").strip()
    if not s:
        return set()
    s = s.replace("```json", "").replace("```", "").strip()
    for match in re.finditer(r"\{.*?\}|\[.*?\]", s, re.S):
        chunk = match.group(0)
        try:
            data = json.loads(chunk)
        except Exception:  # noqa: BLE001
            continue
        values = data.get("ad_lines") if isinstance(data, dict) else data
        if isinstance(values, list):
            out: set[int] = set()
            for value in values:
                try:
                    out.add(int(str(value).strip()))
                except (TypeError, ValueError):
                    continue
            return out
    m = re.search(r"ad_lines\D{0,8}\[([\d,\s]+)\]", s)
    if m:
        return {int(x) for x in re.findall(r"\d+", m.group(1))}
    return set()


def _ask_batch(cfg: dict[str, Any], items: list[tuple[int, str]]) -> tuple[set[int] | None, str]:
    """把一批（真实行号, 文本）交给本地模型判断，返回 (广告行号集合|None, 错误)。"""

    if not cfg.get("model"):
        return None, "未配置本地小模型（llm_small_model 为空）"
    try:
        import httpx

        user = "以下是小说文本行（每行：行号. 内容）：\n" + "\n".join(
            f"{line_no}. {content[:300]}" for line_no, content in items
        ) + "\n请只输出 JSON。"
        payload = {
            "model": cfg["model"],
            "messages": [
                {"role": "system", "content": _SYSTEM},
                {"role": "user", "content": user},
            ],
            "temperature": 0,
            "stream": False,
            "max_tokens": 600,
        }
        headers = {"Content-Type": "application/json"}
        if cfg.get("key"):
            headers["Authorization"] = f"Bearer {cfg['key']}"
        resp = httpx.post(
            cfg["base"] + "/chat/completions", json=payload, headers=headers,
            timeout=min(float(cfg.get("timeout") or 600.0), _MODEL_TIMEOUT),
        )
        resp.raise_for_status()
        data = resp.json()
        choices = data.get("choices") or []
        message = (choices[0].get("message") if choices and isinstance(choices[0], dict) else {}) or {}
        content = str(message.get("content") or "")
    except Exception as exc:  # noqa: BLE001
        return None, f"{type(exc).__name__}: {str(exc)[:200]}"
    valid_numbers = {line_no for line_no, _ in items}
    return {i for i in _parse_ids(content) if i in valid_numbers}, ""


def _resolve_input(store: Any, book_id: int, source_path: Path) -> tuple[str, str]:
    """优先用最新快照里已清洗稿（meta.age_anchor → meta.cleaning），否则读原文。

    链顺序：PREPROCESS(原文切章) → AGE_ANCHOR(年龄锚定器) → PRE_CLEAN(预处理)。
    """

    try:
        snapshot = store.latest_snapshot(book_id) or {}
    except Exception:  # noqa: BLE001
        snapshot = {}
    meta = snapshot.get("meta") if isinstance(snapshot, dict) else None
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except Exception:  # noqa: BLE001
            meta = {}
    blocks = (meta.get("age_anchor"), meta.get("cleaning")) if isinstance(meta, dict) else ()
    for block in blocks:
        if not isinstance(block, dict):
            continue
        cleaned_path = str(block.get("cleaned_text_path") or "")
        if cleaned_path and Path(cleaned_path).is_file():
            return Path(cleaned_path).read_text(encoding="utf-8", errors="replace"), cleaned_path
    return preprocess_mod.read_source_text(source_path), str(source_path)


def _latest_age_anchor_meta(store: Any, book_id: int) -> dict[str, Any]:
    """带上年龄锚定器阶段的 meta，预处理后「年龄锚定器」仍算已完成（新快照会换 source_hash）。"""

    try:
        snapshot = store.latest_snapshot(book_id) or {}
    except Exception:  # noqa: BLE001
        return {}
    meta = snapshot.get("meta") if isinstance(snapshot, dict) else None
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except Exception:  # noqa: BLE001
            meta = {}
    if isinstance(meta, dict) and isinstance(meta.get("age_anchor"), dict):
        return dict(meta["age_anchor"])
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


def _heading_line(lines: list[str], idx: int) -> bool:
    """第 idx 行（1 基）是不是章节标题行。"""

    if idx < 1 or idx > len(lines):
        return False
    return is_chapter_title(lines[idx - 1])


def run_pre_clean(
    *, store: Any, settings: Any, book_id: int, source_path: str | Path,
    task_id: str = "", should_continue: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """执行预处理：本地千问扫描广告行 + 自动切章。"""

    started = time.monotonic()
    path = Path(source_path)
    raw_text, input_from = _resolve_input(store, book_id, path)
    lines = raw_text.split("\n")

    obvious: set[int] = set()
    candidates: list[tuple[int, str]] = []
    for idx, line in enumerate(lines, start=1):
        s = (line or "").strip()
        if not s or len(s) > 300:
            continue
        # 章节标题行永远不是广告：置空它会把这章并进上一章，切章就会少章
        if is_chapter_title(s):
            continue
        if source_clean_mod.is_ad_line(s):
            obvious.add(idx)
        else:
            candidates.append((idx, s))

    cfg = _llm_cfg(settings)

    # 缓存：同一原文 + 同一模型，直接复用上次模型判定的广告行号
    digest = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
    cache_dir = path.parent / "cleaned" / "pre_clean_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_key = hashlib.sha1(str(cfg.get("model")).encode("utf-8")).hexdigest()[:8]
    cache_file = cache_dir / f"{digest[:16]}_{cache_key}.json"
    model_found: set[int] = set()
    used_model = False
    failed_batches = 0
    model_error = ""
    cached = False
    batches: list[list[tuple[int, str]]] = []
    if cache_file.is_file():
        try:
            cached_data = json.loads(cache_file.read_text(encoding="utf-8"))
            model_found = {int(x) for x in (cached_data.get("ad_lines") or [])}
            used_model = bool(cached_data.get("used_model"))
            cached = True
        except Exception:  # noqa: BLE001
            model_found = set()

    if not cached:
        cur: list[tuple[int, str]] = []
        cur_chars = 0
        for line_no, s in candidates:
            if cur and (len(cur) >= _BATCH_LINES or cur_chars + len(s) > _BATCH_CHARS):
                batches.append(cur)
                cur = []
                cur_chars = 0
            cur.append((line_no, s))
            cur_chars += len(s)
        if cur:
            batches.append(cur)

        if batches and cfg.get("model"):
            for index, batch in enumerate(batches, 1):
                if should_continue is not None and not should_continue():
                    return {"paused": True, "phase": "pre_clean",
                            "batches_done": index - 1, "batches_total": len(batches)}
                ids, err = _ask_batch(cfg, batch)
                if ids is None:
                    failed_batches += 1
                    model_error = err
                else:
                    used_model = True
                    model_found |= ids
                try:
                    store.update_task(task_id, progress={
                        "phase": "scan_ads", "batches_done": index, "batches_total": len(batches),
                        "candidate_lines": len(candidates), "ad_lines": len(obvious | model_found),
                    })
                except Exception:  # noqa: BLE001
                    pass
                run_log.progress(
                    "adaptive",
                    f"[PRE_CLEAN] 本地千问扫描广告 {index}/{len(batches)} · 候选 {len(candidates)} 行"
                    f" · 已判广告 {len(obvious | model_found)} 行",
                    book_id=book_id, task_id=task_id, task_type="PRE_CLEAN",
                    phase="scan_ads", batches_done=index, batches_total=len(batches),
                )
        try:
            cache_file.write_text(json.dumps({
                "ad_lines": sorted(model_found), "used_model": used_model,
                "model": cfg.get("model"), "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }, ensure_ascii=False), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

    # 模型/缓存判定的广告行里，凡命中章节标题的也一律不算（缓存是旧的也要拦住）
    model_found = {i for i in model_found if not _heading_line(lines, i)}
    ad_ids = {i for i in (set(obvious) | set(model_found)) if not _heading_line(lines, i)}
    cleaned = "\n".join("" if idx in ad_ids else line for idx, line in enumerate(lines, start=1))

    # 切章完整性检查：清洗前后对比章节号，少了的章节号写进 meta.chapter_gap
    prev_numbers: list[int] = []
    try:
        prev_snapshot = store.latest_snapshot(book_id) or {}
        if prev_snapshot.get("id"):
            prev_numbers = sorted({int(c["chapter_number"]) for c in store.list_chapters(int(prev_snapshot["id"]))})
    except Exception:  # noqa: BLE001
        prev_numbers = []

    records = preprocess_mod.build_from_text(cleaned)
    new_numbers = sorted({int(c["chapter_number"]) for c in (records.get("chapters") or [])})
    lost_numbers = sorted(set(prev_numbers) - set(new_numbers))
    chapter_gap = {
        "ok": not lost_numbers,
        "prev_chapters": len(prev_numbers),
        "new_chapters": len(new_numbers),
        "lost_chapter_numbers": lost_numbers,
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    source_hash = str(records["source_hash"])
    existing = store.snapshot_by_hash(book_id, source_hash)

    cleaned_dir = path.parent / "cleaned" / "pre_clean"
    cleaned_dir.mkdir(parents=True, exist_ok=True)
    out_path = cleaned_dir / f"pre_clean_{source_hash[:16]}.txt"
    out_path.write_text(cleaned, encoding="utf-8")

    info: dict[str, Any] = {
        "version": VERSION, "done": True, "model": str(cfg.get("model") or ""),
        "used_model": used_model, "cached": cached,
        "input_from": input_from,
        "candidate_lines": len(candidates), "obvious_ad_lines": len(obvious),
        "model_ad_lines": len(model_found), "ad_lines_removed": len(ad_ids),
        "batches": len(batches), "failed_batches": failed_batches,
        "model_error": model_error[:300],
        "ad_samples": [
            {"line": i, "text": lines[i - 1].strip()[:80]} for i in sorted(ad_ids)[:20]
        ],
        "cleaned_text_path": str(out_path),
        "chapter_gap": chapter_gap,
        "cleaned_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    snapshot = store.get_or_create_snapshot(
        book_id=book_id, source_hash=source_hash, source_path=str(path),
        total_chapters=int(records["total_chapters"]),
        total_chars=int(records["total_chars"]), total_lines=int(records["total_lines"]),
        publication_status="unknown",
        meta={
            "book_title": _book_title(store, book_id),
            "duplicate_candidates": records.get("duplicate_candidates") or [],
            "age_anchor": _latest_age_anchor_meta(store, book_id),
            "pre_clean": info,
            "chapter_gap": chapter_gap,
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
        "snapshot_id": snapshot_id,
        "source_hash": source_hash,
        "source_path": str(path),
        "total_chapters": int(records["total_chapters"]),
        "total_chars": int(records["total_chars"]),
        "total_lines": int(records["total_lines"]),
        "chapters_replaced": replaced,
        "scanned_marked": scanned,
        "reused_existing_snapshot": existing is not None,
        "ad_lines_removed": len(ad_ids),
        "obvious_ad_lines": len(obvious),
        "model_ad_lines": len(model_found),
        "candidate_lines": len(candidates),
        "used_model": used_model,
        "cached": cached,
        "model": str(cfg.get("model") or ""),
        "failed_batches": failed_batches,
        "model_error": model_error[:300],
        "chapter_gap": chapter_gap,
        "cleaned_text_path": str(out_path),
        "ad_samples": info["ad_samples"],
        "elapsed_seconds": round(time.monotonic() - started, 2),
    }
