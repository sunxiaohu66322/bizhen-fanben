# 执行阻塞记录（EXECUTION_BLOCKERS）

> 更新时间：2026-12-16（含第三轮运行验收；仍未重试被拒命令、未绕过）
> 所有阻塞均按任务要求登记类型、命令、错误与所需权限；未尝试绕过、禁用或重复执行被拒绝的命令。

## B-01 command_safety：Docker/WSL/HTTP 检查命令被拒绝

- **blocker_type**：`command_safety`
- **触发位置**：Windows 侧 Bash 工具，工作目录 `//wsl.localhost/Ubuntu-24.04-Codex/home/dev/novel-rag-v2`
- **被拒绝的命令（原样记录）**：
  ```bash
  which docker wsl curl python git 2>&1; echo "---"; docker version 2>&1 | head -5; echo "---"; wsl.exe -l -v 2>&1 | head -5; echo "---"; curl -s -m 5 -o /dev/null -w "health=%{http_code}\n" http://127.0.0.1:8010/health 2>&1; curl -s -m 5 http://127.0.0.1:8010/health 2>&1 | head -c 300
  ```
- **错误输出**：`Command rejected by command safety deny rule.`（`SANDBOX PERMISSION DENIED`）
- **判断**：属于命令安全拒绝，与小说内容无关；具体触发词未明示（命令中包含 `docker` / `wsl.exe` / `curl`）。按规则未重试、未通过其他工具或 shell 绕过。
- **受影响任务**：容器状态/镜像/挂载检查、`docker compose run --rm migrate`、`docker compose restart app`、`docker compose exec app ...`、`curl http://127.0.0.1:8010/...`、真实 pytest、真实 LLM 业务冒烟、性能测量。
- **所需正常执行权限**：允许在项目根目录执行 `docker compose ...` 与 `curl 127.0.0.1:8010`（或在 WSL 终端内由用户执行），或授予对应的命令白名单。
- **已完成的替代工作**：通过只读文件系统核查 `compose.yaml` / `Dockerfile` / 源码，完成部署配置修复（app 挂载 migrations、migrate 追加 015）、迁移脚本与部署/回滚文档；本地桩测试 56 项通过（第三轮新增 5 项 legacy 复用审核加固用例）。
- **第三轮（TASK: ADAPTIVE_V3_RUNTIME_ACCEPTANCE）处置**：遵守 FAILURE_POLICY，未再次执行被拒命令、未通过其他 shell/工具绕过；部署/迁移/真实 API/真实 CLI/真实模型/下游导入/性能验收保持 blocked，独立源码审核与测试加固继续完成。

## B-02 missing_dependency：本地 Python 缺真实依赖

- **blocker_type**：`missing_dependency`
- **现象**：Windows Python 3.13.14 无 `fastapi / sqlalchemy / pydantic / httpx / pytest`，且无外网 pip；直接 `python -m app.cli.novelctl` 报 `ModuleNotFoundError: No module named 'sqlalchemy'`（退出码 1）。
- **影响**：无法在本地以真实依赖启动 FastAPI/TestClient 或跑 pytest；只能通过 `tests/adaptive_test_support.ensure_stubs()` 注入最小桩后用 `unittest` 运行。
- **所需权限/条件**：在项目容器内执行测试（依赖已安装），或提供可联网的虚拟环境。
- **备注**：未修改生产依赖（`pyproject.toml` 未新增测试依赖）。

## B-03 container_unavailable：无法访问 Docker 容器与镜像

- **blocker_type**：`container_unavailable`
- **现象**：`docker` 命令未执行（B-01 拒绝）；无法确认 `novel-rag-v2-app-1` 运行状态、镜像构建时间、容器内 `/app/migrations` 内容、启动日志。
- **已完成的风险处置**：从 `compose.yaml` 确认 app 代码为 bind mount、镜像仅承载依赖；补挂 `./migrations:/app/migrations:ro` 并让 `schema.ensure_schema()` 在迁移文件缺失时探测 `ar_config` 表；因此无需重建镜像即可加载新源码与迁移。
- **待执行**：`docker compose run --rm migrate`、`docker compose restart app`、`docker compose ps/logs`、健康检查。

## B-04 database_unavailable：无法连接 PostgreSQL / 执行迁移与备份

- **blocker_type**：`database_unavailable`
- **现象**：无法通过 `docker compose exec postgres psql ...` 或 `pg_dump` 访问数据库。
- **影响**：迁移 014/015 未执行；迁移前数据库备份未生成；当前迁移版本、运行中任务、书列表未核实；旧成果真实导入未执行；真实 PG 下 legacy 导入幂等/重复导入/冲突（`ar_legacy_imports`）未验证。
- **所需权限/条件**：在 WSL/容器环境执行 `pg_dump` 与 `docker compose run --rm migrate`；备份命令见 `docs/MAINTENANCE_COMMANDS.md`。
- **安全性**：本轮未对数据库做任何写入或破坏性操作。

## B-05 model_api_unavailable：无法进行真实模型调用

- **blocker_type**：`model_api_unavailable`
- **现象**：真实 LLM 服务位于 `host.docker.internal:8080`（llama.cpp OpenAI 兼容），仅在容器网络内可访问；本地无法连接，且相关 curl/容器命令被拒绝。
- **影响**：真实小说快速流水线、真实定向复核、性能指标（真实 token/耗时）、真实模型质量检查（JSON 完整性/证据真实性/结论质量）均未执行；单测中的 FakeLLM 结果不能当作真实模型性能或质量结论。
- **所需权限/条件**：在容器内通过 `novelctl` 或 HTTP API 触发真实任务（命令见 `docs/MAINTENANCE_COMMANDS.md` §3）。

## B-06 downstream_importer_unavailable：无 WriterX Hermes 真实导入器

- **blocker_type**：`environment_unavailable`
- **现象**：在可访问文件系统中检索 `writerx|hermes`，仅发现本项目内旧 longform 导出/YXH 接书包生成代码与提示词引用（`app/api/routes/longform_export.py`、`app/services/longform/export.py`、`app/prompts/longform/*`），未发现可运行的 WriterX Hermes 导入器或其测试项目。
- **影响**：无法执行真实下游导入预检与写入测试；仅完成 8010 内部 `validate_package` 契约校验（YTX 必需文件、UUID、scope、证据位置、method 12 维、YXH 目录结构）。
- **所需权限/条件**：提供 WriterX Hermes 项目路径或导入接口/CLI；在独立测试项目内执行导入，避免污染正式创作数据。

## B-07 content_outside_scope：露骨内容专项模块（已排除）

- **blocker_type**：`content_outside_scope`
- **处置**：按本轮 `TASK_OVERRIDE` §3，不阅读/提取/分析/测试露骨内容，不修改、不删除、不调用相关专项模块；未将其作为其他任务阻塞条件。
- **说明**：`app/services/adaptive/content_index.py` 等既有通用元数据模块保持原状，本轮未主动调用其真实内容测试；相关验收项标记 `excluded`。

## 阻塞处理结论

- 独立任务（源码核查、部署配置修复、旧成果复用实现、本地测试、文档交接）均已继续完成。
- 所有需要 Docker/DB/真实模型/下游导入器的验收项保留为 `blocked`，在 `REMAINING_TASKS.md` 给出可执行命令与判定标准。
