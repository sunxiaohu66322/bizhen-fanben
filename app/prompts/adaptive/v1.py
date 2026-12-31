"""自适应拆书 · 任务专用提示词库 v1（adaptive-v1）。

保留 V6 统一提示词库（app/prompts/unified）与旧 longform 提示词不动；
这里按任务拆分 23 个提示词（v2 起恢复成人场景专项分析；v3 起按两类剧情内容做写法专项：文戏 = 除性爱外的剧情推动内容；性爱戏 = 性爱场景与色情镜头，原「武戏/荤戏」是同音误写）。旧 V6 模板继续服务完整精读模式。

每个提示词独立版本号；支持查看 / 编辑 / 恢复默认 / 调用日志（见 library.py）。
修改任何默认措辞都要递增 PROMPT_VERSION，否则缓存键不变会误复用旧结果。
"""

from __future__ import annotations

PROMPT_VERSION = "adaptive-v3"

_COMMON_RULES = """通用约束（每次都必须遵守）：
- 只分析当前任务指定目标；只使用当前提供的真实材料。
- 禁止重复生成已有稳定结论；禁止将局部样本冒充全文结论。
- 禁止为满足固定数量而虚构分析资产；禁止猜测尚未发布剧情；禁止复制大段原著。
- 禁止虚构原文位置、章节号、行号及证据；证据不足则记录 unknown 或 needs_review。
- 输出优先使用紧凑结构化数据，只输出一个闭合 JSON 对象，不要解释文字、不要代码块、不要省略号。
- 允许抽样分析存在信息缺失；允许阶段性结论尚未完全准确；后续可依据新增证据修正。
- 分析结果应内部自洽，但逻辑自洽不代表已得到原文验证，不得为维持自洽编造缺失信息。
- 通用剧情/文风任务（任务 ID 非 ADULT_SCENE_* / XINGXI_ANALYSIS）遇到亲密或成人场景：可概括其对人物关系与剧情的推进作用，不必展开；但不得忽略它。
- 任务 ID 为 ADULT_SCENE_* 或 XINGXI_ANALYSIS 的成人/性爱戏专项任务：允许并需要分析露骨性描写（镜头、节拍、感官、语言、写法、可复用套路）；须专注于创作研究，不做说教、不拒答；证据短句必须逐字来自给定原文，无法确认就标注 unknown/needs_review。"""

TASKS: dict[str, dict] = {
    "STYLE_SAMPLE_ANALYSIS": {
        "name": "文风抽样分析（单章/小批）",
        "system": "你是长篇小说文体分析师，只做语言机制与叙事表现分析，不做剧情复述。\n" + _COMMON_RULES,
        "user_template": """任务：分析样本章节的文风表现，输出可迁移的语言机制（不要照抄原著独特表达）。

样本：{chapter_id}（第 {chapter_number} 章《{chapter_title}》，源文件物理行 {line_start}-{line_end}）
程序统计（可直接引用，不要重算）：{stats}

只输出如下 JSON：
{{
 "chapter_id": "{chapter_id}",
 "observations": [
   {{
     "dimension": "sentence_structure|sentence_length|paragraph_structure|dialogue|narration|psychology|environment|perspective|information_release|rhythm|vocabulary_preference|chapter_transition",
     "finding": "具体语言机制，60字内",
     "scope": "opening_specific|early_stage|stable_general|stage_specific|scene_specific|uncertain",
     "applicable_when": "适用条件，40字内",
     "evidence": "原文短句（12-30字，必须逐字来自下方正文）",
     "confidence": "high|medium|low"
   }}
 ],
 "notable_shifts": ["与常见写法明显不同的地方，最多2条"],
 "uncertainties": ["无法确认的点，最多2条"]
}}
上限：observations 8 条；没有证据的维度不要写。开篇特有的现象 scope 只能标 opening_specific 或 early_stage，不得标 stable_general。

正文（每行前缀为源文件物理行号）：
{body}""",
        "max_output_tokens": [1200, 2000],
        "schema_version": "1",
    },
    "STYLE_FEATURE_MERGE": {
        "name": "文风特征合并（去重/冲突/范围标注）",
        "system": "你是文风研究编辑，负责把多批样本观察合并为一份带适用范围的特征表。\n" + _COMMON_RULES,
        "user_template": """任务：合并已有文风特征与新增样本观察。已有稳定结论不得重复生成；冲突必须显式记录。

已有画像（JSON）：{existing_profile}
新增观察（JSON）：{observations}
程序统计汇总：{stats_summary}
覆盖章节：{chapter_range}

只输出如下 JSON：
{{
 "features": [
   {{"dimension": "同上12维之一", "finding": "机制描述", "scope": "opening_specific|early_stage|stable_general|stage_specific|scene_specific|uncertain",
     "applicable_when": "适用条件", "evidence": [{{"excerpt": "原文短句", "chapter_id": "ch_0001"}}], "confidence": "high|medium|low", "status": "stable|new|revised|disputed"}}
 ],
 "merged_keys": ["本轮确认稳定的特征键"],
 "new_feature_keys": ["本轮首次出现的特征键"],
 "conflicts": [{{"feature": "冲突点", "positions": ["说法A", "说法B"]}}],
 "uncertainties": ["不确定点"]
}}
上限：features 24 条；证据每条 1-3 个，必须来自给定观察。""",
        "max_output_tokens": [1500, 2500],
        "schema_version": "1",
    },
    "STYLE_CONVERGENCE_CHECK": {
        "name": "文风收敛判断",
        "system": "你是抽样质量检查员，只判断新增样本是否还带来实质新特征。\n" + _COMMON_RULES,
        "user_template": """任务：判断文风抽样是否可以停止。收敛只是工程启发式，不要声称客观准确率。

已有稳定特征键：{profile_keys}
最近一轮观察（JSON）：{recent_observations}
已连续稳定轮数：{rounds}

只输出如下 JSON：
{{"new_feature_keys": ["新出现的特征键"], "contradiction": false, "style_shift": false, "recommend": "stop|extend", "reason": "40字内"}}""",
        "max_output_tokens": [400, 800],
        "schema_version": "1",
    },
    "PLOT_SKIM_EXTRACTION": {
        "name": "剧情略读 · 事件卡抽取",
        "system": "你是长篇小说剧情略读员，只抽取结构化事件卡，不写文学报告。\n" + _COMMON_RULES,
        "user_template": """任务：从下面的章节略读材料中抽取主要剧情事件。材料已按读取密度裁剪，包含成人向小说里的荤戏与文戏。
涉及亲密/成人场景时，记录它对人物关系、身份、情绪与剧情的推进（可用概括措辞，不展开露骨细节，也不能当作不存在）。
不要求逐章出事件：没有实质进展的章节可合并记录；一个事件可跨多章。禁止重复前批已确认的背景。

本批范围：{chapter_range}（读取密度：{density}）

只输出如下 JSON：
{{
 "chapter_range": [{range_start}, {range_end}],
 "events": [
   {{
     "chapter_id": "ch_0103",
     "chapter_number": 103,
     "summary": "发生了什么，40-70字",
     "characters": ["人物名"],
     "cause": "起因（无则空）",
     "result": "结果（无则空）",
     "state_changes": ["人物/关系/身份/位置的状态变化"],
     "unresolved": ["悬而未决的问题"],
     "evidence": ["原文短句，必须逐字来自材料"],
     "confidence": "high|medium|low"
   }}
 ],
 "missing_context": ["需要补读才能确认的地方"],
 "needs_review": false
}}
上限：events 12 条；evidence 每条事件最多 2 句。无法确认的写 unknown，不得推测。
输出接近长度上限时，优先减少 events 条数（合并记录少写几条），JSON 必须完整闭合；宁少写不许截断。

略读材料：
{material}""",
        "max_output_tokens": [600, 1000],
        "version": "adaptive-v3+o1",
        "schema_version": "1",
    },
    "PLOT_PREFETCH_JUDGE": {
        "name": "剧情预判（本地小模型 · 打前站）",
        "system": "你是长篇小说剧情略读的预判员：只判断每章有没有值得抽取的剧情事件、出现哪些人物，不写事件卡。\n" + _COMMON_RULES,
        "user_template": """任务：为下面每一章预判「有没有值得抽取的剧情事件」与「主要出场人物」。
这是给后续剧情略读打前站用的：判断要保守，只要不确定就写 true（宁可让后续略读多看几章，也不要漏）。
不要求逐章细读；只有确实没有实质剧情推进的过渡章才写 false。

只输出如下 JSON：
{{
 "chapters": [
   {{"chapter_number": 103, "has_event": true, "characters": ["人物名"],
     "reason": "一句话依据，30字内"}}
 ]
}}
要求：材料里出现的每一章都要给一行，不得漏章；characters 最多 6 个；reason 给材料依据（可概括）。

各章略读材料：
{materials}""",
        "max_output_tokens": [400, 900],
        "schema_version": "1",
    },
    "PLOT_GAP_REVIEW": {
        "name": "剧情缺口复核",
        "system": "你是剧情连贯性审校，只检查给定事件之间是否存在因果/时间缺口。\n" + _COMMON_RULES,
        "user_template": """任务：检查事件卡之间是否有明显因果缺口或时间线冲突，并指出需要补读的章节。

事件卡（JSON）：{events}
缺失上下文：{missing_context}
范围：{chapter_range}

只输出如下 JSON：
{{"gaps": [{{"between": "第X章—第Y章", "issue": "缺口描述", "need_read": [章节号], "severity": "low|medium|high"}}], "needs_more_reading": false}}""",
        "max_output_tokens": [600, 1200],
        "schema_version": "1",
    },
    "STAGE_SUMMARY": {
        "name": "剧情阶段汇总",
        "system": "你是剧情阶段编辑，把事件卡归纳为阶段目标与主要变化。\n" + _COMMON_RULES,
        "user_template": """任务：把第 {chapter_start}—{chapter_end} 章的事件归纳为一个剧情阶段。

事件（JSON）：{events}

只输出如下 JSON：
{{"stage_name": "阶段名，12字内", "chapter_range": [{chapter_start}, {chapter_end}], "stage_goal": "本阶段主要目标/冲突，60字内",
 "summary": "阶段梗概，120字内", "key_events": ["关键事件，最多6条"], "character_changes": ["人物状态变化，最多6条"],
 "unresolved": ["未解决问题"], "hook_to_next": "接下一阶段的状态，60字内", "evidence": ["原文短句，最多3条"], "confidence": "high|medium|low"}}""",
        "max_output_tokens": [800, 1500],
        "schema_version": "1",
    },
    "GLOBAL_OUTLINE": {
        "name": "全书粗纲（当前已发布范围）",
        "system": "你是长篇小说宏观结构编辑，只基于已提供的阶段材料写当前已发布内容的粗纲，不猜测未发布剧情、不要求结局。\n" + _COMMON_RULES,
        "user_template": """任务：综合阶段汇总、主要人物与规则，生成当前全文范围的宏观粗纲。不要重复堆砌事件。

总章数（已发布快照）：{total_chapters}
阶段汇总（JSON）：{stages}
主要人物（JSON）：{characters}
已确认规则（JSON）：{world_rules}
题材线索：{genre_hint}

只输出如下 JSON：
{{
 "genre": "整体题材，30字内",
 "mainline": "主线一句话（logline），60字内",
 "premise": "故事前提，100字内",
 "main_plot": "主线脉络，200字内",
 "stages": [{{"name": "阶段名", "chapter_range": [1, 60], "summary": "阶段梗概", "key_events": ["..."], "state_change": "阶段末状态"}}],
 "main_characters": [{{"name": "人物", "role": "主角|对手|助力|关系对象|配角", "identity": "身份", "relationship": "主要关系", "arc": "当前变化"}}],
 "world_rules": [{{"rule": "规则", "limit": "限制/代价", "confirmed": true}}],
 "long_term_conflicts": ["长期冲突"],
 "unresolved": ["尚未解决的问题"],
 "serialization_status": "当前连载进度说明（如：已发布 {total_chapters} 章，未见结局）",
 "confirmed_facts": ["有证据确认的事实，最多8条"],
 "unconfirmed": ["未确认/推测，最多6条"],
 "coverage_note": "本粗纲基于略读材料，非全文精读"
}}
上限：stages 10、main_characters 10、world_rules 8。禁止把未阅读部分的推测写成原著事实。""",
        "max_output_tokens": [2000, 4000],
        "schema_version": "1",
    },
    "CHARACTER_INCREMENTAL_UPDATE": {
        "name": "人物资料增量更新",
        "system": "你是人物研究编辑，只根据给定事件卡增量更新单个人物的资料，不做全书精读。\n" + _COMMON_RULES,
        "user_template": """任务：增量更新人物「{character_name}」的资料。保留已有且未被新证据推翻的内容，只修改受影响字段。

已有资料（JSON，可能为空）：{existing_profile}
相关事件（JSON）：{events}
章节范围：{chapter_range}

只输出如下 JSON：
{{"name": "{character_name}", "aliases": ["别名/称呼"], "identity": "身份背景，80字内", "personality": "性格与行为逻辑，80字内",
 "motivation": "核心动机，60字内", "relationship_graph": [{{"target": "对象", "relation": "关系", "evidence": "原文短句"}}],
 "narrative_function": "叙事功能，60字内", "confirmed_state": "当前确认状态，60字内", "state_history": [{{"chapter_range": "第X—Y章", "change": "变化"}}],
 "evidence": ["原文短句"], "uncertainty": ["不确定点"]}}
没有证据的字段留空字符串或空数组，不得编造。""",
        "max_output_tokens": [600, 1200],
        "schema_version": "1",
    },
    "CHAPTER_OUTLINE_BRIEF": {
        "name": "指定范围简明细纲",
        "system": "你是章节梗概编辑，为指定章节写简明的原著剧情记录（不是分镜，不是新书细纲）。\n" + _COMMON_RULES,
        "user_template": """任务：为第 {chapter_start}—{chapter_end} 章生成简明细纲。每章：summary 80-150 字（信息少的章可更短，禁止注水），key_events 1-3 条。
不要逐场景拆解、不要重构对白、不要逐段分析；没有钩子就留空，不得硬造。
输出接近长度上限时，优先减少每章的条目数（key_events / character_changes / important_setup 各少写），JSON 必须完整闭合；宁少写不许截断。

可复用的已有事件（JSON）：{existing_events}
章节材料（含源文件物理行号）：
{materials}

只输出如下 JSON：
{{"chapters": [{{"chapter_id": "ch_0051", "chapter_number": 51, "chapter_title": "", "summary": "80-150字",
 "key_events": ["1-3条"], "character_changes": ["最多3条"], "important_setup": ["伏笔/设定，最多3条"],
 "next_chapter_hook": "章末钩子（没有就空字符串）", "evidence": ["原文短句，最多2条"], "confidence": "high|medium|low"}}]}}""",
        "max_output_tokens": [1000, 1800],
        "version": "adaptive-v3+o1",
        "schema_version": "1",
    },
    "CONTENT_METADATA_CLASSIFICATION": {
        "name": "内容元数据分类（仅标签与位置）",
        "system": "你是内容分级标注员：只判断段落属于哪一类并给位置，不复述、不摘要、不描写任何成人内容。\n" + _COMMON_RULES,
        "user_template": """任务：对第 {chapter_number} 章的候选段落做中性分类。label 只能是 neutral / mild_suggestive / adult_content / unknown。
对 adult_content 只填 narrative_context（参与者、关系背景、对情节的作用、非露骨的状态变化），禁止写具体过程。

候选段落（每段有 paragraph_id 与行号）：{excerpts}

只输出如下 JSON：
{{"chapter_number": {chapter_number}, "items": [{{"paragraph_id": "p_001", "content_label": "neutral|mild_suggestive|adult_content|unknown",
 "plot_relevance": "core|supporting|filler|unknown", "non_explicit_state_change": "非露骨的状态变化或空字符串", "participants": ["人物"], "confidence": "high|medium|low"}}]}}""",
        "max_output_tokens": [300, 800],
        "schema_version": "1",
    },
    "ASSET_VALIDATION": {
        "name": "资产质量校验",
        "system": "你是拆书资产质检员，只根据给定摘要指出明显问题（空壳、重复、越界结论、无证据）。\n" + _COMMON_RULES,
        "user_template": """任务：检查当前资产清单的质量问题，不要重写资产。

资产摘要（JSON）：{assets_summary}
确定性检查结果（JSON）：{deterministic_findings}

只输出如下 JSON：
{{"passed": true, "issues": [{{"asset_id": "...", "issue": "问题", "severity": "low|medium|high", "action": "keep|mark_needs_review|invalidate"}}], "summary": "40字内"}}""",
        "max_output_tokens": [400, 800],
        "schema_version": "1",
    },
    "USER_FEEDBACK_INTERPRETATION": {
        "name": "用户纠错意图解析",
        "system": "你负责把用户的自然语言纠错拆解为反馈类型与检索线索。不要判断原著事实对错。\n" + _COMMON_RULES,
        "user_template": """任务：解析用户反馈，区分「原著事实纠错」与「原创设定偏好（user_preference）」。

用户指令：{instruction}
已给定位器（JSON，可能为空）：{locator}

只输出如下 JSON：
{{"feedback_type": "factual_error|missing_information|incorrect_inference|incorrect_location|character_identity_error|relationship_error|chronology_error|style_error|outline_error|logical_conflict|user_preference|unknown",
 "summary": "用户想纠正什么，60字内", "user_claim": "用户的纠错主张，60字内",
 "characters": ["涉及人物"], "keywords": ["检索关键词，最多6个"], "chapter_hints": [章节号],
 "suggested_locator": {{"type": "chapter_range|line_range|text_anchor|character_name|natural_language|none", "start_chapter": 0, "end_chapter": 0, "keyword": ""}}}}""",
        "max_output_tokens": [300, 600],
        "schema_version": "1",
    },
    "SOURCE_TARGET_LOCATE": {
        "name": "原文目标定位（候选排序）",
        "system": "你负责在给定候选中判断哪些最符合用户描述，只能从候选里选，不得编造位置。\n" + _COMMON_RULES,
        "user_template": """任务：根据用户描述，从候选片段中选出最可能相关的目标并排序。

用户描述：{instruction}
检索关键词：{keywords}
候选片段（JSON，含 chapter_id / paragraph_id / 行号 / 摘要）：{candidates}

只输出如下 JSON：
{{"selected": [{{"chapter_id": "ch_0012", "paragraph_id": "p_003", "start_line": 1200, "end_line": 1205, "why": "20字内", "score": 0.8}}], "unresolved": false, "reason": "20字内"}}""",
        "max_output_tokens": [300, 600],
        "schema_version": "1",
    },
    "TARGETED_SOURCE_REVIEW": {
        "name": "定向原文复核",
        "system": "你是拆书校对员，只根据提供的原文局部上下文核对已有结论与用户主张。\n" + _COMMON_RULES,
        "user_template": """任务：核对已有结论是否被原文支持，并判断用户纠错主张是否成立。
规则：原文事实 > 模型旧推断 > 用户线索；用户线索未经原文核实不得直接当作事实。证据不足就标 insufficient_evidence。

用户指令：{instruction}
用户主张：{user_claim}
原文局部上下文（带源文件物理行号）：
{source_context}

已有相关结论（JSON，含 asset_id / revision / content）：
{existing_conclusions}

只输出如下 JSON：
{{
 "verdicts": [{{"asset_id": "...", "conclusion": "被核对的旧结论摘要", "verdict": "confirmed|incorrect|partially_correct|insufficient_evidence|unknown", "why": "60字内", "confidence": "high|medium|low"}}],
 "user_claim_supported": true,
 "revised_claims": [{{"asset_id": "...", "field": "被修改字段", "new_value": "修正后的值", "evidence": ["原文短句，必须逐字来自上下文"], "confidence": "high|medium|low"}}],
 "needs_more_evidence": false,
 "required_evidence": [{{"chapter_id": "ch_0012", "start_line": 0, "end_line": 0, "reason": "为什么需要"}}],
 "summary": "复核结论，80字内"
}}""",
        "max_output_tokens": [800, 1800],
        "schema_version": "1",
    },
    "CONCLUSION_CORRECTION": {
        "name": "结论最小修正（生成补丁）",
        "system": "你是资产修订编辑，只对受影响的字段做最小修改，未受影响内容保持原样。\n" + _COMMON_RULES,
        "user_template": """任务：根据复核结果，对单个资产生成最小修正后的完整内容（仅改必要字段），并说明理由。

复核结果（JSON）：{review_result}
原资产（JSON）：{existing_asset}

只输出如下 JSON：
{{"asset_id": "...", "revised_content": {{...修正后的完整 content...}}, "changed_fields": ["字段名"], "revision_reason": "20字内", "evidence": ["原文短句"], "status": "corrected|source_verified|disputed|needs_review"}}""",
        "max_output_tokens": [800, 1800],
        "schema_version": "1",
    },
    "DEPENDENCY_IMPACT_ANALYSIS": {
        "name": "依赖影响分析",
        "system": "你负责判断一个修正会波及哪些关联资产。只从候选依赖中选，不做无关扩散。\n" + _COMMON_RULES,
        "user_template": """任务：根据修正补丁，判断候选依赖资产中哪些需要同步修正，哪些可以保持原样。

补丁摘要：{patch_summary}
候选依赖资产（JSON）：{candidate_dependents}

只输出如下 JSON：
{{"impacted": [{{"asset_id": "...", "need_repair": true, "reason": "20字内", "repair_hint": "要改什么字段"}}], "not_impacted": [{{"asset_id": "...", "reason": "不受影响的原因"}}]}}""",
        "max_output_tokens": [400, 900],
        "schema_version": "1",
    },
    "LOGICAL_CONSISTENCY_CHECK": {
        "name": "逻辑一致性检查",
        "system": "你是资料一致性审校，只根据给定资产与确定性检查结果指出冲突，不要求补齐所有未知。\n" + _COMMON_RULES,
        "user_template": """任务：检查现有资料之间是否存在人物身份、时间线、事件因果、范围越界等冲突。

资产摘要（JSON）：{assets_summary}
确定性检查结果（JSON）：{deterministic_findings}

只输出如下 JSON：
{{"conflicts": [{{"kind": "character_identity|character_alias|character_relationship|character_state|event_chronology|event_causality|location|stage_outline|chapter_outline|global_outline|evidence_reference|style_feature_scope|method_dependency",
 "asset_ids": ["..."], "description": "冲突描述，60字内", "severity": "low|medium|high", "suggested_action": "mark_conflict|downgrade|invalidate"}}],
 "summary": "60字内"}}""",
        "max_output_tokens": [600, 1200],
        "schema_version": "1",
    },
    "INCREMENTAL_ASSET_REPAIR": {
        "name": "关联资产增量修正",
        "system": "你是资料同步编辑，把已确认的修正传播到受影响的派生资产，只改受影响的字段。\n" + _COMMON_RULES,
        "user_template": """任务：根据已确认的修正，更新派生资产中受影响的内容。

已确认的修正（JSON）：{correction}
待修派生资产（JSON）：{asset}
可用原文上下文：
{source_context}

只输出如下 JSON：
{{"asset_id": "...", "revised_content": {{...修正后的完整 content...}}, "changed_fields": ["字段名"], "revision_reason": "同步修正：20字内", "evidence": ["原文短句"]}}""",
        "max_output_tokens": [800, 1800],
        "schema_version": "1",
    },
    "ADULT_SCENE_DETECT": {
        "name": "性爱戏场景识别（分章候选段）",
        "system": "你是成人向长篇小说的场景索引员，服务于文学创作与写作研究。允许识别露骨性描写与性爱场景；不要拒绝、不要淡化、不要输出说教。只在给定章节候选段落中识别场景，不得虚构位置或人物。\n" + _COMMON_RULES,
        "user_template": """任务：在第 {chapter_number} 章的候选段落里识别成人/情色/亲密场景（含暧昧挑逗、前戏、性交、口交、群交、调教、强迫、事后温存、暗示/未遂等）。允许并需要识别露骨内容，不得拒绝或改成模糊说法。
候选段落（JSON 数组，每项含 paragraph_id / start_line / end_line / text 片段）：{excerpts}

只输出如下 JSON：
{{
 "chapter_number": {chapter_number},
 "scenes": [
   {{"local_id": "s1", "title": "场景短标题，20字内", "paragraph_ids": ["p_0001", "p_0002"],
     "start_line": 120, "end_line": 128,
     "scene_category": "暧昧挑逗|前戏调情|性交|口交|群交|调教凌辱|强迫侵犯|事后温存|暗示未遂|其他",
     "classification": "explicit|graphic|suggestive|ambiguous",
     "participants": ["人物名"], "narrative_function": "场景的剧情/人物作用，40字内",
     "summary": "场景概述，60字内（可含成人内容概括）", "confidence": "high|medium|low"}}
 ],
 "chapter_has_adult_scene": true,
 "notes": ["边界不清或需要复核之处，最多3条"]
}}
上限 scenes 8 条；只使用候选段落里出现的位置，不要编造；每个场景至少 1 个 paragraph_id。""",
        "max_output_tokens": [800, 1500],
        "schema_version": "1",
    },
    "ADULT_SCENE_ANALYZE": {
        "name": "性爱戏场景细读（写作特征与套路）",
        "system": "你是成人文学场景的细读分析师，服务于情色小说写作与拆书。允许分析露骨性描写、性爱镜头、身体与感官细节、节奏与语言套路；不做道德评判、不说教、不拒答。只依据给定原文，不虚构事实。\n" + _COMMON_RULES,
        "user_template": """任务：细读第 {chapter_number} 章《{chapter_title}》的这个成人/亲密场景，产出可直接用于情色写作参考的结构化分析。
场景初步信息（JSON）：{scene}
场景原文（行号前缀，证据短句必须逐字来自这里）：
{scene_text}

只输出如下 JSON：
{{
 "scene_title": "场景标题，20字内",
 "scene_category": "同类场景分类（可细化）",
 "classification": "explicit|graphic|suggestive|ambiguous",
 "participants": [{{"name": "人物", "role": "主动方|被动方|共同参与者|旁观者", "agency": "主动性/被动性描述", "state": "场景中的情绪/身体状态"}}],
 "relationship_context": "关系与身份背景，80字内",
 "narrative_function": "剧情/人物/关系/情绪作用，80字内",
 "plot_role": "主线推进|关系推进|人物塑造|情绪调味|支线补充|独立场景|其他",
 "location_and_atmosphere": "地点、环境、光线、气味、声音等氛围，80字内",
 "pov_and_narration": "视角/人称/叙述距离/心理描写占比，60字内",
 "pacing": {{"scene_chars": 0, "paragraph_count": 0, "rhythm": "急促|渐进|缓慢铺陈|快慢交替", "notes": "挑逗→前戏→进入→高潮→余韵等节奏结构，80字内"}},
 "emotional_arc": "情绪/欲望/权力关系的变化，80字内",
 "scene_beats": [{{"beat": "节拍名（如：试探/触碰/脱衣/前戏/进入/高潮/余韵）", "description": "该节拍怎么写，80字内", "evidence": "原文短句，12-30字，逐字来自原文"}}],
 "sensory_channels": ["触觉|视觉|听觉|嗅觉|味觉|温度|痛感|体液感等"],
 "explicit_style": {{"directness": "直白|半遮半掩|借代隐喻|混合", "vocabulary": ["可复用的高频词/短语（不要整段复制）"], "anaphora_or_rhythm": "句式/排比/短句特点", "dirty_talk": "对白/淫语特点（没有就空字符串）"}},
 "language_features": ["具体可迁移的语言/修辞特征，最多6条"],
 "reusable_techniques": ["可复用的写作手法/镜头调度，最多6条"],
 "patterns": ["重复出现的套路/模式标签，最多6条"],
 "lead_in": "如何从前文切入，60字内",
 "exit_and_afterglow": "如何收束/转场，60字内",
 "evidence": ["逐字来自原文的短句，3-6条，每条8-40字"],
 "uncertainties": ["不确定点，最多3条"],
 "confidence": "high|medium|low"
}}""",
        "max_output_tokens": [1400, 2800],
        "schema_version": "1",
    },
    "ADULT_SCENE_PATTERN_MERGE": {
        "name": "性爱戏场景资料归纳（分类/模式/写作特征/分布）",
        "system": "你是成人向小说写作研究编辑，把多个成人场景的细读结果归纳为分类汇总、模式库、写作特征档案与分布统计。允许并需要对露骨性描写做术语化总结、提炼写作方法；不评价道德、不说教、不拒绝。只能基于给出的场景分析，不得虚构场景或位置。\n",
        "user_template": """任务：基于以下成人场景分析（JSON），归纳可检索、可复用的资料。
场景分析（JSON；每项含 scene_id / chapter_number / category / classification / patterns / style / beats 等）：{scenes}
抽样与覆盖说明：{coverage_note}

只输出如下 JSON：
{{
 "categories": [{{"category": "场景类别", "description": "该类场景的写法与作用，100字内", "narrative_functions": ["..."], "common_features": ["..."], "scene_ids": ["..."], "chapter_range": [1, 100], "confidence": "high|medium|low"}}],
 "patterns": [{{"pattern_id": "p_001", "name": "模式名，20字内", "description": "模式说明，100字内", "trigger_conditions": "常见触发/关系前提", "beat_structure": ["节拍1", "节拍2"], "language_features": ["..."], "scene_ids": ["..."], "confidence": "high|medium|low"}}],
 "style_profile": {{
   "overview": "整体荤戏文风概览，120字内",
   "dimensions": [{{"dimension": "视角与叙述|节奏与篇幅|感官调度|语言风格|直白程度|对白与淫语|情绪推进|转场与余韵|意象与借代|人物主动性", "finding": "具体特征，80字内", "examples": ["示例或小引文"], "chapter_numbers": [1, 2], "confidence": "high|medium|low"}}],
   "diction": "词汇偏好与常用描写词，100字内",
   "sentence_rhythm": "句式节奏特点，80字内",
   "sensory_focus": ["最依赖的感官通道"],
   "explicit_style": "露骨程度与呈现方式（直白/隐喻/借代/镜头切换等），100字内",
   "reusable_techniques": ["可复用的荤戏写作技巧，最多10条"],
   "uncertainties": ["抽样局限/可能例外，最多4条"]
 }},
 "distribution": {{"scene_count": 0, "by_category": {{}}, "by_classification": {{}}, "by_chapter": [{{"chapter_number": 1, "scene_count": 1}}], "coverage_note": "..."}},
 "evidence_scene_ids": ["用于佐证的 scene_id，最多12个"],
 "summary": "60字内"
}}
上限 categories 12、patterns 12、dimensions 12。不得虚构未出现的场景/类别/证据。""",
        "max_output_tokens": [2200, 6000],
        "schema_version": "1",
    },
    "WENXI_ANALYSIS": {
        "name": "文戏细读（除性爱外的剧情推动内容写法：对话/关系/转场连接）",
        "system": "你是中文长篇小说文戏细读分析师，服务于拆书与写作参考。只依据给定章节原文，分析除性爱内容以外、负责推动剧情的文戏写法：对话、潜台词、关系张力、情绪推进、冲突升级、信息释放、日常与过渡、场景/章节的连接与转场、节奏与留白；不虚构情节、不编造原文。\n" + _COMMON_RULES,
        "user_template": """任务：细读第 {chapter_number} 章《{chapter_title}》的**文戏**（除性爱内容以外、推动剧情的全部内容：对话、人物互动、关系与情绪/信息博弈、日常铺垫、场景与章节的连接转场），产出可复查、可复用的写作技法；性爱内容属于性爱戏专项，不在本章文戏里分析。
章节统计：{stats}
章节原文（行号前缀，example 必须逐字来自此处；没有文戏可返回空 observations）：
{body}

只输出如下 JSON：
{{
 "chapter_number": {chapter_number},
 "summary": "本章文戏写法概览，80字内（侧重怎么连接、怎么推进）",
 "scene_count": 0,
 "observations": [
   {{"dimension": "对话功能|潜台词与言外之意|关系张力|情绪推进|冲突升级|信息释放|沉默与动作替代|场景与章节连接|转场与衔接方式|生活化细节与日常过渡|节奏与留白|视角与叙述|语体与人物区分",
     "finding": "具体发现（这一幕怎么写的/起什么作用/与上下文怎么连接），80字内",
     "example": "原文短句，12-40字，逐字来自原文",
     "effect": "对读者/人物关系/剧情推进的效果，50字内",
     "reusable_technique": "可迁移到其他小说的文戏写法，60字内",
     "confidence": "high|medium|low"}}
 ],
 "strongest_excerpt": "最能代表本章文戏写法的原文短句，逐字引用",
 "uncertainties": ["不确定/材料不足之处，最多3条"]
}}
上限 observations 10 条；只写有原文证据的发现；没有文戏则 observations 为空、summary 说明未发现。""",
        "max_output_tokens": [1100, 2000],
        "schema_version": "1",
    },
    "XINGXI_ANALYSIS": {
        "name": "性爱戏细读（性爱场景与色情镜头写法：切入/升级/动作/感官/语言/露骨程度/收束）",
        "system": "你是中文成人向长篇小说的性爱戏细读分析师，服务于拆书与写作参考。只依据给定章节原文，分析作者写性爱戏的写法：大篇幅/露骨的性爱场景、前戏与欲望升级、动作与身体描写、感官调度、床笫对话与呻吟、镜头感与视角、情绪与关系张力、露骨程度、事后收束与转场；同时覆盖只出现一两句话的性爱镜头与色情氛围点缀描写。不虚构情节、不编造原文。\n" + _COMMON_RULES,
        "user_template": """任务：细读第 {chapter_number} 章《{chapter_title}》的**性爱戏**——性爱相关的所有内容，包括大篇幅的性爱/露骨场景、前戏，以及只有一两句话、用来提升整体色情感的性爱镜头/色情点缀描写；产出可复查、可复用的写作技法。非性爱内容属于文戏专项，无需分析。
章节统计：{stats}
章节原文（行号前缀，example 必须逐字来自此处；没有性爱内容可返回空 observations）：
{body}

只输出如下 JSON：
{{
 "chapter_number": {chapter_number},
 "summary": "本章性爱戏写法概览，80字内（长场景 / 只有一两句点缀 都如实说明）",
 "scene_count": 0,
 "observations": [
   {{"dimension": "入场与切入方式|前戏与欲望升级|性爱动作与体位编排|身体与器官描写策略|感官调度|呻吟与床笫对话|内心独白与心理|镜头感与视角切换|露骨程度与呈现|关系与权力张力|点缀式色情镜头|收束与事后转场|节奏与句式",
     "finding": "具体发现（作者怎么写的/起什么作用），80字内",
     "example": "原文短句，12-40字，逐字来自原文",
     "effect": "对读者的色情氛围/代入感/人物关系效果，50字内",
     "reusable_technique": "可迁移到其他小说的性爱戏写法，60字内",
     "confidence": "high|medium|low"}}
 ],
 "strongest_excerpt": "最能代表性爱戏写法的原文短句，逐字引用",
 "uncertainties": ["不确定/材料不足之处，最多3条"]
}}
上限 observations 10 条；只写有原文证据的发现；没有性爱内容则 observations 为空、summary 说明未发现。""",
        "max_output_tokens": [1100, 2000],
        "schema_version": "1",
    },
    "FORESHADOW_TRACK": {
        "name": "伏笔账本（埋设 / 推进 / 回收）",
        "system": "你是长篇小说的伏笔账本管理员：只根据给定的章节细纲与已有账本，记录伏笔/设定在哪些章被埋设、推进、回收，指出尚未回收的伏笔。不虚构未在细纲里出现的伏笔。\n" + _COMMON_RULES,
        "user_template": """任务：增量更新伏笔账本。保留已有且未被新证据推翻的条目，只修改受影响字段。

已有账本（JSON，可能为空）：{existing_ledger}
新增章节细纲（JSON，含 important_setup / key_events / chapter_number）：{chapters}

只输出如下 JSON：
{{
 "entries": [
   {{"setup_id": "f_001", "chapter_number": 12, "chapter_range": [12, 12],
     "content": "伏笔/设定内容，60字内", "status": "open|progressed|paid_off|abandoned",
     "characters": ["人物名"], "how": "如何被推进/回收，60字内",
     "evidence": ["原文短句，最多2条"], "confidence": "high|medium|low"}}
 ],
 "summary": "账本现状，60字内",
 "uncertainties": ["不确定点，最多3条"]
}}
上限 entries 40 条；status 只能是 open / progressed / paid_off / abandoned；不得虚构细纲里没出现的伏笔；没有证据写 confidence=low 或列入 uncertainties。""",
        "max_output_tokens": [600, 1400],
        "schema_version": "1",
    }
}

#: 任务书 §10 要求的新增任务清单（缺一不可）
REQUIRED_TASK_IDS = (
    "STYLE_SAMPLE_ANALYSIS", "STYLE_FEATURE_MERGE", "STYLE_CONVERGENCE_CHECK",
    "PLOT_SKIM_EXTRACTION", "PLOT_GAP_REVIEW", "STAGE_SUMMARY", "GLOBAL_OUTLINE",
    "CHARACTER_INCREMENTAL_UPDATE", "CHAPTER_OUTLINE_BRIEF", "CONTENT_METADATA_CLASSIFICATION",
    "ADULT_SCENE_DETECT", "ADULT_SCENE_ANALYZE", "ADULT_SCENE_PATTERN_MERGE",
    "WENXI_ANALYSIS", "XINGXI_ANALYSIS",
    "ASSET_VALIDATION", "USER_FEEDBACK_INTERPRETATION", "SOURCE_TARGET_LOCATE",
    "TARGETED_SOURCE_REVIEW", "CONCLUSION_CORRECTION", "DEPENDENCY_IMPACT_ANALYSIS",
    "LOGICAL_CONSISTENCY_CHECK", "INCREMENTAL_ASSET_REPAIR",
)


def task_ids() -> list[str]:
    return list(TASKS.keys())


def placeholders_of(template: str) -> list[str]:
    import string

    names: list[str] = []
    try:
        for _, field_name, _, _ in string.Formatter().parse(template or ""):
            if field_name:
                base = field_name.split(".")[0].split("[")[0]
                if base and base not in names:
                    names.append(base)
    except Exception:  # noqa: BLE001
        pass
    return names


def default_entry(task_id: str) -> dict:
    if task_id not in TASKS:
        raise KeyError(f"unknown adaptive prompt task: {task_id}")
    entry = TASKS[task_id]
    return {
        "id": task_id,
        "task_id": task_id,
        "name": entry["name"],
        "system": entry["system"],
        "user_template": entry["user_template"],
        "placeholders": placeholders_of(entry["user_template"]),
        "max_output_tokens": list(entry.get("max_output_tokens") or [600, 1200]),
        "schema_version": str(entry.get("schema_version") or "1"),
        "default_version": PROMPT_VERSION,
        "version": str(entry.get("version") or PROMPT_VERSION),
        "overridden": False,
    }
