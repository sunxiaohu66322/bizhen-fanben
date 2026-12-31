"""V4.2 回归测试：细纲模板占位符（outline_brief 根因）与检索快路径（local lexical parse）。"""

from __future__ import annotations

import json
import pathlib
from types import SimpleNamespace

from app.prompts.longform import current as prompts
from app.services.longform import outline_service as osvc
from app.services.query_parser import QueryParser


def test_beats_template_accepts_outline_brief():
    rendered = prompts.BEATS_USER_TEMPLATE.format(
        chapter=1, title="开端", chapter_profile="{}", stage_context="相邻",
        outline_brief="第2章[推进]事件",
    )
    assert "第2章[推进]事件" in rendered
    assert "{outline_brief}" not in rendered


class _FakeRepo:
    def __init__(self, run):
        self._run = run
        self.saved = []
        self.merged = {}

    def get_run(self, run_id):
        return self._run

    def list_batches(self, run_id):
        return []

    def merge_stats(self, run_id, patch):
        self.merged.update(patch)


def _service(tmp_path, run, chapter, call_log):
    svc = osvc.OutlineService.__new__(osvc.OutlineService)
    svc.repo = _FakeRepo(run)
    svc.prompts = prompts
    svc.converted_dir = str(tmp_path)
    svc.pipeline = SimpleNamespace(settings=SimpleNamespace(data_converted_dir=str(tmp_path)))
    svc.chapters = lambda run_id: ([chapter], [])
    svc._book = lambda book_id: {"id": book_id, "title": "书"}

    def fake_call(run, *, system, user, cap):
        call_log.append(user)
        return {
            "chapter": 1, "title": "开端",
            "chapterGoal": "主角被迫接下委托", "conflict": "委托与立场的冲突",
            "pov": "第一人称", "time": "夜", "place": "书房", "persons": ["甲"],
            "beats": [
                {"seq": 1, "goal": "接下委托", "who": ["甲"], "where": "书房",
                 "entryState": "主角缺钱", "action": "甲方递来合同", "obstacle": "甲方压价",
                 "turn": "甲方亮出把柄", "emotion": "紧张", "lineBudget": 600,
                 "quoteAnchor": "", "writeHere": "把犹豫写足"},
            ],
            "sceneList": [{"place": "书房", "persons": ["甲"], "function": "立约"}],
            "infoRevealed": ["委托内容"], "hook": "合同背面有另一人的名字",
            "styleHint": "短句", "mustNotChange": ["甲是委托人"], "wordBudget": 2400,
        }

    svc._call = fake_call
    return svc


def test_build_beats_uses_outline_brief_and_has_no_keyerror(tmp_path):
    run = {"id": 27, "book_id": 6, "temperature": 0.25}
    chapter = {"chapter": 1, "title": "开端", "function": "立约", "events": ["接下委托"],
               "persons": ["甲"], "beats": [{"seq": 1, "action": "递合同"}], "char_count": 1800}
    calls: list[str] = []
    svc = _service(tmp_path, run, chapter, calls)
    # build_beats 只用 outline.chapterEvents；给一个能匹配邻章的 outline 文件
    (tmp_path / "longform" / "run-27").mkdir(parents=True, exist_ok=True)
    (tmp_path / "longform" / "run-27" / "outline.json").write_text(json.dumps({
        "outline": {"chapterEvents": [{"chapter": 2, "function": "推进", "event": "邻居事件"}]}
    }, ensure_ascii=False), "utf-8")
    result = svc.build_beats(27, chapters_filter=[1])
    assert result["degradedChapters"] == []
    assert len(calls) == 1
    assert "邻居事件" in calls[0]
    saved = json.loads((tmp_path / "longform" / "run-27" / "beats.json").read_text("utf-8"))
    ch = saved["chapters"][0]
    assert ch["hook"] == "合同背面有另一人的名字"
    assert ch["conflict"] and ch["wordBudget"] == 2400
    assert ch["beats"][0]["lineBudget"] == 600
    assert not ch.get("degraded")


def test_build_beats_retries_once_then_degrades(tmp_path):
    run = {"id": 27, "book_id": 6, "temperature": 0.25}
    chapter = {"chapter": 1, "title": "开端", "events": ["接下委托"], "persons": ["甲"],
               "beats": [{"seq": 1, "action": "递合同"}], "char_count": 1800}
    calls: list[str] = []
    svc = _service(tmp_path, run, chapter, calls)

    def boom(run, *, system, user, cap):
        calls.append("x")
        raise ValueError("模型没有返回节拍表")

    svc._call = boom
    (tmp_path / "longform" / "run-27").mkdir(parents=True, exist_ok=True)
    result = svc.build_beats(27, chapters_filter=[1])
    assert result["degradedChapters"] == [1]
    assert len(calls) == 2


class _FakeRepoQuery:
    def get_query_cache(self, key):
        return None

    def get_query_cache_row(self, key):
        return None

    def put_query_cache(self, **kwargs):
        return None


class _FakeLLM:
    model = "test-model"

    def __init__(self):
        self.called = 0

    def request_json_with_options(self, *, system_prompt, user_prompt, options):
        self.called += 1
        return {"summary_query": "主角与长辈对峙", "scene_type": [], "technique": [],
                "style_tags": [], "emotion_tags": [], "key_images": []}


def _parser():
    settings = SimpleNamespace(
        query_parse_mode="auto", query_lexical_max_chars=32, query_prompt_version="v1",
        query_max_chars=2000, tag_vocab_version="v1", query_fallback_cache_seconds=21600,
        query_llm_model="", query_llm_temperature=0.0, query_llm_max_tokens=400,
        query_llm_reasoning_effort="", query_llm_timeout_seconds=45.0,
        query_llm_max_retries=0, query_llm_json_response_format=True,
    )
    llm = _FakeLLM()
    return QueryParser(_FakeRepoQuery(), llm, settings), llm


def test_lexical_parse_skips_llm_for_keyword_query():
    parser, llm = _parser()
    result = parser.parse("人物关系变化 冲突递进 写法")
    assert result.parse_mode == "lexical"
    assert llm.called == 0
    assert result.raw_intent == "人物关系变化 冲突递进 写法"


def test_complex_query_still_uses_llm():
    parser, llm = _parser()
    result = parser.parse("写一场主角与长辈对峙、信息逐步释放的戏")
    assert result.parse_mode == "llm"
    assert llm.called == 1


