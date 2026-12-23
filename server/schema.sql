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

-- ---------- offline sync (see sync.py) ----------
-- uid: the task's permanent name. Devices invent it themselves (a UUID, a random
--      id that never repeats), so tasks can be created without the server.
-- sync_seq: grows with every change, so "what changed since N?" is one query.
-- field_times: when each field last changed (milliseconds), so an edit made
--      offline never overwrites a newer one.
CREATE SEQUENCE IF NOT EXISTS tasks_sync_seq;
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS uid UUID NOT NULL DEFAULT gen_random_uuid();
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS sync_seq BIGINT NOT NULL DEFAULT nextval('tasks_sync_seq');
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS field_times JSONB NOT NULL DEFAULT '{}';
CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_uid ON tasks (uid);
CREATE INDEX IF NOT EXISTS idx_tasks_sync ON tasks (user_id, sync_seq);
ALTER TABLE notifications ADD COLUMN IF NOT EXISTS task_id INT REFERENCES tasks(id);

-- A trigger (code the database runs on every UPDATE) keeps both columns right,
-- whichever part of Plate changed the task.
CREATE OR REPLACE FUNCTION tasks_track_changes() RETURNS trigger AS $$
DECLARE
    field TEXT;
    stamp JSONB := to_jsonb(floor(extract(epoch FROM clock_timestamp()) * 1000)::bigint);
BEGIN
    NEW.sync_seq := nextval('tasks_sync_seq');
    FOREACH field IN ARRAY ARRAY['title', 'due_at', 'status', 'priority', 'notes', 'checklist'] LOOP
        IF to_jsonb(NEW) -> field IS DISTINCT FROM to_jsonb(OLD) -> field
           AND NEW.field_times -> field IS NOT DISTINCT FROM OLD.field_times -> field THEN
            NEW.field_times := jsonb_set(NEW.field_times, ARRAY[field], stamp);
        END IF;
    END LOOP;
    RETURN NEW;
END $$ LANGUAGE plpgsql;
CREATE OR REPLACE TRIGGER tasks_track_changes BEFORE UPDATE ON tasks
    FOR EACH ROW EXECUTE FUNCTION tasks_track_changes();
