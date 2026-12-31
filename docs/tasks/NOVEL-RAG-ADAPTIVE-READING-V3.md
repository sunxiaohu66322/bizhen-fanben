# 任务记录：NOVEL-RAG-ADAPTIVE-READING-V3

## 1. 任务概述

在既有“范本观察台 / Novel-RAG”之上，以**最小侵入、旧能力并存**的方式实现 V3 自适应抽样拆书与定向修正能力：

- 阅读模式层：`adaptive_fast`（默认）、`balanced`、`exhaustive`（保留旧全书精读流水线）。
- 阅读完整度与资料可用度解耦：抽样/略读/粗纲/范围细纲即可产出可标注范围、可回查证据的资料。
- 确定性源文预处理、前密后疏文风抽样、当前快照剧情略读+阶段汇总+粗纲、范围式简明细纲、内容元数据索引、人物增量更新。
- 任务 DAG + 串行调度、单书互斥、暂停/恢复；18 个任务专用提示词；Token 预算/指标/缓存。
- 稳定资产 ID + revision + 乐观锁 + 依赖传播 + 版本保留 + 回滚；证据程序回查。
- 定向复核与局部修正（多定位器、模糊定位、`user_preference` 区分、自适应回读、结论枚举、claim types、一致性检查、修正历史）。
- 导出 initial / incremental / correction，复用旧 YTX/YXH 契约且不伪造 `scope.kind=full-book`。
- `novelctl` CLI 与独立 UI 入口。

## 2. 交付物清单

### 2.1 数据库

- `migrations/014_adaptive_reading.sql`：新增 18 张 `ar_*` 表（不修改旧表）。
- `compose.yaml`：`migrate` 服务追加 014。

### 2.2 后端

- `app/services/adaptive/`：`modes.py`、`preprocess.py`、`sampling.py`、`style.py`、`plot.py`、`outline_range.py`、`characters.py`、`content_index.py`、`store.py`、`locator.py`、`repair.py`、`consistency.py`、`export_pkg.py`、`runner.py`、`llm.py`、`schema.py`。
- `app/prompts/adaptive/`：`v1.py`（18 个提示词默认库）、`library.py`（覆盖/版本/重置/渲染/日志）。
- `app/api/routes/adaptive.py`：配置、提示词、状态、任务、拆书入口、资产/事件/覆盖、定位/回读、复核/补丁/回滚、一致性、历史、导出、旧导出复用。
- `app/cli/novelctl.py`：CLI 全部子命令、退出码、`--json`、`--dry-run`。
- `app/main.py`：注册自适应路由与 `/adaptive` 页面。

### 2.3 前端

- `dashboard/adaptive.html`：自适应拆书页（独立按钮入口、进度语义分开、复核/补丁/回滚/导出入 口）。
- `dashboard/index.html`：入口链接。

### 2.4 测试

- `tests/adaptive_test_support.py`：本地测试桩与合成书数据。
- `tests/fake_adaptive_store.py`：内存版 Store 假实现。
- `tests/test_adaptive_reading.py`（14）：提示词库、模式/配置、预处理、抽样计划/扩展/收敛、文风抽样与证据回查、暂停游标、略读/阶段/粗纲、范围细纲、人物增量、内容索引、定位器基础。
- `tests/test_source_locator.py`（9）：行号/偏移/锚点/关键词/别名/资产证据/事件/组合定位、模型仅重排候选、回读窗口 100/100、±2 章、上限 1000 行/20 章、物理行读取。
- `tests/test_targeted_review.py`（6）：预览→差异→应用→回滚全链路、auto_apply、`user_preference` 分流、`target_unresolved`、证据不足自适应扩展、一致性检查。
- `tests/test_dependency_repair.py`（4）：依赖传播补丁、回滚顺序与依赖状态、`propagate_changes=false`、`need_repair=false`、乐观锁冲突、回滚冲突。
- `tests/test_incremental_export.py`（5）：initial 包 YTX/YXH 契约与 `validate_package`、重复导出 ID 稳定、incremental、correction、篡改 full-book 被拒、旧导出复用。
- `tests/test_runner_pipeline.py`（3）：预处理幂等/复用/强制、流水线 4 步串行与父任务进度、暂停/恢复/取消、书级控制、未知任务类型、启动恢复。

### 2.5 文档

- `docs/ADAPTIVE_READING_SPEC.md`
- `docs/TARGETED_REPAIR_SPEC.md`
- `docs/MAINTENANCE_COMMANDS.md`
- `docs/REPAIR_API_CONTRACT.md`
- `docs/DATA_REVISION_POLICY.md`
- `docs/maintenance-capabilities.json`
- `docs/tasks/NOVEL-RAG-ADAPTIVE-READING-V3.md`（本文件）
- `AGENTS.md`、`docs/README.md` 索引更新。

## 3. 验证记录

- 语法检查：全部新增/修改 Python 文件通过 Python 3.11 `ast.parse(feature_version=(3, 11))` 检查（0 失败）。
- 单元测试（本地，无外部服务，使用测试桩）：6 个测试文件共 41 个用例通过，耗时约 6 秒（详见交付报告）。
- CLI：`--help` 正常、非法 JSON/缺参数退出码 2、各子命令 parser 解析通过。
- 限制说明：本地环境无 fastapi/sqlalchemy/pydantic/httpx/pytest 且无法访问容器/PostgreSQL，因此迁移 014 的实际执行、真实 API 冒烟、真实 LLM 调用耗时未在本地完成，需按 `docs/MAINTENANCE_COMMANDS.md` §3–4 在容器内验证。

## 4. 工程续作（2026-12-16 第二轮）

### 4.1 本轮代码改动

- `migrations/015_adaptive_legacy_import.sql`：新增 `ar_legacy_imports`（旧成果复用报告与指标）。
- `compose.yaml`：migrate 链追加 015；`app` 服务挂载 `./migrations:/app/migrations:ro`（修复容器内 `ensure_schema()` 读不到 014/015 的部署隐患）。
- `app/services/adaptive/schema.py`：`ensure_schema()` 支持 014+015 多文件；迁移文件不可见时探测 `ar_config` 表。
- `app/services/adaptive/legacy_reuse.py`（新增）：旧 longform 成果复用——manifest sha256/结构/证据回查校验、稳定资产 ID 幂等导入、不覆盖自适应资产（legacy 专用键）、复用指标、`--dry-run`。
- `app/services/adaptive/store.py` + `tests/fake_adaptive_store.py`：`save_legacy_import` / `list_legacy_imports`；FakeStore 支持 `longform_runs` 与旧导入记录。
- `app/services/adaptive/export_pkg.py`：`_collect_bundle` 优先沿用完整的旧 12 维 `method_asset`；`build_ytx_style` 支持 `legacy-imported` 范围诚实标注；`validate_package` 允许 `legacyVerified=true` 的 legacy full-book。
- `app/api/routes/adaptive.py`：新增 `POST/GET /books/{book_id}/adaptive/legacy-import`。
- `app/cli/novelctl.py`：新增 `legacy-import`、`legacy-report` 子命令。
- `app/services/adaptive/sampling.py`：修复抽样计划缺陷——扩展批次章节未进入 `plan["chapters"]`（批次与条目不一致）、短书开篇优先铺满全书破坏前密后疏、补抽总量可能超 `normal_sample_budget`、末章被均匀抽样强制包含；修复后 120 章书按 28/8/4 左右前密后疏且总数硬上限 40。
- 测试新增：`tests/test_legacy_reuse.py`（7 用例）、`tests/test_general_acceptance.py`（3 用例）。

### 4.2 本轮验证结果

- 本地桩单测：**51 tests in 8.628s OK**（8 个测试文件）。
- 语法检查：33 个相关 Python 文件 Python 3.11 `ast.parse` bad=0；`maintenance-capabilities.json` 27 项能力可解析。
- CLI：`--help` 退出码 0、参数错误退出码 2、新子命令 parser 解析通过（本地桩）。
- 真实旧 run-36 产物只读校验通过（manifest 7 文件 sha256 一致、12 维方法资产齐全、outline/cards/beats 可映射）。

### 4.3 本轮阻塞（详见 `docs/EXECUTION_BLOCKERS.md`）

- B-01 command_safety：含 `docker`/`wsl.exe`/`curl` 的组合检查命令被安全规则拒绝；未重试、未绕过。
- B-02~B-06：本地缺真实依赖、无法访问容器/PostgreSQL/真实模型、可访问文件系统内无 WriterX Hermes 导入器。
- 因此真实迁移、容器部署、真实 API/LLM 冒烟、真实旧成果导入、下游导入预检、性能基准均标记 blocked；交接文档见 `docs/DEPLOYMENT_STATUS.md`、`docs/RUNTIME_VERIFICATION.md`、`docs/EXECUTION_BLOCKERS.md`、`docs/REMAINING_TASKS.md`、`docs/ACCEPTANCE_MATRIX.md`。

## 5. 运行验收加固（2026-12-16 第三轮，TASK: ADAPTIVE_V3_RUNTIME_ACCEPTANCE）

- 旧成果复用审核加固（`app/services/adaptive/legacy_reuse.py`）：新增 `_verify_full_read` 真实全文覆盖记录校验（progress 状态/批次/失败数/coverage + outline 覆盖/缺失章节 + 当前快照章节数），不满足时 `legacy_effective_scope_kind` 降级为 `chapters`/`excerpt` 且资产 `provisional`；`_resolve_key` 仅匹配当前快照；`skipped_model_calls` 导入实测恒为 0，推算值改名 `estimated_model_calls_avoided` 并标 `estimated_model_calls_avoided_measured=false`。
- 导出有效资产选择（`app/services/adaptive/export_pkg.py`）：`_latest_asset/_dedupe_by/_effective_assets` 按当前快照 + 非 legacy 优先 + legacy 新 run + revision/updated_at 选择；人物按名去重、细纲按章号去重、方法资产非 legacy 完整 12 维优先；`superseded/invalidated` 不导出；`adaptiveMeta` 增加 `legacyFullReadVerified/legacyFullRead`，`validate_package` 对 legacy full-book 同时要求 `legacyVerified=true` 与 `legacyFullReadVerified=true`。
- 实际复用（`app/services/adaptive/style.py`、`modes.py`）：`style_sampling.reuse_legacy_if_verified`（默认 true）开启时 `STYLE_SAMPLE` 复用当前快照已校验 legacy `style_profile`，零模型调用并记录 `actualSkippedModelCalls`/`skippedModelCallsDetail` 与 `legacy_style_reuse` 历史。
- CLI（`app/cli/novelctl.py`）：`legacy-import` 非 JSON 输出区分"实测跳过调用"与"估算可避免调用"。
- 测试：`tests/test_legacy_reuse.py` 新增 5 个用例（共 12 个），覆盖 full-book 覆盖记录降级与预检拒绝、新旧冲突有效资产选择、superseded 不生效、原文版本变化证据重定位与旧快照资产不导出、STYLE_SAMPLE 零调用复用；全套 **56 tests OK**（本地桩 12.475s）。
- 文档：更新 `docs/ADAPTIVE_READING_SPEC.md` §9/§9.1、`docs/maintenance-capabilities.json`（28 项能力）、`docs/DEPLOYMENT_STATUS.md`、`docs/RUNTIME_VERIFICATION.md`、`docs/EXECUTION_BLOCKERS.md`、`docs/REMAINING_TASKS.md`、`docs/ACCEPTANCE_MATRIX.md`、`AGENTS.md`。
- 真实部署/迁移/真实 API/真实 CLI/真实模型/真实 PG 幂等/下游导入/性能仍为 **blocked**（B-01/B-03/B-04/B-05/B-06），未绕过、未虚报。
