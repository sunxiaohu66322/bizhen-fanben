# 自适应阅读拆书规范（NOVEL-RAG-ADAPTIVE-READING-V3）

> 适用范围：`app/services/adaptive/*`、`app/prompts/adaptive/*`、`migrations/014_adaptive_reading.sql`、`dashboard/adaptive.html`、`app/cli/novelctl.py`。
> 设计原则：**阅读完整度与资料可用度解耦**——不要求全书精读，也能产出可标注范围、可回查证据、可增量修订的拆书资料；旧版全书精读流水线（`longform_*`）与旧导出/旧 API 保持原样并存。

## 1. 阅读模式层（与任务阶段解耦）

定义位置：`app/services/adaptive/modes.py`。

| 模式 key | 名称 | 文风抽样 | 剧情分析 | 细纲 | 场景索引 | 是否要求全书精读 |
| --- | --- | --- | --- | --- | --- | --- |
| `adaptive_fast`（默认） | 快速抽样拆书 | `adaptive`（前密后疏） | `skim`（当前快照略读） | `range_based`（范围式） | `metadata_only` | 否 |
| `balanced` | 均衡拆书 | `extended`（扩大预算 + 额外复核） | `skim_with_review` | `range_based` | `metadata_only` | 否 |
| `exhaustive` | 完整精读 | `full` | `full` | `full` | `full` | 是（复用旧流水线） |

`exhaustive` 标记 `reuse_existing_pipeline: true`，直接沿用旧版逐批精读流水线作为质量对照组，不重写旧逻辑。

### 1.1 配置解析与指纹

- 解析顺序：`DEFAULT_CONFIG` → 全局（`ar_config`，`scope='global'`）→ 书籍级（`ar_config`，`scope='book:{id}'`）→ 单次请求 `overrides`，逐层深合并（`deep_merge`）。
- `reading_mode` 非法值回退 `adaptive_fast`；`balanced` 会把 `style_sampling.normal_sample_budget` 至少提升到 `max(40, extended_sample_budget=60)`。
- `config_hash(config)`：对 `reading_mode / style_sampling / plot_skimming / outline / characters` 做排序 JSON 的 SHA-256 前 32 位，用作任务缓存的配置指纹。

### 1.2 默认参数（`DEFAULT_CONFIG`）

| 分组 | 参数 | 默认值 |
| --- | --- | --- |
| 文风抽样 | `strategy` | `front_loaded_adaptive` |
| | `initial_sample_chapters` / `normal_sample_budget` / `max_sample_budget` / `extended_sample_budget` | `20` / `40` / `80` / `60` |
| | `batch_size` | `5` |
| | `phase_weights` | `first_third 0.70 / second_third 0.20 / final_third 0.10` |
| | `opening_priority` | `enabled=true, preferred_range=[1,200]` |
| | `ending_sampling` | `required=false, force_last_chapter=false` |
| | `adaptive_extension` | `enabled=true, batch_size=5`，新特征/矛盾/风格漂移均触发扩展 |
| | `convergence` | `enabled=true, minimum_samples=10, stable_rounds=3, new_feature_ratio_threshold=0.05`，要求独立证据与跨阶段验证，预算耗尽即停 |
| 剧情略读 | `target` | `available_source_snapshot`（当前已发布快照） |
| | `require_completed_novel` / `require_ending` / `require_full_text_deep_read` | 均为 `false` |
| | `output_granularity` / `infer_missing_events` | `macro` / `false` |
| | `chapter_head_chars` / `chapter_tail_chars` | `200` / `200` |
| | `batch_chapters` | `8` |
| | `phase_reading_density` | `first_third=high, second_third=medium, final_third=low` |
| | `stage_initial_range` | `[50, 100]` |
| 大纲 | `global_outline_enabled` / `chapter_outline_enabled` | `true` / `true` |
| | `default_range` | `[1, 50]`（不自动续跑 `auto_continue=false`） |
| | `presets` | `[1,50] [1,100] [51,100] [101,150] [101,200]` |
| | `detail_level` / `batch_chapters` | `brief` / `6` |
| 人物 | `enabled / major_characters_only / max_characters / min_mentions` | `true / true / 12 / 2` |
| 内容索引 | `enabled / independent_job / ordinary_scene_analysis` | `false / true / false`（独立任务，不混入常规场景分析） |
| 修正 | 见 `TARGETED_REPAIR_SPEC.md` | `line_context 100/100`、`max_context_lines 1000`、`chapter_context ±2`、`max_expanded_chapters 20` |
| 导出 | `allow_partial / allow_incremental` | `true / true` |

## 2. 确定性源文预处理（PREPROCESS）

实现：`app/services/adaptive/preprocess.py`，落库：`ar_snapshots / ar_chapters / ar_paragraphs`。

- **快照**：按源文件内容 `source_hash` 去重（`ar_snapshots UNIQUE(book_id, source_hash)`），不覆盖旧快照；`total_chapters / total_chars / total_lines`。
- **章节**：识别章节标题切分，生成稳定 `chapter_id`（`ch_0001` 递增，重复章号以 `chapter_occurrence` 区分）。
  - 行号/偏移严格对齐去首尾空行后的章节正文：`start_line = eff_start + 1`、`end_line = eff_end`（1-based 物理行号）；`start_offset = line_offsets[eff_start]`、`end_offset = line_offsets[eff_end-1] + len(line)`。
  - `chapter_hash`（章节内容哈希）、`word_count`、`char_count`。
  - 重复章节检测：正文哈希相同则 `duplicate_candidate=true` 且记录 `duplicate_of`，后续抽样/索引默认跳过重复章。
- **段落**：`paragraph_id`、`paragraph_index`、`start_line/end_line`、`start_offset/end_offset`、`local_start/local_end`（章内相对偏移）、`text_hash`。**`ar_paragraphs` 不存正文**，回读一律回到源快照。
- 支持复用已有快照与 `--force` 强制重建；任务可暂停续跑（游标持久化）。

## 3. 前密后疏文风抽样（STYLE_SAMPLE）

实现：`app/services/adaptive/sampling.py`、`style.py`；任务类型 `STYLE_SAMPLE`。

1. **初始抽样计划**：首批 `initial_sample_chapters=20` 章，按阶段权重 `0.70 / 0.20 / 0.10` 分配（前段优先覆盖开篇 `[1,200]` 区间），在阶段区间内均匀取章；不足配额按实际章数收敛。
2. **批次分析**：每批 `batch_size=5` 章，逐章调用 `STYLE_SAMPLE_ANALYSIS`，批次间调用 `STYLE_FEATURE_MERGE` 合并特征。
3. **自适应扩展**：每批后调用 `STYLE_CONVERGENCE_CHECK`。出现新特征（`extend_on_new_features`）、矛盾（`extend_on_contradiction`）、风格漂移（`extend_on_style_shift`）时，按阶段在未用区间内均匀补抽，每轮最多 `batch_size=5` 章，总量不超过 `max_sample_budget=80`（`balanced` 常规预算提升到 60）。
4. **启发式收敛**：样本数 ≥ `minimum_samples=10`，连续 `stable_rounds=3` 轮新特征比例 ≤ `0.05`，且满足独立证据与跨阶段验证时停止；预算耗尽强制停止。
5. **证据程序回查**：模型返回的每条证据经 `store.verify_excerpt` 在章节正文中定位计算行号/偏移，定位失败或文本不匹配的证据直接丢弃（不信任模型给出的位置/行号）。
6. **范围标注**：抽样文风资产 `scope.kind="sampled"` 且列出 `chapters`，`note` 明确“抽样 N/M 章（前密后疏），非全文精读”；`profile_status` 在收敛或样本 ≥10 时为 `supported`，否则 `provisional`。**抽样结论永不写 `full-book`**。
7. 资产：`style_profile`（文风画像）与多个 `style_feature`（特征，带 `scope`：`stable_general / early_stage / opening_specific / uncertain`）；依赖关系 `style_feature -> style_profile`（`part_of`）。
8. 暂停时保留 `resume_cursor`（已完成章号与待处理批次），恢复后从游标继续。

## 4. 剧情略读与粗纲

实现：`app/services/adaptive/plot.py`、`outline_range.py`。

- **剧情略读（PLOT_SKIM）**：对当前可用快照逐批（`batch_chapters=8`）取每章首尾各 200 字做宏观略读，调用 `PLOT_SKIM_EXTRACTION` 产出事件卡（`summary / characters / cause / result / state_changes / unresolved / evidence_refs`），写入 `ar_events` 并生成 `event_card` 资产；不确定时用 `PLOT_GAP_REVIEW` 在批次内定向补读。不推断缺失事件、不要求结局；跳过重复内容/非必要描写/露骨段落。
- **阶段汇总（STAGE_SUMMARY）**：按 `build_stage_ranges`（默认初始区间 `[50,100]` 及其后阶段）汇总事件为 `stage_summary` 资产。
- **全局粗纲（GLOBAL_OUTLINE）**：基于当前快照的已汇总阶段生成 `global_outline` 资产，`scope` 标注 `available_snapshot`（不宣称结局已知）。
- **范围式简明细纲（OUTLINE_RANGE）**：请求范围 `[start, end]` 经 `normalize_range` 校验（`start<1` 或 `end<start` 抛 `ValueError` → API 400 / CLI 退出码 2；超出总章数裁剪到总章数）；逐章调用 `CHAPTER_OUTLINE_BRIEF` 生成 `chapter_outline` 资产（范围资产记录 `scope.kind="chapter_outline_range"`），并建立 `summarized_by` 依赖；**默认只跑请求范围（默认 `[1,50]`），不自动续跑**；支持暂停/续跑。
- **人物资料增量更新（CHARACTER_UPDATE）**：`select_major_characters` 选取主要人物（最多 12，最少提及 2 次），调用 `CHARACTER_INCREMENTAL_UPDATE` 增量合并旧 `state_history` 与 `aliases`，产出 `character_profile` 资产。
- **内容元数据索引（CONTENT_INDEX）**：独立任务（默认关闭，`independent_job=true`）。仅记录 `content_label`（`neutral / mild_suggestive / adult_content / unknown`）、位置（章节、行号、字符偏移）与非露骨叙事上下文（`narrative_context`），**不存储露骨原文**；`done` 状态按 `chapter_id` 记录（重复章号不互相覆盖），覆盖统计按 `content_index_chapter_ids`。语义：**未扫描 ≠ 不存在**，查询未覆盖章节必须如实标注未扫描。

## 5. 任务 DAG、串行调度与暂停/恢复

实现：`app/services/adaptive/runner.py`；表：`ar_tasks`。

- **任务类型**：`PREPROCESS`、`STYLE_SAMPLE`、`PLOT_SKIM`、`STAGE_SUMMARY`、`GLOBAL_OUTLINE`、`CHARACTER_UPDATE`、`OUTLINE_RANGE`、`CONTENT_INDEX`、`TARGETED_REVIEW`、`PIPELINE`。
- **流水线（PIPELINE）**：默认快速拆书步骤 `PREPROCESS → STYLE_SAMPLE → PLOT_SKIM → STAGE_SUMMARY → GLOBAL_OUTLINE → CHARACTER_UPDATE → OUTLINE_RANGE`；每一步创建子任务，**串行执行**，父任务 `progress` 记录 `{done, total, failed, steps, child_statuses}`；子任务全部完成父任务才 `completed`。
- **单书互斥**：同一本书同一时刻只允许一个活跃流水线（`active_pipeline` 检查）；任务状态：`pending / running / paused / completed / failed / cancelled`。
- **暂停/恢复/取消**：支持书级（`pause_book / resume_book / stop_book`）与任务级（`pause_task / resume_task / cancel_task`）。暂停写入 `resume_cursor` 后任务置 `paused`；恢复置 `running` 并从游标继续；调度器以“任务状态非 `paused/cancelled/failed` 且未被取消/暂停集合标记”判定是否继续（修复了任务自然完成被误判暂停导致流水线卡死的问题）。
- **启动恢复**：`recover_running_tasks` 将服务重启前遗留的 `running` 任务置为可恢复状态。
- **进度语义分离**：`status_snapshot` 分开返回任务进度、阅读覆盖（`scanned/skimmed/sampled/deep_read/outline_generated/metadata_indexed/reviewed/corrected` 各自独立计数）与资产统计；UI 与 CLI 均不把“略读/抽样”混同为“精读”。

## 6. 提示词库（18 个任务专用提示词）

实现：`app/prompts/adaptive/v1.py`（默认版本 `adaptive-v1`）、`library.py`、表 `ar_prompt_overrides`。

- 18 个必需任务 ID：`STYLE_SAMPLE_ANALYSIS`、`STYLE_FEATURE_MERGE`、`STYLE_CONVERGENCE_CHECK`、`PLOT_SKIM_EXTRACTION`、`PLOT_GAP_REVIEW`、`STAGE_SUMMARY`、`GLOBAL_OUTLINE`、`CHARACTER_INCREMENTAL_UPDATE`、`CHAPTER_OUTLINE_BRIEF`、`CONTENT_METADATA_CLASSIFICATION`、`ASSET_VALIDATION`、`USER_FEEDBACK_INTERPRETATION`、`SOURCE_TARGET_LOCATE`、`TARGETED_SOURCE_REVIEW`、`CONCLUSION_CORRECTION`、`DEPENDENCY_IMPACT_ANALYSIS`、`LOGICAL_CONSISTENCY_CHECK`、`INCREMENTAL_ASSET_REPAIR`。
- 每项含 `id / task_id / name / version / default_version / defaultVersion / overridden / placeholders / max_output_tokens / maxOutputTokens`（占位符由 `placeholders_of` 用 `string.Formatter` 解析模板得出）。
- 支持列表、读取、覆盖更新（版本递增）、恢复默认（`deactivate_prompt_overrides`）、调用日志；V6 统一提示词库保持不变，新增提示词独立存放于 `app/prompts/adaptive/`。

## 7. Token 预算、指标与缓存

- 每任务输出预算区间 `task_max_output_tokens`（如 `STYLE_SAMPLE_ANALYSIS [1200,2000]`、`GLOBAL_OUTLINE [2000,4000]`、`TARGETED_SOURCE_REVIEW [800,1800]`），`llm.max_retries=1`、`temperature=0.2`。
- 指标表 `ar_llm_calls`：`task_id / book_id / task_type / model_id / prompt_version / input_tokens / output_tokens / elapsed_seconds / retry_count / cache_hit / validation_result / affected_asset_count`；提供 `GET /api/v1/adaptive/llm-calls`。
- 缓存表 `ar_cache`：缓存键含 `source_hash + input_hash + input_range + task_type + prompt_version + config_hash + schema_version + model_id`；`llm.use_cache=true` 可命中复用。

## 8. 资产、证据与版本

- 稳定 `asset_id = stable_asset_id(book_id, source_hash, asset_type, key)`（同书同快照同类型同键稳定不变）；`ar_assets` 主键 `(asset_id, revision)`，每次更新追加新版本，旧版本保留，不物理删除。
- 资产类型：`style_profile / style_feature / event_card / stage_summary / global_outline / chapter_outline / chapter_outline_range / character_profile / consistency_report / user_preference`。
- 资产状态枚举：`provisional / supported / source_verified / disputed / needs_review / corrected / superseded / invalidated / stale`；`review_status`：`unverified / verified / needs_review ...`。
- 证据：`ar_evidence` 保存程序计算的行号/偏移/摘录/哈希；`verify_excerpt` 对正文做空白归一化匹配。
- 依赖：`ar_asset_dependencies(source_asset_id, target_asset_id, dependency_type, status ∈ fresh/stale/repaired/ignored)`。

## 9. 导出契约

实现：`app/services/adaptive/export_pkg.py`；表 `ar_exports`。

- **initial 包**复用旧 YTX/YXH 契约：`style-analysis.json`（`schemaVersion=1`、UUID v4 格式 `analysisId/assetId/sampleId`、`scope.kind ∈ full-book|chapters|excerpt|single-chapter`、`channel.type ∈ external-chatgpt|local-api`、`source`、11 个 `features` 块、`evidence{feature,excerpt,location,confidence,why}`、`reportFile=style-analysis.md`）、`style-analysis.md`、`style-assets.json`、`method-assets.json`（12 维 `METHOD_DIMENSIONS`，`V1.0`）、`method-report.md`、`拆书说明.txt`、`progress.json`、`manifest.json`；YXH 包 `yxh-pack.zip` 含 `<书名>/设定/文风.md`、`设定/人物卡-拆书版.md`、`大纲/大纲.md`、`大纲/细纲_第NNN章.md`、`拆书资料/...`、`README-接书说明.md`。
- **范围诚实性**：抽样文风分析 `scope.kind="chapters"`、`adaptiveMeta.scopeKind="sampled"`；**绝不伪造 `scope.kind=full-book`**。`validate_package` 校验 JSON 可解析、YTX 必需字段、UUID 格式、`scope.kind` 合法性、抽样分析伪造 `full-book` 直接拒绝、证据必须带位置且摘录 ≤200 字。唯一允许 `full-book` 的非旧流水线来源是**已校验的旧版全书成果复用**：`adaptiveMeta.scopeKind="legacy-imported"` 且 `adaptiveMeta.legacyVerified=true` 且 `adaptiveMeta.legacyFullReadVerified=true`（manifest sha256 校验通过 + 证据按当前快照回查通过 + 具备真实全文覆盖记录），否则拒绝。`manifest sha256` 只证明文件完整性，证据位置存在只证明引用可回查，均不单独构成 full-book 依据；也不构成对结论语义支持的证明。
- **有效资产选择（避免新旧冲突同时导出）**：`_collect_bundle` 只取当前源快照且状态非 `invalidated/superseded` 的资产；`style_profile/global_outline/consistency_report` 优先非 legacy 资产（legacy 内优先新 run、高 revision）；`character_profile` 按人物名去重、`chapter_outline` 按章号去重，同一业务键只导出有效版本；`method_asset` 优先完整非 legacy 12 维，其次完整 legacy 12 维，否则现算。旧快照资产保留在库中但不参与新快照导出。
- **incremental 包**：`changed-assets.json`、`summary.json`、`patches.json`、`yxh-incremental/`（仅输出 `changed_ids` 对应变更的细纲/资产文件）。
- **correction 包**：`patches.json`、`revisions.json`、`history.json`、`affected-assets.json`。
- **稳定 ID**：重复导出同一快照时 `analysisId` 与 method `assetId` 保持稳定。
- **旧成果复用**：见 §9.1；旧 longform 运行目录也可经 `GET /api/v1/books/{book_id}/adaptive/legacy-exports` 只读列出（浏览接口本身不等于复用）。

### 9.1 旧 longform 成果复用（LEGACY REUSE）

实现：`app/services/adaptive/legacy_reuse.py`；表：`ar_legacy_imports`（迁移 `015_adaptive_legacy_import.sql`）；入口：`POST/GET /api/v1/books/{book_id}/adaptive/legacy-import`、`novelctl legacy-import / legacy-report`。

- **只读旧目录**：扫描 `data/converted/longform/run-*`（结合 `longform_runs` 表与 `progress.json` 的 `bookId` 归属），不修改旧文件、旧表与旧导出。
- **先校验后导入**：
  - `manifest.json`：逐文件 sha256 校验；缺失/不匹配计入 `invalid_or_unusable_results`，对应资产降级为 `provisional`；
  - `style-analysis.json`：schemaVersion=1、`analysisId` UUID、`scope.kind` 合法、`features` 非空、`channel.type` 合法；每条证据用 `store.verify_excerpt` 按当前源快照重新定位（不采信旧文件声明的行号/章节），未命中计入 `unverified_evidence` 并丢弃，声明章节与程序回查不一致计入 `location_mismatches`（按程序结果记录）；
  - `method-assets.json`：12 维齐全、`assetId` UUID、`title/observation/transferable` 非空；非法或重复维度跳过并计数；
  - `outline.json` / `cards/cards.json` / `beats.json`：结构校验后映射为自适应 `global_outline` / `character_profile` / `chapter_outline`。
- **导入资产**（稳定 `asset_id`，幂等 upsert，不产生重复版本）：
  - `style_profile`（内容带 `source="legacy_longform"`、`legacy_run_id`、`legacy_analysis_id`、`legacy_scope`、`legacy_scope_kind`、`legacy_effective_scope_kind`、`legacy_manifest_verified`、`legacy_full_read`、`legacy_full_read_verified`；`scope.kind="legacy_full_book"` 或 `legacy_{实际范围}`；manifest 通过 + 有已验证证据 +（若声明 full-book）真实全文覆盖记录通过时 `status="source_verified"`，否则 `provisional`）；
  - **真实全文覆盖记录（full-book 硬前提）**：`progress.json` 状态 completed 且 `totalBatches>0`、`completedBatches>=totalBatches`、`failedBatches==0`、`coverage>=0.999`（如有）；`outline.json.coverage` 无 `missingChapters` 且 `chaptersWithProfile>=totalChapters` 且覆盖当前快照章节数；任一不满足则 `legacy_effective_scope_kind` 降级为 `chapters`（有已验证证据章节）或 `excerpt`，`legacyFullReadVerified=false`，`validate_package` 拒绝标 full-book；
  - `style_asset`（旧文风规则资产）、`method_asset`（12 维旧方法资产，保留旧 `assetId`）、`global_outline`、`character_profile`（保留人物卡 md，标注 `contains_creative_suggestions`）、`chapter_outline`。
- **不覆盖自适应资产**：若同键（如 `style_profile`、`global_outline`、人物名、`ch_XXXX`）已被当前快照的自适应资产占用，旧成果改用 legacy 专用键（`legacy_style_profile:run{N}` 等）；重复导入同 run 时命中当前快照已有 legacy 资产 → 计 `deduplicated`，不新增 revision。
- **原文版本变化**：资产稳定 ID 含 `source_hash`；`_resolve_key` 只匹配当前快照资产。新快照重新导入会生成新稳定 ID 并按新快照重新定位证据（行号/章节随原文变化），旧快照资产保留但不参与新快照导出；缓存键含 `source_hash` 自然失效。
- **导出联动与有效资产选择**：导出只取当前快照有效资产；非 legacy 优先于 legacy，同名人物/同章细纲去重，legacy 专用键不会导致新旧冲突资产同时作为当前有效结论导出；某 run 的 12 维 `method_asset` 齐全且无完整非 legacy 方法资产时沿用旧 12 维方法与稳定 `assetId`；文风画像为 legacy 且 `legacyVerified=true` + `legacyFullReadVerified=true` 时导出 `scope.kind="full-book"`、`adaptiveMeta.scopeKind="legacy-imported"`、`legacyRunId`、`legacyFullReadVerified`，可通过 `validate_package`；缺少全文覆盖记录时按实际范围导出为 `chapters`/`excerpt`。
- **实际参与后续任务复用**：`style_sampling.reuse_legacy_if_verified`（默认 true）开启时，`STYLE_SAMPLE` 检测到当前快照上已校验 legacy `style_profile` 且无非 legacy 画像时直接复用：不调用任何模型（`modelCalls=0`），标记旧抽样章节 `sampled`，在任务结果记录 `actualSkippedModelCalls` / `skippedModelCallsDetail`，并写入 `ar_repair_history(action="legacy_style_reuse")`；关闭该开关可强制重新抽样。
- **复用指标**（写入 `ar_legacy_imports.metrics` 与 `ar_repair_history(action="legacy_import")`）：
  - `old_analysis_batches`（旧 `progress.json` `totalBatches`）、`reusable_batches`（`completedBatches` 且产物有效）；
  - `imported_assets` / `updated_assets` / `unchanged_assets` / `deduplicated_assets`；
  - `reused_evidence`（通过当前快照回查的证据数）、`unverified_evidence`、`location_mismatches`；
  - `skipped_model_calls`：**实测跳过调用数**，导入过程本身不调用模型故恒为 0（不以推算冒充实测）；
  - `estimated_model_calls_avoided` 及明细 `estimated_model_calls_avoided_detail`（旧文风批次 + 合并 + 方法 12 维/4 向上取整 + 粗纲 1 + 人物 1 + 每章细纲 N）、`estimated_model_calls_avoided_measured=false`：明确标注为估算；
  - `invalid_or_unusable_results`（manifest 损坏/缺失 + 无效 JSON/结构 + 非法方法条目 + 未验证证据）。
- `--dry-run` 只校验并返回完整报告与指标，不写资产、不写历史/导入记录。

## 10. 数据表（迁移 `014_adaptive_reading.sql`）

只新增 `ar_*` 表，不改 `books / chapters / longform_*`：`ar_config`、`ar_snapshots`、`ar_chapters`、`ar_paragraphs`、`ar_tasks`、`ar_chapter_read_state`、`ar_evidence`、`ar_assets`、`ar_asset_dependencies`、`ar_events`、`ar_content_index`、`ar_reviews`、`ar_patches`、`ar_repair_history`、`ar_llm_calls`、`ar_cache`、`ar_prompt_overrides`、`ar_exports`（迁移 014）；`ar_legacy_imports`（迁移 015，旧成果复用记录与指标）。

`app/services/adaptive/schema.py` 提供幂等自举 `ensure_schema(engine)`（依次执行 014+015；迁移文件不可见但 `ar_config` 已存在时视为就绪），迁移脚本仍是唯一真源；`compose.yaml` 的 `migrate` 服务包含 014 与 015，`app` 服务挂载 `./migrations:/app/migrations:ro`。

## 11. 相关文档

- 定向复核与局部修正：`docs/TARGETED_REPAIR_SPEC.md`
- 维护命令与退出码：`docs/MAINTENANCE_COMMANDS.md`
- 修正 API 契约：`docs/REPAIR_API_CONTRACT.md`
- 数据版本与回滚策略：`docs/DATA_REVISION_POLICY.md`
- 维护能力清单：`docs/maintenance-capabilities.json`

---

## 12. 成人场景专项（2026-12-16 恢复部署）

- 独立任务 adult_scene（与通用剧情略读/内容元数据索引解耦）；可单独调用，也可作为快速流水线附加子任务（默认开启，include_adult_scene 控制）。
- 抽样：复用 sampling.sample_plan 前密后疏（默认前段 65% / 中段 25% / 后段 10%，初始 16 / 常规 36 / 最大 72 章）；指定 chapter_start/chapter_end 时只跑该范围并标 sampling_status=requested_range。
- 识别与细读：adult_scene_DETECT 识别场景候选（分类、露骨等级、角色、叙事功能），adult_scene_ANALYZE 对每个场景细读（参与者/关系、叙事作用、地点氛围、视角、节奏、情绪弧、节拍、感官、露骨风格、语言特征、复用技巧、模式标签）；adult_scene_PATTERN_MERGE 归纳分类/模式/写作特征（失败或关闭时使用基于场景细读的确定性汇总）。
- 证据：所有 evidence 短句经 verify_excerpt 回查原文章节/物理行，未回查到的丢弃并降置信度；普通章节 ambiguous/其他且无提示词的误报会被过滤。
- 资产（通用 ar_assets 稳定 ID + revision）：adult_scene_index（scene_id 稳定，source_location、scene_category、classification、confidence、evidence_status、sampling_status、analysis_revision 等）、adult_scene_category、adult_scene_pattern、adult_scene_style_profile、adult_scene_distribution。
- 导出：初始/增量包加入 成人场景/ 五个 JSON 与 成人场景写作指南.md，并复制到 拆书资料/成人场景写作指南.md、成人场景资产.json；manifest 增加 adultScene 摘要；yxh-pack.zip 包含成人场景资料；validate_package 通过。
- 配置：modes.DEFAULT_CONFIG.adult_scene（enabled/independent_job/sampling/candidates_per_chapter/excerpts_per_call/max_scene_chars/use_llm_merge 等）；plot_skimming.skip_explicit_passages 默认 false，成人向小说荤戏不再从略读材料跳过。
