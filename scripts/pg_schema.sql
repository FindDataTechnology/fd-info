-- fd-info → 共享 PostgreSQL（role/db=fd_info, schema=public）
--
-- 幂等 DDL：可重复执行（CREATE TABLE/INDEX IF NOT EXISTS）。
-- 与 fd_info/storage.py 的 PG_SCHEMA 一致；应用启动时后端也会兜底建表，
-- 本脚本用于运维显式建表/审计/导入前保证结构存在。
-- 类型映射：SQLite TEXT JSON 列 entities → PG JSONB；withdrawn/enabled
-- INTEGER → SMALLINT；时间戳保持 ISO TEXT，与源库同构。

CREATE TABLE IF NOT EXISTS info_items (
    item_id       TEXT PRIMARY KEY,
    source        TEXT NOT NULL,
    source_id     TEXT NOT NULL,
    source_type   TEXT NOT NULL,
    published_at  TEXT NOT NULL,
    ingested_at   TEXT NOT NULL,
    title         TEXT NOT NULL,
    summary       TEXT,
    url           TEXT,
    lang          TEXT NOT NULL DEFAULT 'zh',
    entities      JSONB NOT NULL DEFAULT '[]'::jsonb,
    raw_hash      TEXT NOT NULL,
    doc_id        TEXT,
    body_status   TEXT NOT NULL DEFAULT 'pending',
    withdrawn     SMALLINT NOT NULL DEFAULT 0,
    updated_at    TEXT,
    UNIQUE (source, source_id)
);
CREATE INDEX IF NOT EXISTS idx_items_cursor
    ON info_items (published_at DESC, item_id DESC);
CREATE INDEX IF NOT EXISTS idx_items_source
    ON info_items (source, published_at DESC);
CREATE INDEX IF NOT EXISTS idx_items_body_status
    ON info_items (body_status);

CREATE TABLE IF NOT EXISTS source_state (
    source              TEXT PRIMARY KEY,
    watermark_published TEXT,
    watermark_item_id   TEXT,
    last_success_at     TEXT,
    last_error          TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    enabled             SMALLINT NOT NULL DEFAULT 1,
    cursor              TEXT,
    cursor_window       TEXT
);
