"""Handlers: create_task, complete_task, snooze_task."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from models import Context, Result, public


def create_task(parsed: dict, ctx: Context) -> Result:
    title = parsed.get("title") or "Untitled task"
    task_id = parsed.get("_task_id")  # already saved by the confirmation gate?
    if task_id is None:
        task_id = ctx.db.create_task(
            user_id=ctx.user["id"],
            title=title,
            intent="create_task",
            due_at=parsed.get("due_at"),  # may be None: open-ended to-do
            source=parsed.get("_source", "text"),
            raw_transcript=parsed.get("_raw"),
        )
        ctx.db.log_event(task_id, "created", public(parsed))
    return Result(message=ctx.notify.msg_added(parsed), task_id=task_id)


def _find_one(reference: str | None, ctx: Context) -> tuple[dict | None, Result | None]:
    """Resolve a spoken/typed reference ("the certificates thing") to one task.
    Returns (task, None) on success or (None, error Result) otherwise."""
    if not reference:
        return None, Result(message=ctx.notify.msg_unknown(), ok=False)
    matches = ctx.db.find_open_tasks_by_reference(ctx.user["id"], reference)
    if not matches:
        return None, Result(message=ctx.notify.msg_not_found(reference), ok=False)
    if len(matches) > 1:
        return None, Result(message=ctx.notify.msg_ambiguous(matches), ok=False)
    return matches[0], None


def complete_task(parsed: dict, ctx: Context) -> Result:
    reference = parsed.get("task_reference") or parsed.get("title")
    task, error = _find_one(reference, ctx)
    if error:
        return error
    ctx.db.complete_task(task["id"])
    ctx.db.log_event(task["id"], "completed", public(parsed))
    return Result(message=ctx.notify.msg_completed(task), task_id=task["id"])


def snooze_task(parsed: dict, ctx: Context) -> Result:
    reference = parsed.get("task_reference") or parsed.get("title")
    task, error = _find_one(reference, ctx)
    if error:
        return error
    # For snooze the brain puts the NEW time in due_at; default to +1 hour.
    new_due_at = parsed.get("due_at")
    if new_due_at is None:
        tz = ZoneInfo(ctx.config["timezone"])
        new_due_at = datetime.now(tz) + timedelta(hours=1)
    ctx.db.snooze_task(task["id"], new_due_at)
    ctx.db.log_event(task["id"], "snoozed", public(parsed))
    return Result(message=ctx.notify.msg_snoozed(task, new_due_at), task_id=task["id"])
