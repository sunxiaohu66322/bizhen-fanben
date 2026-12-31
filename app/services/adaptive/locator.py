"""多类型定位器与模糊定位。

支持：行范围 / 章节范围 / 字符偏移 / 文本锚点 / 人名与别名 / 事件或关系描述 /
asset_id / 自然语言 / 组合定位。模糊定位只复用已有章节索引、段落索引、事件库、
资产证据与确定性检索；不强制向量化。无法可靠定位时返回 target_unresolved，
绝不退化为“默认全书重读”。
"""

from __future__ import annotations

import json
import re
from typing import Any

from app.services.adaptive.store import AdaptiveStore, find_in_text, normalize_ws

LOCATOR_TYPES = (
    "line_range", "chapter_range", "char_offset", "text_anchor", "character_name",
    "event_description", "asset_id", "natural_language", "composite",
)

_PUNCT_RE = re.compile(r"[，。！？；：、,.!?;:\s\"'“”‘’（）()\[\]【】《》<>…—\-~`]+")
_STOPWORDS = {
    "什么", "这个", "那个", "这里", "那里", "人物", "资料", "内容", "应该", "不是", "没有",
    "错误", "写错", "不对", "修正", "修改", "原文", "章节", "里面", "关于", "的时", "时候",
    "其实", "但是", "因为", "所以", "他们", "她们", "我们", "自己", "一个", "以及", "或者",
}
_QUESTION_RE = re.compile(r"^(为什么|怎么|是不是|是否|哪里|哪章|谁|何时)")


# ------------------------------------------------------------------ keywords
def extract_keywords(text: str, limit: int = 10) -> list[str]:
    """确定性关键词抽取：标点切分 + 中文双字词补充，去停用词。"""

    raw = str(text or "").strip()
    if not raw:
        return []
    keywords: list[str] = []
    for piece in _PUNCT_RE.split(raw):
        piece = piece.strip()
        if len(piece) < 2 or piece in _STOPWORDS:
            continue
        if _QUESTION_RE.match(piece) and len(piece) > 4:
            piece = _QUESTION_RE.sub("", piece).strip()
        if 2 <= len(piece) <= 12:
            keywords.append(piece)
        elif len(piece) > 12:
            keywords.append(piece[:8])
            # 中文长句补充双字切分（保守：只取前半段）
            for i in range(0, min(len(piece) - 1, 14), 2):
                bg = piece[i:i + 2]
                if bg not in _STOPWORDS and re.match(r"^[\u4e00-\u9fff]{2}$", bg):
                    keywords.append(bg)
    # 去重保序
    seen: set[str] = set()
    out: list[str] = []
    for kw in keywords:
        if kw in seen:
            continue
        seen.add(kw)
        out.append(kw)
        if len(out) >= limit:
            break
    return out


# ------------------------------------------------------------------ helpers
def _chapter_by_id(chapters: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {str(c["chapter_id"]): c for c in chapters}


def _chapter_by_number(chapters: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    return {int(c["chapter_number"]): c for c in chapters}


def _line_to_chapter(chapters: list[dict[str, Any]], line: int) -> dict[str, Any] | None:
    for chapter in chapters:
        if int(chapter["start_line"]) <= line <= int(chapter["end_line"]):
            return chapter
    return None


def _offset_to_chapter(chapters: list[dict[str, Any]], offset: int) -> dict[str, Any] | None:
    for chapter in chapters:
        if int(chapter["start_offset"]) <= offset <= int(chapter["end_offset"]):
            return chapter
    return None


def _target(chapter: dict[str, Any], *, start_line: int | None = None, end_line: int | None = None,
            start_offset: int | None = None, end_offset: int | None = None,
            paragraph_id: str = "", match: str = "", why: str = "", score: float = 0.5,
            asset_id: str = "", event_id: str = "") -> dict[str, Any]:
    c_start = int(chapter["start_line"])
    c_end = int(chapter["end_line"])
    sl = max(c_start, min(c_end, int(start_line if start_line is not None else c_start)))
    el = max(sl, min(c_end, int(end_line if end_line is not None else sl)))
    return {
        "chapter_id": str(chapter["chapter_id"]),
        "chapter_number": int(chapter["chapter_number"]),
        "chapter_title": str(chapter.get("chapter_title") or ""),
        "paragraph_id": paragraph_id,
        "start_line": sl, "end_line": el,
        "start_offset": int(start_offset if start_offset is not None else chapter.get("start_offset") or 0),
        "end_offset": int(end_offset if end_offset is not None else chapter.get("end_offset") or 0),
        "match": match, "why": why[:80], "score": round(float(score), 3),
        "asset_id": asset_id, "event_id": event_id,
    }


def _dedupe_targets(targets: list[dict[str, Any]], limit: int = 40) -> list[dict[str, Any]]:
    seen: set[tuple[str, int, int]] = set()
    out: list[dict[str, Any]] = []
    for t in sorted(targets, key=lambda x: -float(x.get("score") or 0)):
        key = (str(t["chapter_id"]), int(t["start_line"]), int(t["end_line"]))
        if key in seen:
            continue
        seen.add(key)
        out.append(t)
        if len(out) >= limit:
            break
    return out


def build_alias_index(store: AdaptiveStore, book_id: int) -> dict[str, str]:
    """别名 → 规范名（来自人物资产与事件人物字段）。"""

    index: dict[str, str] = {}
    for asset in store.list_assets(book_id, asset_type="character_profile"):
        content = asset.get("content") or {}
        name = str(content.get("name") or asset.get("asset_key") or "").strip()
        if not name:
            continue
        index.setdefault(name, name)
        for alias in content.get("aliases") or []:
            alias = str(alias or "").strip()
            if alias:
                index.setdefault(alias, name)
    for event in store.list_events(book_id, limit=5000):
        for raw_name in (event.get("characters") or []):
            name = str(raw_name or "").strip()
            if name:
                index.setdefault(name, name)
    return index


# ------------------------------------------------------------------ locators
def _locate_line_range(store: AdaptiveStore, snapshot_id: int, chapters: list[dict[str, Any]],
                       locator: dict[str, Any]) -> list[dict[str, Any]]:
    try:
        start_line = int(locator.get("start_line") or locator.get("line_start") or 0)
        end_line = int(locator.get("end_line") or locator.get("line_end") or start_line)
    except (TypeError, ValueError):
        return []
    if start_line <= 0:
        return []
    end_line = max(start_line, end_line)
    out: list[dict[str, Any]] = []
    for chapter in chapters:
        c_start, c_end = int(chapter["start_line"]), int(chapter["end_line"])
        if c_end < start_line or c_start > end_line:
            continue
        sl, el = max(c_start, start_line), min(c_end, end_line)
        out.append(_target(chapter, start_line=sl, end_line=el, match="line_range",
                           why=f"行 {sl}-{el}", score=0.99))
    return out


def _locate_chapter_range(chapters: list[dict[str, Any]],
                          locator: dict[str, Any]) -> list[dict[str, Any]]:
    try:
        start = int(locator.get("start_chapter") or locator.get("chapter_start") or 0)
        end = int(locator.get("end_chapter") or locator.get("chapter_end") or start)
    except (TypeError, ValueError):
        return []
    if start <= 0:
        return []
    end = max(start, end)
    out: list[dict[str, Any]] = []
    for chapter in chapters:
        number = int(chapter["chapter_number"])
        if start <= number <= end:
            out.append(_target(chapter, start_line=int(chapter["start_line"]),
                               end_line=int(chapter["end_line"]), match="chapter_range",
                               why=f"第{number}章", score=0.95))
    return out


def _locate_char_offset(chapters: list[dict[str, Any]],
                        locator: dict[str, Any]) -> list[dict[str, Any]]:
    try:
        start = int(locator.get("start_offset") or locator.get("offset") or 0)
        end = int(locator.get("end_offset") or start)
    except (TypeError, ValueError):
        return []
    if start < 0:
        return []
    end = max(start, end)
    out: list[dict[str, Any]] = []
    for chapter in chapters:
        c_start, c_end = int(chapter["start_offset"]), int(chapter["end_offset"])
        if c_end < start or c_start > end:
            continue
        eff_start = max(c_start, start)
        eff_end = max(eff_start, min(c_end, end))
        out.append(_target(chapter, start_line=_line_of_offset(chapter, eff_start),
                           end_line=_line_of_offset(chapter, max(eff_start, eff_end - 1)),
                           start_offset=eff_start, end_offset=eff_end, match="char_offset",
                           why=f"字符 {eff_start}-{eff_end}", score=0.97))
    return out


def _line_of_offset(chapter: dict[str, Any], offset: int) -> int:
    text_value = str(chapter.get("text") or "")
    rel = max(0, int(offset) - int(chapter.get("start_offset") or 0))
    return int(chapter["start_line"]) + text_value[:rel].count("\n")


def _locate_text_anchor(chapters: list[dict[str, Any]], locator: dict[str, Any],
                        limit: int = 12) -> list[dict[str, Any]]:
    anchor = str(locator.get("text") or locator.get("keyword") or "").strip()
    if len(anchor) < 2:
        return []
    out: list[dict[str, Any]] = []
    for chapter in chapters:
        text_value = str(chapter.get("text") or "")
        hit = find_in_text(text_value, anchor)
        if hit is None:
            continue
        start_char, end_char = hit
        # 字符偏移 → 物理行号（源文件物理行基准，不估算）
        base_offset = int(chapter.get("start_offset") or 0)
        base_line = int(chapter["start_line"])
        start_line = base_line + text_value[:start_char].count("\n")
        end_line = start_line + text_value[start_char:end_char].count("\n")
        out.append(_target(chapter, start_line=start_line, end_line=end_line,
                           start_offset=base_offset + start_char, end_offset=base_offset + end_char,
                           match="text_anchor", why=f"文本锚点《{anchor[:16]}》", score=0.9))
        if len(out) >= limit:
            break
    return out


def _locate_character(store: AdaptiveStore, book_id: int, snapshot_id: int,
                      chapters: list[dict[str, Any]], locator: dict[str, Any],
                      limit: int = 24) -> list[dict[str, Any]]:
    name = str(locator.get("name") or locator.get("character_name") or "").strip()
    if not name:
        return []
    alias_index = build_alias_index(store, book_id)
    names = {name}
    for alias, canonical in alias_index.items():
        if canonical == name or alias == name:
            names.add(alias)
            names.add(canonical)
    names = {n for n in names if len(n) >= 2}
    if not names:
        return []
    out: list[dict[str, Any]] = []
    for chapter in chapters:
        chapter_id = str(chapter["chapter_id"])
        paragraphs = store.list_paragraphs(snapshot_id, chapter_id)
        if paragraphs:
            for paragraph in paragraphs:
                body = str(paragraph.get("text") or "")
                if any(n in body for n in names):
                    out.append(_target(
                        chapter, start_line=int(paragraph["start_line"]),
                        end_line=int(paragraph["end_line"]),
                        start_offset=int(paragraph.get("start_offset") or 0),
                        end_offset=int(paragraph.get("end_offset") or 0),
                        paragraph_id=str(paragraph["paragraph_id"]),
                        match="character_name", why=f"提及 {name}", score=0.75,
                    ))
                    if len(out) >= limit:
                        return out
        else:
            text_value = str(chapter.get("text") or "")
            if any(n in text_value for n in names):
                out.append(_target(chapter, match="character_name", why=f"提及 {name}", score=0.7))
                if len(out) >= limit:
                    return out
    return out


def _locate_event_description(store: AdaptiveStore, book_id: int, snapshot_id: int,
                              chapters: list[dict[str, Any]], locator: dict[str, Any],
                              keywords: list[str], limit: int = 16) -> list[dict[str, Any]]:
    description = str(locator.get("description") or locator.get("text") or "").strip()
    terms = keywords or extract_keywords(description)
    if not terms:
        return []
    by_id = _chapter_by_id(chapters)
    out: list[dict[str, Any]] = []
    for event in store.list_events(book_id, limit=5000):
        haystack = " ".join([
            str(event.get("summary") or ""), str(event.get("cause") or ""),
            str(event.get("result") or ""), json.dumps(event.get("state_changes") or [], ensure_ascii=False),
        ])
        hits = sum(1 for term in terms if term in haystack)
        if hits <= 0:
            continue
        chapter = by_id.get(str(event.get("chapter_id") or ""))
        if chapter is None:
            continue
        score = min(0.95, 0.55 + 0.1 * hits)
        evidence_refs = event.get("evidence_refs") or []
        if isinstance(evidence_refs, list) and evidence_refs:
            for ref in evidence_refs[:2]:
                if isinstance(ref, dict) and ref.get("chapter_id"):
                    ref_chapter = by_id.get(str(ref["chapter_id"])) or chapter
                    out.append(_target(
                        ref_chapter, start_line=int(ref.get("start_line") or ref_chapter["start_line"]),
                        end_line=int(ref.get("end_line") or ref.get("start_line") or ref_chapter["start_line"]),
                        match="event", why=f"事件 {str(event.get('event_id'))[:8]}", score=score,
                        event_id=str(event.get("event_id") or ""),
                    ))
        else:
            out.append(_target(chapter, start_line=int(chapter["start_line"]),
                               end_line=int(chapter["end_line"]), match="event",
                               why=f"事件 {str(event.get('event_id'))[:8]}", score=score,
                               event_id=str(event.get("event_id") or "")))
        if len(out) >= limit:
            break
    return out


def _locate_asset(store: AdaptiveStore, book_id: int, snapshot_id: int,
                  chapters: list[dict[str, Any]], locator: dict[str, Any],
                  limit: int = 12) -> list[dict[str, Any]]:
    asset_id = str(locator.get("asset_id") or locator.get("id") or "").strip()
    if not asset_id:
        return []
    asset = store.get_asset(asset_id)
    if asset is None:
        matches = [a for a in store.list_assets(book_id, include_inactive=True, limit=2000)
                   if str(a.get("asset_id") or "").startswith(asset_id)]
        asset = matches[0] if matches else None
    if asset is None:
        return []
    by_id = _chapter_by_id(chapters)
    out: list[dict[str, Any]] = []
    for ref in (asset.get("evidence_refs") or []):
        if not isinstance(ref, dict) or not ref.get("chapter_id"):
            continue
        chapter = by_id.get(str(ref["chapter_id"]))
        if chapter is None:
            continue
        out.append(_target(
            chapter, start_line=int(ref.get("start_line") or chapter["start_line"]),
            end_line=int(ref.get("end_line") or ref.get("start_line") or chapter["start_line"]),
            start_offset=int(ref.get("start_offset") or 0), end_offset=int(ref.get("end_offset") or 0),
            match="asset_evidence", why=f"资产 {asset.get('asset_key')} 证据", score=0.92,
            asset_id=str(asset["asset_id"]),
        ))
        if len(out) >= limit:
            return out
    if not out:
        scope = asset.get("scope") or {}
        chapters_scope = scope.get("chapters") or []
        if isinstance(chapters_scope, list) and len(chapters_scope) == 2 and chapters_scope[0]:
            for chapter in chapters:
                if int(chapters_scope[0]) <= int(chapter["chapter_number"]) <= int(chapters_scope[1] or chapters_scope[0]):
                    out.append(_target(chapter, start_line=int(chapter["start_line"]),
                                       end_line=int(chapter["end_line"]), match="asset_scope",
                                       why=f"资产 {asset.get('asset_key')} 范围", score=0.7,
                                       asset_id=str(asset["asset_id"])))
                    if len(out) >= 8:
                        break
    return out


def _locate_keywords(store: AdaptiveStore, snapshot_id: int, chapters: list[dict[str, Any]],
                     keywords: list[str], *, match: str = "keyword", limit: int = 20) -> list[dict[str, Any]]:
    if not keywords:
        return []
    out: list[dict[str, Any]] = []
    for chapter in chapters:
        chapter_id = str(chapter["chapter_id"])
        paragraphs = store.list_paragraphs(snapshot_id, chapter_id)
        if paragraphs:
            for paragraph in paragraphs:
                body = str(paragraph.get("text") or "")
                hits = [kw for kw in keywords if kw in body]
                if not hits:
                    continue
                out.append(_target(
                    chapter, start_line=int(paragraph["start_line"]),
                    end_line=int(paragraph["end_line"]),
                    start_offset=int(paragraph.get("start_offset") or 0),
                    end_offset=int(paragraph.get("end_offset") or 0),
                    paragraph_id=str(paragraph["paragraph_id"]), match=match,
                    why=f"命中关键词 {','.join(hits[:3])}", score=0.6 + 0.08 * min(3, len(hits)),
                ))
                if len(out) >= limit:
                    return out
        else:
            text_value = str(chapter.get("text") or "")
            hits = [kw for kw in keywords if kw in text_value]
            if hits:
                out.append(_target(chapter, match=match, why=f"命中关键词 {','.join(hits[:3])}",
                                   score=0.55 + 0.08 * min(3, len(hits))))
                if len(out) >= limit:
                    return out
    return out


def _llm_rank_candidates(llm: Any, instruction: str, keywords: list[str],
                         candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """用 SOURCE_TARGET_LOCATE 在候选片段中排序（只允许从候选里选）。"""

    if llm is None or not candidates:
        return []
    payload = [{
        "chapter_id": c["chapter_id"], "paragraph_id": c.get("paragraph_id") or "",
        "start_line": c["start_line"], "end_line": c["end_line"],
        "chapter_number": c.get("chapter_number"),
        "snippet": str(c.get("snippet") or c.get("why") or "")[:80],
    } for c in candidates[:30]]
    try:
        raw = llm.ask_json(
            "SOURCE_TARGET_LOCATE",
            variables={
                "instruction": instruction[:400],
                "keywords": "、".join(keywords) or instruction[:80],
                "candidates": json.dumps(payload, ensure_ascii=False),
            },
            input_range="locate",
            cacheable=False,
        )
    except Exception:  # noqa: BLE001
        return []
    if raw.get("unresolved"):
        return []
    by_key = {(c["chapter_id"], c.get("paragraph_id") or "", int(c["start_line"])): c for c in candidates}
    out: list[dict[str, Any]] = []
    for sel in (raw.get("selected") or [])[:8]:
        if not isinstance(sel, dict):
            continue
        key = (str(sel.get("chapter_id") or ""), str(sel.get("paragraph_id") or ""),
               int(sel.get("start_line") or 0))
        base = by_key.get(key)
        if base is None:
            # 允许按 chapter_id + 行范围宽松匹配
            loose = [c for c in candidates
                     if c["chapter_id"] == key[0]
                     and int(c["start_line"]) <= int(sel.get("start_line") or 0) <= int(c["end_line"])]
            base = loose[0] if loose else None
        if base is None:
            continue
        ranked = dict(base)
        ranked["score"] = round(0.6 + 0.35 * float(sel.get("score") or 0.5), 3)
        ranked["match"] = "llm_ranked"
        ranked["why"] = str(sel.get("why") or base.get("why") or "")[:80]
        ranked["start_line"] = int(sel.get("start_line") or base["start_line"])
        ranked["end_line"] = int(sel.get("end_line") or base["end_line"])
        out.append(ranked)
    return out


def _paragraph_snippet(store: AdaptiveStore, snapshot_id: int, target: dict[str, Any]) -> str:
    if target.get("paragraph_id"):
        return ""
    chapter = store.get_chapter(snapshot_id, chapter_id=target["chapter_id"])
    if not chapter:
        return ""
    lines = str(chapter.get("text") or "").split("\n")
    base = int(chapter["start_line"])
    lo = max(0, int(target["start_line"]) - base)
    hi = min(len(lines), int(target["end_line"]) - base + 1)
    return normalize_ws("\n".join(lines[lo:hi]))[:100]


def resolve_locator(
    *, store: AdaptiveStore, book_id: int, snapshot_id: int, locator: dict[str, Any] | None,
    instruction: str = "", keywords: list[str] | None = None, llm: Any = None,
) -> dict[str, Any]:
    """把任意定位器解析为原文行范围目标；定位不可靠时返回 target_unresolved。"""

    locator = locator if isinstance(locator, dict) else {}
    locator_type = str(locator.get("type") or "").strip()
    chapters = store.list_chapters(snapshot_id)
    snapshot = store.get_snapshot(snapshot_id) or {}
    total_chapters = len(chapters)
    if not chapters:
        return {"status": "target_unresolved", "targets": [], "locator_type": locator_type,
                "reason": "source_not_preprocessed", "total_chapters": 0}
    keywords = list(keywords or [])
    if not keywords:
        keywords = [str(k) for k in (locator.get("keywords") or []) if str(k).strip()]
    if not keywords and instruction:
        keywords = extract_keywords(instruction)
    if not keywords:
        for key in ("keyword", "query", "text", "name", "character_name", "description"):
            if locator.get(key):
                keywords = extract_keywords(str(locator[key]))
                break

    targets: list[dict[str, Any]] = []
    used_types: list[str] = []
    if locator_type == "composite" or isinstance(locator.get("items"), list):
        for item in (locator.get("items") or [])[:8]:
            if isinstance(item, dict):
                sub = resolve_locator(store=store, book_id=book_id, snapshot_id=snapshot_id,
                                      locator=item, instruction=instruction, keywords=keywords, llm=None)
                targets.extend(sub.get("targets") or [])
                used_types.append(str(item.get("type") or "unknown"))
        used_types.append("composite")
    else:
        if locator_type in ("line_range", "") and (locator.get("start_line") or locator.get("line_start")):
            targets.extend(_locate_line_range(store, snapshot_id, chapters, locator))
            used_types.append("line_range")
        if locator_type in ("chapter_range", "") and (locator.get("start_chapter") or locator.get("chapter_start")):
            targets.extend(_locate_chapter_range(chapters, locator))
            used_types.append("chapter_range")
        if locator_type in ("char_offset", "") and (locator.get("start_offset") or locator.get("offset")):
            targets.extend(_locate_char_offset(chapters, locator))
            used_types.append("char_offset")
        if locator_type == "text_anchor" or locator.get("text"):
            targets.extend(_locate_text_anchor(chapters, locator))
            used_types.append("text_anchor")
        if locator_type == "character_name" or locator.get("character_name") or locator.get("name"):
            targets.extend(_locate_character(store, book_id, snapshot_id, chapters, locator))
            used_types.append("character_name")
        if locator_type == "event_description" or locator.get("description"):
            targets.extend(_locate_event_description(
                store, book_id, snapshot_id, chapters, locator, keywords))
            used_types.append("event_description")
        if locator_type == "asset_id" or locator.get("asset_id"):
            targets.extend(_locate_asset(store, book_id, snapshot_id, chapters, locator))
            used_types.append("asset_id")
        if locator_type in ("natural_language", "keyword", "") or (
            locator_type not in LOCATOR_TYPES and (instruction or locator.get("query"))
        ):
            query_terms = keywords or extract_keywords(str(locator.get("query") or instruction))
            targets.extend(_locate_keywords(store, snapshot_id, chapters, query_terms))
            used_types.append("keyword")
        # 若显式类型没有命中，用关键词做一次兜底模糊定位（仍然只查本地索引）
        if not targets and keywords and locator_type not in ("natural_language", "keyword"):
            targets.extend(_locate_keywords(store, snapshot_id, chapters, keywords))
            used_types.append("keyword_fallback")

    targets = _dedupe_targets(targets)
    # 候选很少或来自自然语言时，用模型在候选中排序（不扩库、不编造位置）
    if llm is not None and 0 < len(targets) <= 12 and any(
        t.get("match") in ("keyword", "keyword_fallback", "natural_language") for t in targets
    ):
        for t in targets:
            if not t.get("snippet"):
                t["snippet"] = _paragraph_snippet(store, snapshot_id, t)
        ranked = _llm_rank_candidates(llm, instruction or str(locator.get("query") or ""),
                                      keywords, targets)
        if ranked:
            targets = _dedupe_targets(ranked + targets)
            used_types.append("llm_ranked")

    if not targets:
        reason = "no_deterministic_candidates"
        if locator_type not in LOCATOR_TYPES and not locator_type:
            reason = "locator_missing"
        return {
            "status": "target_unresolved", "targets": [], "locator_type": locator_type,
            "used": used_types, "keywords": keywords[:10], "total_chapters": total_chapters,
            "reason": reason,
            "note": "未能可靠定位；请补充章节/行号/文本锚点，系统不会默认重读全书。",
        }
    status = "resolved" if (len(targets) == 1 or float(targets[0].get("score") or 0) >= 0.85) else "ambiguous"
    return {
        "status": status, "targets": targets, "locator_type": locator_type, "used": used_types,
        "keywords": keywords[:10], "total_chapters": total_chapters,
        "candidate_count": len(targets),
    }


# ------------------------------------------------------------------ context
def _chapter_lines(chapter: dict[str, Any], start_line: int, end_line: int) -> list[str]:
    lines = str(chapter.get("text") or "").split("\n")
    base = int(chapter["start_line"])
    lo = max(0, start_line - base)
    hi = min(len(lines), end_line - base + 1)
    if lo >= len(lines) or hi <= lo:
        return []
    return lines[lo:hi]


def build_context(
    *, store: AdaptiveStore, snapshot_id: int, targets: list[dict[str, Any]],
    config: dict[str, Any], expand: bool = False, max_total_lines: int | None = None,
) -> dict[str, Any]:
    """按目标读取局部原文上下文（前后 100 行、上限 1000 行；章节前后 2、最多扩展 20 章）。"""

    repair_cfg = config.get("repair") or {}
    before = max(0, int(repair_cfg.get("line_context_before", 100) or 100))
    after = max(0, int(repair_cfg.get("line_context_after", 100) or 100))
    cap = int(max_total_lines or repair_cfg.get("max_context_lines", 1000) or 1000)
    ch_before = max(0, int(repair_cfg.get("chapter_context_before", 2) or 2))
    ch_after = max(0, int(repair_cfg.get("chapter_context_after", 2) or 2))
    max_chapters = max(1, int(repair_cfg.get("max_expanded_chapters", 20) or 20))
    snapshot = store.get_snapshot(snapshot_id) or {}
    total_lines = int(snapshot.get("total_lines") or 0)
    chapters = store.list_chapters(snapshot_id)
    by_id = _chapter_by_id(chapters)
    by_number = _chapter_by_number(chapters)

    windows: list[dict[str, Any]] = []
    used_lines = 0
    truncated = False
    for target in targets[:12]:
        chapter = by_id.get(str(target.get("chapter_id") or ""))
        if chapter is None:
            continue
        c_start, c_end = int(chapter["start_line"]), int(chapter["end_line"])
        sl = max(c_start, int(target["start_line"]) - before)
        el = min(c_end, int(target["end_line"]) + after)
        if expand:
            number = int(chapter["chapter_number"])
            first = max(1, number - ch_before)
            last = min(len(chapters), number + ch_after)
            expanded = [by_number[n] for n in range(first, last + 1) if n in by_number]
            expanded = expanded[:max_chapters]
            if expanded:
                sl = min(sl, min(int(c["start_line"]) for c in expanded))
                el = max(el, max(int(c["end_line"]) for c in expanded))
        if total_lines:
            sl = max(1, sl)
            el = min(total_lines, el)
        room = cap - used_lines
        if room <= 0:
            truncated = True
            break
        if el - sl + 1 > room:
            truncated = True
            # 以目标为中心收缩窗口
            center = int(target["start_line"])
            half = max(0, room // 2)
            sl = max(sl, center - half)
            el = min(el, sl + room - 1)
        # 逐章切片（可能跨章）
        segments: list[dict[str, Any]] = []
        for chapter_item in chapters:
            c_start, c_end = int(chapter_item["start_line"]), int(chapter_item["end_line"])
            if c_end < sl or c_start > el:
                continue
            seg_sl, seg_el = max(c_start, sl), min(c_end, el)
            lines = _chapter_lines(chapter_item, seg_sl, seg_el)
            if not lines:
                continue
            segments.append({
                "chapter_id": str(chapter_item["chapter_id"]),
                "chapter_number": int(chapter_item["chapter_number"]),
                "chapter_title": str(chapter_item.get("chapter_title") or ""),
                "start_line": seg_sl, "end_line": seg_sl + len(lines) - 1,
                "text": "\n".join(f"{seg_sl + i}: {line}" for i, line in enumerate(lines)),
            })
            used_lines += len(lines)
        if segments:
            windows.append({
                "chapter_id": str(chapter["chapter_id"]),
                "chapter_number": int(chapter["chapter_number"]),
                "start_line": segments[0]["start_line"], "end_line": segments[-1]["end_line"],
                "segments": segments,
            })
    # 合并为单一 context 文本
    parts: list[str] = []
    for window in windows:
        for seg in window["segments"]:
            parts.append(
                f"### {seg['chapter_id']} 第{seg['chapter_number']}章《{seg['chapter_title']}》"
                f"（行 {seg['start_line']}-{seg['end_line']}）\n{seg['text']}"
            )
    context_text = "\n\n".join(parts)
    return {
        "windows": windows,
        "context_text": context_text,
        "lines_used": used_lines,
        "max_lines": cap,
        "truncated": truncated,
        "expanded": bool(expand),
        "chapters_touched": sorted({seg["chapter_id"] for w in windows for seg in w["segments"]}),
    }


def source_lines(store: AdaptiveStore, snapshot_id: int, *, start_line: int, end_line: int,
                 max_lines: int = 500) -> dict[str, Any]:
    """按物理行号读取原文片段（1-based，源文件物理行）。"""

    snapshot = store.get_snapshot(snapshot_id) or {}
    total_lines = int(snapshot.get("total_lines") or 0)
    sl = max(1, int(start_line))
    el = max(sl, int(end_line))
    if total_lines:
        el = min(total_lines, el)
    if el - sl + 1 > max_lines:
        el = sl + max_lines - 1
    chapters = store.list_chapters(snapshot_id)
    segments: list[dict[str, Any]] = []
    for chapter in chapters:
        c_start, c_end = int(chapter["start_line"]), int(chapter["end_line"])
        if c_end < sl or c_start > el:
            continue
        seg_sl, seg_el = max(c_start, sl), min(c_end, el)
        lines = _chapter_lines(chapter, seg_sl, seg_el)
        if not lines:
            continue
        segments.append({
            "chapter_id": str(chapter["chapter_id"]),
            "chapter_number": int(chapter["chapter_number"]),
            "chapter_title": str(chapter.get("chapter_title") or ""),
            "start_line": seg_sl, "end_line": seg_sl + len(lines) - 1,
            "lines": [{"line": seg_sl + i, "text": line} for i, line in enumerate(lines)],
        })
    return {"start_line": sl, "end_line": el, "total_lines": total_lines, "segments": segments}
