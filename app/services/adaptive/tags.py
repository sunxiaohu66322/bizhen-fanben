"""书籍识别标签（book_tags）。

用途：让系统跨步骤、跨重启记住某本书「做过什么」，避免重复跑：
- age_anchor_done  ：年龄锚定器已成功跑完（独立按钮或一键全分析里的 AGE_ANCHOR 阶段）；
- analyze_all_done ：一体化全分析流水线已全部完成；
- export_done      ：导出包已生成并通过校验（全库一键分析据此跳过该书）。

旧数据没有标签时，会从 ar_snapshots.meta.age_anchor.done 回填年龄锚定标签；
一遍全库扫描或单本状态查询时也会顺带补标签。
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import text

AGE_ANCHOR_DONE = "age_anchor_done"
ANALYZE_ALL_DONE = "analyze_all_done"
EXPORT_DONE = "export_done"
TAG_LABELS = {
    AGE_ANCHOR_DONE: "年龄锚定已完成",
    ANALYZE_ALL_DONE: "一体化分析已完成",
    EXPORT_DONE: "导出包已生成",
}
_ENSURED_ENGINES: set[int] = set()


def ensure_tags(store: Any) -> None:
    engine = getattr(store, "engine", store)
    key = id(engine)
    if key in _ENSURED_ENGINES:
        return
    with engine.begin() as connection:
        connection.execute(text(
            "CREATE TABLE IF NOT EXISTS book_tags ("
            "book_id BIGINT NOT NULL REFERENCES books(id) ON DELETE CASCADE, "
            "tag TEXT NOT NULL, source TEXT NOT NULL DEFAULT '', "
            "created_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
            "updated_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
            "PRIMARY KEY (book_id, tag))"
        ))
        connection.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_book_tags_tag ON book_tags (tag)"
        ))
    _ENSURED_ENGINES.add(key)


def mark_tag(store: Any, book_id: int, tag: str, source: str = "") -> None:
    ensure_tags(store)
    with store.engine.begin() as connection:
        connection.execute(text(
            "insert into book_tags (book_id, tag, source, updated_at) "
            "values (:b, :t, :s, now()) "
            "on conflict (book_id, tag) do update set source = excluded.source, updated_at = now()"
        ), {"b": int(book_id), "t": str(tag), "s": str(source or "")[:200]})


def remove_tag(store: Any, book_id: int, tag: str) -> None:
    ensure_tags(store)
    with store.engine.begin() as connection:
        connection.execute(text(
            "delete from book_tags where book_id = :b and tag = :t"
        ), {"b": int(book_id), "t": str(tag)})


def has_tag(store: Any, book_id: int, tag: str) -> bool:
    ensure_tags(store)
    with store.engine.connect() as connection:
        row = connection.execute(text(
            "select 1 from book_tags where book_id = :b and tag = :t limit 1"
        ), {"b": int(book_id), "t": str(tag)}).first()
    return row is not None


def tags_for_book(store: Any, book_id: int) -> list[str]:
    ensure_tags(store)
    with store.engine.connect() as connection:
        rows = connection.execute(text(
            "select tag from book_tags where book_id = :b order by tag"
        ), {"b": int(book_id)}).all()
    return [str(row[0]) for row in rows if row and row[0]]


def tags_by_book(store: Any, book_ids: list[int] | None = None) -> dict[int, list[str]]:
    """一次取多本书的标签；book_ids=None 取全部。"""

    ensure_tags(store)
    params: dict[str, Any] = {}
    sql = "select book_id, tag from book_tags order by book_id, tag"
    if book_ids is not None:
        ids = [int(x) for x in book_ids]
        if not ids:
            return {}
        placeholders = []
        for index, value in enumerate(ids):
            key = f"b{index}"
            placeholders.append(f":{key}")
            params[key] = value
        sql = ("select book_id, tag from book_tags where book_id in ("
               + ", ".join(placeholders) + ") order by book_id, tag")
    with store.engine.connect() as connection:
        rows = connection.execute(text(sql), params).all()
    out: dict[int, list[str]] = {}
    for row in rows:
        if row is None:
            continue
        out.setdefault(int(row[0]), []).append(str(row[1]))
    return out


def _parse_block(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:  # noqa: BLE001
            return {}
    return {}


def age_anchor_done(store: Any, book_id: int) -> bool:
    """是否做过年龄锚定：先看标签，再兼容旧快照 meta.age_anchor.done（命中后补标签）。"""

    ensure_tags(store)
    if has_tag(store, book_id, AGE_ANCHOR_DONE):
        return True
    try:
        with store.engine.connect() as connection:
            rows = connection.execute(text(
                "select meta -> 'age_anchor' as block from ar_snapshots "
                "where book_id = :b order by id desc"
            ), {"b": int(book_id)}).mappings().all()
        for row in rows:
            block = _parse_block(row.get("block"))
            if block.get("done"):
                mark_tag(store, book_id, AGE_ANCHOR_DONE, source="snapshot_meta")
                return True
    except Exception:  # noqa: BLE001
        return False
    return False


def analyze_all_done(store: Any, book_id: int) -> bool:
    """是否做过一体化全分析：先看标签，再兼容已完成的 PIPELINE 任务（命中后补标签）。"""

    ensure_tags(store)
    if has_tag(store, book_id, ANALYZE_ALL_DONE):
        return True
    try:
        with store.engine.connect() as connection:
            row = connection.execute(text(
                "select 1 from ar_tasks where book_id = :b and task_type = 'PIPELINE' "
                "and status = 'completed' limit 1"
            ), {"b": int(book_id)}).first()
        if row is not None:
            mark_tag(store, book_id, ANALYZE_ALL_DONE, source="pipeline_history")
            return True
    except Exception:  # noqa: BLE001
        return False
    return False


def reconcile_book_tags(store: Any, book_id: int) -> None:
    """跑一遍识别并回填旧数据标签（年龄锚定 / 一体化全分析）。"""

    age_anchor_done(store, book_id)
    analyze_all_done(store, book_id)
