"""一键全分析 + 智能补齐 + 全库一键全分析 + 成果聚合（/api/v1/books/{book_id}/analyze-all）。

面向前端四个功能页的后端胶水层：
- 一键全分析：启动默认完整自适应流水线（含成人场景 + 文戏/性爱戏两类写法细读）；
- 智能补齐：只检查并启动缺失/没分析好的步骤（按资产是否存在 + 任务状态判断）；
- 全库一键全分析：/library/analyze-all 对资料库所有书（不含「待删」）逐本检查，缺哪步补哪步；
- 成果聚合：剧情内容只有两大类 —— 文戏（除性爱外的剧情推动）与性爱戏（性爱场景/色情镜头），
  性爱戏下同时挂写法专项（xingxi craft）与场景索引（adult_scene 资产）。
不改变旧接口；所有真实分析仍由 app/services/adaptive/* 执行，证据与资产版本沿用通用体系。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

from sqlalchemy import text

from app.prompts.adaptive import v1 as prompt_v1

from fastapi import APIRouter, Body, Depends, HTTPException
from app.api.dependencies import get_app_settings
from app.api.routes import adaptive as adaptive_routes
from app.config import Settings
from app.services.adaptive import (
    adult_scene as adult_scene_mod,
    consistency as consistency_mod,
    content_index as content_index_mod,
    craft_scene as craft_scene_mod,
    export_pkg as export_pkg_mod,
    runner as runner_mod,
    tags as tags_mod,
)

router = APIRouter(tags=["oneclick"])
_log = logging.getLogger(__name__)
_FINALIZE_LOCK = threading.Lock()
_FINALIZING: set[int] = set()

# (step, label, task_type, description)
_STEP_DEFS: tuple[tuple[str, str, str, str], ...] = (
    ("PREPROCESS", "原文切章", "PREPROCESS", "切章/段落/行号/偏移索引"),
    ("AGE_ANCHOR", "年龄锚定器", "AGE_ANCHOR", "年龄锚定：未成年/模糊岁数改写为成年（全文段落级 + 本地模型）"),
    ("PRE_CLEAN", "预处理", "PRE_CLEAN", "本地千问扫描广告 + 自动切章"),
    ("STYLE_SAMPLE", "整体文风", "STYLE_SAMPLE", "文风特征与风格画像"),
    ("PLOT_SKIM", "剧情事件", "PLOT_SKIM", "剧情略读与事件卡"),
    ("STAGE_SUMMARY", "阶段汇总", "STAGE_SUMMARY", "阶段剧情脉络"),
    ("GLOBAL_OUTLINE", "全书粗纲", "GLOBAL_OUTLINE", "主线/设定/人物/冲突粗纲"),
    ("CHARACTER_UPDATE", "人物资料", "CHARACTER_UPDATE", "人物身份、动机、关系"),
    ("OUTLINE_RANGE", "分章细纲", "OUTLINE_RANGE", "默认范围逐章简明细纲"),
    ("ADULT_SCENE", "性爱戏·场景索引", "ADULT_SCENE", "成人场景识别/分类/模式/写作特征（性爱戏的场景索引）"),
    ("CRAFT_SCENE", "文戏/性爱戏·写法", "CRAFT_SCENE", "文戏（剧情/连接/转场）写法 + 性爱戏（性爱场景/色情镜头）写法细读"),
)
_STEP_BY_KEY = {row[0]: row for row in _STEP_DEFS}
_STATUS_WORDS = {
    "done": "已完成", "running": "进行中", "pending": "排队中", "paused": "已暂停",
    "failed": "失败", "missing": "未生成", "partial": "未完成",
}


def _parse(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, (dict, list, int, float, bool)):
        return value
    try:
        return json.loads(value)
    except Exception:  # noqa: BLE001
        return default


def _store() -> Any:
    return adaptive_routes.get_store()


def _require_book(store: Any, book_id: int) -> dict[str, Any]:
    try:
        return runner_mod.book_row(store, book_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


def _assets_by_type(store: Any, book_id: int, snapshot_id: int | None) -> dict[str, list[dict[str, Any]]]:
    assets = store.list_assets(book_id, limit=5000)
    out: dict[str, list[dict[str, Any]]] = {}
    for asset in assets:
        if snapshot_id is not None and asset.get("snapshot_id") not in (None, snapshot_id):
            continue
        if str(asset.get("status") or "") in ("invalidated", "superseded"):
            continue
        out.setdefault(str(asset.get("asset_type") or ""), []).append(asset)
    for rows in out.values():
        rows.sort(key=lambda a: (str(a.get("updated_at") or ""), int(a.get("revision") or 0)), reverse=True)
    return out


def _asset_view(asset: dict[str, Any] | None) -> dict[str, Any] | None:
    if not asset:
        return None
    return {
        "asset_id": asset.get("asset_id"),
        "revision": asset.get("revision"),
        "asset_type": asset.get("asset_type"),
        "title": asset.get("title"),
        "status": asset.get("status"),
        "confidence": asset.get("confidence"),
        "scope": _parse(asset.get("scope"), {}),
        "content": _parse(asset.get("content"), {}),
        "evidence_refs": _parse(asset.get("evidence_refs"), []),
        "updated_at": str(asset.get("updated_at") or ""),
    }


def _contents(assets: list[dict[str, Any]] | None, limit: int = 500) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for asset in (assets or [])[:limit]:
        content = _parse(asset.get("content"), {})
        if isinstance(content, dict):
            item = dict(content)
        else:
            item = {"value": content}
        item["_asset_id"] = asset.get("asset_id")
        item["_revision"] = asset.get("revision")
        item["_status"] = asset.get("status")
        item["_confidence"] = asset.get("confidence")
        item["_evidence_refs"] = _parse(asset.get("evidence_refs"), [])
        out.append(item)
    return out


def _snapshot_meta(snapshot: dict[str, Any] | None) -> dict[str, Any]:
    meta = (snapshot or {}).get("meta")
    if isinstance(meta, str):
        meta = _parse(meta, {})
    return meta if isinstance(meta, dict) else {}


def _tags_for(store: Any, book_id: int) -> list[str]:
    try:
        return tags_mod.tags_for_book(store, book_id)
    except Exception:  # noqa: BLE001
        return []


def _export_path_ok(row: dict[str, Any] | None) -> bool:
    if not row:
        return False
    raw = str(row.get("path") or "").strip()
    if not raw:
        return False
    try:
        return Path(raw).is_file()
    except Exception:  # noqa: BLE001
        return False


def _latest_valid_export(store: Any, book_id: int) -> dict[str, Any] | None:
    try:
        rows = store.list_exports(book_id, limit=50)
    except Exception:  # noqa: BLE001
        return None
    for row in rows:
        if _export_path_ok(row):
            return row
    return None


def _export_info(store: Any, book_id: int) -> dict[str, Any]:
    """导出包是否算「完成」：数据库有记录且磁盘文件还在（退出码不算数）。"""
    row = _latest_valid_export(store, book_id)
    if not row:
        return {"done": False, "export_id": None, "mode": None, "path": "",
                "created_at": "", "download_url": None}
    eid = str(row.get("export_id") or "")
    return {
        "done": True, "export_id": eid, "mode": str(row.get("mode") or ""),
        "path": str(row.get("path") or ""), "created_at": str(row.get("created_at") or ""),
        "download_url": f"/api/v1/books/{book_id}/adaptive/exports/{eid}/download",
        "created_ts": _parse_export_ts(row.get("created_at")),
    }


def _is_finalizing(book_id: int) -> bool:
    with _FINALIZE_LOCK:
        return int(book_id) in _FINALIZING


def _parse_export_ts(value: Any) -> float:
    import datetime as _dt
    if value is None or value == "":
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, _dt.datetime):
        dt = value
    else:
        try:
            dt = _dt.datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except Exception:  # noqa: BLE001
            return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_dt.timezone.utc)
    return dt.timestamp()


def _step_done(key: str, snapshot: dict[str, Any] | None, by_type: dict[str, list[dict[str, Any]]]) -> bool:
    if key == "PREPROCESS":
        return snapshot is not None
    if key == "AGE_ANCHOR":
        return bool((_snapshot_meta(snapshot).get("age_anchor") or {}).get("done"))
    if key == "PRE_CLEAN":
        return bool((_snapshot_meta(snapshot).get("pre_clean") or {}).get("done"))
    if key == "STYLE_SAMPLE":
        return bool(by_type.get("style_profile") or by_type.get("style_feature"))
    if key == "PLOT_SKIM":
        return bool(by_type.get("event_card"))
    if key == "STAGE_SUMMARY":
        return bool(by_type.get("stage_summary"))
    if key == "GLOBAL_OUTLINE":
        return bool(by_type.get("global_outline"))
    if key == "CHARACTER_UPDATE":
        return bool(by_type.get("character_profile"))
    if key == "OUTLINE_RANGE":
        return bool(by_type.get("chapter_outline"))
    if key == "ADULT_SCENE":
        return bool(by_type.get("adult_scene_distribution") or by_type.get("adult_scene_style_profile"))
    if key == "CRAFT_SCENE":
        return bool(by_type.get("wenxi_profile") and by_type.get("xingxi_profile"))
    return False



_META_KEY = {"AGE_ANCHOR": "age_anchor", "PRE_CLEAN": "pre_clean"}


def _meta_done_any_snapshot(store: Any, book_id: int, key: str) -> bool:
    """AGE_ANCHOR / PRE_CLEAN 是文本改写步骤：做过一次（任一快照里有 done）就算完成，
    不能因为后面的步骤又生成了新快照就把它判成未做（否则一键分析/补齐会一直重来）。"""
    meta_key = _META_KEY.get(key, key)
    try:
        with store.engine.connect() as conn:
            rows = conn.execute(
                text("select meta -> :k as block from ar_snapshots where book_id = :b order by id desc"),
                {"k": meta_key, "b": book_id},
            ).mappings()
            for row in rows:
                block = _parse(row.get("block"), {})
                if isinstance(block, dict) and block.get("done"):
                    return True
    except Exception:  # noqa: BLE001
        return False
    return False


_CHAPTER_COVERAGE_ASSETS: dict[str, tuple[str, ...]] = {
    "STYLE_SAMPLE": ("style_feature",),
    "PLOT_SKIM": ("event_card",),
    "CHARACTER_UPDATE": ("character_profile",),
    "OUTLINE_RANGE": ("chapter_outline",),
    "ADULT_SCENE": ("adult_scene_index",),
    "CRAFT_SCENE": ("wenxi_chapter", "xingxi_chapter"),
}
_FILLABLE_CHAPTER_STEPS = ("STYLE_SAMPLE", "PLOT_SKIM", "OUTLINE_RANGE", "ADULT_SCENE", "CRAFT_SCENE")
# 判定「步骤完成」必须以章节覆盖率为准的步骤（不能只看有没有产出过一条资产）
_CHAPTER_DONE_STEPS = _FILLABLE_CHAPTER_STEPS


def _chapter_gap(store: Any, book_id: int, snapshot: dict[str, Any] | None) -> dict[str, Any]:
    """切章完整性：优先读当前快照 meta.chapter_gap；老快照没有记录时与上一张快照比章节号。"""

    meta = _snapshot_meta(snapshot)
    gap = meta.get("chapter_gap")
    if isinstance(gap, dict) and "ok" in gap:
        return {"ok": bool(gap.get("ok")),
                "lost_chapter_numbers": [int(x) for x in (gap.get("lost_chapter_numbers") or [])],
                "source": "snapshot_meta"}
    sid = int(snapshot["id"]) if snapshot else None
    if sid is None:
        return {"ok": True, "lost_chapter_numbers": [], "source": "no_snapshot"}
    try:
        with store.engine.connect() as conn:
            rows = conn.execute(
                text("select id from ar_snapshots where book_id = :b order by id desc"),
                {"b": book_id},
            ).mappings().all()
    except Exception:  # noqa: BLE001
        return {"ok": True, "lost_chapter_numbers": [], "source": "error"}
    ids = [int(r["id"]) for r in rows]
    if sid not in ids or ids.index(sid) + 1 >= len(ids):
        return {"ok": True, "lost_chapter_numbers": [], "source": "no_prev_snapshot"}
    prev_id = ids[ids.index(sid) + 1]
    try:
        cur = {int(c["chapter_number"]) for c in store.list_chapters(sid)}
        old = {int(c["chapter_number"]) for c in store.list_chapters(prev_id)}
    except Exception:  # noqa: BLE001
        return {"ok": True, "lost_chapter_numbers": [], "source": "error"}
    lost = sorted(old - cur)
    return {"ok": not lost, "lost_chapter_numbers": lost, "prev_snapshot_id": prev_id,
            "prev_chapters": len(old), "chapters": len(cur), "source": "prev_snapshot"}


def _chapter_id_map(store: Any, snapshot_id: Any, cache: dict[Any, dict[str, int]]) -> dict[str, int]:
    """章节 id → 章号（按资产自己那张快照映射，避免快照间 id 错位）。"""

    if snapshot_id in cache:
        return cache[snapshot_id]
    mapping: dict[str, int] = {}
    try:
        for c in store.list_chapters(int(snapshot_id)):
            mapping[str(c["chapter_id"])] = int(c["chapter_number"])
    except Exception:  # noqa: BLE001
        mapping = {}
    cache[snapshot_id] = mapping
    return mapping


def _numbers_from_range(value: Any) -> set[int]:
    """[lo, hi] / {"lo": x, "hi": y} 一类的章节范围。"""

    out: set[int] = set()
    if isinstance(value, (list, tuple)) and len(value) == 2:
        try:
            lo, hi = int(value[0]), int(value[1])
        except (TypeError, ValueError):
            return out
        if 0 < lo <= hi <= 100000:
            out.update(range(lo, hi + 1))
    elif isinstance(value, dict):
        try:
            lo, hi = int(value.get("lo") or value.get("start") or 0), int(value.get("hi") or value.get("end") or 0)
        except (TypeError, ValueError):
            return out
        if 0 < lo <= hi <= 100000:
            out.update(range(lo, hi + 1))
    return out


def _chapter_number_list(value: Any) -> set[int]:
    """scope.chapters 这类「章节号列表」：接受整数、数字字符串、子列表或范围对象。"""

    out: set[int] = set()
    if isinstance(value, dict):
        return _numbers_from_range(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        n = int(value)
        if 0 < n <= 100000:
            out.add(n)
        return out
    if isinstance(value, str):
        try:
            n = int(value.strip())
        except (TypeError, ValueError):
            return out
        if 0 < n <= 100000:
            out.add(n)
        return out
    if isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                out |= _numbers_from_range(item)
            else:
                out |= _chapter_number_list(item)
    return out


def _chapter_step_covered(store: Any, assets: list[dict[str, Any]] | None,
                          all_numbers: set[int]) -> set[int]:
    """把不同资产里的章节引用都折算成章号：chapter_number / chapter_range / events / evidence.chapter_id / scope.chapters。"""

    covered: set[int] = set()
    id_maps: dict[Any, dict[str, int]] = {}
    for asset in assets or []:
        content = _parse(asset.get("content"), {})
        scope = _parse(asset.get("scope"), {})
        sid = asset.get("snapshot_id")
        found: set[int] = set()
        if isinstance(content, dict):
            try:
                found.add(int(content.get("chapter_number")))
            except (TypeError, ValueError):
                pass
            cid = content.get("chapter_id")
            if cid:
                found.add(_chapter_id_map(store, sid, id_maps).get(str(cid), 0))
            found |= _numbers_from_range(content.get("chapter_range"))
            for ev in content.get("events") or []:
                if not isinstance(ev, dict):
                    continue
                try:
                    found.add(int(ev.get("chapter_number")))
                except (TypeError, ValueError):
                    pass
            for ev in content.get("evidence") or []:
                if not isinstance(ev, dict):
                    continue
                cid = ev.get("chapter_id")
                if cid:
                    found.add(_chapter_id_map(store, sid, id_maps).get(str(cid), 0))
        if isinstance(scope, dict):
            found |= _chapter_number_list(scope.get("chapters"))
            found |= _numbers_from_range(scope.get("chapter_range"))
            cids = scope.get("chapter_ids")
            if isinstance(cids, (list, tuple)):
                for cid in cids:
                    if cid:
                        found.add(_chapter_id_map(store, sid, id_maps).get(str(cid), 0))
            try:
                found.add(int(scope.get("chapter_number")))
            except (TypeError, ValueError):
                pass
        found.discard(0)
        covered |= (found & all_numbers)
    return covered


def chapter_coverage(store: Any, book_id: int) -> dict[str, Any]:
    """覆盖率判定（按 chapter_id 精确到每一章）：章号重复（合集）时不再把多章算成一章。

    覆盖来源：当前快照状态/资产（与导出包口径一致；旧快照成果不计入，避免「覆盖率满格但导出为空」）。
    不使用资产 scope.chapters 的宽范围（如细纲资产的 [1,30]）冒充逐章覆盖。
    """

    snapshot = store.latest_snapshot(book_id)
    sid = int(snapshot["id"]) if snapshot else None
    chapters = store.list_chapters(sid) if sid else []
    cur_by_id = {str(c["chapter_id"]): c for c in chapters}
    cur_by_hash: dict[str, list[str]] = {}
    cur_nums: dict[int, list[str]] = {}
    for c in chapters:
        h = str(c.get("chapter_hash") or "")
        if h:
            cur_by_hash.setdefault(h, []).append(str(c["chapter_id"]))
        cur_nums.setdefault(int(c["chapter_number"]), []).append(str(c["chapter_id"]))
    snap_cache: dict[int, dict[str, dict[str, Any]]] = {}

    def _cmap(s_id: Any) -> dict[str, dict[str, Any]]:
        try:
            s_int = int(s_id)
        except (TypeError, ValueError):
            return {}
        if s_int not in snap_cache:
            try:
                rows = store.list_chapters(s_int)
            except Exception:  # noqa: BLE001
                rows = []
            snap_cache[s_int] = {str(c["chapter_id"]): c for c in rows}
        return snap_cache[s_int]

    def _map_ids(ref_sid: Any, ids: Any) -> set[str]:
        out: set[str] = set()
        try:
            ref_i = int(ref_sid) if ref_sid is not None else None
        except (TypeError, ValueError):
            ref_i = None
        if ref_i is not None and ref_i != sid:
            # 旧快照的成果不进当前快照覆盖：导出包只收当前快照资产
            return out
        for cid in ids or []:
            cid = str(cid)
            if cid in cur_by_id:
                out.add(cid)
        return out

    def _asset_refs(asset: dict[str, Any]) -> set[str]:
        content = _parse(asset.get("content"), {})
        ids: list[str] = []
        if isinstance(content, dict):
            if content.get("chapter_id"):
                ids.append(str(content["chapter_id"]))
            for key in ("events", "evidence"):
                for item in content.get(key) or []:
                    if isinstance(item, dict) and item.get("chapter_id"):
                        ids.append(str(item["chapter_id"]))
        return _map_ids(asset.get("snapshot_id"), ids)

    def _states(flag: str) -> set[str]:
        if not sid:
            return set()
        try:
            states = store.read_states(int(sid))
        except Exception:  # noqa: BLE001
            return set()
        ids = [cid for cid, st in states.items() if isinstance(st, dict) and st.get(flag)]
        return _map_ids(sid, ids)

    def _task_done(step: str) -> set[str]:
        out: set[str] = set()
        try:
            tasks = store.list_tasks(book_id, task_type=step, limit=500)
        except Exception:  # noqa: BLE001
            tasks = []
        for task in tasks:
            tsid = task.get("snapshot_id")
            if tsid is None or int(tsid) != int(sid or 0):
                continue
            cursor = _parse(task.get("resume_cursor"), {})
            if isinstance(cursor, dict):
                out |= _map_ids(task.get("snapshot_id"),
                                [str(x) for x in (cursor.get("done_chapters") or [])])
        return out

    by_type = _assets_by_type(store, book_id, sid)

    def _asset_covered(asset_types: tuple[str, ...]) -> set[str]:
        out: set[str] = set()
        for asset_type in asset_types:
            for asset in by_type.get(asset_type) or []:
                out |= _asset_refs(asset)
        return out

    covered_by_step: dict[str, set[str]] = {
        "STYLE_SAMPLE": _states("sampled") | _asset_covered(("style_feature",)),
        "PLOT_SKIM": _states("skimmed") | _asset_covered(("event_card",)),
        "CHARACTER_UPDATE": _asset_covered(("character_profile",)),
        "OUTLINE_RANGE": _asset_covered(("chapter_outline",)),
        "ADULT_SCENE": _task_done("ADULT_SCENE") | _asset_covered(("adult_scene_index",)),
        # 文戏/性爱戏写法要求两类细读都做过
        "CRAFT_SCENE": (_asset_covered(("wenxi_chapter",)) & _asset_covered(("xingxi_chapter",))),
    }

    steps: list[dict[str, Any]] = []
    for key in _CHAPTER_COVERAGE_ASSETS:
        covered = covered_by_step.get(key, set()) & set(cur_by_id)
        missing_ids = [str(c["chapter_id"]) for c in chapters if str(c["chapter_id"]) not in covered]
        covered_numbers = sorted({int(cur_by_id[i]["chapter_number"]) for i in covered})
        missing_numbers = sorted({int(cur_by_id[i]["chapter_number"]) for i in missing_ids})
        steps.append({
            "key": key, "label": _STEP_BY_KEY.get(key, (key, key))[1],
            "total_chapters": len(chapters), "covered": len(covered),
            "covered_chapters": covered_numbers,
            "covered_chapter_ids": sorted(covered),
            "missing_count": len(missing_ids), "missing_chapters": missing_numbers,
            "missing_chapter_ids": missing_ids,
            "full": bool(chapters) and not missing_ids,
            "can_fill": key in _FILLABLE_CHAPTER_STEPS,
        })
    return {
        "book_id": book_id, "snapshot_id": sid, "total_chapters": len(chapters),
        "chapter_gap": _chapter_gap(store, book_id, snapshot),
        "steps": steps,
        "note": "覆盖率按 chapter_id 逐章判定（同章号的多章分别计数）；缺章可用「补充/智能补齐」补齐。",
    }


def assess_book(store: Any, book_id: int) -> dict[str, Any]:
    """确定性检查每步是否已产出；返回步骤状态、缺失步骤与任务列表。"""

    snapshot = store.latest_snapshot(book_id)
    sid = int(snapshot["id"]) if snapshot else None
    try:
        age_tagged = tags_mod.age_anchor_done(store, book_id)
    except Exception:  # noqa: BLE001
        age_tagged = False
    # 步骤是否完成只看当前快照（或 snapshot_id 为空的全局资产）：导出包只收当前快照资产，
    # 旧快照上的成果若仍算「已完成」，就会出现状态全绿、导出包却大面积为空。
    by_type = _assets_by_type(store, book_id, sid)
    tasks = store.list_tasks(book_id, limit=200)
    tasks = sorted(tasks, key=lambda t: (str(t.get("created_at") or ""), str(t.get("task_id") or "")), reverse=True)
    latest_by_type: dict[str, dict[str, Any]] = {}
    for task in tasks:
        ttype = str(task.get("task_type") or "")
        latest_by_type.setdefault(ttype, task)
    # 正在跑的流水线 = 父任务 pending/running 且仍有子任务 pending/running；
    # 进程中断留下的孤儿 PIPELINE（子任务全终态）不算 active，避免堵死补齐 / 全库全分析。
    children_by_pipeline: dict[str, list[dict[str, Any]]] = {}
    for t in tasks:
        if str(t.get("task_type")) == "PIPELINE":
            continue
        meta = _parse(t.get("meta"), {})
        pid = str(meta.get("pipeline_task_id") or "") if isinstance(meta, dict) else ""
        if pid:
            children_by_pipeline.setdefault(pid, []).append(t)
    active_pipeline = None
    for t in tasks:
        if str(t.get("task_type")) != "PIPELINE" or str(t.get("status")) not in ("pending", "running"):
            continue
        kids = children_by_pipeline.get(str(t.get("task_id") or "")) or []
        if any(str(k.get("status")) in ("pending", "running") for k in kids):
            active_pipeline = t
            break
    active_now = bool(active_pipeline) or any(
        str(t.get("status")) in ("pending", "running")
        for t in tasks if str(t.get("task_type")) != "PIPELINE") or _is_finalizing(book_id)
    gap = _chapter_gap(store, book_id, snapshot)
    gap_bad = gap.get("ok") is False
    cov = chapter_coverage(store, book_id)
    cov_rows = {str(r.get("key")): r for r in (cov.get("steps") or [])}
    steps: list[dict[str, Any]] = []
    for key, label, task_type, desc in _STEP_DEFS:
        done = _step_done(key, snapshot, by_type)
        cov_row = cov_rows.get(key) if key in _CHAPTER_DONE_STEPS else None
        if cov_row is not None:
            # 章节级步骤：必须当前快照每一章都有成果才算完成，不能只有一条资产就判完成
            done = bool(cov_row.get("full"))
        if not done and key == "AGE_ANCHOR" and age_tagged:
            done = True
        if not done and key in ("AGE_ANCHOR", "PRE_CLEAN"):
            done = _meta_done_any_snapshot(store, book_id, key)
            if done and key == "AGE_ANCHOR" and not age_tagged:
                try:
                    tags_mod.mark_tag(store, book_id, tags_mod.AGE_ANCHOR_DONE, source="snapshot_meta")
                except Exception:  # noqa: BLE001
                    pass
        if gap_bad and key == "PRE_CLEAN":
            # 切章少了章（pre_clean 判错广告行）→ 预处理算没做好，补齐会重跑它
            done = False
        task = latest_by_type.get(task_type)
        task_status = str((task or {}).get("status") or "")
        # 人物任务完成但没识别到达到门槛的主要人物（例如单章短篇）也算该步已分析，
        # 否则「智能补齐」会反复重跑同一无结果任务。
        task_sid = (task or {}).get("snapshot_id")
        if (not done and key == "CHARACTER_UPDATE" and task_status == "completed"
                and task_sid is not None and sid is not None and int(task_sid) == int(sid)):
            done = True
        if done:
            status = "done"
        elif task_status == "running":
            status = "running"
        elif task_status == "pending":
            status = "pending"
        elif task_status == "paused":
            status = "paused"
        elif task_status == "failed":
            status = "failed"
        elif active_now:
            status = "pending"
        elif cov_row is not None and int(cov_row.get("covered") or 0) > 0:
            status = "partial"
        else:
            status = "missing"
        detail = str((task or {}).get("error") or "")
        if not detail and task:
            progress = _parse(task.get("progress"), {})
            if isinstance(progress, dict):
                done_n = progress.get("chapters_done") or progress.get("samples_done") or progress.get("batches_done")
                total_n = progress.get("chapters_total") or progress.get("target") or progress.get("batches_total")
                if done_n is not None or total_n is not None:
                    detail = f"{done_n if done_n is not None else 0}/{total_n if total_n is not None else 0}"
        if key == "AGE_ANCHOR" and task and task_status == "completed":
            aa = _parse(task.get("result"), {})
            if isinstance(aa, dict) and aa.get("changes") is not None:
                detail = ("改动 " + str(aa.get("changes")) + " 处 · "
                          + str(aa.get("total_chapters")) + " 章 · "
                          + (("本地模型 " + str(aa.get("model") or "")) if aa.get("use_llm") else "规则"))
        if key == "PRE_CLEAN" and task and task_status == "completed":
            pc = _parse(task.get("result"), {})
            if isinstance(pc, dict) and pc.get("ad_lines_removed") is not None:
                detail = ("广告行 " + str(pc.get("ad_lines_removed")) + " · "
                          + str(pc.get("total_chapters")) + " 章 · "
                          + (("本地千问 " + str(pc.get("model") or "")) if pc.get("used_model") else "规则"))
        if gap_bad and key == "PRE_CLEAN":
            status = "missing"
            detail = ("切章缺口：" + str(len(gap.get("lost_chapter_numbers") or [])) + " 章（"
                      + "、".join(str(x) for x in (gap.get("lost_chapter_numbers") or [])[:12]) + "）")
        if cov_row is not None:
            detail = f"已覆盖 {cov_row.get('covered', 0)}/{cov_row.get('total_chapters', 0)} 章"
        steps.append({
            "key": key, "label": label, "task_type": task_type, "description": desc,
            "lane": runner_mod.task_lane(task_type),
            "priority": runner_mod.task_priority(task_type),
            "done": done, "status": status, "status_label": _STATUS_WORDS.get(status, status),
            "detail": detail[:200], "latest_task_id": (task or {}).get("task_id"),
            "latest_task_status": task_status,
        })
    export_info = _export_info(store, book_id)
    export_done = bool(export_info.get("done"))
    export_status = "done" if export_done else ("pending" if active_now else "missing")
    steps.append({
        "key": "EXPORT", "label": "导出包", "task_type": "EXPORT",
        "description": "导出完整拆书包（导出前检查文戏/性爱戏各章是否覆盖；有导出包才算一体化完成）",
        "lane": "local", "priority": 0,
        "done": export_done, "status": export_status,
        "status_label": _STATUS_WORDS.get(export_status, export_status),
        "detail": (("导出包 " + str(export_info.get("export_id") or "")) if export_done
                   else "尚未生成导出包"),
        "latest_task_id": None, "latest_task_status": "",
    })
    missing: list[str] = []
    if snapshot is None:
        missing = ["PREPROCESS", "AGE_ANCHOR", "PRE_CLEAN", "STYLE_SAMPLE", "PLOT_SKIM", "STAGE_SUMMARY", "GLOBAL_OUTLINE",
                   "CHARACTER_UPDATE", "OUTLINE_RANGE", "ADULT_SCENE", "CRAFT_SCENE"]
    else:
        for key in ("AGE_ANCHOR", "PRE_CLEAN", "STYLE_SAMPLE", "PLOT_SKIM", "STAGE_SUMMARY", "GLOBAL_OUTLINE",
                    "CHARACTER_UPDATE", "OUTLINE_RANGE", "ADULT_SCENE", "CRAFT_SCENE"):
            done = _step_done(key, snapshot, by_type)
            if key in _CHAPTER_DONE_STEPS and key in cov_rows:
                done = bool(cov_rows[key].get("full"))
            if not done and key == "AGE_ANCHOR" and age_tagged:
                done = True
            if not done and key in ("AGE_ANCHOR", "PRE_CLEAN"):
                done = _meta_done_any_snapshot(store, book_id, key)
                if done and key == "AGE_ANCHOR" and not age_tagged:
                    try:
                        tags_mod.mark_tag(store, book_id, tags_mod.AGE_ANCHOR_DONE, source="snapshot_meta")
                    except Exception:  # noqa: BLE001
                        pass
            if gap_bad and key == "PRE_CLEAN":
                done = False
            _cu_task = latest_by_type.get("CHARACTER_UPDATE") or {}
            _cu_sid = _cu_task.get("snapshot_id")
            if (not done and key == "CHARACTER_UPDATE"
                    and str(_cu_task.get("status") or "") == "completed"
                    and _cu_sid is not None and sid is not None and int(_cu_sid) == int(sid)):
                done = True
            if not done:
                missing.append(key)
    if snapshot is not None and not missing:
        try:
            tags_mod.mark_tag(store, book_id, tags_mod.ANALYZE_ALL_DONE, source="assess_book")
        except Exception:  # noqa: BLE001
            pass
    return {
        "snapshot": snapshot, "snapshot_id": sid, "by_type": by_type, "tasks": tasks,
        "steps": steps, "missing_steps": missing, "active_pipeline": active_pipeline,
        "active": active_now, "latest_by_type": latest_by_type, "chapter_gap": gap,
        "tags": _tags_for(store, book_id),
        "export": export_info, "export_done": export_done,
    }


# ------------------------------------------------------------------ 导出前检查 / 章节补齐
_CHAPTER_STEPS_TO_CHECK = ("CRAFT_SCENE", "ADULT_SCENE")
# 初始导出包必须齐备的核心模块（CRAFT_SCENE / ADULT_SCENE 是抽样步骤，缺章不阻塞导出）
_EXPORT_REQUIRED_STEPS = ("STYLE_SAMPLE", "PLOT_SKIM", "STAGE_SUMMARY", "GLOBAL_OUTLINE",
                          "CHARACTER_UPDATE", "OUTLINE_RANGE")


def _core_missing_for_export(store: Any, book_id: int) -> list[str]:
    """导出前核心模块检查（只看当前快照资产是否存在，不要求抽样步骤覆盖全书）。"""

    snapshot = store.latest_snapshot(book_id)
    sid = int(snapshot["id"]) if snapshot else None
    by_type = _assets_by_type(store, book_id, sid)
    missing: list[str] = []
    if not any(
        isinstance(_parse(a.get("content"), {}), dict)
        and int((_parse(a.get("content"), {}) or {}).get("sample_count") or 0) > 0
        for a in (by_type.get("style_profile") or [])
    ):
        missing.append("STYLE_SAMPLE")
    if not (by_type.get("event_card") or []):
        missing.append("PLOT_SKIM")
    if not (by_type.get("stage_summary") or []):
        missing.append("STAGE_SUMMARY")
    if not (by_type.get("global_outline") or []):
        missing.append("GLOBAL_OUTLINE")
    if not (by_type.get("character_profile") or []):
        done_task = False
        try:
            for t in store.list_tasks(book_id, task_type="CHARACTER_UPDATE", limit=30):
                tsid = t.get("snapshot_id")
                if (str(t.get("status") or "") == "completed" and tsid is not None
                        and sid is not None and int(tsid) == sid):
                    done_task = True
                    break
        except Exception:  # noqa: BLE001
            done_task = False
        if not done_task:
            missing.append("CHARACTER_UPDATE")
    if not (by_type.get("chapter_outline") or []):
        missing.append("OUTLINE_RANGE")
    return missing


def _should_stop(stop_check: Any) -> bool:
    try:
        return bool(stop_check()) if stop_check is not None else False
    except Exception:  # noqa: BLE001
        return False


def _wait_task(store: Any, task_id: str, *, should_stop: Any = None,
               sleep_s: float = 5.0) -> tuple[str, dict[str, Any]]:
    """轮询任务直到终态（completed/failed/cancelled/paused）；返回真实状态，不看启动返回值。"""

    while True:
        task = store.get_task(str(task_id)) or {}
        status = str(task.get("status") or "")
        if status in ("completed", "failed", "cancelled", "paused"):
            return status, task
        if _should_stop(should_stop):
            return "stopped", task
        time.sleep(sleep_s)


def _chapter_gaps(store: Any, book_id: int) -> dict[str, list[int]]:
    """导出前检查：文戏/性爱戏还有哪些章没有分析成果（按 chapter_id 精确判定）。"""
    details = _chapter_gap_details(store, book_id)
    return {step: list(info["chapters"]) for step, info in details.items()}


def _chapter_gap_details(store: Any, book_id: int) -> dict[str, dict[str, Any]]:
    try:
        cov = chapter_coverage(store, book_id)
    except Exception:  # noqa: BLE001
        return {}
    out: dict[str, dict[str, Any]] = {}
    for row in cov.get("steps") or []:
        key = str(row.get("key") or "")
        if key in _CHAPTER_STEPS_TO_CHECK and int(row.get("missing_count") or 0) > 0:
            out[key] = {"chapters": [int(x) for x in (row.get("missing_chapters") or [])],
                        "chapter_ids": [str(x) for x in (row.get("missing_chapter_ids") or [])]}
    return out


def _submit_chapter_step(store: Any, runner: Any, book_id: int, step: str,
                         chapter_numbers: list[int], *, should_stop: Any = None,
                         chapter_ids: list[str] | None = None) -> tuple[str, dict[str, Any]]:
    """只对缺失章节号提交任务并等它跑完；已有同步骤任务在跑时先等它。"""
    for task in store.list_tasks(book_id, task_type=step, limit=20):
        status = str(task.get("status") or "")
        if status in ("pending", "running"):
            return _wait_task(store, str(task.get("task_id") or ""), should_stop=should_stop)
        if status == "paused":
            return "paused", task
    payload: dict[str, Any] = {"config": {}, "chapter_numbers": [int(x) for x in chapter_numbers]}
    if chapter_ids:
        payload["chapter_ids"] = [str(x) for x in chapter_ids]
    task = runner.submit_task(book_id, step, payload=payload)
    return _wait_task(store, str(task.get("task_id") or ""), should_stop=should_stop)


def finalize_book_export(store: Any, settings: Settings, runner: Any, book_id: int, *,
                         should_stop: Any = None, fill_chapters: bool = False) -> dict[str, Any]:
    """一键分析的最后一个动作：生成导出包 → 校验 → 打标签。

    文戏/性爱戏细读是「抽样」步骤（默认只抽 16/36 章），未抽到的章不代表缺漏：
    导出时不阻塞在抽样章上，缺章清单写进结果与导出包的覆盖率报告（coverage_metadata.json）。
    只有调用方显式 fill_chapters=True（补漏按钮 / 重做整本）才逐章补齐后再导出。
    """

    # 导出前检查：核心模块在「当前快照」上必须已完成，否则不生成「看起来完成」的包
    core_missing = _core_missing_for_export(store, book_id)
    if core_missing:
        return {
            "ok": False, "filled": [],
            "error": "导出前检查未通过：当前快照缺少核心模块 — "
                     + "、".join(_STEP_BY_KEY.get(step, (step, step))[1] for step in core_missing),
        }
    filled: list[dict[str, Any]] = []
    gap_details = _chapter_gap_details(store, book_id)
    gaps = {step: list(info["chapters"]) for step, info in gap_details.items()}
    if fill_chapters:
        for step, info in gap_details.items():
            numbers = list(info["chapters"])
            if _should_stop(should_stop):
                return {"ok": False, "status": "stopped", "error": "已停止调度", "filled": filled}
            status, task = _submit_chapter_step(
                store, runner, book_id, step, numbers, should_stop=should_stop,
                chapter_ids=list(info.get("chapter_ids") or []))
            filled.append({
                "step": step, "chapters": len(numbers), "task_id": str(task.get("task_id") or ""),
                "chapter_ids": len(info.get("chapter_ids") or []), "status": status,
            })
            if status == "stopped":
                return {"ok": False, "status": "stopped", "error": "已停止调度", "filled": filled}
            if status != "completed":
                return {
                    "ok": False, "filled": filled,
                    "error": f"{step} 缺章补齐未完成（{status}）：{len(numbers)} 章",
                }
        gap_details = _chapter_gap_details(store, book_id)
        gaps = {step: list(info["chapters"]) for step, info in gap_details.items()}
    coverage_note = ""
    if gaps:
        coverage_note = "抽样未覆盖：" + "；".join(
            f"{step} {len(nums)} 章" for step, nums in gaps.items())
    try:
        res = export_pkg_mod.export_initial(store, book_id=book_id, settings=settings)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "filled": filled, "error": "生成导出包失败：" + str(exc)[:300]}
    try:
        validation = export_pkg_mod.validate_package(res.get("zip"))
    except Exception as exc:  # noqa: BLE001
        validation = {"passed": False, "errors": [str(exc)[:200]], "warnings": []}
    ok = bool(validation.get("passed", True))
    if ok:
        try:
            tags_mod.mark_tag(store, book_id, tags_mod.EXPORT_DONE, source="export_initial")
            tags_mod.mark_tag(store, book_id, tags_mod.ANALYZE_ALL_DONE, source="export_initial")
        except Exception:  # noqa: BLE001
            pass
    return {
        "ok": ok, "export_id": res.get("export_id"), "zip": res.get("zip"),
        "validation": validation, "filled": filled,
        "chapter_gaps": gaps, "coverage_note": coverage_note,
        "error": "" if ok else "导出包校验未通过：" + "；".join((validation.get("errors") or [])[:5]),
    }


def _finalize_worker(settings: Settings, book_id: int, pipeline_task_id: str | None = None) -> dict[str, Any]:
    """后台：等流水线结束（有的话）→ 导出前检查缺章 → 生成导出包。"""
    with _FINALIZE_LOCK:
        _FINALIZING.add(int(book_id))
    try:
        store = _store()
        if pipeline_task_id:
            status, _ = _wait_task(store, str(pipeline_task_id))
            if status != "completed":
                return {"ok": False, "error": f"流水线未完成（{status}）"}
        runner = adaptive_routes.get_runner(settings)
        result = finalize_book_export(store, settings, runner, book_id)
        if not result.get("ok"):
            _log.warning("finalize export failed for book %s: %s", book_id, result.get("error"))
        return result
    except Exception as exc:  # noqa: BLE001
        _log.exception("finalize export crashed for book %s", book_id)
        return {"ok": False, "error": str(exc)[:300]}
    finally:
        with _FINALIZE_LOCK:
            _FINALIZING.discard(int(book_id))


def _latest_task_view(task: dict[str, Any] | None) -> dict[str, Any] | None:
    if not task:
        return None
    return {
        "task_id": task.get("task_id"), "task_type": task.get("task_type"),
        "status": task.get("status"), "progress": _parse(task.get("progress"), {}),
        "result": _parse(task.get("result"), None), "error": task.get("error") or "",
        "created_at": str(task.get("created_at") or ""),
        "updated_at": str(task.get("updated_at") or ""),
        "finished_at": str(task.get("finished_at") or ""),
    }


_FILL_STATE: dict[int, dict[str, Any]] = {}


def _fill_running(book_id: int) -> bool:
    return bool((_FILL_STATE.get(int(book_id)) or {}).get("running"))


def _fill_gaps(store: Any, book_id: int) -> dict[str, dict[str, Any]]:
    cov = chapter_coverage(store, book_id)
    out: dict[str, dict[str, Any]] = {}
    for row in cov.get("steps") or []:
        key = str(row.get("key") or "")
        if key in _FILLABLE_CHAPTER_STEPS and int(row.get("missing_count") or 0) > 0:
            out[key] = {"chapters": [int(x) for x in (row.get("missing_chapters") or [])],
                        "chapter_ids": [str(x) for x in (row.get("missing_chapter_ids") or [])],
                        "covered": int(row.get("covered") or 0),
                        "total": int(row.get("total_chapters") or 0)}
    return out


def fill_book(store: Any, settings: Settings, runner: Any, book_id: int, *,
              should_stop: Any = None, max_rounds: int = 3) -> dict[str, Any]:
    """把一本书没做完的内容全部补齐：缺步骤跑流水线，章节级缺章按 chapter_id 逐章补。"""
    filled: list[dict[str, Any]] = []
    log: list[dict[str, Any]] = []
    last_ok = False
    for round_no in range(max(1, int(max_rounds))):
        if _should_stop(should_stop):
            return {"ok": False, "status": "stopped", "error": "已停止调度", "filled": filled, "log": log}
        assessment = assess_book(store, book_id)
        missing = list(assessment.get("missing_steps") or [])
        gaps = _fill_gaps(store, book_id)
        cov_rows = {str(r.get("key")): r for r in (chapter_coverage(store, book_id).get("steps") or [])}
        non_chapter: list[str] = []
        for step in missing:
            if step not in _FILLABLE_CHAPTER_STEPS:
                non_chapter.append(step)
            elif int((cov_rows.get(step) or {}).get("covered") or 0) == 0:
                # 整步在当前快照上完全没有成果：按完整步骤进流水线（要遵守 PLOT→STAGE→GLOBAL 依赖），
                # 不能当「缺章」单独提交，否则下游会在事件库为空时先跑。
                non_chapter.append(step)
        if not non_chapter and not gaps:
            last_ok = True
            break
        if non_chapter:
            submitted = runner.enqueue_pipeline(
                book_id, steps=non_chapter, config={}, ranges=None,
                include_adult_scene=False, include_craft_scene=False, include_content_index=False,
            )
            pid = str(submitted.get("pipeline_task_id") or "")
            status, task = _wait_task(store, pid, should_stop=should_stop) if pid else ("failed", {})
            log.append({"round": round_no, "steps": non_chapter, "status": status,
                        "pipeline_task_id": pid})
            if status != "completed":
                return {"ok": False, "status": status, "filled": filled, "log": log,
                        "error": f"补齐步骤未完成（{status}）：{'、'.join(non_chapter)}"}
            continue
        for step in _FILLABLE_CHAPTER_STEPS:
            detail = gaps.get(step)
            if not detail:
                continue
            if _should_stop(should_stop):
                return {"ok": False, "status": "stopped", "error": "已停止调度", "filled": filled, "log": log}
            status, task = _submit_chapter_step(
                store, runner, book_id, step, detail["chapters"],
                should_stop=should_stop, chapter_ids=detail["chapter_ids"],
            )
            filled.append({"step": step, "chapters": len(detail["chapters"]),
                           "chapter_ids": len(detail["chapter_ids"]),
                           "task_id": str(task.get("task_id") or ""), "status": status})
            log.append({"round": round_no, "step": step, "chapters": len(detail["chapter_ids"]),
                        "status": status})
            if status == "stopped":
                return {"ok": False, "status": "stopped", "error": "已停止调度", "filled": filled, "log": log}
            if status != "completed":
                return {"ok": False, "status": status, "filled": filled, "log": log,
                        "error": f"{step} 缺章补齐未完成（{status}）：{len(detail['chapter_ids'])} 章"}
    gaps = _fill_gaps(store, book_id)
    if gaps:
        msg = "；".join(f"{k} 缺 {len(v['chapter_ids'])} 章" for k, v in gaps.items())
        return {"ok": False, "filled": filled, "log": log, "error": "补齐后仍有缺章：" + msg}
    assessment = assess_book(store, book_id)
    missing = list(assessment.get("missing_steps") or [])
    if missing:
        return {"ok": False, "filled": filled, "log": log,
                "error": "仍有未完成步骤：" + "、".join(missing)}
    return {"ok": True, "filled": filled, "log": log, "export_done": bool(assessment.get("export_done"))}


def _smart_fill_worker(settings: Settings, book_id: int) -> None:
    store = _store()
    state = _FILL_STATE.get(int(book_id))
    if state is None:
        state = {"running": True, "started_at": _now_iso()}
        _FILL_STATE[int(book_id)] = state
    state.update({"running": True, "started_at": _now_iso(), "finished_at": "", "error": ""})
    try:
        runner = adaptive_routes.get_runner(settings)
        res = fill_book(store, settings, runner, book_id)
        state["log"] = res.get("log") or []
        state["filled"] = res.get("filled") or []
        if not res.get("ok"):
            state["error"] = str(res.get("error") or "补齐失败")
            state["ok"] = False
            return
        fin = finalize_book_export(store, settings, runner, book_id)
        state["export"] = fin
        state["ok"] = bool(fin.get("ok"))
        if not fin.get("ok"):
            state["error"] = str(fin.get("error") or "生成导出包失败")
    except Exception as exc:  # noqa: BLE001
        state["ok"] = False
        state["error"] = str(exc)[:400]
        _log.exception("smart fill crashed for book %s", book_id)
    finally:
        state["running"] = False
        state["finished_at"] = _now_iso()


def _begin_fill(settings: Settings, book_id: int) -> bool:
    if _fill_running(book_id):
        return False
    _FILL_STATE[int(book_id)] = {"running": True, "started_at": _now_iso(), "finished_at": "",
                                 "error": "", "ok": None, "book_id": int(book_id)}
    threading.Thread(target=_smart_fill_worker, args=(settings, book_id), daemon=True,
                     name=f"novel-rag-smart-fill-{book_id}").start()
    return True


# ------------------------------------------------------------------ endpoints
@router.post("/books/{book_id}/analyze-all")
def start_analyze_all(book_id: int, body: dict[str, Any] = Body(default={}),
                      settings: Settings = Depends(get_app_settings)) -> dict[str, Any]:
    """一键全分析：启动默认完整链（切章→文风→剧情→阶段→粗纲→人物→细纲→成人场景索引→文戏/性爱戏写法细读）。"""

    body = body or {}
    store = _store()
    book = _require_book(store, book_id)
    assessment = assess_book(store, book_id)
    if assessment["active_pipeline"]:
        task = assessment["active_pipeline"]
        return {"started": False, "already_running": True,
                "pipeline_task_id": task.get("task_id"), "status": task.get("status"),
                "message": "这本书已有一键分析在跑，正在显示进度。"}
    if _is_finalizing(book_id):
        return {"started": False, "already_running": True,
                "message": "这本书正在检查缺章并生成导出包，请稍候。"}
    paused = store.list_tasks(book_id, status="paused", limit=50)
    if paused:
        return {"started": False, "paused": True, "paused_count": len(paused),
                "message": "这本书有暂停中的任务：点「继续」原样恢复（不必重开）。"}
    missing = list(assessment.get("missing_steps") or [])
    if not bool(body.get("force")):
        # 一键分析默认「缺哪补哪」：只把缺失步骤排进去，已有成果的步骤不重跑。
        # 真要整本全量重跑，传 force=true。
        gaps = _fill_gaps(store, book_id)
        if not missing and not gaps:
            if assessment.get("export_done"):
                return {"started": False, "book_id": book_id, "book_title": book.get("title") or "",
                        "missing_steps": [], "export_done": True,
                        "message": "所有步骤都已覆盖全部章节且有导出包，无需补齐（要整本重跑请传 force=true）。"}
            threading.Thread(target=_finalize_worker, args=(settings, book_id), daemon=True,
                             name=f"novel-rag-finalize-{book_id}").start()
            return {"started": True, "book_id": book_id, "book_title": book.get("title") or "",
                    "missing_steps": [], "export": "running",
                    "message": "所有步骤已覆盖全部章节，正在生成导出包。"}
        _mark_priority(book_id)
        if not _begin_fill(settings, book_id):
            return {"started": False, "already_running": True, "book_id": book_id,
                    "message": "这本书的智能补齐已在运行。"}
        labels = [_STEP_BY_KEY.get(s, (s, s))[1] for s in missing]
        return {
            "started": True, "book_id": book_id, "book_title": book.get("title") or "",
            "missing_steps": missing, "missing_labels": labels,
            "chapter_gaps": {k: len(v["chapter_ids"]) for k, v in gaps.items()},
            "message": "已启动一键分析（智能补齐缺步骤与缺章）：" + "、".join(labels),
        }
    runner = adaptive_routes.get_runner(settings)
    config = body.get("config") or {}
    ranges = body.get("ranges") or None
    try:
        tags_mod.remove_tag(store, book_id, tags_mod.ANALYZE_ALL_DONE)
        tags_mod.remove_tag(store, book_id, tags_mod.EXPORT_DONE)
    except Exception:  # noqa: BLE001
        pass
    submitted = runner.enqueue_pipeline(
        book_id, config=config, ranges=ranges,
        include_adult_scene=bool(body.get("include_adult_scene", True)),
        include_craft_scene=bool(body.get("include_craft_scene", True)),
        include_content_index=bool(body.get("include_content_index", False)),
    )
    _mark_priority(book_id)
    threading.Thread(
        target=_finalize_worker,
        args=(settings, book_id, str(submitted.get("pipeline_task_id") or "") or None),
        daemon=True, name=f"novel-rag-finalize-{book_id}",
    ).start()
    return {
        "started": True, "book_id": book_id, "book_title": book.get("title") or "",
        "message": "已启动一键全分析（全量重跑）", **submitted,
    }


@router.post("/books/{book_id}/analyze-all/fill")
def start_smart_fill(book_id: int, body: dict[str, Any] = Body(default={}),
                     settings: Settings = Depends(get_app_settings)) -> dict[str, Any]:
    """智能补齐（强化）：没做完的步骤、章节级步骤里的缺章全部补齐，最后再生成导出包。"""

    body = body or {}
    store = _store()
    book = _require_book(store, book_id)
    assessment = assess_book(store, book_id)
    if assessment["active_pipeline"]:
        task = assessment["active_pipeline"]
        return {"started": False, "already_running": True,
                "pipeline_task_id": task.get("task_id"), "status": task.get("status"),
                "message": "已有分析在跑，先等当前流程结束或暂停后再补齐。"}
    if _is_finalizing(book_id) or _fill_running(book_id):
        return {"started": False, "already_running": True,
                "message": "这本书正在补齐缺章并生成导出包，请稍候。"}
    paused = store.list_tasks(book_id, status="paused", limit=50)
    if paused:
        return {"started": False, "paused": True, "paused_count": len(paused),
                "message": "这本书有暂停中的任务：点「继续」原样恢复（不必重开）。"}
    missing = list(assessment.get("missing_steps") or [])
    gaps = _fill_gaps(store, book_id)
    if not missing and not gaps:
        if assessment.get("export_done"):
            return {"started": False, "missing_steps": [], "export_done": True,
                    "message": "所有步骤都已覆盖全部章节且有导出包，无需补齐。"}
        threading.Thread(target=_finalize_worker, args=(settings, book_id), daemon=True,
                         name=f"novel-rag-finalize-{book_id}").start()
        return {"started": True, "missing_steps": [], "export": "running",
                "message": "所有步骤已覆盖全部章节，正在生成导出包。"}
    _mark_priority(book_id)
    if not _begin_fill(settings, book_id):
        return {"started": False, "already_running": True, "message": "智能补齐已在运行。"}
    labels = [_STEP_BY_KEY.get(s, (s, s))[1] for s in missing]
    gap_text = "；".join(f"{_STEP_BY_KEY.get(k, (k, k))[1]}缺 {len(v['chapter_ids'])} 章"
                        for k, v in gaps.items())
    msg = "已启动智能补齐："
    if labels:
        msg += "缺步骤 " + "、".join(labels) + "；"
    if gap_text:
        msg += gap_text + "；"
    msg += "全部补齐后自动生成导出包。"
    return {
        "started": True, "book_id": book_id, "book_title": book.get("title") or "",
        "missing_steps": missing, "missing_labels": labels,
        "chapter_gaps": {k: len(v["chapter_ids"]) for k, v in gaps.items()},
        "message": msg,
    }


@router.get("/books/{book_id}/analyze-all/status")
def analyze_all_status(book_id: int) -> dict[str, Any]:
    store = _store()
    book = _require_book(store, book_id)
    assessment = assess_book(store, book_id)
    by_type = assessment["by_type"]
    tasks = assessment["tasks"]
    exports = []
    for row in store.list_exports(book_id, limit=20):
        exports.append({
            "export_id": row.get("export_id"), "mode": row.get("mode"),
            "path": row.get("path"), "created_at": str(row.get("created_at") or ""),
            "download_url": f"/api/v1/books/{book_id}/adaptive/exports/{row.get('export_id')}/download",
        })
    style_profile = _asset_view((by_type.get("style_profile") or [None])[0])
    adult_profile = _asset_view((by_type.get("adult_scene_style_profile") or [None])[0])
    adult_distribution = _asset_view((by_type.get("adult_scene_distribution") or [None])[0])
    wenxi_profile = _asset_view((by_type.get("wenxi_profile") or [None])[0])
    xingxi_profile = _asset_view((by_type.get("xingxi_profile") or [None])[0])
    results = {
        "overall_style": {
            "profile": style_profile,
            "features": _contents(by_type.get("style_feature"), limit=300),
            "method_assets": _contents(by_type.get("method_asset"), limit=100),
        },
        "wenxi": {
            "profile": wenxi_profile,
            "chapters": sorted(_contents(by_type.get("wenxi_chapter"), limit=200),
                               key=lambda c: int(c.get("chapter_number") or 0)),
            "status": craft_scene_mod.craft_scene_status(store, book_id).get("wenxi"),
        },
        "xingxi": {
            "profile": xingxi_profile,
            "chapters": sorted(_contents(by_type.get("xingxi_chapter"), limit=200),
                               key=lambda c: int(c.get("chapter_number") or 0)),
            "status": craft_scene_mod.craft_scene_status(store, book_id).get("xingxi"),
            "adult_profile": adult_profile,
            "categories": _contents(by_type.get("adult_scene_category"), limit=100),
            "patterns": _contents(by_type.get("adult_scene_pattern"), limit=200),
            "scenes": sorted(_contents(by_type.get("adult_scene_index"), limit=300),
                             key=lambda c: (int(c.get("chapter_number") or 0),
                                            int(((c.get("source_location") or {}).get("start_line") or 0)))),
            "distribution": adult_distribution,
            "adult_status": adult_scene_mod.adult_scene_status(store, book_id),
        },
        "adaptive": {
            "global_outline": _asset_view((by_type.get("global_outline") or [None])[0]),
            "stage_summaries": _contents(by_type.get("stage_summary"), limit=100),
            "event_cards": _contents(by_type.get("event_card"), limit=100),
            "characters": _contents(by_type.get("character_profile"), limit=200),
            "chapter_outlines": sorted(_contents(by_type.get("chapter_outline"), limit=500),
                                        key=lambda c: int(c.get("chapter_number") or 0)),
            "content_index": content_index_mod.content_index_status(store, book_id),
            "consistency": _asset_view((by_type.get("consistency_report") or [None])[0]),
            "style_features": _contents(by_type.get("style_feature"), limit=200),
            "outline_ranges": _contents(by_type.get("chapter_outline_range"), limit=50),
        },
        "exports": exports,
    }
    latest_pipeline = _latest_task_view(assessment["active_pipeline"]) or _latest_task_view(
        next((t for t in tasks if str(t.get("task_type")) == "PIPELINE"), None))
    running_tasks = [ _latest_task_view(t) for t in tasks
                      if str(t.get("status")) in ("running", "pending") ][:12]
    return {
        "book": {
            "id": int(book["id"]), "title": book.get("title") or "", "author": book.get("author") or "",
            "status": book.get("status") or "", "total_chapters": book.get("total_chapters") or 0,
        },
        "snapshot": {"id": assessment["snapshot_id"],
                     "source_hash": (assessment["snapshot"] or {}).get("source_hash"),
                     "total_chapters": (assessment["snapshot"] or {}).get("total_chapters")}
        if assessment["snapshot"] else None,
        "steps": assessment["steps"],
        "missing_steps": assessment["missing_steps"],
        "active": assessment["active"],
        "pipeline": latest_pipeline,
        "running_tasks": running_tasks,
        "tasks": [_latest_task_view(t) for t in tasks[:30]],
        "results": results,
        "counts": {
            "style_features": len(by_type.get("style_feature") or []),
            "wenxi_chapters": len(by_type.get("wenxi_chapter") or []),
            "xingxi_chapters": len(by_type.get("xingxi_chapter") or []),
            "adult_scenes": len(by_type.get("adult_scene_index") or []),
            "adult_patterns": len(by_type.get("adult_scene_pattern") or []),
            "adult_categories": len(by_type.get("adult_scene_category") or []),
            "characters": len(by_type.get("character_profile") or []),
            "chapter_outlines": len(by_type.get("chapter_outline") or []),
            "event_cards": len(by_type.get("event_card") or []),
        },
        "tags": _tags_for(store, book_id),
        "export": assessment.get("export"),
        "export_done": assessment.get("export_done"),
        "fill": _FILL_STATE.get(int(book_id)),
        "prompt_version": prompt_v1.PROMPT_VERSION,
        "generated_at": str(__import__("datetime").datetime.utcnow().isoformat()) + "Z",
    }


@router.get("/books/{book_id}/analyze-all/coverage")
def analyze_all_coverage(book_id: int) -> dict[str, Any]:
    """覆盖率判定（只读）：切章缺口 + 每个章节级步骤覆盖/漏掉的章节号。"""

    store = _store()
    _require_book(store, book_id)
    return chapter_coverage(store, book_id)


def _submit_supplement(store: Any, settings: Settings, runner: Any, book_id: int,
                       step: str, body: dict[str, Any], *, label: str = "") -> dict[str, Any]:
    """只补某步骤漏掉的章节号：不动已做过的章节，不使旧成果失效。"""

    cov = chapter_coverage(store, book_id)
    row = next((x for x in cov["steps"] if x["key"] == step), None)
    numbers = [int(x) for x in ((row or {}).get("missing_chapters") or [])]
    if not numbers:
        return {"started": False, "step": step, "missing_chapters": [],
                "message": f"{label or step} 已覆盖最新快照的全部章节，无需补充。"}
    tasks = store.list_tasks(book_id, task_type=step, limit=50)
    # 暂停中的旧任务不拦补充：补充是追加一个只补缺章的新任务，旧暂停任务保持原样不动
    active = next((t for t in tasks if str(t.get("status")) in ("pending", "running")), None)
    if active is not None:
        return {"started": False, "step": step, "task_id": active.get("task_id"),
                "missing_chapters": numbers,
                "message": f"已有 {step} 任务在 {active.get('status')}，等它跑完再补充。"}
    payload: dict[str, Any] = {"config": body.get("config") or {}, "chapter_numbers": numbers,
                               "supplement": True}
    chapter_ids = [str(x) for x in ((row or {}).get("missing_chapter_ids") or [])]
    if chapter_ids:
        payload["chapter_ids"] = chapter_ids
    if step == "STYLE_SAMPLE":
        payload["force_full"] = False
    if step == "OUTLINE_RANGE":
        payload["chapter_start"] = numbers[0]
        payload["chapter_end"] = numbers[-1]
    task = runner.submit_task(book_id, step, payload=payload,
                              target_range={"chapters": [numbers[0], numbers[-1]]})
    try:
        tags_mod.remove_tag(store, book_id, tags_mod.ANALYZE_ALL_DONE)
        tags_mod.remove_tag(store, book_id, tags_mod.EXPORT_DONE)
    except Exception:  # noqa: BLE001
        pass
    _mark_priority(book_id)
    return {"started": True, "step": step, "task_id": task["task_id"], "task_type": task["task_type"],
            "status": task["status"], "chapters": len(numbers), "missing_chapters": numbers,
            "message": f"已排队补充 {label or step}：只补 {len(numbers)} 章未覆盖章节，已做过的章节不动。"}


def _supplement_response(store: Any, settings: Settings, book_id: int, step: str,
                         body: dict[str, Any], runner: Any) -> dict[str, Any]:
    label = _STEP_BY_KEY.get(step, (step, step))[1]
    res = _submit_supplement(store, settings, runner, book_id, step, body, label=label)
    if res.get("started") and res.get("task_id"):
        threading.Thread(
            target=_finalize_worker,
            args=(settings, book_id, str(res["task_id"])),
            daemon=True, name=f"novel-rag-finalize-supplement-{book_id}",
        ).start()
    return res


@router.post("/books/{book_id}/analyze-all/fill-coverage")
def fill_chapter_coverage(book_id: int, body: dict[str, Any] = Body(default={}),
                          settings: Settings = Depends(get_app_settings)) -> dict[str, Any]:
    """只补某个章节级步骤漏掉的章节号（不改已覆盖章节、不整本重跑模型）。"""

    body = body or {}
    store = _store()
    _require_book(store, book_id)
    step = str(body.get("step") or "ADULT_SCENE").strip().upper()
    if step not in _FILLABLE_CHAPTER_STEPS:
        return {"started": False, "step": step, "supported_steps": list(_FILLABLE_CHAPTER_STEPS),
                "message": "这个步骤暂时不支持按章节号补齐（目前只支持 " + "、".join(_FILLABLE_CHAPTER_STEPS) + "）。"}
    runner = adaptive_routes.get_runner(settings)
    return _supplement_response(store, settings, book_id, step, body, runner)


@router.post("/books/{book_id}/analyze-all/supplement")
def supplement_step(book_id: int, body: dict[str, Any] = Body(default={}),
                    settings: Settings = Depends(get_app_settings)) -> dict[str, Any]:
    """「补充」按钮：跳过已经做过的内容，只处理没做过的章节（不使旧成果失效）。"""

    body = body or {}
    store = _store()
    _require_book(store, book_id)
    step = str(body.get("step") or "").strip().upper()
    if step not in _FILLABLE_CHAPTER_STEPS:
        return {"started": False, "step": step, "supported_steps": list(_FILLABLE_CHAPTER_STEPS),
                "message": "这个步骤没有按章补充的口径，支持：" + "、".join(_FILLABLE_CHAPTER_STEPS) + "。"}
    runner = adaptive_routes.get_runner(settings)
    return _supplement_response(store, settings, book_id, step, body, runner)


@router.get("/books/{book_id}/analyze-all/missing")
def missing_steps(book_id: int) -> dict[str, Any]:
    store = _store()
    _require_book(store, book_id)
    assessment = assess_book(store, book_id)
    return {"book_id": book_id, "missing_steps": assessment["missing_steps"],
            "steps": assessment["steps"], "active": assessment["active"]}


# ------------------------------------------------------------------ 单步 / 整本重做
_REDO_ASSET_TYPES: dict[str, tuple[str, ...]] = {
    "STYLE_SAMPLE": ("style_profile", "style_feature"),
    "PLOT_SKIM": ("event_card",),
    "STAGE_SUMMARY": ("stage_summary",),
    "GLOBAL_OUTLINE": ("global_outline",),
    "CHARACTER_UPDATE": ("character_profile",),
    "OUTLINE_RANGE": ("chapter_outline", "chapter_outline_range"),
    "ADULT_SCENE": ("adult_scene_index", "adult_scene_category", "adult_scene_pattern",
                     "adult_scene_distribution", "adult_scene_style_profile"),
    "CRAFT_SCENE": ("wenxi_profile", "xingxi_profile", "wenxi_chapter", "xingxi_chapter"),
}


@router.post("/books/{book_id}/analyze-all/redo")
def redo_step(book_id: int, body: dict[str, Any] = Body(default={}),
              settings: Settings = Depends(get_app_settings)) -> dict[str, Any]:
    """人工发现某步内容不对 → 只重做那一步（旧成果标失效，不删版本历史）。

    step=ALL 为整本重做（重新跑完整流水线）。重做某步会移除「一体化完成 / 导出包」标签，
    完成后由导出前检查重新生成导出包。
    """

    body = body or {}
    store = _store()
    _require_book(store, book_id)
    step = str(body.get("step") or "").strip().upper()
    if step in ("ALL", "BOOK", "整本"):
        assessment = assess_book(store, book_id)
        if assessment.get("active_pipeline") or assessment.get("active"):
            return {"started": False, "already_running": True,
                    "message": "这本书已有分析任务在跑，先等它结束再整本重做。"}
        return start_analyze_all(book_id, {"force": True, "config": body.get("config") or {}}, settings)
    if step not in _REDO_ASSET_TYPES:
        return {
            "started": False, "step": step, "supported_steps": sorted(_REDO_ASSET_TYPES),
            "message": "不支持重做这个步骤。可重做：" + "、".join(sorted(_REDO_ASSET_TYPES))
                       + "；整本重做传 ALL。",
        }
    assessment = assess_book(store, book_id)
    if assessment.get("active_pipeline") or assessment.get("active"):
        return {"started": False, "already_running": True, "step": step,
                "message": "已有分析任务在跑，先等它结束再重做该步骤。"}
    active = next((t for t in (assessment.get("tasks") or [])
                   if str(t.get("task_type") or "") == step
                   and str(t.get("status") or "") in ("pending", "running", "paused")), None)
    if active is not None:
        return {"started": False, "step": step, "task_id": active.get("task_id"),
                "status": active.get("status"),
                "message": f"{step} 已有任务在 {active.get('status')}，先等它结束。"}
    invalidated: list[str] = []
    for asset_type in _REDO_ASSET_TYPES[step]:
        try:
            assets = store.list_assets(book_id, asset_type=asset_type, limit=5000)
        except Exception:  # noqa: BLE001
            assets = []
        for asset in assets:
            try:
                store.set_asset_status(str(asset["asset_id"]), "invalidated",
                                       reason=f"用户手动重做 {step}", actor="user")
                invalidated.append(str(asset["asset_id"]))
            except Exception:  # noqa: BLE001
                continue
    try:
        tags_mod.remove_tag(store, book_id, tags_mod.ANALYZE_ALL_DONE)
        tags_mod.remove_tag(store, book_id, tags_mod.EXPORT_DONE)
    except Exception:  # noqa: BLE001
        pass
    payload: dict[str, Any] = {"config": body.get("config") or {}}
    if step == "STYLE_SAMPLE":
        # 重做整体文风：不继承上一轮游标、不跳过已 sampled 章节
        payload["force_full"] = True
    snapshot = store.latest_snapshot(book_id)
    numbers = sorted({int(c["chapter_number"]) for c in store.list_chapters(int(snapshot["id"]))}) \
        if snapshot else []
    if step in ("ADULT_SCENE", "CRAFT_SCENE") and numbers and not body.get("chapter_numbers"):
        payload["chapter_numbers"] = numbers
    if step == "OUTLINE_RANGE" and numbers and not (
            body.get("chapter_start") is not None or body.get("chapter_end") is not None):
        payload["chapter_start"] = numbers[0]
        payload["chapter_end"] = numbers[-1]
    _mark_priority(book_id)
    try:
        task = adaptive_routes.get_runner(settings).submit_task(book_id, step, payload=payload)
    except Exception as exc:  # noqa: BLE001
        return {"started": False, "step": step, "invalidated_assets": len(invalidated),
                "message": "提交重做任务失败：" + str(exc)[:200]}
    threading.Thread(
        target=_finalize_worker,
        args=(settings, book_id, str(task.get("task_id") or "") or None),
        daemon=True, name=f"novel-rag-finalize-{book_id}",
    ).start()
    return {
        "started": True, "step": step, "task_id": task.get("task_id"),
        "task_type": task.get("task_type"), "invalidated_assets": len(invalidated),
        "message": f"已重做 {step}：旧成果标失效 {len(invalidated)} 个，新任务已排队。",
    }

# ------------------------------------------------------------------ 全库一键全分析
_GLOBAL_LOCK = threading.Lock()
_GLOBAL_STATE: dict[str, Any] = {
    "running": False, "stopped": False, "started_at": "", "finished_at": "",
    "total": 0, "finished_count": 0, "current": None, "items": [], "error": "",
    "priority_books": [], "stop_reason": "",
}


def _now_iso() -> str:
    import datetime as _dt
    return _dt.datetime.utcnow().isoformat() + "Z"


def _library_targets(store: Any) -> list[dict[str, Any]]:
    """资料库里参与全量分析的书：排除「待删」（mark=trash）。"""
    try:
        with store.engine.connect() as connection:
            rows = connection.execute(text(
                "select b.id, b.title, coalesce(m.mark, '') as mark "
                "from books b left join book_marks m on m.book_id = b.id order by b.id"
            )).mappings().all()
    except Exception:  # noqa: BLE001
        with store.engine.connect() as connection:
            rows = connection.execute(text("select id, title from books order by id")).mappings().all()
    return [dict(r) for r in rows if str(r.get("mark") or "") != "trash"]


def _global_status_payload() -> dict[str, Any]:
    with _GLOBAL_LOCK:
        return json.loads(json.dumps(_GLOBAL_STATE, default=str))


def _set_global(**kwargs: Any) -> None:
    with _GLOBAL_LOCK:
        _GLOBAL_STATE.update(kwargs)


def _global_item_update(book_id: int, **fields: Any) -> None:
    with _GLOBAL_LOCK:
        for item in _GLOBAL_STATE.get("items") or []:
            if int(item.get("book_id") or 0) == int(book_id):
                item.update(fields)
                break


def _mark_priority(book_id: int) -> None:
    """用户手动起的单本分析 → 记进优先表：全库调度在看到它结束之前让路（2026-12-19）。"""

    with _GLOBAL_LOCK:
        prio = [int(b) for b in (_GLOBAL_STATE.get("priority_books") or [])]
        if int(book_id) not in prio:
            prio.append(int(book_id))
        _GLOBAL_STATE["priority_books"] = prio


def mark_library_stopped(reason: str = "") -> bool:
    """把全库调度标成「已停」（供 /control/stop 复用）；返回之前是否在跑。"""

    with _GLOBAL_LOCK:
        running = bool(_GLOBAL_STATE.get("running"))
        if running:
            _GLOBAL_STATE["stopped"] = True
            if reason:
                _GLOBAL_STATE["stop_reason"] = reason
    return running


def resume_library_analyze_all(settings: Settings) -> dict[str, Any] | None:
    """「继续」：全库调度曾被停掉（stopped 且不在跑）→ 从剩下的书接着补（已完成的不重跑）。"""

    with _GLOBAL_LOCK:
        stopped = bool(_GLOBAL_STATE.get("stopped")) and not bool(_GLOBAL_STATE.get("running"))
    if not stopped:
        return None
    return start_library_analyze_all(settings)


def missing_books_summary() -> list[dict[str, Any]]:
    """还有缺失步骤、且此刻没有在跑的书（/control/resume 用来判断「有没有东西可补」）。"""

    store = _store()
    out: list[dict[str, Any]] = []
    for r in _library_targets(store):
        a = assess_book(store, int(r["id"]))
        missing = a.get("missing_steps") or []
        if missing and not a.get("active"):
            out.append({"book_id": int(r["id"]), "title": r.get("title") or "",
                        "missing_steps": missing})
    return out


def _book_has_active(store: Any, book_id: int) -> bool:
    assessment = assess_book(store, book_id)
    if assessment.get("active_pipeline"):
        return True
    # 暂停中的任务也算「占着」：全库调度看到 paused 要先停手等「继续」，不许另起新任务
    return any(str(t.get("status")) in ("pending", "running", "paused")
               for t in (assessment.get("tasks") or [])
               if str(t.get("task_type")) != "PIPELINE")


def _global_worker(settings: Settings, actor_rows: list[dict[str, Any]]) -> None:
    """后台串行：逐本等待在跑任务结束 → 检查缺失 → 只补缺失步骤 → 等流水线结束 → 下一本。"""
    try:
        store = _store()
        runner = adaptive_routes.get_runner(settings)
        for row in actor_rows:
            book_id = int(row["id"])
            # 单本优先：用户在单本页手动点的分析没跑完之前，全库调度不启动下一本（让路）
            while True:
                with _GLOBAL_LOCK:
                    if _GLOBAL_STATE.get("stopped"):
                        break
                    prio = [int(b) for b in (_GLOBAL_STATE.get("priority_books") or [])]
                prio = [b for b in prio if b != book_id and _book_has_active(store, b)]
                with _GLOBAL_LOCK:
                    _GLOBAL_STATE["priority_books"] = prio
                if not prio:
                    break
                _global_item_update(book_id, status="waiting",
                                    message="让路给单本分析 #" + ",".join(str(b) for b in prio))
                time.sleep(5)
            with _GLOBAL_LOCK:
                if _GLOBAL_STATE.get("stopped"):
                    break
                _GLOBAL_STATE["current"] = {"book_id": book_id, "title": row.get("title") or ""}
            _global_item_update(book_id, status="checking")
            # 等这本书当前正在跑的活干完，再补它缺的步骤
            while True:
                with _GLOBAL_LOCK:
                    if _GLOBAL_STATE.get("stopped"):
                        break
                if not _book_has_active(store, book_id):
                    break
                # 只有暂停中的任务（没有 pending/running）时，全库调度会把书永远等下去：
                # 全库一键分析本身就是要接着跑，这里把暂停的任务恢复起来再等它结束。
                try:
                    active = store.list_tasks(book_id, status="running", limit=50) + \
                        store.list_tasks(book_id, status="pending", limit=50)
                    paused_rows = store.list_tasks(book_id, status="paused", limit=50)
                    paused_rows = [t for t in paused_rows
                                   if str(t.get("task_type") or "") != "PIPELINE"]
                    if paused_rows and not active:
                        resumed = runner.resume_book(book_id)
                        _global_item_update(
                            book_id, status="waiting",
                            message="已恢复 %d 个暂停任务，等待结束后补缺"
                                    % len((resumed or {}).get("resumed_tasks") or []))
                        time.sleep(5)
                        continue
                except Exception:  # noqa: BLE001
                    pass
                _global_item_update(book_id, status="waiting",
                                    message="本书已有任务在运行，等待结束后补缺")
                time.sleep(5)
            with _GLOBAL_LOCK:
                stopped = bool(_GLOBAL_STATE.get("stopped"))
            if stopped:
                _global_item_update(book_id, status="cancelled",
                                    message="已停止调度（点「继续」可接着跑）")
                break
            assessment = assess_book(store, book_id)
            missing = assessment.get("missing_steps") or []
            def _stopped() -> bool:
                with _GLOBAL_LOCK:
                    return bool(_GLOBAL_STATE.get("stopped"))
            if not missing:
                if assessment.get("export_done"):
                    _global_item_update(book_id, status="done", missing_steps=[],
                                        message="已完成且有导出包，跳过")
                    with _GLOBAL_LOCK:
                        _GLOBAL_STATE["finished_count"] = int(_GLOBAL_STATE.get("finished_count") or 0) + 1
                    continue
                _global_item_update(book_id, status="exporting", missing_steps=[],
                                    message="所有步骤已完成，正在检查文戏/性爱戏缺章并生成导出包")
                result = finalize_book_export(store, settings, runner, book_id, should_stop=_stopped)
                if _stopped():
                    _global_item_update(book_id, status="stopped", message="已停止调度")
                    break
                if result.get("ok"):
                    _global_item_update(book_id, status="done", missing_steps=[],
                                        message="已完成并生成导出包")
                else:
                    _global_item_update(book_id, status="failed", missing_steps=[],
                                        message=str(result.get("error") or "导出失败")[:300])
                with _GLOBAL_LOCK:
                    _GLOBAL_STATE["finished_count"] = int(_GLOBAL_STATE.get("finished_count") or 0) + 1
                continue
            _global_item_update(book_id, status="queued", missing_steps=missing,
                                message="已启动补齐（缺步骤 + 章节级缺章）：" + "、".join(missing))
            try:
                fill_res = fill_book(store, settings, runner, book_id, should_stop=_stopped)
            except Exception as exc:  # noqa: BLE001
                _global_item_update(book_id, status="failed", message=str(exc)[:200])
                with _GLOBAL_LOCK:
                    _GLOBAL_STATE["finished_count"] = int(_GLOBAL_STATE.get("finished_count") or 0) + 1
                continue
            if _stopped():
                _global_item_update(book_id, status="stopped", message="已停止调度")
                break
            if not fill_res.get("ok"):
                _global_item_update(book_id, status="failed", missing_steps=missing,
                                    message=str(fill_res.get("error") or "补齐失败")[:300])
                with _GLOBAL_LOCK:
                    _GLOBAL_STATE["finished_count"] = int(_GLOBAL_STATE.get("finished_count") or 0) + 1
                continue
            _global_item_update(book_id, status="exporting", missing_steps=missing,
                                message="补齐完成，正在生成导出包")
            result = finalize_book_export(store, settings, runner, book_id, should_stop=_stopped)
            if _stopped():
                _global_item_update(book_id, status="stopped", message="已停止调度")
                break
            if result.get("ok"):
                _global_item_update(book_id, status="done", message="补齐并生成导出包完成")
            else:
                _global_item_update(book_id, status="failed",
                                    message=str(result.get("error") or "导出失败")[:300])
            with _GLOBAL_LOCK:
                _GLOBAL_STATE["finished_count"] = int(_GLOBAL_STATE.get("finished_count") or 0) + 1
    except Exception as exc:  # noqa: BLE001
        _set_global(error=str(exc)[:300])
    finally:
        _set_global(running=False, finished_at=_now_iso(), current=None)


@router.post("/library/analyze-all")
def start_library_analyze_all(settings: Settings = Depends(get_app_settings)) -> dict[str, Any]:
    """全库一键全分析：对资料库所有书（不含待删）逐本检查并补齐缺失步骤（后台串行）。"""
    with _GLOBAL_LOCK:
        running = bool(_GLOBAL_STATE.get("running"))
    if running:
        return {"started": False, "already_running": True,
                "message": "全库一键全分析已在运行", "status": _global_status_payload()}
    store = _store()
    rows = _library_targets(store)
    items = [{"book_id": int(r["id"]), "title": r.get("title") or "", "status": "pending",
              "missing_steps": [], "pipeline_task_id": None, "message": ""} for r in rows]
    with _GLOBAL_LOCK:
        _GLOBAL_STATE.clear()
        _GLOBAL_STATE.update({"running": True, "stopped": False, "started_at": _now_iso(),
                              "finished_at": "", "total": len(items), "finished_count": 0,
                              "current": None, "items": items, "error": "",
                              "priority_books": [], "stop_reason": ""})
    threading.Thread(target=_global_worker, args=(settings, rows), daemon=True,
                     name="novel-rag-library-analyze-all").start()
    return {"started": True, "total": len(items),
            "message": f"已启动全库一键全分析：共 {len(items)} 本书（后台串行，缺哪步补哪步）"}


@router.post("/library/analyze-all/stop")
def stop_library_analyze_all(body: dict[str, Any] = Body(default={}),
                             settings: Settings = Depends(get_app_settings)) -> dict[str, Any]:
    """停止调度：不再启动下一本；默认同时停掉当前正在跑的那本书（取消任务），把车道立刻空出来。"""

    body = body or {}
    cancel_current = bool(body.get("cancel_current", True))
    with _GLOBAL_LOCK:
        running = bool(_GLOBAL_STATE.get("running"))
        current = dict(_GLOBAL_STATE.get("current") or {}) or None
        if running:
            _GLOBAL_STATE["stopped"] = True
            _GLOBAL_STATE["stop_reason"] = "用户点停止调度"
    cancelled: list[str] = []
    current_book = int((current or {}).get("book_id") or 0)
    if running and cancel_current and current_book:
        try:
            runner = adaptive_routes.get_runner(settings)
            out = runner.stop_book(current_book)
            cancelled = [str(t) for t in (out.get("cancelled_tasks") or [])]
        except Exception:  # noqa: BLE001
            cancelled = []
        _global_item_update(current_book, status="cancelled",
                            message=f"已停止调度并停掉当前书（取消 {len(cancelled)} 个任务）")
    if not running:
        message = "当前没有全库全分析在运行。"
    elif current_book and cancel_current:
        message = f"已停止调度，并停掉当前书 #{current_book}（取消 {len(cancelled)} 个任务）；点「继续」可接着跑。"
    else:
        message = "已请求停止调度：不再启动下一本，当前正在跑的书会跑完。"
    return {"ok": True, "running": running, "stopped": True,
            "current_book": current_book, "cancelled_tasks": cancelled,
            "cancel_current": cancel_current, "message": message}


@router.get("/library/analyze-all/status")
def library_analyze_all_status() -> dict[str, Any]:
    return _global_status_payload()


@router.get("/library/analyze-all/preview")
def preview_library_analyze_all() -> dict[str, Any]:
    """只读预览：列出资料库每本书缺哪些步骤（不启动任何任务）。"""
    store = _store()
    rows = _library_targets(store)
    out: list[dict[str, Any]] = []
    for r in rows:
        a = assess_book(store, int(r["id"]))
        missing = a.get("missing_steps") or []
        out.append({
            "book_id": int(r["id"]), "title": r.get("title") or "",
            "missing_steps": missing,
            "missing_labels": [_STEP_BY_KEY.get(s, (s, s))[1] for s in missing],
            "active": bool(a.get("active")),
        })
    return {
        "total": len(out),
        "books_need_analysis": sum(1 for x in out if x["missing_steps"]),
        "books_complete": sum(1 for x in out if not x["missing_steps"]),
        "books": out,
    }

# ------------------------------------------------------------------ 全库独立年龄锚定
_AGE_LOCK = threading.RLock()
_AGE_STATE: dict[str, Any] = {
    "running": False, "stopped": False, "started_at": "", "finished_at": "",
    "total": 0, "finished_count": 0, "current": None, "items": [], "error": "",
    "stop_reason": "",
}


def _age_status_payload() -> dict[str, Any]:
    with _AGE_LOCK:
        return json.loads(json.dumps(_AGE_STATE, default=str))


def _set_age(**kwargs: Any) -> None:
    with _AGE_LOCK:
        _AGE_STATE.update(kwargs)


def _age_item_update(book_id: int, **fields: Any) -> None:
    with _AGE_LOCK:
        for item in _AGE_STATE.get("items") or []:
            if int(item.get("book_id") or 0) == int(book_id):
                item.update(fields)
                break


def _age_worker(settings: Settings, rows: list[dict[str, Any]]) -> None:
    try:
        store = _store()
        runner = adaptive_routes.get_runner(settings)
        for row in rows:
            book_id = int(row["id"])
            with _AGE_LOCK:
                if _AGE_STATE.get("stopped"):
                    break
                _AGE_STATE["current"] = {"book_id": book_id, "title": row.get("title") or ""}
            _age_item_update(book_id, status="checking")
            try:
                done = tags_mod.age_anchor_done(store, book_id)
            except Exception:  # noqa: BLE001
                done = False
            if done:
                _age_item_update(book_id, status="skipped", message="已做过年龄锚定，跳过")
                with _AGE_LOCK:
                    _AGE_STATE["finished_count"] = int(_AGE_STATE.get("finished_count") or 0) + 1
                continue
            while True:
                with _AGE_LOCK:
                    if _AGE_STATE.get("stopped"):
                        break
                if not _book_has_active(store, book_id):
                    break
                _age_item_update(book_id, status="waiting", message="本书已有任务在运行，等待结束")
                time.sleep(5)
            with _AGE_LOCK:
                stopped = bool(_AGE_STATE.get("stopped"))
            if stopped:
                _age_item_update(book_id, status="cancelled", message="已停止调度")
                break
            try:
                done = tags_mod.age_anchor_done(store, book_id)
            except Exception:  # noqa: BLE001
                done = False
            if done:
                _age_item_update(book_id, status="skipped", message="已做过年龄锚定，跳过")
                with _AGE_LOCK:
                    _AGE_STATE["finished_count"] = int(_AGE_STATE.get("finished_count") or 0) + 1
                continue
            try:
                task = runner.submit_task(book_id, "AGE_ANCHOR", payload={})
            except Exception as exc:  # noqa: BLE001
                _age_item_update(book_id, status="failed", message=str(exc)[:200])
                with _AGE_LOCK:
                    _AGE_STATE["finished_count"] = int(_AGE_STATE.get("finished_count") or 0) + 1
                continue
            task_id = str(task.get("task_id") or "")
            _age_item_update(book_id, status="queued", task_id=task_id, message="已排队：年龄锚定器")
            with _AGE_LOCK:
                if isinstance(_AGE_STATE.get("current"), dict):
                    _AGE_STATE["current"]["task_id"] = task_id
            final_status = "unknown"
            error = ""
            while True:
                current = store.get_task(task_id) or {}
                final_status = str(current.get("status") or "")
                error = str(current.get("error") or "")
                if final_status in ("completed", "failed", "cancelled"):
                    break
                with _AGE_LOCK:
                    if _AGE_STATE.get("stopped"):
                        break
                time.sleep(5)
            if final_status not in ("completed", "failed", "cancelled"):
                _age_item_update(book_id, status="cancelled", message="已停止调度；本书年龄锚定仍在后台跑")
                break
            if final_status == "completed":
                _age_item_update(book_id, status="done", task_id=task_id, message="年龄锚定完成")
            elif final_status == "failed":
                _age_item_update(book_id, status="failed", task_id=task_id, message=error[:200] or "年龄锚定失败")
            else:
                _age_item_update(book_id, status="cancelled", task_id=task_id, message="任务已取消")
            with _AGE_LOCK:
                _AGE_STATE["finished_count"] = int(_AGE_STATE.get("finished_count") or 0) + 1
    except Exception as exc:  # noqa: BLE001
        _set_age(error=str(exc)[:300])
    finally:
        _set_age(running=False, finished_at=_now_iso(), current=None)


@router.post("/library/age-anchor/run")
def start_library_age_anchor(settings: Settings = Depends(get_app_settings)) -> dict[str, Any]:
    """全库独立年龄锚定：扫描资料库全部书，只对还没做过年龄锚定的书跑 AGE_ANCHOR。"""

    with _AGE_LOCK:
        if _AGE_STATE.get("running"):
            return {"started": False, "already_running": True,
                    "message": "全库年龄锚定已在运行", "status": _age_status_payload()}
    store = _store()
    rows = _library_targets(store)
    items = [{"book_id": int(r["id"]), "title": r.get("title") or "", "status": "pending",
              "task_id": None, "message": ""} for r in rows]
    with _AGE_LOCK:
        _AGE_STATE.clear()
        _AGE_STATE.update({"running": True, "stopped": False, "started_at": _now_iso(),
                           "finished_at": "", "total": len(items), "finished_count": 0,
                           "current": None, "items": items, "error": "", "stop_reason": ""})
    threading.Thread(target=_age_worker, args=(settings, rows), daemon=True,
                     name="novel-rag-age-anchor-all").start()
    return {"started": True, "total": len(items),
            "message": f"已启动全库年龄锚定：共 {len(items)} 本书（只对未锚定的书处理，后台串行）"}


@router.post("/library/age-anchor/stop")
def stop_library_age_anchor(settings: Settings = Depends(get_app_settings)) -> dict[str, Any]:
    with _AGE_LOCK:
        running = bool(_AGE_STATE.get("running"))
        current = dict(_AGE_STATE.get("current") or {}) or None
        if running:
            _AGE_STATE["stopped"] = True
            _AGE_STATE["stop_reason"] = "用户点停止"
    cancelled: list[str] = []
    current_book = int((current or {}).get("book_id") or 0)
    own_task = str((current or {}).get("task_id") or "")
    if running and own_task:
        try:
            runner = adaptive_routes.get_runner(settings)
            if runner.cancel_task(own_task) is not None:
                cancelled = [own_task]
        except Exception:  # noqa: BLE001
            cancelled = []
        if current_book:
            _age_item_update(current_book, status="cancelled",
                             message=f"已停止并取消 {len(cancelled)} 个任务")
    elif running and current_book:
        _age_item_update(current_book, status="cancelled", message="已停止调度")
    return {"ok": True, "running": running, "stopped": True, "current_book": current_book,
            "cancelled_tasks": cancelled,
            "message": "已停止全库年龄锚定" if running else "当前没有全库年龄锚定在运行。"}


@router.get("/library/age-anchor/status")
def library_age_anchor_status() -> dict[str, Any]:
    return _age_status_payload()
