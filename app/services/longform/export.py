"""YTX（WriterX Hermes）拆书资产导出。

保留原有拆书格式与十二种方法分类，不新增原有必需字段：
    style-analysis.json · style-analysis.md · style-assets.json
    method-assets.json  · method-report.md  · 拆书说明.txt
另加两项本项目需要的附属文件（不参与原格式校验）：
    progress.json（详细进度）· manifest.json（ZIP 清单）
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any

from app.clients.llm_client import JsonLLMClient, LLMRequestOptions
from app.prompts import longform as prompts
from app.services.longform import schema as lf_schema
from app.utils.errors import StorageError

STYLE_FILE = "style-analysis.json"
STYLE_MD = "style-analysis.md"
STYLE_ASSETS = "style-assets.json"
METHOD_ASSETS = "method-assets.json"
METHOD_REPORT = "method-report.md"
README = "拆书说明.txt"
PROGRESS = "progress.json"
MANIFEST = "manifest.json"

_SCHEMA_VERSION = 1
_METHOD_VERSION = "V1.0"


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _call(llm: JsonLLMClient, *, system: str, user: str, max_tokens: int) -> dict[str, Any]:
    options = LLMRequestOptions(
        temperature=0.25, max_tokens=max_tokens, max_retries=1,
        json_response_format=True, timeout_seconds=600.0,
    )
    return llm.request_json_with_options(system_prompt=system, user_prompt=user, options=options)


def _report_digest(report: dict[str, Any]) -> dict[str, Any]:
    """给导出用的精简材料（避免把 L3 全文塞进每一次导出调用）。"""

    def clip(value: Any, limit: int) -> str:
        return str(value or "")[:limit]

    return {
        "genre": clip(report.get("genre"), 120),
        "premise": clip(report.get("premise"), 240),
        "mainNarrative": clip(report.get("mainNarrative"), 600),
        "structure": clip(report.get("structure"), 300),
        "protagonist": report.get("protagonist") or {},
        "characters": (report.get("characters") or [])[:8],
        "worldRules": (report.get("worldRules") or [])[:8],
        "causality": (report.get("causality") or [])[:10],
        "style": (report.get("style") or [])[:8],
        "methods": (report.get("methods") or [])[:12],
        "coverage": report.get("coverage") or {},
        "contradictions": (report.get("contradictions") or [])[:6],
        "uncertainties": (report.get("uncertainties") or [])[:6],
    }


def _style_prompt_material(style: dict[str, Any]) -> str:
    features = style.get("features") or {}
    parts = [
        f"整体语感：{features.get('overall', '')}",
        f"句法：{features.get('sentence', '')}",
        f"段落：{features.get('paragraph', '')}",
        f"对白：{features.get('dialogue', '')}",
        f"心理：{features.get('psychology', '')}",
    ]
    return "；".join(part for part in parts if part.split("：")[-1].strip())


def build_style_analysis(
    *,
    llm: JsonLLMClient,
    report: dict[str, Any],
    book: dict[str, Any],
    run: dict[str, Any],
) -> dict[str, Any]:
    digest = json.dumps(_report_digest(report), ensure_ascii=False)
    user = prompts.v1.STYLE_USER_TEMPLATE.format(
        title=book.get("title") or "",
        origin=f"本地 TXT/MD 正文，源文件 SHA-256 {run.get('source_hash')}",
        file_hash=run.get("source_hash") or "",
        word_count=int(((run.get("stats") or {}).get("word_count") or 0)) or book.get("char_count") or 0,
        report=digest,
    )
    raw = _call(llm, system=prompts.v1.STYLE_SYSTEM, user=user, max_tokens=2000)
    style = lf_schema.normalize_style(raw)
    if not style["features"].get("overall"):
        raise StorageError("模型没有返回可用的文风分析")
    analysis_id = str(uuid.uuid4())
    return {
        "schemaVersion": _SCHEMA_VERSION,
        "analysisId": analysis_id,
        "status": "raw",
        "createdAt": _now_iso(),
        "source": {
            "title": book.get("title") or "",
            "author": book.get("author") or "",
            "origin": "文本文件",
            "fileHash": run.get("source_hash") or "",
            "notes": (
                f"依据本机 llama.cpp 模型对原文件的分批分析生成；"
                f"覆盖率 {report.get('coveragePercent')}%"
                f"（{report.get('coveredChapters')}/{report.get('totalChapters')} 章）。"
                f"证据位置为本项目记录的章节与行号。"
            ),
        },
        "scope": {
            "kind": "full-book",
            "wordCount": int(((run.get("stats") or {}).get("word_count") or 0)),
            "sampleCount": len(style["samples"]),
        },
        "channel": {
            "type": "local-llama.cpp",
            "model": run.get("model") or "",
            "provider": "local",
            "calledAt": _now_iso(),
        },
        "samples": [
            {"sampleId": str(uuid.uuid4()), **item} for item in style["samples"]
        ],
        "features": style["features"],
        "conclusions": style["conclusions"],
        "evidence": style["evidence"],
        "reportFile": STYLE_MD,
        "_analysisId": analysis_id,
    }


def build_style_assets(analysis: dict[str, Any], report: dict[str, Any]) -> list[dict[str, Any]]:
    features = analysis.get("features") or {}
    analysis_id = analysis.get("analysisId") or ""
    prompt_text = (
        f"采用{features.get('perspective', '第三人称')}叙述；{features.get('sentence', '')}"
        f"{features.get('paragraph', '')}{features.get('dialogue', '')}"
        f"{features.get('psychology', '')}{features.get('rhythm', '')}"
        f"整体语感：{features.get('overall', '')}"
        "避免照搬原句，只迁移段落节奏、信息组织与语感规则。"
    )
    return [{
        "name": f"{report.get('genre') or '本书'}·{features.get('overall', '')[:12]}叙事",
        "category": report.get("genre") or "",
        "analysisId": analysis_id,
        "features": {"overall": features.get("overall", "")},
        "prompt": prompt_text[:1200],
        "forbidden": list(features.get("forbidden") or []),
        "note": "只迁移语感与结构规则，不复用原文情节、人名与专有设定。",
    }]


def build_method_assets(
    *,
    llm: JsonLLMClient,
    report: dict[str, Any],
    analysis_id: str,
    per_call: int = 3,
) -> list[dict[str, Any]]:
    dimensions = prompts.v1.METHOD_DIMENSIONS
    digest = json.dumps(_report_digest(report), ensure_ascii=False)
    assets: list[dict[str, Any]] = []
    for start in range(0, len(dimensions), per_call):
        chunk = dimensions[start:start + per_call]
        user = prompts.v1.METHOD_USER_TEMPLATE.format(
            dimensions="、".join(chunk), report=digest,
        )
        try:
            raw = _call(llm, system=prompts.v1.METHOD_SYSTEM, user=user, max_tokens=2000)
        except Exception:  # noqa: BLE001 - 单组失败不毁掉整包
            continue
        for item in lf_schema.normalize_methods(raw, allowed=dimensions):
            assets.append({
                "schemaVersion": _SCHEMA_VERSION,
                "assetId": str(uuid.uuid4()),
                "analysisId": analysis_id,
                "dimension": item["dimension"],
                "title": item["title"],
                "observation": item["observation"],
                "mechanism": item["mechanism"],
                "transferable": item["transferable"],
                "applicability": item["applicability"],
                "limitations": item["limitations"],
                "evidence": item["evidence"],
                "guidance": item["guidance"],
                "version": _METHOD_VERSION,
            })
    order = {name: index for index, name in enumerate(dimensions)}
    assets.sort(key=lambda item: order.get(item["dimension"], 99))
    return assets


def render_style_md(analysis: dict[str, Any]) -> str:
    features = analysis.get("features") or {}
    lines = [f"# 《{analysis['source']['title']}》文风与叙事拆解报告\n", "## 一、来源信息\n"]
    lines.append(f"- **书名**：{analysis['source']['title']}")
    lines.append(f"- **作者**：{analysis['source']['author'] or '原文件未注明'}")
    lines.append(f"- **文件 SHA-256**：`{analysis['source']['fileHash']}`")
    lines.append(f"- **字数口径**：非空白字符 {analysis['scope']['wordCount']}")
    lines.append(f"- **模型**：{analysis['channel']['model']}（本机 llama.cpp）")
    lines.append(f"- **覆盖**：{analysis['source']['notes']}\n")
    lines.append("## 二、整体语感\n")
    lines.append(features.get("overall") or "材料不足")
    lines.append("\n## 三、维度拆解\n")
    labels = {
        "sentence": "句法", "paragraph": "段落", "dialogue": "对白",
        "psychology": "心理描写", "environment": "环境", "narration": "叙述",
        "rhythm": "节奏", "perspective": "视角", "preference": "偏好",
    }
    for key, label in labels.items():
        lines.append(f"- **{label}**：{features.get(key) or '材料不足'}")
    if features.get("forbidden"):
        lines.append("\n**这本书不用的写法**\n")
        for item in features["forbidden"]:
            lines.append(f"- {item}")
    if analysis.get("conclusions"):
        lines.append("\n## 四、文风结论\n")
        for index, item in enumerate(analysis["conclusions"], start=1):
            lines.append(f"{index}. {item}")
    if analysis.get("samples"):
        lines.append("\n## 五、原句样本\n")
        for item in analysis["samples"]:
            lines.append(f"- `{item.get('excerpt', '')}`（{item.get('location', '')}）：{item.get('note', '')}")
    if analysis.get("evidence"):
        lines.append("\n## 六、证据索引\n")
        for item in analysis["evidence"]:
            lines.append(f"- {item.get('location', '')}：{item.get('excerpt', '')}（{item.get('note', '')}）")
    lines.append("")
    return "\n".join(lines)


def render_method_md(assets: list[dict[str, Any]], title: str) -> str:
    lines = [f"# 《{title}》创作方法拆解报告\n"]
    for index, item in enumerate(assets, start=1):
        lines.append(f"## {index}. {item['dimension']}\n")
        lines.append(f"**原文表现**：{item['observation']}\n")
        locations = "；".join(
            f"{ev.get('location', '')}" for ev in item.get("evidence") or [] if ev.get("location")
        )
        if locations:
            lines.append(f"（证据位置：{locations}）\n")
        lines.append(f"**机制**：{item['mechanism']}\n")
        lines.append(f"**可迁移步骤**：{item['transferable']}\n")
        lines.append(f"**适用**：{item['applicability']}\n")
        lines.append(f"**限制**：{item['limitations']}\n")
        lines.append(f"**操作建议**：{item['guidance']}\n")
    return "\n".join(lines)


def render_readme(analysis: dict[str, Any], run: dict[str, Any], report: dict[str, Any]) -> str:
    return (
        f"《{analysis['source']['title']}》拆书成果说明\n\n"
        "本包包含：\n"
        f"1. {STYLE_FILE} —— 全文结构化文风分析数据\n"
        f"2. {STYLE_MD} —— 中文文风分析报告\n"
        f"3. {STYLE_ASSETS} —— 可供写作模型调用的文风资产\n"
        f"4. {METHOD_ASSETS} —— 12个创作方法维度，每维度1条\n"
        f"5. {METHOD_REPORT} —— 12个维度的详细方法报告\n"
        f"6. {PROGRESS} —— 本次分析的详细进度（批次、Token、耗时）\n"
        f"7. {MANIFEST} —— 本包文件清单与哈希\n\n"
        "数据说明：\n"
        f"- 来源：原始 TXT/MD 正文（本项目导入的同一份源文件）\n"
        f"- SHA-256：{run.get('source_hash')}\n"
        f"- 覆盖：{report.get('coveredChapters')}/{report.get('totalChapters')} 章，"
        f"覆盖率 {report.get('coveragePercent')}%\n"
        f"- 模型：{run.get('model')}（本机 llama.cpp，上下文 {run.get('ctx_size')}）\n"
        f"- 提示词版本：{run.get('prompt_version')}\n"
        f"- 所有 UUID 均在本次生成时创建；{STYLE_FILE}、{STYLE_ASSETS}、{METHOD_ASSETS} 共享同一 analysisId\n\n"
        "口径说明：\n"
        "- wordCount 采用非空白字符数，未做中文分词；Token 统计来自 llama.cpp /tokenize。\n"
        "- 证据位置是「章 + 行号」，行号按导入时的源文件物理行号记录。\n"
        "- 未覆盖的章节不参与结论；报告中已写明覆盖缺口。\n"
    )


def progress_payload(run: dict[str, Any], batches: list[dict[str, Any]],
                     summaries: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "runId": run.get("id"),
        "bookId": run.get("book_id"),
        "status": run.get("status"),
        "stage": run.get("stage"),
        "model": run.get("model"),
        "modelFingerprint": run.get("model_fingerprint"),
        "promptVersion": run.get("prompt_version"),
        "ctxSize": run.get("ctx_size"),
        "maxInputTokens": run.get("max_input_tokens"),
        "maxOutputTokens": run.get("max_output_tokens"),
        "safetyMargin": run.get("safety_margin"),
        "totalBatches": run.get("total_batches"),
        "completedBatches": run.get("completed_batches"),
        "failedBatches": run.get("failed_batches"),
        "processedTokens": run.get("processed_tokens"),
        "outputTokens": run.get("output_tokens"),
        "elapsedMs": run.get("elapsed_ms"),
        "coverage": run.get("coverage"),
        "batches": [
            {
                "batchIndex": item.get("batch_index"),
                "chapterRange": [item.get("chapter_start"), item.get("chapter_end")],
                "lineRange": [item.get("start_line"), item.get("end_line")],
                "tokenCount": item.get("token_count"),
                "status": item.get("status"),
                "attempts": item.get("attempts"),
                "promptTokens": item.get("prompt_tokens"),
                "completionTokens": item.get("completion_tokens"),
                "tokensPerSec": item.get("tokens_per_sec"),
                "splitReason": item.get("split_reason"),
                "cacheKey": item.get("cache_key"),
                "error": item.get("error"),
            }
            for item in batches
        ],
        "summaries": [
            {
                "level": item.get("level"),
                "groupIndex": item.get("group_index"),
                "chapterRange": [item.get("chapter_start"), item.get("chapter_end")],
                "status": item.get("status"),
            }
            for item in summaries
        ],
    }


def write_bundle(
    *,
    out_dir: Path,
    files: dict[str, str | bytes],
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    entries = []
    for name, content in files.items():
        data = content.encode("utf-8") if isinstance(content, str) else content
        (out_dir / name).write_bytes(data)
        entries.append({
            "name": name,
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        })
    manifest = {
        "schemaVersion": _SCHEMA_VERSION,
        "generatedAt": _now_iso(),
        "files": entries,
    }
    manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    (out_dir / MANIFEST).write_bytes(manifest_bytes)
    entries.append({
        "name": MANIFEST, "bytes": len(manifest_bytes),
        "sha256": hashlib.sha256(manifest_bytes).hexdigest(),
    })
    zip_path = out_dir / "ytx-decompose.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in list(files) + [MANIFEST]:
            archive.write(out_dir / name, arcname=name)
    return {
        "dir": str(out_dir),
        "zip": str(zip_path),
        "files": entries,
        "zipBytes": zip_path.stat().st_size,
    }