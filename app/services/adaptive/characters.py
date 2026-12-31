"""人物资料增量更新：主人物优先，复用事件卡，不要求全书精读。"""

from __future__ import annotations

import json
import re
from typing import Any, Callable

from app.services.adaptive.store import AdaptiveStore

_WS_RE = re.compile(r"\s+")


def _clean_name(name: str) -> str:
    return _WS_RE.sub(" ", str(name or "")).strip()[:40]


def select_major_characters(events: list[dict[str, Any]], config: dict[str, Any]) -> list[dict[str, Any]]:
    """按事件出现次数挑选主人物（确定性，不调用模型）。"""

    cfg = config.get("characters") or {}
    min_mentions = max(1, int(cfg.get("min_mentions", 2) or 2))
    max_chars = max(1, int(cfg.get("max_characters", 12) or 12))
    counts: dict[str, int] = {}
    chapters: dict[str, set[int]] = {}
    for event in events:
        names = event.get("characters") or []
        if isinstance(names, str):
            names = [names]
        for raw_name in names:
            name = _clean_name(raw_name)
            if not name:
                continue
            counts[name] = counts.get(name, 0) + 1
            chapters.setdefault(name, set()).add(int(event.get("chapter_number") or 0))
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    out: list[dict[str, Any]] = []
    for name, count in ranked:
        if count < min_mentions:
            continue
        out.append({
            "name": name, "mentions": count,
            "chapters": sorted(x for x in chapters.get(name, set()) if x > 0),
        })
        if len(out) >= max_chars:
            break
    return out


def _events_for_character(events: list[dict[str, Any]], name: str,
                          aliases: list[str] | None = None) -> list[dict[str, Any]]:
    names = {name, *(aliases or [])}
    names = {_clean_name(n) for n in names if _clean_name(n)}
    matched: list[dict[str, Any]] = []
    for event in events:
        chars = event.get("characters") or []
        if isinstance(chars, str):
            chars = [chars]
        char_set = {_clean_name(c) for c in chars}
        if char_set & names or any(n in str(event.get("summary") or "") for n in names):
            matched.append(event)
    return matched


def _compact_events(events: list[dict[str, Any]], limit: int = 40) -> str:
    compact = [{
        "chapter_number": e.get("chapter_number"),
        "summary": str(e.get("summary") or "")[:160],
        "characters": e.get("characters") or [],
        "cause": str(e.get("cause") or "")[:80],
        "result": str(e.get("result") or "")[:80],
        "state_changes": e.get("state_changes") or [],
    } for e in events[:limit]]
    return json.dumps(compact, ensure_ascii=False)[:5200]


def _normalize_profile(raw: dict[str, Any], *, name: str, events: list[dict[str, Any]],
                       store: AdaptiveStore, snapshot_id: int,
                       chapter_range: tuple[int, int] | None) -> dict[str, Any]:
    evidence_refs: list[dict[str, Any]] = []
    chapter_ids = [str(e.get("chapter_id") or "") for e in events if e.get("chapter_id")]
    for excerpt in (raw.get("evidence") or [])[:6]:
        if not isinstance(excerpt, str) or not excerpt.strip():
            continue
        match = None
        for cid in chapter_ids[:12]:
            match = store.verify_excerpt(snapshot_id, excerpt, chapter_id=cid)
            if match:
                break
        if match is None:
            match = store.verify_excerpt(snapshot_id, excerpt)
        if match:
            evidence_refs.append(match)
    rel_graph = []
    for item in (raw.get("relationship_graph") or [])[:8]:
        if not isinstance(item, dict):
            continue
        rel_graph.append({
            "target": _clean_name(item.get("target") or ""),
            "relation": str(item.get("relation") or "")[:40],
            "evidence": str(item.get("evidence") or "")[:80],
        })
    state_history = []
    for item in (raw.get("state_history") or [])[:8]:
        if isinstance(item, dict):
            state_history.append({
                "chapter_range": str(item.get("chapter_range") or "")[:40],
                "change": str(item.get("change") or "")[:100],
            })
    aliases = [_clean_name(a) for a in (raw.get("aliases") or []) if _clean_name(a)][:6]
    return {
        "name": name,
        "aliases": aliases,
        "identity": str(raw.get("identity") or "").strip()[:160],
        "personality": str(raw.get("personality") or "").strip()[:160],
        "motivation": str(raw.get("motivation") or "").strip()[:120],
        "relationship_graph": rel_graph,
        "narrative_function": str(raw.get("narrative_function") or "").strip()[:120],
        "confirmed_state": str(raw.get("confirmed_state") or "").strip()[:120],
        "state_history": state_history,
        "evidence_refs": evidence_refs,
        "uncertainty": [str(x).strip()[:80] for x in (raw.get("uncertainty") or []) if str(x).strip()][:6],
        "chapter_range": list(chapter_range) if chapter_range else None,
        "event_count": len(events),
    }


def _plot_skim_progress(store: AdaptiveStore, book_id: int,
                        snapshot_id: int | None = None) -> tuple[bool, int]:
    """读剧情略读（PLOT_SKIM）进度：返回 (是否已终结, 已略读章节数)。没有该任务时视为已终结。"""

    try:
        tasks = store.list_tasks(book_id, task_type="PLOT_SKIM", limit=10)
    except Exception:  # noqa: BLE001
        return True, 0
    if snapshot_id is not None:
        matching = [t for t in tasks if t.get("snapshot_id") in (None, snapshot_id)]
        tasks = matching or tasks
    for task in tasks:
        status = str(task.get("status") or "")
        if status not in ("completed", "failed", "cancelled"):
            progress = task.get("progress") or {}
            if isinstance(progress, str):
                try:
                    progress = json.loads(progress)
                except Exception:  # noqa: BLE001
                    progress = {}
            try:
                skimmed = int((progress or {}).get("chapters_skimmed") or 0)
            except (TypeError, ValueError):
                skimmed = 0
            return False, skimmed
    return True, 0


def run_character_update(
    *, store: AdaptiveStore, llm: Any, book_id: int, snapshot_id: int,
    task: dict[str, Any], config: dict[str, Any],
    chapter_start: int | None = None, chapter_end: int | None = None,
    names: list[str] | None = None,
    should_continue: Callable[[], bool] | None = None,
    follow_plot: bool = False,
) -> dict[str, Any]:
    """增量更新主人物资料（每个角色一个稳定资产，可断点续跑）。

    follow_plot=True：不等整本剧情略读跑完，跟着它一批批走（只处理已略读完的章节），
    这一轮处理完若略读还在跑，任务回到 pending 等下一批。
    """

    snapshot = store.get_snapshot(snapshot_id) or {}
    source_hash = str(snapshot.get("source_hash") or "")
    cfg = config.get("characters") or {}
    cursor = dict(task.get("resume_cursor") or {})
    processed_through = int(cursor.get("processed_through") or 0)
    plot_done = True
    plot_skimmed = 0
    pass_through: int | None = None
    if follow_plot:
        plot_done, plot_skimmed = _plot_skim_progress(store, book_id, snapshot_id)
        if not plot_done:
            # 跟着剧情略读走：只处理已经略读完的章节；没有新章节就交回队列等下一批
            upper = plot_skimmed if chapter_end is None else min(int(chapter_end), plot_skimmed)
            if upper <= processed_through:
                store.update_task(
                    task["task_id"], status="pending",
                    progress={"phase": "characters_wait_plot", "chapters_skimmed": plot_skimmed,
                              "processed_through": processed_through},
                )
                return {"requeue": True, "reason": "wait_plot_skim",
                        "chapters_skimmed": plot_skimmed,
                        "processed_through": processed_through}
            chapter_start = processed_through + 1
            chapter_end = upper
            pass_through = int(upper)
        elif processed_through > 0:
            # 剧情略读已结束：只补还没处理过的章节（上一批没赶上的尾巴）
            chapter_start = processed_through + 1
            pass_through = int(chapter_end) if chapter_end else None
    events = store.list_events(book_id, chapter_start=chapter_start, chapter_end=chapter_end,
                               limit=5000)
    targets: list[dict[str, Any]] = list(cursor.get("targets") or [])
    if not targets:
        if names:
            targets = [{"name": _clean_name(n), "mentions": 0} for n in names if _clean_name(n)]
        elif follow_plot:
            # 窗口只有新几章时可能漏人：按「累计到当前章节」的事件挑目标人物
            cumulative = store.list_events(book_id, chapter_start=1, chapter_end=chapter_end, limit=5000)
            targets = select_major_characters(cumulative or events, config)
        else:
            targets = select_major_characters(events, config)
        if cfg.get("major_characters_only", True) and not names:
            targets = targets[: int(cfg.get("max_characters", 12) or 12)]
    if not targets:
        if follow_plot and not plot_done:
            # 已略读的章节还太少（挑不出达到门槛的人物）：回队列等下一批
            store.update_task(
                task["task_id"], status="pending",
                progress={"phase": "characters_wait_plot", "chapters_skimmed": plot_skimmed,
                          "processed_through": processed_through},
            )
            return {"requeue": True, "reason": "no_character_events_yet",
                    "chapters_skimmed": plot_skimmed,
                    "processed_through": processed_through}
        summary = {
            "charactersUpdated": 0, "names": [],
            "note": "事件库为空或没有达到出现次数门槛的人物；请先执行剧情略读",
        }
        store.update_task(task["task_id"], status="completed", result=summary, finished=True)
        return summary

    done: dict[str, Any] = dict(cursor.get("done") or {})
    failures: list[dict[str, Any]] = list(cursor.get("failures") or [])
    range_label = (
        f"第{chapter_start or 1}—{chapter_end}章" if chapter_start or chapter_end
        else "当前已略读范围"
    )
    updated = 0
    for target in targets:
        if should_continue is not None and not should_continue():
            break
        name = str(target.get("name") or "")
        if not name:
            continue
        record = done.get(name)
        if record is not None:
            if not follow_plot:
                continue
            if pass_through is None:
                continue
            if int((record or {}).get("through") or 0) >= pass_through:
                continue
        existing_asset = next(
            (a for a in store.list_assets(book_id, asset_type="character_profile")
             if (a.get("content") or {}).get("name") == name or a.get("asset_key") == name),
            None,
        )
        existing_content = (existing_asset or {}).get("content") or {}
        aliases = list(existing_content.get("aliases") or [])
        related = _events_for_character(events, name, aliases)
        if not related and existing_asset is None:
            done[name] = {"skipped": True, "reason": "no_events"}
            continue
        try:
            raw = llm.ask_json(
                "CHARACTER_INCREMENTAL_UPDATE",
                variables={
                    "character_name": name,
                    "existing_profile": json.dumps(existing_content, ensure_ascii=False)[:3200]
                    if existing_content else "{}",
                    "events": _compact_events(related),
                    "chapter_range": range_label,
                },
                input_range=f"char:{name}:{chapter_start or 1}-{chapter_end or 'latest'}",
            )
        except Exception as exc:  # noqa: BLE001
            failures.append({"name": name, "error": str(exc)[:140]})
            continue
        profile = _normalize_profile(
            raw, name=name, events=related, store=store, snapshot_id=snapshot_id,
            chapter_range=(int(chapter_start or 1), int(chapter_end or 0) or None),
        )
        # 合并旧资料的 state_history / aliases（增量而非覆盖）
        if existing_content:
            old_hist = existing_content.get("state_history") or []
            merged_hist = old_hist + [h for h in profile["state_history"] if h not in old_hist]
            profile["state_history"] = merged_hist[-12:]
            profile["aliases"] = list(dict.fromkeys(aliases + profile["aliases"]))[:8]
        status = "supported" if profile["evidence_refs"] else "provisional"
        res = store.upsert_asset(
            book_id=book_id, snapshot_id=snapshot_id, asset_type="character_profile",
            key=name, title=f"人物 {name}", content=profile,
            scope={"kind": "range",
                   "chapters": [int(chapter_start or 1), int(chapter_end or 0) or None]},
            confidence="medium" if profile["evidence_refs"] else "low", status=status,
            evidence_refs=profile["evidence_refs"], revision_reason=f"人物增量更新 {range_label}",
            source_hash=source_hash,
        )
        done[name] = {
            "asset_id": res["asset_id"], "revision": res["revision"],
            "changed": bool(res.get("changed")), "events": len(related),
            "through": int(chapter_end or 0),
        }
        if res.get("changed"):
            updated += 1
        store.update_task(task["task_id"], resume_cursor={
            "targets": targets, "done": done, "failures": failures,
        }, progress={"phase": "characters", "done": len(done), "total": len(targets)})

    if should_continue is not None and not should_continue():
        store.update_task(task["task_id"], status="paused")
        return {"paused": True, "done": len(done), "total": len(targets)}

    if follow_plot and not plot_done:
        # 剧情略读还在往后跑：把人物更新交回队列，下一批略读出来后再更新一次
        store.update_task(
            task["task_id"], status="pending",
            progress={"phase": "characters", "done": len(done), "total": len(targets),
                      "processed_through": int(chapter_end or 0),
                      "plot_chapters_skimmed": plot_skimmed},
            resume_cursor={"targets": targets, "done": done, "failures": failures,
                           "processed_through": int(chapter_end or 0)},
        )
        return {"requeue": True, "reason": "more_plot_chapters",
                "characters_updated": updated, "processed_through": int(chapter_end or 0),
                "plot_chapters_skimmed": plot_skimmed}

    summary = {
        "charactersUpdated": updated,
        "charactersProcessed": len(done),
        "names": [t["name"] for t in targets],
        "failures": failures,
        "eventsAvailable": len(events),
    }
    store.update_task(task["task_id"], status="completed", result=summary, finished=True,
                      resume_cursor={"targets": targets, "done": done, "failures": failures,
                                     "processed_through": int(chapter_end or 0)})
    return summary
