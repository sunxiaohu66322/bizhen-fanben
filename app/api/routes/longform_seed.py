"""创作种子（统一种子包）接口 —— V4.1。

- GET /longform/runs/{id}/quality        五层质量验收（只读，不调模型）
- GET /longform/runs/{id}/seed           种子描述（状态 / 分层入口 / 资产清单）
- GET /longform/runs/{id}/seed.zip       统一种子包（creative-seed-v2.zip）
- GET /longform/runs/{id}/seed/manifest  包内文件 SHA256 清单
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from sqlalchemy import text

from app.api.dependencies import get_app_settings, get_repository
from app.config import Settings
from app.db.longform_repo import LongformRepo
from app.db.postgres import PostgresRepository
from app.services.longform import quality as lf_quality
from app.services.longform import seed as lf_seed

router = APIRouter(tags=["longform-seed"])


def _base(settings: Settings, run_id: int) -> Path:
    return Path(settings.data_converted_dir) / "longform" / f"run-{run_id}"


def _indexed_chapters(repository: PostgresRepository, book_id: int) -> int:
    with repository.engine.connect() as connection:
        value = connection.execute(
            text("select count(*) from chapters where book_id = :id "
                 "and length(coalesce(raw_text, '')) > 0"),
            {"id": book_id},
        ).scalar()
    return int(value or 0)


def _evaluate(repository: PostgresRepository, settings: Settings, run_id: int) -> dict[str, Any]:
    repo = LongformRepo(repository.engine)
    run = repo.get_run(run_id)
    if run is None:
        raise HTTPException(404, "run not found")
    book_id = int(run["book_id"])
    report = (run.get("stats") or {}).get("l3") or {}
    batches = repo.list_batches(run_id)
    return lf_quality.evaluate(
        run=run, report=report, base=_base(settings, run_id),
        indexed_chapters=_indexed_chapters(repository, book_id), batches=batches,
    )


@router.get("/longform/runs/{run_id}/quality")
def quality_report(
    run_id: int,
    repository: PostgresRepository = Depends(get_repository),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    return _evaluate(repository, settings, run_id)


@router.get("/longform/runs/{run_id}/seed")
def seed_meta(
    run_id: int,
    repository: PostgresRepository = Depends(get_repository),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    repo = LongformRepo(repository.engine)
    run = repo.get_run(run_id)
    if run is None:
        raise HTTPException(404, "run not found")
    book = repository.get_book(int(run["book_id"])) or {}
    report = (run.get("stats") or {}).get("l3") or {}
    base = _base(settings, run_id)
    quality = lf_quality.evaluate(
        run=run, report=report, base=base,
        indexed_chapters=_indexed_chapters(repository, int(run["book_id"])),
        batches=repo.list_batches(run_id),
    )
    _files, seed = lf_seed.build_seed_files(run=run, book=book, base=base, report=report, quality=quality)
    return {
        "runId": run_id,
        "bookId": run.get("book_id"),
        "title": book.get("title"),
        "status": quality["status"],
        "quality": quality,
        "seed": seed,
        "download": f"/api/v1/longform/runs/{run_id}/seed.zip",
        "legacy": {
            "ytx": f"/api/v1/longform/runs/{run_id}/export.zip",
            "exportAll": f"/api/v1/longform/runs/{run_id}/export-all.zip",
        },
    }


@router.get("/longform/runs/{run_id}/seed.zip")
def seed_zip(
    run_id: int,
    repository: PostgresRepository = Depends(get_repository),
    settings: Settings = Depends(get_app_settings),
) -> FileResponse:
    repo = LongformRepo(repository.engine)
    run = repo.get_run(run_id)
    if run is None:
        raise HTTPException(404, "run not found")
    book = repository.get_book(int(run["book_id"])) or {}
    report = (run.get("stats") or {}).get("l3") or {}
    base = _base(settings, run_id)
    if not base.is_dir():
        raise HTTPException(409, "这个 run 还没有任何产物")
    quality = lf_quality.evaluate(
        run=run, report=report, base=base,
        indexed_chapters=_indexed_chapters(repository, int(run["book_id"])),
        batches=repo.list_batches(run_id),
    )
    files, seed = lf_seed.build_seed_files(run=run, book=book, base=base, report=report, quality=quality)
    meta = lf_seed.write_seed_zip(out_dir=base, files=files)
    title = str(book.get("title") or f"run-{run_id}")
    safe = "".join(ch for ch in title if ch not in '\\/:*?"<>|')[:40] or f"run-{run_id}"
    return FileResponse(
        meta["zip"], media_type="application/zip",
        filename=f"{safe}-creative-seed-v2-{run_id}.zip",
        headers={
            "X-Seed-Status": str(seed.get("status")),
            "X-Seed-Sha256": str(meta.get("sha256")),
        },
    )


@router.get("/longform/runs/{run_id}/seed/manifest")
def seed_manifest(
    run_id: int,
    repository: PostgresRepository = Depends(get_repository),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    repo = LongformRepo(repository.engine)
    run = repo.get_run(run_id)
    if run is None:
        raise HTTPException(404, "run not found")
    book = repository.get_book(int(run["book_id"])) or {}
    report = (run.get("stats") or {}).get("l3") or {}
    base = _base(settings, run_id)
    quality = lf_quality.evaluate(
        run=run, report=report, base=base,
        indexed_chapters=_indexed_chapters(repository, int(run["book_id"])),
        batches=repo.list_batches(run_id),
    )
    files, seed = lf_seed.build_seed_files(run=run, book=book, base=base, report=report, quality=quality)
    manifest = json.loads(files["manifest.json"])
    return {"runId": run_id, "status": seed.get("status"), "manifest": manifest}
