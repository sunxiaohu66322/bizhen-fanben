"""novelctl —— 范本观察台 · 自适应拆书与定向修正 CLI。

用法示例（容器内）：
    docker compose exec app python -m app.cli.novelctl --help
    docker compose exec app python -m app.cli.novelctl books
    docker compose exec app python -m app.cli.novelctl status --book 9
    docker compose exec app python -m app.cli.novelctl outline --book 9 --start 51 --end 100
    docker compose exec app python -m app.cli.novelctl review --book 9 --instruction "第125章这里理解错了" --json
    docker compose exec app python -m app.cli.novelctl review-apply --review <review_id>
    docker compose exec app python -m app.cli.novelctl export --book 9 --mode initial

退出码：0 成功；1 运行错误；2 参数/校验错误；3 未找到；4 冲突/状态不允许。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_NOT_FOUND = 3
EXIT_CONFLICT = 4


class CliError(Exception):
    def __init__(self, message: str, code: int = EXIT_ERROR) -> None:
        super().__init__(message)
        self.code = code


def _parse_json_arg(value: str | None, name: str) -> Any:
    if not value:
        return None
    try:
        return json.loads(value)
    except Exception as exc:  # noqa: BLE001
        raise CliError(f"--{name} 不是合法 JSON：{exc}", EXIT_USAGE) from exc


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def _context() -> tuple[Any, Any]:
    from app.api.dependencies import get_database, get_settings
    from app.db.postgres import PostgresRepository
    from app.services.adaptive.store import AdaptiveStore

    settings = get_settings()
    repository = PostgresRepository(get_database())
    store = AdaptiveStore(repository.engine)
    return store, settings


def _should_continue(store: Any, task_id: str):
    def check() -> bool:
        task = store.get_task(task_id) or {}
        # 只被暂停/取消/失败阻断；任务自身标记 completed 后不应再被误判为暂停
        return str(task.get("status") or "") not in ("paused", "cancelled", "failed")
    return check


def _run_sync(store: Any, settings: Any, task: dict[str, Any], payload: dict[str, Any],
              args: argparse.Namespace) -> dict[str, Any]:
    from app.services.adaptive import runner as runner_mod

    task_id = str(task["task_id"])
    if not getattr(args, "quiet", False):
        print(f"[task] {task_id} {task['task_type']} 开始执行…", file=sys.stderr)
    started = time.monotonic()
    outcome = runner_mod.execute_task(
        store, settings, task_id, payload=payload,
        should_continue=_should_continue(store, task_id),
    )
    elapsed = round(time.monotonic() - started, 2)
    outcome["elapsed_seconds"] = elapsed
    if not getattr(args, "quiet", False):
        print(f"[task] {task_id} 状态={outcome.get('status')} 用时={elapsed}s", file=sys.stderr)
    return outcome


def _require_book(store: Any, book_id: int) -> dict[str, Any]:
    from app.services.adaptive import runner as runner_mod

    try:
        return runner_mod.book_row(store, book_id)
    except ValueError as exc:
        raise CliError(str(exc), EXIT_NOT_FOUND) from exc


def _print_task_outcome(outcome: dict[str, Any], args: argparse.Namespace) -> None:
    if getattr(args, "json", False):
        _print_json(outcome)
        return
    status = outcome.get("status")
    print(f"任务：{outcome.get('task_id')}  状态：{status}  用时：{outcome.get('elapsed_seconds', '—')}s")
    if outcome.get("error"):
        print(f"错误：{outcome['error']}")
    result = outcome.get("result")
    if isinstance(result, dict):
        for key in ("samples", "converged", "events", "chaptersOutlined", "chaptersTotal",
                    "charactersUpdated", "rows", "status", "review_id", "summary",
                    "scenes_total", "chapters_with_scene", "chapters_processed", "category_counts"):
            if key in result:
                print(f"  {key}: {result[key]}")
        if result.get("patches"):
            print(f"  补丁数: {len(result['patches'])}")


# ------------------------------------------------------------------ commands
def cmd_books(args: argparse.Namespace) -> int:
    store, _ = _context()
    from sqlalchemy import text

    with store.engine.connect() as connection:
        rows = connection.execute(
            text("select id, title, author, source_format, total_chapters, converted_path, source_path "
                 "from books order by id")
        ).mappings().all()
    out = []
    for row in rows:
        item = dict(row)
        snap = store.latest_snapshot(int(row["id"]))
        item["adaptive_snapshot"] = {
            "snapshot_id": snap["id"], "total_chapters": snap["total_chapters"],
            "source_hash": snap["source_hash"][:16],
        } if snap else None
        out.append(item)
    if args.json:
        _print_json(out)
    else:
        for item in out:
            snap = item.get("adaptive_snapshot")
            marker = f"snapshot#{snap['snapshot_id']} {snap['total_chapters']}章" if snap else "未预处理"
            print(f"{item['id']:>4}  {item['title'][:36]:<36} {item.get('author') or '':<10} {marker}")
    return EXIT_OK


def cmd_status(args: argparse.Namespace) -> int:
    from app.services.adaptive import runner as runner_mod

    store, settings = _context()
    _require_book(store, args.book)
    data = runner_mod.status_snapshot(store, args.book, settings=settings)
    if args.json:
        _print_json(data)
        return EXIT_OK
    snap = data.get("snapshot")
    progress = data.get("progress") or {}
    print(f"书籍 #{args.book} {snap['source_hash'][:16] if snap else '(未预处理)'}  模式={data.get('reading_mode')}")
    if snap:
        print(f"  快照：{snap['total_chapters']} 章 / {snap['total_chars']} 字 / {snap['total_lines']} 行")
    print(f"  原文扫描：{progress.get('source_scan_coverage', 0)}  剧情略读：{progress.get('plot_skim_coverage', 0)}"
          f"  实际精读比例：{progress.get('actual_text_read_ratio', 0)}")
    print(f"  文风样本：{progress.get('style_sample_count', 0)} 章（画像 {progress.get('profile_status')}）"
          f"  粗纲：{progress.get('global_outline_status')}")
    print(f"  细纲范围：{progress.get('outline_ranges_completed')}")
    print(f"  内容索引覆盖：{progress.get('content_index_coverage', 0)}  待校对：{progress.get('pending_review_count', 0)}"
          f"  已修正资产：{progress.get('corrected_asset_count', 0)}  冲突：{progress.get('unresolved_conflict_count', 0)}")
    for task in (data.get("tasks") or [])[:8]:
        print(f"  任务 {task['task_id'][:8]} {task['task_type']:<16} {task['status']}")
    return EXIT_OK


def _cmd_simple_task(args: argparse.Namespace, task_type: str, payload: dict[str, Any] | None = None,
                     target_range: dict[str, Any] | None = None) -> int:
    from app.services.adaptive import runner as runner_mod

    store, settings = _context()
    _require_book(store, args.book)
    payload = payload or {}
    config = _parse_json_arg(getattr(args, "config", None), "config")
    if config:
        payload["config"] = config
    runner = runner_mod.AdaptiveRunner(store, settings)
    task = runner.create_task(args.book, task_type, payload=payload, target_range=target_range)
    outcome = _run_sync(store, settings, task, payload, args)
    _print_task_outcome(outcome, args)
    return EXIT_OK if outcome.get("status") == "completed" else EXIT_ERROR


def cmd_preprocess(args: argparse.Namespace) -> int:
    payload = {"source_path": args.source, "force": bool(args.force)}
    return _cmd_simple_task(args, "PREPROCESS", payload)


def cmd_style(args: argparse.Namespace) -> int:
    return _cmd_simple_task(args, "STYLE_SAMPLE")


def cmd_plot(args: argparse.Namespace) -> int:
    return _cmd_simple_task(args, "PLOT_SKIM")


def cmd_stage_summary(args: argparse.Namespace) -> int:
    return _cmd_simple_task(args, "STAGE_SUMMARY")


def cmd_global_outline(args: argparse.Namespace) -> int:
    return _cmd_simple_task(args, "GLOBAL_OUTLINE")


def cmd_characters(args: argparse.Namespace) -> int:
    payload = {"chapter_start": args.start, "chapter_end": args.end,
               "names": [n.strip() for n in (args.names or "").split(",") if n.strip()] or None}
    return _cmd_simple_task(args, "CHARACTER_UPDATE", payload)


def cmd_content_index(args: argparse.Namespace) -> int:
    payload = {"chapter_start": args.start, "chapter_end": args.end}
    return _cmd_simple_task(args, "CONTENT_INDEX", payload)


def cmd_adult_scenes(args: argparse.Namespace) -> int:
    payload = {"chapter_start": args.start, "chapter_end": args.end}
    return _cmd_simple_task(args, "ADULT_SCENE", payload)


def cmd_adult_scenes_status(args: argparse.Namespace) -> int:
    from app.services.adaptive import adult_scene as adult_scene_mod

    store, _ = _context()
    _require_book(store, args.book)
    data = adult_scene_mod.adult_scene_status(store, args.book)
    if args.json:
        _print_json(data)
    else:
        print(f"书籍 #{args.book} 成人场景：{data.get('scenes', 0)} 个 / "
              f"{data.get('chapters_with_scene', 0)} 章（总 {data.get('chapters_total', 0)} 章）")
        print(f"  分类：{data.get('by_category')}")
        print(f"  分类资产 {data.get('categories_assets', 0)} 模式 {data.get('patterns', 0)} "
              f"写作档案 {data.get('style_profile')}")
        print(f"  {data.get('coverage_note', '')}")
    return EXIT_OK


def cmd_outline(args: argparse.Namespace) -> int:
    from app.services.adaptive import outline_range as outline_range_mod
    from app.services.adaptive import runner as runner_mod

    store, settings = _context()
    _require_book(store, args.book)
    snapshot = store.latest_snapshot(args.book)
    if snapshot is None:
        raise CliError("尚未完成原文预处理，请先运行 novelctl preprocess --book <id>", EXIT_CONFLICT)
    total = int(snapshot.get("total_chapters") or 0)
    try:
        start, end = outline_range_mod.normalize_range([args.start, args.end], total)
    except ValueError as exc:
        raise CliError(str(exc), EXIT_USAGE) from exc
    existing_events = store.list_events(args.book, chapter_start=start, chapter_end=end, limit=5000)
    existing_outlines = [
        a for a in store.list_assets(args.book, asset_type="chapter_outline")
        if start <= int((a.get("content") or {}).get("chapter_number") or 0) <= end
    ]
    if args.dry_run:
        info = {
            "dry_run": True, "book_id": args.book, "range": [start, end],
            "chapters_in_range": end - start + 1,
            "reusable_events": len(existing_events),
            "existing_outlines": len(existing_outlines),
            "would_create_task": "OUTLINE_RANGE",
        }
        _print_json(info) if args.json else print(
            f"[dry-run] 范围 第{start}—{end}章（{info['chapters_in_range']} 章），"
            f"可复用事件 {info['reusable_events']} 条，已有细纲 {info['existing_outlines']} 章")
        return EXIT_OK
    payload: dict[str, Any] = {"chapter_start": start, "chapter_end": end}
    config = _parse_json_arg(args.config, "config")
    if config:
        payload["config"] = config
    runner = runner_mod.AdaptiveRunner(store, settings)
    task = runner.create_task(args.book, "OUTLINE_RANGE", payload=payload,
                              target_range={"chapters": [start, end]})
    outcome = _run_sync(store, settings, task, payload, args)
    _print_task_outcome(outcome, args)
    return EXIT_OK if outcome.get("status") == "completed" else EXIT_ERROR


def cmd_pipeline(args: argparse.Namespace) -> int:
    from app.services.adaptive import outline_range as outline_range_mod
    from app.services.adaptive import runner as runner_mod

    store, settings = _context()
    _require_book(store, args.book)
    steps = [s.strip().upper() for s in (args.steps or ",".join(runner_mod.DEFAULT_FAST_STEPS)).split(",") if s.strip()]
    steps = [runner_mod.STEP_ALIASES.get(s.lower(), s) for s in steps]
    if getattr(args, "no_adult_scene", False) and "ADULT_SCENE" in steps:
        steps = [s for s in steps if s != "ADULT_SCENE"]
    if args.with_content_index and "CONTENT_INDEX" not in steps:
        steps.append("CONTENT_INDEX")
    ranges = None
    if args.ranges:
        snapshot = store.latest_snapshot(args.book)
        total = int(snapshot.get("total_chapters") or 0) if snapshot else 0
        ranges = []
        for piece in args.ranges.split(","):
            piece = piece.strip()
            if not piece:
                continue
            sep = "-" if "-" in piece else ":"
            a, _, b = piece.partition(sep)
            try:
                rng = [int(a), int(b)]
                ranges.append(list(outline_range_mod.normalize_range(rng, total)) if total else rng)
            except ValueError as exc:
                raise CliError(f"非法范围 {piece}: {exc}", EXIT_USAGE) from exc
    config = _parse_json_arg(args.config, "config") or {}
    runner = runner_mod.AdaptiveRunner(store, settings)
    parent = runner.create_task(args.book, "PIPELINE", payload={"config": config, "steps": steps},
                                target_range={"ranges": ranges or []})
    parent_id = str(parent["task_id"])
    children: list[tuple[str, str, dict[str, Any]]] = []
    for step in steps:
        if step == "OUTLINE_RANGE":
            for rng in (ranges or [[1, 50]]):
                payload = {"config": config, "chapter_start": int(rng[0]), "chapter_end": int(rng[1])}
                child = runner.create_task(args.book, step, payload=payload,
                                           target_range={"chapters": [int(rng[0]), int(rng[1])]},
                                           meta_extra={"pipeline_task_id": parent_id})
                children.append((str(child["task_id"]), step, payload))
            continue
        payload = {"config": config}
        child = runner.create_task(args.book, step, payload=payload,
                                   meta_extra={"pipeline_task_id": parent_id})
        children.append((str(child["task_id"]), step, payload))
    store.update_task(parent_id, status="running", progress={"done": 0, "total": len(children), "steps": steps})
    results = []
    for index, (task_id, step, payload) in enumerate(children):
        if args.dry_run:
            results.append({"task_type": step, "status": "dry_run", "payload": payload})
            continue
        if (store.get_task(parent_id) or {}).get("status") == "cancelled":
            break
        outcome = _run_sync(store, settings, {"task_id": task_id, "task_type": step}, payload, args)
        results.append(outcome)
        store.update_task(parent_id, progress={
            "done": index + 1, "total": len(children), "steps": steps, "current_step": step,
            "last_status": outcome.get("status"),
        })
        if outcome.get("status") in ("failed",):
            store.update_task(parent_id, status="failed", finished=True)
            break
    else:
        store.update_task(parent_id, status="completed", finished=True)
    final = store.get_task(parent_id) or {}
    output = {"pipeline_task_id": parent_id, "status": final.get("status"), "steps": steps,
              "children": [{"task_id": c[0], "task_type": c[1]} for c in children], "results": results}
    if args.json:
        _print_json(output)
    else:
        print(f"流水线 {parent_id} 状态={final.get('status')} 步骤={steps}")
        for item in results:
            print(f"  - {item.get('task_type', '')}: {item.get('status')}")
    return EXIT_OK if final.get("status") == "completed" else EXIT_ERROR


def cmd_review(args: argparse.Namespace) -> int:
    from app.services.adaptive import locator as locator_mod
    from app.services.adaptive import repair as repair_mod
    from app.services.adaptive import runner as runner_mod

    locator = _parse_json_arg(args.locator, "locator") or {}
    if not args.instruction and not locator:
        raise CliError("需要 --instruction 或 --locator", EXIT_USAGE)
    config = _parse_json_arg(args.config, "config") or {}
    store, settings = _context()
    _require_book(store, args.book)
    snapshot = store.latest_snapshot(args.book)
    if snapshot is None:
        raise CliError("尚未完成原文预处理，请先运行 novelctl preprocess --book <id>", EXIT_CONFLICT)
    resolved_config = store.resolve_config(args.book, config)
    repair_cfg = resolved_config.get("repair") or {}
    if args.dry_run:
        result = locator_mod.resolve_locator(
            store=store, book_id=args.book, snapshot_id=int(snapshot["id"]),
            locator=locator or {"type": "natural_language", "query": args.instruction},
            instruction=args.instruction or "", keywords=None, llm=None,
        )
        payload = {"dry_run": True, "location": result}
        _print_json(payload) if args.json else print(
            f"[dry-run] 定位状态={result['status']} 目标数={len(result.get('targets') or [])} "
            f"原因={result.get('reason', '')}")
        return EXIT_OK
    apply_mode = args.apply_mode or repair_cfg.get("apply_mode") or "preview"
    review = store.create_review(
        book_id=args.book, snapshot_id=int(snapshot["id"]),
        instruction=args.instruction or "", locator=locator,
        target_assets=args.asset or [], user_claim=args.claim or "",
        feedback_type=args.feedback_type or "",
        review_scope=args.review_scope or repair_cfg.get("review_scope") or "local",
        auto_expand=not args.no_expand if args.no_expand else bool(repair_cfg.get("auto_expand", True)),
        propagate_changes=not args.no_propagate if args.no_propagate else bool(repair_cfg.get("propagate_changes", True)),
        apply_mode=apply_mode, priority=args.priority or "normal", status="pending",
    )
    payload = {
        "review_id": review["review_id"], "instruction": args.instruction or "",
        "locator": locator, "target_assets": args.asset or [], "user_claim": args.claim or "",
        "feedback_type": args.feedback_type or "", "review_scope": review.get("review_scope"),
        "auto_expand": review.get("auto_expand"), "propagate_changes": review.get("propagate_changes"),
        "apply_mode": apply_mode, "priority": review.get("priority"), "config": config,
    }
    runner = runner_mod.AdaptiveRunner(store, settings)
    task = runner.create_task(args.book, "TARGETED_REVIEW", payload=payload,
                              snapshot_id=int(snapshot["id"]))
    outcome = _run_sync(store, settings, task, payload, args)
    detail = repair_mod.review_detail(store, str(review["review_id"])) or {}
    output = {"review_id": review["review_id"], "task": outcome,
              "status": detail.get("status"), "result": detail.get("result"),
              "patches": detail.get("patches")}
    if args.json:
        _print_json(output)
    else:
        res = detail.get("result") or {}
        print(f"复核 {review['review_id']} 状态={detail.get('status')} 类型={detail.get('feedback_type')}")
        print(f"  定位：{res.get('location', {}).get('status')} 目标数={len(res.get('location', {}).get('targets') or [])}")
        print(f"  摘要：{res.get('summary') or outcome.get('error') or ''}")
        print(f"  补丁数：{len(detail.get('patches') or [])}")
        for patch in detail.get("patches") or []:
            print(f"    - {patch['patch_id'][:8]} {patch.get('asset_type')} {patch.get('status')} "
                  f"r{patch.get('revision_from')} -> r{patch.get('revision_to') or '?'}")
    if outcome.get("status") == "failed":
        return EXIT_ERROR
    return EXIT_OK


def cmd_review_list(args: argparse.Namespace) -> int:
    from app.services.adaptive import repair as repair_mod

    store, _ = _context()
    _require_book(store, args.book)
    reviews = store.list_reviews(args.book, status=args.status, limit=args.limit)
    for review in reviews:
        review["result"] = repair_mod._parse_json_field(review.get("result"), {})  # noqa: SLF001
    if args.json:
        _print_json(reviews)
    else:
        if not reviews:
            print("（没有复核记录）")
        for review in reviews:
            print(f"{review['review_id']}  {review.get('status'):<18} {review.get('feedback_type') or '-':<24} "
                  f"{(review.get('instruction') or '')[:40]}")
    return EXIT_OK


def cmd_review_detail(args: argparse.Namespace) -> int:
    from app.services.adaptive import repair as repair_mod

    store, _ = _context()
    detail = repair_mod.review_detail(store, args.review)
    if detail is None:
        raise CliError(f"review not found: {args.review}", EXIT_NOT_FOUND)
    if args.json:
        _print_json(detail)
    else:
        print(f"复核 {detail['review_id']} 状态={detail.get('status')} 指令={detail.get('instruction')}")
        res = detail.get("result") or {}
        print(f"  摘要：{res.get('summary') or ''}")
        print(f"  补丁：{len(detail.get('patches') or [])} 条")
        for patch in detail.get("patches") or []:
            print(f"    {patch['patch_id']} {patch.get('asset_id')} {patch.get('status')} "
                  f"r{patch.get('revision_from')}->r{patch.get('revision_to')}")
    return EXIT_OK


def cmd_review_diff(args: argparse.Namespace) -> int:
    from app.services.adaptive import repair as repair_mod

    store, _ = _context()
    try:
        diff = repair_mod.review_diff(store, args.review)
    except ValueError as exc:
        raise CliError(str(exc), EXIT_NOT_FOUND) from exc
    if args.json:
        _print_json(diff)
    else:
        print(f"复核 {diff['review_id']} 状态={diff['status']}")
        for patch in diff["patches"]:
            print(f"\n=== 补丁 {patch['patch_id']} · 资产 {patch['asset_id']} · {patch['status']} ===")
            print(f"原因：{patch.get('reason')}  字段：{', '.join(patch.get('changed_fields') or [])}")
            print(patch.get("unified") or "(无文本差异)")
    return EXIT_OK


def cmd_review_apply(args: argparse.Namespace) -> int:
    from app.services.adaptive import repair as repair_mod

    store, _ = _context()
    review = store.get_review(args.review)
    if review is None:
        raise CliError(f"review not found: {args.review}", EXIT_NOT_FOUND)
    if args.dry_run:
        previews = [p for p in store.list_patches(args.review, status="preview")]
        if args.json:
            _print_json({"dry_run": True, "would_apply": [p["patch_id"] for p in previews]})
        else:
            print(f"[dry-run] 将应用 {len(previews)} 个预览补丁：")
            for p in previews:
                print(f"  - {p['patch_id']} {p.get('asset_type')} {p.get('asset_id')} r{p.get('revision_from')}")
        return EXIT_OK
    result = repair_mod.apply_review(store=store, review_id=args.review,
                                     actor=args.actor or "cli", patch_ids=args.patch or None)
    if args.json:
        _print_json(result)
    else:
        print(f"复核 {args.review} 应用结果：{result['status']}（成功 {len(result['applied'])}，失败 {len(result['errors'])}）")
        for item in result["applied"]:
            print(f"  ✓ {item['asset_id']} r{item['revision_from']} -> r{item['revision_to']} ({item['status']})")
        for item in result["errors"]:
            print(f"  ✗ {item['patch_id']}: {item['error']}")
    return EXIT_OK if not result["errors"] else EXIT_CONFLICT


def cmd_review_rollback(args: argparse.Namespace) -> int:
    from app.services.adaptive import repair as repair_mod

    store, _ = _context()
    review = store.get_review(args.review)
    if review is None:
        raise CliError(f"review not found: {args.review}", EXIT_NOT_FOUND)
    if args.dry_run:
        applied = store.list_patches(args.review, status="applied")
        if args.json:
            _print_json({"dry_run": True, "would_rollback": [p["patch_id"] for p in applied]})
        else:
            print(f"[dry-run] 将回滚 {len(applied)} 个已应用补丁：")
            for p in applied:
                print(f"  - {p['patch_id']} {p.get('asset_type')} r{p.get('revision_to')}")
        return EXIT_OK
    result = repair_mod.rollback_review(store=store, review_id=args.review,
                                        actor=args.actor or "cli", patch_ids=args.patch or None)
    if args.json:
        _print_json(result)
    else:
        print(f"复核 {args.review} 回滚结果：{result['status']}（回滚 {len(result['rolled_back'])}，失败 {len(result['errors'])}）")
        for item in result["rolled_back"]:
            print(f"  ↩ {item['asset_id']} r{item['revision_from']} -> r{item['revision_to']}")
        for item in result["errors"]:
            print(f"  ✗ {item['patch_id']}: {item['error']}")
    return EXIT_OK if not result["errors"] else EXIT_CONFLICT


def cmd_consistency(args: argparse.Namespace) -> int:
    from app.services.adaptive import consistency as consistency_mod
    from app.services.adaptive.llm import AdaptiveLLM

    store, settings = _context()
    _require_book(store, args.book)
    snapshot = store.latest_snapshot(args.book)
    if snapshot is None:
        raise CliError("尚未完成原文预处理，请先运行 novelctl preprocess --book <id>", EXIT_CONFLICT)
    config = store.resolve_config(args.book, _parse_json_arg(args.config, "config") or {})
    use_llm = not args.no_llm
    llm = None
    if use_llm and not args.dry_run:
        llm = AdaptiveLLM(store=store, settings=settings, book_id=args.book, task_id="",
                          task_type="CONSISTENCY_CHECK", config=config,
                          source_hash=str(snapshot.get("source_hash") or ""))
    try:
        if args.dry_run:
            findings = consistency_mod.deterministic_checks(store, args.book, int(snapshot["id"]), config)
            result = {"dry_run": True, "deterministic_findings": findings}
        else:
            result = consistency_mod.run_consistency_check(
                store=store, book_id=args.book, snapshot_id=int(snapshot["id"]), llm=llm,
                config=config, use_llm=use_llm, apply_actions=bool(args.apply),
            )
    finally:
        if llm is not None:
            llm.close()
    if args.json:
        _print_json(result)
    else:
        findings = result.get("deterministic_findings") or (result.get("report") or {}).get("findings") or []
        print(f"一致性检查完成：{len(findings)} 项发现")
        for item in findings[:30]:
            print(f"  [{item.get('severity')}] {item.get('kind')}: {item.get('description')} "
                  f"assets={','.join(a[:8] for a in item.get('asset_ids') or [])}")
    return EXIT_OK


def cmd_repair_history(args: argparse.Namespace) -> int:
    from app.services.adaptive import repair as repair_mod

    store, _ = _context()
    _require_book(store, args.book)
    rows = repair_mod.repair_history(store, args.book, review_id=args.review, limit=args.limit)
    for row in rows:
        row["detail"] = repair_mod._parse_json_field(row.get("detail"), {})  # noqa: SLF001
    if args.json:
        _print_json(rows)
    else:
        for row in rows:
            print(f"#{row['id']:<5} {str(row.get('created_at'))[:19]}  {row.get('action'):<26} "
                  f"review={(row.get('review_id') or '-')[:8]} {json.dumps(row.get('detail') or {}, ensure_ascii=False)[:120]}")
    return EXIT_OK


def cmd_export(args: argparse.Namespace) -> int:
    from app.services.adaptive import export_pkg

    store, settings = _context()
    _require_book(store, args.book)
    if args.dry_run:
        snapshot = store.latest_snapshot(args.book)
        if snapshot is None:
            raise CliError("尚未完成原文预处理，请先运行 novelctl preprocess --book <id>", EXIT_CONFLICT)
        coverage = export_pkg.coverage_snapshot(store, args.book, int(snapshot["id"]))
        assets = store.list_assets(args.book, include_inactive=True, limit=5000)
        info = {"dry_run": True, "mode": args.mode, "coverage": coverage,
                "asset_count": len(assets), "would_write_dir": f"data/converted/adaptive/book-{args.book}/{args.mode}-*"}
        _print_json(info) if args.json else print(
            f"[dry-run] mode={args.mode} 资产 {len(assets)} 个；文风样本 {coverage.get('style_sample_count')} 章；"
            f"粗纲={coverage.get('global_outline_status')}；细纲范围={coverage.get('outline_ranges_completed')}")
        return EXIT_OK
    try:
        if args.mode == "initial":
            res = export_pkg.export_initial(store, book_id=args.book, settings=settings)
        elif args.mode == "incremental":
            res = export_pkg.export_incremental(store, book_id=args.book, settings=settings, since=args.since)
        elif args.mode == "correction":
            res = export_pkg.export_corrections(store, book_id=args.book, settings=settings)
        else:
            raise CliError(f"unknown export mode: {args.mode}", EXIT_USAGE)
    except ValueError as exc:
        raise CliError(str(exc), EXIT_CONFLICT) from exc
    validation = export_pkg.validate_package(res["zip"]) if args.validate else None
    output = {"export_id": res["export_id"], "mode": res["mode"], "zip": res["zip"],
              "dir": res["dir"], "zip_bytes": res["zipBytes"], "files": res["files"],
              "validation": validation}
    if args.json:
        _print_json(output)
    else:
        print(f"导出完成 mode={res['mode']} export_id={res['export_id']}")
        print(f"  zip: {res['zip']} ({res['zipBytes']} bytes)")
        print(f"  文件数: {len(res['files'])}")
        if validation is not None:
            print(f"  预检: {'通过' if validation['passed'] else '未通过'}  errors={validation['errors']} warnings={validation['warnings']}")
    if validation is not None and not validation["passed"]:
        return EXIT_ERROR
    return EXIT_OK


def cmd_export_list(args: argparse.Namespace) -> int:
    store, _ = _context()
    _require_book(store, args.book)
    rows = store.list_exports(args.book, limit=args.limit)
    for row in rows:
        row["manifest"] = json.loads(row["manifest"]) if isinstance(row.get("manifest"), str) else row.get("manifest")
    if args.json:
        _print_json(rows)
    else:
        for row in rows:
            print(f"{row['export_id'][:8]}  {row['mode']:<12} {str(row.get('created_at'))[:19]}  {row.get('path')}")
    return EXIT_OK


def cmd_legacy_import(args: argparse.Namespace) -> int:
    from app.services.adaptive import legacy_reuse

    store, settings = _context()
    _require_book(store, args.book)
    asset_types = [s.strip() for s in args.asset_types.split(",") if s.strip()] if args.asset_types else None
    try:
        report = legacy_reuse.import_legacy_analysis(
            store, settings, args.book, run_id=args.run, dry_run=bool(args.dry_run),
            asset_types=asset_types,
        )
    except ValueError as exc:
        raise CliError(str(exc), EXIT_CONFLICT) from exc
    if args.json:
        _print_json(report)
    else:
        metrics = report.get("metrics") or {}
        print(f"旧成果复用 run={report.get('run_id')} 状态={report.get('status')} dry_run={report.get('dry_run')}")
        print(
            f"  旧批次={metrics.get('old_analysis_batches')} 可复用批次={metrics.get('reusable_batches')} "
            f"导入资产={metrics.get('imported_assets')} 复用证据={metrics.get('reused_evidence')} "
            f"实测跳过调用={metrics.get('skipped_model_calls')} "
            f"估算可避免调用={metrics.get('estimated_model_calls_avoided')} "
            f"无效/不可用={metrics.get('invalid_or_unusable_results')}"
        )
        for item in (report.get("imported") or [])[:30]:
            print(f"  - {item.get('asset_type')}:{item.get('asset_key')} [{item.get('action')}]")
        for warning in report.get("warnings") or []:
            print(f"  提示: {warning}")
        for error in report.get("errors") or []:
            print(f"  错误: {error}")
    return EXIT_OK if report.get("status") in ("completed", "no_legacy_run") else EXIT_ERROR


def cmd_legacy_report(args: argparse.Namespace) -> int:
    from app.services.adaptive import legacy_reuse

    store, settings = _context()
    _require_book(store, args.book)
    data = legacy_reuse.legacy_import_status(store, settings, args.book, limit=args.limit)
    if args.json:
        _print_json(data)
        return EXIT_OK
    latest = data.get("latest")
    if not latest:
        print("尚无旧成果复用记录")
    else:
        metrics = latest.get("metrics") or {}
        print(f"最近一次复用：import_id={latest.get('import_id')} run={latest.get('run_id')} "
              f"status={latest.get('status')} 时间={str(latest.get('created_at'))[:19]}")
        print(f"  指标：{json.dumps(metrics, ensure_ascii=False)}")
    runs = data.get("available_legacy_runs") or []
    print(f"可用旧 run：{len(runs)} 个")
    for item in runs[:10]:
        print(f"  run-{item['run_id']} status={item['status']} "
              f"style={item['has_style_analysis']} method={item['has_method_assets']} "
              f"outline={item['has_outline']} cards={item['has_cards']} beats={item['has_beats']}")
    return EXIT_OK


def cmd_locate(args: argparse.Namespace) -> int:
    from app.services.adaptive import locator as locator_mod

    store, _ = _context()
    _require_book(store, args.book)
    snapshot = store.latest_snapshot(args.book)
    if snapshot is None:
        raise CliError("尚未完成原文预处理，请先运行 novelctl preprocess --book <id>", EXIT_CONFLICT)
    locator = _parse_json_arg(args.locator, "locator") or {}
    if not locator and args.instruction:
        locator = {"type": "natural_language", "query": args.instruction}
    if not locator:
        raise CliError("需要 --locator 或 --instruction", EXIT_USAGE)
    result = locator_mod.resolve_locator(
        store=store, book_id=args.book, snapshot_id=int(snapshot["id"]), locator=locator,
        instruction=args.instruction or "", llm=None,
    )
    if args.json:
        _print_json(result)
    else:
        print(f"定位状态={result['status']} 候选数={len(result.get('targets') or [])}")
        for t in (result.get("targets") or [])[:10]:
            print(f"  {t['chapter_id']} 第{t['chapter_number']}章 行 {t['start_line']}-{t['end_line']} "
                  f"匹配={t['match']} 分数={t['score']} {t.get('why', '')}")
    return EXIT_OK


def cmd_source_lines(args: argparse.Namespace) -> int:
    from app.services.adaptive import locator as locator_mod

    store, _ = _context()
    _require_book(store, args.book)
    snapshot = store.latest_snapshot(args.book)
    if snapshot is None:
        raise CliError("尚未完成原文预处理", EXIT_CONFLICT)
    result = locator_mod.source_lines(store, int(snapshot["id"]), start_line=args.start,
                                      end_line=args.end or args.start, max_lines=args.max_lines)
    if args.json:
        _print_json(result)
    else:
        for seg in result["segments"]:
            print(f"--- {seg['chapter_id']} 第{seg['chapter_number']}章 {seg['start_line']}-{seg['end_line']} ---")
            for line in seg["lines"]:
                print(f"{line['line']}: {line['text']}")
    return EXIT_OK


def cmd_tasks(args: argparse.Namespace) -> int:
    store, _ = _context()
    _require_book(store, args.book)
    rows = store.list_tasks(args.book, status=args.status, limit=args.limit)
    for row in rows:
        row["result"] = json.loads(row["result"]) if isinstance(row.get("result"), str) else row.get("result")
    if args.json:
        _print_json(rows)
    else:
        for row in rows:
            print(f"{row['task_id']}  {row['task_type']:<16} {row['status']:<10} "
                  f"{(str(row.get('progress') or ''))[:80]}")
    return EXIT_OK


def _task_control(args: argparse.Namespace, action: str) -> int:
    store, _ = _context()
    task = store.get_task(args.task)
    if task is None:
        raise CliError(f"task not found: {args.task}", EXIT_NOT_FOUND)
    if action == "pause":
        if task["status"] in ("pending", "running"):
            store.update_task(args.task, status="paused")
        result = {"task_id": args.task, "status": (store.get_task(args.task) or {}).get("status")}
    elif action == "resume":
        if task["status"] == "paused":
            store.update_task(args.task, status="pending")
            from app.services.adaptive import runner as runner_mod

            _, settings = _context()
            payload = runner_mod.task_payload(task)
            outcome = _run_sync(store, settings, task, payload, args)
            result = {"task_id": args.task, "status": outcome.get("status"),
                      "result": outcome.get("result"), "error": outcome.get("error")}
            if args.json:
                _print_json(result)
            else:
                print(f"任务 {args.task} 已续跑：状态={result['status']}")
            return EXIT_OK if outcome.get("status") == "completed" else EXIT_ERROR
        result = {"task_id": args.task, "status": task.get("status")}
    else:
        if task["status"] in ("pending", "running", "paused"):
            store.update_task(args.task, status="cancelled", finished=True)
        result = {"task_id": args.task, "status": (store.get_task(args.task) or {}).get("status")}
    if args.json:
        _print_json(result)
    else:
        print(f"任务 {args.task} 状态 -> {result['status']}")
    return EXIT_OK


def cmd_task_pause(args: argparse.Namespace) -> int:
    return _task_control(args, "pause")


def cmd_task_resume(args: argparse.Namespace) -> int:
    return _task_control(args, "resume")


def cmd_task_cancel(args: argparse.Namespace) -> int:
    return _task_control(args, "cancel")


def cmd_prompts(args: argparse.Namespace) -> int:
    from app.prompts.adaptive import library as prompt_library

    store, _ = _context()
    if args.prompt_action == "list":
        data = prompt_library.list_prompts(store)
    elif args.prompt_action == "get":
        data = prompt_library.get_prompt_detail(store, args.task_id)
    elif args.prompt_action == "update":
        data = prompt_library.update_prompt(
            store, args.task_id, system=args.system, user_template=args.user_template,
            max_output_tokens=_parse_json_arg(args.max_tokens, "max-tokens"), note=args.note or "",
        )
    elif args.prompt_action == "reset":
        data = prompt_library.reset_prompt(store, args.task_id)
    else:
        data = prompt_library.prompt_logs(store, args.task_id, limit=args.limit)
    if args.json:
        _print_json(data)
    else:
        if isinstance(data, list):
            for item in data:
                if "task_id" in item:
                    print(f"{item['task_id']:<34} {item.get('name', ''):<18} v={item.get('version')} "
                          f"override={item.get('overridden')}")
                else:
                    print(json.dumps(item, ensure_ascii=False)[:200])
        else:
            print(json.dumps(data, ensure_ascii=False, indent=2)[:4000])
    return EXIT_OK


def cmd_config(args: argparse.Namespace) -> int:
    store, _ = _context()
    if args.config_action == "get":
        data = store.resolve_config(args.book)
    else:
        patch = _parse_json_arg(args.patch, "patch")
        if not isinstance(patch, dict):
            raise CliError("--patch 必须是 JSON 对象", EXIT_USAGE)
        data = store.save_config(args.book, patch,
                                 global_scope=bool(args.global_scope) or args.book is None)
    if args.json:
        _print_json(data)
    else:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    return EXIT_OK


# ------------------------------------------------------------------ parser
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="novelctl",
        description="范本观察台 · 自适应抽样拆书与定向修正 CLI（退出码：0成功 1错误 2参数 3未找到 4冲突）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p: argparse.ArgumentParser, book_required: bool = True) -> None:
        if book_required:
            p.add_argument("--book", type=int, required=True, help="书籍 ID")
        p.add_argument("--json", action="store_true", help="输出 JSON")
        p.add_argument("--quiet", action="store_true", help="不打印进度到 stderr")

    p = sub.add_parser("books", help="列出书籍与预处理快照")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_books)

    p = sub.add_parser("status", help="查看自适应进度（语义分开）")
    add_common(p)
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("preprocess", help="确定性原文预处理（切章/段落/行号/偏移）")
    add_common(p)
    p.add_argument("--source", help="源文件路径（默认取 books 表 converted_path/source_path）")
    p.add_argument("--force", action="store_true", help="强制重建章节索引")
    p.set_defaults(func=cmd_preprocess)

    p = sub.add_parser("style", help="文风抽样（前密后疏自适应）")
    add_common(p)
    p.add_argument("--config", help="配置覆盖 JSON")
    p.set_defaults(func=cmd_style)

    p = sub.add_parser("plot", help="剧情略读（事件卡）")
    add_common(p)
    p.add_argument("--config", help="配置覆盖 JSON")
    p.set_defaults(func=cmd_plot)

    p = sub.add_parser("stage-summary", help="阶段汇总")
    add_common(p)
    p.add_argument("--config", help="配置覆盖 JSON")
    p.set_defaults(func=cmd_stage_summary)

    p = sub.add_parser("global-outline", help="生成全书粗纲（基于当前已发布快照）")
    add_common(p)
    p.add_argument("--config", help="配置覆盖 JSON")
    p.set_defaults(func=cmd_global_outline)

    p = sub.add_parser("characters", help="人物资料增量更新")
    add_common(p)
    p.add_argument("--start", type=int, default=None)
    p.add_argument("--end", type=int, default=None)
    p.add_argument("--names", help="指定人物名，逗号分隔")
    p.add_argument("--config", help="配置覆盖 JSON")
    p.set_defaults(func=cmd_characters)

    p = sub.add_parser("content-index", help="内容元数据索引（仅标签+位置）")
    add_common(p)
    p.add_argument("--start", type=int, default=None)
    p.add_argument("--end", type=int, default=None)
    p.add_argument("--config", help="配置覆盖 JSON")
    p.set_defaults(func=cmd_content_index)

    p = sub.add_parser("adult-scenes", help="成人场景专项分析（独立任务：抽样或指定章节范围）")
    add_common(p)
    p.add_argument("--start", type=int, default=None)
    p.add_argument("--end", type=int, default=None)
    p.add_argument("--config", help="配置覆盖 JSON")
    p.set_defaults(func=cmd_adult_scenes)

    p = sub.add_parser("adult-scenes-status", help="查看成人场景索引/模式/文风档案状态")
    add_common(p)
    p.set_defaults(func=cmd_adult_scenes_status)

    p = sub.add_parser("outline", help="生成指定范围简明细纲")
    add_common(p)
    p.add_argument("--start", type=int, required=True)
    p.add_argument("--end", type=int, required=True)
    p.add_argument("--config", help="配置覆盖 JSON")
    p.add_argument("--dry-run", action="store_true", help="只校验范围与统计，不调用模型")
    p.set_defaults(func=cmd_outline)

    p = sub.add_parser("pipeline", help="串行执行快速拆书流水线（可暂停/续跑）")
    add_common(p)
    p.add_argument("--steps", help="步骤列表，逗号分隔（默认快速拆书全流程）")
    p.add_argument("--ranges", help="细纲范围，如 1-50,51-100")
    p.add_argument("--with-content-index", action="store_true")
    p.add_argument("--no-adult-scene", action="store_true", help="跳过成人场景专项任务")
    p.add_argument("--config", help="配置覆盖 JSON")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_pipeline)

    p = sub.add_parser("review", help="发起定向复核与局部修正")
    add_common(p)
    p.add_argument("--instruction", default="", help="自然语言纠错指令")
    p.add_argument("--locator", help="定位器 JSON（line_range/chapter_range/text_anchor/character_name/asset_id/natural_language/composite 等）")
    p.add_argument("--asset", action="append", help="目标资产 ID（可重复）")
    p.add_argument("--claim", default="", help="用户纠错主张")
    p.add_argument("--feedback-type", default="", help="事实纠错类型或 user_preference")
    p.add_argument("--review-scope", default="")
    p.add_argument("--apply-mode", choices=["preview", "auto_apply"], default=None)
    p.add_argument("--no-expand", action="store_true", help="证据不足时不扩展回读")
    p.add_argument("--no-propagate", action="store_true", help="不传播到关联资产")
    p.add_argument("--priority", default="normal")
    p.add_argument("--config", help="配置覆盖 JSON")
    p.add_argument("--dry-run", action="store_true", help="只做确定性定位，不调用模型")
    p.set_defaults(func=cmd_review)

    p = sub.add_parser("review-list", help="列出复核记录")
    add_common(p)
    p.add_argument("--status", default=None)
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(func=cmd_review_list)

    p = sub.add_parser("review-get", help="查看单条复核详情")
    p.add_argument("--review", required=True)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_review_detail)

    p = sub.add_parser("review-diff", help="查看复核补丁差异")
    p.add_argument("--review", required=True)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_review_diff)

    p = sub.add_parser("review-apply", help="应用复核补丁（乐观锁）")
    p.add_argument("--review", required=True)
    p.add_argument("--patch", action="append", help="仅应用指定补丁 ID（可重复）")
    p.add_argument("--actor", default="cli")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_review_apply)

    p = sub.add_parser("review-rollback", help="回滚已应用的修正")
    p.add_argument("--review", required=True)
    p.add_argument("--patch", action="append")
    p.add_argument("--actor", default="cli")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_review_rollback)

    p = sub.add_parser("consistency", help="逻辑一致性检查")
    add_common(p)
    p.add_argument("--no-llm", action="store_true", help="只跑确定性检查")
    p.add_argument("--apply", action="store_true", help="对高/中风险项标记 needs_review/invalidated")
    p.add_argument("--config", help="配置覆盖 JSON")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_consistency)

    p = sub.add_parser("repair-history", help="查看修正历史")
    add_common(p)
    p.add_argument("--review", default=None)
    p.add_argument("--limit", type=int, default=100)
    p.set_defaults(func=cmd_repair_history)

    p = sub.add_parser("export", help="导出包（initial/incremental/correction）")
    add_common(p)
    p.add_argument("--mode", choices=["initial", "incremental", "correction"], default="initial")
    p.add_argument("--since", default=None, help="增量导出起点（ISO 时间）")
    p.add_argument("--validate", action="store_true", help="导出后运行预检")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("export-list", help="列出导出记录")
    add_common(p)
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_export_list)

    p = sub.add_parser("legacy-import", help="复用旧 longform 已验证的通用资产（不调用模型）")
    add_common(p)
    p.add_argument("--run", type=int, default=None, help="指定旧 run ID（默认最新有效 run）")
    p.add_argument("--asset-types", default=None,
                   help="只导入指定类型，逗号分隔：style_analysis,style_assets,method_assets,outline,characters,chapter_outlines")
    p.add_argument("--dry-run", action="store_true", help="只校验并输出指标，不写入资产")
    p.set_defaults(func=cmd_legacy_import)

    p = sub.add_parser("legacy-report", help="查看旧成果复用报告与可用旧 run")
    add_common(p)
    p.add_argument("--limit", type=int, default=10)
    p.set_defaults(func=cmd_legacy_report)

    p = sub.add_parser("locate", help="原文目标定位（确定性检索）")
    add_common(p)
    p.add_argument("--locator", help="定位器 JSON")
    p.add_argument("--instruction", default="")
    p.set_defaults(func=cmd_locate)

    p = sub.add_parser("source-lines", help="按源文件物理行号读取原文")
    add_common(p)
    p.add_argument("--start", type=int, required=True)
    p.add_argument("--end", type=int, default=None)
    p.add_argument("--max-lines", type=int, default=200)
    p.set_defaults(func=cmd_source_lines)

    p = sub.add_parser("tasks", help="列出任务")
    add_common(p)
    p.add_argument("--status", default=None)
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(func=cmd_tasks)

    for name, func, help_text in (
        ("task-pause", cmd_task_pause, "暂停任务"),
        ("task-resume", cmd_task_resume, "恢复任务"),
        ("task-cancel", cmd_task_cancel, "取消任务"),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--task", required=True)
        p.add_argument("--json", action="store_true")
        p.set_defaults(func=func)

    p = sub.add_parser("prompts", help="任务提示词库（list/get/update/reset/logs）")
    p.add_argument("prompt_action", choices=["list", "get", "update", "reset", "logs"])
    p.add_argument("--task-id", default="")
    p.add_argument("--system", default=None)
    p.add_argument("--user-template", default=None)
    p.add_argument("--max-tokens", default=None, help="输出预算 [min,max] JSON")
    p.add_argument("--note", default="")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_prompts)

    p = sub.add_parser("config", help="阅读模式与任务配置（get/set）")
    p.add_argument("config_action", choices=["get", "set"])
    p.add_argument("--book", type=int, default=None)
    p.add_argument("--patch", default=None, help="配置补丁 JSON")
    p.add_argument("--global-scope", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_config)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except CliError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return exc.code
    except KeyboardInterrupt:
        print("已中断", file=sys.stderr)
        return EXIT_ERROR
    except Exception as exc:  # noqa: BLE001
        print(f"运行失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        if getattr(args, "json", False):
            _print_json({"error": str(exc), "error_type": type(exc).__name__})
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
