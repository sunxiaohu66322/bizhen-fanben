"""轻量章节切分：只写 chapters 表（规则、免模型），供长篇分析/大纲/细纲使用。

长篇分析只读 chapters 表与原文，不读 scenes/Qdrant/embedding；
LLM 场景索引只在要用检索/观察台/亲密戏研究时才需要。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import text

from app.utils.text import split_chapters
from app.utils.text_encoding import read_text_file


def ensure_chapters(engine: Any, book: dict[str, Any]) -> int:
    book_id = int(book.get("id") or 0)
    if book_id <= 0:
        return 0
    with engine.connect() as connection:
        existing = int(connection.execute(
            text("select count(*) from chapters where book_id = :b"), {"b": book_id},
        ).scalar_one() or 0)
    if existing > 0:
        return existing
    text_value = ""
    for key in ("converted_path", "source_path"):
        raw = str(book.get(key) or "")
        if not raw:
            continue
        path = Path(raw)
        if path.is_file():
            try:
                text_value = read_text_file(path)
                if text_value.strip():
                    break
            except Exception:  # noqa: BLE001
                continue
    if not text_value.strip():
        return 0
    chapters = split_chapters(text_value)
    if not chapters:
        return 0
    with engine.begin() as connection:
        for ch in chapters:
            connection.execute(
                text(
                    "insert into chapters (book_id, chapter_index, title, raw_text, char_count, "
                    "start_paragraph_index, end_paragraph_index) "
                    "values (:b, :i, :t, :r, :n, :s, :e)"
                ),
                {"b": book_id, "i": ch.chapter_index, "t": ch.title, "r": ch.text,
                 "n": ch.char_count, "s": ch.start_paragraph_index,
                 "e": ch.end_paragraph_index},
            )
        connection.execute(
            text("update books set total_chapters = :n where id = :b"),
            {"n": len(chapters), "b": book_id},
        )
    return len(chapters)
