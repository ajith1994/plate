"""The HTTP API — the server's front door. Clients (web page, tray app,
phone later) talk only to these endpoints; everything behind them is the
same pipeline: brain -> confirmation gate -> dispatcher -> handlers.

Authentication: every request carries "Authorization: Bearer <token>";
the token maps to a row in the users table (created by create_user.py or
an admin in the web UI).

Endpoints:
  GET  /                               the web UI (static page)
  GET  /api/health                     liveness check, no auth
  GET  /api/me                         who am I / am I admin
  POST /api/login/code                 a 6-digit code to sign in another device
  POST /api/login                      {code} -> token, no auth
  POST /api/requests                   {text, source} -> result or pending
  POST /api/pending/{pid}/confirm      {edited_line?} -> result
  POST /api/pending/{pid}/cancel       -> result
  POST /api/sync                       offline sync: changes in, changes out
  GET  /api/notifications?after=N      notification stream (per-device cursor)
  POST /api/transcribe                 raw audio bytes -> {text}
  GET  /api/tasks?filter=              tasks (today/all/overdue/done/dismissed/everything)
  PUT  /api/tasks/{id}                 edit title/due time ("Title @ YYYY-MM-DD HH:MM")
  POST /api/tasks/{id}/complete|snooze|dismiss
  GET/PUT /api/settings                per-user notification preferences
  GET  /api/reviews                    corrected/rejected parses (training data)
  GET/POST /api/admin/users            admin-only user management

The module-level db/brain/config/messages/stt are wired by main.py at startup.
"""

import logging
import os
import secrets
import subprocess
import sys
import threading
import time
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

import core
import prefs
import sync as sync_module
from confirm import PendingConfirmation, parse_editable, to_editable
from db import TASK_FILTERS
from models import BrainError, Context, UnusableReply

STATIC_DIR = Path(__file__).parent / "static"

log = logging.getLogger(__name__)

app = FastAPI(title="Plate Server")

# Wired by main.py at startup.
db = None
brain = None
config = None
messages = None
stt = None

# Confirmations waiting on a client's answer, keyed by a random id.
# Held in memory: if the server restarts, pre-saved tasks still auto-confirm
# via the scheduler, so nothing is lost.
_pending: dict[str, tuple[float, int, PendingConfirmation]] = {}
_PENDING_TTL_SECONDS = 600


def _purge_stale_pending() -> None:
    cutoff = time.time() - _PENDING_TTL_SECONDS
    for pid in [p for p, (ts, _, _) in list(_pending.items()) if ts < cutoff]:
        _pending.pop(pid, None)


def _user(authorization: str | None) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Missing token (Authorization: Bearer ...)")
    user = db.get_user_by_token(authorization.removeprefix("Bearer ").strip())
    if user is None:
        raise HTTPException(401, "Invalid token — check the client's config.yaml")
    return user


def _ctx(user: dict) -> Context:
    return Context(db=db, notify=messages, config=config, user=user)


# ---------------- signing in with a short code ----------------
# A signed-in device asks for a code; another device trades it for the same
# token, so nobody has to type 43 characters on a phone. Six digits are safe
# because a code works once, for five minutes, and five wrong guesses cancel it.

_CODE_SECONDS = 300
_CODE_TRIES = 5
_codes: dict[str, tuple[float, str]] = {}   # code -> (expires at, token)
_wrong_codes = 0
_codes_lock = threading.Lock()


class LoginIn(BaseModel):
    code: str


@app.post("/api/login/code")
def create_login_code(authorization: str | None = Header(None)):
    global _wrong_codes
    _user(authorization)
    token = authorization.removeprefix("Bearer ").strip()
    with _codes_lock:
        now = time.time()
        for code, (expires, owner) in list(_codes.items()):
            if expires < now or owner == token:   # one code per user at a time
                del _codes[code]
        code = f"{secrets.randbelow(1_000_000):06d}"
        while code in _codes:
            code = f"{secrets.randbelow(1_000_000):06d}"
        _codes[code] = (now + _CODE_SECONDS, token)
        _wrong_codes = 0
    return {"code": code, "seconds": _CODE_SECONDS}


@app.post("/api/login")
def login_with_code(body: LoginIn):
    global _wrong_codes
    code = "".join(c for c in body.code if c.isdigit())
    with _codes_lock:
        expires, token = _codes.pop(code, (0, None))
        if token is None or expires < time.time():
            _wrong_codes += 1
            if _wrong_codes >= _CODE_TRIES:
                _codes.clear()
            raise HTTPException(400, "That code is wrong or has expired. "
                                     "Get a new one in Plate's Settings.")
    log.info("A device signed in with a code")
    return {"token": token}


class RequestIn(BaseModel):
    text: str
    source: str = "text"
    # Sent by devices that may be offline (all optional):
    request_id: uuid.UUID | None = None   # same id = same sentence, sent again
    typed_at: int | None = None           # when it was written (ms, device clock)
    now: int | None = None                # the device clock at sending time


class ConfirmIn(BaseModel):
    edited_line: str | None = None   # present + different = the user's edit


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.post("/api/requests")
def submit_request(body: RequestIn, authorization: str | None = Header(None)):
    user = _user(authorization)
    uid = str(body.request_id) if body.request_id else None
    if uid and (task := db.get_task_by_uid(user["id"], uid)):
        # The first answer got lost on the way: repeat it, don't save it twice.
        for pid, (_, _, pending) in _pending.items():
            if pending.task_id == task["id"]:
                return _pending_json(pid, pending)
        return {"kind": "result", "ok": True,
                "message": f"Already saved: {task['title']}"}
    typed_at = None
    if body.typed_at is not None:
        typed_at = datetime.fromtimestamp(
            sync_module.server_ms(body.typed_at, body.now) / 1000, ZoneInfo(config["timezone"]))
    try:
        outcome = core.handle_request(body.text, body.source, brain, _ctx(user),
                                      typed_at=typed_at, uid=uid)
    except UnusableReply as e:
        raise HTTPException(422, str(e))
    except BrainError as e:
        raise HTTPException(503, str(e))
    if isinstance(outcome, PendingConfirmation):
        _purge_stale_pending()
        pid = uuid.uuid4().hex
        _pending[pid] = (time.time(), user["id"], outcome)
        return _pending_json(pid, outcome)
    return {"kind": "result", "message": outcome.message, "ok": outcome.ok}


def _pending_json(pid: str, pending: PendingConfirmation) -> dict:
    return {"kind": "pending", "pending_id": pid,
            "preview": pending.preview, "editable": pending.editable}


def _take_pending(pid: str, user: dict) -> tuple[float, int, PendingConfirmation]:
    # Check ownership BEFORE removing: a wrong user probing someone else's
    # pending id must not destroy the real owner's confirmation.
    entry = _pending.get(pid)
    if entry is None or entry[1] != user["id"]:
        raise HTTPException(
            404, "Unknown or expired confirmation — it may have auto-confirmed.")
    del _pending[pid]
    return entry


@app.post("/api/pending/{pid}/confirm")
def confirm_pending(pid: str, body: ConfirmIn,
                    authorization: str | None = Header(None)):
    user = _user(authorization)
    entry = _take_pending(pid, user)
    pending = entry[2]
    edited = (body.edited_line or "").strip()
    if edited and pending.editable is not None and edited != pending.editable:
        try:
            title, due_at = parse_editable(edited, ZoneInfo(config["timezone"]))
        except ValueError as e:
            _pending[pid] = entry  # put it back so the client can retry
            raise HTTPException(400, str(e))
        result = pending.confirm_edited(title, due_at)
        # A correction is training gold: harvest it into the example library
        # (dates generalized so the example never goes stale).
        raw = pending.parsed.get("_raw")
        if result.ok and raw and hasattr(brain, "learn"):
            from brain import generalize_due
            brain.learn(raw, {
                "intent": pending.parsed.get("intent"),
                "title": title,
                "due_at": generalize_due(due_at, ZoneInfo(config["timezone"]),
                                         now=pending.parsed.get("_typed_at")),
                "confidence": "high",
            }, user["id"])
    else:
        result = pending.confirm()
    return {"kind": "result", "message": result.message, "ok": result.ok}


@app.post("/api/pending/{pid}/cancel")
def cancel_pending(pid: str, authorization: str | None = Header(None)):
    user = _user(authorization)
    entry = _take_pending(pid, user)
    result = entry[2].cancel()
    return {"kind": "result", "message": result.message, "ok": result.ok}


# ---------------- offline sync ----------------

class SyncIn(BaseModel):
    since: int = 0                        # the cursor from the last sync
    now: int                              # the device clock (ms), to correct its times
    changes: list[Any] = []               # made on the device, oldest first
    notifications_after: int | None = None


@app.post("/api/sync")
def sync(body: SyncIn, authorization: str | None = Header(None)):
    """One round trip: save the device's changes, return what it is missing.
    See sync.py. Safe to repeat when an answer got lost."""
    user = _user(authorization)
    rejected = sync_module.apply_changes(db, user["id"], body.changes, body.now)
    out = sync_module.changes_since(db, user["id"], body.since)
    out.update(poll_notifications(body.notifications_after, authorization))
    out.update(rejected=rejected, version=_page_version(), timezone=config["timezone"],
               settings=prefs.merge(prefs.build_defaults(config),
                                    db.get_settings(user["id"])),
               me={"id": user["id"], "name": user["name"],
                   "is_admin": bool(user.get("is_admin"))})
    return out


# ---------------- notification stream ----------------

@app.get("/api/notifications")
def poll_notifications(after: int | None = None,
                       authorization: str | None = Header(None)):
    """Per-device notification stream. First call WITHOUT `after`: returns
    just latest_id (the device's starting cursor — old notifications aren't
    replayed). Later calls pass ?after=<cursor> and receive anything newer;
    every device therefore gets every notification exactly once."""
    user = _user(authorization)
    if after is None:
        return {"latest_id": db.latest_notification_id(user["id"]),
                "notifications": []}
    rows = db.notifications_after(user["id"], after)
    latest = rows[-1]["id"] if rows else after
    return {"latest_id": latest,
            "notifications": [{
                "title": r["title"], "body": r["body"],
                "task_uid": str(r["task_uid"]) if r.get("task_uid") else None,
                "created_at": int(r["created_at"].timestamp() * 1000),
            } for r in rows]}


# ---------------- voice ----------------

@app.post("/api/transcribe")
async def transcribe(request: Request, authorization: str | None = Header(None)):
    """Raw audio bytes in the body (webm/ogg/wav/mp3) -> {"text": ...}."""
    _user(authorization)
    if stt is None or not stt.available():
        raise HTTPException(
            501, "Speech-to-text isn't installed on the server — "
                 "run: pip install faster-whisper  (then restart the server)")
    audio = await request.body()
    if not audio:
        raise HTTPException(400, "No audio received")
    try:
        text = stt.transcribe(audio)
    except Exception as e:
        log.exception("Transcription failed")
        raise HTTPException(500, f"Transcription failed: {e}")
    if not text:
        raise HTTPException(400, "Couldn't hear anything — try again, closer to the microphone")
    return {"text": text}


# ---------------- web UI support ----------------

@app.get("/")
def index():
    """The web UI — static files, no build step."""
    page = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    return HTMLResponse(page.replace("__VERSION__", _page_version()),
                        headers={"Cache-Control": "no-cache"})


def _page_version() -> str:
    """Changes whenever a web file does, so open pages know to reload."""
    return str(max(f.stat().st_mtime_ns for f in STATIC_DIR.iterdir()))


def _static(name: str, media_type: str | None = None) -> FileResponse:
    # no-cache = the browser may keep it but must ask if it changed. The type is
    # given for scripts because Windows sometimes guesses it wrong.
    return FileResponse(STATIC_DIR / name, media_type=media_type,
                        headers={"Cache-Control": "no-cache"})


@app.get("/favicon.svg")
def favicon():
    return _static("favicon.svg")


@app.get("/offline.js")
def offline_js():
    return _static("offline.js", "text/javascript")


@app.get("/sw.js")
def service_worker():
    return _static("sw.js", "text/javascript")


@app.get("/manifest.webmanifest")
def manifest():
    return _static("manifest.webmanifest", "application/manifest+json")


@app.get("/api/me")
def me(authorization: str | None = Header(None)):
    user = _user(authorization)
    return {"id": user["id"], "name": user["name"], "is_admin": bool(user.get("is_admin"))}


def _own_task(task_id: int, user: dict) -> dict:
    """Fetch a task and verify it belongs to the requesting user."""
    task = db.get_task(task_id)
    if task is None or task["user_id"] != user["id"]:
        raise HTTPException(404, "No such task")
    return task


@app.get("/api/tasks")
def list_tasks(filter: str = "today", authorization: str | None = Header(None)):
    user = _user(authorization)
    if filter not in TASK_FILTERS:
        raise HTTPException(400, f"filter must be one of: {', '.join(TASK_FILTERS)}")
    tz = ZoneInfo(config["timezone"])
    now = datetime.now(tz)
    rows = db.list_tasks(user["id"], filter)
    return {"tasks": [{
        "id": t["id"],
        "title": t["title"],
        "status": t["status"],
        "priority": t.get("priority", "medium"),
        "notes": t.get("notes") or "",
        "checklist": t.get("checklist") or [],
        "due_at": t["due_at"].isoformat() if t["due_at"] else None,
        "due_label": messages.format_due(t["due_at"]),
        "overdue": bool(t["due_at"] and t["status"] in ("open", "snoozed")
                        and t["due_at"] < now),
        # One-line editable form for the web UI's Edit button.
        "editable": to_editable(
            {"title": t["title"],
             "due_at": t["due_at"].isoformat() if t["due_at"] else None}, tz),
    } for t in rows]}


@app.get("/api/calendar")
def calendar(year: int, month: int, authorization: str | None = Header(None)):
    """A month of tasks (any status) keyed by day — feeds the calendar view."""
    user = _user(authorization)
    if not (1 <= month <= 12 and 2000 <= year <= 2100):
        raise HTTPException(400, "year/month out of range")
    tz = ZoneInfo(config["timezone"])
    start = datetime(year, month, 1, tzinfo=tz)
    end = datetime(year + 1, 1, 1, tzinfo=tz) if month == 12 \
        else datetime(year, month + 1, 1, tzinfo=tz)
    now = datetime.now(tz)
    rows = db.tasks_between(user["id"], start, end)
    return {"tasks": [{
        "id": t["id"],
        "title": t["title"],
        "status": t["status"],
        "priority": t.get("priority", "medium"),
        "notes": t.get("notes") or "",
        "checklist": t.get("checklist") or [],
        "day": t["due_at"].astimezone(tz).day,
        "time": t["due_at"].astimezone(tz).strftime("%H:%M"),
        "due_label": messages.format_due(t["due_at"]),
        "overdue": bool(t["status"] in ("open", "snoozed") and t["due_at"] < now),
        "editable": to_editable(
            {"title": t["title"], "due_at": t["due_at"].isoformat()}, tz),
    } for t in rows]}


@app.get("/api/week")
def week(start: str, authorization: str | None = Header(None)):
    """Seven days of tasks from `start` (YYYY-MM-DD, should be a Monday),
    plus the user's dateless open tasks for the all-day strip."""
    user = _user(authorization)
    try:
        day0 = date.fromisoformat(start)
    except ValueError:
        raise HTTPException(400, "start must be YYYY-MM-DD")
    tz = ZoneInfo(config["timezone"])
    start_dt = datetime(day0.year, day0.month, day0.day, tzinfo=tz)
    end_dt = start_dt + timedelta(days=7)
    now = datetime.now(tz)
    rows = db.tasks_between(user["id"], start_dt, end_dt)
    dateless = [t for t in db.list_tasks(user["id"], "all") if t["due_at"] is None]
    return {
        "tasks": [{
            "id": t["id"],
            "title": t["title"],
            "status": t["status"],
            "priority": t.get("priority", "medium"),
            "notes": t.get("notes") or "",
            "checklist": t.get("checklist") or [],
            "date": t["due_at"].astimezone(tz).date().isoformat(),
            "hour": t["due_at"].astimezone(tz).hour,
            "minute": t["due_at"].astimezone(tz).minute,
            "time": t["due_at"].astimezone(tz).strftime("%H:%M"),
            "overdue": bool(t["status"] in ("open", "snoozed") and t["due_at"] < now),
            "editable": to_editable(
                {"title": t["title"], "due_at": t["due_at"].isoformat()}, tz),
        } for t in rows],
        "dateless": [{"id": t["id"], "title": t["title"], "status": t["status"],
                      "priority": t.get("priority", "medium"),
                      "notes": t.get("notes") or ""}
                     for t in dateless],
    }


class EditIn(BaseModel):
    edited_line: str


@app.post("/api/tasks")
def create_task_direct(body: EditIn, authorization: str | None = Header(None)):
    """Deterministic task creation, no LLM: the same 'Title @ YYYY-MM-DD HH:MM'
    line as edits. Used by the calendar's click-a-slot quick-add."""
    user = _user(authorization)
    try:
        title, due_at = parse_editable(body.edited_line,
                                       ZoneInfo(config["timezone"]))
    except ValueError as e:
        raise HTTPException(400, str(e))
    intent = "create_reminder" if due_at else "create_task"
    task_id = db.create_task(user_id=user["id"], title=title, intent=intent,
                             due_at=due_at, source="web",
                             raw_transcript=body.edited_line)
    db.log_event(task_id, "created", {"via": "web-quick-add"})
    msg = messages.msg_added({"intent": intent, "title": title, "due_at": due_at})
    return {"kind": "result", "message": msg, "ok": True, "task_id": task_id}


@app.put("/api/tasks/{task_id}")
def edit_task(task_id: int, body: EditIn,
              authorization: str | None = Header(None)):
    """Edit a task after creation, same one-line format as confirmations:
    'Title @ YYYY-MM-DD HH:MM' (or no @-part for no due date)."""
    user = _user(authorization)
    task = _own_task(task_id, user)
    if task["status"] not in ("open", "snoozed"):
        raise HTTPException(400, "Only open tasks can be edited")
    try:
        title, due_at = parse_editable(body.edited_line,
                                       ZoneInfo(config["timezone"]))
    except ValueError as e:
        raise HTTPException(400, str(e))
    before = {"title": task["title"],
              "due_at": task["due_at"].isoformat() if task["due_at"] else None}
    db.update_task(task_id, title=title, due_at=due_at)
    db.log_event(task_id, "edited", {"via": "web", "before": before,
                                     "after": {"title": title, "due_at": due_at}})
    msg = messages.msg_edited({"intent": task["intent"], "title": title,
                               "due_at": due_at})
    return {"kind": "result", "message": msg, "ok": True}


@app.post("/api/tasks/{task_id}/complete")
def complete_task(task_id: int, authorization: str | None = Header(None)):
    user = _user(authorization)
    task = _own_task(task_id, user)
    db.complete_task(task_id)
    db.log_event(task_id, "completed", {"via": "web"})
    return {"kind": "result", "message": messages.msg_completed(task), "ok": True}


class PriorityIn(BaseModel):
    priority: str


@app.post("/api/tasks/{task_id}/priority")
def set_priority(task_id: int, body: PriorityIn,
                 authorization: str | None = Header(None)):
    user = _user(authorization)
    _own_task(task_id, user)
    if body.priority not in sync_module.PRIORITIES:
        raise HTTPException(400, f"priority must be one of: {', '.join(sync_module.PRIORITIES)}")
    db.set_priority(task_id, body.priority)
    db.log_event(task_id, "reprioritized", {"via": "web", "priority": body.priority})
    return {"kind": "result", "message": f"Priority set to {body.priority}.", "ok": True}


class NotesIn(BaseModel):
    notes: str = ""


@app.post("/api/tasks/{task_id}/notes")
def set_notes(task_id: int, body: NotesIn,
              authorization: str | None = Header(None)):
    user = _user(authorization)
    _own_task(task_id, user)
    db.set_notes(task_id, body.notes)
    db.log_event(task_id, "note", {"via": "web", "len": len(body.notes)})
    return {"kind": "result", "message": "Notes saved.", "ok": True}


class ChecklistIn(BaseModel):
    items: Any = []   # validated by clean_checklist so bad input gives a clean 400


@app.post("/api/tasks/{task_id}/checklist")
def set_checklist(task_id: int, body: ChecklistIn,
                  authorization: str | None = Header(None)):
    user = _user(authorization)
    _own_task(task_id, user)
    try:
        items = sync_module.clean_checklist(body.items)
    except ValueError as e:
        raise HTTPException(400, str(e))
    db.set_checklist(task_id, items)
    done = sum(1 for i in items if i["done"])
    db.log_event(task_id, "checklist", {"via": "web", "total": len(items), "done": done})
    return {"kind": "result", "ok": True, "checklist": items,
            "all_done": bool(items) and done == len(items),
            "message": "Subtasks saved."}


class SnoozeIn(BaseModel):
    hours: float = 1.0


@app.post("/api/tasks/{task_id}/snooze")
def snooze_task(task_id: int, body: SnoozeIn,
                authorization: str | None = Header(None)):
    user = _user(authorization)
    task = _own_task(task_id, user)
    new_due = datetime.now(ZoneInfo(config["timezone"])) + timedelta(hours=body.hours)
    db.snooze_task(task_id, new_due)
    db.log_event(task_id, "snoozed", {"via": "web", "hours": body.hours})
    return {"kind": "result", "message": messages.msg_snoozed(task, new_due), "ok": True}


@app.post("/api/tasks/{task_id}/dismiss")
def dismiss_task(task_id: int, authorization: str | None = Header(None)):
    user = _user(authorization)
    _own_task(task_id, user)
    db.set_status(task_id, "cancelled")
    db.log_event(task_id, "cancelled", {"via": "web"})
    return {"kind": "result", "message": messages.msg_cancelled(), "ok": True}


@app.post("/api/tasks/{task_id}/reopen")
def reopen_task(task_id: int, authorization: str | None = Header(None)):
    user = _user(authorization)
    task = _own_task(task_id, user)
    if task["status"] not in ("done", "cancelled"):
        raise HTTPException(400, "Only done or dismissed tasks can be reopened")
    db.reopen_task(task_id)
    db.log_event(task_id, "reopened", {"via": "web"})
    return {"kind": "result", "message": f"Reopened: {task['title']}", "ok": True}


# ---------------- per-user settings ----------------

class SettingsIn(BaseModel):
    settings: dict


@app.get("/api/settings")
def get_settings(authorization: str | None = Header(None)):
    user = _user(authorization)
    merged = prefs.merge(prefs.build_defaults(config), db.get_settings(user["id"]))
    return {"settings": merged}


@app.put("/api/settings")
def put_settings(body: SettingsIn, authorization: str | None = Header(None)):
    user = _user(authorization)
    try:
        cleaned = prefs.clean(body.settings)
    except ValueError as e:
        raise HTTPException(400, str(e))
    db.save_settings(user["id"], cleaned)
    merged = prefs.merge(prefs.build_defaults(config), cleaned)
    return {"settings": merged}


@app.get("/api/reviews")
def list_reviews(authorization: str | None = Header(None)):
    """This user's corrected/rejected parses — training data for examples.yaml."""
    user = _user(authorization)
    rows = db.list_review_events(user["id"])
    return {"reviews": [{
        "event_type": r["event_type"],
        "occurred_at": r["occurred_at"].isoformat(),
        "raw_transcript": r["raw_transcript"],
        "intent": r["intent"],
        "details": r["details"],
    } for r in rows]}


# ---------------- admin ----------------

def _admin(authorization: str | None) -> dict:
    user = _user(authorization)
    if not user.get("is_admin"):
        raise HTTPException(403, "Admin only")
    return user


class UserIn(BaseModel):
    name: str


@app.get("/api/admin/users")
def admin_list_users(authorization: str | None = Header(None)):
    _admin(authorization)
    return {"users": [{"id": u["id"], "name": u["name"],
                       "is_admin": bool(u.get("is_admin"))}
                      for u in db.list_users()]}


# Helper run in a DETACHED child process: wait for this server to exit and
# release the port, then start a fresh server with the same command line.
# (os.execv is NOT usable here: on Windows it spawns the replacement while the
# old process still holds the listening socket, so the new server can't bind
# port 8765 and dies immediately — which looked like "restart kills the app".)
_RESTART_HELPER = r"""
import subprocess, socket, sys, time
port = int(sys.argv[1]); cwd = sys.argv[2]; cmd = sys.argv[3:]
deadline = time.time() + 30
while time.time() < deadline:                 # wait until the port is free
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", port))
        s.close()
        break
    except OSError:
        s.close()
        time.sleep(0.3)
time.sleep(0.5)                               # let the OS finish cleanup
flags = getattr(subprocess, "DETACHED_PROCESS", 0)
subprocess.Popen(cmd, cwd=cwd, creationflags=flags,
                 close_fds=True, start_new_session=True)
"""


def _default_restart() -> None:
    """Start a detached helper that relaunches the server once this process
    has exited, then exit. Picks up code and config changes. NOT sufficient
    after dependency changes — those need stop + pip install + start."""
    port = str((config or {}).get("server", {}).get("port", 8765))
    cmd = [sys.executable, os.path.abspath(sys.argv[0])] + sys.argv[1:]
    log.warning("Spawning restart helper, then exiting (port %s)", port)
    try:
        subprocess.Popen(
            [sys.executable, "-c", _RESTART_HELPER, port, os.getcwd(), *cmd],
            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
            close_fds=True, start_new_session=True,
        )
    except Exception:
        log.exception("Could not spawn restart helper — NOT exiting")
        return
    # Hard exit: releases the listening socket immediately so the helper's
    # freshly started server can bind it.
    os._exit(0)


restart_fn = _default_restart  # replaceable in tests


@app.post("/api/admin/restart")
def admin_restart(authorization: str | None = Header(None)):
    _admin(authorization)
    log.warning("Server restart requested via web UI")
    # Respond first, then restart a moment later so the client gets its answer.
    threading.Timer(1.0, restart_fn).start()
    return {"kind": "result", "ok": True,
            "message": "Restarting — the server will be back in a few seconds."}


@app.post("/api/admin/users")
def admin_create_user(body: UserIn, authorization: str | None = Header(None)):
    _admin(authorization)
    name = body.name.strip()
    if not name:
        raise HTTPException(400, "Name can't be empty")
    token = secrets.token_urlsafe(32)
    try:
        user_id = db.create_user(name, token)
    except Exception:
        raise HTTPException(400, f"Could not create '{name}' — name already taken?")
    # The token is shown ONCE (it's stored, but never exposed again via the API).
    return {"id": user_id, "name": name, "token": token}
