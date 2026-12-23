"""All database access lives here — the only file that talks to PostgreSQL.

Handlers, the API, and the scheduler call these methods; they never write SQL
themselves.

Design: ONE persistent connection guarded by a lock (a mutex — only one
thread may use the connection at a time). Traffic is tiny even with several
users, so this is simpler and more robust than a connection pool. If the
connection drops (say, the Docker container restarted) it heals itself with
one reconnect attempt.

Multi-user: every task belongs to a user (tasks.user_id); all task queries
filter by it. Events hang off tasks. Notifications are a per-user stream that
every device reads with its own cursor (see notifications_after). Per-user
preferences live in users.settings (JSONB).
"""

import logging
import re
import threading
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Json

log = logging.getLogger(__name__)

SCHEMA_FILE = Path(__file__).parent / "schema.sql"

# Filters accepted by list_tasks. "today"/"all"/"overdue" show open work;
# the rest exist for browsing history in the web UI.
TASK_FILTERS = ("today", "all", "overdue", "done", "dismissed", "everything")


class Database:
    def __init__(self, cfg: dict):
        d = cfg["database"]
        self._conninfo = (
            f"host={d['host']} port={d['port']} dbname={d['dbname']} "
            f"user={d['user']} password={d['password']}"
        )
        self._host_port = f"{d['host']}:{d['port']}"
        self.tz = ZoneInfo(cfg["timezone"])
        self._lock = threading.Lock()
        self._conn: psycopg.Connection | None = None

    # ---------- connection management ----------

    def _connect(self) -> psycopg.Connection:
        # autocommit: every statement is saved immediately — no transactions
        # to manage. dict_row: rows come back as dicts ({"title": ...}).
        return psycopg.connect(self._conninfo, autocommit=True,
                               row_factory=dict_row, connect_timeout=5)

    def _run(self, sql: str, params=None, fetch: str | None = None):
        """Execute one statement thread-safely. fetch: None | 'one' | 'all'."""
        with self._lock:
            if self._conn is None or self._conn.closed:
                self._conn = self._connect()
            try:
                cur = self._conn.execute(sql, params)
            except psycopg.OperationalError:
                log.warning("Database connection lost — reconnecting")
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = self._connect()
                cur = self._conn.execute(sql, params)
            if fetch == "one":
                return cur.fetchone()
            if fetch == "all":
                return cur.fetchall()
            return None

    def apply_schema(self) -> None:
        """Create tables if they don't exist yet (safe to run every startup).
        Also the first connection attempt, so a broken setup fails right here
        with a clear message instead of a vague timeout later."""
        try:
            self._run(SCHEMA_FILE.read_text(encoding="utf-8"))
        except (psycopg.Error, OSError) as e:
            raise SystemExit(
                f"\nCannot connect to PostgreSQL at {self._host_port}:\n  {e}\n\n"
                "Checklist:\n"
                "  1. Is Docker Desktop running?\n"
                "  2. Is the container up?   docker ps        (look for assistant-db)\n"
                "     If not:                docker compose up -d\n"
                "  3. Check container logs:  docker logs assistant-db\n"
                "  4. Password/port in server/config.yaml must match docker-compose.yml.\n"
                "     NOTE: the password is baked into the database volume on FIRST\n"
                "     start. If you changed it afterwards, reset with:\n"
                "         docker compose down -v   (deletes the container's data)\n"
                "         docker compose up -d\n"
            ) from e

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    # ---------- helpers ----------

    def _to_dt(self, value) -> datetime | None:
        """Accept an ISO 8601 string or datetime; return a timezone-aware datetime."""
        if value is None:
            return None
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        if value.tzinfo is None:  # no offset given -> assume local timezone
            value = value.replace(tzinfo=self.tz)
        return value

    # ---------- users ----------

    def create_user(self, name: str, token: str, is_admin: bool = False) -> int:
        row = self._run(
            "INSERT INTO users (name, token, is_admin) VALUES (%s, %s, %s) RETURNING id",
            (name, token, is_admin), fetch="one",
        )
        return row["id"]

    def get_user_by_token(self, token: str) -> dict | None:
        return self._run("SELECT * FROM users WHERE token = %s", (token,), fetch="one")

    def list_users(self) -> list[dict]:
        return self._run("SELECT id, name, is_admin, created_at FROM users ORDER BY id",
                         fetch="all")

    def get_settings(self, user_id: int) -> dict:
        row = self._run("SELECT settings FROM users WHERE id = %s", (user_id,),
                        fetch="one")
        return (row or {}).get("settings") or {}

    def save_settings(self, user_id: int, settings: dict) -> None:
        self._run("UPDATE users SET settings = %s WHERE id = %s",
                  (Json(settings), user_id))

    # ---------- tasks ----------

    def create_task(self, *, user_id: int, title: str, intent: str, due_at,
                    source: str, raw_transcript: str | None,
                    status: str = "open", uid: str | None = None,
                    created_at: datetime | None = None) -> int | None:
        """uid / created_at: set when a device made the task itself. Returns
        None if that uid already exists (the device sent the task twice)."""
        row = self._run(
            """INSERT INTO tasks (user_id, title, intent, status, due_at, source,
                                  raw_transcript, uid, created_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s,
                       COALESCE(%s::uuid, gen_random_uuid()), COALESCE(%s, now()))
               ON CONFLICT (uid) DO NOTHING RETURNING id""",
            (user_id, title, intent, status, self._to_dt(due_at), source,
             raw_transcript, uid, created_at),
            fetch="one",
        )
        return row["id"] if row else None

    def get_task(self, task_id: int) -> dict | None:
        return self._run("SELECT * FROM tasks WHERE id = %s", (task_id,), fetch="one")

    # ---------- offline sync (see sync.py) ----------

    def get_task_by_uid(self, user_id: int, uid: str) -> dict | None:
        return self._run("SELECT * FROM tasks WHERE user_id = %s AND uid = %s",
                         (user_id, uid), fetch="one")

    def tasks_changed_since(self, user_id: int, seq: int, limit: int) -> list[dict]:
        return self._run(
            """SELECT * FROM tasks WHERE user_id = %s AND sync_seq > %s
               ORDER BY sync_seq LIMIT %s""", (user_id, seq, limit), fetch="all")

    def last_sync_seq(self) -> int:
        return self._run("SELECT last_value FROM tasks_sync_seq", fetch="one")["last_value"]

    def patch_task(self, task_id: int, fields: dict, at_ms: int) -> dict:
        """Apply a device's change, made at at_ms, field by field: a field that
        was changed later than that keeps its newer value. Returns what changed."""
        fields = dict(fields)
        if "due_at" in fields:
            fields["due_at"] = self._to_dt(fields["due_at"])
        while True:
            row = self.get_task(task_id)
            newer = {k: v for k, v in fields.items()
                     if at_ms > row["field_times"].get(k, 0)}
            if not newer:
                return {}
            sets = [f"{k} = %s" for k in newer] + ["field_times = field_times || %s::jsonb",
                                                   "updated_at = now()"]
            if "due_at" in newer or (newer.get("status") == "open"
                                     and row["status"] in ("done", "cancelled")):
                sets.append("last_reminded_at = NULL, reminded_count = 0")
            values = [Json(v) if k == "checklist" else v for k, v in newer.items()]
            # sync_seq in WHERE: if something else changed the task since we read
            # it, nothing is updated and we look again.
            done = self._run(
                f"UPDATE tasks SET {', '.join(sets)} WHERE id = %s AND sync_seq = %s RETURNING id",
                (*values, Json({k: at_ms for k in newer}), task_id, row["sync_seq"]),
                fetch="one")
            if done:
                return {k: v for k, v in newer.items() if v != row[k]}

    def set_status(self, task_id: int, status: str) -> None:
        self._run("UPDATE tasks SET status = %s, updated_at = now() WHERE id = %s",
                  (status, task_id))

    def update_task(self, task_id: int, *, title: str, due_at) -> None:
        """Apply a user's edit (from the confirmation step or a later re-edit).
        Resets the reminder counters: a new due time earns fresh reminders."""
        self._run(
            """UPDATE tasks SET title = %s, due_at = %s,
                   last_reminded_at = NULL, reminded_count = 0, updated_at = now()
               WHERE id = %s""",
            (title, self._to_dt(due_at), task_id),
        )

    def set_priority(self, task_id: int, priority: str) -> None:
        self._run("UPDATE tasks SET priority = %s, updated_at = now() WHERE id = %s",
                  (priority, task_id))

    def set_notes(self, task_id: int, notes: str) -> None:
        self._run("UPDATE tasks SET notes = %s, updated_at = now() WHERE id = %s",
                  (notes, task_id))

    def set_checklist(self, task_id: int, items: list) -> None:
        self._run("UPDATE tasks SET checklist = %s, updated_at = now() WHERE id = %s",
                  (Json(items), task_id))

    def complete_task(self, task_id: int) -> None:
        self.set_status(task_id, "done")

    def reopen_task(self, task_id: int) -> None:
        """Bring a done/dismissed task back to 'open' and reset its reminder
        counters so a still-future due time gets a fresh round of reminders."""
        self._run(
            """UPDATE tasks SET status = 'open',
                   last_reminded_at = NULL, reminded_count = 0, updated_at = now()
               WHERE id = %s""",
            (task_id,),
        )

    def snooze_task(self, task_id: int, new_due_at) -> None:
        """Push the due time back and reset the re-remind counters so the
        snoozed task earns a fresh round of reminders at its new time."""
        self._run(
            """UPDATE tasks SET due_at = %s, status = 'snoozed',
                   last_reminded_at = NULL, reminded_count = 0, updated_at = now()
               WHERE id = %s""",
            (self._to_dt(new_due_at), task_id),
        )

    def list_tasks(self, user_id: int, filter_: str = "today") -> list[dict]:
        """One user's tasks. Open work: 'today' (due today, overdue, or
        dateless), 'all' (every open item), 'overdue'. History: 'done',
        'dismissed' (cancelled), 'everything' (any status, newest first)."""
        open_base = ("SELECT * FROM tasks WHERE user_id = %s "
                     "AND status IN ('open', 'snoozed')")
        open_order = " ORDER BY due_at NULLS LAST, created_at"
        if filter_ == "overdue":
            return self._run(open_base + " AND due_at < now()" + open_order,
                             (user_id,), fetch="all")
        if filter_ == "today":
            now = datetime.now(self.tz)
            end_of_today = datetime.combine(now.date(), time(23, 59, 59), self.tz)
            return self._run(open_base + " AND (due_at IS NULL OR due_at <= %s)" + open_order,
                             (user_id, end_of_today), fetch="all")
        if filter_ == "done":
            return self._run(
                "SELECT * FROM tasks WHERE user_id = %s AND status = 'done' "
                "ORDER BY updated_at DESC LIMIT 100", (user_id,), fetch="all")
        if filter_ == "dismissed":
            return self._run(
                "SELECT * FROM tasks WHERE user_id = %s AND status = 'cancelled' "
                "ORDER BY updated_at DESC LIMIT 100", (user_id,), fetch="all")
        if filter_ == "everything":
            return self._run(
                "SELECT * FROM tasks WHERE user_id = %s "
                "ORDER BY updated_at DESC LIMIT 200", (user_id,), fetch="all")
        return self._run(open_base + open_order, (user_id,), fetch="all")  # 'all'

    def find_open_tasks_by_reference(self, user_id: int, reference: str,
                                     limit: int = 5) -> list[dict]:
        """Resolve a spoken reference ("the checkin thing") to open tasks.
        Pass 1: the whole reference as a substring of the title.
        Pass 2: any single word of it (3+ letters) — so "checkin notes" still
        finds a task titled "Write check-in notes" via "notes".
        (May be upgraded to trigram similarity via pg_trgm later.)"""
        sql = """SELECT * FROM tasks
                 WHERE user_id = %s AND status IN ('open', 'snoozed')
                   AND title ILIKE ANY(%s)
                 ORDER BY created_at DESC LIMIT %s"""
        rows = self._run(sql, (user_id, [f"%{reference}%"], limit), fetch="all")
        if rows:
            return rows
        words = [w for w in re.split(r"\W+", reference) if len(w) >= 3]
        if not words:
            return []
        return self._run(sql, (user_id, [f"%{w}%" for w in words], limit), fetch="all")

    def tasks_between(self, user_id: int, start, end) -> list[dict]:
        """All of a user's tasks (any status) with a due time in [start, end)
        — feeds the calendar view."""
        return self._run(
            """SELECT * FROM tasks
               WHERE user_id = %s AND due_at >= %s AND due_at < %s
               ORDER BY due_at""",
            (user_id, self._to_dt(start), self._to_dt(end)), fetch="all",
        )

    def pending_confirmations_older_than(self, seconds: int) -> list[dict]:
        """All users' tasks still waiting on a confirmation past the timeout."""
        return self._run(
            """SELECT * FROM tasks
               WHERE status = 'pending_confirmation'
                 AND created_at < now() - make_interval(secs => %s)""",
            (seconds,), fetch="all",
        )

    # ---------- scheduler support (follow-up loop) ----------

    def due_tasks_within(self, minutes: int) -> list[dict]:
        """Open/snoozed tasks whose due time is within the next N minutes or
        already past. The scheduler filters per-user lead time and re-remind
        pacing in Python — this just narrows the candidates cheaply."""
        return self._run(
            """SELECT * FROM tasks
               WHERE status IN ('open', 'snoozed') AND due_at IS NOT NULL
                 AND due_at <= now() + make_interval(mins => %s)""",
            (minutes,), fetch="all",
        )

    def dateless_open_tasks(self) -> list[dict]:
        return self._run(
            "SELECT * FROM tasks WHERE status = 'open' AND due_at IS NULL",
            fetch="all",
        )

    def mark_reminded(self, task_id: int) -> None:
        self._run(
            """UPDATE tasks SET last_reminded_at = now(),
                   reminded_count = reminded_count + 1 WHERE id = %s""",
            (task_id,),
        )

    def mark_nudged(self, task_id: int) -> None:
        self._run(
            """UPDATE tasks SET last_nudged_at = now(),
                   nudge_count = nudge_count + 1 WHERE id = %s""",
            (task_id,),
        )

    # ---------- events (audit log) ----------

    def log_event(self, task_id: int | None, event_type: str,
                  details: dict | None = None) -> None:
        self._run(
            "INSERT INTO events (task_id, event_type, details) VALUES (%s, %s, %s)",
            (task_id, event_type, Json(details) if details is not None else None),
        )

    def list_review_events(self, user_id: int, limit: int = 50) -> list[dict]:
        """This user's corrected/rejected parses — the training-data feed
        the web UI shows so misparses can become examples.yaml entries."""
        return self._run(
            """SELECT e.id, e.event_type, e.occurred_at, e.details,
                      t.title, t.raw_transcript, t.intent
               FROM events e JOIN tasks t ON t.id = e.task_id
               WHERE t.user_id = %s AND e.event_type IN ('corrected', 'rejected')
               ORDER BY e.occurred_at DESC LIMIT %s""",
            (user_id, limit), fetch="all",
        )

    # ---------- notifications stream ----------
    # Every device (tray client, browser tab) reads the same per-user stream
    # with its OWN cursor (the last notification id it has seen), so all
    # devices get every notification exactly once each.

    def add_notification(self, user_id: int, title: str, body: str = "",
                         task_id: int | None = None) -> None:
        self._run(
            "INSERT INTO notifications (user_id, title, body, task_id) VALUES (%s, %s, %s, %s)",
            (user_id, title, body, task_id),
        )

    def latest_notification_id(self, user_id: int) -> int:
        row = self._run(
            "SELECT COALESCE(MAX(id), 0) AS latest FROM notifications WHERE user_id = %s",
            (user_id,), fetch="one",
        )
        return row["latest"]

    def notifications_after(self, user_id: int, after_id: int,
                            limit: int = 50) -> list[dict]:
        return self._run(
            """SELECT n.id, n.title, n.body, n.created_at, t.uid AS task_uid
               FROM notifications n LEFT JOIN tasks t ON t.id = n.task_id
               WHERE n.user_id = %s AND n.id > %s ORDER BY n.id LIMIT %s""",
            (user_id, after_id, limit), fetch="all",
        )

    # ---------- example library (retrieval-based few-shot learning) ----------
    # Embeddings are stored as pgvector vectors; similarity uses the cosine
    # distance operator <=> (0 = identical meaning, larger = less similar).

    @staticmethod
    def _vec(embedding: list[float]) -> str:
        """Serialize an embedding into pgvector's literal format."""
        return "[" + ",".join(f"{x:.7f}" for x in embedding) + "]"

    def count_examples(self) -> int:
        return self._run("SELECT count(*) AS n FROM examples", fetch="one")["n"]

    def shared_example_inputs(self) -> set[str]:
        rows = self._run("SELECT input FROM examples WHERE user_id IS NULL",
                         fetch="all")
        return {r["input"] for r in rows}

    def add_example(self, user_id: int | None, input_text: str,
                    output: dict, embedding: list[float]) -> int:
        row = self._run(
            """INSERT INTO examples (user_id, input, output, embedding)
               VALUES (%s, %s, %s, %s::vector) RETURNING id""",
            (user_id, input_text, Json(output), self._vec(embedding)),
            fetch="one",
        )
        return row["id"]

    def update_example(self, example_id: int, input_text: str,
                       output: dict, embedding: list[float]) -> None:
        self._run(
            """UPDATE examples SET input = %s, output = %s,
                   embedding = %s::vector, created_at = now() WHERE id = %s""",
            (input_text, Json(output), self._vec(embedding), example_id),
        )

    def nearest_own_example(self, user_id: int,
                            embedding: list[float]) -> dict | None:
        """The user's own most similar example, with its distance — used for
        newest-wins deduplication when saving a correction."""
        return self._run(
            """SELECT id, input, embedding <=> %s::vector AS distance
               FROM examples WHERE user_id = %s AND embedding IS NOT NULL
               ORDER BY distance LIMIT 1""",
            (self._vec(embedding), user_id), fetch="one",
        )

    def similar_examples(self, user_id: int | None, embedding: list[float],
                         k: int = 6) -> list[dict]:
        """The k most relevant examples for this request: the user's own
        corrections plus the shared starters (user_id IS NULL)."""
        return self._run(
            """SELECT input, output FROM examples
               WHERE (user_id IS NULL OR user_id = %s) AND embedding IS NOT NULL
               ORDER BY embedding <=> %s::vector LIMIT %s""",
            (user_id, self._vec(embedding), k), fetch="all",
        )
