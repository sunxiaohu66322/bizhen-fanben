# 两类剧情专项（文戏 / 性爱戏）+ 全库一键全分析 · 2026-12-17

> 修订 2026-12-16 的「文戏 / 武戏 / 荤戏」三分类：主人澄清这是误读 —— **「武戏」是「性爱戏」（也写成「婚戏 / 荤戏」）的同音误写，内容只有两大类**。
> 本文件是这次调整与新增“全库一键全分析”的记录与验收依据。

## 一、分类修正（只有两类）

| 类别 | 内容 | 写法专项分析（逐章抽样 + 技法档案） |
|:--|:--|:--|
| **文戏** | 除性爱内容以外、推动剧情的全部内容：对话、潜台词、关系张力、情绪推进、冲突升级、信息释放、日常铺垫、场景与章节的连接转场、节奏留白 | `WENXI_ANALYSIS`：新增 `场景与章节连接 / 转场与衔接方式 / 生活化细节与日常过渡` 维度，重点看「作者是怎么连接、怎么推进」 |
| **性爱戏** | 性爱相关的全部内容：大篇幅性爱/露骨场景、前戏，以及只有**一两句话**、用来提升整体色情感的性爱镜头/色情点缀描写 | `XINGXI_ANALYSIS`（取代 `WUXI_ANALYSIS`）：切入、前戏与欲望升级、动作与体位、身体/器官描写策略、感官调度、床笫对话与呻吟、内心独白、镜头感与视角、露骨程度、关系张力、点缀式色情镜头、收束与事后转场、节奏句式 |

- 原三类中的「武戏（动作编排/招式/胜负代价）」属于错误理解，已从提示词、资产、UI、导出中全部清除。
- 提示词库仍 23 条，`PROMPT_VERSION = adaptive-v3`；`WENXI_ANALYSIS`、`XINGXI_ANALYSIS` 为两类写法专项。
- 成人场景资产（`adult_scene_index / category / pattern / style_profile / distribution`）继续保留，作为「性爱戏」的场景索引/分类/模式，与性爱戏写法档案挂在同一页签下。
- 资产类型：`wenxi_chapter / wenxi_profile`、`xingxi_chapter / xingxi_profile`（`_CRAFT_VERSION = craft-v2`）。
- 旧 `wenxi_* / wuxi_*` 资产共 20 条已置 `invalidated`（备份表 `ar_assets_bak_craft_20261217`）；重启后各书 `missing_steps` 会出现 `CRAFT_SCENE`，补齐时用新提示词重跑（文戏的旧结果也一并重跑，因为新增了“连接/转场”维度）。

### API / 导出 / UI 对应

- `GET /api/v1/books/{id}/analyze-all/status` 的 `results`：`overall_style / wenxi / xingxi / adaptive / exports`。
  - `xingxi` 内含：`profile`(性爱戏写法档案) / `chapters` / `status` + 场景部分 `adult_profile / categories / patterns / scenes / distribution / adult_status`。
  - `counts`：`xingxi_chapters` + `adult_scenes / adult_patterns / adult_categories`（不再有 `wuxi_chapters`）。
- 导出包：`拆书资料/文戏性爱戏分析.json`、`拆书资料/文戏性爱戏分析.md`；manifest `craftScene.wenxi / craftScene.xingxi`。
- 页面「② 详细内容」页签：整体风格 / **文戏** / **性爱戏** / 自适应拆书 / 导出包（原来的武戏、荤戏页签已删）。
- 速览卡 4 张：整体风格 / 文戏 / 性爱戏 / 自适应拆书。

## 二、新增：全库一键全分析（全部素材自动补齐）

接口（`/api/v1`）：

| 方法 | 路径 | 作用 |
|:--|:--|:--|
| POST | `/library/analyze-all` | 启动全库一键全分析 |
| GET | `/library/analyze-all/status` | 查看运行状态、当前书、逐本进度与缺项 |
| GET | `/library/analyze-all/preview` | 只读预览：每本书缺哪些步骤（不启动任务） |
| POST | `/library/analyze-all/stop` | 停止调度：不再启动下一本；当前书已在跑的流水线会跑完 |

行为：

- **范围**：资料库全部书籍，排除标记为「待删」（`mark=trash`）的书。
- **逐本串行**：先在跑的任务跑完（等待）→ `assess_book` 找缺失步骤 → **只补缺的步骤**（`steps=missing`，对应带上 `ADULT_SCENE` / `CRAFT_SCENE` 开关）→ 等该流水线到终态 → 下一本；全部齐全的书直接跳过。
- **后台线程**：关掉页面也继续；状态保存在进程内存，进程重启后重新点一次即可（已完成的步骤不会重做）。
- **页面**：① 一键分析 页的「全库一键全分析（全部素材）」卡片 —— 按钮 / 停止调度 / 刷新 + 状态行 + 逐本进度列表。单书按钮改名「本书一键全分析」，与全库区分。

### 同时修掉的两个堵点

1. **孤儿 PIPELINE 不再堵死补齐**：此前进程中断遗留的 PIPELINE 父任务（`status=pending`、但子任务已全部终态，如 Book4 的 `4e19c9a1`）会被 `assess_book` 当作「正在运行」，导致单书一键/智能补齐一直返回 already_running。现在只把「父 pending/running **且仍有子任务 pending/running**」的流水线算 active。
2. **重启恢复补全**：`app/main.py` 启动恢复以前只重排流水线子任务；现在把独立 `pending` 任务也重新入队。17:39 重启时正跑着的独立任务 Book4 `ADULT_SCENE`（`3367da88`）被自动恢复并继续 `running`。

## 三、验证记录（2026-12-17 01:4x 北京时间）

- prompts：`count=23`，`libraryVersion=adaptive-v3`，含 `WENXI_ANALYSIS`、`XINGXI_ANALYSIS`，无 `WUXI_ANALYSIS`。
- `GET /books/13/analyze-all/status`：`results` 键 = `['overall_style','wenxi','xingxi','adaptive','exports']`；`missing_steps=['CRAFT_SCENE']`（旧 craft 已作废，待新提示词重跑）；`prompt_version=adaptive-v3`。
- `GET /library/analyze-all/status`：空闲（`running=false, total=0`）。
- `GET /library/analyze-all/preview`：`total=11, books_need_analysis=11`；Book4 `active=True`（其 ADULT_SCENE 正在跑）；各书缺失步骤按实际资产如实列出。
- Dashboard（HTTP 200）：含 `global-analyze`、`library/analyze-all`、`renderXingxi`、`data-rtab="xingxi"`；旧 `data-rtab="wuxi"/"hunxi"` 为 0；提取 JS `node --check` 通过。
- 测试：`tests/test_craft_scene.py` + `tests/test_adaptive_reading.py` → **17 passed**；顶层测试（craft / reading / adult_scene / runner_pipeline / general_acceptance / incremental_export / legacy_reuse）→ **48 passed**。`tests/unit/clients/*` 因容器缺 `respx` 无法收集（环境依赖问题，与本次改动无关）。
- 数据：`ar_assets_bak_craft_20261217` 备份 20 行；20 行 craft 资产已 `invalidated`。
- 现场注意：01:26 起有 `strata.exe`（PID 47956，约 24.5GB 内存）与 moex 同时驻留，moex decode 掉到 ~2.2 tok/s 且 `/health` 偶发超时；本次未动该进程（非本次改动引起）。

## 四、使用入口

1. 看分类：页面 ② 详细内容 → 「文戏」「性爱戏」。旧资产作废后，先对单书点「本书一键全分析」或「智能补齐」。
2. 全库补齐：页面 ① 一键分析 → 「⭐ 全库一键全分析」；想先看每本缺什么，用 `GET /library/analyze-all/preview`。
