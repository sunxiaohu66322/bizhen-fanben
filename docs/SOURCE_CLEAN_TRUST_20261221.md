# 拆书链路定向修复 · 源文清洗与文风可信度闸门（2026-12-21）

## 一句话

切章前先过一道确定性清洗（年龄锚定器 → 广告行清理），行数保持不变；文风抽样在
「实际精读比例不足 / 没有精读章节 / 只抽了开篇样本 / 样本不足 / 证据未通过回查」时
标记为**低可信、仅参考**，不进入正式文风提示词。

## 一、改了什么

| 文件 | 改动 |
|:--|:--|
| `app/services/adaptive/source_clean.py`（新） | 广告行判定 `is_ad_line` / `clean_ad_text`（整行置空、行数不变）；`run_age_anchor` 调用本机 age_anchor.py（默认 `--no-llm` 确定性词表 + 岁数规则，可用 `NOVEL_AGE_ANCHOR_LLM=1` 开本地模型）；`prepare_source` 串起两步并缓存到 `cleaned/cache` |
| `app/services/adaptive/age_anchor.py`（新，复制自 `default-workspace\年龄锚定器\age_anchor.py`） | 让容器内能调用；原文件未改 |
| `app/services/adaptive/preprocess.py` | 新增 `build_from_text(text)` |
| `app/services/adaptive/runner.py` | `preprocess_book` 改为：原文只读 → `prepare_source` → `build_from_text`；快照 meta 与返回体带 `cleaning`；`source_hash` 基于清洗后文本 |
| `app/services/adaptive/style.py` | 文风统计与抽样先把广告行置空（`_mask_noise`）；观察证据命中广告行直接丢弃并计入 `dropped_unverified_observations` |
| `app/services/adaptive/export_pkg.py` | 新增 `_style_trust`；`coverage_snapshot` 输出 `style_trust{confidence,promptUsage,reasons}`；`build_ytx_style` 接收 `coverage`，写 `analysis.trust`、`adaptiveMeta.confidence/promptUsage/trustReasons`；`_build_style_assets` 每条带 `confidence/usage/sourceScope/evidenceTrace`，低可信时 prompt 前缀「【仅参考·低可信抽样文风：不得作为正式文风提示词】」；`_collect_evidence` 丢掉广告行证据 |
| `tests/test_source_clean.py`（新） | 5 条单测：广告行判定、行号保持、缓存、可信度高低两档 |

备份：`backups/source-clean-trust-20261221-192603/`（4 个改动前文件）。

## 二、验证（隔离，不改生产库）

都在容器 `novel-rag-v2-app-1` 里用新进程跑（`docker exec … /app/.venv/bin/python`），未写数据库、未覆盖原文：

```
verify_clean.py   装饰文本：age_anchor done · 改动 1 条（十七岁→22岁）· ad_lines 2 · 行数保持
                  trust low：['实际精读比例不足（8.75% < 25%）', '没有精读章节', '只抽了开篇样本']  → VERIFY_OK
verify_e2e.py     3 份真实上传原文（含「搜书吧」「备用地址」）：
  2da84ef28…  531027→530922 字符 · 119→118 章（纯广告「序章」被去掉）· ad 4 行 · age 256 条 · 行数保持
  4e6daf545…  437820→437770 字符 · 30→29 章 · ad 2 行 · age 3 条 · 行数保持
  6ccf74fff…  808230→808182 字符 · 359→358 章 · ad 2 行 · age failed（行数变化，保留原文）
  → E2E_OK
run_tests.py      5/5 PASS
```

已知边界：

- 广告只在开头的书，切章会把「纯广告序章」去掉（正文章节一一对应，已核对标题一致）。
- 第 3 份 `.md` 原文里存在会让 `splitlines()` 多切一刀的字符，锚定稿行数少 1 → 按「拒绝采用锚定稿」处理，
  保留原文继续拆（不阻塞）；这一步未查清是哪一个字符。
- 运行中的服务还没重启（容器 uvicorn 无 `--reload`），现在跑的还是旧代码。

## 三、还没做（任务书里其余项）

- 写章链路：第三人称全知视角约束为何不稳、隐藏的对白密度/短句规则、生成后是否被自动润色改写 —— 未查证。
- 候选稿机制：`rewrite_service` 写的是 `rewrite_dir`（独立目录），是否已有「未采用不进正式章节」的硬闸未核对。
- 12 维方法分析的模板填充/重复证据：未逐条核查 `build_ytx_methods` 的 12 条证据来源。
