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
  POST /api/requests                   {text, source} -> result or pending
  POST /api/pending/{pid}/confirm      {edited_line?} -> result
  POST /api/pending/{pid}/cancel       -> result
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
import secrets
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

import core
import prefs
from confirm import PendingConfirmation, parse_editable, to_editable
from db import TASK_FILTERS
from models import Context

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


class RequestIn(BaseModel):
    text: str
    source: str = "text"


class ConfirmIn(BaseModel):
    edited_line: str | None = None   # present + different = the user's edit


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.post("/api/requests")
def submit_request(body: RequestIn, authorization: str | None = Header(None)):
    user = _user(authorization)
    outcome = core.handle_request(body.text, body.source, brain, _ctx(user))
    if isinstance(outcome, PendingConfirmation):
        _purge_stale_pending()
        pid = uuid.uuid4().hex
        _pending[pid] = (time.time(), user["id"], outcome)
        return {"kind": "pending", "pending_id": pid,
                "preview": outcome.preview, "editable": outcome.editable}
    return {"kind": "result", "message": outcome.message, "ok": outcome.ok}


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
                "due_at": generalize_due(due_at, ZoneInfo(config["timezone"])),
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
            "notifications": [{"title": r["title"], "body": r["body"]} for r in rows]}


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
    """The web UI — a single static page, no build step."""
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/favicon.svg")
def favicon():
    return FileResponse(STATIC_DIR / "favicon.svg")


@app.get("/api/me")
def me(authorization: str | None = Header(None)):
    user = _user(authorization)
    return {"name": user["name"], "is_admin": bool(user.get("is_admin"))}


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
        "due_at": t["due_at"].isoformat() if t["due_at"] else None,
        "due_label": messages.format_due(t["due_at"]),
        "overdue": bool(t["due_at"] and t["status"] in ("open", "snoozed")
                        and t["due_at"] < now),
        # One-line editable form for the web UI's Edit button.
        "editable": to_editable(
            {"title": t["title"],
             "due_at": t["due_at"].isoformat() if t["due_at"] else None}, tz),
    } for t in rows]}


class EditIn(BaseModel):
    edited_line: str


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
