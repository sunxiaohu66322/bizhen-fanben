# Novel-RAG 文档索引

## 版本与运行

| 类型 | 当前口径 | 查阅位置 |
| --- | --- | --- |
| 软件版本 | 0.9.0 | [pyproject.toml](../pyproject.toml)、[服务默认配置](../app/config.py)、[环境变量模板](../.env.example) |
| 需求版本 | v0.9 | [当前 PRD](prd/novel-rag-prd-v0.9.md) |
| 历史需求版本 | v0.8 | [归档 PRD](prd/archive/novel-rag-prd-v0.8-2026-09-24.md) |
| 数据库迁移 | SQL 文件名前缀决定执行顺序 | [迁移目录](../migrations/)、[本机启动](../README.md#本机开发) |
| 书籍索引版本 | 书籍重新建库后递增。公开快照固定到清单记录的版本 | [快照清单](../sql/fixtures/public-books/manifest.json) |

运行与接入说明见[项目 README](../README.md)和[写作参考 Skill](../skills/novel-rag-writing/SKILL.md)。

## 自适应拆书与定向修正（V3）

| 文档 | 内容 |
| --- | --- |
| [自适应阅读规范](ADAPTIVE_READING_SPEC.md) | 阅读模式层、预处理、前密后疏抽样、剧情略读/粗纲/范围细纲、人物增量、内容索引、任务 DAG、18 提示词、缓存指标、导出契约 |
| [定向复核与局部修正规范](TARGETED_REPAIR_SPEC.md) | 定位器类型、回读预算、复核流程、结论/claim 枚举、`user_preference` 分流、一致性检查、依赖传播、乐观锁与回滚 |
| [维护命令手册](MAINTENANCE_COMMANDS.md) | `novelctl` 全子命令、退出码、容器运维与冒烟命令 |
| [修正 API 契约](REPAIR_API_CONTRACT.md) | 全部自适应 HTTP 路由、请求/响应字段与状态枚举 |
| [数据版本与回滚策略](DATA_REVISION_POLICY.md) | 快照、资产 revision、补丁状态、乐观锁、依赖状态、审计历史、缓存与导出基线 |
| [维护能力清单](maintenance-capabilities.json) | 机器可读能力目录（命令/API/dry-run/json/可恢复性） |
| [V3 任务记录](tasks/NOVEL-RAG-ADAPTIVE-READING-V3.md) | 交付物清单、测试与验证记录 |
| [部署状态](DEPLOYMENT_STATUS.md) | 实际项目/挂载/迁移/服务状态与回滚方式 |
| [运行验证记录](RUNTIME_VERIFICATION.md) | 已执行的本地验证与未执行的真实环境验证 |
| [执行阻塞记录](EXECUTION_BLOCKERS.md) | 阻塞类型、被拒命令、所需权限 |
| [剩余任务清单](REMAINING_TASKS.md) | 具备权限后的待办与判定标准 |
| [验收矩阵](ACCEPTANCE_MATRIX.md) | 逐项验收状态（passed/local_passed/blocked/excluded） |

## 数据与评测

- [三书公开测试库](../README.md#公开测试库)用于演示部署与恢复。作品数据的公开范围见[数据说明](../sql/fixtures/public-books/NOTICE.md)。
- [写作对照结果](../README.md#rag-写作对照结果)比较两种场景的八篇终稿，使用 DeepSeek 和 GPT 评分。
- 历史检索评测使用本地观察数据。复现四书结果需要报告列出的版本和索引，公开测试库可用于三书检索演示。

### 检索报告

| 报告 | 范围 |
| --- | --- |
| [四书检索基线](../reports/retrieval-baseline-multi-book-2026-11-13.md) | 28 条单书探针、4 条聚合探针与重排耗时，2026 年 11 月 16 日更新 |
| [风格与技法路由诊断](../reports/meta-route-diagnosis-2026-11-13.md) | 查询构造与向量同质化问题 |
| [Meta 向量重建](../reports/meta-vector-rebuild-2026-11-16.md) | 重建前后指标、命令和复现条件 |
| [单书检索基线](../reports/archive/retrieval-baseline-ma-zhitu-2026-09-29.md) | 归档的《马之途》10 条探针 |
