"""全局任务控制：运行 / 继续、暂停、停止（作用于当前活跃的一键流程 + 长篇分析）。

- 暂停：把 running 的 longform_runs 标成 paused；流程线程会在 _wait_if_paused 处停住，不再调模型。
- 继续：若已有流程线程在等（pipeline running + run paused），只把 run 改回 running 即可原地续跑；
        否则调用 longform 的 resume 重新起线程。
- 停止：把 running 的 pipeline 标 failed（用户手动停止），把 running/paused 的 run 标 cancelled；
        已完成的批次和文件保留，可重新点「一键整条链」续跑。
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import text

from app.api.dependencies import get_app_settings, get_repository
from app.config import Settings
from app.db.postgres import PostgresRepository

router = APIRouter(tags=["control"])


def _state(engine: Any) -> dict[str, Any]:
    with engine.connect() as connection:
        running = connection.execute(text(
            "select lr.id as run_id, lr.book_id, b.title, lr.status, lr.stage, "
            "lr.total_batches, lr.completed_batches, lr.failed_batches, lr.coverage "
            "from longform_runs lr join books b on b.id = lr.book_id "
            "where lr.status = 'running' order by lr.id desc limit 1"
        )).mappings().first()
        pipe = connection.execute(text(
            "select p.id, p.book_id, b.title, p.status, p.stage, p.run_id "
            "from longform_pipelines p join books b on b.id = p.book_id "
            "where p.status = 'running' order by p.id desc limit 1"
        )).mappings().first()
        paused = connection.execute(text(
            "select lr.id as run_id, lr.book_id, b.title, lr.status, lr.stage, "
            "lr.total_batches, lr.completed_batches, lr.failed_batches, lr.coverage "
            "from longform_runs lr join books b on b.id = lr.book_id "
            "where lr.status = 'paused' order by lr.id desc limit 1"
        )).mappings().first()
    run = running
    if run is None and pipe is not None and pipe.get("run_id") and paused is not None \
            and int(paused["run_id"]) == int(pipe["run_id"]):
        run = paused
    if run is None and pipe is None:
        run = paused
    with engine.connect() as connection:
        adaptive_running = connection.execute(text(
            "select task_id, book_id, task_type, status, progress, "
            "created_at, updated_at from ar_tasks "
            "where status in ('pending','running','paused') "
            "order by updated_at desc limit 200"
        )).mappings().all()
        adaptive_paused = connection.execute(text(
            "select task_id, book_id, task_type, status, progress, "
            "created_at, updated_at from ar_tasks "
            "where status = 'paused' order by updated_at desc limit 200"
        )).mappings().all()
    adaptive_active = [dict(r) for r in adaptive_running]
    return {
        "run": dict(run) if run else None,
        "pipeline": dict(pipe) if pipe else None,
        "adaptive_tasks": adaptive_active,
        "adaptive_paused_tasks": [dict(r) for r in adaptive_paused],
        "adaptive_running_count": sum(1 for t in adaptive_active if str(t.get("status")) == "running"),
        "adaptive_pending_count": sum(1 for t in adaptive_active if str(t.get("status")) == "pending"),
        "adaptive_paused_count": sum(1 for t in adaptive_active if str(t.get("status")) == "paused"),
        "active": bool(run or pipe or adaptive_active),
    }


@router.get("/control/state")
def control_state(repository: PostgresRepository = Depends(get_repository)) -> dict[str, Any]:
    return _state(repository.engine)


@router.post("/control/pause")
def control_pause(repository: PostgresRepository = Depends(get_repository),
                  settings: Settings = Depends(get_app_settings)) -> dict[str, Any]:
    with repository.engine.begin() as connection:
        paused = list(connection.execute(text(
            "update longform_runs set status = 'paused', stage = 'paused', updated_at = now() "
            "where status = 'running' returning id"
        )).scalars().all())
    from app.api.routes.adaptive import get_runner

    runner = get_runner(settings)
    paused_adaptive: list[str] = []
    # 逐书暂停自适应任务
    with repository.engine.begin() as connection:
        rows = connection.execute(text(
            "select book_id from ar_tasks where status in ('pending','running') "
            "group by book_id"
        )).scalars().all()
    for book_id in rows:
        try:
            out = runner.pause_book(int(book_id))
            paused_adaptive.extend(str(t) for t in (out.get("paused_tasks") or []))
        except Exception:  # noqa: BLE001
            pass
    return {"ok": True, "action": "pause", "paused_runs": paused,
            "paused_adaptive_tasks": paused_adaptive,
            "paused_count_total": len(paused) + len(paused_adaptive),
            "note": "已请求暂停：longform 与自适应任务都停住，已完成的批次保留。"}


@router.post("/control/resume")
def control_resume(
    repository: PostgresRepository = Depends(get_repository),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    with repository.engine.connect() as connection:
        run_id = connection.execute(text(
            "select id from longform_runs where status = 'paused' order by id desc limit 1"
        )).scalar()
        pipe = connection.execute(text(
            "select id from longform_pipelines where status = 'running' and run_id = :r order by id desc limit 1"
        ), {"r": run_id}).scalar() if run_id else None
    if not run_id:
        # 也查自适应任务（ar_tasks）：有 paused 的恢复它，没有就如实说明两边都没有
        from sqlalchemy import text as _text

        with repository.engine.connect() as connection:
            paused_tasks = connection.execute(
                _text("select task_id, book_id, task_type from ar_tasks "
                      "where status = 'paused' order by updated_at desc limit 200")
            ).mappings().all()
        if paused_tasks:
            from app.api.routes.adaptive import get_runner

            runner = get_runner(settings)
            resumed = []
            for row in paused_tasks:
                outcome = runner.resume_task(str(row["task_id"]))
                if outcome:
                    resumed.append(str(row["task_id"]))
            return {"ok": True, "action": "resume", "mode": "adaptive_tasks",
                    "resumed_tasks": resumed, "count": len(resumed),
                    "note": f"已恢复 {len(resumed)} 个暂停的自适应任务（ar_tasks）。"}
        # 没有暂停的任务 → 接着「停下的活」（2026-12-19 加）：
        # ① 全库调度被停过 → 从剩下的书接着补；② 有书缺步 → 按缺步重新排队；③ 都没有才报「没有可继续的」
        from app.api.routes import oneclick as oneclick_routes

        out = oneclick_routes.resume_library_analyze_all(settings)
        if out is not None:
            return {"ok": True, "action": "resume", "mode": "library_restarted",
                    "note": "没有暂停的任务；已接着跑之前停下的全库调度（缺哪步补哪步）。", **out}
        missing_books = oneclick_routes.missing_books_summary()
        if missing_books:
            out = oneclick_routes.start_library_analyze_all(settings)
            return {"ok": True, "action": "resume", "mode": "fill_missing",
                    "missing_books": missing_books,
                    "note": f"没有暂停的任务；已按缺失步骤重新排队（{len(missing_books)} 本书）。", **out}
        raise HTTPException(409, "没有可继续的任务：没有暂停的任务、全库调度也没有被停过，所有书都在跑或已补齐。")
    if pipe:
        with repository.engine.begin() as connection:
            connection.execute(text(
                "update longform_runs set status = 'running', "
                "stage = case when stage = 'paused' then 'map' else stage end, updated_at = now() "
                "where id = :id"
            ), {"id": run_id})
        return {"ok": True, "action": "resume", "run_id": int(run_id), "mode": "wake_waiting_pipeline"}
    from app.api.routes.longform import resume_run

    res = resume_run(int(run_id), repository=repository, settings=settings)
    return {"ok": True, "action": "resume", "mode": "resume_run", **res}


@router.post("/control/stop")
def control_stop(repository: PostgresRepository = Depends(get_repository),
                 settings: Settings = Depends(get_app_settings)) -> dict[str, Any]:
    with repository.engine.begin() as connection:
        pipelines = list(connection.execute(text(
            "update longform_pipelines set status = 'failed', error = '用户手动停止', finished_at = now() "
            "where status = 'running' returning id"
        )).scalars().all())
        runs = list(connection.execute(text(
            "update longform_runs set status = 'cancelled', stage = 'cancelled', finished_at = now(), "
            "updated_at = now() where status in ('running', 'paused') returning id"
        )).scalars().all())
    from app.api.routes.adaptive import get_runner

    runner = get_runner(settings)
    cancelled_adaptive: list[str] = []
    with repository.engine.begin() as connection:
        rows = connection.execute(text(
            "select book_id from ar_tasks where status in ('pending','running','paused') "
            "group by book_id"
        )).scalars().all()
    for book_id in rows:
        try:
            out = runner.stop_book(int(book_id))
            cancelled_adaptive.extend(str(t) for t in (out.get("cancelled_tasks") or []))
        except Exception:  # noqa: BLE001
            pass
    from app.api.routes import oneclick as oneclick_routes

    library_was_running = False
    try:
        library_was_running = oneclick_routes.mark_library_stopped("用户点「停止」")
    except Exception:  # noqa: BLE001
        library_was_running = False
    note = (
        f"已请求停止：管线 {len(pipelines)} 条、运行 {len(runs)} 个、自适应任务 {len(cancelled_adaptive)} 个已取消"
        + ("，全库调度已停" if library_was_running else "")
        + "；正在执行的模型调用返回后立即结束，已完成的批次和文件保留，点「继续」可接着补缺。"
    )
    return {"ok": True, "action": "stop", "stopped_pipelines": pipelines,
            "stopped_runs": runs, "cancelled_adaptive_tasks": cancelled_adaptive,
            "library_stopped": library_was_running,
            "stopping_in_flight": True, "note": note}


@router.get("/control/model-status")
def model_status(
    repository: PostgresRepository = Depends(get_repository),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    """8010 页头状态：两个模型（前段小模型 / 后段大模型）各自状态 + 当前这一步用的是谁。"""

    from app.services import model_swap
    from app.services.longform import model_log as ml

    big_healthy = model_swap.big_healthy(settings, timeout=2.5)
    big_ctx = 0
    big_model_live = ""
    if big_healthy:
        try:
            props = httpx.get(f"{model_swap._big_root(settings)}/props", timeout=3.0).json() or {}
            big_ctx = int((props.get("default_generation_settings") or {}).get("n_ctx") or 0)
            big_model_live = str(props.get("model_alias") or props.get("model") or "")
        except Exception:  # noqa: BLE001
            pass

    small_root = model_swap._small_root(settings)
    small_want = str(getattr(settings, "llm_small_model", "") or "")
    small_base = str(getattr(settings, "llm_small_base_url", "") or "")
    _small_sp = urlparse(small_base)
    small = {
        "label": "本地小模型",
        "model": small_want,
        "base_url": small_base,
        "reachable": False, "downloaded": False, "loaded": False,
        "ctx": int(getattr(settings, "llm_small_ctx", 131072) or 131072),
        "port": int(_small_sp.port or 11434),
    }
    try:
        _probe = model_swap.probe_small(settings, timeout=3.0)
        small["reachable"] = bool(_probe.get("reachable"))
        small["downloaded"] = bool(_probe.get("installed"))
        small["loaded"] = bool(_probe.get("loaded"))
        if _probe.get("backend") == "ollama":
            small["label"] = "本地小模型（Ollama）"
        elif _probe.get("backend") == "openai":
            small["label"] = "本地小模型（PolyStrata）"
    except Exception:  # noqa: BLE001
        pass

    big_backend = str(getattr(settings, "llm_big_backend", "strata") or "strata")
    big_url = str(getattr(settings, "llm_base_url", "") or "")
    big_port = urlparse(big_url).port or (8775 if big_backend == "moex" else 8080)
    big_label = str(getattr(settings, "llm_big_label", "") or "")
    if not big_label:
        big_label = "Qwen3.6-35B（moex）" if big_backend == "moex" else "Qwen3.6-35B-A3B（Strata）"
    big = {
        "label": big_label,
        "backend": big_backend,
        "model": str(getattr(settings, "llm_model", "") or ""),
        "base_url": big_url,
        "healthy": big_healthy,
        "ctx": big_ctx or int(getattr(settings, "llm_big_ctx", 16384) or 16384),
        "port": big_port,
    }

    entries: list[dict[str, Any]] = []
    try:
        entries = ml.tail(settings.data_converted_dir, limit=80)
    except Exception:  # noqa: BLE001
        entries = []
    from datetime import datetime, timezone

    now_utc = datetime.now(timezone.utc)
    last_call = None
    last_model = ""
    last_phase = ""
    last_ts = ""
    for entry in reversed(entries):
        phase = str(entry.get("phase") or "")
        if phase not in {"start", "done", "error"}:
            continue
        last_call = entry
        last_model = str(entry.get("model") or "")
        last_phase = phase
        last_ts = str(entry.get("ts") or "")
        break
    cur_model = ""
    for entry in reversed(entries):
        phase = str(entry.get("phase") or "")
        if phase in {"start", "switch"} and entry.get("model"):
            cur_model = str(entry.get("model") or "")
            break
    in_flight = False
    if last_call is not None and last_phase == "start":
        age = 1e9
        try:
            stamp = datetime.fromisoformat(last_ts.replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            age = (now_utc - stamp).total_seconds()
        except Exception:  # noqa: BLE001
            age = 1e9
        # 进程被杀会留下孤立的 start（如重启）；超过 15 分钟视为陈旧
        in_flight = age < 900
    busy = False

    def _is_small_model(name: str) -> bool:
        low = name.lower()
        return bool(name) and (
            name == small_want or name.startswith("writerx-") or "qwen3-8b-abl" in low or "qwen3.5-9b" in low or "gemma4-26b" in low
        )

    control = _state(repository.engine)
    run = control.get("run")
    pipe = control.get("pipeline")
    running = bool(
        (run and str(run.get("status")) == "running")
        or (pipe and str(pipe.get("status")) == "running")
    )
    paused = bool(run and str(run.get("status")) == "paused")
    busy = bool(in_flight and running and not paused)

    small_enabled = bool(getattr(settings, "llm_stage_small_enabled", False))
    min_batches = int(getattr(settings, "llm_stage_small_min_batches", 12) or 0)
    big_is_moex = big_backend == "moex"
    start_note = (
        "正在启动主模型（moex，加载约 1–6 分钟）"
        if big_is_moex else "正在启动后段大模型（Strata 冷启动约 7 分钟）"
    )

    role = None
    label = ""
    state = "idle"
    if busy:
        state = "busy"
        if small_enabled and _is_small_model(cur_model):
            role, label = "small", "前段小模型 · L1 逐批分析"
        elif small_enabled:
            role, label = "big", "后段大模型 · 汇总/大纲/细纲/导出"
        else:
            role, label = "big", f"主模型 · 全阶段（{big_label}）"
    elif paused:
        state, label = "paused", "已暂停"
    elif running and not big_healthy:
        if small_enabled and small["loaded"]:
            state, role, label = "switching_big", None, "正在切回后段大模型（卸载小模型 → 启动 Strata，冷启动约 7 分钟）"
        else:
            state, role, label = "starting_big", None, start_note
    elif running:
        state = "running"
        role, label = "big", ("后段大模型" if small_enabled else f"主模型 · 全阶段（{big_label}）")

    return {
        "mode": {
            "small_enabled": small_enabled,
            "min_batches": min_batches,
            "two_stage": small_enabled,
            "swap_enabled": bool(getattr(settings, "llm_swap_enabled", True)),
            "route_text": (
                f"L1 逐批（≥{min_batches} 批才切）用前段小模型 → L2 起全部用后段大模型"
                if small_enabled else f"单模型：{big_label} 全阶段"
            ),
        },
        "big": big,
        "small": small,
        "state": state,
        "has_work": bool(control.get("active")),
        "active": {"role": role, "label": label, "model": cur_model, "last_phase": last_phase},
        "last": {"model": last_model, "phase": last_phase, "ts": last_ts},
        "run": run,
        "pipeline": pipe,
    }
