-- 书籍识别标签：记录做过年龄锚定 / 一体化全分析，避免重复运行
CREATE TABLE IF NOT EXISTS book_tags (
    book_id BIGINT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    tag TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (book_id, tag)
);
CREATE INDEX IF NOT EXISTS idx_book_tags_tag ON book_tags (tag);
