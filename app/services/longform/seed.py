"""统一创作种子包（creative seed）V4.1。

在不动旧格式（ytx-decompose.zip / export-all.zip / yxh-pack.zip）的前提下，
把同一 run 已有的资产整理成一份自带验收与校验的种子包：

    seed.json                  种子描述（状态、分层入口、资产索引）
    README-创作种子.md          给 YTX / 人的使用说明
    quality-report.json        五层质量验收（复制自 quality.evaluate）
    manifest.json              包内每个文件的 bytes + SHA256
    book/analysis.json|md      全书分析
    world/world-rules.json     世界观规则 / 常见手法
    plot/causality.json        事件 / 因果 / 结构
    characters/cards.json|md   人物档案
    outline/outline.json|md    全书大纲
    chapters/beats.json        逐章细纲（原始）
    chapters/chapters.json     逐章档案（事件/槽位/伏笔）
    style/style-analysis.json|md + style-assets.json
    methods/method-assets.json + method-report.md
    pipeline/pipeline.json|md  结构化流水线任务数据（pipeline_spec v2）
    tasks/chapter-tasks.json   给 YTX 的章节任务清单（含来源引用与降级标记）

所有内容来自磁盘已有产物 / run stats，不调用模型、不编造字段。
"""

from __future__ import annotations

import hashlib
import json
import time
import zipfile
from pathlib import Path
from typing import Any

from app.services.longform import pipeline_spec

SEED_SCHEMA_VERSION = 2
SEED_KIND = "bizhen-creative-seed"
ZIP_NAME = "creative-seed-v2.zip"


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _load(path: Path) -> Any:
    try:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return None


def _text(path: Path) -> str:
    try:
        if path.is_file():
            return path.read_text(encoding="utf-8")
    except OSError:
        return ""
    return ""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build_pipeline_payload(*, run: dict[str, Any], book: dict[str, Any], base: Path,
                           report: dict[str, Any], style: dict[str, Any]) -> dict[str, Any]:
    """只用磁盘上已有产物组装 pipeline 数据：文风 / 人物 / 章节上下文都取真实内容。"""

    outline_raw = _load(base / "outline.json") or {}
    beats_raw = _load(base / "beats.json") or {}
    cards_raw = _load(base / "cards.json") or _load(base / "cards" / "cards.json") or {}
    cards = cards_raw.get("cards") if isinstance(cards_raw, dict) else cards_raw
    chapters = beats_raw.get("chapters") or []
    items = []
    previous_hook = ""
    for chapter in chapters:
        number = int(chapter.get("chapter") or 0)
        context = chapter.get("entryState") or chapter.get("conflict") or ""
        if not context and number > 1 and previous_hook:
            context = f"上一章章末钩子：{previous_hook}"
        items.append({"chapter": number, "beats": chapter, "context": context, "cardRef": []})
        hook = str(chapter.get("hook") or "").strip()
        if hook:
            previous_hook = hook
        elif chapter.get("beats"):
            last = chapter["beats"][-1]
            previous_hook = str(last.get("turn") or last.get("action") or "").strip()
    return pipeline_spec.assemble(
        book=book, run=run, report=report, style=style,
        outline=(outline_raw.get("outline") or {}), beats=items, cards=cards or [],
    )


def _cards_md(cards: list[dict[str, Any]]) -> str:
    lines = ["# 人物档案（拆书版）", ""]
    for card in cards:
        lines += [f"## {card.get('name') or '（无名）'}", ""]
        for key, label in [("role", "定位"), ("identity", "身份"), ("motive", "动机"),
                           ("arc", "弧线"), ("voice", "语言"), ("appearance", "外貌"),
                           ("personality", "性格"), ("relationships", "关系"), ("summary", "总述")]:
            val = card.get(key)
            if val:
                text = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
                lines.append(f"- **{label}**：{text}")
        sections = card.get("sections") or {}
        if isinstance(sections, dict):
            for title, body in sections.items():
                if body:
                    lines += [f"- **{title}**：{str(body)[:400]}"]
        if card.get("degraded"):
            lines.append("- **质量**：降级卡片，需复核")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _chapter_tasks(beats_raw: dict[str, Any], cards: list[dict[str, Any]],
                   quality: dict[str, Any]) -> dict[str, Any]:
    tasks = []
    degraded = set((quality.get("verified") or {}).get("beats", {}).get("degradedChapters") or [])
    for index, chapter in enumerate(beats_raw.get("chapters") or []):
        number = int(chapter.get("chapter") or 0)
        persons = [str(x) for x in (chapter.get("persons") or []) if str(x).strip()]
        card_refs = [c.get("name") for c in cards if c.get("name") in persons]
        tasks.append({
            "taskId": f"chapter-{number:03d}",
            "chapter": number,
            "title": chapter.get("title") or "",
            "goal": chapter.get("chapterGoal") or "",
            "conflict": chapter.get("conflict") or "",
            "hook": chapter.get("hook") or "",
            "pov": chapter.get("pov") or "",
            "persons": persons,
            "cardRef": card_refs,
            "wordBudget": int(chapter.get("wordBudget") or 0),
            "beatsCount": len(chapter.get("beats") or []),
            "status": "degraded" if (number in degraded or chapter.get("degraded")) else "ready",
            "sourceRef": f"chapters/beats.json#chapters[{index}]",
        })
    return {
        "schemaVersion": 1,
        "runId": beats_raw.get("runId"),
        "bookTitle": beats_raw.get("bookTitle"),
        "tasks": tasks,
        "note": "每章任务只带来源引用；YTX 按需按 ref 读取，逐章创作时注入对应章节资产，不整包加载。",
    }


def _layer_index(quality: dict[str, Any]) -> dict[str, Any]:
    return {
        "projectIdea": {
            "description": "项目构思需要的全局摘要（总量小，可整读）",
            "files": ["book/analysis.json", "outline/outline.json", "style/style-analysis.json"],
        },
        "volumePlanning": {
            "description": "分卷规划需要的结构资产（人物、因果、世界观、大纲）",
            "files": ["characters/cards.json", "plot/causality.json", "world/world-rules.json",
                      "outline/outline.json", "chapters/chapters.json"],
        },
        "chapterWriting": {
            "description": "单章创作需要的局部资产：按 tasks/chapter-tasks.json 的来源引用取单章细纲与人物卡切片",
            "files": ["tasks/chapter-tasks.json", "chapters/beats.json", "characters/cards.json"],
        },
        "onDemand": {
            "description": "按需调用的创作方法与文风资产（12 维方法、文风特征与证据、矛盾/不确定项）",
            "files": ["methods/method-assets.json", "style/style-assets.json",
                      "style/style-analysis.md", "quality-report.json"],
        },
        "status": quality.get("status"),
        "allowedAssets": quality.get("allowedAssets"),
    }


def build_seed_files(*, run: dict[str, Any], book: dict[str, Any], base: Path,
                     report: dict[str, Any], quality: dict[str, Any]) -> tuple[dict[str, str], dict[str, Any]]:
    outline_raw = _load(base / "outline.json") or {}
    beats_raw = _load(base / "beats.json") or {}
    chapters_raw = _load(base / "chapters.json") or {}
    style = _load(base / "style-analysis.json") or {}
    style_assets = _load(base / "style-assets.json")
    methods = _load(base / "method-assets.json") or []
    method_md = _text(base / "method-report.md")
    style_md = _text(base / "style-analysis.md")
    cards_raw = _load(base / "cards.json") or _load(base / "cards" / "cards.json") or {}
    cards = (cards_raw.get("cards") if isinstance(cards_raw, dict) else cards_raw) or []
    report_md = str((run.get("stats") or {}).get("report_md") or "")

    pipeline_payload = build_pipeline_payload(run=run, book=book, base=base, report=report, style=style)

    files: dict[str, str] = {}
    if report_md:
        files["book/analysis.md"] = report_md
    if report:
        files["book/analysis.json"] = json.dumps(report, ensure_ascii=False, indent=2)
    files["world/world-rules.json"] = json.dumps({
        "worldRules": report.get("worldRules") or [],
        "commonFixes": report.get("commonFixes") or [],
        "adultPolicy": report.get("adultPolicy") or "",
        "background": report.get("background") or "",
        "source": "longform_runs.stats.l3",
    }, ensure_ascii=False, indent=2)
    files["plot/causality.json"] = json.dumps({
        "causality": report.get("causality") or [],
        "structure": report.get("structure") or "",
        "mainNarrative": report.get("mainNarrative") or "",
        "premise": report.get("premise") or "",
        "contradictions": report.get("contradictions") or [],
        "uncertainties": report.get("uncertainties") or [],
        "source": "longform_runs.stats.l3",
    }, ensure_ascii=False, indent=2)
    files["characters/cards.json"] = json.dumps(cards_raw, ensure_ascii=False, indent=2)
    if cards:
        files["characters/cards.md"] = _cards_md(cards)
    files["outline/outline.json"] = json.dumps(outline_raw, ensure_ascii=False, indent=2)
    outline_md = _text(base / "outline.md")
    if outline_md:
        files["outline/outline.md"] = outline_md
    files["chapters/beats.json"] = json.dumps(beats_raw, ensure_ascii=False, indent=2)
    files["chapters/chapters.json"] = json.dumps(chapters_raw, ensure_ascii=False, indent=2)
    files["chapters/chapters.json"] = files["chapters/chapters.json"]  # 保持原样
    if style:
        files["style/style-analysis.json"] = json.dumps(style, ensure_ascii=False, indent=2)
    if style_md:
        files["style/style-analysis.md"] = style_md
    if style_assets is not None:
        files["style/style-assets.json"] = json.dumps(style_assets, ensure_ascii=False, indent=2)
    files["methods/method-assets.json"] = json.dumps(methods, ensure_ascii=False, indent=2)
    if method_md:
        files["methods/method-report.md"] = method_md
    files["pipeline/pipeline.json"] = json.dumps(pipeline_payload, ensure_ascii=False, indent=2)
    files["pipeline/pipeline.md"] = pipeline_spec.render_md(pipeline_payload)
    files["tasks/chapter-tasks.json"] = json.dumps(
        _chapter_tasks(beats_raw, cards, quality), ensure_ascii=False, indent=2)
    files["quality-report.json"] = json.dumps(quality, ensure_ascii=False, indent=2)

    # ---- manifest / seed.json ----
    entries = []
    for name, content in files.items():
        data = content.encode("utf-8")
        entries.append({"path": name, "bytes": len(data), "sha256": _sha256(data)})
    manifest = {
        "schemaVersion": SEED_SCHEMA_VERSION,
        "kind": SEED_KIND,
        "generatedAt": _now_iso(),
        "runId": run.get("id"),
        "bookId": run.get("book_id"),
        "sourceHash": run.get("source_hash"),
        "files": entries,
    }
    seed = {
        "schemaVersion": SEED_SCHEMA_VERSION,
        "kind": SEED_KIND,
        "generatedAt": manifest["generatedAt"],
        "status": quality.get("status"),
        "quality": {
            "status": quality.get("status"),
            "reasons": quality.get("reasons"),
            "coverage": quality.get("coverage"),
            "allowedAssets": quality.get("allowedAssets"),
        },
        "source": {
            "system": "笔阵拆书台（范本观察台）",
            "runId": run.get("id"),
            "bookId": run.get("book_id"),
            "title": book.get("title"),
            "author": book.get("author"),
            "model": run.get("model"),
            "promptVersion": run.get("prompt_version"),
            "sourceHash": run.get("source_hash"),
            "reportFile": "quality-report.json",
        },
        "layers": _layer_index(quality),
        "assets": entries,
        "compatibility": {
            "legacyZip": ["ytx-decompose.zip", "export-all.zip", "yxh-pack.zip"],
            "note": "旧三套导出保持原样；本包为统一创作种子格式（v2），可单独导入 YTX。",
        },
        "manifest": "manifest.json",
    }
    seed_text = json.dumps(seed, ensure_ascii=False, indent=2)
    files["seed.json"] = seed_text
    manifest_files = entries + [{"path": "seed.json", "bytes": len(seed_text.encode("utf-8")),
                                 "sha256": _sha256(seed_text.encode("utf-8"))}]
    manifest["files"] = manifest_files
    files["manifest.json"] = json.dumps(manifest, ensure_ascii=False, indent=2)
    files["README-创作种子.md"] = _readme(run, book, quality, pipeline_payload)
    return files, seed


def _readme(run: dict[str, Any], book: dict[str, Any], quality: dict[str, Any],
            pipeline: dict[str, Any]) -> str:
    contract = pipeline.get("contract") or {}
    target = contract.get("wordTarget") or 0
    return f"""# 创作种子 · 《{book.get('title') or ''}》· run #{run.get('id')}

- 状态：**{quality.get('status')}**
- 已分析：{(quality.get('coverage') or {}).get('analyzed', {}).get('done')}/{(quality.get('coverage') or {}).get('totalChapters')} 章
- 细纲章节：{len(pipeline.get('chapters') or [])} 章 · wordTarget：{target if target else '未提供'}（{contract.get('wordTargetStatus')}）
- 原因：{'; '.join(quality.get('reasons') or []) or '无'}

## 给 YTX 的使用方式

1. 先读 `seed.json`：状态、质量、分层入口、资产清单（含 SHA256）。
2. 项目构思只读 `layers.projectIdea.files`；分卷规划读 `layers.volumePlanning.files`；
   单章创作按 `tasks/chapter-tasks.json` 的 `sourceRef` 取单章细纲与人物卡；方法与文风资产按需读。
3. `PARTIAL` 状态下只用 `allowedAssets.include` 的内容，`degraded` 章节细纲须复核后再用。
4. 原作事实（plot / characters / outline）与可迁移方法（methods / style-assets）分开使用：
   人物、事件、地名可参考不可照搬，方法资产描述可迁移的写法机制。
5. 校验：`manifest.json` 列出每个文件的 bytes 与 SHA256。
"""


def write_seed_zip(*, out_dir: Path, files: dict[str, str]) -> dict[str, Any]:
    zip_path = out_dir / ZIP_NAME
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = zip_path.with_suffix(".zip.tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(files):
            archive.writestr(name, files[name])
    tmp.replace(zip_path)
    return {
        "zip": str(zip_path),
        "zipBytes": zip_path.stat().st_size,
        "fileCount": len(files),
        "sha256": _sha256(zip_path.read_bytes()),
    }
