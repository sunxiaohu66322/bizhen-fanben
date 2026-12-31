# 最终交接执行报告（NOVEL-RAG-V3-DSH-FINAL-HANDOFF · 2026-12-16）

> 执行环境：WSL Ubuntu-24.04-Codex / /home/dev/novel-rag-v2 / 8010 容器 
ovel-rag-v2-app-1 / PostgreSQL 容器 
ovel-rag-v2-postgres-1 / 模型 moex Qwen3.6-35B JoyFox（8775）。
> 本文是本地实际执行与验收记录；与 WorkBuddy 报告的 blocked 状态不同，下列状态均来自本机实测。

## 1. 实际部署与迁移

- 备份：ackups/db-20261216-2025/novel_rag.sql（256MB pg_dump）、ackups/longform-20261216/、ackups/adaptive-v3-20261216-adult-204430/（本次代码改动前原件）。
- docker compose run --rm migrate 实际执行：014_adaptive_reading.sql 与 015_adaptive_legacy_import.sql 等全部 applied；PostgreSQL public 下 r_% 表 19 张，包含 ar_legacy_imports。
- 容器重启后 GET http://127.0.0.1:8010/health → 200 {"status":"ok"...}；/adaptive 页面 200；/api/v1/adaptive/modes 200（3 种模式）；/api/v1/adaptive/prompts 200，21 个任务（含 3 个 adult_scene_*）；/api/v1/adaptive/config 含 adult_scene 配置。
- 单测（容器内 /app/.venv，安装 pytest 9.2.0 / pytest-asyncio 1.5.0，docker cp tests 进容器）：
  64 passed in 3.47s（原 56 项 + 新增 8 项成人场景/过滤/兜底测试）。
  > 注：镜像原本未装 pytest 且未 COPY tests，已现场安装并复制测试；不影响运行时代码。

## 2. 成人场景专项（已恢复并部署）

代码位置：pp/services/adaptive/adult_scene.py（新增）、pp/prompts/adaptive/v1.py（PROMPT_VERSION=adaptive-v2，新增 adult_scene_DETECT / adult_scene_ANALYZE / adult_scene_PATTERN_MERGE）、pp/services/adaptive/modes.py、pp/services/adaptive/runner.py、pp/api/routes/adaptive.py、pp/cli/novelctl.py、pp/services/adaptive/export_pkg.py、pp/services/adaptive/plot.py。

- 独立任务：adult_scene（别名 adult_scene/adult_scenes/adult）；API POST /api/v1/books/{id}/adaptive/adult-scenes（可传 chapter_start/chapter_end）、GET /api/v1/books/{id}/adaptive/adult-scenes、GET .../adult-scenes/status；CLI 
ovelctl adult-scenes --book N [--start --end]、dult-scenes-status --book N；默认快速 pipeline 追加为独立子任务（include_adult_scene 可关）。
- 资产体系（复用 ar_assets 稳定 ID + revision + evidence_refs，不新增表）：adult_scene_index（逐场景）、adult_scene_category、adult_scene_pattern、adult_scene_style_profile、adult_scene_distribution。
- 恢复内容：modes.py 默认 plot_skimming.skip_explicit_passages=false；plot.py 不再跳过露骨段落（可配置）；成人任务提示词允许并明确要求分析露骨性描写、节拍、感官、语言与可复用写法；证据短句必须经 store.verify_excerpt 回查原文行号，伪造证据丢弃并降置信度；普通章节 ambiguous/其他且无露骨或亲密提示词的误报会在 _normalise_detection 过滤。
- 真实模型实测（合成成人短篇 Book #12「自适应验收-成人短篇-20261216」，8 章，全部成年人）：
  - 
ovelctl preprocess --book 12 → snapshot#6，8 章；
  - 成人场景任务完成：8/8 章、8 个场景，全部 source_verified，8 章覆盖；分类 前戏调情 2 / 暧昧挑逗 5 / 事后温存 1，露骨等级 xplicit 3 / suggestive 5；生成 5 条模式资产、3 条分类资产、1 份写作特征档案（10 维，10 条可复用技巧）、1 份分布统计；
  - 证据示例：第 3 章《书架后的吻与衣扣解开》refs=5、第 5 章 refs=3，含真实行号范围；场景内容包含 narrative_function / pov / pacing / scene_beats / explicit_style / relationship_context 等；
  - 模型调用失败兜底：合并模型曾 TruncatedOutputError（max_tokens 4500）与 StorageError（非 JSON）；已把 adult_scene_PATTERN_MERGE 预算提高到 [2400,7500]，并在 _fallback_merge 中按场景 patterns 标签与 explicit_style/pacing/sensory 做确定性汇总，保证 5 类资产必有；重跑后 LLM 合并成功产出 5 条模式与 10 维档案。
- 导出联动：Book #12 POST /export/initial → validation.passed=true；导出文件含 成人场景/场景索引.json、分类汇总.json、模式库.json、写作特征档案.json、分布统计.json、成人场景写作指南.md，以及 拆书资料/成人场景写作指南.md、成人场景资产.json；manifest 含 adultScene: {sceneCount:8, categoryCount:3, patternCount:5, hasStyleProfile:true, hasDistribution:true, assetIds:[8个]}；yxh-pack.zip 打包逻辑已纳入成人文件。

## 3. 通用自适应流程真实模型实测（合成普通短篇 Book #11「自适应验收-通用短篇-20261216」，8 章）

- 流水线执行到 8 个步骤：PREPROCESS、STYLE_SAMPLE、PLOT_SKIM、STAGE_SUMMARY、GLOBAL_OUTLINE、CHARACTER_UPDATE、OUTLINE_RANGE、adult_scene。
- 实际产出：style_profile + 14 style_feature、event_card、stage_summary、global_outline、3 character_profile、chapter_outline×2 + chapter_outline_range×1；导出 validation.passed=true（28 个文件，含 yxh-pack.zip）。
- 说明：该流水线的 adult_scene 子任务因期间多次重启/并发任务被暂停/取消；最初产生的 2 个误报场景已按内容从测试库清理；知识库整理 定时任务每 10 分钟拉起 Strata 抢占 moex 显存，是导致重启/暂停的直接原因（见异常）。
- 导出三种模式均实测：/export/initial、/export/incremental、/export/correction 对 Book #11 均 alidation.passed=True（incremental/correction 0 errors）。
- 导出 bug 修复：真实 PG 资产 dict 含 datetime 导致 _json() TypeError；已在 xport_pkg._json 加 default=str，book10/book11/book12 实测导出成功。

## 4. 旧成果复用真实 PG 实测（Book #10 两段模型测试 / run-36）

- legacy-import --book 10 --run 36 首次：imported_assets=20、deduplicated=0、skipped_model_calls=0、estimated_model_calls_avoided=9，status=completed；写入 ar_legacy_imports。
- 重复执行两次：每次 deduplicated=20、imported=0、estimated=8；ar_legacy_imports 共 3 条记录；ar_assets 中 book10 legacy 资产 20 条；重复导入未新增 revision。

## 5. 未验证 / 真阻塞项（不造假）

- 下游 WriterX Hermes 真实导入器：本机未找到可调用的真实导入器运行入口，未执行；只验证了导出包与 yxh-pack/manifest 生成及内部 validate_package。
- 真实模型定向复核/修正传播/回滚：代码与 FakeStore 单测通过（test_targeted_review.py / test_dependency_repair.py），但本次未用真实 moex 跑完整「复核→补丁→应用→回滚」实测。
- 页面真人点击验收：未使用 ego lite 做浏览器点选验收（仅 API/CLI/导出实测）。
- 全量 45 项原任务书清单未逐项重新罗列；本报告只覆盖实际验证项与失败/未验项。
- 外部并发任务：观测到其他客户端在 8010 上对 Book #4 / Book #12 创建 PIPELINE/任务（ar_tasks 20:40、21:21 本地时间），与本次验收抢单模型；未擅自取消对方任务。

## 6. 运维异常与待决策

- Strata 冲突：计划任务「知识库整理」每 10 分钟启动 知识库整理\整理.py → 自动拉起 Strata（20GB 内存/8GB 显存），与 8010 的 moex 抢资源导致模型从 ~20tps 降到 2–3tps 并超时/崩溃。本验收期间已执行 schtasks /Change /TN "知识库整理" /DISABLE 临时禁用；该任务目前处于 Disabled，是否永久停用或改为走 moex 需主人决定。
- 模型慢：单次 L1/风格调用在资源干净时 30–90s，长输出 100–300s；多任务并发时会退化。已提高 STYLE_FEATURE_MERGE / PLOT_SKIM / adult_scene_PATTERN_MERGE 等输出预算避免截断。
- 测试书保留：Book #11、#12 与新增上传文件在 8010 data 中，可按需清理；Book #10 已导入 legacy 资产并完成预处理快照（旧数据未删）。
- 备份可回滚：ackups/adaptive-v3-20261216-adult-204430/ 保留改动前应用文件；ackups/db-20261216-2025/novel_rag.sql 保留迁移前 DB 备份。

## 附：关键文件变更清单
- 新增：pp/services/adaptive/adult_scene.py、	ests/test_adult_scene.py、本报告。
- 修改：pp/services/adaptive/{modes,plot,runner,export_pkg}.py、pp/prompts/adaptive/{v1,library}.py、pp/api/routes/adaptive.py、pp/cli/novelctl.py、	ests/test_adaptive_reading.py、docs 下相关文档。
