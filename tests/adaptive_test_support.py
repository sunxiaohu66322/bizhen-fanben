"""自适应拆书单元测试的公共支撑：轻量依赖桩、示例书稿、FakeStore 种子数据与 FakeLLM。"""

from __future__ import annotations

import json
import sys
import types
from typing import Any, Callable


def ensure_stubs() -> None:
    """本地（Windows 开发机）没有 sqlalchemy/httpx/pydantic 时注入最小桩，容器内真实依赖优先。"""

    try:
        import sqlalchemy  # noqa: F401
    except Exception:  # noqa: BLE001
        module = types.ModuleType("sqlalchemy")
        module.text = lambda sql: sql  # type: ignore[attr-defined]
        sys.modules.setdefault("sqlalchemy", module)
    try:
        import httpx  # noqa: F401
    except Exception:  # noqa: BLE001
        sys.modules.setdefault("httpx", types.ModuleType("httpx"))
    try:
        import pydantic  # noqa: F401
    except Exception:  # noqa: BLE001
        module = types.ModuleType("app.clients.llm_client")

        class LLMRequestOptions:  # noqa: D401
            def __init__(self, **kwargs: Any) -> None:
                self.__dict__.update(kwargs)

        module.LLMRequestOptions = LLMRequestOptions  # type: ignore[attr-defined]
        sys.modules.setdefault("app.clients.llm_client", module)


ensure_stubs()

from app.services.adaptive import modes, preprocess  # noqa: E402
from tests.fake_adaptive_store import FakeStore  # noqa: E402


# 7 个章节块：第 1—5 章为正文，第 6、7 章完全相同（用于重复章节候选检测）。
SAMPLE_TEXT = """第1章 初入山门
清晨的山雾还未散去，林舟背着旧布包站在青石阶前。
他抬头望向山门，心里既紧张又期待。

守门的老者打量了他一番，淡淡说道：“根骨尚可，进去吧。”
林舟连忙拱手道谢，快步踏入山门。

第2章 外门杂役
外门杂役的活计又脏又累，林舟却做得一丝不苟。
每天天不亮，他就要去后山挑水。

管事见他勤快，偶尔会多给他一个馒头。
林舟把馒头省下来，留给生病的同屋。

第3章 夜半钟声
夜半时分，后山古钟忽然无风自鸣。
林舟被钟声惊醒，披衣走到院中。

他看见藏经阁的方向亮起一道青光。
青光一闪即逝，仿佛从未出现过。

第4章 藏经阁
清晨，管事吩咐林舟去藏经阁打扫。
阁中书架林立，灰尘在光柱里缓缓浮动。

他在最角落的书架上发现一本残破的手札。
手札的封皮上写着“引气入体”四个小字。

第5章 引气入体
林舟照着残破手札上的口诀，在月下盘膝而坐。
一股细弱的气流顺着经脉缓缓游走。

他咬牙坚持，直到东方泛白。
丹田里终于聚起第一缕灵气。

第6章 重复章节
山风穿过竹林，发出沙沙的声响。
林舟在竹影下练剑，一招一式都很认真。

直到日落西山，他才收剑回屋。

第6章 重复章节
山风穿过竹林，发出沙沙的声响。
林舟在竹影下练剑，一招一式都很认真。

直到日落西山，他才收剑回屋。
"""

CHAPTER_SENTENCES: dict[int, str] = {
    1: "清晨的山雾还未散去，林舟背着旧布包站在青石阶前。",
    2: "外门杂役的活计又脏又累，林舟却做得一丝不苟。",
    3: "夜半时分，后山古钟忽然无风自鸣。",
    4: "清晨，管事吩咐林舟去藏经阁打扫。",
    5: "林舟照着残破手札上的口诀，在月下盘膝而坐。",
    6: "山风穿过竹林，发出沙沙的声响。",
}


def seed_book(store: FakeStore, book_id: int = 1, title: str = "测试仙途",
              source_path: str = "") -> tuple[dict[str, Any], dict[str, Any]]:
    """把示例书稿预处理进 FakeStore，返回 (snapshot, records)。"""

    store.add_book(book_id, title=title, author="测试作者", source_path=source_path,
                   converted_path=source_path)
    records = preprocess.build_chapter_records(SAMPLE_TEXT)
    snapshot = store.get_or_create_snapshot(
        book_id=book_id, source_hash=records["source_hash"], source_path=source_path or "memory",
        total_chapters=records["total_chapters"], total_chars=records["total_chars"],
        total_lines=records["total_lines"],
    )
    store.replace_chapters(int(snapshot["id"]), book_id, records["chapters"])
    store.mark_all_scanned(int(snapshot["id"]), book_id)
    return snapshot, records


def chapter_sentence(number: int) -> str:
    return CHAPTER_SENTENCES.get(int(number), CHAPTER_SENTENCES[1])


def default_handlers() -> dict[str, Callable[[dict[str, Any], Any], dict[str, Any]]]:
    """各任务的默认假模型响应（字段与真实提示词输出契约一致）。"""

    def style_sample(variables: dict[str, Any], _llm: Any) -> dict[str, Any]:
        number = int(variables.get("chapter_number") or 1)
        return {
            "observations": [
                {
                    "dimension": "sentence_length",
                    "finding": "短句为主，节奏明快",
                    "scope": "stable_general",
                    "applicable_when": "动作与对话场景",
                    "evidence": chapter_sentence(number),
                    "confidence": "high",
                },
                {
                    "dimension": "dialogue",
                    "finding": "对白简短克制",
                    "scope": "opening_specific",
                    "evidence": "这句话并不存在于原文中，用于验证证据回查会丢弃它。",
                    "confidence": "medium",
                },
            ]
        }

    def style_merge(_variables: dict[str, Any], _llm: Any) -> dict[str, Any]:
        return {
            "features": [
                {
                    "dimension": "sentence_length",
                    "finding": "短句为主，节奏明快",
                    "scope": "stable_general",
                    "applicable_when": "动作与对话场景",
                    "evidence": [{"excerpt": chapter_sentence(1), "chapter_id": "ch_0001"}],
                    "confidence": "high",
                    "status": "stable",
                }
            ],
            "conflicts": [],
            "uncertainties": [],
        }

    def plot_skim(variables: dict[str, Any], _llm: Any) -> dict[str, Any]:
        start = int(variables.get("range_start") or 1)
        end = int(variables.get("range_end") or start)
        events = []
        for number in range(start, end + 1):
            if number not in CHAPTER_SENTENCES:
                continue
            events.append({
                "chapter_number": number,
                "summary": f"第{number}章：林舟经历关键事件",
                "characters": ["林舟"],
                "cause": "日常杂役与修行",
                "result": "获得线索",
                "state_changes": ["林舟修为或认知发生变化"],
                "unresolved": [f"第{number}章留下的悬念"],
                "evidence": [chapter_sentence(number)],
                "confidence": "high",
            })
        return {"events": events, "missing_context": [], "needs_review": False}

    def gap_review(_variables: dict[str, Any], _llm: Any) -> dict[str, Any]:
        return {"gaps": []}

    def stage_summary(variables: dict[str, Any], _llm: Any) -> dict[str, Any]:
        start = variables.get("chapter_start")
        end = variables.get("chapter_end")
        return {
            "stage_name": "初入山门",
            "stage_goal": "林舟进入宗门并踏上修行之路",
            "summary": "林舟从杂役做起，偶然得到手札，引气入体。",
            "key_events": ["入门", "发现手札", "引气入体"],
            "character_changes": ["林舟成为外门弟子并开始修行"],
            "unresolved": ["手札的来历"],
            "hook_to_next": "宗门将举行外门考核",
            "confidence": "medium",
        }

    def global_outline(_variables: dict[str, Any], _llm: Any) -> dict[str, Any]:
        return {
            "genre": "仙侠",
            "mainline": "杂役弟子林舟凭借残破手札踏上修行路",
            "premise": "山门内外等级森严",
            "main_plot": "林舟入宗、得手札、引气入体。",
            "stages": [{
                "name": "第一阶段 初入山门",
                "chapter_range": [1, 7],
                "summary": "林舟入门并引气入体",
                "key_events": ["入门", "引气入体"],
                "state_change": "从凡人到修士",
            }],
            "main_characters": [{
                "name": "林舟", "role": "主角", "identity": "外门杂役",
                "relationship": "", "arc": "成长",
            }],
            "world_rules": [{"rule": "灵气体系", "limit": "", "confirmed": True}],
            "long_term_conflicts": ["宗门资源分配"],
            "unresolved": ["手札来历"],
            "serialization_status": "已发布 7 章",
            "confirmed_facts": ["林舟引气入体"],
            "unconfirmed": [],
            "coverage_note": "基于略读材料",
        }

    def chapter_outline(variables: dict[str, Any], _llm: Any) -> dict[str, Any]:
        start = int(variables.get("chapter_start") or 1)
        end = int(variables.get("chapter_end") or start)
        chapters = []
        for number in range(start, end + 1):
            if number not in CHAPTER_SENTENCES:
                continue
            chapters.append({
                "chapter_number": number,
                "summary": f"第{number}章简明细纲：林舟推进主线",
                "key_events": [f"第{number}章关键事件"],
                "character_changes": ["林舟有所成长"],
                "important_setup": ["手札线索"],
                "next_chapter_hook": "新的考验",
                "evidence": [chapter_sentence(number)],
                "confidence": "high",
            })
        return {"chapters": chapters}

    def character_update(variables: dict[str, Any], _llm: Any) -> dict[str, Any]:
        return {
            "name": variables.get("character_name") or "林舟",
            "aliases": ["小林"],
            "identity": "外门杂役",
            "personality": "坚韧勤恳",
            "motivation": "踏上修行之路",
            "relationship_graph": [{"target": "管事", "relation": "上下级", "evidence": ""}],
            "narrative_function": "主角",
            "confirmed_state": "已引气入体",
            "state_history": [{"chapter_range": "第1—7章", "change": "入门并引气入体"}],
            "evidence": [chapter_sentence(1)],
            "uncertainty": ["手札来历不明"],
        }

    def content_index(variables: dict[str, Any], _llm: Any) -> dict[str, Any]:
        try:
            excerpts = json.loads(str(variables.get("excerpts") or "[]"))
        except Exception:  # noqa: BLE001
            excerpts = []
        items = []
        for item in excerpts:
            if not isinstance(item, dict):
                continue
            items.append({
                "paragraph_id": item.get("paragraph_id"),
                "content_label": "normal",
                "plot_relevance": "core",
                "participants": ["林舟"],
                "non_explicit_state_change": "",
                "confidence": "high",
            })
        return {"items": items}

    return {
        "STYLE_SAMPLE_ANALYSIS": style_sample,
        "STYLE_FEATURE_MERGE": style_merge,
        "PLOT_SKIM_EXTRACTION": plot_skim,
        "PLOT_GAP_REVIEW": gap_review,
        "STAGE_SUMMARY": stage_summary,
        "GLOBAL_OUTLINE": global_outline,
        "CHAPTER_OUTLINE_BRIEF": chapter_outline,
        "CHARACTER_INCREMENTAL_UPDATE": character_update,
        "CONTENT_METADATA_CLASSIFICATION": content_index,
        "LOGICAL_CONSISTENCY_CHECK": lambda _v, _l: {"conflicts": [], "summary": "未发现新冲突"},
    }


class FakeLLM:
    """记录调用并按任务类型返回预设 JSON 的假模型。"""

    def __init__(self, handlers: dict[str, Any] | None = None) -> None:
        self.handlers: dict[str, Any] = default_handlers()
        if handlers:
            self.handlers.update(handlers)
        self.calls: list[dict[str, Any]] = []

    def ask_json(self, task_id: str, *, variables: dict[str, Any] | None = None,
                 input_range: str = "", cacheable: bool = True, **_: Any) -> dict[str, Any]:
        variables = variables or {}
        self.calls.append({"task_id": task_id, "variables": variables, "input_range": input_range,
                           "cacheable": cacheable})
        handler = self.handlers.get(task_id)
        if handler is None:
            return {}
        if callable(handler):
            return handler(variables, self)
        return handler

    def calls_of(self, task_id: str) -> list[dict[str, Any]]:
        return [c for c in self.calls if c["task_id"] == task_id]


def create_task(store: FakeStore, book_id: int, snapshot_id: int, task_type: str,
                payload: dict[str, Any] | None = None) -> dict[str, Any]:
    return store.create_task(book_id=book_id, snapshot_id=snapshot_id, task_type=task_type,
                             reading_mode="adaptive_fast", meta={"payload": payload or {}},
                             status="running")


def resolve_cfg(store: FakeStore, book_id: int, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    return store.resolve_config(book_id, overrides or {})


def default_config(book_id: int | None = None) -> dict[str, Any]:
    return modes.resolve_config(db_config=None, global_config=None, overrides={})
