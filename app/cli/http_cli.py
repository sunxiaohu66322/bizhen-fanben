#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""novelctl-http —— 通过 HTTP API 控制 Novel-RAG 拆书流程与读取拆书成果。

只使用 Python 标准库，可在 Windows / WSL / 容器内直接运行。
适合外部 AI、脚本、看板调用：所有命令都支持 ``--json``（也可设 ``NOVELRAG_CLI_JSON=1``）。

默认 API 地址：http://127.0.0.1:8010/api/v1
可用 ``--api-base`` 或环境变量 ``NOVELRAG_API_BASE`` 覆盖。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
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


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def _base(args: argparse.Namespace) -> str:
    value = (
        getattr(args, "api_base", None)
        or os.environ.get("NOVELRAG_API_BASE")
        or "http://127.0.0.1:8010/api/v1"
    )
    return str(value).rstrip("/")


def _url(args: argparse.Namespace, path: str, query: dict[str, Any] | None = None) -> str:
    if not path.startswith("/"):
        path = "/" + path
    url = _base(args) + path
    if query:
        clean = {k: v for k, v in query.items() if v not in (None, "")}
        if clean:
            url += "?" + urllib.parse.urlencode(clean)
    return url


def _request(
    args: argparse.Namespace,
    method: str,
    path: str,
    payload: Any = None,
    *,
    query: dict[str, Any] | None = None,
    timeout: float | None = None,
    raw: bool = False,
    multipart: tuple[dict[str, str], Path] | None = None,
) -> Any:
    url = _url(args, path, query)
    headers: dict[str, str] = {"Accept": "application/json"}
    data: bytes | None = None
    if multipart is not None:
        fields, file_path = multipart
        if not file_path.is_file():
            raise CliError(f"文件不存在：{file_path}", EXIT_NOT_FOUND)
        boundary = "----novelrag-" + uuid.uuid4().hex
        chunks: list[bytes] = []
        for key, value in fields.items():
            chunks.append(
                f"--{boundary}\r\n"
                f"Content-Disposition: form-data; name=\"{key}\"\r\n\r\n"
                f"{value}\r\n".encode("utf-8")
            )
        filename = file_path.name.replace('"', "_").replace("\r", "_").replace("\n", "_")
        chunks.append(
            (
                f"--{boundary}\r\n"
                f"Content-Disposition: form-data; name=\"file\"; filename=\"{filename}\"\r\n"
                f"Content-Type: application/octet-stream\r\n\r\n"
            ).encode("utf-8")
        )
        chunks.append(file_path.read_bytes())
        chunks.append(f"\r\n--{boundary}--\r\n".encode("ascii"))
        data = b"".join(chunks)
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    elif payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        url, data=data, method=method.upper(), headers=headers
    )
    try:
        with urllib.request.urlopen(request, timeout=float(timeout or 120.0)) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        detail: Any = body
        try:
            parsed = json.loads(body)
            detail = parsed.get("detail", body) if isinstance(parsed, dict) else parsed
        except Exception:  # noqa: BLE001
            pass
        code = EXIT_CONFLICT if exc.code in (400, 409, 422) else EXIT_ERROR
        if exc.code == 404:
            code = EXIT_NOT_FOUND
        raise CliError(f"HTTP {exc.code}：{detail}", code) from exc
    except urllib.error.URLError as exc:
        raise CliError(f"无法连接 Novel-RAG API：{url}（{exc}）") from exc
    if raw:
        return body
    if not body:
        return {}
    try:
        return json.loads(body.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise CliError(f"API 返回不是合法 JSON：{exc}") from exc


def _want_json(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "json", False)) or os.environ.get("NOVELRAG_CLI_JSON") == "1"


def _emit(args: argparse.Namespace, data: Any, human: str | None = None) -> None:
    if _want_json(args) or human is None:
        _print_json(data)
    else:
        print(human)


def _status_text(data: dict[str, Any]) -> str:
    book = data.get("book") or {}
    lines = [
        f"书籍 #{book.get('id', '?')} {book.get('title', '')}",
        f"active={bool(data.get('active'))}  missing={','.join(data.get('missing_steps') or []) or '-'}",
        f"counts={json.dumps(data.get('counts') or {}, ensure_ascii=False)}",
    ]
    for step in data.get("steps") or []:
        detail = f" ({step.get('detail')})" if step.get("detail") else ""
        lines.append(
            f"  {step.get('key', '?'):<16} {step.get('status', '?'):<10}"
            f"{detail}"
        )
    pipeline = data.get("pipeline") or {}
    if pipeline:
        progress = pipeline.get("progress") or {}
        lines.append(
            f"pipeline={pipeline.get('task_id')} status={pipeline.get('status')} "
            f"current={progress.get('current_step', '-')} "
            f"done={progress.get('done', '-')}/{progress.get('total', '-')}"
        )
    return "\n".join(lines)


def _tasks_text(data: dict[str, Any]) -> str:
    rows = data.get("tasks") or []
    if not rows:
        return "暂无任务"
    out = []
    for task in rows:
        out.append(
            f"{task.get('task_id', '')}  {str(task.get('task_type', '')):<16} "
            f"{task.get('status', ''):<10}  {str(task.get('error') or '')[:80]}"
        )
    return "\n".join(out)


def _assets_text(data: dict[str, Any]) -> str:
    rows = data.get("assets") or []
    if not rows:
        return "暂无资产"
    out = []
    for asset in rows:
        out.append(
            f"{asset.get('asset_id', '')}  {str(asset.get('asset_type', '')):<24} "
            f"{str(asset.get('asset_key', ''))[:36]:<36} {asset.get('status', '')}"
        )
    return f"共 {data.get('count', len(rows))} 条资产\n" + "\n".join(out)


def _exports_text(data: dict[str, Any]) -> str:
    rows = data.get("exports") or []
    if not rows:
        return "暂无导出包"
    return "\n".join(
        f"{row.get('export_id', '')}  {str(row.get('mode', '')):<12} "
        f"{str(row.get('created_at', ''))[:19]}  {row.get('download_url', '')}"
        for row in rows
    )


# ------------------------------------------------------------------ commands
def cmd_books(args: argparse.Namespace) -> int:
    data = _request(args, "GET", "/books")
    if _want_json(args):
        _print_json(data)
    else:
        for row in data:
            print(
                f"{row.get('id', '-'):>4}  {str(row.get('title', ''))[:48]:<48} "
                f"{str(row.get('status', '')):<10} v{row.get('current_version', 0)}"
            )
    return EXIT_OK


def cmd_book(args: argparse.Namespace) -> int:
    data = _request(args, "GET", f"/books/{int(args.book)}")
    _emit(args, data, json.dumps(data, ensure_ascii=False, indent=2))
    return EXIT_OK


def cmd_upload(args: argparse.Namespace) -> int:
    path = Path(args.file).expanduser()
    title = args.title or path.stem
    fields = {"title": title, "author": args.author or "",
              "duplicate_action": args.duplicate_action or "reject"}
    if args.duplicate_book_id is not None:
        fields["duplicate_book_id"] = str(args.duplicate_book_id)
    data = _request(args, "POST", "/books/upload", multipart=(fields, path), timeout=getattr(args, "request_timeout", 120))
    if _want_json(args):
        _print_json(data)
    else:
        print(f"导入完成：book_id={data.get('book_id')} status={data.get('status')} "
              f"format={data.get('source_format')} created={data.get('created')}")
    return EXIT_OK


def cmd_status(args: argparse.Namespace) -> int:
    data = _request(args, "GET", f"/books/{int(args.book)}/analyze-all/status", timeout=getattr(args, "request_timeout", 120))
    _emit(args, data, _status_text(data))
    return EXIT_OK


def _parse_json_arg(value: str | None, name: str) -> dict[str, Any]:
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except Exception as exc:  # noqa: BLE001
        raise CliError(f"--{name} 不是合法 JSON：{exc}", EXIT_USAGE) from exc
    if not isinstance(parsed, dict):
        raise CliError(f"--{name} 必须是 JSON 对象", EXIT_USAGE)
    return parsed


def cmd_start(args: argparse.Namespace) -> int:
    mode = (args.mode or "full").strip().lower()
    payload: dict[str, Any] = {"config": _parse_json_arg(args.config, "config")}
    ranges = None
    if args.ranges:
        ranges = []
        for raw in args.ranges:
            if "-" in raw:
                left, right = raw.split("-", 1)
                ranges.append([int(left), int(right)])
            else:
                raise CliError(f"章节范围写法应为 start-end：{raw}", EXIT_USAGE)
        payload["ranges"] = ranges
    if mode == "full":
        path = f"/books/{int(args.book)}/analyze-all"
    elif mode == "fill":
        path = f"/books/{int(args.book)}/analyze-all/fill"
    elif mode == "pipeline":
        path = f"/books/{int(args.book)}/adaptive/pipeline"
        if args.steps:
            payload["steps"] = [s.strip().upper() for s in args.steps.split(",") if s.strip()]
    else:
        raise CliError("--mode 只能是 full / fill / pipeline", EXIT_USAGE)
    data = _request(args, "POST", path, payload, timeout=getattr(args, "request_timeout", 120))
    if _want_json(args):
        _print_json(data)
    else:
        print(json.dumps(data, ensure_ascii=False))
    return EXIT_OK


def _cmd_book_action(args: argparse.Namespace, action: str) -> int:
    data = _request(args, "POST", f"/books/{int(args.book)}/adaptive/{action}", {},
                    timeout=getattr(args, "request_timeout", 120))
    _emit(args, data, json.dumps(data, ensure_ascii=False))
    return EXIT_OK


def cmd_pause(args: argparse.Namespace) -> int:
    return _cmd_book_action(args, "pause")


def cmd_resume(args: argparse.Namespace) -> int:
    return _cmd_book_action(args, "resume")


def cmd_stop(args: argparse.Namespace) -> int:
    return _cmd_book_action(args, "stop")


def cmd_tasks(args: argparse.Namespace) -> int:
    query = {"limit": args.limit, "status": args.status, "task_type": args.task_type}
    data = _request(args, "GET", f"/books/{int(args.book)}/adaptive/tasks", query=query,
                    timeout=getattr(args, "request_timeout", 120))
    if args.include_result:
        _emit(args, data, json.dumps(data, ensure_ascii=False, indent=2))
    else:
        tasks = []
        for task in data.get("tasks") or []:
            tasks.append({k: v for k, v in task.items() if k != "result"})
        data = {**data, "tasks": tasks}
        _emit(args, data, _tasks_text(data))
    return EXIT_OK


def cmd_task(args: argparse.Namespace) -> int:
    data = _request(args, "GET", f"/books/{int(args.book)}/adaptive/tasks/{args.task_id}",
                    timeout=getattr(args, "request_timeout", 120))
    _emit(args, data, json.dumps(data, ensure_ascii=False, indent=2))
    return EXIT_OK


def _cmd_task_action(args: argparse.Namespace, action: str) -> int:
    data = _request(
        args, "POST", f"/books/{int(args.book)}/adaptive/tasks/{args.task_id}/{action}", {},
        timeout=getattr(args, "request_timeout", 120),
    )
    _emit(args, data, json.dumps(data, ensure_ascii=False))
    return EXIT_OK


def cmd_task_pause(args: argparse.Namespace) -> int:
    return _cmd_task_action(args, "pause")


def cmd_task_resume(args: argparse.Namespace) -> int:
    return _cmd_task_action(args, "resume")


def cmd_task_cancel(args: argparse.Namespace) -> int:
    return _cmd_task_action(args, "cancel")


def cmd_results(args: argparse.Namespace) -> int:
    data = _request(args, "GET", f"/books/{int(args.book)}/analyze-all/status", timeout=getattr(args, "request_timeout", 120))
    results = data.get("results") or {}
    section = (args.section or "all").strip().lower()
    if section == "all":
        data = results
    else:
        if section not in results:
            raise CliError(
                f"未知 section={section!r}；可用：all, {', '.join(results.keys())}", EXIT_USAGE
            )
        data = results[section]
    _print_json(data)
    return EXIT_OK


def cmd_assets(args: argparse.Namespace) -> int:
    query = {
        "limit": args.limit,
        "asset_type": args.asset_type,
        "status": args.status,
        "include_inactive": "true" if args.include_inactive else None,
    }
    data = _request(args, "GET", f"/books/{int(args.book)}/adaptive/assets", query=query,
                    timeout=getattr(args, "request_timeout", 120))
    if not args.with_content:
        data = {**data, "assets": [
            {k: v for k, v in asset.items() if k != "content"}
            for asset in data.get("assets") or []
        ]}
    _emit(args, data, _assets_text(data))
    return EXIT_OK


def cmd_asset(args: argparse.Namespace) -> int:
    data = _request(args, "GET", f"/books/{int(args.book)}/adaptive/assets/{args.asset_id}",
                    timeout=getattr(args, "request_timeout", 120))
    _print_json(data)
    return EXIT_OK


def cmd_outline(args: argparse.Namespace) -> int:
    payload = {
        "chapter_start": args.start,
        "chapter_end": args.end,
        "config": _parse_json_arg(args.config, "config"),
    }
    data = _request(args, "POST", f"/books/{int(args.book)}/adaptive/outline", payload,
                    timeout=getattr(args, "request_timeout", 120))
    _emit(args, data, json.dumps(data, ensure_ascii=False))
    return EXIT_OK


def cmd_outline_ranges(args: argparse.Namespace) -> int:
    data = _request(args, "GET", f"/books/{int(args.book)}/adaptive/outline-ranges",
                    timeout=getattr(args, "request_timeout", 120))
    _emit(args, data, json.dumps(data, ensure_ascii=False, indent=2))
    return EXIT_OK


def cmd_export(args: argparse.Namespace) -> int:
    payload = {"validate": not args.no_validate}
    if args.snapshot_id is not None:
        payload["snapshot_id"] = args.snapshot_id
    if args.since:
        payload["since"] = args.since
    data = _request(args, "POST", f"/books/{int(args.book)}/adaptive/export/{args.mode}",
                    payload, timeout=getattr(args, "request_timeout", 120))
    if _want_json(args):
        _print_json(data)
    else:
        print(f"导出完成：export_id={data.get('export_id')} mode={data.get('mode')}")
        print(f"zip={data.get('zip')} bytes={data.get('zip_bytes')}")
        validation = data.get("validation") or {}
        if validation:
            print(f"validation passed={validation.get('passed')} errors={validation.get('errors')}")
    return EXIT_OK


def cmd_exports(args: argparse.Namespace) -> int:
    data = _request(args, "GET", f"/books/{int(args.book)}/adaptive/exports", timeout=getattr(args, "request_timeout", 120))
    _emit(args, data, _exports_text(data))
    return EXIT_OK


def cmd_download(args: argparse.Namespace) -> int:
    path = (
        f"/books/{int(args.book)}/adaptive/exports/{args.export_id}/download"
        if args.export_id
        else args.url
    )
    if not path:
        raise CliError("需要 export_id 或 --url", EXIT_USAGE)
    data = _request(args, "GET", path, timeout=getattr(args, "request_timeout", 120), raw=True)
    out = Path(args.output) if args.output else Path(f"novel-rag-book-{args.book}-{args.export_id or 'export'}.zip")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(data)
    info = {"saved": str(out.resolve()), "bytes": len(data)}
    _emit(args, info, f"已下载：{info['saved']}（{info['bytes']} 字节）")
    return EXIT_OK


def cmd_wait(args: argparse.Namespace) -> int:
    interval = max(0.2, float(args.interval))
    deadline = time.monotonic() + float(args.wait_timeout)
    started = time.monotonic()
    saw_active = False
    while True:
        data = _request(args, "GET", f"/books/{int(args.book)}/analyze-all/status", timeout=30)
        active = bool(data.get("active")) or bool(data.get("pipeline")) or bool(data.get("running_tasks"))
        if active:
            saw_active = True
        if not active and (saw_active or time.monotonic() - started >= 2.0):
            if _want_json(args):
                _print_json(data)
            else:
                print(_status_text(data))
                print(f"任务已停止（用时 {time.monotonic() - started:.1f}s）")
            return EXIT_OK
        if time.monotonic() >= deadline:
            _emit(args, data, _status_text(data))
            raise CliError(f"等待超时（{args.wait_timeout}s），任务仍在运行", EXIT_CONFLICT)
        time.sleep(interval)


def _progress_text(data: dict[str, Any]) -> str:
    book = data.get("book") or {}
    lines = [
        f"书籍 #{book.get('id', '?')} {book.get('title', '')}  active={bool(data.get('active'))}",
    ]
    pipeline = data.get("pipeline") or {}
    if pipeline:
        prog = pipeline.get("progress") or {}
        lines.append(
            f"  流水线 {pipeline.get('task_id', '')[:8]} {pipeline.get('status')} "
            f"当前={prog.get('current_step', '-')} 完成={prog.get('done', '-')}/{prog.get('total', '-')}"
        )
    for step in data.get("steps") or []:
        lines.append(
            f"  {step.get('key', '?'):<16} {step.get('status', '?'):<10} {step.get('detail') or ''}"
        )
    for task in data.get("running_tasks") or data.get("tasks") or []:
        prog = task.get("progress") or {}
        if isinstance(prog, dict):
            bits = ", ".join(f"{k}={v}" for k, v in prog.items()
                             if k in ("phase", "chapters_done", "chapters_total",
                                      "batches_done", "batches_total", "scenes"))
        else:
            bits = str(prog)[:80]
        lines.append(
            f"  任务 {str(task.get('task_id', ''))[:8]} {task.get('task_type', ''):<18} "
            f"{task.get('status', ''):<10} {bits}"
        )
    return "\n".join(lines)


def cmd_progress(args: argparse.Namespace) -> int:
    """一次性看清一本书当前进度：阶段 + 活跃任务 + 逐章/逐批进度 + 最近进度日志。"""

    data = _request(args, "GET", f"/books/{int(args.book)}/analyze-all/status",
                    timeout=getattr(args, "request_timeout", 120))
    logs: dict[str, Any] = {"logs": []}
    if args.logs:
        logs = _request(args, "GET", "/adaptive/progress-logs",
                        query={"book_id": args.book, "limit": args.logs},
                        timeout=getattr(args, "request_timeout", 120))
    if _want_json(args):
        _print_json({"status": data, "logs": logs.get("logs") or []})
        return EXIT_OK
    print(_progress_text(data))
    if args.logs:
        rows = logs.get("logs") or []
        if rows:
            print(f"\n最近 {len(rows)} 条进度日志：")
            for row in reversed(rows):
                detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
                print(f"  {str(row.get('created_at', ''))[:19]}  {detail.get('task_type', ''):<18} {row.get('message', '')}")
        else:
            print("\n暂无进度日志")
    return EXIT_OK


def cmd_logs(args: argparse.Namespace) -> int:
    path = "/adaptive/progress-logs" if args.stage == "adaptive" else "/logs/recent"
    query = {"limit": args.limit}
    if args.book is not None:
        query["book_id"] = args.book
    if args.task_id and args.stage == "adaptive":
        query["task_id"] = args.task_id
    if args.level and args.stage != "adaptive":
        query["level"] = args.level
    if args.stage and args.stage != "adaptive":
        query["stage"] = args.stage
    data = _request(args, "GET", path, query=query, timeout=getattr(args, "request_timeout", 120))
    rows = data.get("logs") or []
    if _want_json(args):
        _print_json(data)
        return EXIT_OK
    if not rows:
        print("暂无日志")
        return EXIT_OK
    for row in rows:
        detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
        extra = ""
        if detail:
            keys = ("task_type", "model_id", "input_tokens", "output_tokens",
                    "elapsed_seconds", "chapters_done", "chapters_total",
                    "batches_done", "batches_total")
            extra = "  " + " ".join(f"{k}={detail[k]}" for k in keys if k in detail and detail[k] is not None)
        print(f"{str(row.get('created_at', ''))[:19]}  [{row.get('level', '')}] {row.get('stage', '')} "
              f"{row.get('message', '')}{extra}")
    return EXIT_OK


def cmd_usage(args: argparse.Namespace) -> int:
    query = {"group_by": args.group_by, "book_id": args.book, "task_type": args.task_type,
             "since_hours": args.since_hours}
    data = _request(args, "GET", "/adaptive/usage", query=query,
                    timeout=getattr(args, "request_timeout", 120))
    if _want_json(args):
        _print_json(data)
        return EXIT_OK
    totals = data.get("totals") or {}
    print(f"模型用量 · 分组={data.get('group_by')} · 调用 {totals.get('calls', 0)} 次 · "
          f"输入 {totals.get('input_tokens', 0)} tok · 输出 {totals.get('output_tokens', 0)} tok · "
          f"合计 {totals.get('total_tokens', 0)} tok · 耗时 {totals.get('elapsed_seconds', 0)}s · "
          f"缓存命中 {totals.get('cache_hits', 0)} · 失败 {totals.get('errors', 0)}")
    for row in data.get("rows") or []:
        print(f"  {str(row.get('key', '')):<28} calls={row.get('calls', 0):<5} "
              f"in={row.get('input_tokens', 0):<8} out={row.get('output_tokens', 0):<8} "
              f"total={row.get('total_tokens', 0):<9} {row.get('elapsed_seconds', 0)}s "
              f"cache={row.get('cache_hits', 0)} err={row.get('errors', 0)}")
    return EXIT_OK


def cmd_llm_calls(args: argparse.Namespace) -> int:
    query = {"limit": args.limit, "task_type": args.task_type, "task_id": args.task_id,
             "book_id": args.book}
    data = _request(args, "GET", "/adaptive/llm-calls", query=query,
                    timeout=getattr(args, "request_timeout", 120))
    if _want_json(args):
        _print_json(data)
        return EXIT_OK
    for row in data.get("calls") or []:
        print(f"{str(row.get('created_at', ''))[:19]}  {row.get('task_type', ''):<28} "
              f"in={row.get('input_tokens', 0):<7} out={row.get('output_tokens', 0):<7} "
              f"{row.get('elapsed_seconds', 0)}s  {row.get('validation_result', '')}")
    return EXIT_OK


def cmd_asset_export(args: argparse.Namespace) -> int:
    """把一本书的分析结果（资产 + 结果 + 状态）打成一个 JSON 数据包，方便写书项目直接读。"""

    book_id = int(args.book)
    seen: set[str] = set()
    assets: list[dict[str, Any]] = []
    page_limit = 500
    while True:
        query = {"limit": page_limit, "include_inactive": "true"}
        if args.asset_type:
            query["asset_type"] = args.asset_type
        data = _request(args, "GET", f"/books/{book_id}/adaptive/assets", query=query,
                        timeout=getattr(args, "request_timeout", 120))
        rows = data.get("assets") or []
        fresh = [a for a in rows if a.get("asset_id") not in seen]
        if not fresh:
            break
        for asset in fresh:
            asset_id = str(asset.get("asset_id"))
            seen.add(asset_id)
            try:
                detail = _request(args, "GET", f"/books/{book_id}/adaptive/assets/{asset_id}",
                                  timeout=getattr(args, "request_timeout", 120))
                asset_full = detail.get("asset") or detail
                asset_full["revisions"] = detail.get("revisions") or []
                asset_full["dependencies"] = detail.get("dependencies") or []
            except CliError:
                asset_full = asset
            if not args.with_content:
                asset_full.pop("content", None)
            assets.append(asset_full)
        if len(rows) < page_limit:
            break
    package: dict[str, Any] = {
        "book_id": book_id,
        "exported_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "asset_count": len(assets),
        "assets": assets,
    }
    if args.with_results:
        try:
            status = _request(args, "GET", f"/books/{book_id}/analyze-all/status",
                              timeout=getattr(args, "request_timeout", 120))
            package["status"] = status
        except CliError:
            pass
    out = Path(args.output) if args.output else Path(f"novel-rag-book-{book_id}-assets.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(package, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    info = {"saved": str(out.resolve()), "bytes": out.stat().st_size, "asset_count": len(assets)}
    _emit(args, info, f"已导出数据包：{info['saved']}（{info['asset_count']} 条资产，{info['bytes']} 字节）")
    return EXIT_OK


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--api-base", default=argparse.SUPPRESS,
                        help="Novel-RAG API 根地址（默认 http://127.0.0.1:8010/api/v1）")
    parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="输出 JSON")
    parser.add_argument("--request-timeout", type=float, default=argparse.SUPPRESS,
                        help="单次 API 请求超时秒数（默认 120）")



def _activities_text(data: dict[str, Any]) -> str:
    lines = [
        f"活跃任务：running={data.get('active_count', 0)} pending={data.get('pending_count', 0)} "
        f"paused={data.get('paused_count', 0)}"
    ]
    for task in data.get("tasks") or []:
        prog = task.get("progress") if isinstance(task.get("progress"), dict) else {}
        bits = ", ".join(f"{k}={v}" for k, v in prog.items() if v not in (None, ""))
        lines.append(
            f"  #{task.get('book_id')} {str(task.get('task_id') or '')[:8]} "
            f"{task.get('task_type', ''):<18} {task.get('status', ''):<10} {bits}"
        )
    return "\n".join(lines)


def cmd_activities(args: argparse.Namespace) -> int:
    query = {"logs": args.logs}
    data = _request(args, "GET", "/activities", query=query,
                    timeout=getattr(args, "request_timeout", 120))
    _emit(args, data, _activities_text(data))
    return EXIT_OK


def cmd_activity(args: argparse.Namespace) -> int:
    query = {"logs": args.logs}
    data = _request(args, "GET", f"/activities/books/{int(args.book)}", query=query,
                    timeout=getattr(args, "request_timeout", 120))
    _emit(args, data, json.dumps(data, ensure_ascii=False, indent=2))
    return EXIT_OK


def cmd_activity_stop(args: argparse.Namespace) -> int:
    data = _request(args, "POST",
                    f"/activities/books/{int(args.book)}/tasks/{args.task_id}/stop", {},
                    timeout=getattr(args, "request_timeout", 120))
    _emit(args, data, json.dumps(data, ensure_ascii=False))
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    _add_common(common)
    parser = argparse.ArgumentParser(prog="novelctl-http", description="Novel-RAG HTTP 控制 CLI")
    _add_common(parser)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("books", parents=[common], help="列出书籍")
    p.set_defaults(func=cmd_books)

    p = sub.add_parser("book", parents=[common], help="查看单本书详情")
    p.add_argument("book", type=int)
    p.set_defaults(func=cmd_book)

    p = sub.add_parser("upload", parents=[common], help="上传 txt/md/pdf/epub 并导入")
    p.add_argument("file")
    p.add_argument("--title")
    p.add_argument("--author", default="")
    p.add_argument("--duplicate-action", choices=["reject", "new_version"], default="reject")
    p.add_argument("--duplicate-book-id", type=int)
    p.set_defaults(func=cmd_upload)

    p = sub.add_parser("status", parents=[common], help="查看自适应拆书进度")
    p.add_argument("book", type=int)
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("start", parents=[common], help="启动拆书任务")
    p.add_argument("book", type=int)
    p.add_argument("--mode", choices=["full", "fill", "pipeline"], default="full")
    p.add_argument("--steps", help="pipeline 模式的步骤，逗号分隔")
    p.add_argument("--ranges", action="append", help="章节范围，可重复：1-50")
    p.add_argument("--config", help="配置 JSON")
    p.set_defaults(func=cmd_start)

    for name, fn, help_text in (
        ("pause", cmd_pause, "暂停整本书的任务"),
        ("resume", cmd_resume, "恢复整本书的任务"),
        ("stop", cmd_stop, "停止整本书的任务"),
    ):
        p = sub.add_parser(name, parents=[common], help=help_text)
        p.add_argument("book", type=int)
        p.set_defaults(func=fn)

    p = sub.add_parser("tasks", parents=[common], help="列出任务")
    p.add_argument("book", type=int)
    p.add_argument("--status")
    p.add_argument("--type", dest="task_type")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--include-result", action="store_true")
    p.set_defaults(func=cmd_tasks)

    p = sub.add_parser("task", parents=[common], help="查看单个任务")
    p.add_argument("book", type=int)
    p.add_argument("task_id")
    p.set_defaults(func=cmd_task)

    for name, fn, help_text in (
        ("task-pause", cmd_task_pause, "暂停单个任务"),
        ("task-resume", cmd_task_resume, "恢复单个任务"),
        ("task-cancel", cmd_task_cancel, "取消单个任务"),
    ):
        p = sub.add_parser(name, parents=[common], help=help_text)
        p.add_argument("book", type=int)
        p.add_argument("task_id")
        p.set_defaults(func=fn)

    p = sub.add_parser("results", parents=[common], help="获取拆书聚合结果（JSON）")
    p.add_argument("book", type=int)
    p.add_argument("--section", default="all",
                   help="all / overall_style / wenxi / xingxi / adaptive / exports")
    p.set_defaults(func=cmd_results)

    p = sub.add_parser("assets", parents=[common], help="列出拆书资产")
    p.add_argument("book", type=int)
    p.add_argument("--type", dest="asset_type")
    p.add_argument("--status")
    p.add_argument("--limit", type=int, default=200)
    p.add_argument("--with-content", action="store_true")
    p.add_argument("--include-inactive", action="store_true")
    p.set_defaults(func=cmd_assets)

    p = sub.add_parser("asset", parents=[common], help="读取单条资产完整内容")
    p.add_argument("book", type=int)
    p.add_argument("asset_id")
    p.set_defaults(func=cmd_asset)

    p = sub.add_parser("outline", parents=[common], help="启动指定范围细纲")
    p.add_argument("book", type=int)
    p.add_argument("--start", type=int, required=True)
    p.add_argument("--end", type=int, required=True)
    p.add_argument("--config")
    p.set_defaults(func=cmd_outline)

    p = sub.add_parser("outline-ranges", parents=[common], help="查看细纲范围")
    p.add_argument("book", type=int)
    p.set_defaults(func=cmd_outline_ranges)

    p = sub.add_parser("export", parents=[common], help="生成导出包")
    p.add_argument("book", type=int)
    p.add_argument("--mode", choices=["initial", "incremental", "correction"], default="initial")
    p.add_argument("--snapshot-id", type=int)
    p.add_argument("--since")
    p.add_argument("--no-validate", action="store_true")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("exports", parents=[common], help="列出导出包")
    p.add_argument("book", type=int)
    p.set_defaults(func=cmd_exports)

    p = sub.add_parser("download", parents=[common], help="下载导出包 zip")
    p.add_argument("book", type=int)
    p.add_argument("export_id", nargs="?")
    p.add_argument("--url")
    p.add_argument("-o", "--output")
    p.set_defaults(func=cmd_download)

    p = sub.add_parser("wait", parents=[common], help="等待当前书的任务全部结束")
    p.add_argument("book", type=int)
    p.add_argument("--interval", type=float, default=5.0)
    p.add_argument("--timeout", dest="wait_timeout", type=float, default=3600.0)
    p.set_defaults(func=cmd_wait)

    p = sub.add_parser("progress", parents=[common], help="一次性查看当前进度（阶段 + 活跃任务 + 进度日志）")
    p.add_argument("book", type=int)
    p.add_argument("--logs", type=int, default=20, help="附带最近 N 条进度日志")
    p.set_defaults(func=cmd_progress)

    p = sub.add_parser("logs", parents=[common], help="查看运行日志 / 自适应进度日志")
    p.add_argument("--book", type=int)
    p.add_argument("--stage", default="adaptive", help="adaptive（默认）或其它阶段名；all 为全局日志")
    p.add_argument("--task-id", help="只筛某个自适应任务")
    p.add_argument("--level", choices=["debug", "info", "warn", "error"])
    p.add_argument("--limit", type=int, default=100)
    p.set_defaults(func=cmd_logs)

    p = sub.add_parser("usage", parents=[common], help="模型用量统计（token / 耗时 / 缓存 / 失败）")
    p.add_argument("--group-by", choices=["task_type", "model", "day", "book"], default="task_type")
    p.add_argument("--book", type=int)
    p.add_argument("--task-type")
    p.add_argument("--since-hours", type=float)
    p.set_defaults(func=cmd_usage)

    p = sub.add_parser("llm-calls", parents=[common], help="最近模型调用明细")
    p.add_argument("--task-type")
    p.add_argument("--task-id")
    p.add_argument("--book", type=int)
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(func=cmd_llm_calls)

    p = sub.add_parser("asset-export", parents=[common], help="导出一本书的分析数据包（JSON）")
    p.add_argument("book", type=int)
    p.add_argument("--output", "-o")
    p.add_argument("--asset-type")
    p.add_argument("--with-content", action="store_true")
    p.add_argument("--no-results", dest="with_results", action="store_false")
    p.set_defaults(with_results=True, func=cmd_asset_export)
    p = sub.add_parser("activities", parents=[common], help="所有书当前正在跑的自适应任务")
    p.add_argument("--logs", type=int, default=5, help="附带最近 N 条进度日志")
    p.set_defaults(func=cmd_activities)

    p = sub.add_parser("activity", parents=[common], help="单本书当前在跑的任务与进度日志")
    p.add_argument("book", type=int)
    p.add_argument("--logs", type=int, default=50, help="附带最近 N 条进度日志")
    p.set_defaults(func=cmd_activity)

    p = sub.add_parser("activity-stop", parents=[common], help="停止一个正在运行的拆书任务")
    p.add_argument("book", type=int)
    p.add_argument("task_id")
    p.set_defaults(func=cmd_activity_stop)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except CliError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return exc.code
    except BrokenPipeError:
        return EXIT_OK
    except KeyboardInterrupt:
        print("已中断", file=sys.stderr)
        return EXIT_ERROR
    except Exception as exc:  # noqa: BLE001
        print(f"运行失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
