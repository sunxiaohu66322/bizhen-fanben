"""双模型分派（API 车道 / 本地小模型车道）单元测试：路由、回退、优先级与并发。"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.services.adaptive import llm as llm_mod
from app.services.adaptive import modes, runner
from tests.adaptive_test_support import FakeLLM, SAMPLE_TEXT
from tests.fake_adaptive_store import FakeStore


class _Settings:
    def __init__(self, **kw):
        self.__dict__.update(kw)

    def model_copy(self, update=None):
        data = dict(self.__dict__)
        data.update(update or {})
        return _Settings(**data)


class _StubClient:
    def __init__(self, model, fail=False):
        self.model = model
        self.fail = fail
        self.calls = 0
        self.last_usage = None

    def request_json_with_options(self, *, system_prompt, user_prompt, options=None):
        self.calls += 1
        if self.fail:
            raise ValueError("small failed")
        return {"ok": True, "model": self.model}


class DualLaneRoutingTests(unittest.TestCase):
    def _settings(self, **kw):
        base = dict(
            adaptive_dual_lane_enabled=True, llm_provider="api",
            llm_anthropic_model="api-model", llm_model="local-model",
            llm_small_model="small-model", llm_task_routes="",
            llm_small_base_url="http://x/v1", llm_small_ctx=16384,
            llm_small_timeout_seconds=600.0, llm_timeout_seconds=600.0,
            llm_big_ctx=16384, llm_anthropic_context_window=1000000,
            llm_stage_small_enabled=False, llm_fallback_base_url="",
            llm_api_key="", llm_small_api_key="",
        )
        base.update(kw)
        return _Settings(**base)

    def _llm(self, settings):
        return llm_mod.AdaptiveLLM(
            store=FakeStore(), settings=settings, client=None, book_id=1,
            task_id="t", task_type="STYLE_SAMPLE", config=modes.resolve_config(),
        )

    def test_route_table_defaults_and_overrides(self) -> None:
        self.assertEqual(runner.task_lane("STYLE_SAMPLE"), "small")
        self.assertEqual(runner.task_lane("CHARACTER_UPDATE"), "small")
        self.assertEqual(runner.task_lane("CONTENT_INDEX"), "small")
        self.assertEqual(runner.task_lane("ADULT_SCENE_PREFETCH"), "small")
        self.assertEqual(runner.task_lane("GLOBAL_OUTLINE"), "small")
        self.assertEqual(runner.task_lane("ADULT_SCENE"), "small")
        a = self._llm(self._settings())
        for tid in ("ADULT_SCENE_DETECT", "STYLE_SAMPLE_ANALYSIS",
                    "CHARACTER_INCREMENTAL_UPDATE", "CONTENT_METADATA_CLASSIFICATION",
                    "ADULT_SCENE_ANALYZE", "GLOBAL_OUTLINE", "XINGXI_ANALYSIS",
                    "PLOT_SKIM_EXTRACTION", "CHAPTER_OUTLINE_BRIEF"):
            self.assertEqual(a.route_for(tid), "small", tid)
        off = self._llm(self._settings(adaptive_dual_lane_enabled=False))
        self.assertEqual(off.route_for("ADULT_SCENE_DETECT"), "primary")
        ov = self._llm(self._settings(llm_task_routes='{"STYLE_SAMPLE_ANALYSIS":"primary","ADULT_SCENE_ANALYZE":"small"}'))
        self.assertEqual(ov.route_for("STYLE_SAMPLE_ANALYSIS"), "primary")
        self.assertEqual(ov.route_for("ADULT_SCENE_ANALYZE"), "small")

    def test_ask_json_uses_small_and_falls_back_to_primary(self) -> None:
        a = self._llm(self._settings())
        primary = _StubClient("primary-model")
        small = _StubClient("small-model")
        a._build_client = lambda route: {"primary": primary, "small": small, "local": primary}[route]
        fake_rendered = {"entry": {"version": "v", "schema_version": "1", "max_output_tokens": [100, 500]},
                         "system": "sys", "user": "user"}
        with patch.object(llm_mod.prompt_library, "render", return_value=fake_rendered):
            out = a.ask_json("STYLE_SAMPLE_ANALYSIS", variables={}, cacheable=False)
        self.assertEqual(out["model"], "small-model")
        self.assertEqual((small.calls, primary.calls), (1, 0))

        b = self._llm(self._settings())
        primary2 = _StubClient("primary-model")
        small2 = _StubClient("small-model", fail=True)
        b._build_client = lambda route: {"primary": primary2, "small": small2, "local": primary2}[route]
        with patch.object(llm_mod.prompt_library, "render", return_value=fake_rendered):
            out2 = b.ask_json("ADULT_SCENE_DETECT", variables={}, cacheable=False)
        self.assertEqual(out2["model"], "primary-model")
        self.assertGreaterEqual(small2.calls, 1)
        self.assertEqual(primary2.calls, 1)


class DualLaneRunnerTests(unittest.TestCase):
    def test_lane_priority_catalog(self) -> None:
        api = sorted([t for t in runner.TASK_TYPES if t not in ("PIPELINE",) and runner.task_lane(t) == "api"],
                     key=lambda t: -runner.task_priority(t))
        self.assertEqual(api, ["PREPROCESS"])
        self.assertIn("GLOBAL_OUTLINE", runner.SMALL_LANE_STEPS)
        self.assertIn("ADULT_SCENE", runner.SMALL_LANE_STEPS)
        self.assertIn("PLOT_SKIM", runner.SMALL_LANE_STEPS)
        self.assertGreater(runner.task_priority("STYLE_SAMPLE"), runner.task_priority("PLOT_SKIM"))
        self.assertGreater(runner.task_priority("PLOT_SKIM"), runner.task_priority("CHARACTER_UPDATE"))
        self.assertIn("PREPROCESS", runner.STEP_DEPENDS["STYLE_SAMPLE"])

    def test_dual_lane_pipeline_completes_with_both_lanes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "book.txt"
            source.write_text(SAMPLE_TEXT, encoding="utf-8")
            store = FakeStore()
            store.add_book(1, title="双轨测试", source_path=str(source))
            settings = SimpleNamespace(adaptive_dual_lane_enabled=True, data_converted_dir=tmp,
                                       llm_model="fake")
            adapt = runner.AdaptiveRunner(store, settings)
            calls: list[tuple[str, float, float]] = []
            lock = __import__("threading").Lock()

            class _FakeAdaptiveLLM:
                def __init__(self, **kwargs):
                    self.fake = FakeLLM()
                    self.task_type = str(kwargs.get("task_type") or "")

                def ask_json(self, task_id, **kwargs):
                    t0 = time.monotonic()
                    time.sleep(0.35)
                    try:
                        return self.fake.ask_json(task_id, **kwargs)
                    finally:
                        with lock:
                            calls.append((self.task_type, t0, time.monotonic()))

                def close(self):
                    return None

            with patch.object(runner, "AdaptiveLLM", _FakeAdaptiveLLM):
                submitted = adapt.enqueue_pipeline(
                    1, steps=["PREPROCESS", "STYLE_SAMPLE", "PLOT_SKIM",
                              "CHARACTER_UPDATE", "OUTLINE_RANGE"], ranges=[[1, 2]],
                )
                parent_id = submitted["pipeline_task_id"]
                deadline = time.time() + 25
                parent = {}
                while time.time() < deadline:
                    parent = store.get_task(parent_id) or {}
                    if parent.get("status") in ("completed", "failed", "cancelled"):
                        break
                    time.sleep(0.35)
            self.assertEqual(parent.get("status"), "completed", parent)
            types = {c[0] for c in calls}
            self.assertTrue({"STYLE_SAMPLE", "PLOT_SKIM", "CHARACTER_UPDATE", "OUTLINE_RANGE"} <= types, types)
            span = {}
            for tt, t0, t1 in calls:
                s, e = span.get(tt, (t0, t1))
                span[tt] = (min(s, t0), max(e, t1))
            # 双车道并发：small 车道在两处都与 api 车道有重叠
            self.assertLess(span["STYLE_SAMPLE"][0], span["PLOT_SKIM"][1])
            self.assertLess(span["PLOT_SKIM"][0], span["STYLE_SAMPLE"][1])


class GemmaFirstStealPolicyTests(unittest.TestCase):
    """本地优先：Gemma 空闲时不抢；本地忙时 API 才补位。"""

    def test_api_steals_only_when_local_busy(self) -> None:
        import threading

        store = FakeStore()
        store.add_book(1, title="本地优先", source_path="x")
        settings = SimpleNamespace(adaptive_dual_lane_enabled=True,
                                   llm_small_base_url="", data_converted_dir="")
        adapt = runner.AdaptiveRunner(store, settings)
        task = store.create_task(book_id=1, snapshot_id=None, task_type="STYLE_SAMPLE",
                                 priority=runner.task_priority("STYLE_SAMPLE"),
                                 meta={"payload": {}})
        adapt._queues[1] = [{"task_id": task["task_id"], "task_type": "STYLE_SAMPLE",
                             "pipeline_task_id": None, "payload": {}}]
        stop = threading.Event()
        fake_small = threading.Thread(target=stop.wait, args=(10,), daemon=True)
        fake_small.start()
        adapt._lane_workers[(1, "small")] = fake_small
        picked = []

        def fake_run(book_id, job, lane=""):
            picked.append((lane, job["task_type"]))
            store.update_task(job["task_id"], status="completed", finished=True)
            return "completed"

        adapt._run_job = fake_run
        api_thread = threading.Thread(target=adapt._lane_worker, args=(1, "api"), daemon=True)
        api_thread.start()
        time.sleep(1.0)
        self.assertEqual(picked, [], "本地空闲时 API 不该抢 Gemma 的任务")
        adapt._small_active = 1   # 本地在跑别的任务
        api_thread.join(timeout=3)
        stop.set()
        self.assertEqual(picked, [("api", "STYLE_SAMPLE")])


if __name__ == "__main__":
    unittest.main()
