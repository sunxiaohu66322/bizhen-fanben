"""成人场景专项分析（ADULT_SCENE）：独立任务、独立资产、可单独调度与指定范围补充。

与通用剧情略读 / 内容元数据索引解耦，专门服务于成人向小说的拆书与写作参考：
1. 抽样：默认前密后疏（复用 adaptive.sampling 计划），也可只跑指定章节范围；
2. 识别：ADULT_SCENE_DETECT 找出章节中的成人/情色/亲密场景（不拒绝、不跳过）；
3. 细读：逐场景调用 ADULT_SCENE_ANALYZE，产出分类、叙事功能、人物关系、视角、
   节奏与篇幅、感官调度、情绪弧线、节拍、语言与直白程度、可复用荤戏写法；
4. 汇总：ADULT_SCENE_PATTERN_MERGE 归纳分类、模式库、写作特征档案，分布统计由程序计算；
5. 资产：写入通用 ar_assets（稳定 asset_id + revision + evidence_refs）：
   adult_scene_index / adult_scene_category / adult_scene_pattern /
   adult_scene_style_profile / adult_scene_distribution；
6. 证据：所有 evidence 短句必须经 store.verify_excerpt 回查原文（章节/物理行），
   查不到就丢弃并降置信度，绝不编造位置；
7. 抽样不等于全量：未分析章节不代表没有成人场景，结果里明确标注 sampling_status。
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from typing import Any, Callable

from app.services.adaptive import sampling
from app.services.adaptive.plot import is_explicit_paragraph
from app.services import run_log
from app.services.adaptive.store import AdaptiveStore

_NS = uuid.UUID("9b6a4d2c-6f51-5e4a-a2d8-3a0f6c1b7e21")
_PROMPT_REV = "adult-v2"

# 命中用于候选段落挑选：露骨词（复用 plot.is_explicit_paragraph）+ 情色/亲密暗示词
_SUGGESTIVE_RE = re.compile(
    r"吻|亲|搂|抱|抚摸|摩挲|揉|捏|舔|含住|喘息|呻吟|娇喘|呻吟|情欲|欲望|挑逗|勾引|"
    r"赤裸|裸体|全裸|半裸|内衣|内裤|胸罩|丝袜|睡裙|浴巾|浴室|床上|床单|被窝|"
    r"体温|肌肤|身体|双腿|腿间|腰间|敏感|酥麻|战栗|颤抖|湿|紧致|进入|深处|"
    r"呻吟|浪叫|呻吟|高潮|欲望|臣服|掌控|调教|捆绑|蒙眼|情趣|事后|余韵"
)


def _stable_scene_id(book_id: int, source_hash: str, chapter_id: str,
                     start_line: int, end_line: int) -> str:
    raw = f"adult-scene:{book_id}:{source_hash}:{chapter_id}:{start_line}:{end_line}"
    return str(uuid.uuid5(_NS, raw))


def _json_obj(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            data = json.loads(value)
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            return {}
    return {}


def _json_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            data = json.loads(value)
            return data if isinstance(data, list) else []
        except Exception:  # noqa: BLE001
            return []
    return []


def _text(value: Any, limit: int = 200) -> str:
    return str(value or "").strip()[:limit]


def _texts(value: Any, *, limit: int = 8, each: int = 120) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value[:limit]:
        if isinstance(item, dict):
            item = item.get("name") or item.get("text") or item.get("finding") or json.dumps(item, ensure_ascii=False)
        s = _text(item, each)
        if s and s not in out:
            out.append(s)
    return out


def _slug(text: str, limit: int = 40) -> str:
    raw = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff_-]+", "_", text or "").strip("_")
    return (raw or "unknown")[:limit]


def _clip(text: str, limit: int = 240) -> str:
    return (text or "").strip()[:limit]


# ------------------------------------------------------------------ sampling
def select_chapters(store: AdaptiveStore, snapshot_id: int, config: dict[str, Any],
                    chapter_start: int | None = None, chapter_end: int | None = None,
                    chapter_numbers: list[int] | None = None,
                    chapter_ids: list[str] | None = None) -> tuple[list[dict[str, Any]], str]:
    """返回 (按抽样/范围顺序排列的章节列表, sampling_status)。

    sampling_status: ``requested_range``（用户指定范围/指定章节号）或 ``sampled``（前密后疏抽样）。
    ``chapter_numbers``：只扫这些章节号（补漏用：不改已扫描章节、不整本重跑）。
    """

    chapters = store.list_chapters(snapshot_id)
    if not chapters:
        return [], "sampled"
    if chapter_ids:
        # 按 chapter_id 精确补齐：章号重复（合集）时不能按章号扩大到别的章
        wanted_ids = {str(x) for x in chapter_ids}
        selected = sorted(
            (c for c in chapters if str(c["chapter_id"]) in wanted_ids),
            key=lambda c: (int(c["chapter_number"]), str(c["chapter_id"])),
        )
        return selected, "requested_range"
    if chapter_numbers:
        wanted = {int(x) for x in chapter_numbers}
        selected = sorted(
            (c for c in chapters
             if int(c["chapter_number"]) in wanted and not c.get("duplicate_candidate")),
            key=lambda c: int(c["chapter_number"]),
        )
        return selected, "requested_range"
    if chapter_start is not None or chapter_end is not None:
        lo = int(chapter_start or 1)
        hi = int(chapter_end or 10 ** 9)
        selected = sorted((c for c in chapters if lo <= int(c["chapter_number"]) <= hi),
                          key=lambda c: int(c["chapter_number"]))
        return selected, "requested_range"
    adult_cfg = config.get("adult_scene") or {}
    plan_cfg = {"style_sampling": adult_cfg.get("sampling") or {
        "initial_sample_chapters": 16, "normal_sample_budget": 36,
        "max_sample_budget": 72, "batch_size": 4,
        "phase_weights": {"first_third": 0.65, "second_third": 0.25, "final_third": 0.10},
        "opening_priority": {"enabled": True, "preferred_range": [1, 120]},
        "ending_sampling": {"required": False, "force_last_chapter": False},
    }}
    total = len(chapters)
    plan = sampling.sample_plan(total, plan_cfg)
    by_number = {int(c["chapter_number"]): c for c in chapters}
    ordered: list[dict[str, Any]] = []
    seen: set[int] = set()
    for item in plan.get("chapters") or []:
        num = int(item.get("chapter_number") or 0)
        if num in by_number and num not in seen and not by_number[num].get("duplicate_candidate"):
            ordered.append(by_number[num])
            seen.add(num)
    return ordered, "sampled"


def select_candidates(paragraphs: list[dict[str, Any]],
                      limit: int = 40) -> list[dict[str, Any]]:
    """确定性挑选成人场景候选段落：露骨/情色提示段落优先，其余等距抽样。"""

    if len(paragraphs) <= limit:
        return list(paragraphs)
    flagged: list[dict[str, Any]] = []
    for p in paragraphs:
        text = str(p.get("text") or "")
        if is_explicit_paragraph(text) or _SUGGESTIVE_RE.search(text):
            flagged.append(p)
    chosen: dict[str, dict[str, Any]] = {str(p["paragraph_id"]): p for p in flagged[:max(1, limit * 2 // 3)]}
    remaining = limit - len(chosen)
    if remaining > 0:
        step = max(1, len(paragraphs) // remaining)
        for idx in range(0, len(paragraphs), step):
            p = paragraphs[idx]
            pid = str(p["paragraph_id"])
            if pid not in chosen:
                chosen[pid] = p
            if len(chosen) >= limit:
                break
    return sorted(chosen.values(), key=lambda p: int(p.get("paragraph_index") or 0))


def _excerpt_payload(candidates: list[dict[str, Any]]) -> str:
    items = [{
        "paragraph_id": p["paragraph_id"],
        "start_line": int(p.get("start_line") or 0),
        "end_line": int(p.get("end_line") or 0),
        "text": _clip(str(p.get("text") or ""), 260),
    } for p in candidates]
    return json.dumps(items, ensure_ascii=False)


# ------------------------------------------------------------------ normalisation
def _normalise_detection(raw: dict[str, Any], candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把模型识别的场景映射回候选段落，保留真实行号/段落集合；跳过无法落地的条目。"""

    by_pid = {str(p["paragraph_id"]): p for p in candidates}
    scenes: list[dict[str, Any]] = []
    for item in (raw.get("scenes") if isinstance(raw.get("scenes"), list) else [])[:12]:
        if not isinstance(item, dict):
            continue
        pids = [str(x) for x in (item.get("paragraph_ids") or []) if str(x) in by_pid]
        if not pids:
            # 允许模型只给起止行：把落在区间内的候选段落映射回来
            sl = int(item.get("start_line") or 0)
            el = int(item.get("end_line") or sl)
            if sl:
                pids = [str(p["paragraph_id"]) for p in candidates
                        if sl <= int(p.get("end_line") or p.get("start_line") or 0)
                        and int(p.get("start_line") or 0) <= el]
        if not pids:
            continue
        rows = [by_pid[pid] for pid in pids if pid in by_pid]
        if not rows:
            continue
        combined = " ".join(str(p.get("text") or "") for p in rows)
        cls = _classification(item.get("classification"))
        cat = _text(item.get("scene_category"), 30) or "其他"
        has_cue = is_explicit_paragraph(combined) or bool(_SUGGESTIVE_RE.search(combined))
        # 普通章节误报过滤：模型判 ambiguous / 其他，且原文没有任何露骨或亲密提示词 → 不建场景
        if cls == "ambiguous" and cat in {"", "其他"} and not has_cue:
            continue
        start_line = min(int(p.get("start_line") or 0) for p in rows)
        end_line = max(int(p.get("end_line") or p.get("start_line") or 0) for p in rows)
        idxs = [int(p.get("paragraph_index") or 0) for p in rows]
        scenes.append({
            "paragraph_ids": sorted(set(pids)),
            "first_index": min(idxs), "last_index": max(idxs),
            "start_line": start_line, "end_line": end_line,
            "title": _text(item.get("title"), 40),
            "scene_category": _text(item.get("scene_category"), 30) or "其他",
            "classification": _classification(item.get("classification")),
            "participants": _texts(item.get("participants"), limit=8, each=30),
            "narrative_function": _text(item.get("narrative_function"), 100),
            "summary": _text(item.get("summary"), 160),
            "confidence": _confidence(item.get("confidence")),
        })
    # 合并重叠/相邻（段落索引连续或相交）的识别结果，避免同一场景被拆碎
    scenes.sort(key=lambda s: (s["first_index"], s["last_index"]))
    merged: list[dict[str, Any]] = []
    for scene in scenes:
        if merged and scene["first_index"] <= merged[-1]["last_index"] + 1:
            prev = merged[-1]
            prev["paragraph_ids"] = sorted(set(prev["paragraph_ids"]) | set(scene["paragraph_ids"]))
            prev["first_index"] = min(prev["first_index"], scene["first_index"])
            prev["last_index"] = max(prev["last_index"], scene["last_index"])
            prev["start_line"] = min(prev["start_line"], scene["start_line"])
            prev["end_line"] = max(prev["end_line"], scene["end_line"])
            prev["participants"] = list(dict.fromkeys((prev.get("participants") or []) + (scene.get("participants") or [])))
            prev["narrative_function"] = prev.get("narrative_function") or scene.get("narrative_function") or ""
            prev["summary"] = prev.get("summary") or scene.get("summary") or ""
            continue
        merged.append(scene)
    return merged


def _classification(value: Any) -> str:
    v = str(value or "").strip().lower()
    return v if v in {"explicit", "graphic", "suggestive", "ambiguous"} else "explicit"


def _confidence(value: Any) -> str:
    v = str(value or "").strip().lower()
    return v if v in {"high", "medium", "low"} else "medium"


def _scene_text(rows: list[dict[str, Any]], limit: int = 3600) -> str:
    lines: list[str] = []
    used = 0
    for p in rows:
        line_no = int(p.get("start_line") or 0)
        body = str(p.get("text") or "")
        chunk = f"{line_no}: {body}"
        if used + len(chunk) > limit:
            remaining = limit - used
            if remaining > 20:
                lines.append(chunk[:remaining])
            break
        lines.append(chunk)
        used += len(chunk)
    return "\n".join(lines)


def _verify_evidence(store: AdaptiveStore, snapshot_id: int, chapter_id: str,
                     excerpts: list[Any]) -> tuple[list[dict[str, Any]], int]:
    refs: list[dict[str, Any]] = []
    dropped = 0
    seen: set[str] = set()
    for raw in excerpts or []:
        ex = str(raw or "").strip()
        if not ex or len(ex) > 120:
            if ex:
                ex = ex[:120]
            else:
                continue
        if ex in seen:
            continue
        seen.add(ex)
        match = store.verify_excerpt(snapshot_id, ex, chapter_id=chapter_id)
        if not match:
            dropped += 1
            continue
        refs.append(match)
        if len(refs) >= 8:
            break
    return refs, dropped


def _normalise_analysis(raw: dict[str, Any], *, scene: dict[str, Any], chapter: dict[str, Any]) -> dict[str, Any]:
    participants = []
    for item in (raw.get("participants") if isinstance(raw.get("participants"), list) else [])[:8]:
        if isinstance(item, dict):
            participants.append({
                "name": _text(item.get("name"), 30),
                "role": _text(item.get("role"), 20),
                "agency": _text(item.get("agency"), 60),
                "state": _text(item.get("state"), 60),
            })
        elif str(item).strip():
            participants.append({"name": _text(item, 30), "role": "", "agency": "", "state": ""})
    beats = []
    for item in (raw.get("scene_beats") if isinstance(raw.get("scene_beats"), list) else [])[:12]:
        if isinstance(item, dict):
            beats.append({
                "beat": _text(item.get("beat"), 30),
                "description": _text(item.get("description"), 160),
                "evidence": _text(item.get("evidence"), 120),
            })
        elif str(item).strip():
            beats.append({"beat": _text(item, 30), "description": "", "evidence": ""})
    pacing_raw = raw.get("pacing") if isinstance(raw.get("pacing"), dict) else {}
    pacing = {
        "scene_chars": int(pacing_raw.get("scene_chars") or scene.get("scene_chars") or 0),
        "paragraph_count": int(pacing_raw.get("paragraph_count") or scene.get("paragraph_count") or 0),
        "rhythm": _text(pacing_raw.get("rhythm"), 30),
        "notes": _text(pacing_raw.get("notes"), 160),
    }
    explicit_raw = raw.get("explicit_style") if isinstance(raw.get("explicit_style"), dict) else {}
    explicit_style = {
        "directness": _text(explicit_raw.get("directness"), 30),
        "vocabulary": _texts(explicit_raw.get("vocabulary"), limit=12, each=40),
        "anaphora_or_rhythm": _text(explicit_raw.get("anaphora_or_rhythm"), 160),
        "dirty_talk": _text(explicit_raw.get("dirty_talk"), 160),
    }
    return {
        "scene_title": _text(raw.get("scene_title") or scene.get("title"), 40),
        "scene_category": _text(raw.get("scene_category") or scene.get("scene_category"), 30) or "其他",
        "classification": _classification(raw.get("classification") or scene.get("classification")),
        "participants": participants,
        "relationship_context": _text(raw.get("relationship_context"), 160),
        "narrative_function": _text(raw.get("narrative_function") or scene.get("narrative_function"), 160),
        "plot_role": _text(raw.get("plot_role"), 40),
        "location_and_atmosphere": _text(raw.get("location_and_atmosphere"), 160),
        "pov_and_narration": _text(raw.get("pov_and_narration"), 120),
        "pacing": pacing,
        "emotional_arc": _text(raw.get("emotional_arc"), 160),
        "scene_beats": beats,
        "sensory_channels": _texts(raw.get("sensory_channels"), limit=10, each=20),
        "explicit_style": explicit_style,
        "language_features": _texts(raw.get("language_features"), limit=8, each=120),
        "reusable_techniques": _texts(raw.get("reusable_techniques"), limit=8, each=120),
        "patterns": _texts(raw.get("patterns"), limit=8, each=40),
        "lead_in": _text(raw.get("lead_in"), 120),
        "exit_and_afterglow": _text(raw.get("exit_and_afterglow"), 120),
        "uncertainties": _texts(raw.get("uncertainties"), limit=4, each=120),
        "confidence": _confidence(raw.get("confidence") or scene.get("confidence")),
    }


# ------------------------------------------------------------------ main task
def run_adult_scene_detect_prefetch(
    *, store: AdaptiveStore, llm: Any, book_id: int, snapshot_id: int,
    task: dict[str, Any], config: dict[str, Any],
    chapter_start: int | None = None, chapter_end: int | None = None,
    should_continue: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """本地小模型预扫：只跑 ADULT_SCENE_DETECT 并把原始结果写入缓存。

    不写任何分析资产；后续 ADULT_SCENE 步骤用同一提示词/输入时直接命中缓存。
    """
    adult_cfg = config.get('adult_scene') or {}
    chapters, sampling_status = select_chapters(
        store, snapshot_id, config, chapter_start=chapter_start, chapter_end=chapter_end)
    cursor = dict(task.get('resume_cursor') or {})
    done: set[str] = {str(x) for x in (cursor.get('done_chapters') or [])}
    failures: list[dict[str, Any]] = list(cursor.get('failures') or [])
    max_candidates = int(adult_cfg.get('candidates_per_chapter', 40) or 40)
    excerpts_per_call = max(4, int(adult_cfg.get('excerpts_per_call', 12) or 12))
    chunks = 0

    def save_cursor() -> None:
        store.update_task(task['task_id'], resume_cursor={
            'done_chapters': sorted(done), 'failures': failures,
            'sampling_status': sampling_status,
        }, progress={
            'phase': 'adult_scene_prefetch', 'chapters_done': len(done),
            'chapters_total': len(chapters), 'chunks': chunks,
        })
        try:
            run_log.progress(
                'adaptive', f'[ADULT_SCENE_PREFETCH] 预扫 {len(done)}/{len(chapters)} 章',
                book_id=book_id, task_id=str(task['task_id']),
                task_type='ADULT_SCENE_PREFETCH', phase='adult_scene_prefetch',
                chapters_done=len(done), chapters_total=len(chapters),
                chunks=chunks, failures=len(failures),
            )
        except Exception:  # noqa: BLE001
            pass

    for chapter in chapters:
        if should_continue is not None and not should_continue():
            break
        chapter_id = str(chapter['chapter_id'])
        number = int(chapter['chapter_number'])
        if chapter_id in done:
            continue
        paragraphs = store.list_paragraphs(snapshot_id, chapter_id)
        candidates = select_candidates(paragraphs, limit=max_candidates)
        if not candidates:
            done.add(chapter_id)
            save_cursor()
            continue
        failed = False
        for offset in range(0, len(candidates), excerpts_per_call):
            chunk = candidates[offset:offset + excerpts_per_call]
            try:
                llm.ask_json(
                    'ADULT_SCENE_DETECT',
                    variables={'chapter_number': number, 'excerpts': _excerpt_payload(chunk)},
                    input_range=f"adult_detect:{chapter_id}:{chunk[0]['paragraph_id']}-{chunk[-1]['paragraph_id']}",
                    allow_fallback=False,
                )
            except Exception as exc:  # noqa: BLE001
                failures.append({'chapter_number': number, 'stage': 'detect', 'error': str(exc)[:160]})
                failed = True
                break
            chunks += 1
        if failed:
            continue
        done.add(chapter_id)
        save_cursor()

    if should_continue is not None and not should_continue():
        store.update_task(task['task_id'], status='paused')
        return {'paused': True, 'chapters_done': len(done), 'chapters_total': len(chapters)}
    summary = {
        'chapters_total': len(chapters), 'chapters_done': len(done),
        'chunks': chunks, 'failures': failures, 'sampling_status': sampling_status,
        'note': '只做成人场景识别预扫并写缓存，不生成场景资产；ADULT_SCENE 阶段直接复用。',
    }
    store.update_task(task['task_id'], status='completed', result=summary, finished=True,
                      resume_cursor={'done_chapters': sorted(done), 'failures': failures,
                                     'sampling_status': sampling_status})
    return summary


def run_adult_scene_analysis(
    *, store: AdaptiveStore, llm: Any, book_id: int, snapshot_id: int,
    task: dict[str, Any], config: dict[str, Any],
    chapter_start: int | None = None, chapter_end: int | None = None,
    chapter_numbers: list[int] | None = None,
    chapter_ids: list[str] | None = None,
    should_continue: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """执行成人场景专项分析（独立任务，可暂停/续跑/指定章节范围）。"""

    adult_cfg = config.get("adult_scene") or {}
    snapshot = store.get_snapshot(snapshot_id) or {}
    source_hash = str(snapshot.get("source_hash") or "")
    chapters, sampling_status = select_chapters(
        store, snapshot_id, config, chapter_start=chapter_start, chapter_end=chapter_end,
        chapter_numbers=chapter_numbers, chapter_ids=chapter_ids)
    total_chapters = len(store.list_chapters(snapshot_id))
    cursor = dict(task.get("resume_cursor") or {})
    done: set[str] = {str(x) for x in (cursor.get("done_chapters") or [])}
    failures: list[dict[str, Any]] = list(cursor.get("failures") or [])
    scene_ids: list[str] = [str(x) for x in (cursor.get("scene_ids") or [])]
    chapters_with_scene: set[int] = {int(x) for x in (cursor.get("chapters_with_scene") or [])}
    max_candidates = int(adult_cfg.get("candidates_per_chapter", 40) or 40)
    excerpts_per_call = max(4, int(adult_cfg.get("excerpts_per_call", 12) or 12))
    max_scene_chars = int(adult_cfg.get("max_scene_chars", 3600) or 3600)

    def save_cursor() -> None:
        store.update_task(
            task["task_id"],
            resume_cursor={
                "done_chapters": sorted(done), "failures": failures,
                "scene_ids": scene_ids, "chapters_with_scene": sorted(chapters_with_scene),
                "sampling_status": sampling_status,
            },
            progress={
                "phase": "adult_scene", "chapters_done": len(done),
                "chapters_total": len(chapters), "scenes": len(scene_ids),
            },
        )
        try:
            run_log.progress(
                "adaptive",
                f"[ADULT_SCENE] 章节进度 {len(done)}/{len(chapters)}",
                book_id=book_id, task_id=str(task["task_id"]),
                task_type="ADULT_SCENE", phase="adult_scene",
                chapters_done=len(done), chapters_total=len(chapters),
                scenes=len(scene_ids), failures=len(failures),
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
        paragraphs = store.list_paragraphs(snapshot_id, chapter_id)
        candidates = select_candidates(paragraphs, limit=max_candidates)
        if not candidates:
            done.add(chapter_id)
            save_cursor()
            continue
        detected: list[dict[str, Any]] = []
        chapter_failed = False
        for offset in range(0, len(candidates), excerpts_per_call):
            chunk = candidates[offset:offset + excerpts_per_call]
            try:
                raw = llm.ask_json(
                    "ADULT_SCENE_DETECT",
                    variables={"chapter_number": number, "excerpts": _excerpt_payload(chunk)},
                    input_range=f"adult_detect:{chapter_id}:{chunk[0]['paragraph_id']}-{chunk[-1]['paragraph_id']}",
                )
            except Exception as exc:  # noqa: BLE001
                failures.append({"chapter_number": number, "stage": "detect", "error": str(exc)[:160]})
                chapter_failed = True
                break
            detected.extend(_normalise_detection(raw, chunk))
        if chapter_failed:
            continue
        # 再次合并（不同 chunk 可能识别到同一连续场景）
        detected = _normalise_detection({"scenes": [{
            "paragraph_ids": s["paragraph_ids"],
            "start_line": s["start_line"], "end_line": s["end_line"],
            "title": s.get("title"), "scene_category": s.get("scene_category"),
            "classification": s.get("classification"), "participants": s.get("participants"),
            "narrative_function": s.get("narrative_function"), "summary": s.get("summary"),
            "confidence": s.get("confidence"),
        } for s in detected]}, candidates)
        by_pid = {str(p["paragraph_id"]): p for p in paragraphs}
        chapter_ok = True
        for scene in detected:
            if should_continue is not None and not should_continue():
                chapter_ok = False
                break
            scene_id = _stable_scene_id(book_id, source_hash, chapter_id,
                                       int(scene["start_line"]), int(scene["end_line"]))
            # 收集场景原文（按原段落顺序，限制总长）
            rows: list[dict[str, Any]] = []
            for p in paragraphs:
                pid = str(p.get("paragraph_id") or "")
                idx = int(p.get("paragraph_index") or 0)
                if pid in scene["paragraph_ids"] or scene["first_index"] <= idx <= scene["last_index"]:
                    rows.append(p)
            scene_text = _scene_text(rows or [by_pid[pid] for pid in scene["paragraph_ids"] if pid in by_pid],
                                     limit=max_scene_chars)
            meta = {
                "scene_id": scene_id, "chapter_id": chapter_id, "chapter_number": number,
                "start_line": scene["start_line"], "end_line": scene["end_line"],
                "paragraph_ids": scene["paragraph_ids"], "title": scene.get("title"),
                "scene_category": scene.get("scene_category"),
                "classification": scene.get("classification"),
                "participants": scene.get("participants"),
                "narrative_function": scene.get("narrative_function"),
                "summary": scene.get("summary"), "confidence": scene.get("confidence"),
            }
            try:
                raw_analysis = llm.ask_json(
                    "ADULT_SCENE_ANALYZE",
                    variables={
                        "chapter_number": number,
                        "chapter_title": str(chapter.get("chapter_title") or ""),
                        "scene": json.dumps(meta, ensure_ascii=False),
                        "scene_text": scene_text,
                    },
                    input_range=f"adult_analyze:{scene_id}",
                )
            except Exception as exc:  # noqa: BLE001
                failures.append({"chapter_number": number, "scene_id": scene_id,
                                 "stage": "analyze", "error": str(exc)[:160]})
                chapter_ok = False
                break
            analysis = _normalise_analysis(raw_analysis, scene={**scene, "scene_chars": len(scene_text),
                                                                 "paragraph_count": len(rows)}, chapter=chapter)
            evidence_pool = list(analysis.get("evidence") or [])
            # analysis 的 evidence 不在 _normalise_analysis 输出里：从 raw 取
            evidence_pool = list(raw_analysis.get("evidence") or []) if isinstance(raw_analysis, dict) else []
            for beat in analysis.get("scene_beats") or []:
                if beat.get("evidence"):
                    evidence_pool.append(beat["evidence"])
            refs, dropped = _verify_evidence(store, snapshot_id, chapter_id, evidence_pool)
            evidence_status = "verified" if refs else "unverified"
            confidence = analysis.get("confidence") or "medium"
            status = "source_verified" if refs and confidence in {"high", "medium"} else (
                "provisional" if refs else "needs_review")
            if not refs:
                confidence = "low"
            content = {
                "scene_id": scene_id,
                "book_id": book_id,
                "chapter_id": chapter_id,
                "chapter_number": number,
                "source_location": {
                    "start_line": int(scene["start_line"]), "end_line": int(scene["end_line"]),
                    "start_offset": int((rows[0].get("start_offset") if rows else 0) or 0),
                    "end_offset": int((rows[-1].get("end_offset") if rows else 0) or 0),
                    "paragraph_ids": scene["paragraph_ids"],
                },
                "source_revision": source_hash,
                "scene_category": analysis.get("scene_category") or scene.get("scene_category") or "其他",
                "classification": analysis.get("classification") or scene.get("classification") or "explicit",
                "confidence": confidence,
                "evidence_status": evidence_status,
                "sampling_status": sampling_status,
                "analysis_revision": _PROMPT_REV,
                "title": analysis.get("scene_title") or scene.get("title") or f"第{number}章 成人场景",
                "summary": scene.get("summary") or "",
                "participants": analysis.get("participants") or [],
                "relationship_context": analysis.get("relationship_context") or "",
                "narrative_function": analysis.get("narrative_function") or "",
                "plot_role": analysis.get("plot_role") or "",
                "location_and_atmosphere": analysis.get("location_and_atmosphere") or "",
                "pov_and_narration": analysis.get("pov_and_narration") or "",
                "pacing": analysis.get("pacing") or {},
                "emotional_arc": analysis.get("emotional_arc") or "",
                "scene_beats": analysis.get("scene_beats") or [],
                "sensory_channels": analysis.get("sensory_channels") or [],
                "explicit_style": analysis.get("explicit_style") or {},
                "language_features": analysis.get("language_features") or [],
                "reusable_techniques": analysis.get("reusable_techniques") or [],
                "patterns": analysis.get("patterns") or [],
                "lead_in": analysis.get("lead_in") or "",
                "exit_and_afterglow": analysis.get("exit_and_afterglow") or "",
                "uncertainties": analysis.get("uncertainties") or [],
                "dropped_evidence": dropped,
            }
            upsert = store.upsert_asset(
                book_id=book_id, snapshot_id=snapshot_id, asset_type="adult_scene_index",
                key=f"scene:{scene_id}", title=content["title"], content=content,
                scope={"kind": "chapter", "chapters": [number], "chapter_ids": [chapter_id],
                       "sampling": sampling_status},
                confidence=confidence, status=status, evidence_refs=refs[:8],
                revision_reason="成人场景识别与细读", source_hash=source_hash,
            )
            if scene_id not in scene_ids:
                scene_ids.append(scene_id)
            chapters_with_scene.add(number)
            # attach stable asset_id to content index for retrieval
            _ = upsert
        if not chapter_ok:
            continue
        done.add(chapter_id)
        save_cursor()

    if should_continue is not None and not should_continue():
        store.update_task(task["task_id"], status="paused")
        return {"paused": True, "chapters_done": len(done), "chapters_total": len(chapters),
                "scenes": len(scene_ids)}

    # -------- 汇总（分类/模式/文风档案/分布）
    assets_all = store.list_assets(book_id, limit=5000)
    scene_assets = [
        a for a in assets_all
        if str(a.get("asset_type")) == "adult_scene_index"
        and (a.get("snapshot_id") in (None, snapshot_id))
        and str(a.get("status") or "") not in ("invalidated", "superseded")
    ]
    scenes_content = [d for d in (_json_obj(a.get("content")) for a in scene_assets) if d]
    # 以本章任务涉及的场景为准（范围/抽样运行不把上一次全部当成本次；但汇总资产覆盖当前快照全部已有场景）
    summary_assets: list[dict[str, Any]] = []
    if scenes_content:
        summary_assets = _aggregate_and_store(
            store=store, llm=llm, book_id=book_id, snapshot_id=snapshot_id,
            source_hash=source_hash, scenes_content=scenes_content,
            scene_assets=scene_assets, sampling_status=sampling_status,
            total_chapters=total_chapters, adult_cfg=adult_cfg,
        )
    distribution = _distribution(scenes_content, total_chapters, sampling_status)
    store.upsert_asset(
        book_id=book_id, snapshot_id=snapshot_id, asset_type="adult_scene_distribution",
        key="distribution", title="成人场景分布统计", content=distribution,
        scope={"kind": "available_snapshot", "sampling": sampling_status},
        confidence="high", status="supported",
        evidence_refs=[], revision_reason="成人场景分布统计", source_hash=source_hash,
    )
    categories_count = distribution.get("by_category") or {}
    summary = {
        "chapters_total": total_chapters,
        "chapters_requested": len(chapters),
        "chapters_processed": len(done),
        "chapters_with_scene": len(chapters_with_scene),
        "sampling_status": sampling_status,
        "scenes_total": len(scenes_content),
        "scenes_this_run": len(scene_ids),
        "category_counts": categories_count,
        "classification_counts": distribution.get("by_classification") or {},
        "failures": failures,
        "coverage_note": (
            f"成人场景已分析 {len(chapters_with_scene)} 个有场景章节（抽样/请求 {len(chapters)} 章 / 全书 {total_chapters} 章）；"
            "未分析章节尚未扫描，不代表没有成人场景。"
        ),
    }
    store.update_task(
        task["task_id"], status="completed", result=summary, finished=True,
        resume_cursor={"done_chapters": sorted(done), "failures": failures,
                       "scene_ids": scene_ids, "chapters_with_scene": sorted(chapters_with_scene),
                       "sampling_status": sampling_status},
    )
    return summary


def _distribution(scenes: list[dict[str, Any]], total_chapters: int, sampling_status: str) -> dict[str, Any]:
    by_category: dict[str, int] = {}
    by_class: dict[str, int] = {}
    by_chapter: dict[int, int] = {}
    chapters_covered: set[int] = set()
    for s in scenes:
        cat = str(s.get("scene_category") or "其他")
        by_category[cat] = by_category.get(cat, 0) + 1
        cls = str(s.get("classification") or "explicit")
        by_class[cls] = by_class.get(cls, 0) + 1
        num = int(s.get("chapter_number") or 0)
        if num:
            by_chapter[num] = by_chapter.get(num, 0) + 1
            chapters_covered.add(num)
    return {
        "scene_count": len(scenes),
        "chapters_covered": len(chapters_covered),
        "total_chapters": total_chapters,
        "sampling_status": sampling_status,
        "by_category": by_category,
        "by_classification": by_class,
        "by_chapter": [{"chapter_number": n, "scene_count": c} for n, c in sorted(by_chapter.items())],
        "coverage": round(len(chapters_covered) / total_chapters, 4) if total_chapters else 0.0,
        "coverage_note": (
            f"已识别成人场景 {len(scenes)} 个，涉及 {len(chapters_covered)}/{total_chapters} 章（{sampling_status}）；"
            "未覆盖章节尚未分析，不代表没有相关场景。"
        ),
    }


def _compact_scene(s: dict[str, Any]) -> dict[str, Any]:
    return {
        "scene_id": s.get("scene_id"), "chapter_number": s.get("chapter_number"),
        "scene_category": s.get("scene_category"), "classification": s.get("classification"),
        "title": _text(s.get("title"), 40),
        "participants": [p.get("name") if isinstance(p, dict) else str(p) for p in (s.get("participants") or [])][:6],
        "relationship_context": _text(s.get("relationship_context"), 80),
        "narrative_function": _text(s.get("narrative_function"), 80),
        "plot_role": _text(s.get("plot_role"), 30),
        "patterns": _texts(s.get("patterns"), limit=6, each=30),
        "language_features": _texts(s.get("language_features"), limit=5, each=60),
        "reusable_techniques": _texts(s.get("reusable_techniques"), limit=5, each=60),
        "explicit_style": {k: (_texts(v, limit=8, each=24) if isinstance(v, list) else _text(v, 80))
                           for k, v in (s.get("explicit_style") or {}).items()},
        "pacing": {"rhythm": _text((s.get("pacing") or {}).get("rhythm"), 20),
                   "notes": _text((s.get("pacing") or {}).get("notes"), 80)},
        "emotional_arc": _text(s.get("emotional_arc"), 80),
        "sensory_channels": _texts(s.get("sensory_channels"), limit=8, each=16),
        "scene_beats": [_text(b.get("beat") if isinstance(b, dict) else b, 30) for b in (s.get("scene_beats") or [])][:10],
    }


def _fallback_merge(scenes: list[dict[str, Any]]) -> dict[str, Any]:
    cats: dict[str, dict[str, Any]] = {}
    for s in scenes:
        cat = str(s.get("scene_category") or "其他")
        item = cats.setdefault(cat, {"category": cat, "scene_ids": [], "narrative_functions": [],
                                     "common_features": [], "chapter_range": [10 ** 9, 0]})
        item["scene_ids"].append(s.get("scene_id"))
        num = int(s.get("chapter_number") or 0)
        if num:
            item["chapter_range"][0] = min(item["chapter_range"][0], num)
            item["chapter_range"][1] = max(item["chapter_range"][1], num)
        nf = s.get("narrative_function")
        if nf and nf not in item["narrative_functions"]:
            item["narrative_functions"].append(nf)
        for feat in (s.get("language_features") or [])[:3]:
            if feat and feat not in item["common_features"]:
                item["common_features"].append(feat)
    out_cats = []
    for cat, item in cats.items():
        if item["chapter_range"][0] == 10 ** 9:
            item["chapter_range"] = [0, 0]
        item["description"] = f"共 {len(item['scene_ids'])} 个场景"
        item["confidence"] = "medium"
        out_cats.append(item)
    # 模式：直接按场景细读给出的 patterns 标签聚合（不依赖合并模型，保证必有 adult_scene_pattern 资产）
    pats: dict[str, dict[str, Any]] = {}
    for s in scenes:
        for label in (s.get("patterns") or []):
            name = _text(label, 40)
            if not name:
                continue
            p = pats.setdefault(name, {
                "pattern_id": f"p_{_slug(name, 16)}", "name": name,
                "description": "", "trigger_conditions": "", "beat_structure": [],
                "language_features": [], "scene_ids": [], "confidence": "medium",
            })
            sid = str(s.get("scene_id"))
            if sid and sid not in p["scene_ids"]:
                p["scene_ids"].append(sid)
            for feat in (s.get("language_features") or [])[:2]:
                if feat and feat not in p["language_features"]:
                    p["language_features"].append(feat)
            for beat in (s.get("scene_beats") or [])[:6]:
                b = beat.get("beat") if isinstance(beat, dict) else beat
                b = _text(b, 30)
                if b and b not in p["beat_structure"]:
                    p["beat_structure"].append(b)
    out_pats = []
    for p in pats.values():
        p["description"] = f"在 {len(p['scene_ids'])} 个场景中出现的「{p['name']}」模式（基于场景细读标签聚合）。"
        p["frequency"] = len(p["scene_ids"])
        out_pats.append(p)
    # 写作特征档案：用确定性统计给出可用底稿；合并模型成功时会被更细的 LLM 结果覆盖
    directness: dict[str, int] = {}
    rhythms: dict[str, int] = {}
    sensory: dict[str, int] = {}
    vocab: list[str] = []
    rhythm_notes: list[str] = []
    techniques: list[str] = []
    for s in scenes:
        style = s.get("explicit_style") or {}
        d = _text(style.get("directness"), 20)
        if d:
            directness[d] = directness.get(d, 0) + 1
        for v in (style.get("vocabulary") or [])[:6]:
            v = _text(v, 30)
            if v and v not in vocab:
                vocab.append(v)
        r = _text((s.get("pacing") or {}).get("rhythm"), 20)
        if r:
            rhythms[r] = rhythms.get(r, 0) + 1
        note = _text((s.get("pacing") or {}).get("notes"), 80)
        if note and note not in rhythm_notes:
            rhythm_notes.append(note)
        ar = _text(style.get("anaphora_or_rhythm"), 80)
        if ar and ar not in rhythm_notes:
            rhythm_notes.append(ar)
        for c in (s.get("sensory_channels") or []):
            c = _text(c, 20)
            if c:
                sensory[c] = sensory.get(c, 0) + 1
        for t in (s.get("reusable_techniques") or []):
            t = _text(t, 100)
            if t and t not in techniques:
                techniques.append(t)
    dims = []
    if directness:
        dims.append({"dimension": "直白程度", "finding": "、".join(f"{k}×{v}" for k, v in directness.items()),
                     "examples": [], "chapter_numbers": [], "confidence": "medium"})
    if rhythms:
        dims.append({"dimension": "节奏与篇幅", "finding": "、".join(f"{k}×{v}" for k, v in rhythms.items()),
                     "examples": rhythm_notes[:2], "chapter_numbers": [], "confidence": "medium"})
    if sensory:
        dims.append({"dimension": "感官调度", "finding": "、".join(f"{k}({v})" for k, v in sensory.items()),
                     "examples": [], "chapter_numbers": [], "confidence": "medium"})
    if techniques:
        dims.append({"dimension": "可复用技巧", "finding": "；".join(techniques[:3]),
                     "examples": techniques[:3], "chapter_numbers": [], "confidence": "medium"})
    return {"categories": out_cats, "patterns": out_pats, "style_profile": {
        "overview": f"基于 {len(scenes)} 个场景细读结果确定性归纳（合并模型不可用或未返回有效 JSON）。",
        "dimensions": dims, "diction": "、".join(vocab[:20]),
        "sentence_rhythm": "；".join(rhythm_notes[:3]),
        "sensory_focus": [f"{k}×{v}" for k, v in sorted(sensory.items(), key=lambda x: -x[1])[:8]],
        "explicit_style": "、".join(f"{k}×{v}" for k, v in directness.items()),
        "reusable_techniques": techniques[:12],
        "uncertainties": ["合并模型调用失败或未返回有效 JSON；已用确定性汇总兜底，可重跑补齐更细归纳。"],
    }}


def _aggregate_and_store(*, store: AdaptiveStore, llm: Any, book_id: int, snapshot_id: int,
                         source_hash: str, scenes_content: list[dict[str, Any]],
                         scene_assets: list[dict[str, Any]], sampling_status: str,
                         total_chapters: int, adult_cfg: dict[str, Any]) -> list[dict[str, Any]]:
    # 场景太多时按章节均匀抽取最多 32 个给合并模型，避免超上下文；分布仍按全量算
    max_for_llm = int(adult_cfg.get("merge_scene_limit", 32) or 32)
    selection = scenes_content
    if len(selection) > max_for_llm:
        step = len(selection) / max_for_llm
        selection = [selection[int(i * step)] for i in range(max_for_llm)]
    compact = [_compact_scene(s) for s in selection]
    coverage_note = (
        f"本快照已索引 {len(scenes_content)} 个成人场景，涉及 {len({int(s.get('chapter_number') or 0) for s in scenes_content})} 章 / 共 {total_chapters} 章；"
        f"当前为 {sampling_status} 抽样/范围，未覆盖章节不代表不存在成人场景。"
    )
    merge: dict[str, Any]
    fallback = _fallback_merge(scenes_content)
    if bool(adult_cfg.get("use_llm_merge", True)):
        try:
            merged = llm.ask_json(
                "ADULT_SCENE_PATTERN_MERGE",
                variables={"scenes": json.dumps(compact, ensure_ascii=False), "coverage_note": coverage_note},
                input_range="adult_merge",
            )
            merge = merged if isinstance(merged, dict) else fallback
        except Exception as exc:  # noqa: BLE001
            merge = fallback
            merge.setdefault("style_profile", {})["uncertainties"] = [f"合并模型失败：{str(exc)[:100]}"]
    else:
        merge = fallback
        merge.setdefault("style_profile", {})["uncertainties"] = ["本次配置关闭 LLM 汇总，使用场景细读的确定性聚合结果。"]
    # 合并模型返回空字段时，用基于场景细读的确定性结果补齐（不虚构）
    for key in ("categories", "patterns", "style_profile"):
        if not merge.get(key):
            merge[key] = fallback[key]

    scenes_by_id = {str(s.get("scene_id")): s for s in scenes_content}
    assets_by_scene = {str(_json_obj(a.get("content")).get("scene_id")): a for a in scene_assets}
    sample_refs: list[dict[str, Any]] = []
    for s in scenes_content:
        asset = assets_by_scene.get(str(s.get("scene_id"))) or {}
        for ref in _json_list(asset.get("evidence_refs"))[:1]:
            if isinstance(ref, dict) and len(sample_refs) < 12:
                sample_refs.append(ref)

    stored: list[dict[str, Any]] = []
    # categories（按 LLM 结果，但计数/场景列表用程序校正）
    seen_cats: set[str] = set()
    categories = merge.get("categories") if isinstance(merge.get("categories"), list) else []
    for item in categories[:16]:
        if not isinstance(item, dict):
            continue
        cat = _text(item.get("category"), 30)
        if not cat or cat in seen_cats:
            continue
        seen_cats.add(cat)
        scene_ids = [str(x) for x in (item.get("scene_ids") or []) if str(x) in scenes_by_id]
        if not scene_ids:
            scene_ids = [str(s.get("scene_id")) for s in scenes_content if str(s.get("scene_category")) == cat]
        content = {
            "category": cat,
            "description": _text(item.get("description"), 240),
            "narrative_functions": _texts(item.get("narrative_functions"), limit=8, each=80),
            "common_features": _texts(item.get("common_features"), limit=8, each=100),
            "scene_ids": scene_ids,
            "scene_count": len(scene_ids),
            "chapter_range": item.get("chapter_range") if isinstance(item.get("chapter_range"), list) else [],
            "confidence": _confidence(item.get("confidence")),
        }
        refs = []
        for sid in scene_ids[:6]:
            a = assets_by_scene.get(sid) or {}
            refs.extend(r for r in _json_list(a.get("evidence_refs"))[:1] if isinstance(r, dict))
        up = store.upsert_asset(
            book_id=book_id, snapshot_id=snapshot_id, asset_type="adult_scene_category",
            key=f"category:{_slug(cat)}", title=f"成人场景分类：{cat}", content=content,
            scope={"kind": "available_snapshot", "sampling": sampling_status, "category": cat},
            confidence=content["confidence"], status="supported",
            evidence_refs=refs[:6], revision_reason="成人场景分类汇总", source_hash=source_hash,
        )
        stored.append(up)
    # patterns
    seen_patterns: set[str] = set()
    for item in (merge.get("patterns") if isinstance(merge.get("patterns"), list) else [])[:20]:
        if not isinstance(item, dict):
            continue
        name = _text(item.get("name"), 40)
        pid = _text(item.get("pattern_id"), 40) or f"p_{_slug(name, 16)}"
        if name in seen_patterns or pid in seen_patterns:
            continue
        seen_patterns.update({name, pid})
        scene_ids = [str(x) for x in (item.get("scene_ids") or []) if str(x) in scenes_by_id]
        content = {
            "pattern_id": pid, "name": name,
            "description": _text(item.get("description"), 240),
            "trigger_conditions": _text(item.get("trigger_conditions"), 160),
            "beat_structure": _texts(item.get("beat_structure"), limit=12, each=60),
            "language_features": _texts(item.get("language_features"), limit=8, each=100),
            "scene_ids": scene_ids,
            "frequency": len(scene_ids),
            "confidence": _confidence(item.get("confidence")),
        }
        refs = []
        for sid in scene_ids[:6]:
            a = assets_by_scene.get(sid) or {}
            refs.extend(r for r in _json_list(a.get("evidence_refs"))[:1] if isinstance(r, dict))
        up = store.upsert_asset(
            book_id=book_id, snapshot_id=snapshot_id, asset_type="adult_scene_pattern",
            key=f"pattern:{_slug(pid, 50)}", title=f"成人场景模式：{name}", content=content,
            scope={"kind": "available_snapshot", "sampling": sampling_status, "pattern": name},
            confidence=content["confidence"], status="supported",
            evidence_refs=refs[:6], revision_reason="成人场景模式归纳", source_hash=source_hash,
        )
        stored.append(up)
    # style profile
    raw_style = merge.get("style_profile") if isinstance(merge.get("style_profile"), dict) else {}
    dims = []
    for d in (raw_style.get("dimensions") if isinstance(raw_style.get("dimensions"), list) else [])[:16]:
        if not isinstance(d, dict):
            continue
        dims.append({
            "dimension": _text(d.get("dimension"), 40), "finding": _text(d.get("finding"), 200),
            "examples": _texts(d.get("examples"), limit=4, each=100),
            "chapter_numbers": [int(x) for x in (d.get("chapter_numbers") or []) if str(x).isdigit()][:10],
            "confidence": _confidence(d.get("confidence")),
        })
    style_content = {
        "overview": _text(raw_style.get("overview"), 300),
        "dimensions": dims,
        "diction": _text(raw_style.get("diction"), 240),
        "sentence_rhythm": _text(raw_style.get("sentence_rhythm"), 200),
        "sensory_focus": _texts(raw_style.get("sensory_focus"), limit=10, each=30),
        "explicit_style": _text(raw_style.get("explicit_style"), 260),
        "reusable_techniques": _texts(raw_style.get("reusable_techniques"), limit=12, each=120),
        "uncertainties": _texts(raw_style.get("uncertainties"), limit=6, each=120),
        "scene_count": len(scenes_content),
        "sampling_status": sampling_status,
        "coverage_note": coverage_note,
        "analysis_revision": _PROMPT_REV,
    }
    up = store.upsert_asset(
        book_id=book_id, snapshot_id=snapshot_id, asset_type="adult_scene_style_profile",
        key="style_profile", title="成人场景写作特征档案", content=style_content,
        scope={"kind": "available_snapshot", "sampling": sampling_status,
               "chapters_total": total_chapters},
        confidence="medium", status="supported", evidence_refs=sample_refs[:12],
        revision_reason="成人场景写作特征归纳", source_hash=source_hash,
    )
    stored.append(up)
    return stored


def adult_scene_status(store: AdaptiveStore, book_id: int) -> dict[str, Any]:
    """成人场景专项状态：区分已索引章节/场景与未覆盖章节，不把抽样冒充全部。"""

    snapshot = store.latest_snapshot(book_id)
    sid = int(snapshot["id"]) if snapshot else None
    assets = store.list_assets(book_id, include_inactive=False, limit=5000)
    # 不再按最新快照过滤：AGE_ANCHOR / PRE_CLEAN 会新建快照，旧快照里的场景索引仍然有效。
    scenes: list[dict[str, Any]] = []
    for a in assets:
        if str(a.get("asset_type")) != "adult_scene_index":
            continue
        content = _json_obj(a.get("content"))
        if content:
            scenes.append({**content, "asset_id": a.get("asset_id"), "revision": a.get("revision"),
                           "status": a.get("status")})
    category_assets = [a for a in assets if a.get("asset_type") == "adult_scene_category"]
    pattern_assets = [a for a in assets if a.get("asset_type") == "adult_scene_pattern"]
    style = next((a for a in assets if a.get("asset_type") == "adult_scene_style_profile"), None)
    dist = next((a for a in assets if a.get("asset_type") == "adult_scene_distribution"), None)
    by_category: dict[str, int] = {}
    by_class: dict[str, int] = {}
    chapters: set[int] = set()
    for s in scenes:
        cat = str(s.get("scene_category") or "其他")
        by_category[cat] = by_category.get(cat, 0) + 1
        cls = str(s.get("classification") or "explicit")
        by_class[cls] = by_class.get(cls, 0) + 1
        num = int(s.get("chapter_number") or 0)
        if num:
            chapters.add(num)
    total = len(store.list_chapters(sid)) if sid else 0
    latest_task = next((t for t in store.list_tasks(book_id, limit=50)
                        if str(t.get("task_type")) == "ADULT_SCENE"), None)
    return {
        "enabled": True,
        "snapshot_id": sid,
        "scenes": len(scenes),
        "chapters_with_scene": len(chapters),
        "chapters_total": total,
        "by_category": by_category,
        "by_classification": by_class,
        "categories_assets": len(category_assets),
        "patterns": len(pattern_assets),
        "style_profile": bool(style),
        "distribution": _json_obj(dist.get("content")) if dist else {},
        "latest_task": {"task_id": latest_task.get("task_id"), "status": latest_task.get("status"),
                        "progress": _json_obj(latest_task.get("progress"))} if latest_task else None,
        "coverage_note": (
            f"已识别成人场景 {len(scenes)} 个，涉及 {len(chapters)}/{total} 章；"
            "未覆盖章节尚未扫描，不代表不含成人场景。"
        ),
    }


def adult_scene_list(store: AdaptiveStore, book_id: int, *, chapter_number: int | None = None,
                     scene_category: str | None = None, classification: str | None = None,
                     limit: int = 500) -> list[dict[str, Any]]:
    """列出当前快照的成人场景资产（可按章节/分类/露骨等级过滤）。"""

    snapshot = store.latest_snapshot(book_id)
    sid = int(snapshot["id"]) if snapshot else None
    out: list[dict[str, Any]] = []
    for a in store.list_assets(book_id, asset_type="adult_scene_index", limit=5000):
        if sid is not None and a.get("snapshot_id") not in (None, sid):
            continue
        content = _json_obj(a.get("content"))
        if not content:
            continue
        if chapter_number is not None and int(content.get("chapter_number") or 0) != int(chapter_number):
            continue
        if scene_category and str(content.get("scene_category") or "") != scene_category:
            continue
        if classification and str(content.get("classification") or "") != classification:
            continue
        item = dict(content)
        item.update({"asset_id": a.get("asset_id"), "revision": a.get("revision"),
                     "status": a.get("status"), "confidence": a.get("confidence"),
                     "evidence_refs": _json_list(a.get("evidence_refs"))})
        out.append(item)
        if len(out) >= limit:
            break
    out.sort(key=lambda x: (int(x.get("chapter_number") or 0), int((x.get("source_location") or {}).get("start_line") or 0)))
    return out


def adult_scene_coverage(store: AdaptiveStore, book_id: int) -> dict[str, Any]:
    """当前快照的成人场景章节覆盖：已扫描 / 失败 / 从未扫描，用于「只补未分析章节」。

    依据同一快照下所有 ADULT_SCENE 任务的 resume_cursor.done_chapters / failures
    与 adult_scene_index 资产的并集；只读账本，不新增表、不改已扫描章节。
    """

    snapshot = store.latest_snapshot(book_id)
    if snapshot is None:
        return {"book_id": book_id, "snapshot_id": None, "total_chapters": 0,
                "covered": 0, "covered_chapters": [], "failed_chapters": [],
                "never_scanned_chapters": [], "missing_chapters": [], "scenes": 0,
                "chapters_with_scene": 0, "latest_task": None, "active_task": None,
                "sampling_status": None, "note": "还没有快照，先跑预处理。"}
    sid = int(snapshot["id"])
    chapters = store.list_chapters(sid)
    by_id = {str(c["chapter_id"]): c for c in chapters}
    all_numbers = sorted({int(c["chapter_number"]) for c in chapters})
    chapter_maps: dict[int, dict[str, dict[str, Any]]] = {sid: by_id}

    def _map_for(task_sid: Any) -> dict[str, dict[str, Any]]:
        try:
            tsid = int(task_sid)
        except (TypeError, ValueError):
            return by_id
        if tsid not in chapter_maps:
            try:
                chapter_maps[tsid] = {str(c["chapter_id"]): c for c in store.list_chapters(tsid)}
            except Exception:  # noqa: BLE001
                chapter_maps[tsid] = {}
        return chapter_maps[tsid]
    covered: set[int] = set()
    failure_by_num: dict[int, dict[str, Any]] = {}
    latest_task: dict[str, Any] | None = None
    latest_active: dict[str, Any] | None = None
    sampling_status: str | None = None
    for task in store.list_tasks(book_id, task_type="ADULT_SCENE", limit=300):
        # 旧快照的任务也算：AGE_ANCHOR / PRE_CLEAN 换快照后，已扫描章节不能丢。
        status = str(task.get("status") or "")
        view = {"task_id": task.get("task_id"), "status": status,
                "progress": _json_obj(task.get("progress")),
                "created_at": str(task.get("created_at") or "")}
        if latest_task is None:
            latest_task = view
        if latest_active is None and status in ("pending", "running", "paused"):
            latest_active = view
        cursor = task.get("resume_cursor")
        if isinstance(cursor, str):
            try:
                cursor = json.loads(cursor)
            except Exception:  # noqa: BLE001
                cursor = {}
        cursor = cursor if isinstance(cursor, dict) else {}
        if sampling_status is None and cursor.get("sampling_status"):
            sampling_status = str(cursor.get("sampling_status"))
        cmap = _map_for(task.get("snapshot_id"))
        for cid in cursor.get("done_chapters") or []:
            ch = cmap.get(str(cid))
            if ch is not None:
                covered.add(int(ch["chapter_number"]))
        for item in cursor.get("failures") or []:
            if not isinstance(item, dict):
                continue
            num = int(item.get("chapter_number") or 0)
            if num and num not in failure_by_num:
                failure_by_num[num] = {"chapter_number": num, "stage": item.get("stage"),
                                       "error": str(item.get("error") or "")}
    scenes = 0
    scene_numbers: set[int] = set()
    for a in store.list_assets(book_id, asset_type="adult_scene_index", limit=5000):
        if str(a.get("status") or "") in ("invalidated", "superseded"):
            continue
        content = _json_obj(a.get("content"))
        if not content:
            continue
        scenes += 1
        num = int(content.get("chapter_number") or 0)
        if num:
            scene_numbers.add(num)
    covered |= scene_numbers
    failed_nums = {n for n in failure_by_num if n not in covered}
    failed = [failure_by_num[n] for n in sorted(failed_nums)]
    never = [n for n in all_numbers if n not in covered and n not in failed_nums]
    missing = sorted(set(never) | failed_nums)
    return {
        "book_id": book_id, "snapshot_id": sid, "total_chapters": len(chapters),
        "covered": len(covered), "covered_chapters": sorted(covered),
        "failed_chapters": failed, "never_scanned_chapters": never,
        "missing_chapters": missing, "scenes": scenes,
        "chapters_with_scene": len(scene_numbers), "sampling_status": sampling_status,
        "latest_task": latest_task, "active_task": latest_active,
        "note": "未扫描 / 失败 ≠ 没有成人场景：点「补漏」只补这些章节，已扫描章节不重跑。",
    }
