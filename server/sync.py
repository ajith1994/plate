"""Offline sync: devices keep their own copy of the tasks, work on it without
the server, and exchange changes when they can reach it.

One exchange (POST /api/sync) does both directions:

  in   the changes made on the device, oldest first. A change is
       {"uid": task id, "at": when (ms), "fields": {...}} and, for a task the
       device created, "create": true.
  out  every task that changed on the server since the device's cursor
       ("since", 0 = send everything, which is the first sync).

Conflicts are settled per FIELD, newest change wins: ticking a task off on the
phone and editing its notes on the laptop keeps both.

If the answer gets lost, the device sends the same changes again. That is
harmless: a uid is only created once, and an old change never beats a newer one.
"""

import logging
import time
import uuid
from datetime import datetime, timezone

import psycopg

log = logging.getLogger(__name__)

PRIORITIES = ("low", "medium", "high")
STATUSES = ("open", "snoozed", "done", "cancelled")
BATCH = 500   # tasks per answer; the device asks again while "more" is true


def clean_checklist(items) -> list[dict]:
    """Normalize a subtask checklist: drop blanks, cap counts, coerce types."""
    if not isinstance(items, list):
        raise ValueError("checklist must be a list")
    out = []
    for it in items[:200]:                      # sane upper bound
        if not isinstance(it, dict):
            continue
        text = str(it.get("text", "")).strip()[:500]
        if text:
            out.append({"text": text, "done": bool(it.get("done"))})
    return out


def _one_of(allowed, value):
    if value not in allowed:
        raise ValueError(f"must be one of: {', '.join(allowed)}")
    return value


def _title(value) -> str:
    title = str(value or "").strip()[:500]
    if not title:
        raise ValueError("can't be empty")
    return title


def _due(value) -> str | None:
    if value is None:
        return None
    if datetime.fromisoformat(value).tzinfo is None:
        raise ValueError("needs a timezone")
    return value


# The fields a device may change, and how each is checked.
CLEANERS = {
    "title": _title,
    "due_at": _due,
    "status": lambda v: _one_of(STATUSES, v),
    "priority": lambda v: _one_of(PRIORITIES, v),
    "notes": lambda v: str(v or "")[:50_000],
    "checklist": clean_checklist,
}
STATUS_EVENTS = {"done": "completed", "cancelled": "cancelled",
                 "snoozed": "snoozed", "open": "reopened"}


def server_ms(device_ms: int, device_now: int | None) -> int:
    """Translate a device time to server time, so a wrong clock on a phone
    can't win every conflict. Never later than now."""
    now = int(time.time() * 1000)
    skew = now - device_now if device_now is not None else 0
    return max(0, min(now, device_ms + skew))


def apply_changes(db, user_id: int, changes: list, device_now: int) -> list[dict]:
    """Save a device's changes in order. Returns the ones that can never be
    saved, as {"uid", "reason"}: the device tells the user and drops them."""
    rejected = []
    for change in changes:
        try:
            _apply(db, user_id, change, device_now)
        except (ValueError, KeyError, TypeError, AttributeError, psycopg.DataError) as e:
            log.warning("sync: rejected %r: %s", change, e)
            uid = change.get("uid") if isinstance(change, dict) else None
            rejected.append({"uid": uid, "reason": str(e)})
    if changes:
        log.info("sync: %d change(s) from user %s, %d rejected",
                 len(changes), user_id, len(rejected))
    return rejected


def _apply(db, user_id: int, change: dict, device_now: int) -> None:
    uid = str(uuid.UUID(change["uid"]))
    at = server_ms(int(change["at"]), device_now)
    fields = {}
    for name, value in change["fields"].items():
        if name not in CLEANERS:
            raise ValueError(f"unknown field {name}")
        try:
            fields[name] = CLEANERS[name](value)
        except (ValueError, TypeError) as e:
            raise ValueError(f"{name}: {e}") from e

    if change.get("create"):
        task_id = db.create_task(
            user_id=user_id, title=_title(fields.get("title")),
            intent="create_reminder" if fields.get("due_at") else "create_task",
            due_at=fields.get("due_at"), source=str(change.get("source") or "web")[:20],
            raw_transcript=None, uid=uid,
            created_at=datetime.fromtimestamp(at / 1000, timezone.utc))
        if task_id is not None:
            db.log_event(task_id, "created", {"via": "sync"})

    task = db.get_task_by_uid(user_id, uid)
    if task is None:
        raise ValueError("no such task")
    changed = db.patch_task(task["id"], fields, at)
    if not changed or change.get("create"):
        return
    if "status" in changed:
        event = STATUS_EVENTS[changed["status"]]
    elif "title" in changed or "due_at" in changed:
        event = "edited"
    else:
        event = {"priority": "reprioritized", "notes": "note"}.get(
            next(iter(changed)), "checklist")
    db.log_event(task["id"], event, {"via": "sync", "fields": sorted(changed), "at": at})


def _wire(t: dict) -> dict:
    """A task as devices store it."""
    return {
        "uid": str(t["uid"]), "title": t["title"], "status": t["status"],
        "priority": t["priority"], "notes": t["notes"] or "",
        "checklist": t["checklist"] or [],
        "due_at": t["due_at"].isoformat() if t["due_at"] else None,
        "created_at": int(t["created_at"].timestamp() * 1000),
        "updated_at": int(t["updated_at"].timestamp() * 1000),
        "reminded_count": t["reminded_count"],
        "last_reminded_at": (int(t["last_reminded_at"].timestamp() * 1000)
                             if t["last_reminded_at"] else None),
    }


def changes_since(db, user_id: int, since: int) -> dict:
    # A cursor from the future means the database was reset or restored from a
    # backup: the device must forget its copy and start again.
    reset = since > db.last_sync_seq()
    rows = db.tasks_changed_since(user_id, 0 if reset else since, BATCH)
    return {"reset": reset, "tasks": [_wire(t) for t in rows],
            "cursor": rows[-1]["sync_seq"] if rows else (0 if reset else since),
            "more": len(rows) == BATCH}
