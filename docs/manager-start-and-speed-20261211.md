# 19301 总控「启动」与速度口径（2026-12-11）

## 一、点一次「启动」就能整体起来（已实现，不需要开机自启）

原来的链路是：`19301 页面` → `9100 /api/models/act` → `serve.server`。
这条链路有两个坑：

1. **9100 会拒绝停止**，只允许在页面手点，自动化一律不发停用动作；
2. **9100 的 serve.server 在 8GB 卡上分配专家槽会 OOM**：
   ```
   expert slots (L.blobs), layer 21, slots 41 allocation failed:
   need 69.2 MiB, free 1640.0 MiB ... out of memory
   ```

现在改成：`19301 页面` → `7990 模型控制台` → 直接 `strata.cmd serve --profile <16k 配置> --port 8080`。

| 改动 | 文件 |
|:--|:--|
| 7990 增加 `/strata/start` `/strata/stop`：启动前先卸掉 Ollama 占的 335 MB，拉起后每 5 秒轮询，最多等 8 分钟 | `Novel-RAG\scripts\model-agent.ps1`（已备份 `.bak-strata-*`） |
| 19301 的 strata 分支改调 7990，不再依赖 9100 | `拆书车间\模型对话台.py`（已备份 `.bak-strata2-*`） |

实测（在 19301 点「启动」等价调用）：

```
{"ok": true, "backend": "strata", "action": "start", "port": 8080,
 "already": false, "msg": "Strata 已就绪（275 秒）"}
8080 → ctx=16384 status=loaded
```

停止同理：

```
{"ok": true, "backend": "strata", "action": "stop", "msg": "Strata 已停止"}
```

> 按你的要求**没有加开机自启**。机器重启后：先开 7990 控制台（`model-agent.ps1`）与 19301 管理器，再点「启动」即可。

## 二、为什么显示 15 token/s

**引擎本身不慢，是页面的口径把「读 prompt」也算进去了。**

Strata 每次响应带 `timings`，实测拆分：

| 阶段 | 速度 | 说明 |
|:--|--:|:--|
| 读 prompt | **200–205 tok/s** | 一批 4700 token 的正文要读 20–23 秒 |
| 解码生成 | **17–30 tok/s** | 空闲时 30.2；有别的任务抢 CPU 时 17–27 |
| 页面原来的算法 | completion ÷ 整次耗时 | 把上面 20 多秒读入摊进生成，于是只剩 12–17 |

举例（run 23 实测）：

```
batch 44  prompt 960  out 1593   解码 23.6 t/s   端到端 12.6 t/s   ← 差在 prompt 读入
batch 45  prompt 821  out 1767   解码 25.7 t/s   端到端 15.2 t/s
模型日志：decode 23.0 / prompt 204.5 / 121s
```

### 已改

- `llm_client` 记录响应里的 `timings`；
- `pipeline` 的 `tokens_per_sec` 改为 **`predicted_per_second`（纯解码）**；
- 模型日志同时记 `decode_tps` / `prompt_tps` / 端到端耗时，三个数一起看。

现在页面上的 t/s 与引擎一致（17–27，空闲 30），不再被读入时间摊薄。

### 想再快，只有三条真路（都要你点头）

| 做法 | 预期 | 代价 |
|:--|:--|:--|
| `--kv-grow`：KV 按需占用，把省下的显存给专家槽 | 更多专家上卡，解码 +10~30% | 要重启一次（约 4.5 分钟），需实测 |
| 减小单批正文（3000 → 2000 token） | 每批读入从 23 秒降到 15 秒 | 批次变多，模型调用次数增加 |
| 关掉 `--vision` | 释放 1 GB 内存与 1 个 CPU 线程 | 失去识图能力 |

CPU 争用也占一部分：这台 16 核机器上同时跑着上百个 python 进程，解码线程会被抢。
