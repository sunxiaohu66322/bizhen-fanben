# 本地模型 / 网络 API 两套读取方案（2026-12-18）

切换开关在面板顶部状态条（写 runtime/provider.json，只影响新任务）。
两套方案共用同一套任务步骤、抽样算法与输出 schema，只改「每章读多少、上下文预算」。

## 方案一 · 本地模型（默认，16k 上下文）—— 与改动前完全一致

| 参数 | 值 |
|---|---|
| 上下文窗口 | LLM_BIG_CTX = 16384 |
| 剧情略读 | chapter_head_chars 200 / chapter_tail_chars 200 / batch_chapters 8 |
| 密度材料上限 | high 1400 / medium 800 / low 420 |
| 段落摘录 | explicit 260 / event 220 / normal 160 / max_material_chars 3600 |
| 文戏 / 性爱戏 | max_chapter_chars 3600 / max_scene_chars 3600 |

## 方案二 · 网络 API（长上下文）—— 自动叠加

| 参数 | 值 |
|---|---|
| 上下文窗口 | LLM_ANTHROPIC_CONTEXT_WINDOW = 1048568（由 effective_context_window() 读取） |
| 剧情略读 | chapter_head_chars 1200 / chapter_tail_chars 1200 / batch_chapters 12 |
| 密度材料上限 | high 6000 / medium 3000 / low 1200 |
| 段落摘录 | explicit 520 / event 440 / normal 320 / max_material_chars 60000 |
| 文戏 / 性爱戏 | max_chapter_chars 12000 / max_scene_chars 12000 |
| 成人场景 | candidates_per_chapter 80 / excerpts_per_call 24 |

优先级：默认值 → 全局配置 → 书籍配置 → 当前 provider 的覆盖 → 单次请求覆盖。
config_hash 不含 provider 覆盖字段；换了输入文本，缓存键本来就会变。

## 破甲层（只对网络 API 生效）

app/clients/llm_client.py 的 AnthropicMessagesClient._request_locked 在构造请求体前调用
uncensor.apply(system_prompt, self.settings)；每次热读 runtime/uncensor.md（本次 816 字节 / 321 字），
文件改了下一次调用就生效。本地 uncensored 权重不拼。

## 改动文件（备份 backups/api-longctx-20261218-023207）

- app/config.py：新增 effective_context_window()
- app/services/adaptive/llm.py：max_tokens_for() 用 effective_context_window()，不再固定读 llm_big_ctx
- app/services/adaptive/modes.py：plot_skimming 新增 density_caps 与段落摘录上限默认值；新增 PROVIDER_OVERLAYS 与 apply_provider_overlay()；resolve_config(..., provider=)
- app/services/adaptive/store.py：resolve_config 传入当前 provider
- app/services/adaptive/plot.py：select_skim_material 读取密度上限与段落摘录上限
- tests/test_adaptive_reading.py：新增 ProviderSchemeTests 3 条

## 验证

- pytest tests/test_adaptive_reading.py → 17 passed
- 容器内 get_settings()：provider=api，effective_ctx=1048568
- 生效方式：容器没有 --reload，改完需重启 app 容器；运行中的任务不要重启

## 2026-12-18 加强：网络 API 方案把「分章细纲」也纳入长上下文

2026-12-17 那轮 API 跑完 OUTLINE_RANGE 时只有 28/39 章细纲：默认 outline 是每批 6 章、
材料 5600 字截断、每章只读头 900 / 尾 160 字。网络 API 方案现在额外叠加：

| 参数 | 本地（默认） | 网络 API |
|---|---|---|
| outline.batch_chapters | 6 | 12 |
| outline.max_material_chars | 5600 | 60000 |
| outline.chapter_head_chars | 900（_MATERIAL_PER_CHAPTER） | 12000 |
| outline.chapter_tail_chars | 160（_TAIL_CHARS） | 200 |

改动：modes.py 的 api 覆盖新增 outline 段；outline_range.py 的 _chapter_material 改为读
outline.chapter_head_chars / chapter_tail_chars（缺省仍是 900 / 160）。

验证：pytest tests/test_adaptive_reading.py（新增 test_api_outline_scheme_reads_whole_chapter）。
本地配置逐项与改动前一致（6 / 5600 / 900 / 160）。
