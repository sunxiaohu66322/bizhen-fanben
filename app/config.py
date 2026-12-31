from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from dotenv import dotenv_values
from typing import Any

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[1]
RERANK_ENV_FILE = PROJECT_ROOT / ".env"
# 面板开关写的运行时状态（compose 挂 ./runtime:/app/runtime）
RUNTIME_SWITCH_FILE = PROJECT_ROOT / "runtime" / "provider.json"
ENV_FILE = RERANK_ENV_FILE


def read_rerank_enabled() -> bool:
    """Read the rerank switch from .env for each search request."""
    value = dotenv_values(RERANK_ENV_FILE, encoding="utf-8").get("RERANK_ENABLED")
    if value is None:
        raise ValueError(f"RERANK_ENABLED is missing from {RERANK_ENV_FILE}")
    normalized = value.strip().lower()
    if normalized in {"true", "1", "yes", "on"}:
        return True
    if normalized in {"false", "0", "no", "off"}:
        return False
    raise ValueError(f"RERANK_ENABLED must be true or false in {RERANK_ENV_FILE}")


def uses_network_api(settings: Any) -> bool:
    """llm_provider=api 时整条链路走网络 API，本地两段式/显存交换全部跳过。"""
    return str(getattr(settings, "llm_provider", "local") or "local").strip().lower() == "api"


def effective_context_window(settings: Any) -> int:
    """当前 provider 的上下文窗口：api 用 llm_anthropic_context_window，本地用 llm_big_ctx。

    max_tokens 的预算按这个窗口收窄：本地模型 16k；网络 API 用 1048568。
    以前一律读 llm_big_ctx，导致 API 方案下输出预算被 16k 卡死。
    """

    if uses_network_api(settings):
        api_ctx = int(getattr(settings, "llm_anthropic_context_window", 0) or 0)
        if api_ctx > 0:
            return api_ctx
    return int(getattr(settings, "llm_big_ctx", 16384) or 16384)


class Settings(BaseSettings):
    """Application configuration loaded from ``.env``.

    Secrets are wrapped by ``SecretStr`` so accidental logging produces
    ``**********`` instead of the configured value.
    """

    model_config = SettingsConfigDict(
        env_file=str(ENV_FILE),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_env: str = "development"
    app_version: str = "0.9.0"
    api_prefix: str = "/api/v1"

    book_source_dir: Path = Path("data/books")
    allowed_source_roots: str = "data/books"
    book_upload_max_bytes: int = Field(default=100 * 1024 * 1024, ge=1)
    data_books_dir: Path = Path("data/books")
    data_converted_dir: Path = Path("data/converted")
    epub_converter_version: str = "epub-v1"

    postgres_host: str = "127.0.0.1"
    postgres_port: int = 5432
    postgres_db: str = "novel_rag"
    postgres_user: str = "rag"
    postgres_password: SecretStr = SecretStr("")
    postgres_test_db: str = "novel_rag_test"

    qdrant_url: str = "http://127.0.0.1:6333"
    qdrant_api_key: SecretStr | None = None
    qdrant_timeout_seconds: float = 30.0
    embedding_dimension: int = 1024

    ollama_url: str = "http://127.0.0.1:11434"
    ollama_embed_model: str = "bge-m3"
    ollama_rerank_model: str = "awenleven/Qwen3-Reranker-4B:Q4_K_M"
    ollama_timeout_seconds: float = 120.0

    llm_adapter: str = "openai_compatible"
    llm_base_url: str = ""
    llm_api_key: SecretStr = SecretStr("")
    llm_model: str = ""
    llm_timeout_seconds: float = 1800.0
    llm_max_retries: int = 2
    llm_retry_backoff_seconds: float = 1.0
    # Local llama.cpp: thinking burns the whole max_tokens budget and returns
    # empty content. Only applied to local hosts inside the client.
    llm_disable_thinking: bool = True
    # 后端重启/冷加载期间不要让任务直接失败：先等它 Ready
    llm_wait_ready: bool = True
    llm_ready_timeout_seconds: int = 240
    # 主端点（Magnitude）抖动时自动落到的备用端点（llama.cpp）
    llm_fallback_base_url: str = ""
    llm_fallback_model: str = ""
    llm_fallback_api_key: SecretStr = SecretStr("")

    # ── 本地模型 / 网络 API 切换 ─────────────────────────────────────
    # llm_provider = "local" 走本地 llama.cpp（LLM_BASE_URL / LLM_MODEL），
    # llm_provider = "api"   走网络 API（Anthropic Messages，默认 OpenScale）。
    # 面板顶部开关会原子写回 .env 的 LLM_PROVIDER 并清 get_settings 缓存。
    llm_provider: str = "local"
    # 网络 API（Anthropic Messages 协议，OpenScale 网关）
    llm_anthropic_base_url: str = "https://api.openscale.so/anthropic"
    llm_anthropic_api_key: SecretStr = SecretStr("")
    llm_anthropic_model: str = "deepseek/deepseek-v4.1-flash"
    llm_anthropic_version: str = "2023-06-01"
    # DSH 自定义模型推荐配置：上下文窗口 1048568，最大输出 384000
    llm_anthropic_context_window: int = 1048568
    llm_anthropic_max_tokens: int = 384000
    # 网络 API 单线程：与本地模型共用同一把并发锁
    llm_anthropic_concurrency: int = 1
    # 破甲层（模型前一层）：只对网络 API 生效，文本来自 LLM_UNCENSOR_FILE
    llm_uncensor_enabled: bool = True
    llm_uncensor_file: str = "runtime/uncensor.md"
    # ── 两段式模型：前段（L1 批分析 / L2 阶段汇总）用本地小模型（非限定），
    #    后段（L3 全书报告 / 大纲 / 细纲 / 人物卡 / 拆书资产）用大模型 ──
    llm_stage_small_enabled: bool = True
    # 小模型省下的每批时间 × 批数 > 切换冷启动 8 分钟才划算；批数太少就直接用大模型
    llm_stage_small_min_batches: int = 12
    llm_small_base_url: str = "http://host.docker.internal:8082/v1"
    llm_small_model: str = "gemma4-26b-uncensored"
    llm_small_api_key: SecretStr = SecretStr("")
    llm_small_timeout_seconds: float = 1800.0
    llm_small_ctx: int = 16384
    # 双模型任务分派：API 做难题，本地 Qwen3（免审查）做轻题；两端点锁互相独立可并行
    adaptive_dual_lane_enabled: bool = False
    # 可选路由覆盖：JSON 或逗号分隔（如 {"STYLE_SAMPLE_ANALYSIS":"api"}）；空=用默认小任务表
    llm_task_routes: str = ""
    # 显存只有 8GB：小模型(约5GB)与大模型(35B, 约7.8GB)不能同时在显存，
    # 切换阶段时自动停大模型 → 小模型跑完卸载 → 再冷启动大模型。
    llm_swap_enabled: bool = True
    llm_big_backend: str = "strata"
    llm_big_label: str = "Qwen3.6-35B（moex）"
    llm_big_ctx: int = 16384
    llm_big_console_url: str = "http://host.docker.internal:9100"
    llm_big_start_timeout_seconds: int = 600
    codex_exec_path: str = "codex"
    codex_exec_timeout_seconds: int = 1800

    long_text_head_chars: int = 1200
    long_text_middle_chars: int = 1200
    long_text_tail_chars: int = 1200
    max_llm_input_chars: int = 3600
    scene_min_chars: int = Field(default=1200, ge=1)
    max_embed_input_chars: int = 3600
    llm_concurrency: int = 10
    embed_concurrency: int = 3

    tag_vocab_version: str = "v1"
    reference_rule_version: str = "v1"
    prompt_version: str = "v1.0"
    query_prompt_version: str = "v1"
    query_max_chars: int = 2000
    query_route_top_n: int = 20
    query_rrf_top_n: int = 20
    rrf_k: int = 60
    # Fast query parsing: short timeout, no long reasoning, bounded output.
    query_llm_model: str = ""
    query_llm_temperature: float = 0.0
    query_llm_max_tokens: int = Field(default=400, ge=64, le=4000)
    query_llm_reasoning_effort: str = ""
    query_llm_timeout_seconds: float = Field(default=45.0, ge=5, le=600)
    query_llm_max_retries: int = Field(default=0, ge=0, le=3)
    query_llm_json_response_format: bool = True
    query_fallback_cache_seconds: int = Field(default=21600, ge=0, le=604800)
    # v4.2 检索优化：simple 查询直接走本地词表解析（不调远程 LLM）；auto / llm / lexical
    query_parse_mode: str = "auto"
    query_lexical_max_chars: int = Field(default=32, ge=4, le=200)
    multi_search_max_books: int = Field(default=20, ge=1, le=100)
    multi_search_concurrency: int = Field(default=4, ge=1, le=32)
    multi_search_attempts: int = Field(default=2, ge=1, le=3)
    multi_search_per_book_limit: int = Field(default=20, ge=1, le=100)
    multi_search_global_limit: int = Field(default=50, ge=1, le=500)
    rerank_enabled: bool | None = None
    rerank_top_n: int = Field(default=10, ge=1, le=100)
    rerank_concurrency: int = Field(default=1, ge=1, le=8)
    rerank_timeout_seconds: float = Field(default=180.0, gt=0)
    rerank_max_document_chars: int = Field(default=3600, ge=500, le=20000)

    assembly_budget_chars: int = Field(default=6000, ge=500, le=50000)
    assembly_max_scenes: int = Field(default=8, ge=1, le=50)
    assembly_per_scene_chars: int = Field(default=1200, ge=100, le=10000)
    assembly_book_quota: int = Field(default=0, ge=0, le=50)
    assembly_template_version: str = "assembly-v1"
    mcp_server_name: str = "novel-rag"

    # Whole-book distillation (writing-craft extraction)
    distill_max_input_chars: int = Field(default=8000, ge=2000, le=40000)
    distill_mode: str = "local"
    # Optional dedicated model for distillation. Empty = reuse the main LLM.
    # On a single-GPU box this lets distillation borrow whichever 35B is up.
    distill_llm_base_url: str = ""
    distill_llm_model: str = ""
    distill_llm_api_key: SecretStr = SecretStr("")

    # 长篇文学分析（longform）：真实 Token 预算 + 递归汇总
    longan_max_input_tokens: int = Field(default=8000, ge=512, le=200000)
    longan_max_output_tokens: int = Field(default=2000, ge=256, le=32000)
    # L1 逐批抽取的 JSON 输出硬上限：实测 moex(35B) 正常 3.1k–4.1k、p90≈4.1k，
    # 5000 留约 20% 余量不截断正常结果，又挡住偶发 6–7k 的长输出；截断重试时仍可由 boost 抬高。
    longan_l1_max_output_tokens: int = Field(default=5000, ge=800, le=32000)
    longan_safety_margin: float = Field(default=0.15, ge=0.0, le=0.4)
    longan_temperature: float = Field(default=0.2, ge=0.0, le=1.5)
    longan_max_attempts: int = Field(default=2, ge=1, le=5)
    # 分析完成后自动出大纲；细纲自动出前 N 章（0 = 不自动）
    longan_auto_beats_chapters: int = Field(default=3, ge=0, le=50)
    longan_llm_base_url: str = ""
    longan_llm_model: str = ""
    longan_llm_api_key: SecretStr = SecretStr("")

    # In-process index worker (PostgreSQL-backed queue; no middleware)
    index_worker_enabled: bool = False
    # 一键流水线：导入 → 索引 → 蒸馏 → 亲密戏研究，后台自己往下走
    auto_pipeline_enabled: bool = True
    # 索引模式：auto=切分/筛选/评估/标注都走大模型；rule=全部走规则，只用 Ollama 做向量化
    index_llm_mode: str = "auto"
    # 模型连续失败时，索引自动退回规则切分/规则标注，不整本卡死
    pipeline_fallback_to_rules: bool = True
    # 没有可用大模型时关掉自动蒸馏，避免每本书 ready 后反复失败
    auto_distill_enabled: bool = False
    index_worker_poll_seconds: float = Field(default=5.0, ge=0.5, le=60)
    index_worker_heartbeat_seconds: float = Field(default=30.0, ge=5, le=300)
    index_worker_lease_seconds: int = Field(default=180, ge=30, le=3600)
    index_job_max_attempts: int = Field(default=3, ge=1, le=10)
    index_job_retry_backoff_seconds: int = Field(default=30, ge=1, le=600)
    index_job_retry_max_seconds: int = Field(default=900, ge=30, le=7200)
    log_level: str = "INFO"

    @field_validator(
        "book_source_dir",
        "data_books_dir",
        "data_converted_dir",
        mode="after",
    )
    @classmethod
    def resolve_path(cls, value: Path) -> Path:
        return value.expanduser().resolve()

    @property
    def allowed_roots(self) -> tuple[Path, ...]:
        roots = [
            Path(item.strip()).expanduser().resolve()
            for item in self.allowed_source_roots.split(",")
            if item.strip()
        ]
        return tuple(roots)

    def postgres_url(self, *, test: bool = False) -> str:
        database = self.postgres_test_db if test else self.postgres_db
        password = self.postgres_password.get_secret_value()
        return (
            f"postgresql+psycopg://{self.postgres_user}:{password}"
            f"@{self.postgres_host}:{self.postgres_port}/{database}"
        )


def read_runtime_provider() -> str | None:
    """面板开关：runtime/provider.json 的 llm_provider（local / api）。"""
    try:
        data = json.loads(RUNTIME_SWITCH_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - 文件不存在或损坏时退回 .env
        return None
    value = str(data.get("llm_provider") or "").strip().lower()
    return value if value in {"local", "api"} else None


def read_runtime_dual_lane() -> bool | None:
    """面板模式开关：runtime/provider.json 的 adaptive_dual_lane_enabled（true / false）。"""
    try:
        data = json.loads(RUNTIME_SWITCH_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - 文件不存在或损坏时退回 .env
        return None
    if not isinstance(data, dict) or "adaptive_dual_lane_enabled" not in data:
        return None
    value = data.get("adaptive_dual_lane_enabled")
    if isinstance(value, bool):
        return value
    norm = str(value or "").strip().lower()
    if norm in {"1", "true", "yes", "on"}:
        return True
    if norm in {"0", "false", "no", "off"}:
        return False
    return None


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    settings = Settings()
    updates: dict[str, object] = {}
    override = read_runtime_provider()
    if override and override != settings.llm_provider:
        updates["llm_provider"] = override
    dual_override = read_runtime_dual_lane()
    if dual_override is not None and dual_override != settings.adaptive_dual_lane_enabled:
        updates["adaptive_dual_lane_enabled"] = dual_override
    return settings.model_copy(update=updates) if updates else settings
