"""源文预处理：确定性程序、零 LLM、100% 覆盖。

产出：chapter_index / paragraph_index / source_hash / chapter_hash / chapter_word_count /
source_offsets / duplicate_chapter_candidates / chapter_title。
行号基准：1，对应原始源文件的物理行；所有行号、偏移由程序计算，禁止模型估算。
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from app.utils.text import is_chapter_title
from app.utils.text_encoding import read_text_file

_CN_NUM = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNIT = {"十": 10, "百": 100, "千": 1000, "万": 10000}
_CHAPTER_NO_RE = re.compile(r"第\s*([零〇一二三四五六七八九十百千万两0-9]+)\s*[章节回卷部篇]")
_HEADING_RE = re.compile(r"^\s*#{1,6}\s+")
_WS_RE = re.compile(r"\s+")


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_chapter_number(title: str) -> int | None:
    match = _CHAPTER_NO_RE.search(title or "")
    if not match:
        return None
    raw = match.group(1).strip()
    if raw.isdigit():
        return int(raw)
    total, current = 0, 0
    for char in raw:
        if char in _CN_NUM:
            current = _CN_NUM[char]
        elif char in _CN_UNIT:
            unit = _CN_UNIT[char]
            if current == 0:
                current = 1
            if unit == 10000:
                total = (total + current) * unit
            else:
                total += current * unit
            current = 0
    return (total + current) or None


def _clean_title(line: str) -> str:
    return _HEADING_RE.sub("", line.strip()).strip()


def read_source_text(path: str | Path) -> str:
    text = read_text_file(Path(path))
    if text.startswith("\ufeff"):
        text = text[1:]
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _paragraph_spans(chapter_text: str, *, base_line: int, base_offset: int) -> list[dict[str, Any]]:
    """在章节文本内按空行切段，返回带行号与偏移的段落。"""

    spans: list[dict[str, Any]] = []
    lines = chapter_text.split("\n")
    buffer: list[str] = []
    start_line = 0
    start_local = 0
    cursor = 0
    for index, line in enumerate(lines):
        line_local = cursor
        cursor += len(line) + 1
        if line.strip():
            if not buffer:
                start_line = base_line + index
                start_local = line_local
            buffer.append(line)
        elif buffer:
            text = "\n".join(buffer).strip()
            if text:
                end_local = start_local + len(text)
                spans.append({
                    "paragraph_index": len(spans) + 1,
                    "start_line": start_line,
                    "end_line": start_line + text.count("\n"),
                    "local_start": start_local,
                    "local_end": start_local + len(text),
                    "start_offset": base_offset + start_local,
                    "end_offset": base_offset + start_local + len(text),
                    "text": text,
                    "text_hash": sha256_text(_WS_RE.sub("", text)),
                })
            buffer = []
    if buffer:
        text = "\n".join(buffer).strip()
        if text:
            spans.append({
                "paragraph_index": len(spans) + 1,
                "start_line": start_line,
                "end_line": start_line + text.count("\n"),
                "local_start": start_local,
                "local_end": start_local + len(text),
                "start_offset": base_offset + start_local,
                "end_offset": base_offset + start_local + len(text),
                "text": text,
                "text_hash": sha256_text(_WS_RE.sub("", text)),
            })
    return spans


def build_chapter_records(raw_text: str) -> dict[str, Any]:
    """把原始全文切成章节记录（不改变原文，仅建立索引）。"""

    text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    if text.startswith("\ufeff"):
        text = text[1:]
    lines = text.split("\n")
    total_lines = len(lines)

    # 每行起始字符偏移
    line_offsets: list[int] = []
    cursor = 0
    for line in lines:
        line_offsets.append(cursor)
        cursor += len(line) + 1
    total_chars = sum(1 for ch in text if not ch.isspace())

    title_positions = [i for i, line in enumerate(lines) if is_chapter_title(line)]
    bounds: list[tuple[int, int, str]] = []  # (start_idx, end_idx_exclusive, title)
    if not title_positions:
        bounds.append((0, total_lines, "正文"))
    else:
        if title_positions[0] > 0:
            prefix = "\n".join(lines[: title_positions[0]]).strip()
            if prefix:
                bounds.append((0, title_positions[0], "序章"))
        for idx, start in enumerate(title_positions):
            end = title_positions[idx + 1] if idx + 1 < len(title_positions) else total_lines
            bounds.append((start, end, _clean_title(lines[start])))

    chapters: list[dict[str, Any]] = []
    seen_hash: dict[str, str] = {}
    number_seen: dict[int, int] = {}
    for position, (start_idx, end_idx, title) in enumerate(bounds, start=1):
        chapter_id = f"ch_{position:04d}"
        block_lines = lines[start_idx:end_idx]
        # 去掉首尾空行，使行号/字符偏移与章节正文严格对齐
        lead = 0
        while lead < len(block_lines) and not block_lines[lead].strip():
            lead += 1
        tail = len(block_lines)
        while tail > lead and not block_lines[tail - 1].strip():
            tail -= 1
        if lead >= tail:
            chapter_text = ""
            start_line = start_idx + 1
            end_line = start_line
            start_offset = line_offsets[start_idx]
            end_offset = start_offset
        else:
            eff_start = start_idx + lead
            eff_end = start_idx + tail  # exclusive
            chapter_text = "\n".join(lines[eff_start:eff_end])
            start_line = eff_start + 1
            end_line = eff_end
            start_offset = line_offsets[eff_start]
            end_offset = line_offsets[eff_end - 1] + len(lines[eff_end - 1])
        parsed = parse_chapter_number(title)
        if parsed is None:
            parsed = position
            parsed_flag = False
        else:
            parsed_flag = True
        occurrence = number_seen.get(parsed, 0) + 1
        number_seen[parsed] = occurrence
        normalized = _WS_RE.sub("", chapter_text)
        chapter_hash = sha256_text(normalized)
        duplicate_of = seen_hash.get(chapter_hash, "")
        if not duplicate_of:
            seen_hash[chapter_hash] = chapter_id
        paragraphs = _paragraph_spans(chapter_text, base_line=start_line, base_offset=start_offset)
        chapters.append({
            "chapter_id": chapter_id,
            "chapter_number": parsed,
            "chapter_occurrence": occurrence,
            "chapter_title": title,
            "chapter_hash": chapter_hash,
            "word_count": len(normalized),
            "char_count": len(chapter_text),
            "start_line": start_line,
            "end_line": end_line,
            "start_offset": start_offset,
            "end_offset": end_offset,
            "duplicate_candidate": bool(duplicate_of),
            "duplicate_of": duplicate_of,
            "text": chapter_text,
            "meta": {"number_parsed": parsed_flag, "position": position},
            "paragraphs": paragraphs,
        })

    return {
        "source_hash": sha256_text(text),
        "total_chapters": len(chapters),
        "total_chars": total_chars,
        "total_lines": total_lines,
        "chapters": chapters,
        "duplicate_candidates": [c["chapter_id"] for c in chapters if c["duplicate_candidate"]],
    }


def build_from_file(path: str | Path) -> dict[str, Any]:
    raw = read_source_text(path)
    result = build_chapter_records(raw)
    result["source_path"] = str(path)
    return result


def build_from_text(text: str) -> dict[str, Any]:
    """从已清洗的全文切章（清洗稿由 source_clean.prepare_source 产出，行数与源文件一致）。"""
    return build_chapter_records(text)
