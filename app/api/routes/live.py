"""真实进度端点 /live（原 8000 栈的独立 progress_service.py 已并入本应用）。

历史背景：旧栈在 8010 上单起过一个 254 行的 progress_service.py 直连 Postgres 算进度，
前端 dashboard/longform.html 的 LIVE_URL 指向它。旧栈卸载后该服务消失，
这里把同样的 SQL 与聚合逻辑搬进 v2，路径保持 /live 与 /progress/live，
调用方（longform.html）无需改协议。

只读：不改任何表，不影响正在跑的任务。
进度是从 scenes 状态列反推的 —— 因为 annotate_book() 没接进度回调，
index_jobs.done_items 永远是 0。
"""

from __future__ import annotations

import time

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.api.dependencies import get_repository
from app.db.postgres import PostgresRepository

router = APIRouter(tags=["live"])

SQL_BOOKS = """
select b.id, b.title, b.status, b.pipeline_note, b.current_version,
       b.total_chapters, b.total_scenes, b.selected_scenes,
       b.discarded_scenes, b.evaluation_failed_scenes,
       (select j.id from index_jobs j where j.book_id=b.id
          and j.status in ('running','leased','queued','retrying')
          order by j.id desc limit 1) as job_id,
       (select j.stage from index_jobs j where j.book_id=b.id
          and j.status in ('running','leased','queued','retrying')
          order by j.id desc limit 1) as job_stage,
       (select j.status from index_jobs j where j.book_id=b.id
          and j.status in ('running','leased','queued','retrying')
          order by j.id desc limit 1) as job_status,
       (select round(extract(epoch from (now()-j.started_at))::numeric,0)
          from index_jobs j where j.book_id=b.id
          and j.status in ('running','leased','queued','retrying')
          order by j.id desc limit 1) as elapsed_seconds,
       (select count(*) from scenes s where s.book_id=b.id) as scenes_total,
       (select count(*) from scenes s where s.book_id=b.id
          and s.reference_status='selected') as scenes_selected,
       (select count(*) from scenes s where s.book_id=b.id
          and s.annotate_status='annotated') as ann_done,
       (select count(*) from scenes s where s.book_id=b.id
          and s.annotate_status='failed_permanent') as ann_failed,
       (select count(*) from scenes s where s.book_id=b.id
          and s.annotate_status='running') as ann_running,
       (select count(*) from scenes s where s.book_id=b.id
          and s.annotate_status='pending') as ann_pending,
       (select count(*) from scenes s where s.book_id=b.id
          and s.index_status='indexed') as idx_done,
       (select count(*) from scenes s where s.book_id=b.id
          and s.reference_status='selected' and s.index_status='pending') as idx_pending,
       (select count(*) from run_logs l where l.book_id=b.id
          and l.stage='annotate' and l.message like '模型返回成功%') as ann_llm_calls,
       (select round(avg(dt)::numeric,1) from (
          select extract(epoch from (created_at - lag(created_at) over (order by id))) as dt
          from run_logs where book_id=b.id and stage='annotate'
            and message like '模型返回成功%' order by id desc limit 30) z
        where dt is not null) as ann_avg_seconds
from books b order by b.id
"""

SQL_LONGFORM = """
select lr.id, lr.book_id, b.title, lr.status, lr.stage,
       lr.total_batches, lr.completed_batches, lr.failed_batches,
       lr.processed_tokens, lr.output_tokens, lr.coverage,
       round(extract(epoch from (now()-lr.updated_at))::numeric,0) as idle_seconds,
       round(extract(epoch from (now()-lr.created_at))::numeric,0) as elapsed_seconds
from longform_runs lr join books b on b.id=lr.book_id
where lr.status in ('running','queued','paused','recovered','failed')
order by lr.id desc limit 5
"""

SQL_DISTILL = """
select d.id, d.book_id, b.title, d.status, d.stage,
       d.progress_current, d.progress_total,
       round(extract(epoch from (now()-d.updated_at))::numeric,0) as idle_seconds
from book_distillations d join books b on b.id=d.book_id
where d.status in ('running','pending','failed','ready')
order by d.id desc limit 8
"""

STALE_WORDS = ("未就绪", "挂起", "等待", "排队")


def _num(v):
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _pct(done, total):
    if not total:
        return None
    return round(min(100.0, done * 100.0 / total), 1)


def collect(repository: PostgresRepository) -> dict:
    with repository.engine.connect() as connection:
        rows = [dict(r._mapping) for r in connection.execute(text(SQL_BOOKS))]
        lf = [dict(r._mapping) for r in connection.execute(text(SQL_LONGFORM))]
        ds = [dict(r._mapping) for r in connection.execute(text(SQL_DISTILL))]

    books = []
    for r in rows:
        sel = int(r["scenes_selected"] or 0)
        ann_done = int(r["ann_done"] or 0)
        ann_failed = int(r["ann_failed"] or 0)
        ann_running = int(r["ann_running"] or 0)
        ann_pending = int(r["ann_pending"] or 0)
        idx_done = int(r["idx_done"] or 0)
        ann_processed = ann_done + ann_failed

        stage = r.get("job_stage") or ""
        cur_done = cur_total = None
        if stage == "annotate":
            cur_done, cur_total = ann_processed, sel
        elif stage in ("embed", "store", "sync"):
            cur_done, cur_total = idx_done, sel
        elif stage:
            cur_done, cur_total = None, None

        avg = _num(r.get("ann_avg_seconds"))
        eta = None
        if stage == "annotate" and avg and ann_pending:
            eta = int(round(avg * ann_pending))

        # pipeline_note 可能是几天前写下的陈旧文案，但任务其实一直在跑。
        note = r.get("pipeline_note")
        note_raw = note
        note_stale = False
        if note and stage and any(w in str(note) for w in STALE_WORDS):
            note_stale = True
            note = "%s 进行中（%s/%s）" % (
                stage, 0 if cur_done is None else cur_done,
                0 if cur_total is None else cur_total)

        books.append({
            "id": r["id"],
            "title": r["title"],
            "status": r["status"],
            "note": note,
            "note_raw": note_raw,
            "note_stale": note_stale,
            "current_version": r.get("current_version"),
            "chapters": r.get("total_chapters"),
            "job_id": r.get("job_id"),
            "stage": stage or None,
            "job_status": r.get("job_status"),
            "elapsed_seconds": _num(r.get("elapsed_seconds")),
            "percent": _pct(cur_done, cur_total) if cur_total else None,
            "eta_seconds": eta,
            "stages": {
                "split": {"done": r.get("total_chapters") or 0,
                          "total": r.get("total_chapters") or 0},
                "select": {"done": sel, "total": int(r.get("scenes_total") or 0)},
                "annotate": {
                    "done": ann_processed, "total": sel,
                    "annotated": ann_done, "failed": ann_failed,
                    "running": ann_running, "pending": ann_pending,
                    "percent": _pct(ann_processed, sel),
                },
                "embed": {
                    "done": idx_done, "total": sel,
                    "percent": _pct(idx_done, sel),
                },
            },
            "llm_calls": int(r.get("ann_llm_calls") or 0),
            "avg_seconds": avg,
        })

    longform = []
    for r in lf:
        done = int(r["completed_batches"] or 0)
        total = int(r["total_batches"] or 0)
        longform.append({
            "run_id": r["id"], "book_id": r["book_id"], "title": r["title"],
            "status": r["status"], "stage": r["stage"],
            "done": done, "total": total,
            "failed": int(r["failed_batches"] or 0),
            "percent": _pct(done, total),
            "processed_tokens": r.get("processed_tokens"),
            "output_tokens": r.get("output_tokens"),
            "coverage": _num(r.get("coverage")),
            "idle_seconds": _num(r.get("idle_seconds")),
            "elapsed_seconds": _num(r.get("elapsed_seconds")),
        })

    distill = []
    for r in ds:
        cur_d, cur_t = int(r["progress_current"] or 0), int(r["progress_total"] or 0)
        distill.append({
            "id": r["id"], "book_id": r["book_id"], "title": r["title"],
            "status": r["status"], "stage": r["stage"],
            "done": cur_d, "total": cur_t,
            "percent": _pct(cur_d, cur_t),
            "idle_seconds": _num(r.get("idle_seconds")),
        })

    return {
        "books": books,
        "longform": longform,
        "distill": distill,
        "server_time": time.time(),
    }


@router.get("/live", include_in_schema=False)
def live(repository: PostgresRepository = Depends(get_repository)) -> JSONResponse:
    return JSONResponse(collect(repository), headers={"Cache-Control": "no-store"})


@router.get("/progress/live", include_in_schema=False)
def progress_live(repository: PostgresRepository = Depends(get_repository)) -> JSONResponse:
    return JSONResponse(collect(repository), headers={"Cache-Control": "no-store"})
