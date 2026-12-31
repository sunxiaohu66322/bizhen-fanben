# 运行验证记录（RUNTIME_VERIFICATION）

> 更新时间：2026-12-16（含第三轮运行验收加固）
> 原则：区分"本地测试桩验证"与"真实环境运行验证"；后者本轮因权限/环境阻塞未执行，如实记录，不虚构结果。

## 1. 本轮实际执行的验证（可复现）

执行目录：`//wsl.localhost/Ubuntu-24.04-Codex/home/dev/novel-rag-v2`（WSL 项目根，Windows 侧 Git Bash 访问）
本地解释器：Windows Python 3.13（无 fastapi/sqlalchemy/pydantic/httpx/pytest），使用 `tests/adaptive_test_support.ensure_stubs()` 注入最小桩。

### 1.1 语法检查（Python 3.11 目标版本）

```bash
python - <<'PY'
import ast, pathlib
files = [...]  # 自适应模块、提示词、路由、CLI、测试共 39 个文件
for f in files: ast.parse(pathlib.Path(f).read_text(encoding='utf-8'), feature_version=(3,11))
PY
```

结果：第三轮复核 24 个相关文件（adaptive 模块、路由、CLI、提示词、两个测试文件）bad=0；此前全量自适应相关文件 33 个 bad=0。

### 1.2 单元测试（本地桩，合成普通文学文本 + FakeLLM）

```bash
PYTHONPATH=. python -m unittest tests.test_adaptive_reading tests.test_source_locator \
  tests.test_targeted_review tests.test_dependency_repair tests.test_incremental_export \
  tests.test_runner_pipeline tests.test_legacy_reuse tests.test_general_acceptance
```

结果（第三轮最新）：**Ran 56 tests in 12.475s — OK**（原有 41 + 第二轮 `test_legacy_reuse.py` 7 个与 `test_general_acceptance.py` 3 个 + 第三轮 legacy 复用审核加固新增 5 个，`test_legacy_reuse.py` 共 12 个用例）。

| 测试文件 | 用例数 | 覆盖内容 |
| --- | --- | --- |
| `test_adaptive_reading.py` | 14 | 18 提示词与占位符、提示词覆盖/重置、阅读模式与 config_hash、书籍级配置、预处理章节/段落/偏移/重复章节、抽样配额/扩展/收敛、文风抽样 scope=sampled 与证据回查、暂停游标、略读+阶段+粗纲、范围细纲、人物增量、内容索引、定位器基础 |
| `test_source_locator.py` | 9 | 行号/偏移/锚点/关键词/角色别名/资产证据/事件/组合定位、模型仅重排候选、回读窗口 100/100、±2 章、上限 1000 行/20 章、物理行读取 |
| `test_targeted_review.py` | 6 | 预览→差异→应用→回滚、auto_apply、user_preference 分流、target_unresolved、证据不足自适应扩展、一致性检查 |
| `test_dependency_repair.py` | 4 | 依赖传播补丁、回滚顺序与依赖状态、propagate_changes=false、need_repair=false、乐观锁冲突、回滚冲突 |
| `test_incremental_export.py` | 5 | initial 包 YTX/YXH 契约与 validate_package、重复导出稳定 ID、incremental、correction、篡改 full-book 被拒、旧导出列出 |
| `test_runner_pipeline.py` | 3 | 预处理幂等/复用/强制、流水线串行与父任务进度、暂停/恢复/取消、书级控制、未知任务类型、启动恢复 |
| `test_legacy_reuse.py` | 12 | 旧 run 发现、dry-run 指标（不写资产）、真实导入 19 个资产、幂等重复导入全去重不增版本、不覆盖自适应资产（legacy 专用键）、导出联动（legacy-imported full-book + legacyFullReadVerified + 旧 12 维 method assetId 稳定 + validate 通过）、manifest 损坏/位置不符/非法 JSON 拒绝、无旧 run/未预处理报错、**仓库真实旧 run-36 产物只读校验通过**；第三轮新增：full-book 缺真实全文覆盖记录降级且 validate 拒绝伪造、新旧冲突资产只导出有效版本（人物/细纲去重、方法资产非 legacy 优先）、superseded 资产不生效、原文版本变化后证据重定位+旧快照资产不参与导出、STYLE_SAMPLE 复用 legacy 画像零模型调用并记录 actualSkippedModelCalls |
| `test_general_acceptance.py`（本轮新增） | 3 | 120 章长篇前密后疏抽样计划（40 章硬上限、前段 28 / 中段 8 / 后段 4 左右、不强制末章、批次与章节条目一致）；范围细纲 1–50 后增量 51–100（只请求 51–100、前 50 资产 revision/内容不变、不自动续跑 101+）；仅完成文风抽样即可提前导出且 validate 通过、覆盖语义分开 |

> 本轮新增验收测试实际发现并修复了 1 个抽样计划缺陷：`sample_plan()` 中扩展批次先写入 `chosen_set` 导致 `plan["chapters"]` 缺少阶段配额补抽章节、批次与条目不一致；同时首批"开篇优先"在短书（<200 章）铺满全书破坏前密后疏，且总抽样数可能超过 `normal_sample_budget`。修复：开篇优先区间夹到第一阶段边界、扩展补抽受总预算硬上限约束、不强制抽最后一章（短书除外）。修复后当轮 51 个测试全部通过（第三轮最新 56 个）。

### 1.2.1 第三轮运行验收加固（legacy 复用审核，本地桩实测）

针对 `TASK: ADAPTIVE_V3_RUNTIME_ACCEPTANCE` 对旧成果复用机制的 8 项风险审核，源码范围内完成最小修复并新增 5 个测试（全部本地桩验证，真实 PG/模型仍 blocked）：

| 风险点 | 审核发现 | 处置（代码 + 测试证据） |
| --- | --- | --- |
| manifest hash 只证明完整性 | 原实现 `legacyVerified` 仅依赖 manifest + 证据存在 | `_verify_full_read` 明确记录校验依据；文档与资产 `uncertainties` 写明 manifest/证据程序回查不构成语义支持证明 |
| 证据位置存在 ≠ 支持结论 | 原实现未区分 | 保留 `why/confidence`，在 `legacy_scope` 不确定性中显式声明；未伪造语义核验结论 |
| `legacyVerified=true` 不得单独作为 full-book 依据 | 原实现直接沿用旧 `scope.kind=full-book` | 新增 `legacy_full_read`（progress 状态/批次/失败数/coverage + outline 覆盖/缺失章节 + 当前快照章节数）→ `legacy_effective_scope_kind`；不满足降级 chapters/excerpt、资产 provisional；`validate_package` 要求 `legacyVerified=true` 且 `legacyFullReadVerified=true` 且 `legacyScopeKind=full-book`（`test_full_book_requires_real_full_read_record`） |
| legacy 专用键导致新旧冲突资产同时导出 | 原 `_latest_asset/_assets_of` 依赖 key 排序，`legacy_*` 会抢占自适应资产；人物/细纲同名重复导出；legacy 方法无条件覆盖 | 有效资产选择：非 legacy 优先 → legacy 新 run → revision → updated_at；人物按名去重、细纲按章号去重；方法资产非 legacy 完整 12 维优先；`superseded/invalidated` 排除；只导出当前快照资产（`test_conflicting_adaptive_and_legacy_assets_export_effective_only`、`test_superseded_legacy_profile_not_effective`） |
| 历史资产实际参与后续任务复用 | 原仅入库与导出沿用，STYLE_SAMPLE 仍调用模型 | `STYLE_SAMPLE` 复用已校验 legacy 画像：零模型调用、标记 sampled、记录 `actualSkippedModelCalls` 与明细、写 `legacy_style_reuse` 历史；`style_sampling.reuse_legacy_if_verified=false` 可关闭（`test_style_task_reuses_legacy_profile_without_model_calls`） |
| `skipped_model_calls` 不得推算冒充实测 | 原值由旧批次/资产数量推算 | 导入 metrics：`skipped_model_calls=0`（导入不调模型），推算值改名 `estimated_model_calls_avoided` 并标 `estimated_model_calls_avoided_measured=false`；实测跳过数只在任务实际复用后写入 `actualSkippedModelCalls` |
| 原文版本变化后证据重定位/缓存失效 | `_resolve_key` 跨快照误判已导入；导出未按快照过滤 | `_resolve_key` 只匹配当前快照；导出只取当前快照有效资产；新快照重新导入生成新稳定 ID、证据行号随原文后移（+1）、旧资产保留但不导出；缓存键含 `source_hash`（`test_snapshot_change_relocates_evidence_and_invalidates_old_snapshot_assets`） |
| dry-run/实际导入/重复导入/冲突/导出 | 原有覆盖 | 现有与新增用例继续覆盖：dry-run 零写入、19 资产导入、重复导入 19 deduplicated、冲突 legacy 键、导出预检通过 |
| 真实 PG 幂等 | 无法连接 PostgreSQL | **blocked（B-04）**，仅在 FakeStore 验证逻辑幂等；需按 `REMAINING_TASKS.md` 在真实 PG 复测 |

### 1.3 CLI 验证（本地桩，不连接数据库）

| 命令 | 结果 |
| --- | --- |
| `python -m app.cli.novelctl --help` | 退出码 0 |
| `review --book 1`（缺 --instruction/--locator） | 退出码 2 |
| `review --book 1 --locator '{bad'` | 退出码 2 |
| 新子命令 parser：`legacy-import` / `legacy-report` | 解析成功，绑定 `cmd_legacy_import` / `cmd_legacy_report` |

> 说明：无桩环境下直接运行 `python -m app.cli.novelctl` 会因缺少 `sqlalchemy` 以退出码 1 失败；容器内已安装真实依赖，不受影响。

### 1.4 真实历史产物只读校验（非 LLM 调用）

- 只读解析 `data/converted/longform/run-36`（旧短篇测试书《两段模型测试》的通用拆书产物，普通文学内容）：
  - manifest 中 7 个文件 sha256 全部匹配（`verified=true`）；
  - `style-analysis.json` schemaVersion=1、scope.kind=`full-book`；
  - `method-assets.json` 12 个维度全部通过结构与 UUID 校验（invalid=0）；
  - `outline.json` 可映射为自适应粗纲（含 logline/parts/cast）；
  - `cards/cards.json` 解析出人物卡；`beats.json` 解析出 2 章细纲；`progress.json` totalBatches=1。
- 说明：该 run 对应旧书不在当前 `data/books` 中，无法对当前快照做证据回查，因此未执行真实导入；导入逻辑由合成书稿单测验证。

### 1.5 真实依赖环境下的测试（2026-12-16 已执行）

容器内（`docker compose exec -T app`，镜像内 Python 3.11 + 真实依赖）执行：

```bash
docker compose exec app python -m pytest tests/test_adaptive_reading.py tests/test_source_locator.py \
  tests/test_targeted_review.py tests/test_dependency_repair.py tests/test_incremental_export.py \
  tests/test_runner_pipeline.py tests/test_legacy_reuse.py tests/test_general_acceptance.py -q
```

**结果：56 passed in 3.04s**（仅 pytest-asyncio 一条配置告警，非失败）。B-01/B-02 已解除（WSL/Docker 命令可执行）。

## 2. 真实运行验证（2026-12-16 已执行/进行中）

| 验证项 | 状态 | 结果 |
| --- | --- | --- |
| PostgreSQL 迁移 014/015 | **已执行** | 库内 19 张 `ar_*` 表（含 `ar_legacy_imports`） |
| 容器重启与健康检查、启动日志 | **已验证** | `/health` 200、`/adaptive` 200；启动日志无 error/`adaptive_recover_skipped` |
| 真实 API 冒烟（`/adaptive`、modes） | **已验证** | modes 返回 3 模式默认 `adaptive_fast` |
| 真实 CLI（`novelctl --help/books/status`） | **已验证** | 退出码 0，32 子命令齐全 |
| 真实 LLM 流水线（book 11 通用短篇 / book 12 成人短篇） | **进行中** | STYLE_SAMPLE、PLOT_SKIM、adult_scene 等任务经常驻 runner 真实跑通，模型调用成功 |
| Token 输出预算修复 | **已验证** | `STYLE_SAMPLE_ANALYSIS` 等分析类任务上限调至 2400–5000；book 12 STYLE_SAMPLE 6 次调用成功无截断 |

## 3. 已完成的替代性验证（不等同于真实运行）

- 导出包内部预检 `validate_package` 在 FakeStore + 合成书稿上通过（含 legacy-imported full-book 合法路径与 sampled 伪造 full-book 拒绝路径）。
- 依赖传播、乐观锁、回滚、一致性检查、范围细纲、内容索引、暂停恢复等均通过本地逻辑级单测。
- 这些结果**只证明代码逻辑与契约一致**，不能替代 `RUNTIME_VERIFICATION.md` §2 的真实环境验证。

---

## 真实环境验收补记（2026-12-16 · DSH）

- 测试容器内：64 passed in 3.47s（tests/test_adult_scene.py + 原 8 个测试文件；pytest 9.2.0 现场安装，tests 目录 docker cp 进容器）。
- 实测迁移：docker compose run --rm migrate 输出 014/015 applied；r_% 表 19 张。
- 实测模型：moex 8775（Qwen3.6-35B），Book #12 成人场景 8/8 场景、8 章覆盖、证据全部 verified；Book #11 通用阶段 style/plot/stage/outline/characters/outline_range 全部完成并导出通过。
- 实测导出：Book #11 initial/incremental/correction validation passed；Book #12 initial 含成人场景目录与 拆书资料/成人场景写作指南.md、成人场景资产.json，manifest adultScene 计数 8/3/5/true/true。
- 实测旧成果复用：Book #10 run-36 首次 imported=20，重复 deduplicated=20，ar_legacy_imports 3 行；skipped_model_calls=0，stimated_model_calls_avoided=9/8。
- 未执行：WriterX Hermes 真实导入、真实模型定向复核/回滚、ego 页面点击验收。
