-- Database schema. Applied automatically by db.py on startup (idempotent:
-- IF NOT EXISTS means running it twice is harmless).
-- NOTE: if you upgraded from the single-user version, reset the database
-- (docker compose down -v && docker compose up -d) — columns changed.

-- Vector similarity search (pgvector) — powers retrieval of the most
-- relevant few-shot examples for each request. Requires the
-- pgvector/pgvector:pg16 Docker image (see docker-compose.yml).
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS users (
    id          SERIAL PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    token       TEXT NOT NULL UNIQUE,   -- API token; created by create_user.py
    is_admin    BOOLEAN NOT NULL DEFAULT false,  -- may create users via the web UI
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Upgrade path for databases created before the web UI existed:
ALTER TABLE users ADD COLUMN IF NOT EXISTS is_admin BOOLEAN NOT NULL DEFAULT false;
-- Per-user notification preferences (see prefs.py; edited in the web UI):
ALTER TABLE users ADD COLUMN IF NOT EXISTS settings JSONB NOT NULL DEFAULT '{}';

CREATE TABLE IF NOT EXISTS tasks (
    id              SERIAL PRIMARY KEY,
    user_id         INT NOT NULL REFERENCES users(id),
    title           TEXT NOT NULL,
    intent          TEXT NOT NULL,          -- create_task / create_reminder
    status          TEXT NOT NULL DEFAULT 'open',
                    -- pending_confirmation / open / done / snoozed / cancelled
    due_at          TIMESTAMPTZ,            -- NULL for open-ended tasks
    source          TEXT NOT NULL,          -- 'voice' | 'text'
    raw_transcript  TEXT,                   -- exactly what was heard/typed
    notes           TEXT,
    last_nudged_at  TIMESTAMPTZ,
    nudge_count     INT NOT NULL DEFAULT 0,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS events (
    id          SERIAL PRIMARY KEY,
    task_id     INT REFERENCES tasks(id),
    event_type  TEXT NOT NULL,
       -- created / confirmed / corrected / edited / auto_confirmed / rejected
       -- / reminded / nudged / completed / snoozed / cancelled
    occurred_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    details     JSONB                       -- e.g. the parsed JSON, correction info
);

-- Outbox for client notifications: the scheduler writes rows here, clients
-- poll GET /api/notifications and rows are marked delivered.
CREATE TABLE IF NOT EXISTS notifications (
    id           SERIAL PRIMARY KEY,
    user_id      INT NOT NULL REFERENCES users(id),
    title        TEXT NOT NULL,
    body         TEXT NOT NULL DEFAULT '',
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    delivered_at TIMESTAMPTZ                -- NULL = not yet picked up
);

-- Reminder bookkeeping (added with the Phase 3 follow-up loop):
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS last_reminded_at TIMESTAMPTZ;
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS reminded_count INT NOT NULL DEFAULT 0;

-- Priority (low / medium / high; default medium). notes already exists above.
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS priority TEXT NOT NULL DEFAULT 'medium';

-- Subtask checklist: JSONB array of {text, done}.
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS checklist JSONB NOT NULL DEFAULT '[]';

-- The evolving example library: seeded from examples.yaml (user_id NULL =
-- shared starters), grown automatically from users' corrections. The brain
-- retrieves the k most similar entries per request instead of sending all.
CREATE TABLE IF NOT EXISTS examples (
    id          SERIAL PRIMARY KEY,
    user_id     INT REFERENCES users(id),   -- NULL = shared starter example
    input       TEXT NOT NULL,              -- what the user said
    output      JSONB NOT NULL,             -- the correct parse (may use <TODAY>/<TZ> placeholders)
    embedding   vector(768),                -- nomic-embed-text dimension
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_tasks_status_due ON tasks (status, due_at);
CREATE INDEX IF NOT EXISTS idx_notifications_undelivered
    ON notifications (user_id) WHERE delivered_at IS NULL;
