# 验收矩阵（ACCEPTANCE_MATRIX）

> 更新时间：2026-12-16（第三轮运行验收加固后）
> 说明：原任务书 45 项逐条清单未在当前可访问上下文内以原文形式提供；本矩阵依据本轮 `TASK_OVERRIDE` §2/§7/§8/§9/§10 与 `docs/ADAPTIVE_READING_SPEC.md`、`docs/TARGETED_REPAIR_SPEC.md` 的验收条款建立（编号 `ACC-xx`），逐项标注实现位置、验证方式、证据与真实状态。
> 状态定义：`passed`（已实际运行验证通过，注明环境）｜`local_passed`（仅本地桩/合成数据验证通过，真实环境未验证）｜`blocked`（环境/权限阻塞）｜`excluded`（本轮明确排除）。

## 1. 状态汇总

| 维度 | 状态 | 证据 |
| --- | --- | --- |
| 源码实现 | completed（含旧成果复用与第三轮审核加固） | 本轮 24 个相关文件 Python 3.11 语法检查 bad=0；能力清单 28 项可解析 |
| 本地单元测试 | local_passed：56/56（12.475s） | `RUNTIME_VERIFICATION.md` §1.2 |
| 数据库迁移 014/015 | blocked | `EXECUTION_BLOCKERS.md` B-01/B-03/B-04 |
| 容器部署/重启/健康 | blocked | 同上 |
| 真实 API 冒烟 | blocked | 同上 |
| 真实 LLM 业务冒烟 | blocked | B-05 |
| 定向复核真实模型验证 | blocked（逻辑链路 local_passed） | `test_targeted_review.py`、`test_dependency_repair.py` |
| 旧成果复用 | 实现完成 + local_passed（12 用例，含真实 run-36 只读校验与 8 项风险加固）；真实 PG 导入/幂等 blocked | `test_legacy_reuse.py`、B-04 |
| 下游 WriterX Hermes 导入 | blocked | B-06 |
| 性能基准 | blocked | B-05 |
| 露骨内容专项模块 | excluded | B-07 |

## 2. 逐项矩阵

| ID | 验收要求 | 实现文件 | 验证方式 / 测试 | 证据 | 状态 |
| --- | --- | --- | --- | --- | --- |
| ACC-01 | 项目源码与 8010 部署目录一致、无副本分叉 | `compose.yaml`、`Dockerfile` | 只读检查挂载与目录 | `DEPLOYMENT_STATUS.md` §1 | blocked（容器侧未核对） |
| ACC-02 | 数据库迁移 014 只新增 `ar_*` 表、不改旧表 | `migrations/014_adaptive_reading.sql` | 代码审查 + 本地语法 | 迁移文件仅 `CREATE TABLE IF NOT EXISTS` | local_passed（未真实执行） |
| ACC-03 | 数据库迁移 015（旧成果复用记录） | `migrations/015_adaptive_legacy_import.sql`、`compose.yaml` | 代码审查 + compose 链检查 | migrate 命令含 015；app 挂载 migrations | local_passed（未真实执行） |
| ACC-04 | 部署后容器健康/启动日志/旧页面回归 | `app/main.py`、`dashboard/*.html` | 待执行命令 | `REMAINING_TASKS.md` §P0-4 | blocked |
| ACC-05 | 快速抽样模式（默认） | `app/services/adaptive/modes.py`、`runner.py` | `test_adaptive_reading.py` 模式/配置用例 | 48 tests OK | local_passed |
| ACC-06 | 均衡模式（扩大抽样预算） | `modes.py` | `test_adaptive_reading.py` | `balanced` 提升 normal 预算至 60 | local_passed |
| ACC-07 | 完整精读模式兼容旧流水线 | `modes.py`（`reuse_existing_pipeline`） | 代码审查 | 未改动旧 longform 模块与路由 | local_passed（未真实验证旧流水线） |
| ACC-08 | 前密后疏抽样（0.70/0.20/0.10，首批20/常规40/最大80） | `sampling.py`、`style.py` | `test_adaptive_reading.py` + `test_general_acceptance.py::test_long_book_front_loaded_sampling_plan` | 120 章书计划 40 章（28/8/4 左右），前段 > 中段 ≥ 后段；1000 章配额 `{28,8,4}` | local_passed（本轮修复计划条目/预算/短书开篇区间缺陷） |
| ACC-09 | 自适应样本扩展与启发式收敛 | `sampling.py`、`style.py` | `test_adaptive_reading.py` 抽样扩展/收敛用例 | 收敛稳定轮次/阈值断言 | local_passed |
| ACC-10 | 文风抽样结论不伪造 full-book | `style.py`、`export_pkg.py` | `test_adaptive_reading.py`、`test_incremental_export.py` | scope.kind=`chapters`/`sampled`；伪造 full-book 被 validate 拒绝 | local_passed |
| ACC-11 | 证据位置程序回查、丢弃伪造证据 | `store.py::verify_excerpt`、`style.py` | 单测（每章含伪造证据） | 证据回查断言 | local_passed |
| ACC-12 | 确定性预处理（章节/段落/物理行号/偏移/重复章节） | `preprocess.py`、`store.py` | `test_adaptive_reading.py`、`test_runner_pipeline.py` | 行号/偏移/duplicate_candidate 断言 | local_passed |
| ACC-13 | 剧情略读（当前快照、不要求结局） | `plot.py` | `test_adaptive_reading.py` | 略读+阶段+粗纲用例 | local_passed |
| ACC-14 | 阶段汇总与全局粗纲（scope=available_snapshot） | `plot.py` | 同上 | 粗纲资产 scope 断言 | local_passed |
| ACC-15 | 范围式简明细纲（默认 [1,50]，不自动续跑） | `outline_range.py` | `test_adaptive_reading.py`、`test_runner_pipeline.py`、`test_general_acceptance.py` | 只请求指定范围断言；120 章书 1–50 后不生成 101+ | local_passed |
| ACC-16 | 支持 1–100 / 增量 51–100 / 任意范围补读且不重复生成 | `outline_range.py`、`store.py::upsert_asset` | `test_general_acceptance.py::test_incremental_outline_ranges_do_not_regenerate_previous` | 1–50 后增量 51–100：前 50 资产 revision=1 且内容不变、仅请求 51–100、共 100 章细纲、两个 range 资产 | local_passed（真实运行待验证） |
| ACC-17 | 主要人物资料增量更新 | `characters.py` | `test_adaptive_reading.py` | 增量合并 state_history/aliases | local_passed |
| ACC-18 | 内容元数据索引独立任务（仅标签+位置+非露骨上下文，未扫描≠不存在） | `content_index.py`、`store.py` | `test_adaptive_reading.py` | 覆盖率按 chapter_id 统计断言 | local_passed（真实内容未测试，按 scope 排除） |
| ACC-19 | 任务 DAG/串行调度/单书互斥/优先级/断点恢复 | `runner.py` | `test_runner_pipeline.py` | 4 步流水线、恢复用例 | local_passed |
| ACC-20 | 任务暂停/继续/取消 | `runner.py`、`api/routes/adaptive.py`、`novelctl.py` | `test_runner_pipeline.py`、`test_adaptive_reading.py` | 暂停游标保留断言 | local_passed |
| ACC-21 | 18 个任务专用提示词与覆盖/重置 | `app/prompts/adaptive/v1.py`、`library.py` | `test_adaptive_reading.py` | 18 任务与占位符断言 | local_passed |
| ACC-22 | Token 预算、调用指标、任务级缓存 | `modes.py`、`llm.py`、`store.py` | `test_adaptive_reading.py`、`test_runner_pipeline.py` | 缓存键/指标写入断言 | local_passed |
| ACC-23 | 稳定资产 ID + revision + 版本保留 | `store.py` | `test_targeted_review.py`、`test_legacy_reuse.py` | revision 链断言 | local_passed |
| ACC-24 | 定位器：行号/章节/字符偏移/关键词/自然语言/资产/事件/组合 | `locator.py` | `test_source_locator.py`（9 用例） | 全部定位器用例 | local_passed |
| ACC-25 | 回读预算：前后100行/上限1000行/±2章/最多20章 | `locator.py`、`modes.py` | `test_source_locator.py` | 窗口与上限断言 | local_passed |
| ACC-26 | 定向复核：预览→应用→回滚全链路 | `repair.py`、`store.py` | `test_targeted_review.py` | 全链路断言 | local_passed（真实模型待验证） |
| ACC-27 | 乐观锁冲突与回滚冲突处理 | `repair.py` | `test_dependency_repair.py` | `revision_conflict`/`rollback_conflict` 断言 | local_passed |
| ACC-28 | 依赖传播与关联资产更新 | `repair.py` | `test_dependency_repair.py` | 传播补丁/依赖状态断言 | local_passed |
| ACC-29 | `user_preference` 不修改原著事实 | `repair.py` | `test_targeted_review.py` | 不调用复核且不改资产断言 | local_passed |
| ACC-30 | 目标无法定位（target_unresolved）不误改 | `repair.py` | `test_targeted_review.py` | 用例断言 | local_passed |
| ACC-31 | 证据不足自适应扩展回读 | `repair.py`、`locator.py` | `test_targeted_review.py` | 扩展历史与 needs_review 断言 | local_passed |
| ACC-32 | 逻辑一致性检查（13 类冲突，确定性+可选模型） | `consistency.py` | `test_targeted_review.py` | 确定性 kinds + LLM 检查断言 | local_passed |
| ACC-33 | 修正历史持久化与查询 | `ar_repair_history`、`store.py`、API/CLI | `test_targeted_review.py`、`test_dependency_repair.py` | history 断言 | local_passed |
| ACC-34 | 导出 initial 包复用 YTX/YXH 契约 | `export_pkg.py` | `test_incremental_export.py` | 必需文件/11 features/UUID/12 维/YXH zip 断言 | local_passed |
| ACC-35 | 导出 incremental 包（仅变化资产与补丁） | `export_pkg.py` | `test_incremental_export.py` | changed-assets/patches 断言 | local_passed |
| ACC-36 | 导出 correction 包（补丁/版本/历史/受影响资产） | `export_pkg.py` | `test_incremental_export.py` | correction 用例 | local_passed |
| ACC-37 | 导出预检不伪造 full-book | `export_pkg.py::validate_package` | `test_incremental_export.py`、`test_legacy_reuse.py` | 篡改被拒 + legacy-imported 合法路径；full-book 需 `legacyVerified=true` 且 `legacyFullReadVerified=true` | local_passed |
| ACC-38 | 稳定 assetId / analysisId，重复导出无无意义差异 | `export_pkg.py::stable_uuid4` | `test_incremental_export.py` | 重复导出 ID 相等断言 | local_passed |
| ACC-39 | 旧 longform 成果真实复用（资产/证据/去重/跳过模型调用） | `legacy_reuse.py`、`store.py`、`export_pkg.py`、`style.py`、API/CLI | `test_legacy_reuse.py`（12 用例，含真实 run-36 只读校验） | 19 资产导入、去重、指标、导出联动、STYLE_SAMPLE 零模型调用复用 | local_passed（真实 DB 导入 blocked） |
| ACC-40 | 旧成果复用指标（old/reusable/imported/reused/skipped/invalid） | `legacy_reuse.py`、`ar_legacy_imports` | `test_legacy_reuse.py` | `skipped_model_calls=0` 实测；`estimated_model_calls_avoided=12` 估算单列；任务复用记录 `actualSkippedModelCalls` | local_passed |
| ACC-41 | 旧数据/旧导出/旧 API 保持不动 | 全部改动限定 `ar_*` 与新增命名空间 | 代码审查 | `DEPLOYMENT_STATUS.md` §5 | passed（代码层） |
| ACC-49 | 部分任务未完成时可提前导出有效资产 | `export_pkg.py` | `test_general_acceptance.py::test_partial_pipeline_can_export_early` | 仅文风抽样即可导出且 validate 通过，覆盖语义分开 | local_passed |
| ACC-42 | `novelctl` 维护命令与退出码、`--json`、`--dry-run` | `app/cli/novelctl.py` | 本地桩验证 help/退出码/parser + 单测 | `RUNTIME_VERIFICATION.md` §1.3 | local_passed（真实 DB 执行 blocked） |
| ACC-43 | 持久化维护文档/能力清单/AGENTS.md 可发现 | `docs/*.md`、`maintenance-capabilities.json`、`AGENTS.md` | 文档审查 + JSON 解析 | 25+ 能力项可解析 | passed |
| ACC-44 | 下游 WriterX Hermes 真实导入预检 | `export_pkg.py`（契约）+ 外部导入器 | 内部 validate + 待外部预检 | `REMAINING_TASKS.md` §P1-11 | blocked（B-06） |
| ACC-45 | 真实模型性能基准（首包时间/读取比例/token/缓存命中） | `ar_llm_calls`、`ar_cache`、`export_pkg` | 待真实环境执行 | `REMAINING_TASKS.md` §P2-13 | blocked（B-05） |
| ACC-46 | 真实 API/真实 LLM 普通文学全链路验收 | 全部模块 | 待真实环境执行 | `REMAINING_TASKS.md` §P1-7/8 | blocked |
| ACC-47 | 露骨内容专项模块 | 不处理 | — | `EXECUTION_BLOCKERS.md` B-07 | excluded |
| ACC-48 | 用户权限/安全规则遵守（未绕过被拒命令） | — | 过程记录 | `EXECUTION_BLOCKERS.md` B-01 | passed |
| ACC-50 | legacy full-book 必须具备真实全文覆盖记录（manifest/证据存在不足） | `legacy_reuse.py::_verify_full_read`、`export_pkg.py` | `test_legacy_reuse.py::test_full_book_requires_real_full_read_record` | progress 未完成/outline 缺失均降级 chapters；伪造 legacy full-book 缺 legacyFullReadVerified 被 validate 拒绝 | local_passed |
| ACC-51 | legacy 专用键不得导致新旧冲突资产同时导出 | `export_pkg.py`（`_latest_asset/_dedupe_by/_select_stored_method_assets`） | `test_legacy_reuse.py::test_conflicting_adaptive_and_legacy_assets_export_effective_only`、`test_superseded_legacy_profile_not_effective` | 文风/粗纲取自适应、人物林舟只出现一次、细纲第1章只出现一次、方法资产取自适应 12 维、superseded 不生效 | local_passed |
| ACC-52 | `skipped_model_calls` 实测与估算分离 | `legacy_reuse.py`、`style.py`、`novelctl.py` | `test_legacy_reuse.py`（dry-run/导入/STYLE_SAMPLE 复用用例） | 导入 `skipped_model_calls=0` + `estimated_model_calls_avoided=12`；复用任务 `modelCalls=0`、`actualSkippedModelCalls>0` | local_passed |
| ACC-53 | 历史资产实际参与后续任务复用（非仅入库） | `style.py`（`reuse_legacy_if_verified`）、`modes.py` | `test_legacy_reuse.py::test_style_task_reuses_legacy_profile_without_model_calls` | 零 LLM 调用、不增 revision、标记 sampled、写 `legacy_style_reuse` 历史；关闭开关后恢复抽样 | local_passed |
| ACC-54 | 原文版本变化后证据重定位与旧快照资产失效 | `legacy_reuse.py::_resolve_key`、`export_pkg.py` | `test_legacy_reuse.py::test_snapshot_change_relocates_evidence_and_invalidates_old_snapshot_assets` | 新快照重新导入生成新 asset_id（19 个）、证据行号 +1、旧资产保留但不导出、同新快照重复导入 deduplicated=19 | local_passed |
| ACC-55 | 真实 PostgreSQL 下 015 迁移与 legacy 导入幂等/冲突/API | `migrations/015_*.sql`、`store.py`、`api/routes/adaptive.py` | 待真实环境执行 | `REMAINING_TASKS.md` §P0-3/§P1-10 | blocked（B-04） |
| ACC-56 | 真实部署（重启/健康/原页面/真实 API/真实 CLI/真实模型业务/性能/下游导入）整体验收 | 全部模块 | 待真实环境执行 | `REMAINING_TASKS.md` §P0/§P1/§P2 | blocked（B-01/B-03/B-04/B-05/B-06） |

## 3. 结论

- 源码实现、本地逻辑测试（56 用例）、部署配置修复、旧成果复用实现（含第三轮 8 项风险审核加固）与文档交接已完成。
- **真实部署、真实数据库迁移、真实 API、真实 CLI、真实 LLM、真实下游导入、性能基准均未完成（blocked）**，因此不得宣布整个改造任务全部完成；需按 `REMAINING_TASKS.md` 在具备权限的环境继续验收并回填本矩阵。

---

## 实际部署后状态更新（2026-12-16 · DSH）

| 项目 | 实际状态 | 证据 |
| --- | --- | --- |
| 迁移 014/015 | passed | docker compose run --rm migrate applied；19 张 ar_* 表 |
| 容器部署/重启/健康/页面 | passed | /health 200；/adaptive 200；容器重启后 API 正常 |
| 真实 API 冒烟 | passed | modes/prompts(21)/config/books/adaptive status/adult-scenes/export/tasks 均 200 |
| 本地单元测试 | passed 64/64 | pytest 9.2.0 容器内 3.47s |
| 真实 LLM 普通文学流水线 | 部分 passed | Book #11 style/plot/stage/global_outline/characters/outline(2章) 完成并导出通过；adult_scene 子任务因并发/重启暂停（误报已清理） |
| 真实 LLM 成人场景专项 | passed | Book #12：8 场景/8 章、source_verified×8、3 分类、5 模式、10 维写作档案、分布统计 |
| 真实导出 initial/incremental/correction | passed | Book #11 三种模式 validation.passed=True；Book #12 初始导出含成人资料，yxh-pack 纳入 |
| 旧成果复用真实 PG | passed | Book #10/run-36 imported=20，重复 deduplicated=20；ar_legacy_imports 3 行 |
| 下游 WriterX Hermes 导入 | 未验证 | 无真实导入器入口；未伪造 |
| 定向复核/回滚真实模型 | 未验证（单测 passed） | 本次未跑真实 moex 闭环 |
| 页面真人点击验收 | 未验证 | 未做 ego lite 实操 |
| 露骨内容专项模块 | passed（本地部署） | 代码/任务/资产/导出/真实模型 8 场景已验证 |
