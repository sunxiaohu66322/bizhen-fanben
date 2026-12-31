"""把大纲 / 细纲 / 人物卡 + 原始档案序列化成一份 `pipeline.json`，交给任何一个复写器（模型）跑：

    pipeline.json
      book / run / style / world / cast(人设上下文) / outline
      chapters[]: {chapter, title, beats, context, cardRef}
      contract: {chapterFloor, wordTarget, pacingUnit}

这样任何外部 API 拿到同一个 JSON 都能产出同一本书；也方便任务分给多个 worker，
它们不需要改共享代码，只写各自目录。

V4.1 修订（2026-12-31）：
- beats 输入兼容两种形态：① chapter 对象直接带 `beats` 列表；② `{"chapter":n,"beats":{...章节对象...}}` 包装。
  旧实现假定 `item["beats"]` 一定是 dict，遇到真实 `beats.json`（list）会 AttributeError 或把 wordBudget 读成 0。
- wordTarget 只累加真实存在的预算（章级 wordBudget → 节拍 lineBudget 之和），
  缺失不编造 1200 默认值；并给出 `budgetStatus` 与缺预算的章节号。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _int(value: Any) -> int:
    try:
        number = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return number


def _chapter_parts(item: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """返回 (chapter_no, 章节对象)。章节对象一定带 `beats` 列表。"""

    inner = item.get("beats")
    if isinstance(inner, dict):
        chapter = inner
    else:
        chapter = item
    number = _int(chapter.get("chapter") or item.get("chapter"))
    raw_beats = chapter.get("beats")
    beats_list = raw_beats if isinstance(raw_beats, list) else []
    return number, {**chapter, "beats": beats_list}


def _chapter_budget(chapter: dict[str, Any]) -> int:
    """章级 wordBudget 优先；没有就累加节拍 lineBudget；都没有返回 0（不编造）。"""

    explicit = _int(chapter.get("wordBudget"))
    if explicit > 0:
        return explicit
    return sum(_int(beat.get("lineBudget")) for beat in chapter.get("beats") or [])


def assemble(
    *,
    book: dict[str, Any],
    run: dict[str, Any],
    report: dict[str, Any],
    style: dict[str, Any],
    outline: dict[str, Any],
    beats: list[dict[str, Any]],
    cards: list[dict[str, Any]],
) -> dict[str, Any]:
    style_features = (style.get("features") or {})
    style_summary = "；".join(
        v for v in (style_features.get("overall"), style_features.get("sentence"),
                    style_features.get("dialogue"), style_features.get("psychology"))
        if v
    )[:300]
    chapters = []
    total = 0
    missing_budget: list[int] = []
    for item in beats or []:
        if not isinstance(item, dict):
            continue
        number, chapter = _chapter_parts(item)
        budget = _chapter_budget(chapter)
        total += budget
        if budget <= 0:
            missing_budget.append(number)
        chapters.append({
            "chapter": number,
            "title": str(chapter.get("title") or ""),
            "beats": chapter.get("beats") or [],
            "context": item.get("context") or "",
            "cardRef": item.get("cardRef") or [],
            "wordBudget": budget,
            "degraded": bool(chapter.get("degraded")),
        })
    chapters.sort(key=lambda row: row["chapter"])
    if not chapters:
        budget_status = "unavailable"
    elif missing_budget:
        budget_status = "partial" if total > 0 else "unavailable"
    else:
        budget_status = "complete"
    return {
        "schemaVersion": 2,
        "generatedAt": now_iso(),
        "book": {"title": book.get("title"), "author": book.get("author")},
        "run": {"id": run.get("id"), "model": run.get("model"), "promptVersion": run.get("prompt_version")},
        "style": {"summary": style_summary, "forbidden": style_features.get("forbidden") or []},
        "world": {"rules": (report.get("worldRules") or [])[:8], "commonFixes": (report.get("commonFixes") or [])[:8]},
        "cast": [
            {"name": c.get("name"), "role": c.get("role"), "identity": c.get("identity"),
             "cardFile": f"人物库/{c.get('name')}.md"}
            for c in cards
        ],
        "outline": outline,
        "chapters": chapters,
        "contract": {
            "chapterFloor": 1800,
            "wordTarget": total,
            "wordTargetStatus": budget_status,
            "chaptersMissingBudget": missing_budget,
            "pacingUnit": "one beat ≈ 200–400 字；带【展开】的节拍按细纲给的字数写足",
            "mustDo": [
                "逐节拍推进，不合并不跳过",
                "章末落到细纲钩子",
                "不改人名/关系/时间/规则",
                "连续照抄原文不超过 12 字",
            ],
        },
    }


def render_md(pipeline: dict[str, Any]) -> str:
    lines = [f"# 《{(pipeline.get('book') or {}).get('title')}》复写流水线", ""]
    contract = pipeline.get("contract") or {}
    target = _int(contract.get("wordTarget"))
    target_text = str(target) if target > 0 else "未提供（字数额度缺失，不编造）"
    lines.append(f"> run #{pipeline['run']['id']} · 模型 {pipeline['run']['model']} · "
                 f"章数 {len(pipeline['chapters'])} · 字数目标 {target_text}")
    if contract.get("wordTargetStatus") and contract.get("wordTargetStatus") != "complete":
        missing = contract.get("chaptersMissingBudget") or []
        lines.append(f"> 预算状态：{contract.get('wordTargetStatus')}（缺预算章节：{missing or '全部'}）")
    lines.append("")
    lines.append("## 文风")
    lines.append(pipeline["style"]["summary"] or "材料不足")
    if pipeline["style"]["forbidden"]:
        lines += ["", "禁止写法："] + [f"- {x}" for x in pipeline["style"]["forbidden"]]
    lines.append("")
    lines.append("## 人设（卡片在 人物库/ 下）")
    cast = pipeline.get("cast") or []
    if cast:
        lines += [f"- {c['name']}（{c['role']}）：{c['identity']}" for c in cast]
    else:
        lines.append("（本包未包含人物卡）")
    lines.append("")
    lines.append("## 全书大纲")
    outline = pipeline.get("outline") or {}
    lines.append(f"- 一句话：{outline.get('logline') or '材料不足'}")
    for part in outline.get("parts") or []:
        rng = part.get("chapterRange") or [0, 0]
        lines.append(f"- 第{part.get('part')}幕 {part.get('name')}（{rng[0]}—{rng[1]}）：{part.get('summary')}")
    lines.append("")
    lines.append("## 逐章")
    for chapter in pipeline["chapters"]:
        lines.append(f"### 第{chapter['chapter']}章 {chapter['title']}")
        for beat in chapter["beats"]:
            if not isinstance(beat, dict):
                continue
            lines.append(f"{beat.get('seq')}. 【{beat.get('goal')}】{beat.get('action')} "
                         f"（{beat.get('lineBudget') or '?'} 字）")
            if beat.get("writeHere"):
                lines.append(f"    - 展开：{beat.get('writeHere')}")
        lines.append("")
    return "\n".join(lines)


def save(converted_dir: str | Path, run_id: int, pipeline: dict[str, Any]) -> dict[str, Any]:
    base = Path(converted_dir) / "longform" / f"run-{run_id}"
    base.mkdir(parents=True, exist_ok=True)
    json_path = base / "pipeline.json"
    tmp = json_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(pipeline, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(json_path)
    md_path = base / "pipeline.md"
    md_path.write_text(render_md(pipeline), encoding="utf-8")
    return {"json": str(json_path), "md": str(md_path),
            "bytes": json_path.stat().st_size}
