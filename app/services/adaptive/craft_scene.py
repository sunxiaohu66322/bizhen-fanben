"""文戏 / 性爱戏两类写作技法细读（CRAFT_SCENE）：独立任务，产出可回查的技法资产。

剧情内容只有两大类，不是三类：
- 文戏：除性爱内容以外、推动剧情的全部内容（对话功能、潜台词、关系张力、情绪推进、
  冲突升级、信息释放、日常铺垫、场景与章节的连接转场、节奏留白等）；
- 性爱戏（原需求里的「武戏/婚戏/荤戏」是同音误写）：性爱相关的全部内容，包括大篇幅性爱/
  露骨场景、前戏，以及仅一两句话提升色情氛围的性爱镜头/点缀镜头描写；分析其写法：切入、
  前戏升级、动作与身体描写、感官、床笫对话、镜头感、露骨程度、收束转场等；
- 抽样：默认前密后疏（复用 adaptive.sampling），也可按 chapter_start/chapter_end 只跑范围；
- 证据：每条 observation 的 example 必须经 store.verify_excerpt 回查原文；查不到记 unverified；
- 资产：wenxi_chapter / xingxi_chapter（逐章细读）+ wenxi_profile / xingxi_profile（技法档案，
  由逐章观察确定性聚合，避免合并模型超长/截断影响主产物）；
- 不要求全书精读，未覆盖章节在覆盖说明里如实标注。
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from typing import Any, Callable

from app.services.adaptive import sampling
from app.services import run_log
from app.services.adaptive.store import AdaptiveStore

_CRAFT_VERSION = "craft-v2"
_KINDS: tuple[dict[str, Any], ...] = (
    {"kind": "wenxi", "prompt": "WENXI_ANALYSIS", "chapter_type": "wenxi_chapter",
     "profile_type": "wenxi_profile", "label": "文戏"},
    {"kind": "xingxi", "prompt": "XINGXI_ANALYSIS", "chapter_type": "xingxi_chapter",
     "profile_type": "xingxi_profile", "label": "性爱戏"},
)


def _obj(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            data = json.loads(value)
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            return {}
    return {}


def _arr(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            data = json.loads(value)
            return data if isinstance(data, list) else []
        except Exception:  # noqa: BLE001
            return []
    return []


def _text(value: Any, limit: int = 240) -> str:
    return str(value or "").strip()[:limit]


def _texts(value: Any, *, limit: int = 8, each: int = 160) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value[:limit]:
        s = _text(item, each)
        if s and s not in out:
            out.append(s)
    return out


def _conf(value: Any) -> str:
    v = str(value or "").strip().lower()
    return v if v in {"high", "medium", "low"} else "medium"


def select_chapters(store: AdaptiveStore, snapshot_id: int, config: dict[str, Any],
                    chapter_start: int | None = None, chapter_end: int | None = None,
                    chapter_numbers: list[int] | None = None,
                    chapter_ids: list[str] | None = None) -> tuple[list[dict[str, Any]], str]:
    chapters = store.list_chapters(snapshot_id)
    if not chapters:
        return [], "sampled"
    if chapter_ids:
        wanted_ids = {str(x) for x in chapter_ids}
        selected = sorted((c for c in chapters if str(c["chapter_id"]) in wanted_ids),
                          key=lambda c: (int(c["chapter_number"]), str(c["chapter_id"])))
        return selected, "requested_range"
    if chapter_numbers:
        # 只跑这些章节号（补齐用：已覆盖章节不动）
        wanted = {int(x) for x in chapter_numbers}
        selected = sorted((c for c in chapters if int(c["chapter_number"]) in wanted),
                          key=lambda c: int(c["chapter_number"]))
        return selected, "requested_range"
    if chapter_start is not None or chapter_end is not None:
        lo = int(chapter_start or 1)
        hi = int(chapter_end or 10 ** 9)
        selected = sorted((c for c in chapters if lo <= int(c["chapter_number"]) <= hi),
                          key=lambda c: int(c["chapter_number"]))
        return selected, "requested_range"
    craft_cfg = config.get("craft_scene") or {}
    plan_cfg = {"style_sampling": craft_cfg.get("sampling") or {
        "initial_sample_chapters": 8, "normal_sample_budget": 16,
        "max_sample_budget": 32, "batch_size": 4,
        "phase_weights": {"first_third": 0.65, "second_third": 0.25, "final_third": 0.10},
        "opening_priority": {"enabled": True, "preferred_range": [1, 120]},
        "ending_sampling": {"required": False, "force_last_chapter": False},
    }}
    plan = sampling.sample_plan(len(chapters), plan_cfg)
    by_num = {int(c["chapter_number"]): c for c in chapters}
    ordered: list[dict[str, Any]] = []
    seen: set[int] = set()
    for item in plan.get("chapters") or []:
        num = int(item.get("chapter_number") or 0)
        if num in by_num and num not in seen and not by_num[num].get("duplicate_candidate"):
            ordered.append(by_num[num])
            seen.add(num)
    return ordered, "sampled"


def build_material(chapter: dict[str, Any], limit: int = 3600) -> str:
    text = str(chapter.get("text") or "")
    if not text.strip():
        return ""
    start_line = int(chapter.get("start_line") or 1)
    lines = text.splitlines()
    numbered = [(start_line + idx, line) for idx, line in enumerate(lines) if line.strip() or idx == 0]
    total = sum(len(line) + 6 for _, line in numbered)
    if total <= limit:
        chosen = numbered
    else:
        head: list[tuple[int, str]] = []
        tail: list[tuple[int, str]] = []
        budget = limit
        for item in numbered:
            cost = len(item[1]) + 6
            if cost > budget * 0.55:
                break
            head.append(item)
            budget -= cost
        for item in reversed(numbered):
            cost = len(item[1]) + 6
            if cost > budget:
                break
            tail.insert(0, item)
            budget -= cost
        chosen = head + [(-1, "……（中间省略，仅保留前段与后段原文）……")] + tail
    return "\n".join(f"{line_no}: {line}" if line_no >= 0 else line for line_no, line in chosen)[: limit + 80]


def _normalise_obs(raw: dict[str, Any], *, store: AdaptiveStore, snapshot_id: int,
                   chapter_id: str, limit: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    observations: list[dict[str, Any]] = []
    refs: list[dict[str, Any]] = []
    dropped = 0
    items = raw.get("observations") if isinstance(raw.get("observations"), list) else []
    for item in items[:limit]:
        if not isinstance(item, dict):
            continue
        dimension = _text(item.get("dimension"), 40) or "其他"
        finding = _text(item.get("finding"), 240)
        if not finding:
            continue
        example = _text(item.get("example") or item.get("evidence"), 120)
        verified = False
        match: dict[str, Any] | None = None
        if example:
            match = store.verify_excerpt(snapshot_id, example, chapter_id=chapter_id)
            if match:
                verified = True
                if len(refs) < 10:
                    refs.append(match)
            else:
                dropped += 1
        observations.append({
            "dimension": dimension,
            "finding": finding,
            "example": example,
            "evidence_verified": verified,
            "effect": _text(item.get("effect"), 160),
            "reusable_technique": _text(item.get("reusable_technique"), 200),
            "confidence": _conf(item.get("confidence")),
        })
    return observations, refs, dropped


def _material_stats(chapter: dict[str, Any], material: str) -> str:
    return (f"章节 {chapter.get('chapter_id')}，第 {chapter.get('chapter_number')} 章，"
            f"源文 {len(str(chapter.get('text') or ''))} 字符，行 {chapter.get('start_line')}-{chapter.get('end_line')}；"
            f"本次投喂 {len(material)} 字符")


def _aggregate_profile(*, store: AdaptiveStore, book_id: int, snapshot_id: int, source_hash: str,
                       kind_spec: dict[str, Any], total_chapters: int,
                       sampling_status: str) -> dict[str, Any]:
    label = kind_spec["label"]
    assets = [a for a in store.list_assets(book_id, asset_type=kind_spec["chapter_type"], limit=5000)
              if a.get("snapshot_id") in (None, snapshot_id)
              and str(a.get("status") or "") not in ("invalidated", "superseded")]
    chapter_rows = [(a, _obj(a.get("content"))) for a in assets]
    chapter_rows = [(a, c) for a, c in chapter_rows if c]
    chapter_rows.sort(key=lambda pair: (int(pair[1].get("chapter_number") or 0), str(pair[1].get("chapter_id") or "")))
    dims: dict[str, dict[str, Any]] = {}
    techniques: list[str] = []
    evidence_refs: list[dict[str, Any]] = []
    total_obs = 0
    verified_obs = 0
    chapter_summaries: list[dict[str, Any]] = []
    for asset, content in chapter_rows:
        obs_list = content.get("observations") if isinstance(content.get("observations"), list) else []
        total_obs += len(obs_list)
        verified_obs += sum(1 for o in obs_list if isinstance(o, dict) and o.get("evidence_verified"))
        chapter_summaries.append({
            "chapter_number": int(content.get("chapter_number") or 0),
            "chapter_title": _text(content.get("chapter_title"), 80),
            "summary": _text(content.get("summary"), 200),
            "observation_count": len(obs_list),
            "verified_count": sum(1 for o in obs_list if isinstance(o, dict) and o.get("evidence_verified")),
        })
        num = int(content.get("chapter_number") or 0)
        for obs in obs_list:
            if not isinstance(obs, dict):
                continue
            dim = _text(obs.get("dimension"), 40) or "其他"
            info = dims.setdefault(dim, {
                "dimension": dim, "findings": [], "examples": [], "effects": [],
                "techniques": [], "chapter_numbers": [], "count": 0, "verified": 0,
            })
            info["count"] += 1
            finding = _text(obs.get("finding"), 240)
            if finding and finding not in info["findings"] and len(info["findings"]) < 4:
                info["findings"].append(finding)
            effect = _text(obs.get("effect"), 160)
            if effect and effect not in info["effects"] and len(info["effects"]) < 3:
                info["effects"].append(effect)
            tech = _text(obs.get("reusable_technique"), 200)
            if tech and tech not in info["techniques"] and len(info["techniques"]) < 4:
                info["techniques"].append(tech)
            if tech and tech not in techniques and len(techniques) < 15:
                techniques.append(tech)
            example = _text(obs.get("example"), 120)
            if example and obs.get("evidence_verified") and example not in info["examples"] and len(info["examples"]) < 4:
                info["examples"].append(example)
                info["verified"] += 1
            if num and num not in info["chapter_numbers"]:
                info["chapter_numbers"].append(num)
        for ref in _arr(asset.get("evidence_refs")):
            if isinstance(ref, dict) and len(evidence_refs) < 20:
                evidence_refs.append(ref)
    dimensions = []
    for info in sorted(dims.values(), key=lambda x: (-int(x["count"]), str(x["dimension"]))):
        dimensions.append({
            "dimension": info["dimension"],
            "finding": "；".join(info["findings"])[:400],
            "examples": info["examples"],
            "effects": info["effects"],
            "reusable_techniques": info["techniques"],
            "chapter_numbers": sorted(info["chapter_numbers"]),
            "observation_count": info["count"],
            "verified_examples": info["verified"],
            "confidence": "high" if info["verified"] >= 2 else ("medium" if info["verified"] else "low"),
        })
    top_dims = "、".join(d["dimension"] for d in dimensions[:5])
    summaries = "；".join(f"第{c['chapter_number']}章：{c['summary']}" for c in chapter_summaries[:4] if c["summary"])
    overview = (f"细读 {len(chapter_rows)} 章（{sampling_status}），记录 {total_obs} 条{label}观察"
                f"（有原文证据 {verified_obs} 条），主要维度：{top_dims or '暂无'}。"
                + (f" 章节概览：{summaries}" if summaries else ""))[:600]
    content = {
        "kind": kind_spec["kind"],
        "overview": overview,
        "dimensions": dimensions,
        "reusable_techniques": techniques,
        "chapter_summaries": chapter_summaries,
        "chapters_analyzed": len(chapter_rows),
        "chapters_total": total_chapters,
        "observation_count": total_obs,
        "verified_observation_count": verified_obs,
        "sampling_status": sampling_status,
        "coverage_note": (
            f"{label}细读覆盖 {len(chapter_rows)}/{total_chapters} 章（{sampling_status}）；"
            f"未覆盖章节尚未扫描，不代表没有{label}内容。"
        ),
        "analysis_revision": _CRAFT_VERSION,
        "uncertainties": (
            ["部分章节未覆盖，结论只代表已抽样章节。"] if len(chapter_rows) < total_chapters else []
        ),
    }
    stored = store.upsert_asset(
        book_id=book_id, snapshot_id=snapshot_id, asset_type=kind_spec["profile_type"],
        key="profile", title=f"{label}技法档案", content=content,
        scope={"kind": "available_snapshot", "sampling": sampling_status,
               "chapters_total": total_chapters},
        confidence="high" if verified_obs >= 2 else ("medium" if verified_obs else "low"),
        status="source_verified" if verified_obs else "supported",
        evidence_refs=evidence_refs[:20], revision_reason=f"{label}技法档案确定性聚合",
        source_hash=source_hash,
    )
    return stored


def run_craft_scene_analysis(
    *, store: AdaptiveStore, llm: Any, book_id: int, snapshot_id: int,
    task: dict[str, Any], config: dict[str, Any],
    chapter_start: int | None = None, chapter_end: int | None = None,
    chapter_numbers: list[int] | None = None,
    chapter_ids: list[str] | None = None,
    should_continue: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    craft_cfg = config.get("craft_scene") or {}
    snapshot = store.get_snapshot(snapshot_id) or {}
    source_hash = str(snapshot.get("source_hash") or "")
    chapters, sampling_status = select_chapters(store, snapshot_id, config,
                                                 chapter_start=chapter_start, chapter_end=chapter_end,
                                                 chapter_numbers=chapter_numbers,
                                                 chapter_ids=chapter_ids)
    total_chapters = len(store.list_chapters(snapshot_id))
    cursor = dict(task.get("resume_cursor") or {})
    done: set[str] = {str(x) for x in (cursor.get("done_chapters") or [])}
    failures: list[dict[str, Any]] = list(cursor.get("failures") or [])
    max_obs = int(craft_cfg.get("max_observations", 10) or 10)
    max_chars = int(craft_cfg.get("max_chapter_chars", 3600) or 3600)
    stored_counts = {spec["kind"]: 0 for spec in _KINDS}

    def save_cursor() -> None:
        store.update_task(
            task["task_id"],
            resume_cursor={"done_chapters": sorted(done), "failures": failures,
                           "sampling_status": sampling_status},
            progress={"phase": "craft_scene", "chapters_done": len(done),
                      "chapters_total": len(chapters), "storage": dict(stored_counts)},
        )
        try:
            run_log.progress(
                "adaptive",
                f"[CRAFT_SCENE] 章节进度 {len(done)}/{len(chapters)}",
                book_id=book_id, task_id=str(task["task_id"]),
                task_type="CRAFT_SCENE", phase="craft_scene",
                chapters_done=len(done), chapters_total=len(chapters),
                storage=dict(stored_counts), failures=len(failures),
            )
        except Exception:  # noqa: BLE001
            pass

    for chapter in chapters:
        if should_continue is not None and not should_continue():
            break
        chapter_id = str(chapter["chapter_id"])
        number = int(chapter["chapter_number"])
        if chapter_id in done:
            continue
        material = build_material(chapter, limit=max_chars)
        if not material.strip():
            done.add(chapter_id)
            save_cursor()
            continue
        chapter_ok = True
        for spec in _KINDS:
            label = spec["label"]
            try:
                raw = llm.ask_json(
                    spec["prompt"],
                    variables={
                        "chapter_id": chapter_id, "chapter_number": number,
                        "chapter_title": str(chapter.get("chapter_title") or ""),
                        "stats": _material_stats(chapter, material), "body": material,
                    },
                    input_range=f"{spec['kind']}:{chapter_id}",
                )
            except Exception as exc:  # noqa: BLE001
                failures.append({"chapter_number": number, "kind": spec["kind"],
                                 "error": str(exc)[:180]})
                chapter_ok = False
                continue
            observations, refs, dropped = _normalise_obs(
                raw if isinstance(raw, dict) else {}, store=store, snapshot_id=snapshot_id,
                chapter_id=chapter_id, limit=max_obs)
            verified = sum(1 for o in observations if o["evidence_verified"])
            confidence = "high" if verified >= 2 else ("medium" if verified else "low")
            summary = _text(raw.get("summary") if isinstance(raw, dict) else "", 240)
            content = {
                "kind": spec["kind"], "label": label,
                "chapter_id": chapter_id, "chapter_number": number,
                "chapter_title": str(chapter.get("chapter_title") or ""),
                "source_revision": source_hash, "sampling_status": sampling_status,
                "analysis_revision": _CRAFT_VERSION,
                "summary": summary or ("本章未发现明显" + label if not observations else ""),
                "scene_count": int(raw.get("scene_count") or 0) if isinstance(raw, dict) else 0,
                "observations": observations,
                "observation_count": len(observations),
                "verified_count": verified,
                "dropped_evidence": dropped,
                "strongest_excerpt": _text(raw.get("strongest_excerpt") if isinstance(raw, dict) else "", 120),
                "uncertainties": _texts(raw.get("uncertainties") if isinstance(raw, dict) else [], limit=4, each=120),
                "evidence_status": "verified" if verified else "unverified",
                "confidence": confidence,
            }
            upsert = store.upsert_asset(
                book_id=book_id, snapshot_id=snapshot_id, asset_type=spec["chapter_type"],
                key=f"chapter:{chapter_id}", title=f"{label}细读 · 第{number}章",
                content=content,
                scope={"kind": "chapter", "chapters": [number], "chapter_ids": [chapter_id],
                       "sampling": sampling_status},
                confidence=confidence,
                status="source_verified" if verified else ("provisional" if observations else "supported"),
                evidence_refs=refs[:10], revision_reason=f"{label}细读",
                source_hash=source_hash,
            )
            if upsert.get("changed", True):
                stored_counts[spec["kind"]] += 1
        if chapter_ok:
            done.add(chapter_id)
        save_cursor()

    if should_continue is not None and not should_continue():
        store.update_task(task["task_id"], status="paused")
        return {"paused": True, "chapters_done": len(done), "chapters_total": len(chapters),
                "sampling_status": sampling_status, "failures": failures}

    profiles: dict[str, Any] = {}
    for spec in _KINDS:
        stored = _aggregate_profile(
            store=store, book_id=book_id, snapshot_id=snapshot_id, source_hash=source_hash,
            kind_spec=spec, total_chapters=total_chapters, sampling_status=sampling_status)
        profile_content = _obj((stored.get("asset") or {}).get("content"))
        profiles[spec["kind"]] = {
            "asset_id": stored.get("asset_id"),
            "revision": stored.get("revision"),
            "observation_count": profile_content.get("observation_count", 0),
            "verified_observation_count": profile_content.get("verified_observation_count", 0),
            "dimensions": len(profile_content.get("dimensions") or []),
            "chapters_analyzed": profile_content.get("chapters_analyzed", 0),
        }
    result = {
        "chapters_total": total_chapters,
        "chapters_requested": len(chapters),
        "chapters_processed": len(done),
        "sampling_status": sampling_status,
        "profiles": profiles,
        "failures": failures,
        "coverage_note": (
            f"文戏/性爱戏细读已处理 {len(done)}/{len(chapters)} 章（{sampling_status}，全书 {total_chapters} 章）；"
            "未覆盖章节不代表没有相关内容。"
        ),
    }
    store.update_task(task["task_id"], resume_cursor={
        "done_chapters": sorted(done), "failures": failures, "sampling_status": sampling_status,
    })
    return result


def craft_scene_status(store: AdaptiveStore, book_id: int) -> dict[str, Any]:
    snapshot = store.latest_snapshot(book_id)
    sid = int(snapshot["id"]) if snapshot else None
    assets = [a for a in store.list_assets(book_id, limit=5000)
              if sid is None or a.get("snapshot_id") in (None, sid)]
    def _one(asset_type: str) -> dict[str, Any] | None:
        return next((a for a in assets if str(a.get("asset_type")) == asset_type
                     and str(a.get("status") or "") not in ("invalidated", "superseded")), None)
    out: dict[str, Any] = {"enabled": True, "snapshot_id": sid}
    for spec in _KINDS:
        kind = spec["kind"]
        profile = _one(spec["profile_type"])
        chapters = [a for a in assets if str(a.get("asset_type")) == spec["chapter_type"]
                    and str(a.get("status") or "") not in ("invalidated", "superseded")]
        content = _obj(profile.get("content")) if profile else {}
        out[kind] = {
            "label": spec["label"],
            "profile_ready": profile is not None,
            "chapters_analyzed": int(content.get("chapters_analyzed") or 0),
            "dimensions": len(content.get("dimensions") or []),
            "observation_count": int(content.get("observation_count") or 0),
            "verified_observation_count": int(content.get("verified_observation_count") or 0),
            "chapter_assets": len(chapters),
            "coverage_note": str(content.get("coverage_note") or ""),
        }
    return out
