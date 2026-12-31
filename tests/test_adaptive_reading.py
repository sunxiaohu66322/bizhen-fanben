"""自适应阅读核心流水线单测（不依赖数据库与真实模型）。"""

from __future__ import annotations

import unittest

from tests.adaptive_test_support import (
    CHAPTER_SENTENCES,
    FakeLLM,
    SAMPLE_TEXT,
    create_task,
    default_config,
    resolve_cfg,
    seed_book,
)

from app.prompts.adaptive import library as prompt_library
from app.prompts.adaptive import v1
from app.services.adaptive import (
    content_index,
    locator,
    modes,
    outline_range,
    plot,
    preprocess,
    sampling,
    style,
)
from tests.fake_adaptive_store import FakeStore


class PromptAndModeTests(unittest.TestCase):
    def test_twenty_one_prompts_and_placeholders(self) -> None:
        ids = v1.task_ids()
        # v2 恢复成人场景专项 + 文戏/性爱戏细读：18 + 3 ADULT + 2 WENXI/XINGXI
        self.assertEqual(len(ids), 23)
        self.assertIn("ADULT_SCENE_DETECT", ids)
        self.assertIn("ADULT_SCENE_ANALYZE", ids)
        self.assertIn("ADULT_SCENE_PATTERN_MERGE", ids)
        self.assertIn("WENXI_ANALYSIS", ids)
        self.assertIn("XINGXI_ANALYSIS", ids)
        self.assertEqual(set(v1.REQUIRED_TASK_IDS) - set(ids), set())
        for task_id in ids:
            entry = v1.default_entry(task_id)
            self.assertTrue(entry["system"].strip(), task_id)
            self.assertTrue(entry["user_template"].strip(), task_id)
            self.assertTrue(entry["placeholders"], task_id)
            self.assertEqual(entry["task_id"], task_id)
        listed = prompt_library.list_prompts(None)
        self.assertEqual(len(listed), 23)
        self.assertEqual({p["task_id"] for p in listed}, set(ids))

    def test_prompt_override_renders_and_resets(self) -> None:
        store = FakeStore()
        before = prompt_library.get_prompt(store, "GLOBAL_OUTLINE")
        self.assertFalse(before["overridden"])
        prompt_library.update_prompt(store, "GLOBAL_OUTLINE",
                                     system="自定义系统提示",
                                     user_template="书名：{genre_hint} 章节数：{total_chapters}")
        after = prompt_library.get_prompt(store, "GLOBAL_OUTLINE")
        self.assertTrue(after["overridden"])
        self.assertIn("+db1", after["version"])
        rendered = prompt_library.render(
            "GLOBAL_OUTLINE", store, total_chapters=7, stages="[]", characters="[]",
            world_rules="[]", genre_hint="测试仙途",
        )
        self.assertEqual(rendered["system"], "自定义系统提示")
        self.assertIn("书名：测试仙途", rendered["user"])
        restored = prompt_library.reset_prompt(store, "GLOBAL_OUTLINE")
        self.assertFalse(restored["overridden"])
        self.assertEqual(restored["version"], v1.PROMPT_VERSION)

    def test_reading_modes_and_config_hash(self) -> None:
        self.assertEqual(set(modes.READING_MODES), {"adaptive_fast", "balanced", "exhaustive"})
        cfg = default_config()
        self.assertEqual(cfg["reading_mode"], "adaptive_fast")
        self.assertEqual(cfg["style_sampling"]["initial_sample_chapters"], 20)
        self.assertEqual(cfg["style_sampling"]["normal_sample_budget"], 40)
        self.assertEqual(cfg["style_sampling"]["max_sample_budget"], 80)
        self.assertEqual(cfg["outline"]["default_range"], [1, 50])
        self.assertFalse(cfg["outline"]["auto_continue"])
        h1 = modes.config_hash(cfg)
        balanced = modes.resolve_config(db_config=None, global_config=None,
                                        overrides={"reading_mode": "balanced"})
        self.assertEqual(balanced["reading_mode"], "balanced")
        self.assertNotEqual(h1, modes.config_hash(balanced))
        self.assertEqual(h1, modes.config_hash(default_config()))

    def test_book_config_override_and_persist(self) -> None:
        store = FakeStore()
        saved = store.save_config(1, {"reading_mode": "balanced", "repair": {"apply_mode": "preview"}})
        self.assertEqual(saved["reading_mode"], "balanced")
        resolved = store.resolve_config(1)
        self.assertEqual(resolved["reading_mode"], "balanced")
        self.assertEqual(resolved["repair"]["apply_mode"], "preview")
        # 未覆盖的键保留默认
        self.assertEqual(resolved["style_sampling"]["initial_sample_chapters"], 20)


class PreprocessTests(unittest.TestCase):
    def test_chapter_paragraph_index_and_duplicates(self) -> None:
        records = preprocess.build_chapter_records(SAMPLE_TEXT)
        self.assertEqual(records["total_chapters"], 7)
        self.assertEqual(len(records["duplicate_candidates"]), 1)
        chapters = records["chapters"]
        first = chapters[0]
        self.assertEqual(first["chapter_id"], "ch_0001")
        self.assertEqual(first["chapter_number"], 1)
        self.assertEqual(first["start_line"], 1)
        self.assertEqual(first["end_line"], 6)
        self.assertEqual(first["start_offset"], 0)
        self.assertIn("第1章 初入山门", first["chapter_title"])
        # 行号 1-based，字符偏移与原文切片一致
        lines = SAMPLE_TEXT.split("\n")
        for ch in chapters:
            block = "\n".join(lines[int(ch["start_line"]) - 1:int(ch["end_line"])])
            self.assertEqual(block.strip("\n"), ch["text"])
            self.assertEqual(SAMPLE_TEXT[ch["start_offset"]:ch["end_offset"]], ch["text"])
            self.assertFalse(ch["duplicate_candidate"] and not ch["duplicate_of"])
        dup = [c for c in chapters if c["duplicate_candidate"]][0]
        self.assertEqual(dup["chapter_id"], "ch_0007")
        self.assertEqual(dup["duplicate_of"], "ch_0006")
        # 段落索引：offset 回指章节文本，行号落在章节范围内
        paragraphs = first["paragraphs"]
        self.assertGreaterEqual(len(paragraphs), 2)
        for para in paragraphs:
            self.assertEqual(first["text"][para["local_start"]:para["local_end"]].strip(),
                             para["text"].strip())
            self.assertGreaterEqual(para["start_line"], first["start_line"])
            self.assertLessEqual(para["end_line"], first["end_line"])
            self.assertTrue(para["text_hash"])
        # 相同原文得到相同 source_hash（确定性）
        again = preprocess.build_chapter_records(SAMPLE_TEXT)
        self.assertEqual(again["source_hash"], records["source_hash"])


class SamplingTests(unittest.TestCase):
    def test_sample_plan_initial_normal_and_phase_weights(self) -> None:
        cfg = default_config()
        plan = sampling.sample_plan(1000, cfg)
        self.assertEqual(plan["initial"], 20)
        self.assertEqual(plan["budget"], 40)
        self.assertEqual(plan["max_budget"], 80)
        self.assertFalse(plan["short_book"])
        numbers = [c["chapter_number"] for c in plan["chapters"]]
        self.assertEqual(len(numbers), len(set(numbers)))
        self.assertLessEqual(len(numbers), 40)
        # 首批 20 章位于开篇优先区间 [1,200]
        first_batch = plan["batches"][0]
        self.assertEqual(len(first_batch), 20)
        self.assertTrue(all(1 <= n <= 200 for n in first_batch))
        self.assertEqual(first_batch, sorted(first_batch))
        # 阶段权重 0.70/0.20/0.10 体现在配额上（预算 40 → 28/8/4）
        bounds = sampling.phase_bounds(1000)
        self.assertEqual(bounds["first_third"], (1, 334))
        self.assertEqual(bounds["second_third"], (335, 667))
        self.assertEqual(bounds["final_third"], (668, 1000))
        quota = sampling.allocate_quota(1000, 40, {})
        self.assertEqual(quota, {"first_third": 28, "second_third": 8, "final_third": 4})
        # 不强制抽最后一章
        self.assertNotIn(1000, numbers)

    def test_short_book_and_extension(self) -> None:
        cfg = default_config()
        short = sampling.sample_plan(7, cfg)
        self.assertTrue(short["short_book"])
        self.assertEqual(short["budget"], 7)
        self.assertEqual(sorted(c["chapter_number"] for c in short["chapters"]),
                         [1, 2, 3, 4, 5, 6, 7])
        big = sampling.sample_plan(1000, cfg)
        before = len(big["chapters"])
        added = sampling.extend_plan(big, 1000, cfg, reason="adaptive_extension")
        self.assertTrue(added)
        self.assertEqual(len(big["chapters"]), before + len(added))
        self.assertFalse(set(added) & {c["chapter_number"] for c in big["chapters"] if c["batch"] == 0})
        # 预算耗尽后不再扩展
        for _ in range(40):
            sampling.extend_plan(big, 1000, cfg, reason="adaptive_extension")
        self.assertLessEqual(len(big["chapters"]), 80)
        self.assertEqual(sampling.extend_plan(big, 1000, cfg, reason="adaptive_extension"), [])

    def test_convergence_check_reads_feature_key(self) -> None:
        cfg = default_config()
        observations = [
            {"phase": "first_third", "feature_key": "a"},
            {"phase": "second_third", "feature_key": "b"},
        ]
        # 第一轮：新特征占比 100% → 不稳定
        first = sampling.convergence_check(samples_done=12, observations=observations,
                                           previous_feature_keys=set(), stable_rounds=0, config=cfg)
        self.assertEqual(first["new_feature_ratio"], 1.0)
        self.assertEqual(first["stable_rounds"], 0)
        self.assertFalse(first["converged"])
        # 连续稳定轮次达到阈值且覆盖两个阶段 → 收敛（工程启发式）
        stable = sampling.convergence_check(samples_done=12, observations=observations,
                                            previous_feature_keys={"a", "b"}, stable_rounds=2, config=cfg)
        self.assertEqual(stable["new_feature_ratio"], 0.0)
        self.assertEqual(stable["stable_rounds"], 3)
        self.assertTrue(stable["cross_stage_validated"])
        self.assertTrue(stable["converged"])


class StyleSamplingTests(unittest.TestCase):
    def test_style_sample_scope_sampled_and_evidence_verified(self) -> None:
        store = FakeStore()
        snapshot, _records = seed_book(store)
        snap_id = int(snapshot["id"])
        task = create_task(store, 1, snap_id, "STYLE_SAMPLE")
        llm = FakeLLM()
        cfg = resolve_cfg(store, 1)
        result = style.run_style_sample(store=store, llm=llm, book_id=1, snapshot_id=snap_id,
                                        task=task, config=cfg)
        self.assertEqual(result["samples"], 6)  # 重复章节候选被跳过
        self.assertEqual(result["droppedUnverified"], 6)  # 每章一条伪造证据被丢弃
        self.assertGreaterEqual(result["features"], 1)
        profile = store.list_assets(1, asset_type="style_profile")[0]
        self.assertEqual(profile["scope"]["kind"], "sampled")
        self.assertIn("note", profile["scope"])
        self.assertNotIn("full-book", profile["scope"]["kind"])
        self.assertEqual(profile["content"]["sample_count"], 6)
        self.assertEqual(profile["content"]["merge_source"], "llm")
        features = store.list_assets(1, asset_type="style_feature")
        self.assertTrue(features)
        self.assertEqual(features[0]["content"]["dimension"], "sentence_length")
        self.assertTrue(features[0]["content"]["evidence"])
        # 特征资产依赖画像资产
        deps = store.list_dependencies(1)
        self.assertTrue(any(d["dependency_type"] == "part_of" for d in deps))
        # 抽样标记已写入阅读状态
        states = store.read_states(snap_id)
        self.assertTrue(all(states[cid]["sampled"] for cid in
                            ["ch_0001", "ch_0002", "ch_0003", "ch_0004", "ch_0005", "ch_0006"]))
        self.assertFalse(states["ch_0007"].get("sampled"))  # 重复章节候选不重复抽样
        self.assertEqual(len(llm.calls_of("STYLE_SAMPLE_ANALYSIS")), 6)
        self.assertEqual(len(llm.calls_of("STYLE_FEATURE_MERGE")), 1)

    def test_style_sample_pause_keeps_cursor(self) -> None:
        store = FakeStore()
        snapshot, _ = seed_book(store)
        snap_id = int(snapshot["id"])
        task = create_task(store, 1, snap_id, "STYLE_SAMPLE")
        cfg = resolve_cfg(store, 1)
        calls = {"n": 0}

        def should_continue() -> bool:
            calls["n"] += 1
            return calls["n"] <= 1  # 第一批之前允许，之后暂停

        llm = FakeLLM()
        result = style.run_style_sample(store=store, llm=llm, book_id=1, snapshot_id=snap_id,
                                        task=task, config=cfg, should_continue=should_continue)
        self.assertTrue(result.get("paused"))
        self.assertEqual(store.get_task(task["task_id"])["status"], "paused")
        # 暂停不写半成品画像
        self.assertEqual(store.list_assets(1, asset_type="style_profile"), [])
        cursor = store.get_task(task["task_id"])["resume_cursor"]
        self.assertGreaterEqual(cursor["batch_index"], 0)


class PlotAndOutlineTests(unittest.TestCase):
    def test_plot_skim_stage_summary_and_global_outline(self) -> None:
        store = FakeStore()
        snapshot, _ = seed_book(store)
        snap_id = int(snapshot["id"])
        cfg = resolve_cfg(store, 1)
        task = create_task(store, 1, snap_id, "PLOT_SKIM")
        llm = FakeLLM()
        result = plot.run_plot_skim(store=store, llm=llm, book_id=1, snapshot_id=snap_id,
                                    task=task, config=cfg)
        self.assertEqual(result["events"], 6)  # 第 1-6 章各有事件（第 7 章同章号被归一）
        events = store.list_events(1, limit=50)
        self.assertEqual(len(events), 6)
        self.assertTrue(all(e["evidence_refs"] for e in events))
        self.assertTrue(all(e["chapter_number"] <= 6 for e in events))
        cards = store.list_assets(1, asset_type="event_card")
        self.assertTrue(cards)
        self.assertEqual(cards[0]["scope"]["kind"], "range")
        # 阶段汇总 + 全书粗纲（当前快照，不要求结局）
        stages = plot.run_stage_summaries(store=store, llm=llm, book_id=1, snapshot_id=snap_id,
                                          task=task, config=cfg)
        self.assertEqual(len(stages), 1)
        self.assertEqual(stages[0]["chapter_range"], [1, 7])
        outline_task = create_task(store, 1, snap_id, "GLOBAL_OUTLINE")
        outline = plot.run_global_outline(store=store, llm=llm, book_id=1, snapshot_id=snap_id,
                                          task=outline_task, config=cfg, book_title="测试仙途")
        self.assertEqual(outline["status"], "supported")
        asset = store.get_asset(outline["globalOutlineAssetId"])
        self.assertEqual(asset["scope"]["kind"], "available_snapshot")
        self.assertEqual(asset["content"]["genre"], "仙侠")
        self.assertIn("coverage", asset["content"])
        self.assertFalse(asset["content"]["degraded"])
        # 阶段汇总依赖到粗纲
        deps = [d for d in store.list_dependencies(1) if d["dependency_type"] == "summarized_by"]
        self.assertTrue(deps)

    def test_outline_range_only_requested_scope(self) -> None:
        store = FakeStore()
        snapshot, _ = seed_book(store)
        snap_id = int(snapshot["id"])
        cfg = resolve_cfg(store, 1)
        task = create_task(store, 1, snap_id, "OUTLINE_RANGE")
        llm = FakeLLM()
        result = outline_range.run_outline_range(
            store=store, llm=llm, book_id=1, snapshot_id=snap_id, task=task, config=cfg,
            chapter_start=1, chapter_end=3,
        )
        self.assertEqual(result["chaptersTotal"], 3)
        self.assertEqual(result["chaptersOutlined"], 3)
        self.assertFalse(result["autoContinue"])
        outlines = store.list_assets(1, asset_type="chapter_outline")
        self.assertEqual(len(outlines), 3)
        self.assertTrue(all(a["scope"]["kind"] == "range" for a in outlines))
        self.assertTrue(all(a["content"]["summary"] for a in outlines))
        self.assertTrue(all(a["evidence_refs"] for a in outlines))
        ranges = outline_range.outline_ranges(store, 1)
        self.assertEqual(len(ranges), 1)
        self.assertEqual((ranges[0]["chapter_start"], ranges[0]["chapter_end"]), (1, 3))
        self.assertEqual(outline_range.completed_outline_chapters(store, 1), {1, 2, 3})
        # 只读了请求范围内的章节
        states = store.read_states(snap_id)
        self.assertTrue(states["ch_0001"]["outline_generated"])
        self.assertFalse(states["ch_0005"].get("outline_generated"))
        # 范围资产依赖逐章细纲
        deps = [d for d in store.list_dependencies(1) if d["dependency_type"] == "summarized_by"]
        self.assertEqual(len(deps), 3)
        # 默认范围 [1, 50] 会被裁剪到实际章节总数
        self.assertEqual(outline_range.normalize_range([1, 50], 7), (1, 7))
        with self.assertRaises(ValueError):
            outline_range.normalize_range([3, 2], 7)
        with self.assertRaises(ValueError):
            outline_range.normalize_range([0, 2], 7)


class CharacterAndContentIndexTests(unittest.TestCase):
    def test_character_update_and_content_index(self) -> None:
        from app.services.adaptive import characters

        store = FakeStore()
        snapshot, _ = seed_book(store)
        snap_id = int(snapshot["id"])
        cfg = resolve_cfg(store, 1)
        # 先略读生成事件库
        plot_task = create_task(store, 1, snap_id, "PLOT_SKIM")
        llm = FakeLLM()
        plot.run_plot_skim(store=store, llm=llm, book_id=1, snapshot_id=snap_id,
                           task=plot_task, config=cfg)
        task = create_task(store, 1, snap_id, "CHARACTER_UPDATE")
        result = characters.run_character_update(
            store=store, llm=llm, book_id=1, snapshot_id=snap_id, task=task, config=cfg,
        )
        self.assertGreaterEqual(result["charactersUpdated"], 1)
        profiles = store.list_assets(1, asset_type="character_profile")
        self.assertEqual(len(profiles), 1)
        self.assertEqual(profiles[0]["asset_key"], "林舟")
        self.assertEqual(profiles[0]["content"]["identity"], "外门杂役")
        self.assertTrue(profiles[0]["evidence_refs"])
        # 二次更新增量合并别名与状态历史（不覆盖旧资料）
        task2 = create_task(store, 1, snap_id, "CHARACTER_UPDATE")

        def updated_profile(variables, _llm):
            return {
                "name": "林舟", "aliases": ["林师弟"], "identity": "外门弟子",
                "personality": "坚韧勤恳", "motivation": "踏上修行之路",
                "state_history": [{"chapter_range": "第4—7章", "change": "开始修习引气口诀"}],
                "evidence": [CHAPTER_SENTENCES[4]],
            }

        llm2 = FakeLLM({"CHARACTER_INCREMENTAL_UPDATE": updated_profile})
        characters.run_character_update(
            store=store, llm=llm2, book_id=1, snapshot_id=snap_id, task=task2, config=cfg,
            names=["林舟"],
        )
        profile = store.get_asset(profiles[0]["asset_id"])
        self.assertEqual(profile["revision"], 2)
        self.assertEqual(profile["content"]["aliases"], ["小林", "林师弟"])
        self.assertEqual(len(profile["content"]["state_history"]), 2)  # 旧状态历史保留并追加
        # 内容索引
        ci_task = create_task(store, 1, snap_id, "CONTENT_INDEX")
        ci_result = content_index.run_content_index(
            store=store, llm=llm, book_id=1, snapshot_id=snap_id, task=ci_task, config=cfg,
        )
        self.assertEqual(ci_result["chaptersTotal"], 7)
        self.assertGreater(ci_result["rows"], 0)
        self.assertIn("不代表", ci_result["coverageNote"])
        status = content_index.content_index_status(store, 1)
        self.assertEqual(status["chapters_total"], 7)
        self.assertEqual(status["chapters_unscanned"], 0)
        self.assertTrue(status["unscanned_note"])
        # 只索引第 1 章时其余章节仍为未扫描（未扫描 ≠ 无内容）
        store2 = FakeStore()
        snapshot2, _ = seed_book(store2)
        snap2 = int(snapshot2["id"])
        cfg2 = resolve_cfg(store2, 1)
        t2 = create_task(store2, 1, snap2, "CONTENT_INDEX")
        content_index.run_content_index(
            store=store2, llm=FakeLLM(), book_id=1, snapshot_id=snap2, task=t2, config=cfg2,
            chapter_start=1, chapter_end=1,
        )
        status2 = content_index.content_index_status(store2, 1)
        self.assertEqual(status2["chapters_indexed"], 1)
        self.assertEqual(status2["chapters_unscanned"], 6)
        self.assertLess(status2["coverage"], 1.0)


class LocatorSmokeTests(unittest.TestCase):
    def test_locator_basic_targets(self) -> None:
        store = FakeStore()
        snapshot, _ = seed_book(store)
        snap_id = int(snapshot["id"])
        by_line = locator.resolve_locator(
            store=store, book_id=1, snapshot_id=snap_id,
            locator={"type": "line_range", "start_line": 2, "end_line": 4},
        )
        self.assertEqual(by_line["status"], "resolved")
        self.assertEqual(by_line["targets"][0]["chapter_id"], "ch_0001")
        by_chapter = locator.resolve_locator(
            store=store, book_id=1, snapshot_id=snap_id,
            locator={"type": "chapter_range", "start_chapter": 2, "end_chapter": 3},
        )
        self.assertIn(by_chapter["status"], ("resolved", "ambiguous"))
        self.assertEqual(len(by_chapter["targets"]), 2)
        missing = locator.resolve_locator(
            store=store, book_id=1, snapshot_id=snap_id,
            locator={"type": "text_anchor", "text": "完全不存在的句子甲乙丙"},
        )
        self.assertEqual(missing["status"], "target_unresolved")


class ProviderSchemeTests(unittest.TestCase):
    """本地模型（16k 上下文）与网络 API（长上下文）两套读取方案。"""

    def test_effective_context_window_follows_provider(self) -> None:
        from types import SimpleNamespace

        from app.config import effective_context_window

        api = SimpleNamespace(llm_provider="api", llm_anthropic_context_window=1048568,
                              llm_big_ctx=16384)
        local = SimpleNamespace(llm_provider="local", llm_anthropic_context_window=1048568,
                                llm_big_ctx=16384)
        self.assertEqual(effective_context_window(api), 1048568)
        self.assertEqual(effective_context_window(local), 16384)

    def test_api_overlay_reads_more_but_keeps_local_defaults(self) -> None:
        local = modes.resolve_config(db_config=None, global_config=None, overrides={})
        api = modes.resolve_config(db_config=None, global_config=None, overrides={},
                                   provider="api")
        self.assertEqual(local["plot_skimming"]["density_caps"]["high"], 1400)
        self.assertEqual(local["plot_skimming"]["batch_chapters"], 8)
        self.assertEqual(api["plot_skimming"]["batch_chapters"], 12)
        self.assertEqual(api["plot_skimming"]["density_caps"]["high"], 6000)
        self.assertGreater(api["plot_skimming"]["max_material_chars"], 30000)
        # 抽样算法与步骤不变
        self.assertEqual(api["style_sampling"], local["style_sampling"])
        # 单次请求覆盖优先于方案
        custom = modes.resolve_config(
            db_config=None, global_config=None,
            overrides={"plot_skimming": {"batch_chapters": 4}}, provider="api")
        self.assertEqual(custom["plot_skimming"]["batch_chapters"], 4)

    def test_api_outline_scheme_reads_whole_chapter(self) -> None:
        local = modes.resolve_config(db_config=None, global_config=None, overrides={})
        api = modes.resolve_config(db_config=None, global_config=None, overrides={},
                                   provider="api")
        self.assertEqual(local["outline"]["batch_chapters"], 6)
        self.assertEqual(api["outline"]["batch_chapters"], 12)
        self.assertGreater(api["outline"]["max_material_chars"], 30000)
        self.assertEqual(local["outline"].get("chapter_head_chars", 900), 900)
        self.assertEqual(api["outline"]["chapter_head_chars"], 12000)

        store = FakeStore()
        long_text = "第1章 长章节\n" + ("他推开门，看见窗外下着雨。" * 120)
        records = preprocess.build_chapter_records(long_text)
        store.add_book(1, title="长章节", author="", source_path="memory",
                       converted_path="memory")
        snapshot = store.get_or_create_snapshot(
            book_id=1, source_hash=records["source_hash"], source_path="memory",
            total_chapters=records["total_chapters"], total_chars=records["total_chars"],
            total_lines=records["total_lines"])
        snap_id = int(snapshot["id"])
        store.replace_chapters(snap_id, 1, records["chapters"])
        store.mark_all_scanned(snap_id, 1)
        materials = {}
        for name, cfg in (("local", local), ("api", api)):
            task = create_task(store, 1, snap_id, "OUTLINE_RANGE")
            llm = FakeLLM()
            outline_range.run_outline_range(
                store=store, llm=llm, book_id=1, snapshot_id=snap_id, task=task,
                config=cfg, chapter_start=1, chapter_end=1)
            materials[name] = llm.calls_of("CHAPTER_OUTLINE_BRIEF")[0]["variables"]["materials"]
        self.assertGreater(len(materials["api"]), len(materials["local"]))
        self.assertIn("（中间省略）", materials["local"])
        self.assertNotIn("（中间省略）", materials["api"])

    def test_skim_material_reads_more_in_api_scheme(self) -> None:
        nl = chr(10)
        long_text = nl.join(
            "第%d段：" % i + "他推开门，看见窗外下着雨。" * 10 for i in range(1, 40))
        chapter = {"text": "第1章 标题" + nl + long_text, "start_line": 1, "chapter_number": 1}
        paragraphs = []
        line = 2
        for para in long_text.split(nl):
            paragraphs.append({"text": para, "start_line": line, "text_hash": "h%d" % line})
            line += 1
        local_cfg = modes.resolve_config(db_config=None, global_config=None, overrides={})
        api_cfg = modes.resolve_config(db_config=None, global_config=None, overrides={},
                                       provider="api")
        _lm, local_chars, _ls = plot.select_skim_material(
            chapter, density="high", config=local_cfg, paragraphs=paragraphs)
        _am, api_chars, _as = plot.select_skim_material(
            chapter, density="high", config=api_cfg, paragraphs=paragraphs)
        self.assertGreater(api_chars, local_chars)
        self.assertLessEqual(api_chars, 60000)

if __name__ == "__main__":
    unittest.main()
