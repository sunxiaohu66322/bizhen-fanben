"""一键整条链：索引 → 长篇分析（含大纲/细纲）→ 人物卡 → 复写 → 成书。

- 每个阶段都可单独重跑；任一步失败只记在该步，不把整本卡死。
- 状态落 `longform_pipelines.steps`（JSONB），页面按步显示。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any

from sqlalchemy import text

from app.db.longform_repo import LongformRepo
from app.services import run_log

logger = logging.getLogger(__name__)

STAGES = (
    ("index", "索引"),
    ("analysis", "长篇分析"),
    ("outline", "大纲"),
    ("beats", "细纲"),
    ("cards", "人物卡"),
    ("pack", "复写包"),
    ("export", "拆书资产"),
)

_LOCK = threading.Lock()
_RUNNING: set[int] = set()
_RUNNING_BOOKS: set[int] = set()

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS longform_pipelines (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    book_id BIGINT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'pending',
    stage TEXT NOT NULL DEFAULT 'index',
    run_id BIGINT,
    steps JSONB NOT NULL DEFAULT '{}'::jsonb,
    options JSONB NOT NULL DEFAULT '{}'::jsonb,
    error TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_longform_pipelines_book
    ON longform_pipelines (book_id, created_at DESC);
"""


class ChainService:
    def __init__(self, *, repository: Any, settings: Any) -> None:
        self.repository = repository
        self.engine = repository.engine
        self.settings = settings

    # ---------------------------------------------------------------- 存储
    def ensure_table(self) -> None:
        with self.engine.begin() as connection:
            connection.execute(text(SCHEMA_SQL))

    def create(self, book_id: int, options: dict[str, Any] | None = None) -> int:
        self.ensure_table()
        with self.engine.begin() as connection:
            row = connection.execute(
                text(
                    "insert into longform_pipelines (book_id, status, stage, steps, options) "
                    "values (:book_id, 'running', 'index', cast(:steps as jsonb), cast(:options as jsonb)) "
                    "returning id"
                ),
                {
                    "book_id": book_id,
                    "steps": json.dumps({key: "pending" for key, _ in STAGES}),
                    "options": json.dumps(options or {}),
                },
            ).scalar_one()
        return int(row)

    def _ensure(self) -> None:
        """查询前确保表存在：迁移没跑过也不会 503。"""

        if getattr(self, '_ready', False):
            return
        self.ensure_table()
        self._ready = True

    def get(self, pipeline_id: int) -> dict[str, Any] | None:
        self._ensure()
        with self.engine.connect() as connection:
            row = connection.execute(
                text("select * from longform_pipelines where id = :id"), {"id": pipeline_id},
            ).mappings().first()
        return dict(row) if row else None

    def latest(self, book_id: int) -> dict[str, Any] | None:
        self._ensure()
        with self.engine.connect() as connection:
            row = connection.execute(
                text("select * from longform_pipelines where book_id = :b order by id desc limit 1"),
                {"b": book_id},
            ).mappings().first()
        return dict(row) if row else None

    def mark(self, pipeline_id: int, *, stage: str | None = None, status: str | None = None,
             step: str | None = None, value: str | None = None, error: str | None = None,
             run_id: int | None = None, finished: bool = False) -> dict[str, Any]:
        current = self.get(pipeline_id) or {}
        steps = current.get("steps") or {}
        if isinstance(steps, str):
            try:
                steps = json.loads(steps)
            except json.JSONDecodeError:
                steps = {}
        if step and value:
            steps[step] = value
        pieces = ["updated_at = now()", "steps = cast(:steps as jsonb)"]
        params: dict[str, Any] = {"id": pipeline_id,
                                  "steps": json.dumps(steps, ensure_ascii=False)}
        if stage:
            pieces.append("stage = :stage")
            params["stage"] = stage
        if status:
            pieces.append("status = :status")
            params["status"] = status
        if error is not None:
            pieces.append("error = :error")
            params["error"] = error[:2000]
        if run_id is not None:
            pieces.append("run_id = :run_id")
            params["run_id"] = run_id
        if finished:
            pieces.append("finished_at = now()")
        with self.engine.begin() as connection:
            connection.execute(
                text(f"update longform_pipelines set {', '.join(pieces)} where id = :id"), params,
            )
        result = self.get(pipeline_id) or {}
        result["steps"] = steps
        run_log.log_event(
            "info" if value in (None, "done") else "warn",
            f"一键流程 · {step or stage or status} → {value or status or stage}",
            book_id=int(result.get("book_id") or 0),
        )
        return result

    # ---------------------------------------------------------------- 执行
    def latest_running(self, book_id: int) -> dict[str, Any] | None:
        """这本书是否已经有流程在跑（库里状态 running）。防止重复点击开两条线。"""

        self._ensure()
        with self.engine.connect() as connection:
            row = connection.execute(
                text("select * from longform_pipelines where book_id = :b and status = 'running' "
                     "order by id desc limit 1"),
                {"b": book_id},
            ).mappings().first()
        return dict(row) if row else None

    def recover_interrupted(self) -> int:
        """进程启动时把上次没跑完的流程标成 interrupted，点「一键补齐」可继续。"""

        self._ensure()
        with self.engine.begin() as connection:
            count = connection.execute(
                text("update longform_pipelines set status = 'failed', finished_at = now(), "
                     "error = coalesce(nullif(error, ''), '服务重启中断，点「一键补齐」继续') "
                     "where status = 'running'")
            ).rowcount
        return int(count or 0)

    def start(self, pipeline_id: int) -> bool:
        pipe = self.get(pipeline_id) or {}
        book_id = int(pipe.get("book_id") or 0)
        with _LOCK:
            if pipeline_id in _RUNNING:
                return False
            if book_id and book_id in _RUNNING_BOOKS:
                return False
            _RUNNING.add(pipeline_id)
            if book_id:
                _RUNNING_BOOKS.add(book_id)
        thread = threading.Thread(target=self._guard, args=(pipeline_id, book_id),
                                  name=f"chain-{pipeline_id}", daemon=True)
        thread.start()
        return True

    def _guard(self, pipeline_id: int, book_id: int = 0) -> None:
        try:
            self._execute(pipeline_id)
        except Exception as exc:  # noqa: BLE001
            logger.exception("longform_chain_failed", extra={"pipeline_id": pipeline_id})
            self.mark(pipeline_id, status="failed", error=str(exc)[:2000], finished=True)
        finally:
            with _LOCK:
                _RUNNING.discard(pipeline_id)
                if book_id:
                    _RUNNING_BOOKS.discard(book_id)

    def _llm(self):
        from app.api.routes.longform import build_longform_client

        return build_longform_client(self.settings)

    def _pipeline_active(self, pipeline_id: int) -> bool:
        """用户点了「停止」会把 pipeline 标成 failed；后面的步骤见到就收手。"""

        with self.engine.connect() as connection:
            status = connection.execute(
                text("select status from longform_pipelines where id = :id"), {"id": pipeline_id}
            ).scalar()
        return str(status or "") == "running"

    def _ensure_indexed(self, pipeline_id: int, book_id: int) -> bool:
        book = self.repository.get_book(book_id) or {}
        with self.engine.connect() as connection:
            chapters = connection.execute(
                text("select count(*) from chapters where book_id = :b"), {"b": book_id},
            ).scalar_one()
        if int(chapters or 0) > 0:
            self.mark(pipeline_id, step="index", value="done")
            return True
        self.mark(pipeline_id, stage="index", step="index", value="running")
        # 轻量章节切分：只切章写 chapters 表（规则、秒级、不调模型）。
        # 长篇分析/大纲/细纲只读 chapters 与原文；LLM 场景索引/向量只服务检索，这里不需要。
        from app.services.longform.chapter_prep import ensure_chapters

        called = ensure_chapters(self.engine, book)
        if called <= 0:
            # 兜底：极端情况下（没有可用原文路径）才回退到完整索引
            from app.services.indexer import Indexer

            indexer = Indexer.from_settings(self.repository, settings=self.settings)
            try:
                indexer.run(book_id)
            finally:
                indexer.close()
        with self.engine.connect() as connection:
            chapters = connection.execute(
                text("select count(*) from chapters where book_id = :b"), {"b": book_id},
            ).scalar_one()
        self.mark(pipeline_id, step="index", value="done" if int(chapters or 0) else "failed")
        return int(chapters or 0) > 0

    def _analysis(self, pipeline_id: int, book_id: int) -> int | None:
        from app.services.longform import pipeline as lf_pipeline

        repo = LongformRepo(self.engine)
        book = self.repository.get_book(book_id) or {}
        source_hash = str(book.get("source_sha256") or "")
        with self.engine.connect() as connection:
            chapters_now = int(connection.execute(
                text("select count(*) from chapters where book_id = :b"), {"b": book_id},
            ).scalar_one() or 0)
        latest = repo.latest_run(book_id)
        client = self._llm()
        run_id: int | None = None
        try:
            pipeline = lf_pipeline.LongformPipeline(
                engine=self.engine, settings=self.settings, llm_client=client, repo=repo,
            )
            reusable = None
            if latest is not None:
                stats = latest.get("stats") or {}
                if isinstance(stats, str):
                    try:
                        stats = json.loads(stats)
                    except ValueError:
                        stats = {}
                same_source = str(latest.get("source_hash") or "") == source_hash
                same_prompt = str(latest.get("prompt_version") or "") == lf_pipeline.PROMPT_VERSION
                same_chapters = int(stats.get("chapter_count") or 0) == chapters_now
                status = str(latest.get("status") or "")
                coverage = float(latest.get("coverage") or 0)
                live_running = status == "running" and lf_pipeline.is_running(int(latest.get("id") or 0))
                resumable = status == "paused" or (status == "running" and not live_running)
                if same_source and same_prompt and same_chapters and (
                    (status == "completed" and coverage >= 0.999) or resumable
                ):
                    reusable = latest
            if reusable is not None:
                run_id = int(reusable["id"])
                self.mark(pipeline_id, run_id=run_id)
                if str(reusable.get("status")) == "completed":
                    self.mark(pipeline_id, step="analysis", value="done")
                    run_log.log_event("info", f"长篇分析已完成，复用 run #{run_id}（不重复调模型）",
                                      book_id=book_id, run_id=run_id)
                    return run_id
                self.mark(pipeline_id, stage="analysis", step="analysis", value="running")
                repo.set_status(run_id, "running", stage="map", error="")
                run_log.log_event("info", f"续跑未完成的长篇分析 run #{run_id}", book_id=book_id, run_id=run_id)
                pipeline.run(run_id)
            else:
                self.mark(pipeline_id, stage="analysis", step="analysis", value="running")
                run_id = repo.create_run(
                    book_id=book_id,
                    version=int(book.get("current_version") or 1),
                    source_hash=source_hash,
                    source_path=str(book.get("source_path") or ""),
                    line_source="source_file",
                    model=str(pipeline.summary.get("model_alias") or self.settings.llm_model),
                    model_fingerprint=pipeline.fingerprint,
                    prompt_version=lf_pipeline.PROMPT_VERSION,
                    ctx_size=int(pipeline.n_ctx or 0),
                    max_input_tokens=int(getattr(self.settings, "longan_max_input_tokens", 6000)),
                    max_output_tokens=int(getattr(self.settings, "longan_max_output_tokens", 4000)),
                    safety_margin=float(getattr(self.settings, "longan_safety_margin", 0.15)),
                    temperature=float(getattr(self.settings, "longan_temperature", 0.2)),
                )
                self.mark(pipeline_id, run_id=run_id)
                pipeline.run(run_id)  # 内部含 l1 → l2 → l3 → 大纲 → 前 N 章细纲
        finally:
            client.close()
        run = repo.get_run(run_id) or {}
        ok = str(run.get("status")) == "completed"
        self.mark(pipeline_id, step="analysis", value="done" if ok else "failed",
                  error="" if ok else str(run.get("error") or run.get("status"))[:800])
        return run_id if ok else None

    def _run_dir(self, run_id: int):
        from pathlib import Path

        return Path(str(self.settings.data_converted_dir)) / "longform" / f"run-{run_id}"

    def _outline_and_beats(self, pipeline_id: int, run_id: int, *, all_beats: bool) -> None:
        from app.services.longform import outline_service as osvc
        from app.services.longform import pipeline as lf_pipeline

        client = self._llm()
        try:
            pipeline = lf_pipeline.LongformPipeline(
                engine=self.engine, settings=self.settings, llm_client=client,
                repo=LongformRepo(self.engine),
            )
            service = osvc.OutlineService(repo=pipeline.repo, pipeline=pipeline)
            if not self._pipeline_active(pipeline_id):
                return
            status = service.status(run_id)
            outline_info = status.get("outline") or {}
            outline_ok = bool(outline_info.get("exists")) and not bool(outline_info.get("degraded"))
            if not outline_ok:
                self.mark(pipeline_id, stage="outline", step="outline", value="running")
                service.build_outline(run_id)
                self.mark(pipeline_id, step="outline", value="done")
            else:
                self.mark(pipeline_id, step="outline", value="done")

            chapters, _missing = service.chapters(run_id)
            beats_dir = self._run_dir(run_id) / "beats"
            need_beats: list[int] = []
            for item in chapters:
                number = int(item.get("chapter") or 0)
                if number <= 0:
                    continue
                path = beats_dir / f"第{number:04d}章.json"
                ok_file = False
                if path.is_file():
                    try:
                        payload = json.loads(path.read_text("utf-8"))
                        ok_file = not bool(payload.get("degraded"))
                    except (OSError, ValueError):
                        ok_file = False
                if not ok_file:
                    need_beats.append(number)
            cap = int(getattr(self.settings, "chain_max_beats", 50) or 50)
            if len(need_beats) > cap:
                pipe_info = self.get(pipeline_id) or {}
                run_log.log_event(
                    "info",
                    f"待补细纲 {len(need_beats)} 章，本次先补前 {cap} 章（剩下的再点一次「一键补齐」继续）",
                    book_id=int(pipe_info.get("book_id") or 0) or None,
                    run_id=run_id,
                )
                need_beats = need_beats[:cap]
            if need_beats and self._pipeline_active(pipeline_id):
                self.mark(pipeline_id, stage="beats", step="beats", value="running")
                for number in need_beats:
                    if not self._pipeline_active(pipeline_id):
                        return
                    service.build_beats(run_id, chapters_filter=[number])
            if self._pipeline_active(pipeline_id):
                self.mark(pipeline_id, step="beats", value="done")
        finally:
            client.close()

    def _execute(self, pipeline_id: int) -> None:
        pipeline = self.get(pipeline_id) or {}
        book_id = int(pipeline["book_id"])
        options = pipeline.get("options") or {}
        if isinstance(options, str):
            try:
                options = json.loads(options)
            except json.JSONDecodeError:
                options = {}

        if not self._ensure_indexed(pipeline_id, book_id):
            self.mark(pipeline_id, status="failed", error="索引未产出章节", finished=True)
            return
        run_id = self._analysis(pipeline_id, book_id)
        if not run_id:
            self.mark(pipeline_id, status="failed", finished=True)
            return
        try:
            self._outline_and_beats(pipeline_id, run_id,
                                    all_beats=bool(options.get("all_beats", True)))
        except Exception as exc:  # noqa: BLE001
            logger.warning("chain outline/beats failed", extra={"error": str(exc)[:200]})
            self.mark(pipeline_id, step="outline" if not (self._run_dir(run_id) / "outline.md").is_file() else "beats",
                      value="failed", error=str(exc)[:600])

        if not self._pipeline_active(pipeline_id):
            return

        # ---- 人物卡：已有就跳过，只补缺的
        if options.get("cards", True):
            cards_path = self._run_dir(run_id) / "cards" / "cards.json"
            existing_cards = 0
            if cards_path.is_file():
                try:
                    existing_cards = len((json.loads(cards_path.read_text("utf-8")) or {}).get("cards") or [])
                except (OSError, ValueError):
                    existing_cards = 0
            if existing_cards > 0:
                self.mark(pipeline_id, step="cards", value="done")
            else:
                self.mark(pipeline_id, stage="cards", step="cards", value="running")
                try:
                    self._cards(pipeline_id, run_id, limit=int(options.get("cards_limit", 8) or 8))
                    self.mark(pipeline_id, step="cards", value="done")
                except Exception as exc:  # noqa: BLE001
                    logger.warning("chain cards failed", extra={"error": str(exc)[:200]})
                    self.mark(pipeline_id, step="cards", value="failed", error=str(exc)[:600])

        if not self._pipeline_active(pipeline_id):
            return

        # ---- 复写包：已有就跳过
        pack_path = self._run_dir(run_id) / "rewrite-pack.json"
        if pack_path.is_file() and pack_path.stat().st_size > 100:
            self.mark(pipeline_id, step="pack", value="done")
        else:
            self.mark(pipeline_id, stage="pack", step="pack", value="running")
            try:
                self._rewrite_pack(run_id)
                self.mark(pipeline_id, step="pack", value="done")
            except Exception as exc:  # noqa: BLE001
                logger.warning("chain pack failed", extra={"error": str(exc)[:200]})
                self.mark(pipeline_id, step="pack", value="failed", error=str(exc)[:600])

        if not self._pipeline_active(pipeline_id):
            return

        # ---- 拆书资产（文风/方法）：已有就跳过，供 YXH 导入
        self.mark(pipeline_id, stage="export", step="export", value="running")
        try:
            self._ensure_export(pipeline_id, run_id)
            if self._pipeline_active(pipeline_id):
                self.mark(pipeline_id, step="export", value="done")
        except Exception as exc:  # noqa: BLE001
            logger.warning("chain export failed", extra={"error": str(exc)[:200]})
            self.mark(pipeline_id, step="export", value="failed", error=str(exc)[:600])

        if not self._pipeline_active(pipeline_id):
            return
        self.mark(pipeline_id, status="completed", stage="done", finished=True)
        run_log.log_event("info", "一键补齐完成（索引 + 分析 + 大纲 + 细纲 + 人物卡 + 复写包 + 拆书资产）",
                          book_id=book_id, run_id=run_id)

    # ---------------------------------------------------------------- 子步骤
    def _cards(self, pipeline_id: int, run_id: int, *, limit: int) -> None:
        """同步跑人物卡：直接调用服务层，生成完再返回。"""

        from app.api.routes.longform import build_longform_client
        from app.api.routes.longform_cards import _card_candidates, _load_cards, _save_cards
        from app.services.longform import schema as lf_schema
        from app.services.longform import pipeline as lf_pipeline
        from app.services.longform import outline_service as osvc
        from app.prompts.longform import current as prompts

        client = self._llm()
        try:
            pipeline = lf_pipeline.LongformPipeline(
                engine=self.engine, settings=self.settings, llm_client=client,
                repo=LongformRepo(self.engine),
            )
            service = osvc.OutlineService(repo=pipeline.repo, pipeline=pipeline)
            candidates = _card_candidates(service, run_id)[:limit]
            if not candidates:
                return
            l3 = ((pipeline.repo.get_run(run_id) or {}).get("stats") or {}).get("l3") or {}
            style_hint = "；".join(str(x.get("finding") or "") for x in (l3.get("style") or [])[:3])[:200]
            made = []
            for item in candidates:
                if not self._pipeline_active(pipeline_id):
                    return
                profile = {"name": item["name"], "role": item["role"],
                           "identity": item["identity"], "motive": item["motive"],
                           "chapters": item["chapters"]}
                user = prompts.CARD_USER_TEMPLATE.format(
                    structure=prompts.CARD_STRUCTURE,
                    style_hint=style_hint,
                    outline_role=f"{item['role'] or '角色'}（第 "
                                 f"{'、'.join(map(str, item['chapters'][:12]))} 章出场）",
                    profile=__import__("json").dumps(profile, ensure_ascii=False),
                    quotes="\n".join(f"- {q}" for q in item["quotes"]) or "（无）",
                )
                try:
                    text_value = pipeline.render_text(
                        system=prompts.CARD_SYSTEM, user=user,
                        max_tokens=pipeline._max_out_for(pipeline._budget(
                            pipeline.repo.get_run(run_id) or {}), 3000, cap=6000),
                        temperature=0.3, kind="card",
                    )
                    card = lf_schema.normalize_card(
                        text_value, name=item["name"], role=item["role"] or "",
                        identity=item["identity"] or "")
                except Exception as exc:  # noqa: BLE001 - 单张失败走兜底
                    fallback = lf_schema.card_from_profile(profile)
                    fallback["error"] = str(exc)[:200]
                    card = fallback
                made.append(card)
                self.mark(pipeline_id, step="cards", value="running",
                          error=f"{len(made)}/{len(candidates)}")
            merged = {c["name"]: c for c in _load_cards(self.settings, run_id)}
            merged.update({c["name"]: c for c in made})
            _save_cards(self.settings, run_id, {
                "schemaVersion": 1, "runId": run_id,
                "bookTitle": (self.repository.get_book(int(
                    (self.get(pipeline_id) or {}).get("book_id") or 0)) or {}).get("title") or "",
                "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "cards": list(merged.values()),
            })
        finally:
            client.close()

    def _rewrite_pack(self, run_id: int) -> None:
        from app.api.routes.longform import build_longform_client
        from app.services.longform import outline_service as osvc
        from app.services.longform import pipeline as lf_pipeline

        client = self._llm()
        try:
            pipeline = lf_pipeline.LongformPipeline(
                engine=self.engine, settings=self.settings, llm_client=client,
                repo=LongformRepo(self.engine),
            )
            osvc.OutlineService(repo=pipeline.repo, pipeline=pipeline).build_rewrite_pack(run_id)
        finally:
            client.close()

    def _ensure_export(self, pipeline_id: int, run_id: int) -> None:
        """拆书资产（style-analysis / method-assets）已存在则跳过，否则触发并等它写完。"""

        from app.api.routes.longform import export_ytx

        run_dir = self._run_dir(run_id)
        if (run_dir / "style-analysis.json").is_file() and (run_dir / "method-assets.json").is_file():
            return
        if not self._pipeline_active(pipeline_id):
            return
        export_ytx(run_id, repository=self.repository, settings=self.settings)
        repo = LongformRepo(self.engine)
        deadline = time.time() + 3600
        while time.time() < deadline:
            if not self._pipeline_active(pipeline_id):
                return
            time.sleep(3)
            run = repo.get_run(run_id) or {}
            stats = run.get("stats") or {}
            if isinstance(stats, str):
                try:
                    stats = json.loads(stats)
                except ValueError:
                    stats = {}
            exported = stats.get("export") or {}
            status = str(exported.get("status") or "")
            if status == "completed" and (run_dir / "style-analysis.json").is_file():
                return
            if status == "failed":
                raise RuntimeError(str(exported.get("error") or "拆书资产导出失败"))
            time.sleep(3)
        raise RuntimeError("拆书资产导出超时")