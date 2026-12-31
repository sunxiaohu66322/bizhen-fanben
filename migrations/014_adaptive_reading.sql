-- V3.0 自适应抽样拆书与增量分析（NOVEL-RAG-ADAPTIVE-READING-V3）
-- 只新增表，不改动 books / chapters / longform_* 的任何列与数据。
-- 所有表带 ar_ 前缀（adaptive reading），与旧 longform 流水线并存。

-- 0) 通用 KV 配置（阅读模式/抽样参数/修正预算/一致性报告快照）
CREATE TABLE IF NOT EXISTS ar_config (
    scope      TEXT NOT NULL DEFAULT 'global',
    key        TEXT NOT NULL,
    value      JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (scope, key)
);

-- 1) 源快照
CREATE TABLE IF NOT EXISTS ar_snapshots (
    id                 BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    book_id            BIGINT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    source_hash        TEXT NOT NULL,
    source_path        TEXT NOT NULL DEFAULT '',
    total_chapters     INTEGER NOT NULL DEFAULT 0,
    total_chars        BIGINT NOT NULL DEFAULT 0,
    total_lines        INTEGER NOT NULL DEFAULT 0,
    publication_status TEXT NOT NULL DEFAULT 'unknown'
        CHECK (publication_status IN ('unknown','ongoing','completed')),
    meta               JSONB NOT NULL DEFAULT '{}'::jsonb,
    imported_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_ar_snapshot UNIQUE (book_id, source_hash)
);

-- 2) 章节位置索引（稳定 chapter_id + 物理行号 + 字符偏移）
CREATE TABLE IF NOT EXISTS ar_chapters (
    id                BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    snapshot_id       BIGINT NOT NULL REFERENCES ar_snapshots(id) ON DELETE CASCADE,
    book_id           BIGINT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    chapter_id        TEXT NOT NULL,
    chapter_number    INTEGER NOT NULL,
    chapter_occurrence INTEGER NOT NULL DEFAULT 1,
    chapter_title     TEXT NOT NULL DEFAULT '',
    chapter_hash      TEXT NOT NULL DEFAULT '',
    word_count        INTEGER NOT NULL DEFAULT 0,
    char_count        INTEGER NOT NULL DEFAULT 0,
    start_line        INTEGER NOT NULL DEFAULT 1,
    end_line          INTEGER NOT NULL DEFAULT 1,
    start_offset      BIGINT NOT NULL DEFAULT 0,
    end_offset        BIGINT NOT NULL DEFAULT 0,
    duplicate_candidate BOOLEAN NOT NULL DEFAULT FALSE,
    duplicate_of      TEXT NOT NULL DEFAULT '',
    text              TEXT NOT NULL DEFAULT '',
    meta              JSONB NOT NULL DEFAULT '{}'::jsonb,
    CONSTRAINT uq_ar_chapter UNIQUE (snapshot_id, chapter_id)
);
CREATE INDEX IF NOT EXISTS idx_ar_chapters_book ON ar_chapters (book_id, snapshot_id, chapter_number);

-- 2.1) 段落索引（行号/偏移映射，定位与回读的最小单位）
CREATE TABLE IF NOT EXISTS ar_paragraphs (
    id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    snapshot_id    BIGINT NOT NULL REFERENCES ar_snapshots(id) ON DELETE CASCADE,
    book_id        BIGINT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    chapter_id     TEXT NOT NULL,
    paragraph_id   TEXT NOT NULL,
    paragraph_index INTEGER NOT NULL,
    start_line     INTEGER NOT NULL,
    end_line       INTEGER NOT NULL,
    start_offset   BIGINT NOT NULL,
    end_offset     BIGINT NOT NULL,
    local_start    INTEGER NOT NULL,
    local_end      INTEGER NOT NULL,
    text_hash      TEXT NOT NULL DEFAULT '',
    CONSTRAINT uq_ar_paragraph UNIQUE (snapshot_id, paragraph_id)
);
CREATE INDEX IF NOT EXISTS idx_ar_paragraphs_chapter ON ar_paragraphs (snapshot_id, chapter_id, paragraph_index);

-- 3) 阅读任务（独立任务、可暂停/续跑、带游标）
CREATE TABLE IF NOT EXISTS ar_tasks (
    task_id       TEXT PRIMARY KEY,
    book_id       BIGINT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    snapshot_id   BIGINT,
    task_type     TEXT NOT NULL,
    reading_mode  TEXT NOT NULL DEFAULT 'adaptive_fast',
    target_range  JSONB NOT NULL DEFAULT '{}'::jsonb,
    status        TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','running','paused','completed','failed','cancelled')),
    progress      JSONB NOT NULL DEFAULT '{}'::jsonb,
    resume_cursor JSONB NOT NULL DEFAULT '{}'::jsonb,
    priority      INTEGER NOT NULL DEFAULT 0,
    result        JSONB,
    error         TEXT NOT NULL DEFAULT '',
    elapsed_ms    BIGINT NOT NULL DEFAULT 0,
    meta          JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at   TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_ar_tasks_book ON ar_tasks (book_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_ar_tasks_status ON ar_tasks (status, task_type);

-- 4) 章节阅读状态（覆盖率语义分开记录）
CREATE TABLE IF NOT EXISTS ar_chapter_read_state (
    snapshot_id      BIGINT NOT NULL REFERENCES ar_snapshots(id) ON DELETE CASCADE,
    chapter_id       TEXT NOT NULL,
    book_id          BIGINT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    scanned          BOOLEAN NOT NULL DEFAULT FALSE,
    skimmed          BOOLEAN NOT NULL DEFAULT FALSE,
    sampled          BOOLEAN NOT NULL DEFAULT FALSE,
    deep_read        BOOLEAN NOT NULL DEFAULT FALSE,
    outline_generated BOOLEAN NOT NULL DEFAULT FALSE,
    metadata_indexed BOOLEAN NOT NULL DEFAULT FALSE,
    reviewed         BOOLEAN NOT NULL DEFAULT FALSE,
    corrected        BOOLEAN NOT NULL DEFAULT FALSE,
    skim_chars       INTEGER NOT NULL DEFAULT 0,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (snapshot_id, chapter_id)
);

-- 5) 证据引用（行号/偏移由程序计算，不接受模型估算）
CREATE TABLE IF NOT EXISTS ar_evidence (
    evidence_id   TEXT PRIMARY KEY,
    book_id       BIGINT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    snapshot_id   BIGINT NOT NULL,
    chapter_id    TEXT NOT NULL,
    start_line    INTEGER NOT NULL DEFAULT 0,
    end_line      INTEGER NOT NULL DEFAULT 0,
    start_offset  BIGINT NOT NULL DEFAULT 0,
    end_offset    BIGINT NOT NULL DEFAULT 0,
    excerpt       TEXT NOT NULL DEFAULT '',
    verified      BOOLEAN NOT NULL DEFAULT FALSE,
    evidence_hash TEXT NOT NULL DEFAULT '',
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_ar_evidence_book ON ar_evidence (book_id, snapshot_id, chapter_id);

-- 6) 资产（稳定 asset_id + 版本号；旧版本保留，不物理删除）
CREATE TABLE IF NOT EXISTS ar_assets (
    asset_id        TEXT NOT NULL,
    revision        INTEGER NOT NULL DEFAULT 1,
    book_id         BIGINT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    snapshot_id     BIGINT,
    asset_type      TEXT NOT NULL,
    asset_key       TEXT NOT NULL DEFAULT '',
    title           TEXT NOT NULL DEFAULT '',
    content         JSONB NOT NULL DEFAULT '{}'::jsonb,
    scope           JSONB NOT NULL DEFAULT '{}'::jsonb,
    confidence      TEXT NOT NULL DEFAULT 'medium',
    status          TEXT NOT NULL DEFAULT 'provisional'
        CHECK (status IN ('provisional','supported','source_verified','disputed',
                          'needs_review','corrected','superseded','invalidated','stale')),
    evidence_refs   JSONB NOT NULL DEFAULT '[]'::jsonb,
    supersedes      TEXT NOT NULL DEFAULT '',
    revision_reason TEXT NOT NULL DEFAULT '',
    review_status   TEXT NOT NULL DEFAULT 'unverified',
    actor           TEXT NOT NULL DEFAULT 'system',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (asset_id, revision)
);
CREATE INDEX IF NOT EXISTS idx_ar_assets_book ON ar_assets (book_id, asset_type, status);
CREATE INDEX IF NOT EXISTS idx_ar_assets_key ON ar_assets (book_id, asset_key);

-- 7) 资产依赖（轻量传播：只标候选，实际影响按证据/字段变更确定）
CREATE TABLE IF NOT EXISTS ar_asset_dependencies (
    dependency_id   TEXT PRIMARY KEY,
    book_id         BIGINT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    source_asset_id TEXT NOT NULL,
    target_asset_id TEXT NOT NULL,
    dependency_type TEXT NOT NULL DEFAULT 'derived_from',
    source_revision INTEGER NOT NULL DEFAULT 0,
    target_revision INTEGER NOT NULL DEFAULT 0,
    status          TEXT NOT NULL DEFAULT 'fresh'
        CHECK (status IN ('fresh','stale','repaired','ignored')),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_ar_dependency UNIQUE (source_asset_id, target_asset_id, dependency_type)
);
CREATE INDEX IF NOT EXISTS idx_ar_dependency_source ON ar_asset_dependencies (source_asset_id);
CREATE INDEX IF NOT EXISTS idx_ar_dependency_target ON ar_asset_dependencies (target_asset_id);

-- 8) 事件库（剧情略读产出，可检索、可复用）
CREATE TABLE IF NOT EXISTS ar_events (
    event_id     TEXT PRIMARY KEY,
    book_id      BIGINT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    snapshot_id  BIGINT NOT NULL,
    chapter_id   TEXT NOT NULL,
    chapter_number INTEGER NOT NULL DEFAULT 0,
    summary      TEXT NOT NULL DEFAULT '',
    characters   JSONB NOT NULL DEFAULT '[]'::jsonb,
    cause        TEXT NOT NULL DEFAULT '',
    result       TEXT NOT NULL DEFAULT '',
    state_changes JSONB NOT NULL DEFAULT '[]'::jsonb,
    unresolved   JSONB NOT NULL DEFAULT '[]'::jsonb,
    evidence_refs JSONB NOT NULL DEFAULT '[]'::jsonb,
    confidence   TEXT NOT NULL DEFAULT 'medium',
    asset_id     TEXT NOT NULL DEFAULT '',
    needs_review BOOLEAN NOT NULL DEFAULT FALSE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_ar_events_book ON ar_events (book_id, chapter_number);

-- 9) 内容元数据索引（仅分类 + 位置 + 非露骨情节背景；独立任务）
CREATE TABLE IF NOT EXISTS ar_content_index (
    scene_id       TEXT PRIMARY KEY,
    book_id        BIGINT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    snapshot_id    BIGINT NOT NULL,
    chapter_id     TEXT NOT NULL,
    chapter_number INTEGER NOT NULL DEFAULT 0,
    source_hash    TEXT NOT NULL DEFAULT '',
    start_offset   BIGINT NOT NULL DEFAULT 0,
    end_offset     BIGINT NOT NULL DEFAULT 0,
    start_line     INTEGER NOT NULL DEFAULT 0,
    end_line       INTEGER NOT NULL DEFAULT 0,
    content_label  TEXT NOT NULL DEFAULT 'neutral'
        CHECK (content_label IN ('neutral','mild_suggestive','adult_content','unknown')),
    narrative_context JSONB NOT NULL DEFAULT '{}'::jsonb,
    confidence     TEXT NOT NULL DEFAULT 'medium',
    review_status  TEXT NOT NULL DEFAULT 'unverified',
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_ar_content_index_book ON ar_content_index (book_id, chapter_number);

-- 10) 定向复核（用户反馈驱动的校对任务）
CREATE TABLE IF NOT EXISTS ar_reviews (
    review_id     TEXT PRIMARY KEY,
    book_id       BIGINT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    snapshot_id   BIGINT,
    instruction   TEXT NOT NULL DEFAULT '',
    locator       JSONB NOT NULL DEFAULT '{}'::jsonb,
    target_assets JSONB NOT NULL DEFAULT '[]'::jsonb,
    user_claim    TEXT NOT NULL DEFAULT '',
    feedback_type TEXT NOT NULL DEFAULT 'unknown',
    review_scope  TEXT NOT NULL DEFAULT 'local',
    auto_expand   BOOLEAN NOT NULL DEFAULT TRUE,
    propagate_changes BOOLEAN NOT NULL DEFAULT TRUE,
    apply_mode    TEXT NOT NULL DEFAULT 'preview',
    priority      TEXT NOT NULL DEFAULT 'normal',
    status        TEXT NOT NULL DEFAULT 'pending',
    result        JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at   TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_ar_reviews_book ON ar_reviews (book_id, created_at DESC);

-- 11) 修正补丁（预览 / 应用 / 回滚；保留 before/after）
CREATE TABLE IF NOT EXISTS ar_patches (
    patch_id      TEXT PRIMARY KEY,
    review_id     TEXT NOT NULL REFERENCES ar_reviews(review_id) ON DELETE CASCADE,
    book_id       BIGINT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    snapshot_id   BIGINT,
    asset_id      TEXT NOT NULL,
    asset_type    TEXT NOT NULL DEFAULT '',
    revision_from INTEGER NOT NULL DEFAULT 0,
    revision_to   INTEGER NOT NULL DEFAULT 0,
    before        JSONB,
    after         JSONB,
    diff          JSONB NOT NULL DEFAULT '{}'::jsonb,
    reason        TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'preview'
        CHECK (status IN ('preview','applied','rolled_back','superseded','rejected')),
    evidence_refs JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    applied_at    TIMESTAMPTZ,
    rolled_back_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_ar_patches_review ON ar_patches (review_id);

-- 12) 修正历史（审计，重启后仍在）
CREATE TABLE IF NOT EXISTS ar_repair_history (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    review_id   TEXT NOT NULL DEFAULT '',
    book_id     BIGINT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    action      TEXT NOT NULL,
    detail      JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_ar_repair_history_book ON ar_repair_history (book_id, created_at DESC);

-- 13) 模型调用指标
CREATE TABLE IF NOT EXISTS ar_llm_calls (
    id                  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    task_id             TEXT NOT NULL DEFAULT '',
    book_id             BIGINT,
    task_type           TEXT NOT NULL DEFAULT '',
    model_id            TEXT NOT NULL DEFAULT '',
    prompt_version      TEXT NOT NULL DEFAULT '',
    input_tokens        INTEGER NOT NULL DEFAULT 0,
    output_tokens       INTEGER NOT NULL DEFAULT 0,
    elapsed_seconds     DOUBLE PRECISION NOT NULL DEFAULT 0,
    retry_count         INTEGER NOT NULL DEFAULT 0,
    cache_hit           BOOLEAN NOT NULL DEFAULT FALSE,
    validation_result   TEXT NOT NULL DEFAULT '',
    affected_asset_count INTEGER NOT NULL DEFAULT 0,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_ar_llm_calls_book ON ar_llm_calls (book_id, created_at DESC);

-- 14) 任务级结果缓存（缓存键含 source/chapter hash + task + range + prompt + config + schema）
CREATE TABLE IF NOT EXISTS ar_cache (
    cache_key      TEXT PRIMARY KEY,
    book_id        BIGINT,
    task_type      TEXT NOT NULL DEFAULT '',
    source_hash    TEXT NOT NULL DEFAULT '',
    input_hash     TEXT NOT NULL DEFAULT '',
    input_range    TEXT NOT NULL DEFAULT '',
    prompt_version TEXT NOT NULL DEFAULT '',
    config_hash    TEXT NOT NULL DEFAULT '',
    schema_version TEXT NOT NULL DEFAULT '1',
    model_id       TEXT NOT NULL DEFAULT '',
    result         JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_hit_at    TIMESTAMPTZ
);

-- 15) 提示词覆盖（独立版本/编辑/恢复默认；默认值在代码 v1.py）
CREATE TABLE IF NOT EXISTS ar_prompt_overrides (
    task_id    TEXT NOT NULL,
    version    INTEGER NOT NULL DEFAULT 1,
    body       JSONB NOT NULL DEFAULT '{}'::jsonb,
    active     BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (task_id, version)
);

-- 16) 导出记录（增量/修正包基线）
CREATE TABLE IF NOT EXISTS ar_exports (
    export_id   TEXT PRIMARY KEY,
    book_id     BIGINT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    mode        TEXT NOT NULL DEFAULT 'initial',
    path        TEXT NOT NULL DEFAULT '',
    manifest    JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_ar_exports_book ON ar_exports (book_id, created_at DESC);
