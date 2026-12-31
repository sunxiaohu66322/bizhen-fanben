> 2026-12-18 已按本方案落地（双车道 + 免审查 Qwen3-4B），实施与验收见 `DUAL_LANE_DISPATCH_20261218.md`。

# 拆书工坊 · 混合模型提速方案（2026-12-18）

## 一、现状实测（先对齐）

- 8010 的 provider 开关现在指向 **网络 API**：`runtime/provider.json → llm_provider=api`
  （OpenScale `deepseek/deepseek-v4.1-flash`，Anthropic Messages，上下文 1,048,568）。
- 但 `ar_llm_calls` 里 12-18 当天 458 条调用 **全部还是本地 Qwen4-35B**
  （`local:qwen4-35b-a3b-q4_k_m:d5a8fa3058a8`，Magnitude :10101，16k ctx），没有一条 API 调用记录。
  12-18 08:02 起启动的 STYLE_SAMPLE / ADULT_SCENE 任务仍在跑旧配置的快照（例如 book3 ADULT_SCENE、
  book9/14/17 STYLE_SAMPLE 都是 08:02–10:36 创建、15:00 还在跑）。→ 分流要做成“按任务显式路由”，不能
  只依赖全局开关。
- 本地服务：Magnitude `magnitude-service.exe` 在 10101（Qwen4-35B）；Ollama 11434 在跑，但只有
  `qwen3-vl:2b` 和 `nomic-embed-text`，**没有可用的文本 Qwen3 小模型**（`writerx-q3-8b-abl` 已不在）。
- 显卡：RTX 3070 8GB，当前显存 1.3–1.4GB / 8GB，利用率 2–10% —— 显卡基本空着；Qwen4 的 11.8 tok/s
  主要来自 CPU 侧。
- `_GLOBAL_LLM_LOCK`（app/clients/llm_client.py）是**全进程唯一一把锁**：任何模型调用都要排队。
  如果只加小模型路由、不拆这把锁，本地与 API 仍然互相等，拿不到并行收益。

## 二、本地 Qwen4 的效率（3 天实测，ar_llm_calls）

| 指标 | 数值 |
|---|---|
| 3 天总调用 / 总耗时 | 1,374 次 / 148,367 秒（≈41.2 小时） |
| 本地 Qwen4-35B（12-17~18） | 458 次，平均 187.3 秒/次，约 **11.8 tok/s** |
| 旧 moex Qwen3.6-35B（12-16~17） | 916 次，平均 68.3 秒/次，约 20.3 tok/s |
| Qwen4 单任务实测 | STYLE_SAMPLE 216.2s / 10.8 tok/s；ADULT_SCENE_DETECT 94.2s / 11.4；ADULT_SCENE_ANALYZE 250.2s / 13.5；CHARACTER_UPDATE 208.1s / 8.5；WENXI/XINGXI 65s / 19–20.5 |

## 三、时间花在哪（3 天，按 task_type）

| task_type | 次数 | 总秒 | 占比 | 判断 |
|---|---:|---:|---:|---|
| STYLE_SAMPLE_ANALYSIS（文风抽样） | 404 | 69,865 | **47.1%** | 第二阶段交给小模型（先 A/B） |
| ADULT_SCENE_ANALYZE（成人场景解析） | 356 | 34,485 | **23.2%** | 留主模型（质量核心） |
| ADULT_SCENE_DETECT（成人候选筛选） | 264 | 14,220 | 9.6% | **小模型首选**（短输出、可枚举校验） |
| CHARACTER_INCREMENTAL_UPDATE | 49 | 8,735 | 5.9% | 小模型第二档（结构化抽取） |
| CONTENT_METADATA_CLASSIFICATION | 150 | 6,067 | 4.1% | **小模型首选**（纯分类打标） |
| CHAPTER_OUTLINE_BRIEF | 18 | 3,532 | 2.4% | 留主模型 |
| STYLE_FEATURE_MERGE | 11 | 2,046 | 1.4% | 留主模型（汇总冲突判断） |
| PLOT_SKIM_EXTRACTION | 22 | 1,924 | 1.3% | 留主模型（剧情骨架） |
| WENXI_ANALYSIS | 31 | 1,592 | 1.1% | 留主模型（写法专项） |
| GLOBAL_OUTLINE | 8 | 1,561 | 1.1% | 留主模型（总纲） |
| PLOT_GAP_REVIEW | 9 | 1,486 | 1.0% | 留主模型 |
| XINGXI_ANALYSIS | 21 | 1,292 | 0.9% | 留主模型（写法专项） |
| ADULT_SCENE_PATTERN_MERGE | 10 | 794 | 0.5% | 留主模型 |
| STAGE_SUMMARY | 14 | 386 | 0.3% | 可留主模型（量太小） |
| WUXI_ANALYSIS（旧名） | 7 | 382 | 0.3% | 已被 XINGXI 取代 |

**合计**：保守分流（DETECT+METADATA+CHARACTER）拿走 **19.6%** 时间；加上 STYLE_SAMPLE 可到 **66.7%**。
剩下 33.3%（大纲、粗纲/细纲、合并、两类写法细读、成人场景解析）留在主模型。

## 四、建议的分流分工

**交给本地小模型（先做，低风险）**
1. `ADULT_SCENE_DETECT`：单章/短段分类，输出 200–300 tok，可按“枚举+是否含露骨”校验，失败/低置信回退主模型。
2. `CONTENT_METADATA_CLASSIFICATION`：纯标签分类，允许词表约束。
3. `CHARACTER_INCREMENTAL_UPDATE`：结构化抽取（人名/关系/变化），配校验+失败回退。
4. `STYLE_SAMPLE_ANALYSIS`（第二阶段，A/B 通过后）：单样本风格观察，最终由主模型 `STYLE_FEATURE_MERGE` 汇总。
   **这是最大的一块（47%）**，但必须先在 1 本书上对比质量再切。

**留在主模型（API 或本地 Qwen4）**
`ADULT_SCENE_ANALYZE`、`STYLE_FEATURE_MERGE`、`CHAPTER_OUTLINE_BRIEF`、`GLOBAL_OUTLINE`、
`PLOT_SKIM_EXTRACTION`、`PLOT_GAP_REVIEW`、`WENXI_ANALYSIS`、`XINGXI_ANALYSIS`、
`ADULT_SCENE_PATTERN_MERGE`。

## 五、两种落地强度

**方案 A（零安装，先用现成 Qwen4 出一点力）**
- 主模型 = API（或本地 Qwen4），把 `DETECT` / `METADATA` 路由到本地 Qwen4（Magnitude 10101）。
- 无需下载模型；慢（约 10–13 tok/s）但和 API 并行时能省下 API 调用。
- 需要：per-task 路由 + 每端一把锁，否则被 `_GLOBAL_LLM_LOCK` 卡住。

**方案 B（推荐，装 Qwen3 小模型上 GPU）**
- Ollama 目前没有文本生成小模型，需 pull 一个：建议先 `qwen3:4b`（约 2.5GB，8GB 卡稳妥），
  或 `qwen3:8b`（约 5GB，走 8k 上下文，余量紧张需实测）。下载后将其设为 `LLM_SMALL_*`：
  `LLM_SMALL_BASE_URL=http://host.docker.internal:11434/v1`、
  `LLM_SMALL_MODEL=qwen3:4b`（或 `qwen3:8b`）、`LLM_SMALL_CTX=8192/16384`。
- 路由给它的任务与方案 A 相同；GPU 输出显著快于 CPU Qwen4（具体速度以实测为准）。
- 可与方案 A 叠加：本地小模型做日常短任务，API 做大任务；本地 Qwen4 空出来时兜底。

## 六、具体实现落点（等主人点头再做）

1. **配置**：`app/config.py` 增加 `llm_task_routes: str = ""`（env `LLM_TASK_ROUTES`），
   形如 `ADULT_SCENE_DETECT=small,CONTENT_METADATA_CLASSIFICATION=small,CHARACTER_INCREMENTAL_UPDATE=small`；
   值支持 `small`（Ollama 小模型）、`local`（.env 的本地 Qwen4）、`api`；空 = 全走当前 provider。
2. **路由**：`app/services/adaptive/llm.py` 的 `AdaptiveLLM.ask_json(task_id, …)` 里按 task_id 选 client：
   构建/缓存一份对应 settings（`build_llm_client(settings.model_copy(...))`），
   调用处改 `self.client_for(task_id)`；`_record()` 写实际的 `model_id`（现在总写主模型）。
   放在 `ask_json` 而不是 runner 层的原因：`ADULT_SCENE` 一个任务里同时含 DETECT 和 ANALYZE，
   需要按提示词级拆分。
3. **回退**：小模型返回非法 JSON / 校验失败 / 置信度低 → 自动再用主模型重试一次（安全网）。
4. **并行锁**：`app/clients/llm_client.py` 把 `_GLOBAL_LLM_LOCK` 从一把全局锁改成按
   `(base_url, model)` 的锁表——同一服务仍串行（保护 Magnitude 单进程），不同服务可并行。
5. **验收/回滚**：先只开 `DETECT + METADATA` 两任务，跑 1 本短书对比输出与耗时；
   再加 `CHARACTER_UPDATE`；最后对 `STYLE_SAMPLE_ANALYSIS` 做同输入 A/B（主模型 vs 小模型），
   通过后全局打开。`LLM_TASK_ROUTES` 清空即回滚，不改任何数据结构。
6. 缓存提示：现有缓存键不含模型；A/B 测试时给小模型加 `cache_scope`（或不同 prompt_version）
   避免直接读到主模型旧缓存；上线后保持同一缓存键即可。

## 七、顺带要注意的两件事

- `runtime/provider.json` 显示 api，但 12-18 的调用记录全是本地 Qwen4（任务 worker 持有旧快照），
  需要排查/在路由实现时一并统一——否则“API 做总纲、本地做其余”的前提不成立。
- 现在 8010 还有 3 个 STYLE_SAMPLE、1 个 ADULT_SCENE 在跑；改配置/重启要等它们或另选时间，
  不要直接重启打断。
