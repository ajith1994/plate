"""All database access lives here — the only file that talks to PostgreSQL.

Handlers, the API, and the scheduler call these methods; they never write SQL
themselves.

Design: ONE persistent connection guarded by a lock (a mutex — only one
thread may use the connection at a time). Traffic is tiny even with several
users, so this is simpler and more robust than a connection pool. If the
connection drops (say, the Docker container restarted) it heals itself with
one reconnect attempt.

Multi-user: every task belongs to a user (tasks.user_id); all task queries
filter by it. Events hang off tasks. The notifications table is an outbox
that clients poll.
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

    # ---------- tasks ----------

    def create_task(self, *, user_id: int, title: str, intent: str, due_at,
                    source: str, raw_transcript: str | None,
                    status: str = "open") -> int:
        row = self._run(
            """INSERT INTO tasks (user_id, title, intent, status, due_at, source, raw_transcript)
               VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id""",
            (user_id, title, intent, status, self._to_dt(due_at), source, raw_transcript),
            fetch="one",
        )
        return row["id"]

    def get_task(self, task_id: int) -> dict | None:
        return self._run("SELECT * FROM tasks WHERE id = %s", (task_id,), fetch="one")

    def set_status(self, task_id: int, status: str) -> None:
        self._run("UPDATE tasks SET status = %s, updated_at = now() WHERE id = %s",
                  (status, task_id))

    def update_task(self, task_id: int, *, title: str, due_at) -> None:
        """Apply a user's edit from the confirmation step."""
        self._run(
            "UPDATE tasks SET title = %s, due_at = %s, updated_at = now() WHERE id = %s",
            (title, self._to_dt(due_at), task_id),
        )

    def complete_task(self, task_id: int) -> None:
        self.set_status(task_id, "done")

    def snooze_task(self, task_id: int, new_due_at) -> None:
        self._run(
            """UPDATE tasks SET due_at = %s, status = 'snoozed', updated_at = now()
               WHERE id = %s""",
            (self._to_dt(new_due_at), task_id),
        )

    def list_tasks(self, user_id: int, filter_: str = "today") -> list[dict]:
        """One user's open items. Filters: 'today' (due today, overdue, or
        dateless), 'overdue', or 'all'."""
        base = "SELECT * FROM tasks WHERE user_id = %s AND status IN ('open', 'snoozed')"
        order = " ORDER BY due_at NULLS LAST, created_at"
        if filter_ == "overdue":
            return self._run(base + " AND due_at < now()" + order, (user_id,), fetch="all")
        if filter_ == "today":
            now = datetime.now(self.tz)
            end_of_today = datetime.combine(now.date(), time(23, 59, 59), self.tz)
            return self._run(base + " AND (due_at IS NULL OR due_at <= %s)" + order,
                             (user_id, end_of_today), fetch="all")
        return self._run(base + order, (user_id,), fetch="all")  # 'all'

    def find_open_tasks_by_reference(self, user_id: int, reference: str,
                                     limit: int = 5) -> list[dict]:
        """Resolve a spoken reference ("the checkin thing") to open tasks.
        Pass 1: the whole reference as a substring of the title.
        Pass 2: any single word of it (3+ letters) — so "checkin notes" still
        finds a task titled "Write check-in notes" via "notes".
        (Phase 4 may upgrade this to trigram similarity via pg_trgm.)"""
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

    def pending_confirmations_older_than(self, seconds: int) -> list[dict]:
        """All users' tasks still waiting on a confirmation past the timeout."""
        return self._run(
            """SELECT * FROM tasks
               WHERE status = 'pending_confirmation'
                 AND created_at < now() - make_interval(secs => %s)""",
            (seconds,), fetch="all",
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

    # ---------- events (audit log) ----------

    def log_event(self, task_id: int | None, event_type: str,
                  details: dict | None = None) -> None:
        self._run(
            "INSERT INTO events (task_id, event_type, details) VALUES (%s, %s, %s)",
            (task_id, event_type, Json(details) if details is not None else None),
        )

    # ---------- notifications outbox ----------

    def add_notification(self, user_id: int, title: str, body: str = "") -> None:
        self._run(
            "INSERT INTO notifications (user_id, title, body) VALUES (%s, %s, %s)",
            (user_id, title, body),
        )

    def pop_notifications(self, user_id: int) -> list[dict]:
        """Return this user's undelivered notifications and mark them delivered
        in the same statement (atomic — no double delivery to two clients)."""
        return self._run(
            """UPDATE notifications SET delivered_at = now()
               WHERE user_id = %s AND delivered_at IS NULL
               RETURNING id, title, body, created_at""",
            (user_id,), fetch="all",
        )
