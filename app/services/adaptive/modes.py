"""阅读策略层：与任务阶段解耦的阅读模式 + 可配置参数。

所有默认值来自任务书（NOVEL-RAG-ADAPTIVE-READING-V3），不硬编码为不可修改常量：
环境变量 / 书籍级配置（ar_config，scope='book:{id}'）/ 全局配置（scope='global'）逐层覆盖。
"""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

READING_MODES: dict[str, dict[str, Any]] = {
    "adaptive_fast": {
        "key": "adaptive_fast",
        "label": "快速抽样拆书",
        "default": True,
        "style_sampling": "adaptive",
        "plot_analysis": "skim",
        "outline_generation": "range_based",
        "scene_index": "metadata_and_adult_scene",
        "adult_scene": "sampled",
        "full_read_required": False,
        "description": "前密后疏文风抽样 + 当前连载范围剧情略读（含荤戏）+ 粗纲 + 前 N 章简明细纲 + 成人场景抽样索引与写作特征；不要求全书精读。",
    },
    "balanced": {
        "key": "balanced",
        "label": "均衡拆书",
        "default": False,
        "style_sampling": "extended",
        "plot_analysis": "skim_with_review",
        "outline_generation": "range_based",
        "scene_index": "metadata_and_adult_scene",
        "adult_scene": "sampled_extended",
        "full_read_required": False,
        "description": "扩大文风与成人场景抽样预算并加入一次额外复核，其余同快速模式。",
    },
    "exhaustive": {
        "key": "exhaustive",
        "label": "完整精读",
        "default": False,
        "style_sampling": "full",
        "plot_analysis": "full",
        "outline_generation": "full",
        "scene_index": "full",
        "adult_scene": "full_read",
        "full_read_required": True,
        "reuse_existing_pipeline": True,
        "description": "沿用旧版全书逐批精读流水线（质量对照组）。",
    },
}

DEFAULT_CONFIG: dict[str, Any] = {
    "reading_mode": "adaptive_fast",
    "style_sampling": {
        "strategy": "front_loaded_adaptive",
        "reuse_legacy_if_verified": True,
        "initial_sample_chapters": 20,
        "normal_sample_budget": 40,
        "max_sample_budget": 80,
        "extended_sample_budget": 60,
        "batch_size": 5,
        "phase_weights": {"first_third": 0.70, "second_third": 0.20, "final_third": 0.10},
        "opening_priority": {"enabled": True, "preferred_range": [1, 200]},
        "ending_sampling": {"required": False, "force_last_chapter": False},
        "adaptive_extension": {
            "enabled": True,
            "batch_size": 5,
            "extend_on_new_features": True,
            "extend_on_contradiction": True,
            "extend_on_style_shift": True,
        },
        "convergence": {
            "enabled": True,
            "minimum_samples": 10,
            "stable_rounds": 3,
            "new_feature_ratio_threshold": 0.05,
            "require_independent_evidence": True,
            "require_cross_stage_validation": True,
            "stop_on_budget_exhaustion": True,
        },
    },
    "plot_skimming": {
        "target": "available_source_snapshot",
        "require_completed_novel": False,
        "require_ending": False,
        "require_full_text_deep_read": False,
        "output_granularity": "macro",
        "infer_missing_events": False,
        "chapter_head_chars": 200,
        "chapter_tail_chars": 200,
        # 单章略读材料上限：按密度分档（本地 16k 上下文的默认值）
        "density_caps": {"high": 1400, "medium": 800, "low": 420},
        "explicit_paragraph_chars": 260,
        "event_paragraph_chars": 220,
        "normal_paragraph_chars": 160,
        "batch_chapters": 8,
        "expand_on_uncertainty": True,
        "skip_repetitive_content": True,
        "skip_nonessential_description": True,
        # 成人向小说里荤戏常推进关系/剧情：默认不再从略读材料里剔除露骨段落
        "skip_explicit_passages": False,
        "phase_reading_density": {"first_third": "high", "second_third": "medium", "final_third": "low"},
        "stage_initial_range": [50, 100],
    },
    "outline": {
        "global_outline_enabled": True,
        "chapter_outline_enabled": True,
        "default_range": [1, 50],
        "presets": [[1, 50], [1, 100], [51, 100], [101, 150], [101, 200]],
        "detail_level": "brief",
        "auto_continue": False,
        "batch_chapters": 6,
    },
    "characters": {
        "enabled": True,
        "major_characters_only": True,
        "max_characters": 12,
        "min_mentions": 2,
    },
    "content_metadata_index": {"enabled": False, "independent_job": True, "ordinary_scene_analysis": False},
    # 成人场景专项：独立任务、独立资产；前段优先抽样，可按指定章节范围补充
    "adult_scene": {
        "enabled": True,
        "independent_job": True,
        "sampling": {
            "initial_sample_chapters": 16,
            "normal_sample_budget": 36,
            "max_sample_budget": 72,
            "batch_size": 4,
            "strategy": "front_loaded_adaptive",
            "phase_weights": {"first_third": 0.65, "second_third": 0.25, "final_third": 0.10},
            "opening_priority": {"enabled": True, "preferred_range": [1, 120]},
            "ending_sampling": {"required": False, "force_last_chapter": False},
        },
        "candidates_per_chapter": 40,
        "excerpts_per_call": 12,
        "max_scene_chars": 3600,
        "max_scene_paragraphs": 32,
        "use_llm_merge": True,
    },
    # 文戏 / 性爱戏两类写法细读（独立任务 CRAFT_SCENE；前段优先抽样，可按范围补充）
    "craft_scene": {
        "enabled": True,
        "independent_job": True,
        "sampling": {
            "initial_sample_chapters": 8,
            "normal_sample_budget": 16,
            "max_sample_budget": 32,
            "batch_size": 4,
            "strategy": "front_loaded_adaptive",
            "phase_weights": {"first_third": 0.65, "second_third": 0.25, "final_third": 0.10},
            "opening_priority": {"enabled": True, "preferred_range": [1, 120]},
            "ending_sampling": {"required": False, "force_last_chapter": False},
        },
        "max_chapter_chars": 3600,
        "max_observations": 10,
    },
    "repair": {
        "review_scope": "local",
        "line_context_before": 100,
        "line_context_after": 100,
        "max_context_lines": 1000,
        "chapter_context_before": 2,
        "chapter_context_after": 2,
        "max_expanded_chapters": 20,
        "auto_expand": True,
        "propagate_changes": True,
        "apply_mode": "preview",
    },
    "export": {"allow_partial": True, "allow_incremental": True},
    "llm": {
        "temperature": 0.2,
        "max_retries": 1,
        "use_cache": True,
        "task_max_output_tokens": {
            "STYLE_SAMPLE_ANALYSIS": [1400, 2400],
            # 真实 35B 模型 merge JSON 可能超过 2500 tokens（实测截断），给足余量
            "STYLE_FEATURE_MERGE": [2000, 4200],
            "STYLE_CONVERGENCE_CHECK": [400, 800],
            "PLOT_SKIM_EXTRACTION": [2000, 7000],  # 12章一批曾撞 2000 截断，JSON 解析失败
            "PLOT_GAP_REVIEW": [600, 1800],
            "STAGE_SUMMARY": [900, 1800],
            "GLOBAL_OUTLINE": [2200, 4800],
            "CHARACTER_INCREMENTAL_UPDATE": [800, 1600],
            "CHAPTER_OUTLINE_BRIEF": [1200, 3600],  # 实测成功输出最高 2176/2200（99%）贴顶截断
            "CONTENT_METADATA_CLASSIFICATION": [500, 1200],
            "ADULT_SCENE_DETECT": [1000, 1800],
            "ADULT_SCENE_ANALYZE": [1600, 3400],
            "ADULT_SCENE_PATTERN_MERGE": [2400, 7500],
            "WENXI_ANALYSIS": [1100, 2000],
            "XINGXI_ANALYSIS": [1100, 2000],
            "ASSET_VALIDATION": [400, 800],
            "USER_FEEDBACK_INTERPRETATION": [300, 600],
            "SOURCE_TARGET_LOCATE": [300, 600],
            "TARGETED_SOURCE_REVIEW": [800, 1800],
            "CONCLUSION_CORRECTION": [800, 1800],
            "DEPENDENCY_IMPACT_ANALYSIS": [400, 900],
            "LOGICAL_CONSISTENCY_CHECK": [600, 1200],
            "INCREMENTAL_ASSET_REPAIR": [800, 1800],
            "FORESHADOW_TRACK": [600, 1400],
        },
    },
}


# 两套方案：本地模型（16k 上下文）走 DEFAULT_CONFIG 不动；网络 API 长上下文
# 在解析后叠加这份读取参数 —— 只放宽「每章读多少 / 一批几章」，抽样算法、
# 任务步骤与输出 schema 都不变。切换 provider 后新任务生效；本地切回来是原来那套。
PROVIDER_OVERLAYS: dict[str, dict[str, Any]] = {
    "api": {
        "outline": {
            "batch_chapters": 12,
            "max_material_chars": 60000,
            "chapter_head_chars": 12000,
            "chapter_tail_chars": 200,
        },
        "plot_skimming": {
            "chapter_head_chars": 1200,
            "chapter_tail_chars": 1200,
            "batch_chapters": 12,
            "density_caps": {"high": 6000, "medium": 3000, "low": 1200},
            "explicit_paragraph_chars": 520,
            "event_paragraph_chars": 440,
            "normal_paragraph_chars": 320,
            "max_material_chars": 60000,
        },
        "craft_scene": {"max_chapter_chars": 12000},
        "adult_scene": {"max_scene_chars": 12000, "candidates_per_chapter": 80,
                         "excerpts_per_call": 24},
    },
}


def apply_provider_overlay(config: dict[str, Any], provider: str | None) -> dict[str, Any]:
    overlay = PROVIDER_OVERLAYS.get(str(provider or "").strip().lower())
    if not overlay:
        return config
    return deep_merge(config, overlay)


def deep_merge(base: dict[str, Any], patch: dict[str, Any] | None) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in (patch or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def resolve_config(*, db_config: dict[str, Any] | None = None,
                   global_config: dict[str, Any] | None = None,
                   overrides: dict[str, Any] | None = None,
                   provider: str | None = None) -> dict[str, Any]:
    """默认值 → 全局 → 书籍级 → 当前 provider 的读取方案 → 单次请求覆盖。"""

    config = deep_merge(DEFAULT_CONFIG, global_config)
    config = deep_merge(config, db_config)
    config = apply_provider_overlay(config, provider)
    config = deep_merge(config, overrides)
    mode = str(config.get("reading_mode") or "adaptive_fast")
    if mode not in READING_MODES:
        mode = "adaptive_fast"
    config["reading_mode"] = mode
    if mode == "balanced":
        style = config["style_sampling"]
        style["normal_sample_budget"] = max(
            int(style.get("normal_sample_budget") or 40), int(style.get("extended_sample_budget") or 60)
        )
    return config


def config_hash(config: dict[str, Any]) -> str:
    """缓存键用的配置指纹（只取影响分析结果的字段）。"""

    relevant = {
        k: config.get(k)
        for k in ("reading_mode", "style_sampling", "plot_skimming", "outline", "characters",
                  "content_metadata_index", "adult_scene", "craft_scene")
    }
    raw = json.dumps(relevant, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def mode_spec(mode: str) -> dict[str, Any]:
    return READING_MODES.get(mode) or READING_MODES["adaptive_fast"]
