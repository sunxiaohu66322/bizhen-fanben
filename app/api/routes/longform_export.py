"""一键下载：把大纲 / 细纲 / 复写包 / 人物卡 / 报告 打成一个 ZIP。

页面只需一个按钮 → `GET /api/v1/longform/runs/{id}/export-all.zip`
"""

import json
import pathlib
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
