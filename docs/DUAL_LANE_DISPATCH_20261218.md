# 拆书工坊 · 双模型分派（API 车道 / 本地免审查 Qwen3 车道）实施记录

日期：2026-12-18 · 环境：8010 `novel-rag-v2`（容器 `novel-rag-v2-app-1`）+ 主模型运行时 API（`runtime/provider.json: llm_provider=api` → `deepseek/deepseek-v4.1-flash`）+ Ollama（G: `qwen3-4b-abl:latest`）

## 一、做了什么

### 1. 任务列表（双车道，从上往下 + 从底往上）

- 任务类型目录与稳定优先级在 `app/services/adaptive/runner.py`：
  - `TASK_PRIORITY`：`PREPROCESS 200 → TARGETED_REVIEW 110 → GLOBAL_OUTLINE 100 → STAGE_SUMMARY 95 → PLOT_SKIM 90 → OUTLINE_RANGE 80 → CRAFT_SCENE 70 → ADULT_SCENE 60 → CHARACTER_UPDATE 40 → STYLE_SAMPLE 30 → CONTENT_INDEX 20`
  - `SMALL_LANE_STEPS = {STYLE_SAMPLE, CHARACTER_UPDATE, CONTENT_INDEX}`（整步可交本地小模型的）
  - 其余步骤走 API 车道。
  - `STEP_DEPENDS` 定义步骤依赖（如 STAGE_SUMMARY 等 PLOT_SKIM、CHARACTER_UPDATE 等 PLOT_SKIM、GLOBAL_OUTLINE 等 STAGE_SUMMARY）。
- **调度**：每本书同时开两个 worker（`adaptive-worker-book-{id}-api` / `-small`）。
  - API 车道：按优先级从高到低（从上往下）取任务；
  - small 车道：按优先级从低到高（从底往上）取任务；
  - 两边共用同一任务队列与父任务进度，按 `STEP_DEPENDS` 判依赖；同一步骤不会重复执行；两个 worker 完成各自子任务后汇总到同一个 PIPELINE 父任务。
  - 中断恢复：`recover_running_tasks()` 把 running 回退 pending；`main.py` 启动时把所有 pending 非 PIPELINE 任务重新入队；`start_watchdog()` 每 30s 巡检死掉的 worker 并重起。
- **提示词级路由（关键，不是只在步骤级）**：`app/services/adaptive/llm.py` 的 `AdaptiveLLM.route_for(task_id)` 按提示词任务 ID 路由；`ADULT_SCENE` 一个步骤里混着 DETECT 与 ANALYZE。
  - 默认小模型任务：`ADULT_SCENE_DETECT`、`CONTENT_METADATA_CLASSIFICATION`、`CHARACTER_INCREMENTAL_UPDATE`、`STYLE_SAMPLE_ANALYSIS`；
  - 其余任务（ANALYZE / MERGE / 大纲 / 文戏 / 性爱戏 / 复核等）用主模型；
  - 可用 `LLM_TASK_ROUTES`（JSON 或 `A=small,B=primary` 逗号表）覆盖；
  - 小模型调用失败/JSON 非法/校验失败时自动回退主模型重试（路由列表 `[small, primary]`）；缓存键带 `small:<model>` 前缀，不与主模型缓存混用。
  - 并发：`app/clients/llm_client.py` 从一把全局锁改为按 `(base_url, model)` 分锁，同一模型串行、不同模型可并行。
  - 实际模型名写入 `ar_llm_calls.model_id`（调用记录区分两个模型），并写 run_logs。
- **任务列表 API**：`GET /api/v1/books/{book_id}/adaptive/task-list?limit=80`
  - 返回 `dual_lane_enabled`、`api_model`、`small_model`、`catalog`（按优先级排序的步骤目录，带 lane/priority/depends_on/model）、`tasks`（真实任务：lane、model、priority、status、depends_on、progress、error）及 pending/running/paused 计数。
- **页面**：`dashboard/index.html` 一键分析页新增「任务列表 · 双模型分派」卡片，左右两栏：API 车道（从上往下）、本地小模型车道（从底往上），每条带优先级、状态标签、模型名、依赖；有「刷新任务列表」按钮，分析状态轮询时同步刷新。
- **页面步骤条**：`/analyze-all/status` 的 steps 每步已带 `lane` + `priority`。

### 2. 下载并安装本地免审查模型

- 模型：**Huihui-Qwen3-4B-Instruct-2507-abliterated**（Qwen3-4B-Instruct-2507 的 abliterated 免审查版，非 thinking），GGUF Q4_K_M。
- 来源：HuggingFace `mradermacher/Huihui-Qwen3-4B-Instruct-2507-abliterated-GGUF`；文件保存于 `D:\DSH_Cache\downloads\qwen3-4b-abl\Huihui-Qwen3-4B-Instruct-2507-abliterated.Q4_K_M.gguf`（2,497,281,312 B，sha256 `b1324e2f1bd2e0610d591f54f93e38d90b187f69d1f215f4cace349eade678d7`）。
- 已导入 Ollama，模型名 **`qwen3-4b-abl:latest`**（2.33 GiB 权重，qwen3 family，4.0B，Q4_K_M，runner llamacpp；Ollama `/api/show` 已核实）。
- Modelfile 参数：`num_ctx 8192`、stop `<|im_end|>` / `<|endoftext|>`、Qwen ChatML 模板（Modelfile 在 `D:\DSH_Cache\downloads\qwen3-4b-abl\Modelfile`）。
  - 选 4B 是因为 3070 只有 8GB 显存：4B Q4 2.3GB + 8k 上下文稳；8B Q4 5GB + 上下文在 8GB 上紧张（401/507）。
- 实测：使用 OpenAI 兼容接口 `/v1/chat/completions`（`reasoning_effort=none`、`response_format=json_object`、max_tokens 300）对含性爱描写的片段做场景判定，返回 `{"has_adult_scene": true, "confidence": "high", "reason": "..."}`，首轮加载含 13.3s，47 completion tokens；未触发拒绝。Ollama 模型列表中已确认。

### 3. 配置（`.env`，无密钥）

```
ADAPTIVE_DUAL_LANE_ENABLED=true
LLM_SMALL_BASE_URL=http://host.docker.internal:11434/v1
LLM_SMALL_MODEL=qwen3-4b-abl:latest
LLM_SMALL_CTX=8192
LLM_SMALL_TIMEOUT_SECONDS=600
LLM_TASK_ROUTES=
```

- `LLM_PROVIDER`（`.env` 是 local）被 `runtime/provider.json` 的 `llm_provider=api` 覆盖为 API 主模型：`deepseek/deepseek-v4.1-flash`（Anthropic Messages）。
- `LLM_STAGE_SMALL_ENABLED=false`、`LLM_SWAP_ENABLED=false` 保持原样（旧的前后段切换逻辑未启用，避免与大上下文 API 路线冲突）。
- 回滚：`ADAPTIVE_DUAL_LANE_ENABLED=false`（或删除该行）+ 重启 app；或 `LLM_TASK_ROUTES` 把某任务改回 `primary`。

## 二、实测验收（2026-12-18 08:34–08:39 UTC）

- 重启（08:34:56 UTC）后 `GET /api/v1/books/6/adaptive/task-list`：
  - `dual_lane_enabled: true` · `api_model: deepseek/deepseek-v4.1-flash` · `small_model: qwen3-4b-abl:latest`
  - 目录车道映射：`STYLE_SAMPLE→small`、`CHARACTER_UPDATE→small`、`CONTENT_INDEX→small`；`ADULT_SCENE / CRAFT_SCENE / PLOT_SKIM / STAGE_SUMMARY / GLOBAL_OUTLINE / OUTLINE_RANGE / PREPROCESS / TARGETED_REVIEW→api`。
- 同一时刻真实运行（Book 9/14/17）：
  - API 车道：`PLOT_SKIM` running；本地小模型车道：`STYLE_SAMPLE` running；两车道并行。
  - `ADULT_SCENE` 步骤（Book 3）内部：`ADULT_SCENE_DETECT` 走 `qwen3-4b-abl:latest`，`ADULT_SCENE_ANALYZE`（后续）走主模型。
- `ar_llm_calls`（08:34:40 UTC 之后）：
  - `qwen3-4b-abl:latest / STYLE_SAMPLE_ANALYSIS`：13 次 ok，平均 45 秒
  - `qwen3-4b-abl:latest / ADULT_SCENE_DETECT`：2 次 ok，平均 36 秒
  - `deepseek/deepseek-v4.1-flash / PLOT_SKIM_EXTRACTION`：2 次 ok，平均 138 秒
  - 小模型回退主模型的日志 `fallback_to_primary`：0 条（窗口内）。
- 单元测试：新增 `tests/test_dual_lane.py`（路由表/覆盖、small→primary 回退、优先级目录、双车道并发流水线）；容器内 `python -m unittest` 运行 12 个顶层测试模块：**79 tests OK (skipped=1)**。
- 页面：`/dashboard` HTTP 200，含 `task-lane-board` / `task-list`；提取 JS `node --check` rc=0。
- 重启恢复：原先在跑的 3/9/14/17 相关任务在 `recover_running_tasks()` 后重新入队（STYLE_SAMPLE 使用 resume_cursor 续跑，缓存命中旧主模型样本）；无任务丢失（任务仍 pending/running）。

## 三、文件与备份

- 新增：`tests/test_dual_lane.py`、`docs/DUAL_LANE_DISPATCH_20261218.md`
- 修改（本轮）：`app/services/adaptive/llm.py`、`runner.py`、`app/clients/llm_client.py`、`app/config.py`、`app/api/routes/adaptive.py`、`app/api/routes/oneclick.py`、`app/main.py`、`dashboard/index.html`
- 备份：`backups/dual-lane-20261218/`（后端与 .env）、`backups/dual-lane-ui-20261218/dashboard/index.html`
- 本地模型：`qwen3-4b-abl:latest`（Ollama，E: 模型库）；GGUF 源文件在 `D:\DSH_Cache\downloads\qwen3-4b-abl\`；已清理失败/残留的 `*-partial` 下载文件（7.01GB）及 16 个分片临时目录。
- 注意：容器里没有 `pytest`，测试用 `/app/.venv/bin/python -m unittest ...` 运行。

## 四、边界与说明

- 两个车道在同一本书上并行，但同一模型端点仍然串行（Ollama 单模型、Magnitude 单进程保护）；不同端点（API / Ollama）互不阻塞。
- 当前主模型通过 `runtime/provider.json` 切到 API；`ar_llm_calls` 中已同时有 deepseek 与 qwen3-4b-abl 的记录，说明两条路都真正在用，不再是只看 provider 标签。
- 旧的两段式「前段小模型 / 后段大模型」开关（`LLM_STAGE_SMALL_ENABLED`、`LLM_SWAP_ENABLED`）保持 false；本套为按任务/提示词路由，不涉及显存换入换出。
- 大书（Book 9 2525 章、Book 14 1026 章等）的 PLOT_SKIM 属 API 车道长任务，会持续较久；本地小模型在其间并行完成文风抽样等轻任务。当前尚未在浏览器里做逐按钮人工验收（页面已 HTTP/JS 校验通过）。


## 五、2026-12-18 19:05 追加修复：小车道空转 + PLOT_SKIM 截断

- **现象**：点击「启动/预热本地小模型」后显存已占，但小车道一直排队（唯一 small 任务 CHARACTER_UPDATE 依赖 PLOT_SKIM）。
- **修复 1（小车道有活干）**：新增 `ADULT_SCENE_PREFETCH` 本地预扫任务（small 车道、依赖 PREPROCESS、优先级 45，低于人物资料 40 会让位）。
  - 只调用 `ADULT_SCENE_DETECT`（qwen3-4b-abl）并按调用缓存键写入 `ar_llm_cache`，不生成分析资产。
  - 后续 `ADULT_SCENE` 的 DETECT 调用直接命中缓存，再走 `ADULT_SCENE_ANALYZE`（API）。
  - `provider/small/warm` 现在会调用 `runner.wake_small_lane()`，把 DB 里 pending 的 small 任务补回内存队列并确保每本书 small worker 存活；响应带 `small_lane` 统计。
  - 新建双线流水线（含 ADULT_SCENE）会自动附加一个独立的 `ADULT_SCENE_PREFETCH` 任务；新增接口 `POST /books/{id}/adaptive/adult-scene-prefetch` 供已存在的流水线手动补排。
- **修复 2（API 车道故障根因）**：`PLOT_SKIM_EXTRACTION` 输出预算从 [1000,2000] 提到 [2000,5000]。此前 12 章批次的输出约 1920 tokens 已顶到 2000 上限，返回被截断 → `extract_json_object` 报 `LLM response does not contain a valid JSON object`，失败后 plot 仍把 batch_index 推进导致空事件卡。
  - 已把 Book 9/14/17 的 PLOT_SKIM 游标回退到 batch 0 重跑，重新生成第一批事件卡。
- **实测**：重启后任务列表 Book 9/14/17 的 small 车道均有 `ADULT_SCENE_PREFETCH running`；日志出现 `ADULT_SCENE_PREFETCH 预扫 X/35 章` 与 `ADULT_SCENE_DETECT 模型调用 ok`（qwen3-4b-abl，平均约 8–22 秒/次）；Book 9 预扫 34/35、Book14 35/35、Book17 进行中。代码通过 py_compile + `tests.test_dual_lane`。
