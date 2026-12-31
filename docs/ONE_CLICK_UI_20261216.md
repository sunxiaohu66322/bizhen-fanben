# 一键全分析 · 四页简化版（2026-12-16）

## 页面（/dashboard 单页四栏）
1. 一键分析：顶部导入书籍（上传即入库） + 选书 + 「一键全分析」 + 「智能补齐」 + 9 步进度 + 五个成果速览卡。
2. 详细内容：整体风格 / 文戏 / 武戏 / 荤戏 / 自适应拆书 / 导出包 六个子栏，统一展示已有资产，支持生成并下载初始导出包。
3. 提示词库：读取 /api/v1/adaptive/prompts（当前 23 个，含 WENXI_ANALYSIS、WUXI_ANALYSIS），可修改 system / user_template / max_output_tokens 并保存覆盖，支持恢复默认；以后新增任务自动落在「其他 / 后续扩展」组。
4. 资料管理：原资料管理能力（保留 / 待删 / 删除 / 批量清空待删）并加「查看成果」跳转；不再在顶部显示旧版自适应/长篇分析/拆书提示词等分散入口。

## 新增/修改的后端
- 新增 app/api/routes/oneclick.py：POST /books/{id}/analyze-all（完整 9 步一键链）、POST /books/{id}/analyze-all/fill（只补缺失步骤）、GET /books/{id}/analyze-all/status（聚合整体风格/文戏/武戏/荤戏/自适应成果与步骤进度）、GET /books/{id}/analyze-all/missing。
- 新增 app/services/adaptive/craft_scene.py + 提示词 WENXI_ANALYSIS / WUXI_ANALYSIS：逐章细读文戏（对话/潜台词/关系张力/情绪推进/冲突升级等）与武戏（动作编排/力量与空间/节奏句式/镜头感/代价等），证据回查原文（引文逐字 verify_excerpt），产出 wenxi_chapter / wuxi_chapter + wenxi_profile / wuxi_profile。
- runner 新增 CRAFT_SCENE 任务，默认完整链 9 步：PREPROCESS → STYLE_SAMPLE → PLOT_SKIM → STAGE_SUMMARY → GLOBAL_OUTLINE → CHARACTER_UPDATE → OUTLINE_RANGE → ADULT_SCENE → CRAFT_SCENE。
- export_pkg 增加 拆书资料/文戏武戏分析.json/.md 与 manifest.craftScene；原有成人场景/文风/大纲/细纲/人物一起打包。
- 智能补齐判断：按各步目标资产是否已产出（人物任务完成但未达人物门槛也算完成，避免反复重跑），只把缺失步骤排进流水线；已存在且进行中的流水线不会重复启动。
- dashboard/index.html 全面替换为上述四页单页应用；旧页面文件与旧 API 保留兼容，但新首页不再展示旧入口。

## 实测（真实 8010 / moex / PostgreSQL）
- 单测：67 passed（含新增 craft_scene 3 项 + 提示词 23 项断言）。
- Book #13（单章合成验收书，上传后直接 POST /analyze-all）：9 步全部 done；文戏 10 条观察/10 条原文已核/1 个维度；武戏 7 条观察/6 条已核/7 个维度；全链页面 active=false、missing=[]。
- Book #11（已有普通书）「智能补齐」：只自动补 ADULT_SCENE（从 paused 补为 done，0 场景 + 分布资产）与 CRAFT_SCENE（文戏 3 条观察全已核，武戏 0 观察因样本首章无武戏）；补齐后 missing=[]，再点无操作返回「所有步骤都已有成果，无需补齐」。
- Book #13 initial 导出 validation.passed=True，包含 拆书资料/文戏武戏分析.json / .md、yxh-pack.zip。
- /dashboard 返回 200，title「笔阵 · 拆书工坊」，4 个 data-view 导航；prompt 接口 23 个任务；JS 通过 node --check。
