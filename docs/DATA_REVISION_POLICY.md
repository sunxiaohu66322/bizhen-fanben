# 数据版本与回滚策略（DATA_REVISION_POLICY）

> 适用：`ar_*` 自适应表与 `ar_assets / ar_patches / ar_repair_history`。
> 总原则：**只增不删、稳定 ID、显式版本、可审计回滚；不触碰旧数据（books / chapters / longform_* / 旧导出目录）**。

## 1. 快照（ar_snapshots）

- 唯一键 `(book_id, source_hash)`：同一源文件内容只建一次快照；源文变更生成新快照，旧快照与旧资产保留。
- 预处理可 `--force` 重建同一快照的章节/段落索引，但章节 `chapter_id` 在同一快照内保持稳定（`ch_0001` 递增）。
- `ar_paragraphs` 不存正文，仅索引；回读一律回源文件，保证“源文是唯一事实”。

## 2. 资产（ar_assets）

- `asset_id = stable_asset_id(book_id, source_hash, asset_type, key)`：同书、同源快照、同资产类型与业务键的 `asset_id` 稳定不变；内容变化通过 **递增 `revision`** 表达，主键 `(asset_id, revision)`。
- 每次更新（`upsert_asset` / `append_asset_revision`）写入新行，记录 `revision_reason`、`actor`、`supersedes`、`evidence_refs`；**不物理删除旧版本**。
- 状态机：`provisional → supported → source_verified`；异常/复核态：`disputed / needs_review / corrected / superseded / invalidated / stale`。`stale` 表示上游变更后尚未重算/修复。
- 资产范围 `scope` 如实记录（如 `{"kind":"sampled","chapters":[...]}`、`available_snapshot`、`chapter_outline_range`）；禁止把抽样范围标为 `full-book`。

## 3. 修正补丁（ar_patches）

- 补丁字段：`asset_id / revision_from / revision_to / before / after / diff / reason / evidence_refs / status`。
- 状态：`preview`（预览待审）→ `applied`（已应用）→ `rolled_back`（已回滚）；另有 `rejected`（乐观锁冲突/被拒）、`superseded`（被新补丁取代）。
- **乐观锁**：应用要求 `revision_from == 当前最新 revision`，否则拒绝（`revision_conflict`）并置 `rejected`，绝不覆盖并发修改。
- **回滚**：要求资产当前最新版本等于该补丁应用产生的版本（否则 `rollback_conflict`）；回滚按**先传播补丁、后主补丁**的逆序执行，追加新的 revision 表示回滚结果，补丁置 `rolled_back`。
- 回滚是追加式回退（新 revision 内容等于 `before`），历史版本链完整保留，便于二次审计与再次修正。

## 4. 依赖（ar_asset_dependencies）

- 边 `(source_asset_id, target_asset_id, dependency_type)` 唯一，状态 `fresh / stale / repaired / ignored`。
- 源资产被修正后：已生成传播补丁并应用的边置 `repaired`；未同步的下游边置 `stale`；回滚后恢复 `fresh`。
- 依赖传播只生成候选补丁（需经同一预览/应用/回滚流程），不静默改写下游资产。

## 5. 审计（ar_repair_history）

- 所有修正相关动作持久化到 `ar_repair_history`（`action / detail / review_id / book_id / created_at`），服务重启后仍可查。
- 主要 action：`review_created / feedback_interpreted / target_located / user_preference_recorded / source_context_loaded / source_reviewed / adaptive_context_expanded / patch_proposed / dependency_analyzed / dependent_patch_proposed / patch_applied / patch_rejected / apply_failed / patch_rolled_back / rollback_conflict / review_apply_finished / review_rollback_finished / consistency_check / review_failed`。
- 查询：`GET /api/v1/books/{id}/repair-history`、`novelctl repair-history`。

## 6. 缓存与提示词版本

- `ar_cache` 键包含 `source_hash + input_hash + input_range + task_type + prompt_version + config_hash + schema_version + model_id`；任一变化自然失效，不手动清缓存即可获得新结果。
- `ar_prompt_overrides` 按 `(task_id, version)` 保留覆盖历史，`active=false` 表示已恢复默认；默认提示词在 `app/prompts/adaptive/v1.py`。

## 7. 导出与基线

- `ar_exports` 记录每次导出（`export_id / mode / path / manifest / created_at`），作为增量与修正包的基线。
- 导出包内 `analysisId / assetId` 等稳定，重复导出不产生无意义差异；`validate_package` 预检失败时导出视为无效。
- 修正包仅包含已应用补丁及其影响资产与历史，不修改旧导出包文件。

## 8. 与旧系统共存

- 旧表 `books / chapters / longform_*` 不改结构、不改数据；旧导出目录只读复用（`/adaptive/legacy-exports`）。
- 新功能全部在 `ar_*` 表与 `/api/v1/books/{id}/adaptive/*`、`/api/v1/reviews/*`、`/api/v1/adaptive/*` 路径下，旧 API 行为不变。
