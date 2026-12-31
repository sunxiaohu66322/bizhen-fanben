"""自适应拆书 · 模型调用助手：分任务输出预算 + 指标 + 结果缓存 + 重试。

- max_tokens 永远是整数（取任务配置的 [min,max] 区间内，按输入长度收窄）；
- 每次调用记录：model_id / prompt_version / task_type / input_tokens / output_tokens /
  elapsed_seconds / retry_count / cache_hit / validation_result；
- 缓存键 = source_or_chapter_hash + task_type + input_range + prompt_version +
  analysis_configuration_hash + output_schema_version（模型版本只作来源元数据，不因换模型重跑）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from typing import Any, Callable

from app.clients.llm_client import LLMRequestOptions, build_llm_client
from app.config import effective_context_window
from app.prompts.adaptive import library as prompt_library
from app.services import run_log
from app.services.adaptive import modes
from app.services.longform.tokens import estimate_tokens

logger = logging.getLogger(__name__)

# 本地优先（2026-12-31）：所有 LLM 提示词默认走本地 Gemma4；
# API 主模型（DeepSeek 4.1 Flash）只在本地忙 / 单线模式 / 本地失败时接手。
DEFAULT_SMALL_TASK_ROUTES: dict[str, str] = {
    "ADULT_SCENE_DETECT": "small",
    "ADULT_SCENE_ANALYZE": "small",
    "ADULT_SCENE_PATTERN_MERGE": "small",
    "CONTENT_METADATA_CLASSIFICATION": "small",
    "CHARACTER_INCREMENTAL_UPDATE": "small",
    "STYLE_SAMPLE_ANALYSIS": "small",
    "STYLE_FEATURE_MERGE": "small",
    "STYLE_CONVERGENCE_CHECK": "small",
    "PLOT_SKIM_EXTRACTION": "small",
    "PLOT_PREFETCH_JUDGE": "small",
    "PLOT_GAP_REVIEW": "small",
    "STAGE_SUMMARY": "small",
    "GLOBAL_OUTLINE": "small",
    "CHAPTER_OUTLINE_BRIEF": "small",
    "WENXI_ANALYSIS": "small",
    "XINGXI_ANALYSIS": "small",
    "FORESHADOW_TRACK": "small",
    "ASSET_VALIDATION": "small",
    "USER_FEEDBACK_INTERPRETATION": "small",
    "SOURCE_TARGET_LOCATE": "small",
    "TARGETED_SOURCE_REVIEW": "small",
    "CONCLUSION_CORRECTION": "small",
    "DEPENDENCY_IMPACT_ANALYSIS": "small",
    "LOGICAL_CONSISTENCY_CHECK": "small",
    "INCREMENTAL_ASSET_REPAIR": "small",
}


class AdaptiveLLM:
    def __init__(
        self, *, store: Any, settings: Any, client: Any = None, book_id: int | None = None,
        task_id: str = "", task_type: str = "", config: dict[str, Any] | None = None,
        source_hash: str = "", model_id: str = "", runner: Any = None, lane: str = "",
    ) -> None:
        self.store = store
        self.settings = settings
        self._client = client
        self.book_id = book_id
        self.task_id = task_id
        self.task_type = task_type
        self.config = config or modes.resolve_config()
        self.source_hash = source_hash
        if model_id:
            self.model_id = model_id
        elif str(getattr(settings, "llm_provider", "local") or "local").strip().lower() == "api":
            self.model_id = str(getattr(settings, "llm_anthropic_model", "") or getattr(settings, "llm_model", "") or "")
        else:
            self.model_id = str(getattr(settings, "llm_model", "") or "")
        self._owns_client = client is None
        self._clients: dict[str, Any] = {}
        self._runner = runner
        self._lane = str(lane or "")
        # API 车道（含自动接管）一律用主模型；小模型车道只在双线期间走本地。
        # 一旦切到纯 API 或被接管，本任务锁定主模型，避免中途来回抖动。
        self._force_primary = self._lane == "api"
        if runner is not None and self._lane == "small":
            try:
                runner.register_small_llm(self)
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------ routing
    def _dual_enabled(self) -> bool:
        runner = getattr(self, "_runner", None)
        if runner is not None:
            return bool(getattr(runner, "_dual_enabled",
                                getattr(self.settings, "adaptive_dual_lane_enabled", False)))
        return bool(getattr(self.settings, "adaptive_dual_lane_enabled", False))

    def _route_overrides(self) -> dict[str, str]:
        raw = str(getattr(self.settings, "llm_task_routes", "") or "").strip()
        out: dict[str, str] = {}
        if raw:
            try:
                data = json.loads(raw)
                if isinstance(data, dict):
                    out.update({str(k).strip(): str(v).strip() for k, v in data.items()})
            except Exception:  # noqa: BLE001
                for part in raw.split(","):
                    if "=" in part:
                        k, v = part.split("=", 1)
                    elif ":" in part:
                        k, v = part.split(":", 1)
                    else:
                        continue
                    if k.strip():
                        out[k.strip()] = v.strip()
        cfg_routes = (self.config.get("llm") or {}).get("task_routes")
        if isinstance(cfg_routes, dict):
            out.update({str(k).strip(): str(v).strip() for k, v in cfg_routes.items()})
        return out

    def route_for(self, task_id: str) -> str:
        if self._force_primary or self._lane == "api":
            return "primary"
        if not self._dual_enabled():
            # 双线已经关闭（点了「使用网络 API 模型」）：本任务后续调用全部改用主模型
            self._force_primary = True
            return "primary"
        override = self._route_overrides()
        if task_id in override:
            val = str(override[task_id]).strip().lower()
            return val if val in {"small", "local"} else "primary"
        return "small" if task_id in DEFAULT_SMALL_TASK_ROUTES else "primary"

    def _small_settings(self) -> Any:
        base = str(getattr(self.settings, "llm_small_base_url", "") or "http://host.docker.internal:8082/v1")
        model = str(getattr(self.settings, "llm_small_model", "") or "")
        small_key = getattr(self.settings, "llm_small_api_key", None)
        return self.settings.model_copy(update={
            "llm_provider": "local",
            "llm_adapter": "openai_compatible",
            "llm_base_url": base,
            "llm_model": model,
            "llm_api_key": small_key if small_key is not None else getattr(self.settings, "llm_api_key", ""),
            "llm_timeout_seconds": float(getattr(self.settings, "llm_small_timeout_seconds", 600.0) or 600.0),
            "llm_big_ctx": int(getattr(self.settings, "llm_small_ctx", 16384) or 16384),
            "llm_fallback_base_url": "",
            "llm_wait_ready": False,
        })

    def _build_client(self, route: str) -> Any:
        if route == "small":
            client = build_llm_client(self._small_settings())
            # 本地小模型（Ollama / PolyStrata）：用 reasoning_effort=none 关思考链；跳过就绪探测
            setattr(client, "reasoning_none_for_thinking", True)
            setattr(client, "skip_wait_ready", True)
            return client
        if route == "local":
            local_settings = self.settings.model_copy(update={
                "llm_provider": "local",
                "llm_adapter": "openai_compatible",
            })
            return build_llm_client(local_settings)
        from app.api.routes.longform import build_longform_client
        return build_longform_client(self.settings)

    def client(self) -> Any:
        if self._client is not None:
            return self._client
        if "primary" not in self._clients:
            self._clients["primary"] = self._build_client("primary")
        return self._clients["primary"]

    def _client_for(self, route: str) -> Any:
        if self._client is not None:
            return self._client
        key = "primary" if route not in {"small", "local"} else route
        if key not in self._clients:
            self._clients[key] = self._build_client(key)
        return self._clients[key]

    def _context_for_route(self, route: str) -> int:
        if route == "small":
            return int(getattr(self.settings, "llm_small_ctx", 16384) or 16384)
        if route == "local":
            return int(getattr(self.settings, "llm_big_ctx", 16384) or 16384)
        return effective_context_window(self.settings)

    def _timeout_for_route(self, route: str) -> float:
        if route == "small":
            return float(getattr(self.settings, "llm_small_timeout_seconds", 600.0) or 600.0)
        return float(getattr(self.settings, "llm_timeout_seconds", 600.0))

    def close(self) -> None:
        if self._runner is not None:
            try:
                self._runner.unregister_small_llm(self)
            except Exception:  # noqa: BLE001
                pass
        if not self._owns_client:
            return
        clients = list(self._clients.values())
        if self._client is not None and self._client not in clients:
            clients.append(self._client)
        for client in clients:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass
        self._clients.clear()
        self._client = None

    def preempt_local(self) -> None:
        """双线切到纯 API：停用本地小模型并断开在途本地连接，后续调用走主模型。"""

        self._force_primary = True
        client = self._clients.pop("small", None)
        if client is not None:
            try:
                abort = getattr(client, "abort", None)
                if abort is not None:
                    abort()
                else:
                    client.close()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------ budget
    def max_tokens_for(self, task_id: str, entry: dict[str, Any], prompt_tokens: int,
                       override: int | None = None, ctx: int | None = None,
                       route: str = "primary") -> int:
        if override:
            return max(64, int(override))
        lo, hi = entry.get("max_output_tokens") or [600, 1200]
        lo, hi = int(lo), int(hi)
        cfg = ((self.config.get("llm") or {}).get("task_max_output_tokens") or {}).get(task_id)
        if isinstance(cfg, list) and len(cfg) == 2:
            lo, hi = int(cfg[0]), int(cfg[1])
        ctx = int(ctx or effective_context_window(self.settings))
        if route == "small":
            # 本地小模型写整段 JSON 常比云端长：ctx 还有空间时放宽输出上限（不改提示词，不影响缓存键）
            hi = max(hi, int(ctx * 0.5))
        room = int(ctx * 0.85) - int(prompt_tokens) - 200
        if room <= lo:
            return lo
        return max(lo, min(hi, room))

    @staticmethod
    def cache_key(*, source_hash: str, task_type: str, input_range: str, prompt_version: str,
                  config_hash: str, schema_version: str, user_prompt: str,
                  model_tag: str = "") -> str:
        input_hash = hashlib.sha256(user_prompt.encode("utf-8")).hexdigest()
        raw = "|".join([source_hash or "", task_type, input_range or "", prompt_version,
                        config_hash, schema_version, input_hash])
        if model_tag:
            raw += "|" + model_tag
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    # ---------------------------------------------------------- heartbeat
    def _start_heartbeat(self, task_id: str) -> "threading.Event":
        """每 60 秒写一行「还在等模型」：队列等锁 / 模型思考很久都不算卡死（看门狗看的是这个日志时间）。"""

        stop = threading.Event()
        book_id = self.book_id
        task_uuid = self.task_id

        def _beat() -> None:
            waited = 0
            while not stop.wait(60.0):
                waited += 60
                try:
                    run_log.progress(
                        "adaptive",
                        f"[{task_id}] 模型调用等待中 · 已等 {waited // 60} 分钟",
                        book_id=book_id, task_id=task_uuid, task_type=task_id,
                        phase="heartbeat", waited_seconds=waited,
                    )
                except Exception:  # noqa: BLE001
                    pass

        threading.Thread(target=_beat, daemon=True, name="adaptive-heartbeat").start()
        return stop

    # --------------------------------------------------------------- ask
    def ask_json(
        self, task_id: str, *, variables: dict[str, Any], input_range: str = "",
        cacheable: bool = True, temperature: float | None = None, max_tokens: int | None = None,
        validate: Callable[[dict[str, Any]], None] | None = None,
        retries: int | None = None, source_hash: str | None = None,
        allow_fallback: bool = True,
    ) -> dict[str, Any]:
        rendered = prompt_library.render(task_id, self.store, **variables)
        entry = rendered["entry"]
        system, user = rendered["system"], rendered["user"]
        llm_cfg = self.config.get("llm") or {}
        use_cache = bool(cacheable and llm_cfg.get("use_cache", True))
        cfg_hash = modes.config_hash(self.config)
        prompt_version = str(entry.get("version") or "")
        schema_version = str(entry.get("schema_version") or "1")
        src_hash = source_hash if source_hash is not None else self.source_hash
        prompt_tokens = estimate_tokens(system) + estimate_tokens(user)
        route = self.route_for(task_id)
        routes = [route] + (["primary"] if (route != "primary" and allow_fallback) else [])
        attempts = int(retries if retries is not None else llm_cfg.get("max_retries", 1))
        attempts = max(0, min(3, attempts))
        temp = float(temperature if temperature is not None else llm_cfg.get("temperature", 0.2))
        last_error: Exception | None = None
        for route_i, route_name in enumerate(routes):
            if route_i > 0:
                logger.warning("adaptive_llm_fallback_to_primary task=%s route=%s error=%s",
                               task_id, route_name, str(last_error)[:200])
            client = self._client_for(route_name)
            model_id = str(getattr(client, "model", "") or self.model_id)
            model_tag = "" if route_name == "primary" else f"{route_name}:{model_id}"
            ckey = self.cache_key(
                source_hash=src_hash, task_type=task_id, input_range=input_range,
                prompt_version=prompt_version, config_hash=cfg_hash,
                schema_version=schema_version, user_prompt=user, model_tag=model_tag,
            )
            if use_cache:
                try:
                    cached = self.store.get_cache(ckey)
                except Exception:  # noqa: BLE001
                    cached = None
                if cached is not None:
                    self._record(task_id=task_id, prompt_version=prompt_version,
                                 input_tokens=prompt_tokens, output_tokens=0, elapsed=0.0,
                                 retry_count=0, cache_hit=True, validation_result="cache_hit",
                                 model_id=model_id)
                    return cached
            ctx = self._context_for_route(route_name)
            max_out = self.max_tokens_for(task_id, entry, prompt_tokens, override=max_tokens,
                                          ctx=ctx, route=route_name)
            options = LLMRequestOptions(
                model=None, temperature=temp, max_tokens=int(max_out), reasoning_effort=None,
                timeout_seconds=self._timeout_for_route(route_name),
                max_retries=0, json_response_format=True,
            )
            retry_count = 0
            retry_suffix = ""
            for attempt in range(attempts + 1):
                if route_name == "small" and self._force_primary:
                    break
                attempt_user = user + retry_suffix
                started = time.monotonic()
                beat_stop = self._start_heartbeat(task_id)
                try:
                    try:
                        raw = client.request_json_with_options(
                            system_prompt=system, user_prompt=attempt_user, options=options,
                        )
                    finally:
                        beat_stop.set()
                    elapsed = time.monotonic() - started
                    if not isinstance(raw, dict):
                        raise ValueError("model returned non-object JSON")
                    validation_result = "ok"
                    if validate is not None:
                        validate(raw)
                    real_in, real_out, got_usage = self._usage_from_client(client)
                    if got_usage and (real_in or real_out):
                        tokens_in = real_in or prompt_tokens
                        tokens_out = real_out
                    else:
                        tokens_in = prompt_tokens
                        tokens_out = estimate_tokens(json.dumps(raw, ensure_ascii=False))
                    self._record(task_id=task_id, prompt_version=prompt_version,
                                 input_tokens=tokens_in, output_tokens=tokens_out,
                                 elapsed=elapsed, retry_count=retry_count, cache_hit=False,
                                 validation_result=validation_result, model_id=model_id)
                    if use_cache:
                        try:
                            self.store.put_cache(
                                cache_key=ckey, book_id=self.book_id, task_type=task_id,
                                source_hash=src_hash, input_hash=hashlib.sha256(
                                    user.encode("utf-8")).hexdigest(), input_range=input_range,
                                prompt_version=prompt_version, config_hash=cfg_hash,
                                schema_version=schema_version, model_id=model_id, result=raw,
                            )
                        except Exception:  # noqa: BLE001
                            logger.warning("adaptive_cache_write_failed", exc_info=True)
                    return raw
                except Exception as exc:  # noqa: BLE001
                    last_error = exc
                    elapsed = time.monotonic() - started
                    self._record(task_id=task_id, prompt_version=prompt_version,
                                 input_tokens=prompt_tokens, output_tokens=0, elapsed=elapsed,
                                 retry_count=retry_count, cache_hit=False,
                                 validation_result=f"error:{type(exc).__name__}",
                                 model_id=model_id)
                    logger.warning(
                        "adaptive_llm_attempt_failed task=%s route=%s attempt=%s error=%s",
                        task_id, route_name, attempt, str(exc)[:300],
                    )
                    if route_name == "small" and self._force_primary:
                        # 被切换抢占：不把在途本地请求当成本地模型故障重试，直接改走主模型
                        break
                    if attempt >= attempts:
                        break
                    retry_count += 1
                    # 上一次不是合法 JSON / 被截断：重试时在 user 末尾补纠正语（只改重试这一路，缓存键仍用首次的 user）
                    retry_suffix = (
                        "\n\n【上一次回复失败】上一次的输出不是合法 JSON 对象或已被截断。"
                        "本次只输出一个完整闭合的 JSON 对象：不要解释文字、不要代码块、不要省略号；"
                        "若接近长度上限，优先减少条目数，保证 JSON 完整闭合。"
                    )
                    time.sleep(min(3.0, 0.8 * (attempt + 1)))
        raise RuntimeError(f"LLM task {task_id} failed after attempts: {last_error}")

    def _usage_from_client(self, client: Any | None = None) -> tuple[int, int, bool]:
        """读取客户端最近一次响应的真实用量（OpenAI usage.prompt_tokens/completion_tokens，
        Anthropic usage.input_tokens/output_tokens）；没有真实用量返回 (0, 0, False)。"""

        client = client if client is not None else self._client
        usage = getattr(client, "last_usage", None) if client is not None else None
        if not isinstance(usage, dict):
            return 0, 0, False
        inp = usage.get("prompt_tokens") if usage.get("prompt_tokens") is not None \
            else usage.get("input_tokens")
        out = usage.get("completion_tokens") if usage.get("completion_tokens") is not None \
            else usage.get("output_tokens")
        try:
            return int(inp or 0), int(out or 0), True
        except (TypeError, ValueError):
            return 0, 0, False

    def _record(self, *, task_id: str, prompt_version: str, input_tokens: int,
                output_tokens: int, elapsed: float, retry_count: int, cache_hit: bool,
                validation_result: str, model_id: str | None = None) -> None:
        mid = str(model_id or self.model_id)
        try:
            self.store.record_llm_call(
                task_type=task_id, task_id=self.task_id, book_id=self.book_id,
                model_id=mid, prompt_version=prompt_version,
                input_tokens=input_tokens, output_tokens=output_tokens,
                elapsed_seconds=round(float(elapsed), 3), retry_count=retry_count,
                cache_hit=cache_hit, validation_result=validation_result,
            )
        except Exception:  # noqa: BLE001
            pass
        # 进度日志：每次模型调用都在 run_logs（stage=adaptive）留一行，带 book/task/用量/耗时
        try:
            run_log.progress(
                "adaptive", f"[{task_id}] 模型调用 {validation_result}",
                book_id=self.book_id, task_id=self.task_id,
                task_type=task_id, model_id=mid, prompt_version=prompt_version,
                input_tokens=int(input_tokens), output_tokens=int(output_tokens),
                elapsed_seconds=round(float(elapsed), 3), retry_count=int(retry_count),
                cache_hit=bool(cache_hit), validation_result=validation_result,
            )
        except Exception:  # noqa: BLE001
            pass
