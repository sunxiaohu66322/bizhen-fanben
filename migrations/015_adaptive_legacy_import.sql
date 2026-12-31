-- V3.0 补充：旧 longform 拆书成果复用记录（NOVEL-RAG-ADAPTIVE-READING-V3）
-- 只新增 ar_legacy_imports 表，不改动旧表与旧导出目录。

CREATE TABLE IF NOT EXISTS ar_legacy_imports (
    import_id   TEXT PRIMARY KEY,
    book_id     BIGINT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    snapshot_id BIGINT,
    run_id      INTEGER NOT NULL DEFAULT 0,
    status      TEXT NOT NULL DEFAULT 'completed',
    dry_run     BOOLEAN NOT NULL DEFAULT FALSE,
    metrics     JSONB NOT NULL DEFAULT '{}'::jsonb,
    report      JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_ar_legacy_imports_book ON ar_legacy_imports (book_id, created_at DESC);
