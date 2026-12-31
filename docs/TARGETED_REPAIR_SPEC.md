# 定向复核与局部修正规范（EXTENSION: TARGETED_REVIEW_AND_REPAIR）

> 实现：`app/services/adaptive/locator.py`、`repair.py`、`consistency.py`；表：`ar_reviews / ar_patches / ar_repair_history / ar_evidence / ar_asset_dependencies`。
> 目标：用户用自然语言或定位器指出某处错误时，只回读必要的原文片段，区分“原著事实纠错”与“用户偏好”，生成字段级补丁，预览→应用→回滚全程可审计，并把变更传播到受影响的关联资产。

## 1. 定位器类型（`LOCATOR_TYPES`）

| 类型 | 说明 | 关键字段 |
| --- | --- | --- |
| `line_range` | 源文件物理行范围（1-based） | `start_line`, `end_line` |
| `chapter_range` | 章节号范围 | `start_chapter`, `end_chapter`（或 `start`, `end`） |
| `char_offset` | 字符偏移范围 | `start_offset`, `end_offset` |
| `text_anchor` | 文本锚点（原文摘录） | `text` / `excerpt` |
| `character_name` | 人物名（含别名） | `name` / `character_name` |
| `event_description` | 事件描述（关键词匹配事件库/原文） | `description` |
| `asset_id` | 目标资产（及其证据） | `asset_id` / `asset_ids` |
| `natural_language` | 自然语言查询（关键词回退，含 `query` 键） | `query` / `text` |
| `composite` | 组合多个定位器 | `items` / `locators` |

- 所有定位结果给出：`chapter_id / chapter_number / start_line / end_line / start_offset / end_offset / excerpt / keywords / candidates`。
- 行号一律由程序根据字符偏移换算（`_line_of_offset`），不采信模型估算；支持关键词、角色别名、资产证据、事件描述检索；`SOURCE_TARGET_LOCATE` 模型只对候选做重排（`resolve_locator`），不新增候选。

## 2. 上下文预算与自适应回读

默认值来自 `repair` 配置组：

| 参数 | 默认 | 含义 |
| --- | --- | --- |
| `line_context_before` / `line_context_after` | `100 / 100` 行 | 命中行前后各回读上限 |
| `max_context_lines` | `1000` | 单次回读总行数硬上限（超出截断） |
| `chapter_context_before` / `chapter_context_after` | `2 / 2` 章 | 需要扩章时前后最多各扩 2 章 |
| `max_expanded_chapters` | `20` | 单次复核最多回读章节数 |
| `auto_expand` | `true` | 证据不足时自动扩大回读 |

- 回读内容按物理行号从源快照读取（`GET /books/{id}/source/lines` / `novelctl source-lines`），并记录 `source_context_loaded` 历史。
- 证据不足（`needs_more_evidence`）触发自适应扩展：先扩行到上限，再按 ±2 章、最多 20 章扩章；每次扩展写 `adaptive_context_expanded` 历史。

## 3. 复核流程

1. **创建复核（TARGETED_REVIEW 任务）**：入参 `instruction / locator / target_assets / user_claim / feedback_type / review_scope / auto_expand / propagate_changes / apply_mode / priority`。
2. **反馈解释**（`USER_FEEDBACK_INTERPRETATION`）：把用户输入解析为结构化反馈，写 `feedback_interpreted` 历史。
3. **定位**：确定性定位目标章节/行/资产；写 `target_located` 历史。
4. **`user_preference` 分流**：`feedback_type="user_preference"` 时**不调用原著复核**（不把偏好当事实错误），记录 `user_preference_recorded` 历史，产出 `user_preference` 资产，不修改被指资产。
5. **原著事实纠错复核**（`TARGETED_SOURCE_REVIEW`）：基于回读原文片段与目标资产内容比对，产出结论（`verdict`）与 `claim_type`。
6. **结论状态映射**（`_VERDICT_TO_STATUS`）：

   | 复核结论 `verdict` | 资产/主张状态 |
   | --- | --- |
   | `confirmed` | `supported` |
   | `partially_correct` | `corrected` |
   | `incorrect` | `corrected` |
   | `insufficient_evidence` | `needs_review` |
   | `unknown` | `provisional` |

   同时存在结论级状态枚举（用于复核结果与补丁）：`supported / corrected / needs_review / provisional / target_unresolved`。`target_unresolved` 表示定位失败/无目标资产，不触发原文复核，复核直接结束并如实标注。
7. **claim types（用户主张类型）**：`_FEEDBACK_TYPES` = `factual_error / missing_information / incorrect_inference / incorrect_location / character_identity_error / relationship_error / chronology_error / style_error / outline_error / logical_conflict / user_preference / unknown`。
8. **生成补丁**（`CONCLUSION_CORRECTION` / `INCREMENTAL_ASSET_REPAIR`）：每个补丁记录 `asset_id / asset_type / revision_from / revision_to / before / after / diff（字段级路径差异 diff_fields） / reason / evidence_refs / status`；写 `patch_proposed` 历史。若结论无需修改（`need_repair=false`），不生成补丁。
9. **应用模式**：`apply_mode="preview"`（默认，只生成预览补丁，需显式 apply）或 `auto_apply`（生成后立即应用）。
10. **依赖传播**（`propagate_changes=true` 时）：对已应用资产的下游依赖调用 `DEPENDENCY_IMPACT_ANALYSIS`（`dependency_analyzed`），必要时生成带 `propagated_from` / `propagated_from_patch` 的传播补丁（`dependent_patch_proposed`）；`propagate_changes=false` 时不调用该提示词，主资产应用后相关依赖边置 `stale`。

## 4. 补丁应用（乐观锁）与回滚

- **应用**：校验 `patch.revision_from` 与资产当前最新 `revision` 一致；不一致返回冲突 `revision_conflict`，补丁置 `rejected`，写 `patch_rejected` 与 `apply_failed` 历史，不覆盖他人修改。
- **版本链**：应用成功则追加新 revision（`append_asset_revision`），资产状态更新为 `corrected / supported` 等，补丁置 `applied`；写 `patch_applied`。
- **回滚**：校验目标版本仍为补丁应用后的版本（否则 `rollback_conflict`，写 `rollback_conflict` 历史）；回滚顺序为**先传播补丁、后主补丁**，追加回滚 revision，补丁置 `rolled_back`，写 `patch_rolled_back` 与 `review_rollback_finished`；依赖边恢复 `fresh`。
- **依赖状态规则**（修复后逻辑）：仅当依赖的 `source_asset_id` 属于本次应用资产时处理；若 `(target, source)` 在本次已修复对中则置 `repaired`；否则若 target 未在本次应用集合且依赖原为 `fresh`，置 `stale`。
- 所有动作写入 `ar_repair_history`（`action / detail / review_id / created_at`），服务重启后仍在。

## 5. 逻辑一致性检查（consistency）

实现：`app/services/adaptive/consistency.py`；任务/接口 `POST /books/{id}/consistency/check`、`novelctl consistency`。

- **冲突类型 `CONFLICT_KINDS`（13 类）**：`character_identity / character_alias / character_relationship / character_state / event_chronology / event_causality / location / stage_outline / chapter_outline / global_outline / evidence_reference / style_feature_scope / method_dependency`。非法 kind 统一归一为 `evidence_reference`。
- **确定性检查**（不调用模型）：证据引用是否可回查、文风特征 scope 是否越界（抽样不得标 full-book）、章节细纲与范围/粗纲一致性、人物别名/关系/状态自洽、阶段与粗纲一致性、方法依赖等。
- **模型检查**：调用 `LOGICAL_CONSISTENCY_CHECK` 补充事件时序/因果等语义冲突。
- **发现项字段**：`kind / asset_ids / description（≤160 字） / severity(low|medium|high) / suggested_action(mark_conflict|downgrade|invalidate) / source(deterministic|llm)`。
- 产出 `consistency_report` 资产并写 `consistency_check` 历史；`apply_actions=true`（CLI `--apply`）时对高/中风险项执行状态标记（`needs_review / invalidated` 等）。

## 6. 错误与边界

- 定位不到目标：复核状态 `target_unresolved`，不调用 `TARGETED_SOURCE_REVIEW`，不产生补丁。
- 证据不足：自动扩展回读（受 §2 预算约束）；扩展后仍不足则结论 `needs_review`。
- 乐观锁冲突：应用/回滚返回 `errors` 列表（含 `revision_conflict` / `rollback_conflict`），CLI 退出码 `4`。
- 所有 `diff / before / after` 读取兼容 JSONB 字符串与对象两种形态（`_parse_json_field`）。
