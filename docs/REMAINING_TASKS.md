# 剩余任务清单（REMAINING_TASKS）

> 更新时间：2026-12-16（第三轮更新：测试 56 项；补充真实 PG legacy 幂等与 STYLE_SAMPLE 复用验证）
> 用法：具备 Docker/DB/模型服务权限后，按顺序执行并在 `RUNTIME_VERIFICATION.md` 与 `ACCEPTANCE_MATRIX.md` 回填结果。
> 所有命令执行目录：WSL 内 `/home/dev/novel-rag-v2`（Windows UNC：`//wsl.localhost/Ubuntu-24.04-Codex/home/dev/novel-rag-v2`）。

## P0：部署与基础验证

- [ ] **1. 备份**（迁移前必须）：
  ```bash
  mkdir -p backups/db-20261216 backups/longform-20261216
  docker compose exec -T postgres pg_dump -U rag -d novel_rag > backups/db-20261216/novel_rag.sql
  cp -r data/converted/longform backups/longform-20261216/
  cp compose.yaml backups/adaptive-v3-20261216/compose.yaml.pre-migrate
  ```
  判定：`novel_rag.sql` 非空且包含 `CREATE TABLE`；备份目录大小合理。
- [ ] **2. 检查运行中任务**：
  ```bash
  docker compose exec app python -m app.cli.novelctl tasks --book <id> --status running
  ```
  若有运行中任务，先用 `task-pause --task <task_id>` 或 `POST /api/v1/books/<id>/adaptive/pause` 安全暂停，不得强杀写库任务。
- [ ] **3. 执行迁移 014 + 015**：
  ```bash
  docker compose run --rm migrate
  docker compose exec postgres psql -U rag -d novel_rag -c "\dt ar_*"
  ```
  判定：输出包含 18+1 张 `ar_*` 表（含 `ar_legacy_imports`），退出码 0。
- [ ] **4. 重载应用并检查健康**：
  ```bash
  docker compose restart app
  docker compose ps
  docker compose logs --tail=200 app | grep -iE "error|adaptive_recover_skipped" || true
  curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8010/health
  curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8010/adaptive
  curl -s http://127.0.0.1:8010/api/v1/adaptive/modes | head -c 300
  ```
  判定：health=200、adaptive=200、modes 返回 3 种模式且默认 `adaptive_fast`。
- [ ] **5. 真实依赖测试**：
  ```bash
  docker compose exec app python -m pytest tests/test_adaptive_reading.py tests/test_source_locator.py \
    tests/test_targeted_review.py tests/test_dependency_repair.py tests/test_incremental_export.py \
    tests/test_runner_pipeline.py tests/test_legacy_reuse.py tests/test_general_acceptance.py -q
  ```
  判定：56 个用例全部通过（或记录真实失败并修复）。
- [ ] **6. 真实 CLI 验证**：
  ```bash
  docker compose exec app python -m app.cli.novelctl --help
  docker compose exec app python -m app.cli.novelctl books
  docker compose exec app python -m app.cli.novelctl status --book <id>
  ```
  判定：退出码 0；`--help` 含 `legacy-import` / `legacy-report` / `review` / `outline` / `export` / `task-pause` / `task-resume`。

## P1：真实业务验证（普通文学测试书，不使用正式小说正文）

- [ ] **7. 准备普通文学测试书**（合成短篇，建议 12–30 章，无露骨内容；可由 `tests/adaptive_test_support.SAMPLE_TEXT` 扩展）并入库，得到 `book_id`。
- [ ] **8. 真实快速流水线**：
  ```bash
  docker compose exec app python -m app.cli.novelctl preprocess --book <id>
  docker compose exec app python -m app.cli.novelctl pipeline --book <id> --ranges 1-50
  docker compose exec app python -m app.cli.novelctl status --book <id> --json
  ```
  验证断言（对应 `ACCEPTANCE_MATRIX.md`）：
  - [ ] 文风资料在未全文精读下生成，`scope.kind` 非 `full-book`，抽样章前段密度 > 后段；
  - [ ] 不强制寻找结局；连载中/未完结文本可生成当前快照粗纲；
  - [ ] 默认只生成前 50 章细纲；再运行 `outline --start 51 --end 100` 只补 51–100 且不重复生成 1–50（对比资产 revision/数量）；
  - [ ] 所有证据位置可用 `novelctl source-lines` 回查原文；
  - [ ] 任一子任务失败/暂停不阻塞其他已完成资产导出（`export --mode initial --validate`）。
- [ ] **9. 真实定向复核（5 类定位器 + 回滚）**：对测试书注入已知错误（人物身份/关系/时间线/因果/章节位置），依次执行：
  ```bash
  novelctl locate --book <id> --locator '{"type":"line_range","start_line":X,"end_line":Y}'
  novelctl review --book <id> --instruction "..." --feedback-type factual_error --dry-run
  novelctl review --book <id> --instruction "..." --feedback-type factual_error
  novelctl review-diff --review <review_id>
  novelctl review-apply --review <review_id>
  novelctl consistency --book <id>
  novelctl review-rollback --review <review_id>
  novelctl repair-history --book <id>
  ```
  验证：程序计算行号与原文一致；不触发全文重跑；未受影响资产 revision 不变；关联资产被修正或标 `stale/needs_review`；旧版本可查；回滚后恢复；`user_preference` 不修改原著事实。
- [ ] **10. 真实旧成果复用**（对存在旧 longform run 的书）：
  ```bash
  novelctl legacy-report --book <id> --json
  novelctl legacy-import --book <id> --dry-run --json
  novelctl legacy-import --book <id> --json
  novelctl legacy-import --book <id> --json   # 再次执行应全部 deduplicated
  ```
  验证：证据逐条回查当前快照；导入资产进入 `assets` 与导出包；重复导入不增版本（真实 PG 下核对 `ar_assets` 行数/revision 与 `ar_legacy_imports` 记录）；`ar_legacy_imports` 记录完整指标（old_analysis_batches / reusable_batches / imported_assets / reused_evidence / skipped_model_calls=0 实测 / estimated_model_calls_avoided 估算 / invalid_or_unusable_results）。
  - [ ] **真实 PG 幂等**：连续执行 `legacy-import` 两次，第二次应 `imported_assets=0`、`deduplicated_assets=19`、全部资产 revision 仍为 1；`ar_legacy_imports` 应有 2 条记录（dry_run 不落库）。
  - [ ] **全文覆盖记录**：对声明 full-book 的旧 run，检查导出 `style-analysis.json` 的 `adaptiveMeta.legacyFullReadVerified=true` 且 `legacyFullRead.progress/outlineCoverage` 有真实数值；若旧 progress 未完成/outline 有缺失，导出 `scope.kind` 应降级为 `chapters`/`excerpt` 且 `validate_package` 通过。
  - [ ] **实际复用**：导入后执行 `novelctl style --book <id>`，确认该任务 `result.reused=true`、`modelCalls=0`、`actualSkippedModelCalls>0`，`ar_llm_calls` 无该任务新增调用；再用 `--config '{"style_sampling":{"reuse_legacy_if_verified":false}}'` 可强制重新抽样。
  - [ ] **冲突导出**：若书中同时存在自适应与 legacy 专用键资产，导出人物卡/细纲/文风/粗纲/方法资产各只出现一个有效版本（非 legacy 优先），无同名人物/同章细纲重复。
- [ ] **11. 真实导出与下游预检**：
  ```bash
  novelctl export --book <id> --mode initial --validate --json
  novelctl export --book <id> --mode incremental --since <ISO> --validate --json
  novelctl export --book <id> --mode correction --validate --json
  ```
  再用 WriterX Hermes 真实导入器在**独立测试项目**预检：schema、稳定 assetId、analysisId 关联、重复导入检测、修正 revision 处理、partial scope 不伪造 full-book、原项目数据不变。
- [ ] **12. 内容元数据索引（通用元数据）**：仅在普通文学测试书上验证独立任务可执行、暂停/续跑、覆盖率真实（未扫描章节不标已完成）、未完成时不阻塞 style/outline/export。

## P2：性能与验收收尾

- [ ] **13. 性能基准**（普通文学测试书，真实模型）：记录 `model_name / source_chapters / source_chars / actually_read_chapters / actually_read_chars / llm_request_count / input_tokens / output_tokens / time_to_style_profile / time_to_global_outline / time_to_first_50_outlines / time_to_first_export / targeted_repair_latency / cache_reuse_count`；优先复用旧 longform 日志作基线，不为此重跑整本生产小说。
- [ ] **14. 回填 `docs/RUNTIME_VERIFICATION.md` 与 `docs/ACCEPTANCE_MATRIX.md`**，将 blocked 项改为 verified/failed 并附真实输出与任务 ID。
- [ ] **15. 提交 Git**（Conventional Commit，按功能拆分；当前工作区含前序会话未提交改动，提交前先确认归属）。

## 已排除、不要求处理

- 露骨内容阅读/分析/专项拆解/专项词汇/专项提示词/专项模块真实内容测试（见 `EXECUTION_BLOCKERS.md` B-07）。
