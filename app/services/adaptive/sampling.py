"""前密后疏的自适应文风抽样（确定性选章 + 自适应扩展 + 收敛判断）。

- 默认：首批 20 章（优先开篇 [1,200] 区间），常规预算 40 章，最大 80 章；
- 阶段权重：前 1/3 占 70%，中 1/3 占 20%，后 1/3 占 10%；
- 不强制抽最后一章、不强制结局；
- 短篇 / 章节数不足时自动缩减并去重（每章最多抽一次）；
- 收敛检测是工程启发式规则，不是"客观准确率"。
"""

from __future__ import annotations

import math
from typing import Any, Iterable


def _even_pick(lo: int, hi: int, k: int, exclude: set[int]) -> list[int]:
    """在 [lo, hi] 内确定性地等距取 k 个未选过的章号（含两端）。"""

    if k <= 0 or hi < lo:
        return []
    pool = [n for n in range(lo, hi + 1) if n not in exclude]
    if not pool:
        return []
    if k >= len(pool):
        return pool
    if k == 1:
        return [pool[0]]
    picks: list[int] = []
    for i in range(k):
        pos = round(i * (len(pool) - 1) / (k - 1))
        candidate = pool[pos]
        if candidate in picks:
            # 邻近找一个未用的
            for delta in range(1, len(pool)):
                for cand in (pos + delta, pos - delta):
                    if 0 <= cand < len(pool) and pool[cand] not in picks:
                        candidate = pool[cand]
                        break
                if candidate not in picks:
                    break
        if candidate not in picks:
            picks.append(candidate)
    return sorted(picks)


def phase_bounds(total_chapters: int) -> dict[str, tuple[int, int]]:
    total = max(1, int(total_chapters))
    first_end = max(1, math.ceil(total / 3))
    second_end = max(first_end, math.ceil(total * 2 / 3))
    return {
        "first_third": (1, first_end),
        "second_third": (first_end + 1, second_end),
        "final_third": (second_end + 1, total),
    }


def phase_of(chapter_number: int, total_chapters: int) -> str:
    for name, (lo, hi) in phase_bounds(total_chapters).items():
        if lo <= chapter_number <= hi:
            return name
    return "first_third"


def allocate_quota(total_chapters: int, budget: int, weights: dict[str, Any]) -> dict[str, int]:
    """把样本预算按阶段权重分配；某阶段为空时把配额让给前面的阶段。"""

    bounds = phase_bounds(total_chapters)
    budget = max(0, min(int(budget), int(total_chapters)))
    w = {
        "first_third": float(weights.get("first_third", 0.70)),
        "second_third": float(weights.get("second_third", 0.20)),
        "final_third": float(weights.get("final_third", 0.10)),
    }
    sizes = {name: hi - lo + 1 for name, (lo, hi) in bounds.items()}
    quota = {name: int(math.floor(budget * w[name])) for name in w}
    # 余数给第一阶段
    remainder = budget - sum(quota.values())
    quota["first_third"] += max(0, remainder)
    # 阶段容量不足时顺延给前一个非空阶段
    order = ("final_third", "second_third", "first_third")
    for name in order:
        overflow = max(0, quota[name] - sizes[name])
        if overflow:
            quota[name] = sizes[name]
            for donor in order[order.index(name) + 1:]:
                take = min(overflow, max(0, sizes[donor] - quota[donor]))
                if take:
                    quota[donor] += take
                    overflow -= take
                if not overflow:
                    break
    # 总预算兜底（阶段容量之和 < budget 时不会超）
    total_assigned = sum(quota.values())
    if total_assigned < budget:
        for name in ("first_third", "second_third", "final_third"):
            room = sizes[name] - quota[name]
            add = min(room, budget - total_assigned)
            if add > 0:
                quota[name] += add
                total_assigned += add
    return quota


def sample_plan(total_chapters: int, config: dict[str, Any]) -> dict[str, Any]:
    """生成确定性的抽样计划（不调用模型）。

    返回：
      chapters: [{chapter_number, phase, batch, reason}]（按 batch 内顺序）
      batches: [[chapter_number, ...], ...]
      budget / initial / effective_budget / short_book
    """

    total = max(1, int(total_chapters))
    style_cfg = config.get("style_sampling") or {}
    initial = int(style_cfg.get("initial_sample_chapters", 20) or 20)
    normal_budget = int(style_cfg.get("normal_sample_budget", 40) or 40)
    max_budget = int(style_cfg.get("max_sample_budget", 80) or 80)
    batch_size = max(1, int(style_cfg.get("batch_size", 5) or 5))
    weights = style_cfg.get("phase_weights") or {"first_third": 0.70, "second_third": 0.20, "final_third": 0.10}
    opening_cfg = style_cfg.get("opening_priority") or {}
    opening_enabled = bool(opening_cfg.get("enabled", True))
    opening_range = opening_cfg.get("preferred_range") or [1, 200]
    opening_lo = max(1, int(opening_range[0]))
    # 开篇优先区间同时受"第一阶段（前 1/3）"约束：短书（<200 章）若直接用 [1,200]
    # 会把首批均匀铺到全书，破坏"前密后疏"；夹到第一阶段边界后，首批落在前段，
    # 再由阶段权重配额决定中段/后段，整体严格符合 0.70 / 0.20 / 0.10。
    opening_hi = min(total, int(opening_range[1]), phase_bounds(total)["first_third"][1])

    effective_budget = min(total, max(1, normal_budget))
    initial = min(initial, effective_budget)
    max_budget = min(total, max(max_budget, effective_budget))

    chosen: list[int] = []
    chosen_set: set[int] = set()
    entries: list[dict[str, Any]] = []
    batches: list[list[int]] = []

    def add(number: int, batch_index: int, reason: str) -> None:
        if number in chosen_set or not (1 <= number <= total):
            return
        chosen.append(number)
        chosen_set.add(number)
        entries.append({
            "chapter_number": number,
            "phase": phase_of(number, total),
            "batch": batch_index,
            "reason": reason,
        })

    # ---- 首批：开篇优先区间等距抽取
    opening_pool = [n for n in range(opening_lo, opening_hi + 1)]
    if opening_enabled and opening_pool and initial > 0:
        first = _even_pick(opening_lo, opening_hi, min(initial, len(opening_pool)), set())
    else:
        first = _even_pick(1, total, initial, set())
    first_batch = sorted(first)[:initial]
    for number in first_batch:
        add(number, 0, "initial_opening")
    if first_batch:
        batches.append(list(first_batch))

    # ---- 后续预算：按阶段权重分配
    quota = allocate_quota(total, effective_budget, weights)
    for number in chosen_set:
        quota[phase_of(number, total)] = max(0, quota[phase_of(number, total)] - 1)

    bounds = phase_bounds(total)
    short_book = total <= effective_budget
    force_last = bool((style_cfg.get("ending_sampling") or {}).get("force_last_chapter", False))
    extension: list[int] = []
    for phase in ("first_third", "second_third", "final_third"):
        need = quota.get(phase, 0)
        if need <= 0:
            continue
        lo, hi = bounds[phase]
        # 不强制抽最后一章（ending_sampling.required/force_last_chapter 默认 false）；
        # 短书需覆盖全部章节时例外。
        if phase == "final_third" and not short_book and not force_last and hi == total and hi > lo:
            hi = total - 1
        picked = _even_pick(lo, hi, need, chosen_set)
        extension.extend(picked)

    # 总预算硬上限：首批已抽章节 + 阶段配额补抽不超过 normal_sample_budget
    remaining_budget = max(0, effective_budget - len(chosen))
    if len(extension) > remaining_budget:
        extension = extension[:remaining_budget]

    # 分批发（每批 batch_size 个；第一批之后的顺序：前段→中段→后段）
    batch_index = len(batches)
    for start in range(0, len(extension), batch_size):
        chunk = sorted(extension[start:start + batch_size])
        if not chunk:
            continue
        batch_index += 1
        for number in chunk:
            add(number, batch_index, "phase_quota")
        batches.append(chunk)

    # 首批里若已被 add 过，entries 顺序以实际加入顺序为准
    return {
        "total_chapters": total,
        "initial": initial,
        "budget": effective_budget,
        "max_budget": max_budget,
        "short_book": short_book,
        "chapters": entries,
        "batches": batches,
        "phase_bounds": {k: list(v) for k, v in bounds.items()},
        "quota": quota,
    }


def extend_plan(plan: dict[str, Any], total_chapters: int, config: dict[str, Any],
                *, reason: str, count: int | None = None) -> list[int]:
    """在预算内追加下一批未抽过的章节（用于异常/新特征触发扩展）。

    返回新增章号列表（为空表示预算耗尽或没有可选章节）。
    """

    style_cfg = config.get("style_sampling") or {}
    batch_size = int(count or (style_cfg.get("adaptive_extension") or {}).get("batch_size", 5) or 5)
    max_budget = min(int(total_chapters), int(style_cfg.get("max_sample_budget", 80) or 80))
    used = {item["chapter_number"] for item in plan["chapters"]}
    remaining = max_budget - len(used)
    if remaining <= 0:
        return []
    take = min(batch_size, remaining)
    total = max(1, int(total_chapters))
    bounds = phase_bounds(total)
    # 优先中后段未覆盖区域，保证"异常变化验证"；不足时再回补前段
    picks: list[int] = []
    for phase in ("second_third", "final_third", "first_third"):
        need = take - len(picks)
        if need <= 0:
            break
        lo, hi = bounds[phase]
        if hi < lo:
            continue
        picked = _even_pick(lo, hi, need, used | set(picks))
        picks.extend(n for n in picked if n not in used and n not in picks)
    picks = picks[:take]
    if not picks:
        return []
    batch_index = (max((e["batch"] for e in plan["chapters"]), default=0) + 1)
    for number in picks:
        plan["chapters"].append({
            "chapter_number": number, "phase": phase_of(number, total),
            "batch": batch_index, "reason": reason,
        })
    plan["batches"].append(sorted(picks))
    return sorted(picks)


def convergence_check(*, samples_done: int, observations: Iterable[dict[str, Any]],
                      previous_feature_keys: set[str], stable_rounds: int,
                      config: dict[str, Any]) -> dict[str, Any]:
    """收敛检测（工程启发式）。

    条件：样本数 >= minimum_samples；连续 stable_rounds 轮新特征占比 < 阈值；
    且（可选）跨阶段验证：已覆盖至少两个阶段。
    """

    conv = (config.get("style_sampling") or {}).get("convergence") or {}
    enabled = bool(conv.get("enabled", True))
    minimum = int(conv.get("minimum_samples", 10) or 10)
    need_stable = int(conv.get("stable_rounds", 3) or 3)
    threshold = float(conv.get("new_feature_ratio_threshold", 0.05) or 0.05)

    keys: list[str] = []
    for item in observations:
        keys.extend(item.get("feature_keys") or [])
        if item.get("feature_key"):
            keys.append(str(item["feature_key"]))
    unique = list(dict.fromkeys(keys))
    new_keys = [k for k in unique if k not in previous_feature_keys]
    ratio = (len(new_keys) / len(unique)) if unique else 0.0
    phases = {item.get("phase") for item in observations if item.get("phase")}
    cross_stage_ok = len(phases) >= 2
    round_stable = ratio < threshold
    next_stable = stable_rounds + 1 if round_stable else 0
    converged = bool(
        enabled and samples_done >= minimum and next_stable >= need_stable
        and (cross_stage_ok or not bool(conv.get("require_cross_stage_validation", True)))
    )
    return {
        "enabled": enabled,
        "samples_done": samples_done,
        "minimum_samples": minimum,
        "new_feature_ratio": round(ratio, 4),
        "new_feature_keys": new_keys[:20],
        "round_stable": round_stable,
        "stable_rounds": next_stable,
        "required_stable_rounds": need_stable,
        "cross_stage_validated": cross_stage_ok,
        "converged": converged,
        "heuristic_note": "收敛判定为工程启发式规则，不代表客观准确率",
    }
