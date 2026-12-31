# 性能优化最终方案 · 归档（8010 Novel-RAG · 2026-12-16）

> 本文件是 8010「范本观察台 / Novel-RAG」**性能优化最终方案的正式归档**，供随时查证。
> 结论：**最终方案 = 单模型 moex 全阶段（不再做模型切换）**。它由两步优化演进而来，
> 第二步（moex 单模型）**取代**了第一步（双模型切换），因此「自动切换 / 快速切换」没有失效，
> 而是被更强的单模型方案替代 —— 这是功能升级，不是丢失。

---

## 一、最终方案一句话

**全阶段（L1 批分析 / L2 / L3 / 大纲 / 细纲 / 人物卡 / 复写包 / 拆书资产 / 文戏 / 武戏 / 荤戏）
统一用同一个模型：Qwen3.6-35B（JoyFox abliterated 未限定）跑在 moex 底座上，`:8775`。**

- 不再需要「小模型→大模型」换显存切换，**省掉切换开销，速度反而更快**。
- 关键调参：**`--no-mtp`**（关闭多 token 预测）。实测导入的 JoyFox GGUF 里 dense+MTP 层占 4.3GB 显存，
  只剩 2GB 多专家缓存，开 MTP 反而 decode 掉到 8 tok/s；关掉 MTP 后 decode 23.5 tok/s、prefill 249 tok/s。

---

## 二、两步优化演进史（主人记忆：分两步处理）

### 第一步：换模型（千问3 快速模型 → 千问3.6 35B）+ 调参

| 项 | 之前 | 之后 |
|:--|:--|:--|
| 模型 | 千问3-8B（Ollama，快速/小模型） | **千问3.6-35B-A3B（JoyFox abliterated）** |
| 底座 | Ollama 11434 | 先 Strata 8080，后 **moex 8775** |
| 显存/内存 | 小模型省显存 | 35B 需 ~19GB 内存 + 8GB 显存（moex 设计如此） |
| 速度 | 快但**质量差**（拆书效果差） | decode 23.5 / prefill 249 tok/s（比 Strata 快 1.8–2 倍） |

**为什么从快速模型改回 35B**：主人明确记录「之前拆书的效果……它猜的完全就不是那么一回事。
连全文的读写都没有感觉对，各种拆解的东西也没有拿到」（2026-10-03）。小模型速度快但**质量不达标**，
所以换回 35B 保质量，再用 moex 把 35B 的速度拉起来（**用速度换质量，再用底座补回速度**）。

### 第二步：不同文章功能 → 不同模式（双模型切换）

| 阶段 | 用哪个模型 | 说明 |
|:--|:--|:--|
| **L1 逐批分析** | 前段**小模型**（≥12 批才切） | 逐批、量大、单批简单 → 用小模型省时 |
| **L2 起**（大纲/细纲/人物卡/复写包） | 后段**大模型**（35B） | 要深度理解 → 用大模型保质量 |

配置开关（`LLM_STAGE_SMALL_ENABLED=true`、`LLM_SWAP_ENABLED=true`）：
- 小模型：`Qwen3-8B-abliterated`（Ollama :11434，`writerx-q3-8b-abl`）
- 大模型：`Qwen3.6-35B`（Strata :8080 / moex :8775）
- 切换阈值：`LLM_STAGE_SMALL_MIN_BATCHES=12`（<12 批直接用大模型）

### 第三步（最终）：moex 单模型取代双模型切换

- **为什么取代**：moex 把 35B 拉到了 decode 23.5 tok/s，单模型就能覆盖全阶段且更快；
  双模型切换反而多一次换显存/换底座的开销与故障点。**一个模型顶全阶段，就不需要切换了。**
- **配置**：`LLM_STAGE_SMALL_ENABLED=false`、`LLM_SWAP_ENABLED=false`（见 `.env`）。

---

## 三、当前生效配置（已核实 2026-12-16）

`.env`（备份 `.env.bak-moex-20261216`）：

```
LLM_BASE_URL=http://host.docker.internal:8775/v1
LLM_MODEL=qwen3.6-35b-a3b
LLM_STAGE_SMALL_ENABLED=false
LLM_SWAP_ENABLED=false
LLM_BIG_BACKEND=moex
LLM_BIG_LABEL=Qwen3.6-35B（moex）
LLM_BIG_CTX=16384
```

moex 服务（Windows 原生，`F:\AI\moex-new\moex.exe`）：

```
F:\AI\moex-new\moex.exe serve --load --no-mtp --ctx 16384 --host 0.0.0.0 --port 8775 --model F:\AI\moex\models\joyfox-moex
```

- 进程常驻：~19GB 内存 + 8GB 显存；`/health` 返回 `{"status":"ok"}`；`/v1/models` 返回 `qwen3.6-35b-a3b`。
- 守护进程：`F:\AI\moex\moex_watchdog.py`（pythonw 无窗，计划任务 `moex-watchdog` 登录自启，当前 **Running**）。
- 日志：`D:\DSH_Cache\logs\moex_watchdog.log`、`moex_serve.out.log`。

---

## 四、性能实测数据（RTX 3070 8GB / Xeon E5-2698B v3 / 64GB RAM / Windows）

| 场景 | 指标 | 值 |
|:--|:--|:--|
| 长提示 5436 tokens | prefill / decode | 249 / 23.5 tok/s |
| 8010 L1 批（947 tokens） | 耗时 | 45.8 秒（20.7 tok/s 含 prefill） |
| 同规模 Strata 旧记录（1683 tokens） | 耗时 | ~156 秒 |
| **对比提速** | — | **约 1.8–2 倍** |
| L2 小调用（111 tokens） | 耗时 | 3.5 秒（31.7 tok/s） |

---

## 五、验证方法（随时可查）

1. **模型状态**：`GET http://127.0.0.1:8010/api/v1/control/model-status` → `mode=单模型：Qwen3.6-35B（moex）全阶段`、`big.healthy=true`、`big.ctx=16384`。
2. **运行日志**：`GET http://127.0.0.1:8010/api/v1/logs/recent?limit=200` → 最近 200 条真实日志。
3. **moex 健康**：`http://127.0.0.1:8775/health` → `{"status":"ok"}`（Windows 侧）。
4. **守护进程**：`schtasks /Query /TN "moex-watchdog"` → `Running`。

---

## 六、回退方法（如需回到双模型切换）

1. 恢复 `.env.bak-moex-20261216`：`LLM_STAGE_SMALL_ENABLED=true`、`LLM_SWAP_ENABLED=true`、
   `LLM_BIG_BACKEND=strata`、`LLM_BASE_URL=http://host.docker.internal:8080/v1`、
   `LLM_MODEL=qwen3.6-35b-a3b-custom-joyfox-...`。
2. `docker compose up -d --force-recreate app`。
3. 停掉 `moex-watchdog` 计划任务即可。

---

## 七、结论（给主人）

- **自动切换 / 快速切换没有失效** —— 它们是第一步的双模型切换机制，现在被 **moex 单模型全阶段**取代了。
  这更强、更快、更稳，不是丢功能。
- **模型状态 + 运行日志已保留并重新暴露在新 UI 页签①**（系统状态卡：模型 / 健康 / 上下文 / 日志面板）。
- **本文件是最终方案的归档**，放项目 `docs/`，随时可查。
