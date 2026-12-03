CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS documents (
    id SERIAL PRIMARY KEY,
    filename TEXT NOT NULL,
    file_hash TEXT NOT NULL UNIQUE,
    namespace TEXT NOT NULL DEFAULT 'default',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS chunks (
    id SERIAL PRIMARY KEY,
    document_id INT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    chunk_index INT NOT NULL,
    content TEXT NOT NULL,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    -- Khớp số chiều với model embedding thực tế (ví dụ 3072 hoặc 768)
    embedding vector(3072),
    tsv tsvector,
    UNIQUE (document_id, chunk_index)
);

-- HNSW trên kiểu vector giới hạn tối đa 2000 chiều; dùng halfvec cho 3072 chiều
CREATE INDEX IF NOT EXISTS idx_chunks_embedding
ON chunks USING hnsw ((embedding::halfvec(3072)) halfvec_cosine_ops);

-- GIN index cho Full-Text Search (Hybrid RAG)
CREATE INDEX IF NOT EXISTS idx_chunks_tsv_gin
ON chunks USING GIN (tsv);

-- GIN index cho lọc metadata JSONB khi cần
CREATE INDEX IF NOT EXISTS idx_chunks_metadata_gin
ON chunks USING GIN (metadata);

-- Trigger tự động đồng bộ tsv khi INSERT hoặc UPDATE content
CREATE OR REPLACE FUNCTION chunks_tsv_trigger() RETURNS trigger AS $$
BEGIN
    NEW.tsv := to_tsvector('simple', COALESCE(NEW.content, ''));
    RETURN NEW;
END
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_chunks_tsv_update ON chunks;
CREATE TRIGGER trg_chunks_tsv_update
BEFORE INSERT OR UPDATE OF content ON chunks
FOR EACH ROW
EXECUTE FUNCTION chunks_tsv_trigger();

CREATE TABLE IF NOT EXISTS chat_sessions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    title TEXT NOT NULL,
    namespace TEXT NOT NULL DEFAULT 'default',
    summary TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS chat_messages (
    id SERIAL PRIMARY KEY,
    session_id UUID NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content TEXT NOT NULL,
    rewritten_query TEXT,
    citations JSONB NOT NULL DEFAULT '[]'::jsonb,
    latency_ms JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_chat_messages_session_created
ON chat_messages (session_id, created_at);

CREATE TABLE IF NOT EXISTS ingestion_jobs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    filename TEXT NOT NULL,
    namespace TEXT NOT NULL DEFAULT 'default',
    status TEXT NOT NULL CHECK (status IN ('pending', 'parsing', 'indexing', 'ready', 'failed', 'duplicate')),
    stage TEXT NOT NULL DEFAULT 'queued',
    progress INT NOT NULL DEFAULT 0,
    attempt INT NOT NULL DEFAULT 0,
    max_attempts INT NOT NULL DEFAULT 3,
    idempotency_key TEXT NOT NULL,
    file_path TEXT NOT NULL,
    document_id INT REFERENCES documents(id) ON DELETE SET NULL,
    chunk_count INT,
    error TEXT,
    next_run_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    object_key TEXT,
    mime_type TEXT,
    upload_ready BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_ingestion_jobs_created
ON ingestion_jobs (created_at DESC);

CREATE UNIQUE INDEX IF NOT EXISTS idx_ingestion_jobs_active_key
ON ingestion_jobs (idempotency_key)
WHERE status IN ('pending', 'parsing', 'indexing');

CREATE TABLE IF NOT EXISTS workspace_pages (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    parent_id UUID REFERENCES workspace_pages(id) ON DELETE CASCADE,
    title TEXT NOT NULL DEFAULT '',
    icon TEXT NOT NULL DEFAULT '📄',
    position DOUBLE PRECISION NOT NULL DEFAULT 0,
    favorite BOOLEAN NOT NULL DEFAULT FALSE,
    archived BOOLEAN NOT NULL DEFAULT FALSE,
    version INT NOT NULL DEFAULT 1,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_workspace_pages_parent
ON workspace_pages (parent_id, position);

CREATE TABLE IF NOT EXISTS workspace_blocks (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    page_id UUID NOT NULL REFERENCES workspace_pages(id) ON DELETE CASCADE,
    block_type TEXT NOT NULL,
    content JSONB NOT NULL DEFAULT '{}'::jsonb,
    position DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_workspace_blocks_page
ON workspace_blocks (page_id, position);CREATE TABLE IF NOT EXISTS users (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    email TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS refresh_tokens (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL UNIQUE,
    expires_at TIMESTAMPTZ NOT NULL,
    revoked_at TIMESTAMPTZ,
    replaced_by UUID,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS workspaces (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    slug TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    token_quota INT NOT NULL DEFAULT 2000000,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS workspace_members (
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('owner', 'editor', 'viewer')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (workspace_id, user_id)
);

ALTER TABLE workspace_pages ADD COLUMN IF NOT EXISTS workspace_id UUID REFERENCES workspaces(id) ON DELETE CASCADE;
ALTER TABLE workspace_pages ADD COLUMN IF NOT EXISTS created_by UUID REFERENCES users(id);
ALTER TABLE workspace_pages ADD COLUMN IF NOT EXISTS properties JSONB NOT NULL DEFAULT '{}'::jsonb;

CREATE INDEX IF NOT EXISTS idx_workspace_pages_workspace
ON workspace_pages (workspace_id, position);

CREATE TABLE IF NOT EXISTS outbox_events (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    event_type TEXT NOT NULL,
    aggregate_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    payload JSONB NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'processing', 'done', 'failed', 'dead')),
    attempt INT NOT NULL DEFAULT 0,
    max_attempts INT NOT NULL DEFAULT 5,
    next_run_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_error TEXT,
    trace_id TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

ALTER TABLE outbox_events ADD COLUMN IF NOT EXISTS published_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS idx_outbox_due
ON outbox_events (next_run_at)
WHERE status IN ('pending', 'failed');

CREATE INDEX IF NOT EXISTS idx_outbox_unpublished
ON outbox_events (created_at)
WHERE published_at IS NULL AND status IN ('pending', 'failed');

CREATE TABLE IF NOT EXISTS page_chunks (
    id BIGSERIAL PRIMARY KEY,
    page_id UUID NOT NULL REFERENCES workspace_pages(id) ON DELETE CASCADE,
    workspace_id UUID NOT NULL,
    version INT NOT NULL,
    content_hash TEXT NOT NULL,
    chunk_index INT NOT NULL,
    content TEXT NOT NULL,
    search_vector tsvector,
    embedding vector(3072),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_page_chunks_page ON page_chunks (page_id, chunk_index);
CREATE INDEX IF NOT EXISTS idx_page_chunks_fts ON page_chunks USING GIN (search_vector);

CREATE INDEX IF NOT EXISTS idx_page_chunks_embedding
ON page_chunks USING hnsw ((embedding::halfvec(3072)) halfvec_cosine_ops);

CREATE OR REPLACE FUNCTION page_chunks_tsv_trigger() RETURNS trigger AS $$
BEGIN
    NEW.search_vector := to_tsvector('simple', COALESCE(NEW.content, ''));
    RETURN NEW;
END
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_page_chunks_tsv ON page_chunks;
CREATE TRIGGER trg_page_chunks_tsv
BEFORE INSERT OR UPDATE OF content ON page_chunks
FOR EACH ROW
EXECUTE FUNCTION page_chunks_tsv_trigger();

CREATE TABLE IF NOT EXISTS page_index_state (
    page_id UUID PRIMARY KEY REFERENCES workspace_pages(id) ON DELETE CASCADE,
    workspace_id UUID NOT NULL,
    version INT NOT NULL,
    content_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    vector_ready BOOLEAN NOT NULL DEFAULT FALSE,
    error TEXT,
    chunk_count INT NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS activity_events (
    id BIGSERIAL PRIMARY KEY,
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    actor_id UUID REFERENCES users(id) ON DELETE SET NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS workspace_tasks (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    status TEXT NOT NULL,
    priority TEXT NOT NULL DEFAULT 'Medium',
    area TEXT NOT NULL DEFAULT '',
    assignee_id UUID REFERENCES users(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS api_keys (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    key_prefix TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE,
    created_by UUID REFERENCES users(id) ON DELETE SET NULL,
    revoked_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS usage_events (
    id BIGSERIAL PRIMARY KEY,
    workspace_id UUID NOT NULL,
    user_id UUID,
    kind TEXT NOT NULL,
    tokens INT NOT NULL DEFAULT 0,
    latency_ms INT NOT NULL DEFAULT 0,
    cache_hit BOOLEAN NOT NULL DEFAULT FALSE,
    ok BOOLEAN NOT NULL DEFAULT TRUE,
    model TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS model TEXT;

CREATE INDEX IF NOT EXISTS idx_usage_events_workspace
ON usage_events (workspace_id, created_at DESC);

CREATE TABLE IF NOT EXISTS rate_buckets (
    bucket TEXT PRIMARY KEY,
    window_start TIMESTAMPTZ NOT NULL,
    hits INT NOT NULL
);

CREATE TABLE IF NOT EXISTS worker_heartbeats (
    name TEXT PRIMARY KEY,
    seen_at TIMESTAMPTZ NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS ai_cache (
    cache_key TEXT PRIMARY KEY,
    workspace_id UUID NOT NULL,
    answer TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS workspace_files (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    page_id UUID REFERENCES workspace_pages(id) ON DELETE SET NULL,
    block_id UUID,
    filename TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('pdf', 'markdown', 'docx', 'pptx')),
    byte_size INT NOT NULL,
    storage_path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued', 'parsing', 'indexing', 'indexed', 'failed')),
    progress INT NOT NULL DEFAULT 0,
    chunk_count INT NOT NULL DEFAULT 0,
    error TEXT,
    created_by UUID,
    object_key TEXT,
    mime_type TEXT,
    upload_mode TEXT,
    upload_status TEXT NOT NULL DEFAULT 'ready' CHECK (upload_status IN ('pending', 'ready')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_workspace_files_page
ON workspace_files (page_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_workspace_files_queue
ON workspace_files (created_at)
WHERE status = 'queued';

ALTER TABLE workspace_files ADD COLUMN IF NOT EXISTS object_key TEXT;
ALTER TABLE workspace_files ADD COLUMN IF NOT EXISTS mime_type TEXT;
ALTER TABLE workspace_files ADD COLUMN IF NOT EXISTS upload_mode TEXT;
ALTER TABLE workspace_files ADD COLUMN IF NOT EXISTS upload_status TEXT NOT NULL DEFAULT 'ready';
ALTER TABLE workspace_files DROP CONSTRAINT IF EXISTS workspace_files_kind_check;
ALTER TABLE workspace_files ADD CONSTRAINT workspace_files_kind_check
CHECK (kind IN ('pdf', 'markdown', 'docx', 'pptx'));
ALTER TABLE workspace_files DROP CONSTRAINT IF EXISTS workspace_files_upload_status_check;
ALTER TABLE workspace_files ADD CONSTRAINT workspace_files_upload_status_check
CHECK (upload_status IN ('pending', 'ready'));
ALTER TABLE ingestion_jobs ADD COLUMN IF NOT EXISTS object_key TEXT;
ALTER TABLE ingestion_jobs ADD COLUMN IF NOT EXISTS mime_type TEXT;
ALTER TABLE ingestion_jobs ADD COLUMN IF NOT EXISTS upload_ready BOOLEAN NOT NULL DEFAULT TRUE;
CREATE INDEX IF NOT EXISTS idx_workspace_files_object
ON workspace_files (object_key)
WHERE object_key IS NOT NULL;

ALTER TABLE workspace_pages ADD COLUMN IF NOT EXISTS yjs_state BYTEA;

