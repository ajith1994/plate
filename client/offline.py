"""Lets the tray app work without the server.

It keeps a copy of your tasks in a small SQLite file (a database in one file,
built into Python) and sits between the popup and the server:

  store     tasks as the server last sent them, plus what still has to go there:
            tasks added offline (outbox) and sentences to be read (queue)
  sync      every few seconds: send what waits, fetch what changed
  reminders come from the server; while it is out of reach, from the local copy

The web page does the same in server/static/offline.js, and the server side of
the exchange is server/sync.py.
"""

import hashlib
import json
import logging
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from api_client import ModelMissing, ServerClient, ServerError, Unreachable

log = logging.getLogger(__name__)

DATA_DIR = Path(__file__).parent / "data"
SAVED = "Saved on this device. I'll read it when the server is back."
# "Buy milk @ 18:00" or "Buy milk @ 2026-07-04 18:00": exact, needs no model.
_LINE = re.compile(r"^(?P<title>.*\S)\s*@\s*(?:(?P<date>\d{4}-\d\d-\d\d)(?:[ T]|$))?"
                   r"(?P<time>\d{1,2}:\d\d)?$")


def now_ms() -> int:
    return int(time.time() * 1000)


class Store:
    """Four little tables of JSON. Every method is safe to call from any thread."""

    TABLES = ("tasks", "outbox", "queue", "meta")

    def __init__(self, path: Path | str):
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        with self._lock, self._db:
            for t in self.TABLES:
                self._db.execute(f"CREATE TABLE IF NOT EXISTS {t} "
                                 "(key TEXT PRIMARY KEY, value TEXT NOT NULL)")

    def all(self, table: str) -> dict:
        with self._lock:
            rows = self._db.execute(f"SELECT key, value FROM {table} ORDER BY rowid")
            return {k: json.loads(v) for k, v in rows}

    def put(self, table: str, key: str, value) -> None:
        with self._lock, self._db:
            self._put(table, key, value)

    def drop(self, table: str, key: str) -> None:
        with self._lock, self._db:
            self._db.execute(f"DELETE FROM {table} WHERE key = ?", (key,))

    def apply_sync(self, sent: list[str], answer: dict) -> None:
        """All or nothing: a crash halfway must not lose a change."""
        with self._lock, self._db:
            if answer["reset"]:
                self._db.execute("DELETE FROM tasks")
            for t in answer["tasks"]:
                self._put("tasks", t["uid"], t)
            for key in sent:
                self._db.execute("DELETE FROM outbox WHERE key = ?", (key,))
            for k in ("cursor", "timezone", "settings"):
                self._put("meta", k, answer[k])

    def _put(self, table, key, value):
        self._db.execute(f"INSERT INTO {table} VALUES (?, ?) ON CONFLICT (key) "
                         "DO UPDATE SET value = excluded.value", (key, json.dumps(value)))


class OfflineClient:
    """What the popup talks to. Same calls as ServerClient, but they also work
    when the server doesn't answer."""

    def __init__(self, server: ServerClient, token: str, path: Path | str | None = None):
        if path is None:
            DATA_DIR.mkdir(exist_ok=True)
            # One file per login, so two users never see each other's tasks.
            path = DATA_DIR / f"{hashlib.sha256(token.encode()).hexdigest()[:12]}.db"
        self.server, self.store = server, Store(path)
        self.online: bool | None = None       # None = not tried yet
        self._offline_since: int | None = None
        self._offline_until = 0
        self._cursor: int | None = None       # notification stream position
        self._retry_queue_at = 0
        self._asked: dict[str, str] = {}      # pending id -> queue key
        self.offers: list[dict] = []          # answers waiting for the popup

    # ---------- the popup's side ----------

    def send_request(self, text: str, source: str = "text") -> dict:
        item = {"text": text, "source": source, "typed_at": now_ms()}
        key = str(uuid.uuid4())
        try:
            return self._ask(key, item)
        except Unreachable:
            self._set_online(False)
            line = _LINE.match(text)
            if line and (line["date"] or line["time"]):
                try:
                    return self._add_line(line)
                except ValueError:
                    pass   # not a real date: let the model sort it out later
        except ModelMissing:
            pass
        self.store.put("queue", key, item)
        return {"kind": "result", "ok": True, "message": SAVED}

    def confirm(self, pending_id: str, edited_line: str | None = None) -> dict:
        return self._answered(pending_id, self.server.confirm(pending_id, edited_line))

    def cancel(self, pending_id: str) -> dict:
        return self._answered(pending_id, self.server.cancel(pending_id))

    def transcribe(self, audio: bytes) -> str:
        try:
            return self.server.transcribe(audio)
        except Unreachable:
            raise ServerError("Voice needs the server, which is out of reach. "
                              "You can type instead.")

    def waiting_question(self) -> dict | None:
        """Something from the queue that needs you, when the popup opens."""
        if self.offers:
            return self.offers.pop(0)
        for key, item in self.store.all("queue").items():
            if item.get("error"):
                self.store.drop("queue", key)
                return {"kind": "retype", "text": item["text"], "message": item["error"]}
            if item.get("ask") and self.online:
                try:
                    r = self._ask(key, item)
                except ServerError:
                    return None
                if r["kind"] == "pending":
                    self._asked[r["pending_id"]] = key
                else:
                    self.store.drop("queue", key)
                return r
        return None

    def _ask(self, key: str, item: dict) -> dict:
        r = self.server.send_request(item["text"], item["source"], request_id=key,
                                     typed_at=item["typed_at"], now=now_ms())
        self._set_online(True)
        return r

    def _answered(self, pending_id: str, result: dict) -> dict:
        if key := self._asked.pop(pending_id, None):
            self.store.drop("queue", key)
        return result

    def _add_line(self, m: re.Match) -> dict:
        today = datetime.now(self.tz)
        date = m["date"] or f"{today:%Y-%m-%d}"
        hour, minute = (m["time"] or "0:00").split(":")
        due = datetime.fromisoformat(date).replace(hour=int(hour), minute=int(minute),
                                                   tzinfo=self.tz)
        self.store.put("outbox", str(uuid.uuid4()), {
            "uid": str(uuid.uuid4()), "at": now_ms(), "create": True, "source": "tray",
            "fields": {"title": m["title"], "due_at": due.isoformat()}})
        return {"kind": "result", "ok": True, "message":
                f"Added on this device — {m['title']} — {self.format_due(due.isoformat())}"}

    # ---------- the local copy ----------

    @property
    def tz(self):
        try:
            return ZoneInfo(self.store.all("meta").get("timezone") or "")
        except Exception:   # never synced, or no timezone data installed
            return datetime.now().astimezone().tzinfo

    def tasks(self) -> list[dict]:
        tasks = self.store.all("tasks")
        for c in self.store.all("outbox").values():
            old = tasks.get(c["uid"], {"uid": c["uid"], "status": "open",
                                       "created_at": c["at"], "reminded_count": 0,
                                       "last_reminded_at": None})
            tasks[c["uid"]] = {**old, **c["fields"]}
        return list(tasks.values())

    @property
    def waiting(self) -> int:
        return len(self.store.all("outbox")) + len(self.store.all("queue"))

    def format_due(self, due: str | None) -> str:   # like messages.format_due
        if not due:
            return "no due date"
        d, today = datetime.fromisoformat(due).astimezone(self.tz), datetime.now(self.tz).date()
        if d.date() == today:
            return f"today {d:%H:%M}"
        if d.date() == today + timedelta(days=1):
            return f"tomorrow {d:%H:%M}"
        return f"{d:%a %d %b %H:%M}"

    def today_text(self, limit: int = 15) -> str:
        """Today's list (due today, overdue, no due date) from the local copy."""
        end = datetime.now(self.tz).replace(hour=23, minute=59, second=59)
        rows = [t for t in self.tasks() if t["status"] in ("open", "snoozed") and
                (not t["due_at"] or datetime.fromisoformat(t["due_at"]) <= end)]
        rows.sort(key=lambda t: (datetime.fromisoformat(t["due_at"]).timestamp()
                                 if t["due_at"] else float("inf"), t["created_at"]))
        lines = [f"•  {t['title']} — {self.format_due(t['due_at'])}" for t in rows[:limit]]
        if len(rows) > limit:
            lines.append(f"… and {len(rows) - limit} more")
        lines = lines or ["Nothing open — you're all clear."]
        queue = [i["text"] for i in self.store.all("queue").values()]
        if queue:
            lines += ["", "Waiting to be read:"] + [f"•  {q}" for q in queue]
        if not self.online:
            lines += ["", "Offline: this is the copy on this device."]
        return "\n".join(lines)

    # ---------- the background side ----------

    def run(self, notify, stop: threading.Event, seconds: int) -> None:
        """Thread: sync now and then every few seconds, until stop is set."""
        while True:
            try:
                self.tick(notify)
            except ServerError as e:      # e.g. a wrong token
                log.warning("Sync refused: %s", e)
            except Exception:
                log.exception("Sync failed; trying again")
            if stop.wait(seconds):
                return

    def tick(self, notify) -> None:
        try:
            self._sync(notify)
            self._read_queue(notify)
        except Unreachable as e:
            if self.online is not False:
                log.warning("%s Working from the local copy.", e)
            self._set_online(False)
            self._local_reminders(notify)

    def _set_online(self, yes: bool) -> None:
        if yes and self._offline_since:
            self._offline_until, self._offline_since = now_ms(), None
            log.info("Server is back")
        elif not yes and not self._offline_since:
            self._offline_since = now_ms()
        self.online = yes

    def _sync(self, notify) -> None:
        more = True
        while more:
            outbox = dict(list(self.store.all("outbox").items())[:200])
            r = self.server.sync(self.store.all("meta").get("cursor", 0), now_ms(),
                                 list(outbox.values()), self._cursor)
            self.store.apply_sync(list(outbox), r)
            self._set_online(True)
            for x in r["rejected"]:
                notify("A change could not be saved", x["reason"])
            if self._cursor is not None:   # the first call only finds the position
                for n in self._worth_showing(r["notifications"]):
                    log.info("Notification: %s — %s", n["title"], n["body"])
                    notify(n["title"], n["body"])
            self._cursor = r["latest_id"]
            more = r["more"] or len(outbox) == 200

    def _worth_showing(self, notes: list[dict]) -> list[dict]:
        """After being offline the server sends what we missed. Skip finished
        tasks, reminders already given here, and all but the last per task."""
        tasks = {t["uid"]: t for t in self.tasks()}
        fired = self.store.all("meta").get("fired", {})
        last = {n["task_uid"]: n for n in notes if n.get("task_uid")}
        out = []
        for n in notes:
            uid = n.get("task_uid")
            if uid and n["title"] != "Auto-confirmed":
                closed = uid in tasks and tasks[uid]["status"] not in ("open", "snoozed")
                given = uid in fired and n["created_at"] < self._offline_until
                if closed or given or last[uid] is not n:
                    continue
            out.append(n)
        return out

    def _read_queue(self, notify) -> None:
        """Sentences written offline: let the server read them now."""
        if now_ms() < self._retry_queue_at:
            return
        for key, item in self.store.all("queue").items():
            if item.get("ask") or item.get("error"):
                continue
            try:
                r = self._ask(key, item)
            except ModelMissing:
                self._retry_queue_at = now_ms() + 60_000
                return
            except Unreachable:
                raise
            except ServerError as e:
                self.store.put("queue", key, {**item, "error": str(e)})
                notify("Couldn't read a saved request", f"“{item['text']}” — open Plate to fix it.")
                continue
            if r["kind"] == "pending" and r["editable"] is None:
                # "Done" or "snooze": nothing happens until you say yes.
                self.store.put("queue", key, {**item, "ask": True})
                notify("Open Plate to confirm", r["preview"])
                continue
            self.store.drop("queue", key)   # the server has it now
            if r["kind"] == "pending":      # saved; confirms itself after a while
                self.offers.append(r)
                notify("Read your saved request", r["preview"] + " Open Plate to change it.")
            else:
                notify("Read your saved request", r["message"])

    def _local_reminders(self, notify) -> None:
        """The rules of due_reminders in server/scheduler.py, on the local copy."""
        meta = self.store.all("meta")
        s = meta.get("settings")
        if not s or not _in_window(datetime.now(self.tz), s):
            return
        fired, now, changed = meta.get("fired", {}), now_ms(), False
        for t in self.tasks():
            if t["status"] not in ("open", "snoozed") or not t["due_at"]:
                continue
            due = datetime.fromisoformat(t["due_at"]).timestamp() * 1000
            if due - s["remind_lead_minutes"] * 60_000 > now:
                continue
            f = fired.get(t["uid"])
            if not f or f["due"] != t["due_at"]:
                f = {"count": t["reminded_count"], "last": t["last_reminded_at"] or 0}
            if f["count"] > s["reremind_max"] or (
                    f["count"] and now - f["last"] < s["reremind_minutes"] * 60_000):
                continue
            fired[t["uid"]] = {"due": t["due_at"], "count": f["count"] + 1, "last": now}
            changed = True
            notify("Reminder", f"{t['title']} — {self.format_due(t['due_at'])}")
        if changed:
            self.store.put("meta", "fired", fired)


def _in_window(now: datetime, s: dict) -> bool:   # like prefs.in_notify_window
    current, start, end = f"{now:%H:%M}", s["notify_from"], s["notify_until"]
    if start == end:
        return True
    return start <= current < end if start < end else current >= start or current < end
