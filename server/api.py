"""The HTTP API — the server's front door. Clients (tray app now, web or
Telegram later) talk only to these endpoints; everything behind them is the
same pipeline as before: brain -> confirmation gate -> dispatcher -> handlers.

Authentication: every request carries "Authorization: Bearer <token>";
the token maps to a row in the users table (created by create_user.py).

Endpoints:
  GET  /api/health                     liveness check, no auth
  POST /api/requests                   {text, source} -> result or pending
  POST /api/pending/{pid}/confirm      {edited_line?} -> result
  POST /api/pending/{pid}/cancel       -> result
  GET  /api/notifications              undelivered reminders for this user

The module-level db/brain/config/messages are wired up by main.py at startup.
"""

import logging
import secrets
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

import core
from confirm import PendingConfirmation, parse_editable
from models import Context

STATIC_DIR = Path(__file__).parent / "static"

log = logging.getLogger(__name__)

app = FastAPI(title="Plate Server")

# Wired by main.py at startup.
db = None
brain = None
config = None
messages = None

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
    else:
        result = pending.confirm()
    return {"kind": "result", "message": result.message, "ok": result.ok}


@app.post("/api/pending/{pid}/cancel")
def cancel_pending(pid: str, authorization: str | None = Header(None)):
    user = _user(authorization)
    entry = _take_pending(pid, user)
    result = entry[2].cancel()
    return {"kind": "result", "message": result.message, "ok": result.ok}


@app.get("/api/notifications")
def poll_notifications(authorization: str | None = Header(None)):
    user = _user(authorization)
    rows = db.pop_notifications(user["id"])
    return {"notifications": [{"title": r["title"], "body": r["body"]} for r in rows]}


# ---------------- web UI support ----------------

@app.get("/")
def index():
    """The web UI — a single static page, no build step."""
    return FileResponse(STATIC_DIR / "index.html")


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
    rows = db.list_tasks(user["id"], filter)
    return {"tasks": [{
        "id": t["id"],
        "title": t["title"],
        "status": t["status"],
        "due_at": t["due_at"].isoformat() if t["due_at"] else None,
        "due_label": messages.format_due(t["due_at"]),
    } for t in rows]}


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
