"""新增：进度日志（run_logs.stage=adaptive）与模型用量（真实 usage + 回退估算）单测。"""

from __future__ import annotations

import unittest
from typing import Any

from tests.adaptive_test_support import (
    FakeLLM,
    create_task,
    resolve_cfg,
    seed_book,
)

from app.services import run_log
from app.services.adaptive import runner
from app.services.adaptive.llm import AdaptiveLLM
from tests.fake_adaptive_store import FakeStore


class _EngineStub:
    """记录 run_log.log_event 写入的假引擎（不依赖 PostgreSQL）。"""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def begin(self) -> Any:
        engine = self

        class _Ctx:
            def __enter__(self) -> "_Ctx":
                return self

            def __exit__(self, *exc: Any) -> bool:
                return False

            def execute(self, statement: Any, params: dict[str, Any]) -> None:
                engine.rows.append(dict(params))

        return _Ctx()


class _ClientStub:
    """模拟客户端：按给定 usage 返回 JSON。"""

    def __init__(self, usage: dict[str, Any] | None = None) -> None:
        self.last_usage = usage
        self.calls = 0

    def request_json_with_options(self, **kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        return {"ok": True}

    def close(self) -> None:
        pass


class _Settings:
    llm_model = "test-model"
    llm_timeout_seconds = 60.0
    llm_anthropic_context_window = 0
    llm_big_ctx = 16384
    llm_provider = "local"


class ProgressLogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.prev_engine = run_log._ENGINE
        self.engine = _EngineStub()
        run_log.bind_engine(self.engine)

    def tearDown(self) -> None:
        run_log.bind_engine(self.prev_engine)

    def test_progress_writes_stage_and_task_id(self) -> None:
        run_log.progress("adaptive", "[STYLE_SAMPLE] 进度 1/5",
                         book_id=7, task_id="t-1", chapters_done=1, chapters_total=5)
        self.assertEqual(len(self.engine.rows), 1)
        row = self.engine.rows[0]
        self.assertEqual(row["stage"], "adaptive")
        self.assertEqual(row["book_id"], 7)
        self.assertIn("t-1", row["detail"])
        self.assertIn("chapters_done", row["detail"])

    def test_llm_record_writes_usage_log(self) -> None:
        store = FakeStore()
        client = _ClientStub({"prompt_tokens": 123, "completion_tokens": 45})
        llm = AdaptiveLLM(store=store, settings=_Settings(), client=client,
                          book_id=3, task_id="task-9", task_type="STYLE_SAMPLE")
        llm.ask_json("STYLE_SAMPLE_ANALYSIS", variables={
            "chapter_id": "c1", "chapter_number": 1, "chapter_title": "x",
            "line_start": 1, "line_end": 2, "stats": "s", "body": "b",
        }, cacheable=False)
        self.assertEqual(len(store.llm_calls), 1)
        call = store.llm_calls[0]
        self.assertEqual(call["input_tokens"], 123)
        self.assertEqual(call["output_tokens"], 45)
        self.assertEqual(len(self.engine.rows), 1)
        self.assertIn("STYLE_SAMPLE_ANALYSIS", self.engine.rows[0]["detail"])
        self.assertIn("45", self.engine.rows[0]["detail"])

    def test_llm_without_usage_falls_back_to_estimate(self) -> None:
        store = FakeStore()
        client = _ClientStub(None)
        llm = AdaptiveLLM(store=store, settings=_Settings(), client=client,
                          book_id=3, task_id="task-9")
        llm.ask_json("GLOBAL_OUTLINE", variables={
            "genre_hint": "x", "total_chapters": 1, "stages": "s", "characters": "c", "world_rules": "r",
        }, cacheable=False)
        call = store.llm_calls[0]
        self.assertGreater(call["input_tokens"], 0)
        self.assertGreater(call["output_tokens"], 0)

    def test_runner_task_start_and_complete_logged(self) -> None:
        store = FakeStore()
        snapshot, _ = seed_book(store)
        store.add_book(1)
        snapshot, _ = seed_book(store)
        task = create_task(store, 1, int(snapshot["id"]), "STYLE_SAMPLE", payload={})
        llm = FakeLLM()
        outcome = runner.execute_task(
            store, _Settings(), str(task["task_id"]), llm_client=llm,
        )
        self.assertEqual(outcome["status"], "completed")
        messages = [r["message"] for r in self.engine.rows]
        self.assertTrue(any("任务开始" in m for m in messages), messages)
        self.assertTrue(any("任务完成" in m for m in messages), messages)
        detail = " ".join(str(r["detail"]) for r in self.engine.rows)
        self.assertIn("STYLE_SAMPLE", detail)


if __name__ == "__main__":
    unittest.main()
