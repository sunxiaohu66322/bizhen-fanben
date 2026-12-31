# 定向修正 API 契约

> 路由定义：`app/api/routes/adaptive.py`（挂载前缀 `/api/v1`）。页面入口：`GET /adaptive`。
> 所有响应为 JSON（下载接口除外）；错误统一 `{"detail": "..."}` 或 HTTP 状态码：`400` 参数/范围非法、`404` 资源不存在、`409` 状态冲突/乐观锁冲突、`503` 依赖未就绪。

## 1. 配置与提示词

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/adaptive/modes` | 阅读模式列表与默认值 |
| GET / PUT | `/adaptive/config` | 全局配置读取 / 更新（JSON patch） |
| GET / PUT | `/books/{book_id}/adaptive/config` | 书籍级配置读取 / 更新 |
| GET | `/adaptive/prompts` | 提示词列表：`{"prompts":[...], "libraryVersion":"adaptive-v1", "count":18}` |
| GET / PUT | `/adaptive/prompts/{task_id}` | 单个提示词读取 / 覆盖更新（版本递增） |
| POST | `/adaptive/prompts/{task_id}/reset` | 恢复默认（停用覆盖） |
| GET | `/adaptive/prompts/{task_id}/logs` | 该提示词的调用日志 |
| GET | `/adaptive/llm-calls` | 模型调用指标（可按 task_type / task_id 过滤） |

## 2. 状态、任务与拆书入口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/books/{book_id}/adaptive/status` | 进度快照：任务进度、阅读覆盖（scanned/skimmed/sampled/deep_read/outline_generated/metadata_indexed/reviewed/corrected 分开）、资产统计 |
| POST | `/books/{book_id}/adaptive/preprocess` | 确定性预处理（`{"source": "...", "force": false}`） |
| POST | `/books/{book_id}/adaptive/style` | 文风抽样任务 |
| POST | `/books/{book_id}/adaptive/plot` | 剧情略读任务 |
| POST | `/books/{book_id}/adaptive/stage-summary` | 阶段汇总任务 |
| POST | `/books/{book_id}/adaptive/global-outline` | 全书粗纲任务 |
| POST | `/books/{book_id}/adaptive/outline` | 范围细纲任务，body 必填 `{"start": 1, "end": 50}`（`end<start` 或 `start<1` → 400） |
| POST | `/books/{book_id}/adaptive/characters` | 人物增量更新 |
| POST | `/books/{book_id}/adaptive/content-index` | 内容元数据索引（独立任务） |
| POST | `/books/{book_id}/adaptive/pipeline` | 串行流水线（可带 `steps` / `ranges` / `with_content_index` / `config`） |
| GET | `/books/{book_id}/adaptive/tasks` | 任务列表（可按 `task_type` / `status` 过滤） |
| GET | `/books/{book_id}/adaptive/tasks/{task_id}` | 任务详情（含 `progress / resume_cursor / result`） |
| POST | `/books/{book_id}/adaptive/tasks/{task_id}/pause` | 暂停任务 |
| POST | `/books/{book_id}/adaptive/tasks/{task_id}/resume` | 恢复任务 |
| POST | `/books/{book_id}/adaptive/tasks/{task_id}/cancel` | 取消任务 |
| POST | `/books/{book_id}/adaptive/pause` | 暂停该书活跃任务/流水线 |
| POST | `/books/{book_id}/adaptive/resume` | 恢复该书暂停任务 |
| POST | `/books/{book_id}/adaptive/stop` | 停止/取消该书活跃任务 |

## 3. 资产、事件与覆盖

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/books/{book_id}/adaptive/assets` | 资产列表（`asset_type` / `status` 过滤） |
| GET | `/books/{book_id}/adaptive/assets/{asset_id}` | 资产详情（含版本历史，可指定 revision） |
| GET | `/books/{book_id}/adaptive/events` | 事件卡列表（`chapter_start` / `chapter_end` 过滤） |
| GET | `/books/{book_id}/adaptive/coverage` | 覆盖统计（语义分开） |
| GET | `/books/{book_id}/adaptive/outline-ranges` | 已生成的细纲范围列表 |
| GET | `/books/{book_id}/adaptive/content-index` | 内容元数据索引（`chapter_number` / `content_label` 过滤）；未扫描章节如实标注 |

## 4. 定向复核与修正

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/books/{book_id}/source/locate` | 确定性定位：body 为定位器（`line_range / chapter_range / char_offset / text_anchor / character_name / event_description / asset_id / natural_language / composite`），返回候选位置 |
| GET | `/books/{book_id}/source/lines?start_line=&end_line=&max_lines=` | 按源文件物理行号读取原文（`start_line >= 1`） |
| POST | `/books/{book_id}/reviews` | 创建定向复核 |
| GET | `/books/{book_id}/reviews` | 复核列表（`status` / `limit`） |
| GET | `/reviews/{review_id}` | 复核详情（含结果、补丁、主张类型、结论状态） |
| GET | `/reviews/{review_id}/diff` | 补丁差异视图（字段级 before/after/diff） |
| POST | `/reviews/{review_id}/apply` | 应用补丁：`{"patch_ids": [...], "actor": "api"}`（可省略 patch_ids 应用全部 preview 补丁）；乐观锁冲突返回 `409` / `errors` 含 `revision_conflict` |
| POST | `/reviews/{review_id}/rollback` | 回滚已应用补丁：`{"patch_ids": [...], "actor": "api"}`；冲突 `rollback_conflict` |
| POST | `/books/{book_id}/consistency/check` | 逻辑一致性检查：`{"use_llm": true, "apply_actions": false}` |
| GET | `/books/{book_id}/repair-history` | 修正历史（`review_id` / `limit`） |

### 4.1 创建复核请求体

```json
{
  "instruction": "第三章主角境界描述有误",
  "locator": {"type": "chapter_range", "start_chapter": 3, "end_chapter": 3},
  "target_assets": ["asset_id_1"],
  "user_claim": "此时主角尚未筑基",
  "feedback_type": "factual_error",
  "review_scope": "local",
  "auto_expand": true,
  "propagate_changes": true,
  "apply_mode": "preview",
  "priority": "normal",
  "config": {}
}
```

- `feedback_type` 枚举：`factual_error / missing_information / incorrect_inference / incorrect_location / character_identity_error / relationship_error / chronology_error / style_error / outline_error / logical_conflict / user_preference / unknown`。
- `apply_mode`：`preview`（默认，仅生成预览补丁）| `auto_apply`（生成后立即应用）。
- `instruction` 与 `locator` 至少提供一个（CLI 强制；API 缺失时返回 400）。

### 4.2 复核结果关键字段

```json
{
  "review_id": "rv_...",
  "status": "completed",
  "result": {
    "feedback_type": "factual_error",
    "verdict": "partially_correct",
    "claim_type": "factual_error",
    "conclusion_status": "corrected",
    "target_unresolved": false,
    "context": {"lines_read": 42, "chapters_read": 1, "expanded": false},
    "patches": [
      {
        "patch_id": "pt_...",
        "asset_id": "asset_id_1",
        "asset_type": "character_profile",
        "revision_from": 2,
        "revision_to": 3,
        "before": {},
        "after": {},
        "diff": {},
        "reason": "...",
        "status": "preview",
        "propagated_from": null
      }
    ]
  }
}
```

- 结论/补丁状态：`preview / applied / rolled_back / superseded / rejected`；复核结论映射：`confirmed→supported`、`partially_correct|incorrect→corrected`、`insufficient_evidence→needs_review`、`unknown→provisional`、定位失败→`target_unresolved`。
- `user_preference`：不调用原著复核，不改动被指资产，记录 `user_preference` 资产与 `user_preference_recorded` 历史。
- 应用/回滚响应：`{"review_id": "...", "applied": [...], "errors": [...], "status": "..."}`；有 `errors` 时 HTTP 409（CLI 退出码 4）。

### 4.3 一致性检查请求/响应

请求：`{"use_llm": true, "apply_actions": false, "config": {}}`
响应：`{"report_asset_id": "...", "findings": [{"kind": "...", "asset_ids": [], "description": "...", "severity": "low|medium|high", "suggested_action": "mark_conflict|downgrade|invalidate", "source": "deterministic|llm"}], "applied": []}`

## 5. 导出

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/books/{book_id}/adaptive/export/{mode}` | `mode ∈ initial / incremental / correction`；body 可含 `{"since": "<ISO时间>", "validate": true}` |
| POST | `/books/{book_id}/export/corrections` | 修正包导出别名入口 |
| GET | `/books/{book_id}/adaptive/exports` | 导出记录列表 |
| GET | `/books/{book_id}/adaptive/exports/{export_id}/download` | 下载导出 zip |
| GET | `/books/{book_id}/adaptive/legacy-exports` | 列出旧 longform 运行目录（只读浏览） |
| POST | `/books/{book_id}/adaptive/legacy-import` | 导入旧 longform 已验证通用资产；body `{"run_id": null, "dry_run": false, "asset_types": []}`；未预处理返回 409，run 不存在返回 409 |
| GET | `/books/{book_id}/adaptive/legacy-import?limit=10` | 最近复用报告、历史指标与可用旧 run 列表 |
