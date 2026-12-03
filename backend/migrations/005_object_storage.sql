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
