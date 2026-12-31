# 维护命令手册（novelctl 与容器运维）

> 入口：`python -m app.cli.novelctl` 或安装后的 `novelctl`（`pyproject.toml` `[project.scripts]`）。
> 约定：所有子命令支持 `--help`；全局支持 `--json`（输出 JSON，便于脚本处理）；支持 `--dry-run` 的命令不调用模型、不写资产；`--book <id>` 指定书籍。

## 1. 退出码

| 退出码 | 常量 | 含义 |
| --- | --- | --- |
| `0` | `EXIT_OK` | 成功 |
| `1` | `EXIT_ERROR` | 运行失败（任务未完成、模型/校验失败等） |
| `2` | `EXIT_USAGE` | 参数用法错误（缺参数、非法 JSON、范围非法如 `start<1` 或 `end<start`） |
| `3` | `EXIT_NOT_FOUND` | 资源不存在（书籍/复核/补丁等） |
| `4` | `EXIT_CONFLICT` | 状态冲突（未预处理、乐观锁冲突、应用/回滚失败、范围超界等） |

## 2. 子命令一览

### 2.1 观察与配置

```bash
novelctl books [--json]
novelctl status --book <id> [--json]              # 自适应进度（任务/覆盖/资产统计分开）
novelctl tasks --book <id> [--status <s>] [--limit 50] [--json]
novelctl config get [--book <id>] [--global-scope] [--json]
novelctl config set (--book <id> | --global-scope) --patch '<JSON>' [--json]
novelctl prompts list|get|update|reset|logs [--task-id <ID>] [--system ...] [--user-template ...] [--max-tokens '[min,max]'] [--note ...] [--limit 50] [--json]
```

### 2.2 拆书任务

```bash
novelctl preprocess --book <id> [--source <path>] [--force] [--json]
novelctl style --book <id> [--config '<JSON>'] [--json]
novelctl plot --book <id> [--config '<JSON>'] [--json]
novelctl stage-summary --book <id> [--config '<JSON>'] [--json]
novelctl global-outline --book <id> [--config '<JSON>'] [--json]
novelctl characters --book <id> [--start N] [--end N] [--names '甲,乙'] [--config '<JSON>'] [--json]
novelctl content-index --book <id> [--start N] [--end N] [--config '<JSON>'] [--json]
novelctl outline --book <id> --start N --end N [--config '<JSON>'] [--dry-run] [--json]
novelctl pipeline --book <id> [--steps preprocess,style,...] [--ranges 1-50,51-100] [--with-content-index] [--config '<JSON>'] [--dry-run] [--json]
```

- `outline`：范围式简明细纲，只跑请求范围，不自动续跑；`--dry-run` 只校验范围与统计。
- `pipeline`：默认步骤 `PREPROCESS,STYLE_SAMPLE,PLOT_SKIM,STAGE_SUMMARY,GLOBAL_OUTLINE,CHARACTER_UPDATE,OUTLINE_RANGE`（默认细纲范围 `[1,50]`）；`--dry-run` 只打印计划不执行。

### 2.3 任务控制

```bash
novelctl task-pause --task <task_id> [--json]
novelctl task-resume --task <task_id> [--json]
novelctl task-cancel --task <task_id> [--json]
```

- 任务控制按 `task_id` 操作（无需 `--book`）；书级暂停/恢复/停止通过 HTTP API：`POST /api/v1/books/{book_id}/adaptive/pause|resume|stop`。

### 2.4 定向复核与修正

```bash
novelctl locate --book <id> --locator '<JSON>' [--instruction '...'] [--json]
novelctl source-lines --book <id> --start N [--end N] [--max-lines 200] [--json]
novelctl review --book <id> [--instruction '...'] [--locator '<JSON>'] [--asset <id> ...] \
    [--claim '...'] [--feedback-type factual_error|user_preference|...] \
    [--review-scope local] [--apply-mode preview|auto_apply] [--no-expand] [--no-propagate] \
    [--priority normal] [--config '<JSON>'] [--dry-run] [--json]
novelctl review-list --book <id> [--status <s>] [--limit 50] [--json]
novelctl review-get --review <review_id> [--json]
novelctl review-diff --review <review_id> [--json]
novelctl review-apply --review <review_id> [--patch <patch_id> ...] [--actor cli] [--dry-run] [--json]
novelctl review-rollback --review <review_id> [--patch <patch_id> ...] [--actor cli] [--dry-run] [--json]
novelctl consistency --book <id> [--no-llm] [--apply] [--config '<JSON>'] [--dry-run] [--json]
novelctl repair-history --book <id> [--review <review_id>] [--limit 100] [--json]
```

- `review` 需要 `--instruction` 或 `--locator` 至少一项，否则退出码 `2`；`--locator` 非合法 JSON 退出码 `2`。
- `--dry-run` 只做确定性定位，不调用模型。
- `review-apply` 冲突（乐观锁）退出码 `4`；`review-rollback` 冲突退出码 `4`。

### 2.5 导出与旧成果复用

```bash
novelctl export --book <id> --mode initial|incremental|correction [--since <ISO时间>] [--validate] [--dry-run] [--json]
novelctl export-list --book <id> [--limit 20] [--json]
novelctl legacy-report --book <id> [--limit 10] [--json]
novelctl legacy-import --book <id> [--run <run_id>] [--asset-types style_analysis,style_assets,method_assets,outline,characters,chapter_outlines] [--dry-run] [--json]
```

- `legacy-report`：列出可发现的旧 longform run 与最近一次复用报告/指标。
- `legacy-import`：把旧 run 中经过校验的通用资产导入自适应资产库（不调用模型、不改旧文件）；`--dry-run` 只校验并输出指标；默认选最新有效 run；重复导入全部 `deduplicated`，不产生新版本。

## 3. 容器内执行（本机部署）

```bash
# 0) 迁移前备份（强烈建议）
mkdir -p backups/db-$(date +%Y%m%d) backups/longform-$(date +%Y%m%d)
docker compose exec -T postgres pg_dump -U rag -d novel_rag > backups/db-$(date +%Y%m%d)/novel_rag.sql
cp -r data/converted/longform backups/longform-$(date +%Y%m%d)/
# 1) 执行迁移（compose migrate 已包含 014 与 015）
docker compose run --rm migrate
# 2) 重启应用（容器 app 无 --reload；app 代码为 bind mount，无需重建镜像；依赖未变）
docker compose restart app
# 3) 查看书籍与预处理
docker compose exec app python -m app.cli.novelctl books
docker compose exec app python -m app.cli.novelctl preprocess --book <id>
docker compose exec app python -m app.cli.novelctl status --book <id>
# 4) 跑快速流水线（默认细纲 [1,50]）
docker compose exec app python -m app.cli.novelctl pipeline --book <id> --ranges 1-50
# 5) 定向复核示例
docker compose exec app python -m app.cli.novelctl review --book <id> \
  --instruction '第三章对主角境界的描述有误' --feedback-type factual_error --dry-run
# 6) 旧成果复用（先 dry-run 看指标，再正式导入）
docker compose exec app python -m app.cli.novelctl legacy-import --book <id> --dry-run --json
docker compose exec app python -m app.cli.novelctl legacy-import --book <id> --json
# 7) 导出并预检
docker compose exec app python -m app.cli.novelctl export --book <id> --mode initial --validate
```

## 4. HTTP 冒烟

```bash
curl -s http://127.0.0.1:8010/adaptive | head
curl -s http://127.0.0.1:8010/api/v1/books/<id>/adaptive/status
curl -s http://127.0.0.1:8010/api/v1/adaptive/modes
curl -s http://127.0.0.1:8010/api/v1/adaptive/prompts | head -c 400
```

## 5. 本地单元测试（无外部服务）

```bash
# 容器内（完整依赖）
docker compose exec app python -m pytest tests/test_adaptive_reading.py tests/test_source_locator.py \
  tests/test_targeted_review.py tests/test_dependency_repair.py tests/test_incremental_export.py \
  tests/test_runner_pipeline.py tests/test_legacy_reuse.py tests/test_general_acceptance.py -q
# 或在仓库根目录（本地 Python 无第三方依赖时使用测试桩）
PYTHONPATH=. python -m unittest tests.test_adaptive_reading tests.test_source_locator \
  tests.test_targeted_review tests.test_dependency_repair tests.test_incremental_export \
  tests.test_runner_pipeline tests.test_legacy_reuse tests.test_general_acceptance
```

## 6. 能力发现

维护能力清单见 `docs/maintenance-capabilities.json`（机器可读），包含每个能力的命令、API、是否支持 dry-run/json/暂停恢复。
