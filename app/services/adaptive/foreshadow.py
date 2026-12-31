"""伏笔账本（FORESHADOW_TRACK）：把章节细纲里的 important_setup 汇总成一份可查的伏笔 / 回收账本。

只读 chapter_outline 资产，不写事件卡、不改其它资产；产出是一个 foreshadow_ledger 资产（每本一份）。
"""

from __future__ import annotations

import json
from typing import Any, Callable

from app.services import run_log


def _as_dict(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except Exception:  # noqa: BLE001
            return None
    return value


def collect_setups(store: Any, book_id: int, *, limit: int = 2000) -> list[dict[str, Any]]:
    """从 chapter_outline 资产里取出 important_setup 列表（含章节号）。"""

    assets = store.list_assets(book_id, asset_type="chapter_outline", limit=limit)
    setups: list[dict[str, Any]] = []
    for asset in assets:
        content = _as_dict(asset.get("content")) or {}
        if not isinstance(content, dict):
            continue
        number = content.get("chapter_number")
        if number in (None, ""):
            number = asset.get("asset_key") or ""
        for item in (content.get("important_setup") or []):
            text = str(item or "").strip()
            if not text:
                continue
            setups.append({
                "chapter_number": number,
                "setup": text,
                "chapter_title": str(content.get("chapter_title") or ""),
            })
    return setups


def run_foreshadow_track(
    *, store: Any, llm: Any, book_id: int, snapshot_id: int | None, task: dict[str, Any],
    config: dict[str, Any], chapter_start: int | None = None, chapter_end: int | None = None,
    should_continue: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """把一个书的 important_setup 汇总成伏笔账本（FORESHADOW_TRACK）。"""

    setups = collect_setups(store, book_id)
    if chapter_start is not None or chapter_end is not None:
        lo = int(chapter_start or 1)
        hi = int(chapter_end or 10 ** 9)

        def _num(item: dict[str, Any]) -> int:
            try:
                return int(str(item.get("chapter_number") or 0) or 0)
            except (TypeError, ValueError):
                return 0

        setups = [s for s in setups if lo <= _num(s) <= hi]

    existing: dict[str, Any] = {}
    ledger_assets = store.list_assets(book_id, asset_type="foreshadow_ledger", limit=5)
    if ledger_assets:
        content = _as_dict(ledger_assets[0].get("content")) or {}
        if isinstance(content, dict):
            existing = content

    if not setups and not existing:
        return {"skipped": True, "reason": "没有 chapter_outline 的 important_setup，也没有已有账本"}

    if should_continue is not None and not should_continue():
        store.update_task(task["task_id"], status="paused")
        return {"paused": True}

    chapters_text = json.dumps(setups, ensure_ascii=False)[:12000]
    ledger_text = json.dumps(existing, ensure_ascii=False)[:6000]
    raw = llm.ask_json(
        "FORESHADOW_TRACK",
        variables={"existing_ledger": ledger_text, "chapters": chapters_text},
        input_range=f"foreshadow_{len(setups)}",
    )

    entries = [e for e in (raw.get("entries") or []) if isinstance(e, dict)]
    ledger = {
        "entries": entries,
        "summary": str(raw.get("summary") or ""),
        "uncertainties": list(raw.get("uncertainties") or []),
        "source_setups": len(setups),
        "open_count": sum(1 for e in entries if str(e.get("status") or "") == "open"),
    }
    evidence_refs = [
        {"kind": "foreshadow", "chapter": e.get("chapter_number"), "evidence": e.get("evidence")}
        for e in entries[:20]
    ]
    res = store.upsert_asset(
        book_id=book_id, snapshot_id=snapshot_id, asset_type="foreshadow_ledger",
        key="book", title="伏笔账本（埋设 / 回收）",
        content=ledger, scope={"kind": "book"},
        confidence="medium", status="provisional", evidence_refs=evidence_refs,
        revision_reason="伏笔账本（from chapter_outline important_setup）",
    )
    store.update_task(task["task_id"], status="completed",
                      result={"entries": len(entries), "open": ledger["open_count"],
                              "asset_id": res.get("asset_id")},
                      finished=True)
    try:
        run_log.progress(
            "adaptive", f"[FORESHADOW_TRACK] 伏笔账本 {len(entries)} 条（open {ledger['open_count']}）",
            book_id=book_id, task_id=str(task.get("task_id") or ""),
            task_type="FORESHADOW_TRACK", phase="completed",
        )
    except Exception:  # noqa: BLE001
        pass
    return {"entries": len(entries), "asset_id": res.get("asset_id"), "ledger": ledger}
