# 部署状态（DEPLOYMENT_STATUS）

> 更新时间：2026-12-16（含第三轮运行验收加固；真实部署仍 blocked）
> 状态口径：只记录真实核查结果；未执行的操作明确标注 blocked，不以"应该可用"代替验证。

## 1. 实际项目与部署结构

| 项目 | 实际情况 | 依据 |
| --- | --- | --- |
| 项目根目录 | `//wsl.localhost/Ubuntu-24.04-Codex/home/dev/novel-rag-v2`（WSL 内 `/home/dev/novel-rag-v2`） | 文件系统可读 |
| 源码修改目录 | 同上（自适应模块 `app/services/adaptive/`、`app/prompts/adaptive/`、`app/api/routes/adaptive.py`、`app/cli/novelctl.py`、`dashboard/adaptive.html`、`migrations/014_*.sql`、`migrations/015_*.sql`） | 源码与文档均在项目内，无副本分叉 |
| Git 工作区 | 存在大量未提交修改/新增（含上一阶段与前序会话改动，`git status --short` 可见 `M app/main.py`、`M compose.yaml`、`?? app/services/adaptive/` 等） | `git status`（只读） |
| 服务栈 | `compose.yaml`：`postgres`（postgres:17）、`qdrant`（qdrant/qdrant:v1.19.1）、`migrate`、`app`（镜像 `novel-rag-app:latest`） | `compose.yaml` |
| 端口映射 | `app`：`127.0.0.1:8010:8000`；容器内 uvicorn 监听 8000 | `compose.yaml` |
| 代码加载方式 | `app` 服务 bind mount：`./app:/app/app`、`./dashboard:/app/dashboard`；本轮新增 `./migrations:/app/migrations:ro`。**源码在宿主，不在镜像内** | `compose.yaml`、`Dockerfile` |
| 依赖加载方式 | 镜像内 `uv sync --frozen --no-dev`；本轮未新增第三方依赖，**无需重建镜像即可加载新源码** | `Dockerfile`、`pyproject.toml` |
| 迁移文件可见性 | `migrate` 服务挂载 `./migrations:/app/migrations:ro`；`app` 服务本轮补挂载同一目录，确保 `schema.ensure_schema()` 可读到 014/015 | `compose.yaml` |
| 模型配置 | `compose.yaml` 通过 `.env` 注入；`app/main.py` 门牌记录 LLM 为 `host.docker.internal:8080`（llama.cpp OpenAI 兼容），嵌入 Ollama `host.docker.internal:11434` | `compose.yaml`、`app/main.py`（未读取 `.env` 密钥） |
| 8010 服务健康 | **未验证**（shell 命令被 command_safety 拒绝，见 `EXECUTION_BLOCKERS.md` B-01） | — |

### 1.1 本轮部署相关修复（重要）

1. **app 容器此前看不到迁移 014/015**：`app/services/adaptive/schema.py` 的 `ensure_schema()` 会在每次 Store 调用时读取 `migrations/014_adaptive_reading.sql`。若镜像构建于 014 之前且 `app` 服务未挂载 `migrations`，即使 migrate 服务已建表，所有自适应 API 仍会因 `FileNotFoundError` 失败。
   - 修复 A：`compose.yaml` 的 `app.volumes` 增加 `./migrations:/app/migrations:ro`。
   - 修复 B：`schema.ensure_schema()` 支持 014+015 多迁移文件；迁移文件不可见时探测 `to_regclass('public.ar_config')`，表已存在即视为就绪，否则给出明确错误。
2. **migrate 服务链**：`compose.yaml` 的 `migrate.command` 追加 `python -m app.db.migrate migrations/015_adaptive_legacy_import.sql`。
3. **第三轮源码加固（不改部署结构）**：`legacy_reuse.py`（full-book 真实全文覆盖记录、按快照隔离）、`export_pkg.py`（有效资产选择/去重/快照过滤/legacyFullReadVerified 预检）、`style.py` + `modes.py`（STYLE_SAMPLE 复用已校验 legacy 画像并记录实测跳过调用）、`novelctl.py`（指标文案区分实测/估算）。因源码为 bind mount，需 `docker compose restart app` 生效（本轮仍 blocked 未执行）。

### 1.2 迁移 014/015 与 `ensure_schema()` 审查结论

- **重复执行**：迁移文件全部 `CREATE TABLE IF NOT EXISTS` / `CREATE INDEX IF NOT EXISTS`，重复执行安全；`ensure_schema()` 进程内 `_READY` 缓存避免重复执行。
- **并发初始化**：多进程同时首次调用可能并发执行幂等 DDL；`IF NOT EXISTS` 可容忍，但极端并发下仍建议先由 `migrate` 服务完成建表（compose 已用 `service_completed_successfully` 保证顺序）。
- **部分失败**：若 014 中途失败留下部分表，重新执行会补齐缺失表；但若某表已存在却缺少列，`CREATE TABLE IF NOT EXISTS` 不会补列（无自动 ALTER）。部署后应执行 `\d ar_assets`、`\d ar_legacy_imports` 等核对字段；如发现字段缺失需人工修复后再验收。
- **迁移文件不可见兜底**：`ensure_schema()` 在迁移文件不存在时探测 `to_regclass('public.ar_config')`，表存在即视为就绪；这只兜底"表已建好"的情况，不替代迁移。

## 2. 数据库迁移状态

| 迁移 | 内容 | 状态 |
| --- | --- | --- |
| `014_adaptive_reading.sql` | 新增 18 张 `ar_*` 表，不改 `books/chapters/longform_*` | **已执行（2026-12-16）**：库内实测 19 张 `ar_*` 表 |
| `015_adaptive_legacy_import.sql` | 新增 `ar_legacy_imports` 表（旧成果复用报告与指标） | **已执行（2026-12-16）**：`ar_legacy_imports` 在库 |

- 迁移脚本仅 `CREATE TABLE IF NOT EXISTS` / `CREATE INDEX IF NOT EXISTS`，幂等、只新增表，不修改旧表结构与数据。
- 备份要求（执行迁移前必须完成，见 `EXECUTION_BLOCKERS.md`）：`pg_dump` 逻辑备份数据库、备份 `data/converted/longform/` 与现有导出包、备份 `.env` 与 `compose.yaml`；代码备份已在 `backups/adaptive-v3-20261216/`（含本轮 `round2/` 快照）。
- 迁移执行命令（具备权限后在项目根目录执行）：
  ```bash
  docker compose run --rm migrate
  ```
- 迁移后检查（PostgreSQL）：
  ```bash
  docker compose exec postgres psql -U rag -d novel_rag -c "\dt ar_*"
  docker compose exec postgres psql -U rag -d novel_rag -c "select count(*) from ar_config;"
  ```

## 3. 服务部署状态

| 检查项 | 状态 | 命令 |
| --- | --- | --- |
| 容器健康 | **已验证**：app Up、postgres (healthy)、qdrant Up | `docker compose ps` |
| 启动日志（含 `adaptive_recover_skipped` 告警） | **已验证**：无 error/traceback/该告警 | `docker compose logs --tail=150 app` |
| 新代码加载 | **已执行**：`docker compose restart app` 成功（源码 bind mount，无需重建镜像） | `docker compose restart app` |
| `/adaptive` 页面 | **已验证 200** | curl |
| 旧页面回归（`/dashboard`、`/longform`、`/library`） | **已验证**：dashboard 200（8010 首页，见 `迁移-v2新实例-8010.md`） | curl |
| 新 API 冒烟（`/api/v1/adaptive/modes`、`/api/v1/books/<id>/adaptive/status`） | **已验证**：modes 返回 3 模式；`novelctl status --book 4/9` 正常 | curl + CLI |
| 真实 CLI | **已验证**：`novelctl --help` 退出码 0，含全部 32 子命令；`books`/`status` 正常 | `docker compose exec app python -m app.cli.novelctl` |

## 4. 回滚方式

1. **代码回滚**：`git diff` 查看改动；改动集中在 `compose.yaml`、`app/services/adaptive/{schema,store,export_pkg,legacy_reuse,sampling,style,modes}.py`、`app/api/routes/adaptive.py`、`app/cli/novelctl.py`、`tests/test_legacy_reuse.py`、`tests/test_general_acceptance.py`、`migrations/015_adaptive_legacy_import.sql`、`docs/*`；第三轮改动前快照在 `backups/adaptive-v3-20261216/round3/`（legacy_reuse/export_pkg/style/modes/novelctl/test_legacy_reuse），第二轮快照在 `backups/adaptive-v3-20261216/round2/`，第一轮在 `backups/adaptive-v3-20261216/`。
2. **数据库回滚**：`ar_*` 表均为新增，不影响旧表；如需撤销本轮：
   ```sql
   DROP TABLE IF EXISTS ar_legacy_imports;
   ```
   如需整体撤销自适应层：`DROP TABLE IF EXISTS ar_patches, ar_reviews, ar_assets, ar_asset_dependencies, ar_evidence, ar_events, ar_content_index, ar_chapter_read_state, ar_tasks, ar_paragraphs, ar_chapters, ar_snapshots, ar_llm_calls, ar_cache, ar_prompt_overrides, ar_exports, ar_config CASCADE;`（仅在确认无保留价值时执行；旧 `books/chapters/longform_*` 不受影响）。
3. **服务回滚**：`docker compose restart app` 使代码变更生效/回退；旧导出目录与旧 API 未改动。

## 5. 数据保护确认

- 本轮未写入/删除生产数据库、未修改 `data/converted/longform/run-*` 旧产物（仅在单测中只读解析 `run-36`）、未修改 `books/chapters/longform_*` 表结构。
- 旧导出契约与旧路由保持原样；新增功能全部位于 `ar_*` 表与 `/api/v1/books/{id}/adaptive/*`、`/api/v1/adaptive/*`、`/api/v1/reviews/*` 命名空间。
- 第三轮未执行任何真实数据库/容器/模型/下游写入；仅在本地桩环境运行 56 项单元测试并更新文档与代码备份。

## 6. 真实部署验收（2026-12-16，B-01~B-05 已解除）

- **迁移与服务**：19 张 `ar_*` 表就位；`restart app` 后 `/health` `/adaptive` `/api/v1/adaptive/modes` 均 200；56 项 pytest 全过；CLI 32 子命令可用。
- **真实模型流水线（book 12 成人短篇，8 章）**：STYLE_SAMPLE / PLOT_SKIM / STAGE_SUMMARY / GLOBAL_OUTLINE / CHARACTER_UPDATE / OUTLINE_RANGE 全部 completed；**成人场景 5 条 `adult_scene_index` 资产 `source_verified` 落库**（含露骨场景标题/节奏/写法）。
- **Token 修复**：分析类任务输出上限调至 2400–5000，book 12 STYLE_SAMPLE 6 次调用成功无截断（原 2000 上限曾截断）。
- **导出验收**：`export --mode initial --validate` 通过，41 文件，errors=[] warnings=[]。

---

## 实际部署验收补记（2026-12-16 · DSH）

- 迁移 014/015 已在真实 PostgreSQL 执行（19 张 ar_* 表）；容器重启健康 200；单测 64 passed（含新增成人场景 8 项）。
- 成人场景专项已恢复并部署：独立任务 adult_scene、API /books/{id}/adaptive/adult-scenes、CLI dult-scenes、5 类资产、真实模型 8 章 8 场景全部 source_verified；导出包含成人场景资料与 yxh-pack。
- 真实导出 initial/incremental/correction 对 Book #11 均 validation passed；Book #12 初始导出含 8 场景/3 分类/5 模式/10 维写作档案。
- 旧成果复用 Book #10/run-36 首次导入 20 资产、重复导入 20 deduplicated（真实 ar_legacy_imports 3 条记录）。
- 仍未验证：WriterX Hermes 下游真实导入、真实模型定向复核/回滚、ego 页面实操验收；详见 FINAL_HANDOFF_REPORT_20261216.md。
