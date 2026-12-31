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
import re
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any

from app.clients.llm_client import JsonLLMClient, LLMRequestOptions
from app.prompts.longform import current as prompts
from app.services.longform import schema as lf_schema
from app.utils.errors import StorageError
from app.utils.text import is_chapter_title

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


def _output_room(run: dict[str, Any], prompt_tokens: int, cap: int = 2600) -> int:
    """在 ctx 安全预算内给足输出额度：固定 1500 会把 JSON 截断。"""

    ctx = int(run.get("ctx_size") or 0)
    margin = float(run.get("safety_margin") or 0.15)
    if not ctx:
        return cap
    safe_total = int(ctx * (1 - margin))
    return max(600, min(cap, safe_total - int(prompt_tokens) - 120))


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


def _scope_block(report: dict[str, Any], run: dict[str, Any], style: dict[str, Any]) -> dict[str, Any]:
    """YTX 契约：只有真正覆盖全书才写 full-book，否则 chapters + 覆盖说明。"""

    percent = float(report.get("coveragePercent") or 0)
    scope: dict[str, Any] = {
        "wordCount": int(((run.get("stats") or {}).get("word_count") or 0)),
        "sampleCount": len(style["samples"]),
        "note": (
            f"覆盖率 {percent}%"
            f"（{report.get('coveredChapters')}/{report.get('totalChapters')} 章）"
        ),
    }
    if percent >= 99.9:
        scope["kind"] = "full-book"
    else:
        scope["kind"] = "chapters"
        scope["chapters"] = []
    return scope


_SCALE_FORBIDDEN_RE = re.compile(r"露骨|尺度|情色|性爱|床戏|克制|含蓄|直白|身体描写|生理描写")
_WS_RE = re.compile(r"\s+")


def _norm_text(text: Any) -> str:
    return _WS_RE.sub("", str(text or ""))


def _source_for_style(book: dict[str, Any], run: dict[str, Any]) -> str:
    for key in ("source_path", "converted_path"):
        raw = str(book.get(key) or (run.get("source_path") if key == "source_path" else "") or "")
        if raw and Path(raw).is_file():
            try:
                return Path(raw).read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
    return ""


def _locate_excerpt(lines: list[str], excerpt: str) -> str:
    """真实位置：按原文行找，返回「第X章，第N行」；找不到返回空串。"""

    key = _norm_text(excerpt)
    if not key:
        return ""
    chapter = 0
    for number, line in enumerate(lines, 1):
        if is_chapter_title(line):
            chapter += 1
        if key in _norm_text(line):
            return f"第{max(1, chapter)}章，第{number}行"
    return ""


def _build_style_evidence(
    style: dict[str, Any],
    evidence_pool: list[dict[str, Any]] | None,
    source_text: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """证据只从「已验证的原文短句」里来，去重、可回溯；宁可少，不许编。"""

    lines = source_text.splitlines() if source_text else []
    source_flat = _norm_text(source_text)
    seen: set[str] = set()
    evidence: list[dict[str, Any]] = []
    samples: list[dict[str, Any]] = []

    def accept(excerpt: str, why: str, feature: str = "文风", confidence: str = "high",
                location: str = "", as_sample: bool = True) -> None:
        excerpt = str(excerpt or "").strip()[:200]
        key = _norm_text(excerpt)
        if not key or key in seen:
            return
        loc = _locate_excerpt(lines, excerpt) if lines else ""
        if source_flat and not loc:
            # 原文里找不到 = 模型编的，直接丢
            return
        if not loc:
            loc = str(location or "").strip()
            confidence = "medium" if loc and not loc.startswith("第1章，第1行") else "low"
        seen.add(key)
        item = {"excerpt": excerpt, "location": loc or "原文（位置未标注）",
                "confidence": confidence, "why": str(why or "").strip()[:200]}
        if as_sample:
            samples.append({"excerpt": excerpt, "location": item["location"], "note": item["why"]})
        evidence.append({"feature": feature or "文风", **item})

    # 1) 先取批处理阶段逐字核对过的证据（带真实位置）
    for item in evidence_pool or []:
        if not isinstance(item, dict) or not item.get("verified"):
            continue
        accept(str(item.get("excerpt") or ""), str(item.get("supports") or item.get("why") or "批内已核对原文"),
               feature=str(item.get("feature") or item.get("aspect") or "文风"), location=str(item.get("location") or ""))

    # 2) 再用文风模型给的 evidence/samples，但要逐条回原文核对（有原文时）
    for item in (style.get("evidence") or []) + (style.get("samples") or []):
        if not isinstance(item, dict):
            continue
        accept(str(item.get("excerpt") or ""), str(item.get("why") or item.get("note") or ""),
               feature=str(item.get("feature") or "文风"),
               confidence=str(item.get("confidence") or "high"),
               location=str(item.get("location") or ""))

    return evidence[:12], samples[:8]


def build_style_analysis(
    *,
    llm: JsonLLMClient,
    report: dict[str, Any],
    book: dict[str, Any],
    run: dict[str, Any],
    evidence_pool: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    digest = json.dumps(_report_digest(report), ensure_ascii=False)
    user = prompts.STYLE_USER_TEMPLATE.format(
        title=book.get("title") or "",
        origin=f"本地 TXT/MD 正文，源文件 SHA-256 {run.get('source_hash')}",
        file_hash=run.get("source_hash") or "",
        word_count=int(((run.get("stats") or {}).get("word_count") or 0)) or book.get("char_count") or 0,
        report=digest,
    )
    prompt_tokens = len(user) // 2 + 400  # 粗估，仅用于给额度，不参与判定
    style: dict[str, Any] = {}
    errors: list[str] = []
    for compact in (False, True):
        body = user if not compact else (
            user[: int(len(user) * 0.55)]
            + "\n（材料已精简：conclusions 6 条、evidence 5 条、samples 4 条即可，必须输出闭合 JSON）"
        )
        try:
            raw = _call(llm, system=prompts.STYLE_SYSTEM, user=body,
                        max_tokens=_output_room(run, prompt_tokens, cap=2600))
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc)[:200])
            continue
        style = lf_schema.normalize_style(raw)
        if style["features"].get("overall"):
            break
    if not style.get("features", {}).get("overall"):
        # 兜底：用全书报告里的语言判断拼出结构，不编造原文
        style = _style_from_report(report, evidence_pool)
    analysis_id = str(uuid.uuid4())
    source_text = _source_for_style(book, run)
    evidence_rows, sample_rows = _build_style_evidence(style, evidence_pool, source_text)
    features = style["features"]
    features["forbidden"] = [
        item for item in (features.get("forbidden") or [])
        if not _SCALE_FORBIDDEN_RE.search(str(item))
    ]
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
                f"证据位置按原文逐条核对（第X章，第N行，行号为源文件物理行）。"
            ),
        },
        "scope": _scope_block(report, run, style),
        "channel": {
            "type": "local-api",
            "model": run.get("model") or "",
            "provider": "local",
            "calledAt": _now_iso(),
        },
        "samples": [
            {
                "sampleId": str(uuid.uuid4()),
                "excerpt": item["excerpt"],
                "location": item["location"],
                "note": item.get("note", ""),
            }
            for item in sample_rows
        ],
        "features": features,
        "conclusions": style["conclusions"],
        "evidence": evidence_rows,
        "reportFile": STYLE_MD,
        "_analysisId": analysis_id,
    }


def _style_from_report(report: dict[str, Any],
                       evidence_pool: list[dict[str, Any]] | None) -> dict[str, Any]:
    """模型输出不可用时的确定性兜底：只用报告里已有的判断与原句证据。"""

    style = report.get("style") or []
    findings = [str(item.get("finding") or "") for item in style if item.get("finding")]
    aspects = {str(item.get("aspect") or ""): str(item.get("finding") or "") for item in style}

    def pick(*keys: str) -> str:
        for key in keys:
            for aspect, value in aspects.items():
                if key in aspect and value:
                    return value
        return ""

    features = {
        "overall": (report.get("premise") or "")[:240],
        "sentence": pick("句"),
        "paragraph": pick("段"),
        "dialogue": pick("对白", "对话"),
        "psychology": pick("心理"),
        "environment": pick("环境", "景物"),
        "narration": pick("叙述", "视角"),
        "rhythm": pick("节奏"),
        "perspective": pick("视角"),
        "preference": pick("语言", "风格"),
        "forbidden": [],
    }
    evidence = [
        {"excerpt": str(item.get("excerpt") or "")[:60],
         "location": str(item.get("location") or ""),
         "note": "批次内已核对的原文证据"}
        for item in (evidence_pool or [])[:12]
        if item.get("excerpt")
    ]
    return {
        "features": features,
        "conclusions": findings[:12],
        "evidence": evidence,
        "samples": evidence[:6],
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
    run: dict[str, Any],
    per_call: int = 4,
) -> list[dict[str, Any]]:
    dimensions = prompts.METHOD_DIMENSIONS
    digest = json.dumps(_report_digest(report), ensure_ascii=False)
    assets: list[dict[str, Any]] = []
    missing: list[str] = []
    for start in range(0, len(dimensions), per_call):
        chunk = dimensions[start:start + per_call]
        user = prompts.METHOD_USER_TEMPLATE.format(
            dimensions="、".join(chunk), report=digest,
        )
        try:
            raw = _call(llm, system=prompts.METHOD_SYSTEM, user=user,
                        max_tokens=_output_room(run, len(user) // 2 + 400, cap=2600))
        except Exception:  # noqa: BLE001 - 单组失败不毁掉整包
            missing.extend(chunk)
            continue
        got = {item["dimension"] for item in lf_schema.normalize_methods(raw, allowed=dimensions)}
        missing.extend([name for name in chunk if name not in got])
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
    # 质量标记：缺证据 / 机制 / 适用条件 ⇒ provisional；连观察或迁移步骤都没有 ⇒ unavailable
    def _mark(item: dict[str, Any]) -> dict[str, Any]:
        if str(item.get("status") or "") in ("provisional", "unavailable"):
            return item
        has_core = str(item.get("observation") or "").strip() or str(item.get("transferable") or "").strip()
        if not has_core:
            item["status"] = "unavailable"
        elif (str(item.get("mechanism") or "").strip()
              and str(item.get("applicability") or "").strip()
              and item.get("evidence")):
            item["status"] = "verified"
        else:
            item["status"] = "provisional"
        return item

    # 模型漏掉或失败的维度：每个报告方法条目只用一次兜底；没有可用的就标 unavailable，
    # 不重复填充、也不冒充已复核的有效方法。
    if missing:
        pool = [item for item in (report.get("methods") or []) if item.get("name")]
        used = 0
        for dimension in missing:
            source = pool[used] if used < len(pool) else {}
            if source:
                used += 1
            has_source = bool(source)
            assets.append(_mark({
                "schemaVersion": _SCHEMA_VERSION,
                "assetId": str(uuid.uuid4()),
                "analysisId": analysis_id,
                "dimension": dimension,
                "title": str(source.get("name") or "")[:60],
                "observation": str(source.get("how") or "")[:300],
                "mechanism": "",
                "transferable": str(source.get("transfer") or "")[:300],
                "applicability": "",
                "limitations": (
                    "本条由全书报告的方法条目兜底生成，未经过方法层模型复核。"
                    if has_source
                    else "该维度在本 run 中没有生成结果，也没有报告方法条目可兜底。"
                ),
                "evidence": [],
                "guidance": "",
                "status": "provisional" if has_source else "unavailable",
                "version": _METHOD_VERSION,
            }))
    # 同一维度多条时只留优先级最高的一条（verified > provisional > unavailable）
    rank = {"verified": 0, "provisional": 1, "unavailable": 2}
    best: dict[str, dict[str, Any]] = {}
    for item in assets:
        _mark(item)
        key = str(item.get("dimension") or "")
        old = best.get(key)
        if old is None or rank.get(str(item.get("status")), 9) < rank.get(str(old.get("status")), 9):
            best[key] = item
    assets = list(best.values())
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