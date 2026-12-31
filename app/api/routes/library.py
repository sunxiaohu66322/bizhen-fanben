"""资料管理（8010 精简版）：书籍清单、保留/待删标记、整本删除（DB + 文件）。

没有 Qdrant、没有蒸馏/技法卡/亲密戏这些旧派生表。
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from sqlalchemy import text

from app.api.dependencies import get_app_settings, get_repository
from app.config import Settings
from app.db.postgres import PostgresRepository
from app.services.adaptive import tags as tags_mod

router = APIRouter(tags=["library"])

_MARKS = {"keep", "trash", "none"}


def _ensure_marks(engine: Any) -> None:
    with engine.begin() as connection:
        connection.execute(text(
            "CREATE TABLE IF NOT EXISTS book_marks ("
            "book_id BIGINT PRIMARY KEY REFERENCES books(id) ON DELETE CASCADE, "
            "mark TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', "
            "updated_at TIMESTAMPTZ NOT NULL DEFAULT now())"
        ))


def _file_info(path: str | None) -> dict[str, Any]:
    if not path:
        return {"path": None, "exists": False, "bytes": 0}
    try:
        p = Path(path)
        exists = p.is_file()
        return {"path": str(p), "exists": exists, "bytes": p.stat().st_size if exists else 0}
    except OSError:
        return {"path": str(path), "exists": False, "bytes": 0}


def _dir_bytes(path: Path) -> int:
    if not path.is_dir():
        return 0
    total = 0
    try:
        for child in path.rglob("*"):
            try:
                if child.is_file():
                    total += child.stat().st_size
            except OSError:
                pass
    except OSError:
        pass
    return total


def _under(path: Path, roots: list[Path]) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        return False
    for root in roots:
        try:
            resolved.relative_to(root.resolve())
            return True
        except Exception:  # noqa: BLE001
            continue
    return False


def _run_dir(settings: Settings, run_id: int) -> Path:
    return Path(str(settings.data_converted_dir)) / "longform" / f"run-{run_id}"


@router.get("/library/books")
def library_books(
    settings: Settings = Depends(get_app_settings),
    repository: PostgresRepository = Depends(get_repository),
) -> dict[str, Any]:
    _ensure_marks(repository.engine)
    with repository.engine.connect() as connection:
        rows = [dict(r._mapping) for r in connection.execute(text(
            "select b.id, b.title, b.author, b.status, b.current_version, b.total_chapters, "
            "b.source_path, b.converted_path, b.created_at, b.updated_at, "
            "coalesce(m.mark, '') as mark, coalesce(m.note, '') as note "
            "from books b left join book_marks m on m.book_id = b.id order by b.id"
        )).all()]
        try:
            book_ids = [int(r["id"]) for r in rows]
            for bid in book_ids:
                tags_mod.reconcile_book_tags(repository, bid)
            tag_map = tags_mod.tags_by_book(repository, book_ids)
        except Exception:  # noqa: BLE001
            tag_map = {}
        books: list[dict[str, Any]] = []
        for row in rows:
            book_id = int(row["id"])
            run = connection.execute(text(
                "select id, status, stage, completed_batches, total_batches, coverage "
                "from longform_runs where book_id = :b order by id desc limit 1"
            ), {"b": book_id}).mappings().first()
            run = dict(run) if run else None
            pipe = connection.execute(text(
                "select id, status, stage, run_id from longform_pipelines "
                "where book_id = :b order by id desc limit 1"
            ), {"b": book_id}).mappings().first()
            pipe = dict(pipe) if pipe else None
            counts = {}
            for tbl in ("chapters", "scenes", "longform_runs", "longform_pipelines", "run_logs"):
                try:
                    counts[tbl] = int(connection.execute(
                        text(f"select count(*) from {tbl} where book_id = :b"), {"b": book_id}
                    ).scalar() or 0)
                except Exception:  # noqa: BLE001
                    counts[tbl] = 0
            files = {
                "source": _file_info(row.get("source_path")),
                "converted": _file_info(row.get("converted_path")),
            }
            run_ids = [int(r[0]) for r in connection.execute(
                text("select id from longform_runs where book_id = :b"), {"b": book_id}
            ).all()]
            run_bytes = sum(_dir_bytes(_run_dir(settings, rid)) for rid in run_ids)
            artifacts: dict[str, Any] = {}
            latest_rid = run["id"] if run else None
            if latest_rid:
                rd = _run_dir(settings, latest_rid)
                beat_dir = rd / "beats"
                artifacts = {
                    "outline": (rd / "outline.md").is_file(),
                    "beats": len(list(beat_dir.glob("*.md"))) if beat_dir.is_dir() else 0,
                    "cards": (rd / "cards" / "cards.json").is_file(),
                    "pack": (rd / "rewrite-pack.json").is_file(),
                    "style": (rd / "style-analysis.json").is_file(),
                    "yxh_pack": (rd / "yxh-pack.zip").is_file(),
                }
            if not artifacts.get("yxh_pack"):
                # 兜底：一键全分析把 yxh-pack.zip 放在 adaptive/book-<id>/initial-<id>/ 下，
                # 不在 longform/run-<id>/ 下；按最近导出目录再查一次。
                try:
                    for exp_path in connection.execute(text(
                        "select path from ar_exports where book_id = :b order by created_at desc limit 5"
                    ), {"b": book_id}).scalars().all():
                        if exp_path and (Path(str(exp_path)).with_suffix("") / "yxh-pack.zip").is_file():
                            artifacts["yxh_pack"] = True
                            break
                except Exception:  # noqa: BLE001
                    pass
            row["run"] = run
            row["pipeline"] = pipe
            row["counts"] = counts
            row["files"] = files
            row["bytes"] = sum(int(f.get("bytes") or 0) for f in files.values()) + run_bytes
            row["artifacts"] = artifacts
            row["tags"] = tag_map.get(book_id, [])
            for k in ("created_at", "updated_at"):
                row[k] = str(row[k]) if row.get(k) else None
            books.append(row)
    summary = {
        "total": len(books),
        "keep": sum(1 for b in books if b["mark"] == "keep"),
        "trash": sum(1 for b in books if b["mark"] == "trash"),
        "bytes": sum(int(b["bytes"] or 0) for b in books),
    }
    return {"count": len(books), "summary": summary, "books": books}


@router.post("/library/books/{book_id}/mark")
def mark_book(
    book_id: int,
    payload: dict[str, Any] = Body(...),
    repository: PostgresRepository = Depends(get_repository),
) -> dict[str, Any]:
    _ensure_marks(repository.engine)
    mark = str(payload.get("mark") or "none").strip()
    if mark not in _MARKS:
        raise HTTPException(422, "mark 只能是 keep / trash / none")
    note = str(payload.get("note") or "")[:500]
    with repository.engine.begin() as connection:
        exists = connection.execute(text("select 1 from books where id = :b"), {"b": book_id}).first()
        if not exists:
            raise HTTPException(404, "书不存在")
        if mark == "none":
            connection.execute(text("delete from book_marks where book_id = :b"), {"b": book_id})
        else:
            connection.execute(text(
                "insert into book_marks (book_id, mark, note, updated_at) values (:b, :m, :n, now()) "
                "on conflict (book_id) do update set mark = excluded.mark, note = excluded.note, updated_at = now()"
            ), {"b": book_id, "m": mark, "n": note})
    return {"ok": True, "book_id": book_id, "mark": mark}


def _delete_one(repository: PostgresRepository, settings: Settings, book_id: int,
                *, purge_files: bool = True, only_trash: bool = False) -> dict[str, Any]:
    _ensure_marks(repository.engine)
    with repository.engine.connect() as connection:
        row = connection.execute(text(
            "select id, title, source_path, converted_path from books where id = :b"), {"b": book_id}
        ).first()
        if row is None:
            raise HTTPException(404, f"没有 id={book_id} 的书")
        if only_trash:
            mk = connection.execute(text("select mark from book_marks where book_id = :b"), {"b": book_id}).scalar()
            if mk != "trash":
                raise HTTPException(409, "这本书没有标记为待删")
        book = dict(row._mapping)
        run_ids = [int(r[0]) for r in connection.execute(
            text("select id from longform_runs where book_id = :b"), {"b": book_id}
        ).all()]
    removed_rows: dict[str, Any] = {}
    with repository.engine.begin() as connection:
        params = {"b": book_id}
        if run_ids:
            both = text("delete from longform_batches where run_id = any(:ids)")
            removed_rows["longform_batches"] = connection.execute(both, {"ids": run_ids}).rowcount or 0
            removed_rows["longform_summaries"] = connection.execute(
                text("delete from longform_summaries where run_id = any(:ids)"), {"ids": run_ids}
            ).rowcount or 0
        for tbl in ("longform_runs", "longform_pipelines", "scenes", "chapters", "index_jobs", "run_logs", "book_marks", "book_tags"):
            try:
                removed_rows[tbl] = connection.execute(
                    text(f"delete from {tbl} where book_id = :b"), params
                ).rowcount or 0
            except Exception as exc:  # noqa: BLE001
                removed_rows[tbl] = f"skip: {type(exc).__name__}"
        removed_rows["books"] = connection.execute(
            text("delete from books where id = :b"), params
        ).rowcount or 0

    files_removed: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    if purge_files:
        roots = [Path(str(settings.data_books_dir)), Path(str(settings.data_converted_dir))]
        for key in ("source_path", "converted_path"):
            raw = book.get(key)
            if not raw:
                continue
            path = Path(str(raw))
            if not _under(path, roots):
                skipped.append({"path": str(path), "why": "不在数据目录内，未删除"})
                continue
            try:
                if path.is_file():
                    size = path.stat().st_size
                    path.unlink()
                    files_removed.append({"path": str(path), "bytes": size, "ok": True})
            except OSError as exc:
                files_removed.append({"path": str(path), "ok": False, "error": str(exc)[:160]})
        for rid in run_ids:
            rd = _run_dir(settings, rid)
            if rd.is_dir() and _under(rd, roots):
                size = _dir_bytes(rd)
                shutil.rmtree(rd, ignore_errors=True)
                files_removed.append({"path": str(rd), "bytes": size, "ok": not rd.exists()})
    return {"ok": True, "book_id": book_id, "title": book.get("title"),
            "rows": removed_rows, "files": files_removed, "skipped_files": skipped}


@router.delete("/library/books/{book_id}")
def delete_book(
    book_id: int,
    purge_files: bool = Query(True, description="是否同时删掉源文件、转换稿与 run 目录"),
    settings: Settings = Depends(get_app_settings),
    repository: PostgresRepository = Depends(get_repository),
) -> dict[str, Any]:
    return _delete_one(repository, settings, book_id, purge_files=purge_files)


@router.post("/library/cleanup")
def cleanup_trash(
    settings: Settings = Depends(get_app_settings),
    repository: PostgresRepository = Depends(get_repository),
) -> dict[str, Any]:
    """一次删掉所有标记为「待删」的书。"""
    _ensure_marks(repository.engine)
    with repository.engine.connect() as connection:
        ids = [int(r[0]) for r in connection.execute(text(
            "select b.id from books b join book_marks m on m.book_id = b.id where m.mark = 'trash' order by b.id"
        )).all()]
    deleted, errors = [], []
    for bid in ids:
        try:
            deleted.append(_delete_one(repository, settings, bid, purge_files=True, only_trash=True)["book_id"])
        except Exception as exc:  # noqa: BLE001
            errors.append({"book_id": bid, "error": str(exc)[:200]})
    return {"ok": not errors, "deleted": deleted, "errors": errors}
