"""一键下载：把大纲 / 细纲 / 复写包 / 人物卡 / 报告 打成一个 ZIP。

页面只需一个按钮 → `GET /api/v1/longform/runs/{id}/export-all.zip`
"""

import json
import pathlib
import time
import zipfile
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse

from app.api.dependencies import get_app_settings, get_repository
from app.config import Settings
from app.db.longform_repo import LongformRepo
from app.db.postgres import PostgresRepository

router = APIRouter(tags=["longform-export-all"])

#: ZIP 内会出现的文件（顺序即打包顺序，也用于页面提示"哪些已生成"）
BUNDLE_FILES = (
    ("outline.md", "01-全书大纲.md"),
    ("outline.json", "01-全书大纲.json"),
    ("beats.json", "02-逐章细纲.json"),
    ("rewrite-pack.md", "03-复写包-给生成API.md"),
    ("rewrite-pack.json", "03-复写包-给生成API.json"),
    ("cards", "04-人物卡"),
    ("cards.json", "04-人物卡.json"),
    ("chapters.json", "05-逐章档案.json"),
    ("slots.json", "06-刀口槽位.json"),
    ("pipeline.md", "07-复写流水线.md"),
)


def _run_dir(settings: Settings, run_id: int) -> pathlib.Path:
    return pathlib.Path(settings.data_converted_dir) / "longform" / f"run-{run_id}"


def _ensure_derived(base: pathlib.Path, repository: PostgresRepository,
                    settings: Settings, run_id: int) -> None:
    """补齐槽位与流水线说明。失败不影响导出（缺项会如实标在 status 里）。"""

    import logging

    logger = logging.getLogger(__name__)

    if not (base / "slots.json").is_file():
        try:
            from app.api.routes.longform_cards import _build_slots
            from app.api.routes.longform import build_longform_client
            from app.db.longform_repo import LongformRepo as _Repo
            from app.services.longform import outline_service as osvc
            from app.services.longform import pipeline as lf_pipeline

            client = build_longform_client(settings)
            try:
                pipeline = lf_pipeline.LongformPipeline(
                    engine=repository.engine, settings=settings, llm_client=client,
                    repo=_Repo(repository.engine),
                )
                data = _build_slots(osvc.OutlineService(repo=pipeline.repo, pipeline=pipeline), run_id)
                (base / "slots.json").write_text(
                    __import__("json").dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            finally:
                client.close()
        except Exception:  # noqa: BLE001
            logger.warning("export_slots_failed", extra={"run_id": run_id}, exc_info=True)

    if not (base / "pipeline.md").is_file() and (base / "outline.json").is_file():
        try:
            from app.services.longform import pipeline_spec
            import json as _json

            outline = _json.loads((base / "outline.json").read_text(encoding="utf-8"))
            beats = {}
            if (base / "beats.json").is_file():
                beats = _json.loads((base / "beats.json").read_text(encoding="utf-8"))
            payload = {
                "book": {"title": outline.get("bookTitle") or ""},
                "run": {"id": run_id, "model": outline.get("model"),
                        "promptVersion": outline.get("promptVersion")},
                "style": {"summary": "", "forbidden": []},
                "cast": [],
                "outline": outline.get("outline") or {},
                "chapters": [{"chapter": c.get("chapter"), "title": c.get("title"),
                              "beats": c.get("beats") or [], "context": "", "cardRef": []}
                             for c in (beats.get("chapters") or [])],
                "contract": {"chapterFloor": 1800, "wordTarget": 0, "pacingUnit": "",
                             "mustDo": []},
            }
            (base / "pipeline.md").write_text(pipeline_spec.render_md(payload), encoding="utf-8")
        except Exception:  # noqa: BLE001
            logger.warning("export_pipeline_failed", extra={"run_id": run_id}, exc_info=True)


@router.get("/longform/runs/{run_id}/export-all.zip")
def export_all(
    run_id: int,
    repository: PostgresRepository = Depends(get_repository),
    settings: Settings = Depends(get_app_settings),
) -> FileResponse:
    run = LongformRepo(repository.engine).get_run(run_id)
    if run is None:
        raise HTTPException(404, "run not found")

    base = _run_dir(settings, run_id)
    if not base.is_dir():
        raise HTTPException(409, "这个 run 还没有任何产物")

    # 导出前补齐「只在点击时才生成」的两项：刀口槽位、流水线说明
    _ensure_derived(base, repository, settings, run_id)

    book = repository.get_book(int(run["book_id"])) or {}
    title = str(book.get("title") or f"run-{run_id}")
    safe_title = "".join(ch for ch in title if ch not in '\\/:*?"<>|')[:40] or f"run-{run_id}"

    target = base / "export-all.zip"
    included: list[str] = []
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for src, arc in BUNDLE_FILES:
            path = base / src
            if path.is_file():
                archive.write(path, f"{safe_title}/{arc}")
                included.append(arc)
            elif path.is_dir():
                for child in sorted(path.glob("*")):
                    if child.suffix.lower() in {".md", ".json"}:
                        archive.write(child, f"{safe_title}/{arc}/{child.name}")
                        included.append(f"{arc}/{child.name}")

        report = (run.get("stats") or {}).get("report_md")
        if report:
            archive.writestr(f"{safe_title}/00-长篇分析报告.md", report)
            included.append("00-长篇分析报告.md")

        # 索引不完整时如实写在包里的说明
        coverage = float(run.get("coverage") or 0)
        if coverage < 0.999:
            archive.writestr(
                f"{safe_title}/README-覆盖说明.txt",
                f"本书覆盖率 {coverage:.1%}（{run.get('completed_batches')}/{int(0) or run.get('total_batches')} 批）。\n"
                "未覆盖的章节没有进入大纲与细纲，请自行判断是否重跑。\n",
            )
            included.append("README-覆盖说明.txt")

        archive.writestr(
            f"{safe_title}/manifest.json",
            json.dumps({"runId": run_id, "title": title,
                        "files": included,
                        "generatedAt": run.get("updated_at") and str(run["updated_at"])},
                       ensure_ascii=False, indent=2),
        )

    if not included:
        target.unlink(missing_ok=True)
        raise HTTPException(409, "还没有可导出的文件：先跑到分析完成")

    return FileResponse(
        target, media_type="application/zip",
        filename=f"{safe_title}-{run_id}.zip",
    )


@router.get("/longform/runs/{run_id}/export-all")
def export_all_status(
    run_id: int,
    repository: PostgresRepository = Depends(get_repository),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    """页面用：哪些文件已就绪、能不能一键下载。"""

    run = LongformRepo(repository.engine).get_run(run_id)
    if run is None:
        raise HTTPException(404, "run not found")
    base = _run_dir(settings, run_id)
    ready = {}
    for src, arc in BUNDLE_FILES:
        path = base / src
        if path.is_file():
            ready[arc] = {"ok": True, "bytes": path.stat().st_size}
        elif path.is_dir():
            count = len(list(path.glob("*.md")))
            ready[arc] = {"ok": count > 0, "count": count}
        else:
            ready[arc] = {"ok": False}
    ready["00-长篇分析报告.md"] = {"ok": bool((run.get("stats") or {}).get("report_md"))}
    return {"runId": run_id, "bookTitle": (repository.get_book(int(run["book_id"])) or {}).get("title"),
            "status": run.get("status"), "files": ready,
            "download": "/api/v1/longform/runs/%d/export-all.zip" % run_id}


# ═════════════════════════════════════════════════════════════════════＝
# YXH（WriterX Hermes）接书包：把拆书产物整理成书目录可直接合并的文件树
# ═════════════════════════════════════════════════════════════════════＝


def _yxh_style_card(analysis: dict[str, Any], styles: list[dict[str, Any]], coverage: float) -> str:
    features = analysis.get("features") or {}
    labels = [("整体语感", "overall"), ("句子", "sentence"), ("段落", "paragraph"), ("对白", "dialogue"),
              ("心理描写", "psychology"), ("环境描写", "environment"), ("叙述方式", "narration"),
              ("节奏", "rhythm"), ("视角", "perspective"), ("语言偏好", "preference")]
    lines = ["# 文风卡（拆书版 · 由长篇分析实测生成）", "",
             "> 写作正文时自动注入。与作者手写版冲突时，以作者最新要求为准。", ""]
    for label, key in labels:
        val = str(features.get(key) or "").strip()
        if val:
            lines.append(f"- **{label}**：{val}")
    forbidden = features.get("forbidden") or []
    if forbidden:
        lines += ["", "## 不写 / 避开", ""] + [f"- {x}" for x in forbidden]
    conclusions = analysis.get("conclusions") or []
    if conclusions:
        lines += ["", "## 文风结论（逐条执行）", ""] + [f"{i}. {c}" for i, c in enumerate(conclusions, 1)]
    samples = analysis.get("samples") or []
    if samples:
        lines += ["", "## 原文样本（对齐笔调用，短引）", ""]
        for s in samples[:8]:
            lines.append(f"- {s.get('excerpt', '')}（{s.get('location', '')}）")
    prompt = ""
    for st in styles:
        if isinstance(st, dict) and st.get("prompt"):
            prompt = str(st["prompt"]).strip()
            break
    if prompt:
        lines += ["", "## 给写作模型的文风指令", "", prompt]
    lines += ["", "## 覆盖边界", "", f"- 分析覆盖率：{coverage:.1%}"]
    return "\n".join(lines) + "\n"


def _yxh_beats_md(beats_data: dict[str, Any], run_id: int) -> dict[str, str]:
    files: dict[str, str] = {}
    previous_hook = ""
    for ch in beats_data.get("chapters") or []:
        number = int(ch.get("chapter") or 0)
        if number <= 0:
            continue
        title = str(ch.get("title") or f"第{number}章").strip()
        out = [f"# 第{number}章 {title}", "",
               f"> 来源：novel-rag run #{run_id} · 长篇分析生成的细纲（待作者核对）", ""]
        out += ["## 章目标", "", str(ch.get("chapterGoal") or "待补").strip(), ""]
        prev = str(ch.get("entryState") or ch.get("conflict") or "").strip()
        if not prev or prev == "无":
            if number <= 1:
                prev = "（第 1 章，无前情）"
            elif previous_hook:
                prev = f"上一章章末钩子：{previous_hook}"
            else:
                prev = "待补（见上一章细纲/正文）"
        out += ["## 承接", "", prev, ""]
        if ch.get("pov") or ch.get("time") or ch.get("place") or ch.get("persons"):
            out += ["## 视角 / 时空 / 人物", "",
                    f"- 视角：{ch.get('pov') or '—'}",
                    f"- 时间：{ch.get('time') or '—'}",
                    f"- 地点：{ch.get('place') or '—'}",
                    f"- 人物：{'、'.join(str(x) for x in (ch.get('persons') or [])) or '—'}", ""]
        out += ["## 场景表", ""]
        raw_beats = ch.get("beats") or []
        best: dict[int, dict[str, Any]] = {}
        for item in raw_beats:
            try:
                seq = int(item.get("seq") or 0)
            except (TypeError, ValueError):
                continue
            if seq <= 0:
                continue
            old = best.get(seq)
            if old is None or len(str(item.get("action") or "")) > len(str(old.get("action") or "")):
                best[seq] = item
        beats = [best[key] for key in sorted(best)]
        if beats:
            out += ["| # | 目标 | 人物/地点 | 事件 | 阻碍 | 转折 | 情绪 | 字数 |",
                    "|--:|:--|:--|:--|:--|:--|:--|--:|"]
            for b in beats:
                who_raw = b.get("who") or []
                who = "、".join(str(x) for x in who_raw) if isinstance(who_raw, list) else str(who_raw)
                where = str(b.get("where") or "")
                out.append("| {seq} | {goal} | {wl} | {action} | {obs} | {turn} | {emo} | {budget} |".format(
                    seq=b.get("seq") or "",
                    goal=str(b.get("goal") or "—").replace("|", "／"),
                    wl="／".join(x for x in [who, where] if x) or "—",
                    action=str(b.get("action") or "—").replace("|", "／"),
                    obs=str(b.get("obstacle") or "—").replace("|", "／"),
                    turn=str(b.get("turn") or "—").replace("|", "／"),
                    emo=str(b.get("emotion") or "—").replace("|", "／"),
                    budget=b.get("lineBudget") or "—"))
            out.append("")
            for b in beats:
                note = str(b.get("writeHere") or b.get("entryState") or "").strip()
                if note:
                    anchor = f"（锚点：{b.get('quoteAnchor')}）" if b.get("quoteAnchor") else ""
                    out.append(f"- 节拍 {b.get('seq')}：{note}{anchor}")
            out.append("")
        for label, key in [("伏笔与落点", "infoRevealed"), ("必须保留", "mustNotChange")]:
            if ch.get(key):
                out += [f"## {label}", ""] + [f"- {x}" for x in ch[key]] + [""]
        if ch.get("hook"):
            out += ["## 章末钩子", "", str(ch["hook"]).strip(), ""]
        out += ["## 备注", ""]
        if ch.get("wordBudget"):
            out.append(f"- 建议字数：{ch['wordBudget']}")
        if ch.get("styleHint"):
            out.append(f"- 文风提示：{ch['styleHint']}")
        if ch.get("degraded"):
            out.append("- 本章细纲为兜底版本，信息不全，需要作者核对或重新生成。")
        files[f"大纲/细纲_第{number:03d}章.md"] = "\n".join(out).rstrip() + "\n"
        if ch.get("hook"):
            previous_hook = str(ch["hook"]).strip()
        elif beats:
            previous_hook = str(beats[-1].get("turn") or beats[-1].get("action") or "").strip()
    return files


def _yxh_cards_md(cards_data: dict[str, Any]) -> str:
    lines = ["# 人物卡（拆书版 · 由长篇分析生成）", "",
             "> 与现有 人物库.md 合并使用；作者设定优先。", ""]
    for card in cards_data.get("cards") or []:
        lines += [f"## {card.get('name', '（无名）')}", ""]
        for key, label in [("role", "定位"), ("identity", "身份"), ("motive", "动机"), ("arc", "弧线"),
                           ("voice", "语言"), ("appearance", "外貌"), ("personality", "性格"),
                           ("relationships", "关系"), ("summary", "总述")]:
            val = card.get(key)
            if val:
                text = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
                lines.append(f"- **{label}**：{text}")
        quotes = card.get("quotes") or []
        if quotes:
            lines += ["", "原文短引："] + [f"- {q}" for q in quotes[:6]]
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _yxh_readme(run_id: int, title: str, coverage: float) -> str:
    return f"""# YXH 接书包 · run #{run_id} · {title}

覆盖率：{coverage:.1%}

## 怎么用（解压后把下列目录合并进 WriterX 书目录）

| 包内路径 | 放到书目录 | 说明 |
|---|---|---|
| 设定/文风.md | 设定/文风.md | 写作时自动注入的文风卡（已有手写版先备份再合并） |
| 设定/人物卡-拆书版.md | 设定/ | 人物卡参考，合进人物库 |
| 大纲/大纲.md | 大纲/大纲.md | 全书大纲 |
| 大纲/细纲_第NNN章.md | 大纲/ | 逐章细纲（章目标/承接/场景表/伏笔/钩子） |
| 拆书资料/ | 拆书资料/ | 文风/方法资产与报告（给助手按需参考） |
| 复写包/ | 复写包/ | 外部生成 API 用的复写包 |

在 YXH 里说「写第 1 章」：已有细纲就选「直接写正文」；没有细纲选「先写细纲」。
"""


@router.get("/longform/runs/{run_id}/yxh-pack.zip")
def yxh_pack(
    run_id: int,
    repository: PostgresRepository = Depends(get_repository),
    settings: Settings = Depends(get_app_settings),
) -> FileResponse:
    run = LongformRepo(repository.engine).get_run(run_id)
    if run is None:
        raise HTTPException(404, "run not found")
    if run.get("status") != "completed":
        raise HTTPException(409, "长篇分析还没完成，先跑到 completed")
    base = _run_dir(settings, run_id)
    need = ["style-analysis.json", "outline.md", "beats.json"]
    missing = [name for name in need if not (base / name).is_file()]
    if missing:
        raise HTTPException(409, "缺少：" + "、".join(missing) + "；先在 /longform 点「导出 YTX」并等大纲/细纲生成")
    book = repository.get_book(int(run["book_id"])) or {}
    title = str(book.get("title") or f"run-{run_id}")
    safe = "".join(ch for ch in title if ch not in '\\\\/:*?"<>|')[:40] or f"run-{run_id}"
    coverage = float(run.get("coverage") or 0)
    try:
        analysis = json.loads((base / "style-analysis.json").read_text("utf-8"))
        assert isinstance(analysis, dict)
    except (OSError, ValueError):
        raise HTTPException(409, "style-analysis.json 不可读，请重新导出 YTX 拆书资产")
    styles: list[dict[str, Any]] = []
    if (base / "style-assets.json").is_file():
        try:
            loaded = json.loads((base / "style-assets.json").read_text("utf-8"))
            styles = loaded if isinstance(loaded, list) else []
        except ValueError:
            styles = []
    cards_data: dict[str, Any] = {}
    for card_path in (base / "cards" / "cards.json", base / "cards.json"):
        if card_path.is_file():
            try:
                cards_data = json.loads(card_path.read_text("utf-8")) or {}
            except ValueError:
                cards_data = {}
            if cards_data.get("cards"):
                break
    beats_data: dict[str, Any] = {}
    try:
        beats_data = json.loads((base / "beats.json").read_text("utf-8")) or {}
    except ValueError:
        beats_data = {}

    target = base / "yxh-pack.zip"
    included: list[str] = []
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        def put(arc: str, text: str) -> None:
            archive.writestr(f"{safe}/{arc}", text)
            included.append(arc)

        put("README-接书说明.md", _yxh_readme(run_id, title, coverage))
        put("设定/文风.md", _yxh_style_card(analysis, styles, coverage))
        if cards_data.get("cards"):
            put("设定/人物卡-拆书版.md", _yxh_cards_md(cards_data))
        card_dir = base / "cards"
        if card_dir.is_dir():
            for card_file in sorted(card_dir.glob("*.md")):
                put(f"设定/人物卡-拆书版/{card_file.name}", card_file.read_text("utf-8"))
        put("大纲/大纲.md", (base / "outline.md").read_text("utf-8"))
        for arc, body in _yxh_beats_md(beats_data, run_id).items():
            put(arc, body)
        for src, arc in [
            ("style-analysis.md", "拆书资料/文风分析报告.md"),
            ("style-analysis.json", "拆书资料/文风分析.json"),
            ("style-assets.json", "拆书资料/文风资产.json"),
            ("method-assets.json", "拆书资料/方法资产.json"),
            ("method-report.md", "拆书资料/方法报告.md"),
            ("rewrite-pack.json", "复写包/复写包.json"),
            ("rewrite-pack.md", "复写包/复写包.md"),
        ]:
            path = base / src
            if path.is_file():
                put(arc, path.read_text("utf-8"))
        report_md = (run.get("stats") or {}).get("report_md")
        if report_md:
            put("拆书资料/全书分析报告.md", str(report_md))
        put("manifest.json", json.dumps(
            {"runId": run_id, "title": title, "coverage": coverage,
             "files": sorted(included), "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
            ensure_ascii=False, indent=2))
    return FileResponse(target, media_type="application/zip", filename=f"{safe}-YXH接书包.zip")
